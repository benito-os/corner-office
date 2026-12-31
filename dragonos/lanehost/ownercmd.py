"""The owner-command card's runner on the laptop (hook v3 H-R1, V-8).

The owner typed one command on the phone or desk and confirmed it (the card-only floor); serve queued it for the
laptop lane host as ``owner-command`` work. It runs here as ``pwsh -NoLogo -NoProfile -NonInteractive -Command
<command>`` in the chosen folder, under the lane host's own environment (the owner's Windows login, Task
Scheduler): no Claude client, no hook, no gate (the git/gh shim directory is never on its ``PATH``). The output
(stdout and stderr together) comes back as its last ``TAIL_LINES`` lines, at most ``TAIL_BYTES``, with every
credential-shaped string (``leakpatterns.token_hits``) and every bearer or ``token=`` value (``desk.redact``)
masked: ``gh auth status -t`` prints a token.
"""
from __future__ import annotations

import collections
import os
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from dragonos.desk.redact import redact
from dragonos.leakpatterns import token_hits

SHELL = ("pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command")   # V-8
TIMEOUT_S = 600            # 10 min (spec H-R1)
TAIL_LINES = 200           # the card's thread: the last 200 lines ...
TAIL_BYTES = 8 * 1024      # ... at most 8 kB
LINE_CAP = TAIL_BYTES      # one line kept at most this long while reading (a line with no end)
READ_JOIN_S = 5            # after the exit or the kill: how long the reader may finish
MASK = "***"
LONG_LINE = f"[a line over {LINE_CAP // 1024} kB left out]"


@dataclass
class OwnerResult:
    code: int | None       # the exit code; None when it timed out
    tail: str              # the last lines, capped and redacted
    timed_out: bool = False


def timeout_line(timeout_s: int) -> str:
    return f"timed out after {timeout_s} s"


def end_line(result: OwnerResult, timeout_s: int = TIMEOUT_S) -> str:
    """The card's closing line: ``exit <code>`` or ``timed out after <n> s``."""
    return timeout_line(timeout_s) if result.timed_out else f"exit {result.code}"


def clean(text: str) -> str:
    """``text`` with every ``token_hits`` match and every bearer / ``token=`` value masked."""
    for hit in sorted(set(token_hits(text)), key=len, reverse=True):
        text = text.replace(hit, MASK)
    return redact(text)


def cap_tail(lines, max_lines: int = TAIL_LINES, max_bytes: int = TAIL_BYTES) -> str:
    """The last ``max_lines`` of ``lines`` (each cleaned already) joined, then cut from the front to ``max_bytes``
    of UTF-8 at a line start: the line the byte cut lands in is dropped whole (fix r1: a cut never leaves the
    bare suffix of a masked value)."""
    text = "\n".join(list(lines)[-max_lines:])
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    cut = data[-max_bytes:]
    if data[-max_bytes - 1:-max_bytes] != b"\n":   # the cut is inside a line: that line goes
        nl = cut.find(b"\n")
        cut = cut[nl + 1:] if nl >= 0 else b""
    return cut.decode("utf-8", errors="ignore")


class _Lines:
    """The reader's keep: the last ``TAIL_LINES`` lines, each cleaned whole (``clean``) once it ends. A line over
    ``LINE_CAP`` bytes is never cut into pieces (a piece could hold half a token): it is kept as
    ``LONG_LINE``."""

    def __init__(self) -> None:
        self.lines: collections.deque[str] = collections.deque(maxlen=TAIL_LINES)
        self._buf = b""
        self._long = False
        self._lock = threading.Lock()   # the reader may still run when the result is taken (a held pipe)

    def feed(self, piece: bytes) -> None:
        """One ``readline(LINE_CAP)`` piece (a whole line, or part of one without its end)."""
        if not self._long:
            self._buf += piece
            if len(self._buf) > LINE_CAP:
                self._buf, self._long = b"", True
        if piece.endswith(b"\n"):
            self.end()

    def end(self) -> None:
        """The line in hand is over (its newline, or the output's end)."""
        line = LONG_LINE if self._long else \
            clean(self._buf.decode("utf-8", errors="replace").rstrip("\r\n")) if self._buf else None
        if line is not None:
            with self._lock:
                self.lines.append(line)
        self._buf, self._long = b"", False

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self.lines)


def owner_env(base: Mapping[str, str] | None = None, *, shim_dir: str | Path | None = None) -> dict[str, str]:
    """The command's environment: the lane host's own (``os.environ``), with the gate's shim directory taken off
    ``PATH`` should it be there (no gate on the owner's command)."""
    env = dict(os.environ if base is None else base)
    if shim_dir is not None:
        key = next((k for k in env if k.upper() == "PATH"), None)
        if key is not None:
            skip = os.path.normcase(os.path.normpath(str(shim_dir)))
            parts = [p for p in env[key].split(os.pathsep)
                     if not p or os.path.normcase(os.path.normpath(p)) != skip]
            env[key] = os.pathsep.join(parts)
    return env


def _kill_tree(proc: subprocess.Popen) -> None:
    """The process and its children (Windows ``taskkill /T``; POSIX its process group)."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def run_owner_command(command: str, folder: str, *, timeout_s: int = TIMEOUT_S,
                      env: Mapping[str, str] | None = None, shell: tuple[str, ...] = SHELL) -> OwnerResult:
    """Run ``command`` in ``folder`` (V-8) and wait up to ``timeout_s``; past it the process tree is killed and
    ``code`` is None. ``env``: the environment (default ``owner_env()``). OSError when it cannot start (no
    ``pwsh``, no folder)."""
    if not Path(folder).is_dir():
        raise FileNotFoundError(f"folder not found: {folder}")
    kw: dict = {}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kw["start_new_session"] = True
    proc = subprocess.Popen([*shell, command], cwd=folder, env=dict(env) if env is not None else owner_env(),
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
    keep = _Lines()

    def read() -> None:
        for raw in iter(lambda: proc.stdout.readline(LINE_CAP), b""):
            keep.feed(raw)
        keep.end()

    reader = threading.Thread(target=read, name="dragonos-owner-command", daemon=True)
    reader.start()
    timed_out = False
    try:
        code: int | None = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out, code = True, None
        _kill_tree(proc)
        try:
            proc.wait(timeout=READ_JOIN_S)
        except subprocess.TimeoutExpired:
            pass
    reader.join(READ_JOIN_S)   # a grandchild holding the pipe never holds the card
    return OwnerResult(code=code, tail=cap_tail(keep.snapshot()), timed_out=timed_out)
