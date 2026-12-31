"""Liveness of remote lane hosts: a host is connected while its last work poll is under 90 s old.

One ``threading.Condition``: ``notify()`` (new work for a host: a start, a delivery, a stop) wakes
every ``wait()`` (an open ``GET /api/host/work`` long-poll, outside the desk lock).
"""
from __future__ import annotations

import datetime as _dt
import threading
import time
from typing import Callable

WINDOW_S = 90.0


def display_host(role: str) -> str:
    """The word the phone shows for a host role: ``box`` for both serve's own lanes (``vps``) and the box
    session host (``box``); other roles as is."""
    return "box" if role in ("vps", "box") else role


HOME_LEDGER_KEY = "claude-home"   # the ledger key of the Claude home's conflict lines (Task 14)


def memory_line(runner) -> str | None:
    """The Claude home's desk line for ``/api/status`` and ``/api/sessions`` (None without a runner or a line)."""
    hosts = getattr(runner, "hosts", None) if runner is not None else None
    return hosts.memory_line() if hosts is not None else None


class HostLinks:
    def __init__(self, clock: Callable[[], float] = time.monotonic, window_s: float = WINDOW_S):
        self.clock = clock
        self.window_s = window_s
        self._cond = threading.Condition()
        self._seen: dict[str, tuple[float, str]] = {}   # role -> (clock(), UTC "...Z")
        self._caps: dict[str, list[str]] = {}           # role -> last reported capabilities
        self._memory: dict[str, str] = {}               # role -> its Claude home desk line (Task 14)
        self._free: dict[str, str] = {}                 # role -> its capacity figure, e.g. "1.1 GB" (harden K-1)
        self._pull: dict[str, str] = {}                 # role -> UTC "...Z" of its last Claude home pull (K-1)
        self._gen = 0                                   # bumped by notify()

    def seen(self, role: str, capabilities: list[str] | None = None) -> None:
        """Mark the host seen; a ``capabilities`` list replaces the last report, None keeps it."""
        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._cond:
            self._seen[role] = (self.clock(), stamp)
            if capabilities is not None:
                self._caps[role] = list(capabilities)

    def set_memory(self, role: str, line: str) -> None:
        """The host's Claude home desk line as its last poll said it ('' clears it; in memory only)."""
        with self._cond:
            if line:
                self._memory[role] = line
            else:
                self._memory.pop(role, None)

    def set_free(self, role: str, figure: str) -> None:
        """The host's capacity figure as its last poll said it ('' clears it; in memory only)."""
        self._set(self._free, role, figure)

    def set_pull(self, role: str, stamp: str) -> None:
        """The UTC time of the host's last Claude home pull as its last poll said it ('' clears it)."""
        self._set(self._pull, role, stamp)

    def _set(self, table: dict[str, str], role: str, value: str) -> None:
        with self._cond:
            if value:
                table[role] = value
            else:
                table.pop(role, None)

    def free(self, role: str) -> str | None:
        with self._cond:
            return self._free.get(role)

    def last_pull(self, role: str) -> str | None:
        with self._cond:
            return self._pull.get(role)

    def memory_line(self) -> str | None:
        """The desk line of the Claude home (``memory: ...``) per host that has one, ``<line> (<role>)``, joined
        with '; '; None when no host has one."""
        with self._cond:
            lines = [f"{line} ({display_host(role)})" for role, line in sorted(self._memory.items())]
        return "; ".join(lines) or None

    def capabilities(self, role: str) -> list[str] | None:
        """What the host last reported; None until it has (in memory only)."""
        with self._cond:
            got = self._caps.get(role)
        return None if got is None else list(got)

    def connected(self, role: str) -> bool:
        with self._cond:
            got = self._seen.get(role)
        return got is not None and self.clock() - got[0] < self.window_s

    def last_seen(self, role: str) -> str | None:
        with self._cond:
            got = self._seen.get(role)
        return got[1] if got is not None else None

    def notify(self) -> None:
        with self._cond:
            self._gen += 1
            self._cond.notify_all()

    @property
    def generation(self) -> int:
        """How many ``notify()`` calls so far: read before looking for work, then ``wait(since=)``,
        so a notify between the look and the wait is not missed."""
        with self._cond:
            return self._gen

    def wait(self, timeout: float, *, since: int | None = None) -> None:
        """Return on the next ``notify()`` (after ``since``, when given) or after ``timeout``
        seconds, whichever comes first."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            gen = self._gen if since is None else since
            while self._gen == gen:
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                self._cond.wait(left)
