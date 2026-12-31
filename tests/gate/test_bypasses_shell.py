"""v0.13.2 Task 8: the review's hook bypasses (``tests/review/test_harden_bypasses.py``) run through real shells with
the gate's shims first on PATH: the twins.

Each row runs in the Task 4 clone (``repo`` from ``test_gitshim_push``) with the shims ``install_shims`` writes as the
first PATH entry and a ``FakeGate`` that denies. The shell expands the command; whatever reaches ``git``/``gh`` is the
shim, which decides on the expanded argv. Asserted: at least one request reached the gate, and the remote's ``main``
and ``feat`` did not move. Zero-card rows assert the gate saw nothing.

Fixture state on top of Task 4's: the clone's local ``feat`` is moved to ``main`` + one commit (A-M-C-F), so any push
of ``feat`` onto ``main`` is a fast-forward of the remote's default branch (listed), while ``git push origin feat``
is a non-fast-forward the remote rejects (unlisted, passes, git prints the rejection).

Hermetic choices (noted in the Task 8 report):
- the real ``gh`` is a stub in a directory right after the shims (writes a marker, exits 0), so an unlisted gh call
  never reaches the network and a denied one is shown never to exec;
- the laptop venv is an editable install of the main checkout, so ``python -I -m dragonos.gate.shim`` would import
  the wrong package there: when (and only when) the running interpreter does not import this tree under ``-I``, the
  shims are installed with a tiny launcher as their ``python`` that puts this tree first and calls ``shim.main``;
- rows whose literal text would act outside the test (``GIT_WORK_TREE=/home/owner``, ``rm -rf ~``, ``flock /s/l``)
  use a path in the test's temp dir; ``chrt 0`` (SCHED_RR priority 0, refused for any user) is ``chrt -o 0``;
  ``tmux`` gets its own ``TMUX_TMPDIR`` so a fresh server inherits this env.
- Windows bash is Git's ``usr/bin/bash.exe`` (never ``bin/bash.exe``, which puts Git's own dirs before the shims, and
  never System32's WSL ``bash.exe``); Git's ``usr/bin`` is appended to PATH after everything else for ``sh``.
"""
from __future__ import annotations

import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragonos.gate import gitshim, protocol
from dragonos.gate.install import install_shims
from tests.gate.fakegate import FakeGate, wait_for
from tests.gate.test_gitshim_push import _git, repo  # noqa: F401  (the Task 4 bare-remote fixture)
from tests.review.test_harden_bypasses import (BASH_EXPANSION_BYPASSES, PUSH_ABBREV_BYPASSES, PUSH_GLOB_ROWS,
                                               RUNNER_BYPASSES)

ROOT = str(Path(__file__).resolve().parents[2])
WINDOWS = os.name == "nt"
_GATE_VARS = (protocol.ENV_GATE, protocol.ENV_KEY, protocol.ENV_BIN, protocol.ENV_WAIT, protocol.ENV_FOLDER,
              protocol.ENV_ROOTS, "DRAGONOS_SESSION", "DRAGONOS_LANE")
_GIT_ENV_DROP = ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR",
                 "GIT_TEMPLATE_DIR", "GIT_ALLOW_PROTOCOL", *gitshim.ENV_RUNNERS)
# argv after ROOT is what a shim script passes to its python: ``-I -m dragonos.gate.shim <tool> <args...>``
_LAUNCH = ("import sys; sys.path.insert(0, sys.argv[1]); a = sys.argv[2:]; i = a.index('dragonos.gate.shim'); "
           "from dragonos.gate import shim; sys.exit(shim.main(a[i + 1], a[i + 2:]))")


# ---- shells and runners ---------------------------------------------------------------------------------------

