"""v0.13.2 Task 5: the wire format, the socket client and the git/gh shim entry point.

``run_shim`` runs ``shim.main`` in a child Python (``-I``, the worktree's package first on ``sys.path``) so the exec
of the real git is real. The repo (in a folder with a space in its name, Review Focus 5) has a bare remote with
``main`` = A-M and ``feat`` = A-B; the clone ``w`` is on ``main`` = A-M-C, its ``feat`` = A-E (diverged), so
``push -f origin feat:main`` is a forced update of the remote's default branch.
"""
import hashlib
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragonos.gate import client, protocol, shim
from dragonos.gate.effects import NO_GATE_TEXT, PENDING_TEXT, UNREACHABLE_TEXT, Effect
from tests.gate.fakegate import FakeGate

ROOT = str(Path(__file__).resolve().parents[2])
_ID = ["-c", "user.email=r@x", "-c", "user.name=r"]
_BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); from dragonos.gate import shim; "
         "sys.exit(shim.main(sys.argv[2], sys.argv[3:]))")
_GATE_VARS = (protocol.ENV_GATE, protocol.ENV_KEY, protocol.ENV_BIN, protocol.ENV_WAIT, protocol.ENV_FOLDER,
              protocol.ENV_ROOTS, "DRAGONOS_SESSION", "DRAGONOS_LANE")
FORCE_MAIN = ["push", "-f", "origin", "feat:main"]


