"""The git/gh shim entry point (spec "Mechanism", "Failure modes"; rulings V-1, V-4, V-6, V-20).

``python -I -m dragonos.gate.shim git|gh <argv...>``, run by the shim scripts Task 7 writes. Flow: decide (the
pure deciders, then the push dry run) -> unlisted: exec the real binary -> listed with no ``DRAGONOS_GATE``: deny
with ``NO_GATE_TEXT`` -> ask the host -> allow: exec the real binary with the env unchanged; deny: the reason, exit
1; pending (no answer in the wait): ``PENDING_TEXT``, exit 75; unreachable: ``UNREACHABLE_TEXT``, exit 1. ``gh repo
create`` is denied without asking. The real binary is the first ``git``/``gh`` on PATH after the shim directory
(``DRAGONOS_GATE_BIN``); missing: exit 127 with the PATH searched.

Order for a push (ledger binding): ``decide_git_argv`` first; only when it passes does ``measure_push`` run, with
``git=<the real git>`` so the dry run never re-enters the shim. A dry run that fails with git's own "no upstream"
usage error passes (``push_effect`` returns None) and the real git prints its message.

The session folder and roots for the path checks and V-1's local remotes come from ``DRAGONOS_GATE_FOLDER`` and
``DRAGONOS_GATE_ROOTS`` (set by the host); without them the folder is the cwd and there are no extra roots.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys

from dragonos.gate import protocol as P
from dragonos.gate.effects import NO_GATE_TEXT, PENDING_TEXT, UNREACHABLE_TEXT, Effect

_SNIFF = 4096                         # a shim script is small; a real git or gh never is


def _norm_dir(d: str) -> str:
    try:
        d = os.path.realpath(d)
    except (OSError, ValueError):
        pass
    return os.path.normcase(os.path.normpath(d))


def _is_shim_script(path: str) -> bool:
    """A small file that runs this module: a shim on PATH under another directory (``DRAGONOS_GATE_BIN`` unset or
    wrong). Skipped, so the shim never execs itself in a loop."""
    try:
        if os.path.getsize(path) >= _SNIFF:
            return False
        with open(path, "rb") as f:
            return b"dragonos.gate.shim" in f.read(_SNIFF)
    except OSError:
        return False


def find_real(tool: str, path: str, shim_dir: str) -> str | None:
    """The first ``tool`` on ``path`` (``os.pathsep``-separated) outside ``shim_dir``: on Windows each ``PATHEXT``
    extension in turn (an extensionless file is not runnable there); on POSIX an executable regular file. Empty
    entries (the cwd) are skipped, and so is any file that is a shim script."""
    skip = _norm_dir(shim_dir) if shim_dir else None
    if os.name == "nt":
        exts = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
        names = [tool] if os.path.splitext(tool)[1].upper() in {e.upper() for e in exts} else [tool + e for e in exts]
    else:
        names = [tool]
    for d in path.split(os.pathsep):
        d = d.strip().strip('"')
        if not d or (skip is not None and _norm_dir(d) == skip):
            continue
        for name in names:
            cand = os.path.join(d, name)
            if os.path.isfile(cand) and (os.name == "nt" or os.access(cand, os.X_OK)) and not _is_shim_script(cand):
                return cand
    return None


def _err(text: str) -> None:
    sys.stderr.write(text.rstrip("\n") + "\n")
    sys.stderr.flush()


def _find_or_report(tool: str, env: dict[str, str]) -> str | None:
    """``find_real`` on the env's PATH after the shim dir; when missing, the 127 message (with the PATH searched)."""
    path = env.get("PATH", os.defpath)
    real = find_real(tool, path, env.get(P.ENV_BIN, ""))
    if real is None:
        _err(f"{tool}: the real {tool} was not found on PATH after the gate's shims; searched: {path}")
    return real


def _exec_real(tool: str, argv: list[str], env: dict[str, str], real: str | None = None) -> int:
    real = real or _find_or_report(tool, env)
    if real is None:
        return P.EXIT_NOT_FOUND
    return _run_real(real, argv, env)


def _run_real(real: str, argv: list[str], env: dict[str, str]) -> int:
    """Exec ``real`` with ``argv`` and the env unchanged. POSIX: ``os.execve`` (never returns); Windows has no exec
    that keeps the console and the exit code, so the child runs and its code is returned."""
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name == "nt":
        # a git.cmd/gh.cmd found as the real binary would re-parse argv through cmd.exe (metacharacters in argv);
        # git and gh ship as .exe, so in practice ``real`` is an .exe and CreateProcess passes argv as quoted.
        try:
            return subprocess.run([real, *argv], env=env).returncode
        except OSError as exc:
            _err(f"{real}: {exc}")
            return P.EXIT_NOT_FOUND
    try:
        os.execve(real, [real, *argv], env)
    except OSError as exc:
        _err(f"{real}: {exc}")
        return P.EXIT_NOT_FOUND
    return P.EXIT_NOT_FOUND                               # not reached