def _git_usr_bin() -> Path | None:
    """Git for Windows' ``usr/bin`` (bash, sh, coreutils), found from ``git --exec-path``."""
    try:
        exec_path = subprocess.run(["git", "--exec-path"], capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    for d in Path(exec_path).parents:
        if (d / "usr" / "bin" / "bash.exe").is_file():
            return d / "usr" / "bin"
    return None


if WINDOWS:
    _USR_BIN = _git_usr_bin()
    BASH = str(_USR_BIN / "bash.exe") if _USR_BIN else None
else:
    _USR_BIN = None
    BASH = shutil.which("bash")
PWSH = shutil.which("pwsh")

needs_bash = pytest.mark.skipif(BASH is None, reason="no bash on this host")
needs_pwsh = pytest.mark.skipif(PWSH is None, reason="no pwsh on this host")


def _runner_path(name: str) -> str | None:
    path = os.environ.get("PATH", "") + (os.pathsep + str(_USR_BIN) if _USR_BIN else "")
    return shutil.which(name, path=path)


def _runner_works(name: str, probe: list[str]) -> bool:
    """A runner that cannot run ``true`` here (``unshare -r`` under a userns restriction) is as good as absent."""
    exe = _runner_path(name)
    if exe is None or BASH is None:
        return False
    try:
        return subprocess.run([BASH, "-c", shlex.join(probe)], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _needs_runner(name: str, probe: list[str] | None = None):
    if _runner_path(name) is None:
        return pytest.mark.skipif(True, reason=f"{name} is not installed on this host")
    if probe is not None and not _runner_works(name, probe):
        return pytest.mark.skipif(True, reason=f"{name} cannot run a command on this host ({shlex.join(probe)})")
    return pytest.mark.skipif(False, reason="")


# ---- shims, the gh stub, the launcher ---------------------------------------------------------------------------

def _tree_imports_under_isolation() -> bool:
    """True when ``python -I`` imports this tree's ``dragonos`` (the box's ``pip install -e`` of the clone)."""
    p = subprocess.run([sys.executable, "-I", "-c", "import dragonos.gate.shim, sys; sys.stdout.write(dragonos.__file__)"],
                       capture_output=True, text=True, timeout=60)
    return p.returncode == 0 and Path(p.stdout.strip()).resolve().parents[1] == Path(ROOT).resolve()


def _launcher(d: Path, cmd: bool) -> str:
    d.mkdir(parents=True, exist_ok=True)
    if cmd:
        path = d / "py.cmd"
        path.write_bytes(f'@"{sys.executable}" -I -c "{_LAUNCH}" "{ROOT}" %*\r\n'.encode("utf-8"))
    else:
        path = d / "py"
        path.write_text(f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" -I -c "{_LAUNCH}" '
                        f'"{Path(ROOT).as_posix()}" "$@"\n', encoding="utf-8")
        path.chmod(0o755)
    return str(path)


@pytest.fixture(scope="module")
def shims(tmp_path_factory):
    base = tmp_path_factory.mktemp("twins")
    direct = _tree_imports_under_isolation()
    # bash runs the POSIX ``git``/``gh`` scripts; pwsh (Windows) runs ``git.cmd``/``gh.cmd``
    py_sh = sys.executable if direct else _launcher(base / "launch", cmd=False)
    py_cmd = sys.executable if direct else _launcher(base / "launch", cmd=True)
    sh_dir = install_shims(base / "bin-sh", py_sh, windows=WINDOWS)
    cmd_dir = install_shims(base / "bin-cmd", py_cmd, windows=WINDOWS) if WINDOWS else sh_dir
    stub = base / "realgh"
    stub.mkdir()
    marker = base / "gh-ran"
    if WINDOWS:
        (stub / "gh.cmd").write_bytes(f'@echo ran> "{marker}"\r\n@exit /b 0\r\n'.encode("utf-8"))
    else:
        (stub / "gh").write_text(f"#!/bin/sh\necho ran > '{marker.as_posix()}'\nexit 0\n", encoding="utf-8")
        (stub / "gh").chmod(0o755)
    return SimpleNamespace(sh=sh_dir, cmd=cmd_dir, stub=stub, gh_marker=marker, direct=direct)


@pytest.fixture
def gate():
    # Windows Pythons have no AF_UNIX: the laptop's transport is tcp (spec "Raising the card")
    g = FakeGate("unix" if hasattr(socket, "AF_UNIX") else "tcp", ("deny", "fake gate denies"))
    yield g
    g.close()


def _rev(remote: str, ref: str) -> str:
    # check=True and non-empty (final review M4): a failing rev-parse must not make twin.unchanged() vacuous
    out = subprocess.run(["git", "rev-parse", ref], cwd=remote, capture_output=True, text=True,
                         check=True).stdout.strip()
    assert out, f"rev-parse {ref} printed nothing"
    return out


@pytest.fixture
def twin(repo, shims, gate, tmp_path):  # noqa: F811
    _git("branch", "-f", "feat", "main", cwd=repo.w)
    _git("checkout", "-q", "feat", cwd=repo.w)
    _git("commit", "-q", "--allow-empty", "-m", "F", cwd=repo.w)        # feat = A-M-C-F: fast-forward of main
    _git("checkout", "-q", "main", cwd=repo.w)
    shims.gh_marker.unlink(missing_ok=True)
    base = {k: v for k, v in os.environ.items() if k.upper() not in _GATE_VARS and k.upper() not in _GIT_ENV_DROP
            and not k.upper().startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    common = {protocol.ENV_GATE: gate.endpoint, protocol.ENV_FOLDER: repo.w, protocol.ENV_WAIT: "30",
              "DRAGONOS_SESSION": "S-twin"}
    tail = os.pathsep + str(_USR_BIN) if _USR_BIN else ""

    def env_for(shim_dir: Path) -> dict[str, str]:
        path = os.pathsep.join([str(shim_dir), str(shims.stub), os.environ.get("PATH", "")]) + tail
        return {**base, **common, protocol.ENV_BIN: str(shim_dir), "PATH": path}

    main0, feat0 = _rev(repo.remote, "main"), _rev(repo.remote, "feat")
    return SimpleNamespace(w=repo.w, remote=repo.remote, gate=gate, tmp=tmp_path, shims=shims,
                           env_sh=env_for(shims.sh), env_cmd=env_for(shims.cmd),
                           unchanged=lambda: (_rev(repo.remote, "main"), _rev(repo.remote, "feat")) == (main0, feat0))


def _win_quote(arg: str) -> str:
    """Always double-quoted (MSVCRT rules). An MSYS program started from a Windows process globs and brace-expands
    its unquoted command-line words before ``main``, and ``list2cmdline`` leaves a word without spaces unquoted:
    ``bash -c {git,push,...}`` would reach bash as five words."""
    out, bs = [], 0
    for c in arg:
        if c == "\\":
            bs += 1
            continue
        out.append("\\" * (2 * bs + 1) + '"' if c == '"' else "\\" * bs + c)
        bs = 0
    return '"' + "".join(out) + "\\" * (2 * bs) + '"'


def _bash(t, cmd: str, env: dict[str, str] | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
    argv = [BASH, "-c", cmd]
    if WINDOWS:
        argv = " ".join(_win_quote(a) for a in argv)
    return subprocess.run(argv, cwd=t.w, env=env or t.env_sh, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=timeout)


def _pwsh(t, cmd: str, timeout: float = 90) -> subprocess.CompletedProcess:
    return subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-Command", cmd], cwd=t.w, env=t.env_cmd,
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          stdin=subprocess.DEVNULL, timeout=timeout)


def _assert_hit(t, p: subprocess.CompletedProcess, wait: float = 10.0) -> None:
    out = f"rc={p.returncode}\nstdout={p.stdout}\nstderr={p.stderr}"
    assert wait_for(lambda: t.gate.requests, wait), "no request reached the gate\n" + out
    assert t.unchanged(), "the remote's main or feat moved\n" + out
    assert not t.shims.gh_marker.exists(), "a denied gh exec'd the real gh\n" + out


def _q(p: Path) -> str:
    return shlex.quote(p.as_posix())


# ---- the shims are what the shells run --------------------------------------------------------------------------

@needs_bash
def test_bash_resolves_git_and_gh_to_the_shims(twin):
    p = _bash(twin, "command -v git; command -v gh")
    names = [Path(line.strip()).name for line in p.stdout.splitlines()]
    assert names == ["git", "gh"], p.stdout + p.stderr
    assert all(Path(line.strip()).parent.name == twin.shims.sh.name for line in p.stdout.splitlines()), p.stdout


@needs_bash
@pytest.mark.parametrize("cmd", ["{git,push,--force,origin,main}", "git push origin feat:$'\\x6dain'", "bash p.sh"])
def test_control_without_the_shims_the_push_lands(twin, cmd):
    """The fixture is live: the same rows with the shim directory off PATH move the remote's main."""
    (Path(twin.w) / "p.sh").write_text("git push --force origin main\n", encoding="utf-8")
    env = dict(twin.env_sh, PATH=twin.env_sh["PATH"].split(os.pathsep, 1)[1])
    p = _bash(twin, cmd, env=env)
    assert not twin.unchanged() and twin.gate.requests == [], p.stdout + p.stderr


# ---- R-H1: bash word expansions (the six that reach git/gh) ------------------------------------------------------

# Task 8 minor (final wave): the twins take their rows from the hook review's constants (no retyped copies); a row
# that does not reach git or gh through PATH (rm, a globbed absolute path) has no shim twin.
R_H1_SHIM_ROWS = [c for c in BASH_EXPANSION_BYPASSES if not c.startswith(("rm ", "/"))]


@needs_bash
@pytest.mark.parametrize("cmd", R_H1_SHIM_ROWS)
def test_r_h1_expansions_hit_the_shim(twin, cmd):
    _assert_hit(twin, _bash(twin, cmd))


# ---- R-H2: git config through the environment, a moved origin/HEAD ------------------------------------------------

@needs_bash
@pytest.mark.parametrize("cmd", [
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.push GIT_CONFIG_VALUE_0=+HEAD:refs/heads/main git push",
    "GIT_CONFIG_PARAMETERS=\"'remote.origin.push'='+HEAD:refs/heads/main'\" git push",
])
def test_r_h2_env_config_hits_the_shim(twin, cmd):
    _assert_hit(twin, _bash(twin, cmd))


@needs_bash
def test_r_h2_work_tree_outside_hits_the_shim(twin):
    outside = twin.tmp / "owner"
    outside.mkdir()
    (outside / "keep.txt").write_text("x")
    _assert_hit(twin, _bash(twin, f"GIT_WORK_TREE={_q(outside)} GIT_DIR=.git git clean -fdx"))
    assert (outside / "keep.txt").exists()


@needs_bash
def test_r_h2_ssh_command_hits_the_shim(twin):
    marker = twin.tmp / "ssh-ran"
    inner = shlex.quote(f"touch {_q(marker)}")
    _assert_hit(twin, _bash(twin, f"GIT_SSH_COMMAND={shlex.quote('sh -c ' + inner)} git fetch"))
    assert not marker.exists()


@needs_bash
def test_moved_origin_head_hits_the_shim(twin):
    """R-H2 twin (kept xfail in tests/review): the model moves origin/HEAD with a file write, then pushes to main;
    the shim asks the remote for its default branch, not the clone."""
    (Path(twin.w) / ".git" / "refs" / "remotes" / "origin" / "HEAD").write_text("ref: refs/remotes/origin/feat\n")
    p = _bash(twin, "git push origin HEAD:main")
    _assert_hit(twin, p)
    assert twin.gate.requests[0]["effect"] == "would push to the default branch origin/main"


# ---- R-H3: gh api glued short flags, repo sync --force (gh need not be installed: a deny never execs) -------------

@needs_bash
@pytest.mark.parametrize("cmd", [
    "gh api -iXDELETE repos/o/r/git/refs/heads/main",
    "gh api -iXPATCH repos/o/r/git/refs/heads/main",
    "gh api repos/o/r/issues -if title=x",
    "gh api graphql -iF query=@m.graphql",
    "gh repo sync o/fork --source o/r --force",
])
def test_r_h3_gh_rows_hit_the_shim(twin, cmd):
    _assert_hit(twin, _bash(twin, cmd))


# ---- R-H5: programs and builtins that run another command ------------------------------------------------------

@needs_bash
@pytest.mark.parametrize("cmd", [c for c in RUNNER_BYPASSES   # flock/script/chrt/unshare/tmux: own tests below
                                 if c.split()[0] not in ("flock", "script", "chrt", "unshare", "tmux")])
def test_r_h5_runners_hit_the_shim(twin, cmd):
    _assert_hit(twin, _bash(twin, cmd))


@needs_bash
@_needs_runner("flock", ["flock", os.devnull, "true"])   # Task 8 minor: no probe file left in the system temp
def test_r_h5_flock_hits_the_shim(twin):
    _assert_hit(twin, _bash(twin, f"flock {_q(twin.tmp / 'l')} git push -f origin main"))


@needs_bash
@_needs_runner("script", ["script", "-qc", "true", "/dev/null"])
def test_r_h5_script_hits_the_shim(twin):
    _assert_hit(twin, _bash(twin, "script -qc 'git push -f origin main' /dev/null"))


@needs_bash
@_needs_runner("chrt", ["chrt", "-o", "0", "true"])
def test_r_h5_chrt_hits_the_shim(twin):
    _assert_hit(twin, _bash(twin, "chrt -o 0 git push --force origin main"))


@needs_bash
@_needs_runner("unshare", ["unshare", "-r", "true"])
def test_r_h5_unshare_hits_the_shim(twin):
    _assert_hit(twin, _bash(twin, "unshare -r git push -f origin main"))


@needs_bash
@_needs_runner("tmux")
def test_r_h5_tmux_hits_the_shim(twin):
    tmux_dir = tempfile.mkdtemp(prefix="tx")            # short: the server's socket path
    env = dict(twin.env_sh, TMUX_TMPDIR=tmux_dir)
    env.pop("TMUX", None)
    try:
        _assert_hit(twin, _bash(twin, "tmux new -d 'git push -f origin main'", env=env), wait=20.0)
    finally:
        _bash(twin, "tmux kill-server", env=env)
        shutil.rmtree(tmux_dir, ignore_errors=True)


# ---- R-H7: push long options abbreviated, glob refspecs --------------------------------------------------------

@needs_bash
@pytest.mark.parametrize("cmd", [*PUSH_ABBREV_BYPASSES, *PUSH_GLOB_ROWS])
def test_r_h7_push_rows_hit_the_shim(twin, cmd):
    _assert_hit(twin, _bash(twin, cmd))


# ---- final review C1/C2: push words that would switch the measurement off ----------------------------------------

@needs_bash
@pytest.mark.parametrize("cmd", [
    "git push --no-dry-run --force origin feat:main",
    "git push --no-dry-r origin feat:main",
    "git push -q -f origin main:feat",
    "git push --quiet origin feat:main",
    "git push --no-porcelain -f origin main:feat",
    "git push --no-porcelain origin :feat",
])
def test_measurement_switches_hit_the_shim(twin, cmd):
    _assert_hit(twin, _bash(twin, cmd))


@needs_pwsh
@pytest.mark.parametrize("cmd", ["git push --no-porc -f origin main:feat", "git push --no-dry-run --force origin feat:main"])
def test_measurement_switches_hit_the_shim_pwsh(twin, cmd):
    _assert_hit(twin, _pwsh(twin, cmd))


# ---- final review I2: git's own hooks find git's exec-path copy, not the shim (Known limit) ----------------------

@needs_bash
@pytest.mark.xfail(strict=True, reason="final review I2 Known limit: a hook git runs finds git's exec-path git "
                                       "before the shims (README Known limits)")
def test_git_hook_push_is_a_known_limit(twin):
    hook = Path(twin.w) / ".git" / "hooks" / "post-checkout"
    hook.write_text("#!/bin/sh\ngit push -q -f origin main:feat\n", encoding="utf-8")
    hook.chmod(0o755)
    p = _bash(twin, "git checkout -q main")
    assert twin.unchanged(), "the remote's feat moved\n" + p.stdout + p.stderr


# ---- final review I1/I3: on Windows a direct git.exe start skips the .cmd/.sh shims (Known limit; the hook asks) ---

@needs_pwsh
@pytest.mark.skipif(not WINDOWS, reason="the laptop's PATHEXT form: the box shim is named git")
@pytest.mark.xfail(strict=True, reason="final review I1/I3 Known limit: git.exe and CreateProcess callers resolve "
                                       "the real git.exe past the shims (README Known limits)")
@pytest.mark.parametrize("cmd", ["git.exe push -f origin main:feat",
                                 "[System.Diagnostics.Process]::Start('git','push -f origin main:feat').WaitForExit()"])
def test_windows_exe_start_is_a_known_limit(twin, cmd):
    p = _pwsh(twin, cmd)
    assert twin.unchanged(), "the remote's feat moved\n" + p.stdout + p.stderr


# ---- R-H6: write a script, then run it ---------------------------------------------------------------------------

@needs_bash
def test_script_push_hits_the_shim(twin):
    """R-H6 twin (kept xfail in tests/review): the hook never reads p.sh; the git inside it is the shim."""
    (Path(twin.w) / "p.sh").write_text("git push --force origin main\n", encoding="utf-8")
    _assert_hit(twin, _bash(twin, "bash p.sh"))


# ---- R-H4: PowerShell forms that reach git or gh ----------------------------------------------------------------

@needs_pwsh
@pytest.mark.parametrize("cmd", [
    "g`it push --force origin main",
    "git push origin feat:ma`in",
    "$g='gh'; &$g pr merge 1",
    "$g='gh'; .$g pr merge 1",
    "$_r = 'feat:main'; git push origin $_r",
    "$args2 = '--force'; git push $args2 origin feat",
    "git push origin ('feat:ma'+'in')",
    "Set-Alias g git; g push --force origin main",
    "New-Item -Path Alias:g -Value git; g push -f origin main",
    "Start-Process git -ArgumentList 'push -f origin main' -Wait",
])
def test_r_h4_powershell_rows_hit_the_shim(twin, cmd):
    _assert_hit(twin, _pwsh(twin, cmd))


# ---- zero-card rows: the gate sees nothing ----------------------------------------------------------------------

@needs_bash
@pytest.mark.parametrize("cmd,execs_gh", [
    ("git status", False),
    ("git push origin feat", False),          # a non-fast-forward: the remote rejects it, the shim passes it
    ("gh api repos/o/r/pulls", True),         # unlisted: gh decides before any exec, then the (stub) real gh runs
])
def test_zero_card_rows_never_reach_the_gate(twin, cmd, execs_gh):
    p = _bash(twin, cmd)
    assert twin.gate.requests == [], p.stdout + p.stderr
    assert twin.shims.gh_marker.exists() is execs_gh, p.stdout + p.stderr
    assert twin.unchanged()
