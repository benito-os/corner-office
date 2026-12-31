"""The live per-lane state (``LaneSession``) and the runner's pure helpers: stamps, usage deltas,
mirrored fields.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import logging
from dataclasses import dataclass, field

from dragonos import clock as _clock
from dragonos.lanes.lanetools import MAX_FIELD
from dragonos.lanes.records import _usd
from dragonos.lanes.transcript import _CUT, MAX_TEXT

log = logging.getLogger("dragonos.lanes")


def _parse_utc(stamp: str) -> _dt.datetime | None:
    try:
        return _dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def _age_s(stamp: str) -> float | None:
    """Seconds since a UTC "...Z" stamp, or None when it does not parse."""
    then = _parse_utc(stamp)
    return None if then is None else (_dt.datetime.now(_dt.timezone.utc) - then).total_seconds()


def _local_date(stamp: str) -> str | None:
    """The local date (YYYY-MM-DD, the process clock's zone) of a UTC "...Z" stamp, or None."""
    then = _parse_utc(stamp)
    return None if then is None else _clock.local_date(then)


def _as_delivery(entry: dict) -> dict:
    """A delivery as the host gets it: an old ``queued`` entry is named by its ``t`` and typed by
    its fields (a reply carries ``prompt_id``)."""
    out = dict(entry)
    out.setdefault("id", entry.get("t"))
    out.setdefault("type", "reply" if "prompt_id" in entry else "send")
    return out


def _is_ready(session: "LaneSession") -> bool:
    ready = session.ready
    return ready is not None and ready.done() and not ready.cancelled() and ready.result() is True


def _mirrored_field(value) -> str:
    """One field of a host's mirrored ``handoff``/``unpushed``: a string, at most MAX_FIELD long."""
    return "" if value is None else str(value)[:MAX_FIELD]


@dataclass
class LaneSession:
    """Loop-thread state of one live lane."""
    client: object
    ready: asyncio.Future | None = None            # True once connected (and prompted), else False
    consumer: asyncio.Task | None = None
    pending_future: asyncio.Future | None = None   # the owner prompt awaiting reply (lane.pending)
    last_mono: float = 0.0                         # clock() at the last received message or send
    prompt_lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # one owner prompt at a time
    note_written: bool = False   # the lane called handoff_note this session (Plan 5e)
    git: bool = False            # cwd is a git work tree on the lane's branch (worktree.ensure)
    note: dict | None = None     # the last handoff note this session wrote (the stop refreshes it)
    turn_done: asyncio.Event = field(default_factory=asyncio.Event)   # set on each result
    origin: bool = False         # the repo has an origin remote (worktree.ensure): the stop pushes
    worktree: str = ""           # the lane's own worktree (POSIX); "" for non-git or orchestrator
    lane_cwd: str = ""           # where the lane runs inside it (BranchState.cwd); "" as worktree
    project_dir: str = ""        # the checkout the worktree belongs to (the stop removes it there)
    stopping: asyncio.Future | None = None   # set while _stop runs the stop path for this session
    stop_shutdown: bool = False  # a shutdown joined the stop in flight: no further push (R8)
    rubric: list = field(default_factory=list)   # the item's rubric as this session knows it (D3)
    rubric_retries: int = 0      # retry turns sent this run (at most cfg.rubric_retries, R10)
    turn_text: list = field(default_factory=list)   # this turn's assistant texts (the Done: check)
    project: object = None       # the item's Project at the start (D6 usage ceiling); None: orchestrator
    usage_stop: bool = False     # D6: the usage ceiling stop is on its way (one stop, no rubric retry)
    gate: object = None          # v0.13.0 G14: the lane's sessions.TurnGate (None: a bare test session)
    # v0.13.2 Task 6: the git/gh gate listener this session or lane opened (``GateServer.open``): its kind and id
    # (closed with the client) and the env its shims need (Task 7 puts it in the options); "" / {}: none.
    gate_kind: str = ""
    gate_rid: str = ""
    gate_env: dict = field(default_factory=dict)


def _usage_delta(base: float, total) -> tuple[float | None, float]:
    """D6: (what a result adds, the new base). ``total_cost_usd`` is the connection's running total,
    so a result adds its increase over ``base``; a total below it is a reset (a fresh connection, a
    cleared conversation) and counts whole. An unusable figure adds None (``unknown``), base kept."""
    value = _usd(total)
    if value is None:
        return None, base
    if value < base:
        return value, value
    return round(value - base, 9), value


def _display_input(value):
    """A copy of a tool input for lane.yml and the transcript, every string cut at MAX_TEXT."""
    if isinstance(value, str):
        return value if len(value) <= MAX_TEXT else value[:MAX_TEXT] + _CUT
    if isinstance(value, dict):
        return {k: _display_input(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_display_input(v) for v in value]
    return value