def _paths(env: dict[str, str], cwd: str):
    from dragonos.lanes.modes import _Paths
    folder = env.get(P.ENV_FOLDER) or cwd
    roots = [r for r in env.get(P.ENV_ROOTS, "").split(os.pathsep) if r]
    return _Paths(folder, roots)


_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def _relative_url(url: str) -> bool:
    """A remote URL git reads as a path relative to the repository (not a scheme, scp-like, absolute or ``~``)."""
    if not url or _SCHEME.match(url) or url[0] in "/\\~" or os.path.isabs(url) or re.match(r"^[A-Za-z]:", url):
        return False
    head = re.split(r"[/\\]", url, maxsplit=1)[0]
    return ":" not in head                               # host:path is scp-like ssh; ``x::y`` a transport


def _remote_base(real: str, globals_: list[str], cwd: str, env: dict[str, str]) -> str | None:
    """The directory git resolves a relative remote path from: the work tree's top level (git moves there before
    a push), or the git dir in a bare repository. None when git cannot say (the remote then counts as not local)."""
    run_env = dict(env, GIT_TERMINAL_PROMPT="0")
    for args in (["rev-parse", "--show-toplevel"], ["rev-parse", "--absolute-git-dir"]):
        try:
            p = subprocess.run([real, *globals_, *args], cwd=cwd, env=run_env, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        out = p.stdout.strip()
        if p.returncode == 0 and out:
            return out
    return None


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def _decide_git(argv: list[str], cwd: str, env: dict[str, str]
                ) -> tuple[Effect | None, str, int | None, str | None]:
    """(effect, fingerprint, exit code to return now or None, the real git when a push already found it). The
    fingerprint is sha256 of the dry run's porcelain lines for a measured push (V-4), else of the effect text."""
    from dragonos.gate import gitshim
    paths = _paths(env, cwd)
    effect = gitshim.decide_git_argv(argv, cwd, env, paths)
    if effect is not None:
        return effect, _sha(effect.text), None, None
    globals_, sub, _ = gitshim.split_globals(argv)
    if sub != "push":
        return None, "", None, None
    real = _find_or_report("git", env)
    if real is None:
        return None, "", P.EXIT_NOT_FOUND, None
    result = gitshim.measure_push(argv, cwd, env, git=real)
    base: list[str | None] = []

    def remote_ok(url: str) -> bool:
        if not _relative_url(url):
            return not gitshim.is_local_remote(url, paths, cwd)
        if not base:
            base.append(_remote_base(real, globals_, cwd, env))
        return base[0] is None or not gitshim.is_local_remote(url, paths, base[0])

    effect = gitshim.push_effect(result, remote_ok)
    if effect is None:
        return None, "", None, real
    lines = "\n".join(result.porcelain.splitlines())
    return effect, _sha(lines if lines else effect.text), None, real


def _wait_s(env: dict[str, str]) -> float:
    try:
        w = float(env.get(P.ENV_WAIT, ""))
    except ValueError:
        return P.DEFAULT_WAIT_S
    return w if 0 < w < float("inf") else P.DEFAULT_WAIT_S


def main(tool: str, argv: list[str]) -> int:
    """Run the shim for ``tool`` (``git`` or ``gh``) with ``argv`` (without the tool word); the exit code."""
    env = dict(os.environ)
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = env.get("PWD", ".")
    if tool == "gh":
        from dragonos.gate.ghshim import decide_gh
        effect, real = decide_gh(argv), None
        fingerprint = _sha(effect.text) if effect else ""
        if effect is not None and effect.rule == "gh-create":
            _err(effect.text)
            return P.EXIT_DENIED
    elif tool == "git":
        effect, fingerprint, code, real = _decide_git(argv, cwd, env)
        if code is not None:
            return code
    else:
        _err(f"dragonos.gate.shim: unknown tool {tool!r} (git or gh)")
        return 2
    if effect is None:
        return _exec_real(tool, argv, env, real)
    endpoint = env.get(P.ENV_GATE, "")
    if not endpoint:
        _err(NO_GATE_TEXT)
        return P.EXIT_DENIED
    from dragonos.gate.client import GateUnreachable, ask
    key = env.get(P.ENV_KEY, "")
    sid = env.get("DRAGONOS_SESSION") or env.get("DRAGONOS_LANE") or ""
    payload = P.request(sid, key, tool, argv, cwd, effect, fingerprint)
    try:
        answer = ask(endpoint, key, payload, _wait_s(env))
    except GateUnreachable:
        _err(UNREACHABLE_TEXT)
        return P.EXIT_DENIED
    if answer.decision == "allow":
        return _exec_real(tool, argv, env, real)
    if answer.decision == "pending":
        _err(PENDING_TEXT)
        return P.EXIT_PENDING
    _err(answer.reason or f"{tool}: denied by the gate ({effect.text})")
    return P.EXIT_DENIED


def _cli(args: list[str]) -> int:
    if not args or args[0] not in ("git", "gh"):
        _err("usage: python -I -m dragonos.gate.shim git|gh [args...]")
        return 2
    return main(args[0], args[1:])


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
