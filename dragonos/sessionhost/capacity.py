"""Capacity on the box session host (spec G12): at most ``max_live`` live sessions, and the cgroup's memory line.

``Capacity`` follows the host's live sessions from the runner's ``state`` frames (``observe``): ``starting`` and
``working`` are at work, ``idle`` and ``asks`` are quiet (parkable, longest quiet first), ``parked`` and
``closed`` have no process. ``admit(sid)`` says what a process for ``sid`` needs now:

- ``("run", None)``: go on.
- ``("park_then_run", victim)``: park ``victim`` (the longest-idle live session), then ask again.
- ``("wait", "box busy: 3 sessions working")``: every live slot is at work; the delivery waits for one to end.
- ``("refuse", "box memory 3.0 of 3.5 GB")`` (``admit_memory``, a start): the cgroup is above ``MEMORY_LINE`` of
  ``memory.max`` and no idle session is left to park. ``admit`` (a message) waits with that line instead (B-37).

``mem_reader()`` gives ``(working set, memory.max)`` in bytes (the working set is ``memory.current`` less
``memory.stat``'s ``inactive_file``: page cache the kernel reclaims first never counts, F-7), or None where there is no cgroup v2 limit
(another OS, ``max``): the memory rule is then skipped.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable, NamedTuple

MEMORY_LINE = 0.8          # above this share of memory.max, idle sessions park first, then a start is refused
GIB = 1024 ** 3
CGROUP_ROOT = Path("/sys/fs/cgroup")
WORKING_STATES = frozenset({"starting", "working"})
QUIET_STATES = frozenset({"idle", "asks"})
GONE_STATES = frozenset({"parked", "closed"})

MemReader = Callable[[], "tuple[int, int] | None"]


class Admit(NamedTuple):
    action: str               # "run" | "park_then_run" | "wait" | "refuse"
    detail: str | None = None  # the victim sid, or the line for the session's row


def memory_figure(current: int, maximum: int) -> str:
    return f"box memory {current / GIB:.1f} of {maximum / GIB:.1f} GB"


def free_figure(current: int, maximum: int) -> str:
    """What is left under ``memory.max`` (the new-session sheet's ``<free> free``, harden K-1), floor 0."""
    return f"{max(0, maximum - current) / GIB:.1f} GB"


def cgroup_reader(unit: str | None = None, root: Path = CGROUP_ROOT,
                  self_cgroup: Path = Path("/proc/self/cgroup")) -> MemReader:
    """A ``mem_reader`` for cgroup v2: ``<root>/<unit>/memory.current`` less ``memory.stat``'s ``inactive_file``
    (floor 0; ``current`` as is when the stat has no such line) and ``memory.max``. ``unit`` is the
    cgroup path under ``root`` (e.g. ``system.slice/<name>.service``); None reads this process's own cgroup
    from ``/proc/self/cgroup`` (the unit the session host runs in). None from the reader when a file is
    missing or unreadable, or ``memory.max`` is ``max``."""
    def read() -> tuple[int, int] | None:
        try:
            path = unit
            if path is None:
                line = next((ln for ln in self_cgroup.read_text(encoding="utf-8").splitlines()
                             if ln.startswith("0::")), None)
                if line is None:
                    return None
                path = line[3:]
            base = root / path.strip("/")
            current = int((base / "memory.current").read_text(encoding="utf-8").strip())
            raw_max = (base / "memory.max").read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            return None
        if raw_max == "max" or not raw_max.isdigit():
            return None
        return max(0, current - _inactive_file(base)), int(raw_max)
    return read


def _inactive_file(base: Path) -> int:
    """``inactive_file`` of ``<base>/memory.stat`` in bytes; 0 when the file or the line is missing or bad."""
    try:
        text = (base / "memory.stat").read_text(encoding="utf-8")
    except OSError:
        return 0
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key == "inactive_file":
            value = value.strip()
            return int(value) if value.isdigit() else 0
    return 0


class Capacity:
    """Thread-safe: ``observe`` runs on the runner's loop thread, ``admit`` on the poll thread."""

    def __init__(self, max_live: int, park_after_s: float, clock: Callable[[], float],
                 mem_reader: MemReader | None):
        self.max_live = max(1, int(max_live))
        self.park_after_s = float(park_after_s)
        self.clock = clock
        self.mem_reader = mem_reader
        self._lock = threading.Lock()
        self._working: set[str] = set()
        self._quiet: dict[str, float] = {}   # sid -> clock() when it went quiet

    # -- what is live -------------------------------------------------------
    def observe(self, sid: str, state: str) -> None:
        """A session's new state (the runner's ``state`` frame)."""
        with self._lock:
            if state in WORKING_STATES:
                self._quiet.pop(sid, None)
                self._working.add(sid)
            elif state in QUIET_STATES:
                self._working.discard(sid)
                self._quiet.setdefault(sid, self.clock())
            elif state in GONE_STATES:
                self._working.discard(sid)
                self._quiet.pop(sid, None)

    def drop(self, sid: str) -> None:
        self.observe(sid, "parked")

    def live(self) -> list[str]:
        with self._lock:
            return sorted(self._working | set(self._quiet))

    def idle_longest_first(self, exclude: str | None = None) -> list[str]:
        with self._lock:
            return [sid for sid, _ in sorted(self._quiet.items(), key=lambda kv: (kv[1], kv[0]))
                    if sid != exclude]

    def due(self) -> list[str]:
        """The quiet sessions idle for ``park_after_s`` or more, longest first (the park rule of G12)."""
        now = self.clock()
        with self._lock:
            return [sid for sid, since in sorted(self._quiet.items(), key=lambda kv: (kv[1], kv[0]))
                    if now - since >= self.park_after_s]

    def free(self) -> str | None:
        """The free figure (``free_figure``) now; None with no reader or no figure."""
        figure = self.mem_reader() if self.mem_reader is not None else None
        if not figure or figure[1] <= 0:
            return None
        return free_figure(*figure)

    # -- the rules ----------------------------------------------------------
    def memory(self) -> tuple[int, int] | None:
        """``(current, max)`` when above the line, else None (also with no reader or no figure)."""
        figure = self.mem_reader() if self.mem_reader is not None else None
        if not figure:
            return None
        current, maximum = figure
        if maximum <= 0 or current <= MEMORY_LINE * maximum:
            return None
        return current, maximum

    def admit_memory(self, sid: str) -> Admit:
        """The memory rule alone (a start that runs no process yet)."""
        high = self.memory()
        if high is None:
            return Admit("run")
        idle = self.idle_longest_first(exclude=sid)
        if idle:
            return Admit("park_then_run", idle[0])
        return Admit("refuse", memory_figure(*high))

    def admit(self, sid: str) -> Admit:
        """What a live process for ``sid`` needs now (its own process already live: run). An owner message is
        never refused: above the memory line with nothing idle left to park it waits with the figure (B-37)."""
        if sid in self.live():
            return Admit("run")
        verdict = self.admit_memory(sid)
        if verdict.action == "refuse":
            return Admit("wait", verdict.detail)
        if verdict.action != "run":
            return verdict
        with self._lock:
            others = (self._working | set(self._quiet)) - {sid}
            working = len(self._working - {sid})
        if len(others) < self.max_live:
            return Admit("run")
        idle = self.idle_longest_first(exclude=sid)
        if idle:
            return Admit("park_then_run", idle[0])
        return Admit("wait", f"box busy: {working} sessions working")
