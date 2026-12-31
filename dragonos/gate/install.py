"""Host-side setup of the git/gh gate (v0.13.2 Task 7): the shim scripts, their directory, the per-session env.

``install_shims`` writes ``git`` and ``gh`` (POSIX ``#!/bin/sh``) and, on Windows, ``git.cmd``/``gh.cmd``; each
runs ``<python> -I -m dragonos.gate.shim <tool> ...``. ``gated`` is the one question the runner asks at host start:
enabled, and the files exist and name the running interpreter (a stale install, or none, means the gate is off and
the hook's tables stay in charge: Review Focus 1). ``gate_env`` is what a session or lane gets on top of its
options: the shim directory first on ``PATH``, the listener's variables, and its own temp directory.
"""
from __future__ import annotations

import logging
import os
import stat
import sys
from pathlib import Path
from typing import Mapping

from dragonos.config import Config, lanes_root

log = logging.getLogger("dragonos.gate")

TOOLS = ("git", "gh")


def shim_dir(cfg: Config) -> Path:
    return lanes_root(cfg) / "gate" / "bin"


def state_dir(cfg: Config) -> Path:
    """Where the listeners keep their socket files."""
    return lanes_root(cfg) / "gate" / "run"


def _posix_script(python: str, tool: str) -> str:
    return f'#!/bin/sh\nexec "{Path(python).as_posix()}" -I -m dragonos.gate.shim {tool} "$@"\n'


def _cmd_script(python: str, tool: str) -> str:
    return f'@"{python}" -I -m dragonos.gate.shim {tool} %*\r\n'


def _scripts(python: str, windows: bool) -> dict[str, str]:
    out = {t: _posix_script(python, t) for t in TOOLS}
    if windows:
        out.update({f"{t}.cmd": _cmd_script(python, t) for t in TOOLS})
    return out


def install_shims(dir: Path, python: str, windows: bool) -> Path:
    """Write the shim scripts into ``dir`` (made if missing) and return it. Rewrites a file only when it differs."""
    dir = Path(dir)
    dir.mkdir(parents=True, exist_ok=True)
    for name, text in _scripts(python, windows).items():
        path = dir / name
        try:
            if path.read_bytes() == text.encode("utf-8"):
                continue
        except OSError:
            pass
        path.write_bytes(text.encode("utf-8"))   # bytes: the .cmd keeps its CRLF
        if not name.endswith(".cmd"):
            path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return dir


def gated(cfg: Config) -> bool:
    """True when the gate is enabled and the shim files exist and name the running interpreter; otherwise
    False (one log line says why when it is enabled)."""
    if not cfg.gate.enabled:
        return False
    d = shim_dir(cfg)
    windows = sys.platform == "win32"
    for name, text in _scripts(sys.executable, windows).items():
        try:
            have = (d / name).read_bytes()
        except OSError:
            log.warning("gate: off: %s is missing from %s", name, d)
            return False
        if have != text.encode("utf-8"):
            log.warning("gate: off: %s in %s does not name %s", name, d, sys.executable)
            return False
    return True


def session_tmp(cfg: Config, rid: str) -> Path:
    """``<lanes home>/tmp/<rid>``, created 0700: a session's or lane's own temp dir (S-9), never the shared one."""
    path = lanes_root(cfg) / "tmp" / rid
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path


def gate_env(cfg: Config, rid: str, gate_vars: Mapping[str, str], *, gate_on: bool | None = None,
             base_path: str | None = None) -> dict[str, str]:
    """The env a session or lane gets: ``PATH`` with the shim directory first when gated, the listener's
    ``gate_vars`` (``GateServer.open``), and ``TMPDIR``/``TEMP``/``TMP`` = this rid's own temp dir."""
    env: dict[str, str] = {}
    if gate_on is None:
        gate_on = gated(cfg)
    if gate_on:
        path = base_path if base_path is not None else os.environ.get("PATH", "")
        env["PATH"] = str(shim_dir(cfg)) + (os.pathsep + path if path else "")
    env.update(gate_vars)
    tmp = str(session_tmp(cfg, rid))
    env.update({"TMPDIR": tmp, "TEMP": tmp, "TMP": tmp})
    return env


def laptop_git_env(cfg: Config, gh_path: str) -> dict[str, str]:
    """Laptop sessions only (V-3): the PAT file's content as ``GH_TOKEN`` and gh as git's credential helper.
    ``{}`` when ``sessions.laptop_pat_file`` is unset or unreadable (then the owner's own login stays)."""
    pat = cfg.sessions.laptop_pat_file
    if pat is None:
        return {}
    try:
        token = Path(pat).read_text(encoding="utf-8").strip()
    except OSError as e:
        log.warning("gate: laptop_pat_file unreadable: %s", type(e).__name__)
        return {}
    if not token:
        return {}
    return {"GH_TOKEN": token, **cred_helper_env(gh_path)}


def cred_helper_values(gh_path: str) -> tuple[str, str]:
    return ("", f'!"{Path(gh_path).as_posix()}" auth git-credential')


def cred_helper_env(gh_path: str) -> dict[str, str]:
    first, second = cred_helper_values(gh_path)
    return {"GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": first,
            "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": second}