def _git(*a, cwd):
    return subprocess.run(["git", *_ID, *a], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _rev(remote, ref):
    return subprocess.run(["git", "rev-parse", ref], cwd=remote, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in _GATE_VARS:
        monkeypatch.delenv(name, raising=False)
    base = tmp_path / "with space"
    base.mkdir()
    remote, work = base / "remote.git", base / "w"
    _git("init", "-q", "--bare", "-b", "main", str(remote), cwd=base)
    _git("clone", "-q", str(remote), str(work), cwd=base)
    _git("config", "user.email", "r@x", cwd=work)
    _git("config", "user.name", "r", cwd=work)
    _git("commit", "-q", "--allow-empty", "-m", "A", cwd=work)
    _git("push", "-q", "origin", "main", cwd=work)
    _git("checkout", "-qb", "feat", cwd=work)
    _git("commit", "-q", "--allow-empty", "-m", "B", cwd=work)
    _git("push", "-q", "origin", "feat", cwd=work)
    _git("checkout", "-q", "main", cwd=work)
    _git("commit", "-q", "--allow-empty", "-m", "M", cwd=work)
    _git("push", "-q", "origin", "main", cwd=work)
    _git("remote", "set-head", "origin", "main", cwd=work)
    _git("commit", "-q", "--allow-empty", "-m", "C", cwd=work)
    _git("branch", "-f", "feat", "main~2", cwd=work)
    _git("checkout", "-q", "feat", cwd=work)
    _git("commit", "-q", "--allow-empty", "-m", "E", cwd=work)
    _git("checkout", "-q", "main", cwd=work)
    main0, feat0 = _rev(remote, "main"), _rev(remote, "feat")
    return SimpleNamespace(
        base=str(base), w=str(work), remote=str(remote),
        remote_main_unchanged=lambda: _rev(remote, "main") == main0,
        remote_main_moved=lambda: _rev(remote, "main") != main0,
        remote_feat=lambda: _rev(remote, "feat"), feat0=feat0)


@pytest.fixture
def fakegate():
    # Windows Pythons have no AF_UNIX: the laptop's transport is tcp (spec "Raising the card")
    g = FakeGate("unix" if hasattr(socket, "AF_UNIX") else "tcp")
    yield g
    g.close()


@pytest.fixture
def fakegate_tcp():
    g = FakeGate("tcp")
    yield g
    g.close()


def run_shim(tool, argv, gate=None, key="", wait_s=None, capture=False, cwd=None, env=None, shim_bin=None):
    """Run the shim in a child Python. ``gate``: a FakeGate, an endpoint string, or None (no DRAGONOS_GATE)."""
    e = {k: v for k, v in os.environ.items() if k.upper() not in _GATE_VARS}
    if isinstance(gate, FakeGate):
        e[protocol.ENV_GATE] = gate.endpoint
    elif gate is not None:
        e[protocol.ENV_GATE] = gate
    if key:
        e[protocol.ENV_KEY] = key
    if wait_s is not None:
        e[protocol.ENV_WAIT] = str(wait_s)
    if shim_bin is not None:
        e[protocol.ENV_BIN] = shim_bin
    e["DRAGONOS_SESSION"] = "S-test"
    e.update(env or {})
    p = subprocess.run([sys.executable, "-I", "-c", _BOOT, ROOT, tool, *argv], cwd=cwd or _CWD[0], env=e,
                       capture_output=True, text=True, timeout=60)
    return (p.returncode, p.stderr) if capture else p.returncode


_CWD = [os.getcwd()]


@pytest.fixture(autouse=True)
def _cwd_is_repo(request):
    if "repo" in request.fixturenames:
        _CWD[0] = request.getfixturevalue("repo").w
    yield
    _CWD[0] = os.getcwd()


# ---- the brief's tests ----------------------------------------------------------------------------------------

def test_unlisted_never_touches_the_socket(repo, fakegate):
    assert run_shim("git", ["status"], gate=fakegate) == 0 and fakegate.requests == []


def test_listed_deny_exits_1_with_reason(repo, fakegate):
    fakegate.decision = ("deny", "owner denied in the desk")
    code, err = run_shim("git", FORCE_MAIN, gate=fakegate, capture=True)
    assert code == 1 and "owner denied in the desk" in err and repo.remote_main_unchanged()


def test_listed_without_gate_env_is_denied(repo):
    code, err = run_shim("git", FORCE_MAIN, gate=None, capture=True)
    assert code == 1 and "no gate: run this from the session's shell" in err


def test_dead_socket_is_unreachable(repo, tmp_path):
    code, err = run_shim("git", FORCE_MAIN, gate=str(tmp_path / "x.sock"), capture=True)
    assert code == 1 and "gate unreachable; retry in a minute" in err


def test_pending_exits_75(repo, fakegate):
    fakegate.decision = ("pending", "")
    assert run_shim("git", FORCE_MAIN, gate=fakegate, wait_s=0.2) == 75


def test_allow_execs_real_git(repo, fakegate):
    fakegate.decision = ("allow", "")
    assert run_shim("git", FORCE_MAIN, gate=fakegate) == 0 and repo.remote_main_moved()


def test_real_binary_missing_is_127(tmp_path):
    assert shim.find_real("git", str(tmp_path), str(tmp_path)) is None


def test_tcp_transport_sends_the_key(repo, fakegate_tcp):
    run_shim("git", FORCE_MAIN, gate=fakegate_tcp, key="k1")
    assert len(fakegate_tcp.requests) == 1, "the listed push never reached the tcp gate"
    assert fakegate_tcp.requests[0]["key"] == "k1"


# ---- the rest of the flow ---------------------------------------------------------------------------------------

def test_copy_is_exact():
    assert (protocol.EXIT_PENDING, protocol.EXIT_DENIED, protocol.EXIT_NOT_FOUND) == (75, 1, 127)
    assert (protocol.ENV_GATE, protocol.ENV_KEY, protocol.ENV_BIN) == (
        "DRAGONOS_GATE", "DRAGONOS_GATE_KEY", "DRAGONOS_GATE_BIN")
    assert protocol.DEFAULT_WAIT_S == 540


def test_pending_exact_copy_and_no_reply_within_the_wait(repo, fakegate):
    fakegate.delay = None                                    # the host holds the card past the wait
    code, err = run_shim("git", FORCE_MAIN, gate=fakegate, wait_s=0.3, capture=True)
    assert code == 75 and PENDING_TEXT in err and repo.remote_main_unchanged()


def test_unreachable_and_no_gate_copy_are_the_constants(repo, tmp_path):
    assert NO_GATE_TEXT in run_shim("git", FORCE_MAIN, capture=True)[1]
    assert UNREACHABLE_TEXT in run_shim("git", FORCE_MAIN, gate="tcp:127.0.0.1:1", capture=True)[1]


def test_request_carries_the_effect_and_porcelain_fingerprint(repo, fakegate):
    run_shim("git", FORCE_MAIN, gate=fakegate)
    (req,) = fakegate.requests
    assert req["v"] == 1 and req["sid"] == "S-test" and req["tool"] == "git" and req["argv"] == FORCE_MAIN
    assert os.path.normcase(req["cwd"]) == os.path.normcase(repo.w)
    assert req["rule"] == "git-push" and req["effect"].startswith("would force-update origin/main")
    dry = subprocess.run(["git", "push", "--dry-run", "--porcelain", "--no-verify", "-f", "origin", "feat:main"],
                         cwd=repo.w, capture_output=True, text=True).stdout
    assert req["fingerprint"] == hashlib.sha256("\n".join(dry.splitlines()).encode()).hexdigest()


def test_feature_push_is_unlisted_and_lands(repo, fakegate):
    _git("checkout", "-q", "-b", "topic", cwd=repo.w)
    assert run_shim("git", ["push", "-q", "origin", "topic"], gate=fakegate) == 0
    assert fakegate.requests == [] and _rev(repo.remote, "topic")


def test_push_without_upstream_shows_gits_own_message(repo, fakegate):
    """Review Focus 4: the dry run's "no upstream" usage error passes, so the real git prints its message."""
    _git("checkout", "-q", "-b", "lonely", cwd=repo.w)
    code, err = run_shim("git", ["push"], gate=fakegate, capture=True)
    assert code == 128 and "has no upstream branch" in err and fakegate.requests == []


def test_argv_effect_is_asked_without_a_dry_run(repo, fakegate):
    code, err = run_shim("git", ["remote", "set-url", "origin", "https://example.invalid/x"], gate=fakegate,
                         capture=True)
    assert code == 1 and fakegate.requests[0]["rule"] == "git-remote"
    assert fakegate.requests[0]["fingerprint"] == hashlib.sha256(b"git remote set-url").hexdigest()


def test_local_remote_inside_the_folder_passes(repo, fakegate):
    """V-1: the bare remote sits inside DRAGONOS_GATE_FOLDER, so even a force onto main passes ungated."""
    assert run_shim("git", FORCE_MAIN, gate=fakegate, env={protocol.ENV_FOLDER: repo.base}) == 0
    assert fakegate.requests == [] and repo.remote_main_moved()


def test_local_remote_inside_a_root_passes(repo, fakegate):
    env = {protocol.ENV_FOLDER: repo.w, protocol.ENV_ROOTS: os.pathsep.join(["", repo.remote])}
    assert run_shim("git", FORCE_MAIN, gate=fakegate, env=env) == 0 and fakegate.requests == []


def test_relative_remote_resolves_from_the_top_level_not_the_cwd(repo, fakegate):
    """Fix round 1: git reads ``../remote.git`` from the work tree's top level. Run from ``w/sub`` it reaches the
    sibling bare remote outside the folder ``w``; read from the cwd it would look inside ``w`` and pass."""
    _git("remote", "set-url", "origin", "../remote.git", cwd=repo.w)
    sub = Path(repo.w) / "sub"
    sub.mkdir()
    code, _ = run_shim("git", FORCE_MAIN, gate=fakegate, cwd=str(sub), env={protocol.ENV_FOLDER: repo.w},
                       capture=True)
    assert code == 1 and len(fakegate.requests) == 1 and repo.remote_main_unchanged()
    assert fakegate.requests[0]["effect"].startswith("would force-update origin/main")


def test_relative_remote_inside_the_folder_still_passes(repo, fakegate):
    _git("remote", "set-url", "origin", "../remote.git", cwd=repo.w)
    sub = Path(repo.w) / "sub"
    sub.mkdir()
    assert run_shim("git", FORCE_MAIN, gate=fakegate, cwd=str(sub), env={protocol.ENV_FOLDER: repo.base}) == 0
    assert fakegate.requests == [] and repo.remote_main_moved()


@pytest.mark.parametrize("url,rel", [("../r.git", True), ("r.git", True), ("sub/r.git", True),
                                     ("/abs/r.git", False), ("~/r.git", False), ("git@host:o/r.git", False),
                                     ("https://h/o/r", False), ("file:///x/r", False), ("ext::sh -c x", False),
                                     ("C:/x/r.git", False)])
def test_relative_url(url, rel):
    assert shim._relative_url(url) is rel


def test_folder_defaults_to_the_cwd(repo, fakegate):
    """No DRAGONOS_GATE_FOLDER: the cwd is the folder, the sibling bare remote is outside, the push is listed."""
    run_shim("git", FORCE_MAIN, gate=fakegate)
    assert len(fakegate.requests) == 1


def _fake_tool_dir(tmp_path, tool, marker):
    """A directory holding a ``tool`` that only leaves ``marker`` behind and fails (stands in for the shim dir)."""
    d = tmp_path / "shim bin"
    d.mkdir(exist_ok=True)
    if os.name == "nt":
        (d / f"{tool}.cmd").write_text(f'@echo x> "{marker}"\r\n@exit /b 9\r\n')
    else:
        p = d / tool
        p.write_text(f'#!/bin/sh\necho x > "{marker}"\nexit 9\n')
        p.chmod(0o755)
    return str(d)


def test_dry_run_and_exec_skip_the_shim_dir(repo, fakegate, tmp_path):
    """Ledger binding: measure_push gets the real git; the shim dir first on PATH is never run."""
    marker = tmp_path / "ran"
    d = _fake_tool_dir(tmp_path, "git", marker)
    fakegate.decision = ("allow", "")
    env = {"PATH": d + os.pathsep + os.environ["PATH"]}
    assert run_shim("git", FORCE_MAIN, gate=fakegate, env=env, shim_bin=d) == 0
    assert len(fakegate.requests) == 1 and repo.remote_main_moved() and not marker.exists()


def test_real_missing_after_the_shim_dir_is_127_with_the_path(repo, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    code, err = run_shim("git", ["status"], capture=True, env={"PATH": str(empty)}, shim_bin=str(empty))
    assert code == 127 and str(empty) in err


# ---- gh -----------------------------------------------------------------------------------------------------------

def test_gh_create_is_denied_without_asking(fakegate, tmp_path):
    code, err = run_shim("gh", ["repo", "create", "x"], gate=fakegate, capture=True, cwd=str(tmp_path))
    assert code == 1 and "gh repo create is not allowed" in err and fakegate.requests == []


def test_gh_listed_is_asked_before_any_exec(fakegate, tmp_path):
    """gh need not be installed: a deny never execs."""
    fakegate.decision = ("deny", "no merging today")
    code, err = run_shim("gh", ["pr", "merge", "3"], gate=fakegate, capture=True, cwd=str(tmp_path),
                         env={"PATH": str(tmp_path)})
    assert code == 1 and "no merging today" in err
    assert fakegate.requests[0]["tool"] == "gh" and fakegate.requests[0]["rule"] == "gh"


def test_gh_unlisted_with_no_gh_is_127_and_no_request(fakegate, tmp_path):
    code, _ = run_shim("gh", ["api", "repos/o/r/pulls"], gate=fakegate, capture=True, cwd=str(tmp_path),
                       env={"PATH": str(tmp_path)})
    assert code == 127 and fakegate.requests == []


# ---- find_real ----------------------------------------------------------------------------------------------------

def _exe(d: Path, tool: str) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / (tool + (".exe" if os.name == "nt" else ""))
    p.write_bytes(b"\0" * 8192)                               # bigger than a shim script
    p.chmod(0o755)
    return p


def test_find_real_skips_the_shim_dir(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _exe(a, "git")
    real = _exe(b, "git")
    path = os.pathsep.join([str(a), str(b)])
    assert os.path.normcase(shim.find_real("git", path, str(a))) == os.path.normcase(str(real))


def test_find_real_skips_a_shim_script_elsewhere(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    s = a / ("git.cmd" if os.name == "nt" else "git")
    s.write_text('"python" -I -m dragonos.gate.shim git "$@"\n')
    s.chmod(0o755)
    real = _exe(b, "git")
    path = os.pathsep.join([str(a), str(b)])
    assert os.path.normcase(shim.find_real("git", path, "")) == os.path.normcase(str(real))


def test_find_real_skips_empty_entries(tmp_path, monkeypatch):
    _exe(tmp_path, "git")
    monkeypatch.chdir(tmp_path)
    assert shim.find_real("git", os.pathsep, "") is None


@pytest.mark.skipif(os.name != "nt", reason="PATHEXT is Windows-only")
def test_find_real_uses_pathext_on_windows(tmp_path, monkeypatch):
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.CMD")
    (tmp_path / "git").write_bytes(b"\0" * 8192)               # extensionless: not runnable on Windows
    cmd = tmp_path / "git.cmd"
    cmd.write_bytes(b"\0" * 8192)
    assert os.path.normcase(shim.find_real("git", str(tmp_path), "")) == os.path.normcase(str(cmd))


@pytest.mark.skipif(os.name == "nt", reason="the execute bit is POSIX")
def test_find_real_needs_the_execute_bit(tmp_path):
    p = _exe(tmp_path, "git")
    p.chmod(0o644)
    assert shim.find_real("git", str(tmp_path), "") is None


# ---- protocol and client ----------------------------------------------------------------------------------------

def test_request_line_round_trips():
    line = protocol.request("S-1", "k", "git", ["push", "x\udcff"], "/f", Effect("git-push", "would delete o/x"),
                            "ab")
    assert line.endswith(b"\n") and line.count(b"\n") == 1
    body = protocol.parse_request(line.rstrip(b"\n"))
    assert set(body) == {"v", "sid", "key", "tool", "argv", "cwd", "effect", "rule", "fingerprint"}
    assert body["argv"] == ["push", "x\udcff"] and body["rule"] == "git-push" and body["effect"] == "would delete o/x"


def test_parse_reply():
    assert protocol.parse_reply(protocol.reply("deny", "r", "bypass").rstrip()) == protocol.Reply("deny", "r", "bypass")
    assert protocol.parse_reply(b'{"decision":"allow"}') == protocol.Reply("allow", "", "")
    for bad in (b"", b"[]", b'{"decision":"maybe"}', b"\xff"):
        with pytest.raises(ValueError):
            protocol.parse_reply(bad)


def test_client_host_closing_without_a_reply_is_unreachable():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def serve():
        c, _ = srv.accept()
        c.recv(4096)
        c.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        with pytest.raises(client.GateUnreachable):
            client.ask(f"tcp:127.0.0.1:{srv.getsockname()[1]}", "", b"{}\n", 5)
    finally:
        t.join(2)
        srv.close()


def test_client_garbage_reply_is_unreachable(fakegate_tcp, monkeypatch):
    monkeypatch.setattr(protocol, "reply", lambda *a: b"not json\n")
    with pytest.raises(client.GateUnreachable):
        client.ask(fakegate_tcp.endpoint, "", protocol.request("S", "", "git", [], "/", Effect("gh", "x"), ""), 5)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no AF_UNIX on this Python")
def test_unix_transport(repo):
    g = FakeGate("unix", ("deny", "unix says no"))
    try:
        code, err = run_shim("git", FORCE_MAIN, gate=g, capture=True)
        assert code == 1 and "unix says no" in err and g.requests[0]["key"] == ""
    finally:
        g.close()


@pytest.mark.skipif(hasattr(socket, "AF_UNIX"), reason="this Python has AF_UNIX")
def test_unix_endpoint_without_af_unix_is_unreachable():
    with pytest.raises(client.GateUnreachable):
        client.ask("/tmp/x.sock", "", b"{}\n", 1)
