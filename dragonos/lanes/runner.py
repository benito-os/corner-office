"""Lane runner: one Agent SDK client per live lane, driven from an asyncio loop in a daemon thread.

Public methods are synchronous and hand their work to the loop thread, so every lane state
mutation (lane.yml, transcript, ledger) happens there. view/budget/is_offline only read the store.

``Runner`` is composed of mixins by concern, one module each: ``gate`` (GateMixin: the tool gate
and permission cards), ``usage`` (UsageMixin: budget and the usage ceiling), ``remote``
(RemoteMixin: hosts, placement, requests, the mirror), ``lifecycle`` (LifecycleMixin: start, the
SDK client, turns, transcript seq, rubric), ``stopping`` (StopMixin: stop, push, handoff, worktree
sweep) and ``orchestrator`` (OrchestratorMixin). ``errors``, ``lanestate`` (LaneSession and pure
helpers) and ``sdkopts`` (SDK client options) hold no mixin. This module keeps the thread, the
sync public wrappers, the tick, and the names tests patch here.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import sys
import threading
import time
from dataclasses import asdict
from typing import Callable

from dragonos import clock as _clock   # the parameter ``clock`` below is the monotonic one
from dragonos import rubric as _rubric
from dragonos.config import Config
from dragonos.gate.install import gated, install_shims, shim_dir
from dragonos.gate.install import state_dir as gate_state_dir
from dragonos.gate.listener import GateServer
from dragonos.lanes import branch
from dragonos.lanes.errors import LIVE_LANE_STATES
from dragonos.lanes.gate import GateMixin
from dragonos.lanes.hosts import HostLinks
from dragonos.lanes.lanetools import make_lane_server
from dragonos.lanes.lifecycle import LifecycleMixin
from dragonos.lanes.orchestrator import OrchestratorMixin
from dragonos.lanes.records import ORCHESTRATOR_ID, Lane, LaneStore, Session, SessionStore
from dragonos.lanes.remote import RemoteMixin
from dragonos.lanes.sdkopts import ClientFactory
from dragonos.lanes.sessions import SessionMixin
from dragonos.lanes.stopping import StopMixin
from dragonos.lanes.storetools import LocalAccess, StoreAccess, read_server
from dragonos.lanes.usage import UsageMixin
from dragonos.store.events import Event
from dragonos.store.store import Store, _now

# re-exported: importers and tests use dragonos.lanes.runner.<name>
from dragonos.lanes.errors import (
    IDLE_DENY_NOTE,
    LANE_ENDED_DENY_NOTE,
    LAPTOP_NO_LANE,
    OFFLINE_MESSAGE,
    LaneBudget,
    LaneError,
    LaneInvalid,
    LaneNotFound,
    LaneOffline,
    LaneStartSlow,
)
from dragonos.lanes.gate import DEAD_PROMPT_GRACE_S
from dragonos.lanes.lanestate import LaneSession, _local_date, _usage_delta
from dragonos.lanes.remote import MAX_MIRROR_ENTRIES, MAX_MIRROR_ENTRY_BYTES, MIRRORED_EXTRA_KEYS
from dragonos.lanes.sdkopts import BROWSER_DENY_TOOLS, _sdk_factory, item_lane_options
from dragonos.lanes.stopping import NO_NOTE_NEXT, NOTE_SKEW_S, WRAPUP_TEXT, wrapup_text

__all__ = [
    "Runner",
    # re-exported: importers and tests use dragonos.lanes.runner.<name>
    "LaneError", "LaneOffline", "LaneBudget", "LaneStartSlow", "LaneNotFound", "LaneInvalid",
    "LAPTOP_NO_LANE", "OFFLINE_MESSAGE", "IDLE_DENY_NOTE", "LANE_ENDED_DENY_NOTE", "DEAD_PROMPT_GRACE_S",
    "LaneSession", "_local_date", "_usage_delta", "item_lane_options", "_sdk_factory", "BROWSER_DENY_TOOLS",
    "MIRRORED_EXTRA_KEYS", "MAX_MIRROR_ENTRIES", "MAX_MIRROR_ENTRY_BYTES", "WRAPUP_TEXT", "wrapup_text",
    "NO_NOTE_NEXT", "NOTE_SKEW_S", "ORCHESTRATOR_ID", "make_lane_server",
]

log = logging.getLogger("dragonos.lanes")

CALL_TIMEOUT = 60       # seconds a sync wrapper waits for the loop
SHUTDOWN_TIMEOUT = 10   # seconds shutdown() may take in all
TICK_SECONDS = 30       # how often the loop runs the idle check and the orchestrator check
# The stop path (Plan 5e, R7/R8): one wrap-up turn, then DragonOS commits WIP and pushes.
WRAPUP_TIMEOUT_S = 180   # seconds the one wrap-up turn may take before the stop goes on
# A sync stop()/tick() waits for the wrap-up turn and the git calls after it.
STOP_CALL_TIMEOUT = WRAPUP_TIMEOUT_S + 4 * branch.GIT_TIMEOUT_S
# A sync start() (and a send or reply that may start) waits for the worktree's git calls too.
START_CALL_TIMEOUT = CALL_TIMEOUT + 3 * branch.GIT_TIMEOUT_S


class Runner(SessionMixin, GateMixin, UsageMixin, RemoteMixin, LifecycleMixin, StopMixin, OrchestratorMixin):
    """Item lanes here; the orchestrator session in OrchestratorMixin (lanes/orchestrator.py); owner
    sessions in SessionMixin (lanes/sessions.py, v0.13.0)."""

    def __init__(self, store: Store, cfg: Config, *, hosts: HostLinks | None = None,
                 lanes: LaneStore | None = None, client_factory: ClientFactory | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 local_hour: Callable[[], int] = lambda: _clock.now().hour,
                 git_run: branch.Run | None = None, sessions: SessionStore | None = None,
                 session_guard: Callable[[Session], None] | None = None):
        self.store = store
        # Every git call branch discipline makes (the start here; the stop path reuses it).
        self.git_run: branch.Run = git_run if git_run is not None else branch._run
        self.cfg = cfg
        self.hosts = hosts if hosts is not None else HostLinks()   # remote lane hosts' liveness
        self.lanes = lanes if lanes is not None else LaneStore(store)
        self.client_factory = client_factory or _sdk_factory
        self.clock = clock
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread: threading.Thread | None = None
        self._sessions: dict[str, LaneSession] = {}   # mutated on the loop thread only
        self._tasks: set[asyncio.Task] = set()        # background loop tasks, kept referenced
        self._closing = False
        self._lane_published: dict[str, tuple] = {}   # item id -> (state, prompt id) on the bus
        self._starting: dict[str, asyncio.Future] = {}   # item id -> its start in flight (loop)
        # D9: item id -> [run, last seq] of the lanes this process runs; set at each start.
        self._seqs: dict[str, list] = {}
        self._seq_lock = threading.Lock()
        # D6: (item id, session key) -> (run, last running total) of a lane's results, own or
        # mirrored (``_usage_increase``); seeded from the stored transcript when missing.
        self._usage_bases: dict[tuple[str, tuple], tuple] = {}
        self.lanes.stamp = self._stamp
        self.local_hour = local_hour
        # D6: the box's usage figure for a project slug, ``{"today", "ceiling"}`` or None (the laptop
        # lane host sets it from its work polls); None here: this host's own figure only.
        self.usage_view: Callable[[str], dict | None] | None = None
        # v0.13.0 Task 9 (G3, R13): where every session's and item lane's read tools read. Serve's own lanes
        # read the store in-process; a host whose store is not a Store (the laptop's HostStore) sets an
        # HttpAccess on its token; None gives no read server.
        self.store_access: StoreAccess | None = LocalAccess(store, self) if isinstance(store, Store) else None
        # v0.13.2 Task 6: the git/gh gate's listeners (``dragonos.gate.listener.GateServer``), one per live session
        # and item lane, opened before each client's options and closed with it. None: no gate (Task 7 sets it on
        # a gated host).
        self.gate_server: GateServer | None = None
        self.gated = False   # Task 7: set once by ``enable_gate`` at host start; Task 9 passes it to ``make_hook``
        self._orch_setup()
        self._session_setup(sessions)
        if session_guard is not None:   # H2 (S-2): a host's connect guard (a host also sets it after building)
            self.session_guard = session_guard

    def enable_gate(self) -> bool:
        """Host start (v0.13.2 Task 7): install the git/gh shims, and when they are in place and ``gate.enabled``
        make the ``GateServer`` (``bin_dir`` = the shim directory); sets and returns ``self.gated``. Any failure
        leaves the gate off with one log line, and the hook's own tables stay in charge (Review Focus 1)."""
        self.gated, self.gate_server = False, None
        if not self.cfg.gate.enabled:
            return False
        try:
            install_shims(shim_dir(self.cfg), sys.executable, sys.platform == "win32")
            self.gated = gated(self.cfg)
            if self.gated:
                state = gate_state_dir(self.cfg)
                state.mkdir(parents=True, exist_ok=True)
                self.gate_server = GateServer(self, state_dir=state, allow_s=self.cfg.gate.allow_s,
                                              wait_s=self.cfg.gate.wait_s, bin_dir=shim_dir(self.cfg))
        except OSError as e:
            log.warning("gate: off: cannot install the shims: %s", e)
            self.gated, self.gate_server = False, None
        return self.gated

    # -- thread ---------------------------------------------------------
    def start_thread(self, sweep: bool = False) -> None:
        """Start the loop thread. Before it takes work: this host's running/idle lanes are marked
        stale, this host's live sessions park (``sessions_on_start``), the permission cards of lanes
        that ended without the owner's Stop are denied (G4), then (``sweep``: ``serve`` and
        ``lane-host`` only, R6) leftover lane worktrees are swept. A ``dragonos tick`` never sweeps:
        a lane host beside it may own live worktrees."""
        if self.thread is not None:
            return
        self._mark_stale()
        self.sessions_on_start()   # v0.13.0 G13: this host's sessions rest (parked), none re-sent
        self._deny_dead_prompts()
        if sweep:
            self._sweep_worktrees()
        if self.cfg.orchestrator:
            self._orch_init()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="dragonos-lanes",
                                       daemon=True)
        self.thread.start()
        asyncio.run_coroutine_threadsafe(self._ticker(), self.loop)

    async def _ticker(self) -> None:
        # Cancelled by _shutdown with every other task.
        while True:
            await asyncio.sleep(TICK_SECONDS)
            with contextlib.suppress(Exception):   # _tick already isolates each lane
                await self._tick()
            try:
                self._orch_check()
            except Exception as e:  # noqa: BLE001 - the ticker must keep running
                log.warning("orchestrator: tick check failed: %s", e)

    def _mark_stale(self) -> None:
        # Nothing is live before the loop exists, so a running/idle lane of this host is stale.
        # Only this host's role: in serve (vps) a box record is the box session host's and a laptop
        # record the lane host's; each host marks its own (v0.13.0).
        # list() already skips unreadable records; each lane in its own try so one failed
        # write cannot abort start_thread.
        for lane in self.lanes.list():
            try:
                if lane.host == self.cfg.host_role and lane.state in ("running", "idle"):
                    lane.state = "stopped"
                    self._save_lane(lane)
                    self._ledger(lane.item_id, "lane stale on start")
                    # v0.12.1 G4 (R9): its permission card can never be answered now (no ledger read:
                    # the laptop has none). A question stays: an answer resumes the lane.
                    if lane.pending is not None and lane.pending.kind == "permission":
                        self._clear_pending(lane.item_id, lane.pending.id, LANE_ENDED_DENY_NOTE)
                        self._ledger(lane.item_id, "lane permission denied: lane ended")
            except Exception as e:  # noqa: BLE001
                log.warning("lanes: could not mark %s stale: %s", lane.item_id, e)

    def shutdown(self) -> None:
        loop, thread = self.loop, self.thread
        if loop is None or thread is None or loop.is_closed():
            return
        self._closing = True   # no new orchestrator tick from here on
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        if thread.is_alive():
            fut = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
            with contextlib.suppress(Exception):
                fut.result(timeout=max(0.1, deadline - time.monotonic() - 1))
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=max(0.1, deadline - time.monotonic()))
        if not thread.is_alive():
            loop.close()
        if self.gate_server is not None:   # the sessions' listeners went with their clients; any left go now
            with contextlib.suppress(Exception):
                self.gate_server.close_all()

    async def _shutdown(self) -> None:
        await asyncio.gather(*(self._stop(item_id, "shutdown") for item_id in list(self._sessions)),
                             return_exceptions=True)
        await asyncio.gather(*(self._session_park(sid, "shutdown") for sid in list(self._owner_sessions)),
                             return_exceptions=True)
        current = asyncio.current_task()
        rest = [t for t in asyncio.all_tasks() if t is not current]
        for task in rest:
            task.cancel()
        await asyncio.gather(*rest, return_exceptions=True)
        await asyncio.get_running_loop().shutdown_asyncgens()
        self.store.close()   # the loop thread's store connection

    def _submit(self, coro):
        if self.loop is None or self.loop.is_closed() or not self.thread.is_alive():
            coro.close()
            raise LaneError("lane runner is not running")
        if threading.current_thread() is self.thread:
            coro.close()   # waiting on our own loop would deadlock; use the async method
            raise LaneError("sync lane call from the lane loop")
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def _call(self, coro, timeout: float | None = None):
        """Run ``coro`` on the loop and wait ``timeout`` (``CALL_TIMEOUT``). L7-2: a wait that runs out cancels the
        coroutine, so an error ack never leaves its turn running, and says so (``no answer in 60 s``)."""
        timeout = CALL_TIMEOUT if timeout is None else timeout
        future = self._submit(coro)
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            if not future.cancel():
                return future.result()   # finished meanwhile, or the coroutine's own TimeoutError
            raise TimeoutError(f"no answer in {timeout:g} s") from None

    # -- reads ----------------------------------------------------------
    def live_ids(self) -> list[str]:
        return sorted(self._sessions)

    def _item_lanes_live(self) -> int:
        # max_lanes counts item lanes only: the orchestrator is the store's one extra session.
        return sum(1 for item_id in list(self._sessions) if item_id != ORCHESTRATOR_ID)

    def _live_lane(self, item_id: str) -> Lane | None:
        lane = self.lanes.get(item_id)
        return lane if lane is not None and lane.state in LIVE_LANE_STATES else None

    def is_offline(self, item_id: str) -> bool:
        if item_id == ORCHESTRATOR_ID:
            return False   # always hosted here: its cwd is in this host's store
        role = self.remote_role(item_id)
        if role is not None:
            return not self.hosts.connected(role)
        lane = self.lanes.get(item_id)
        if (lane is not None and lane.host != self.cfg.host_role
                and lane.state in LIVE_LANE_STATES):
            return True   # live elsewhere (a stopped record of any other host does not block)
        placed = self.placement(item_id)
        return placed is not None and placed.role not in self.cfg.lane_hosts

    def view(self, item_id: str) -> dict:
        lane = self.lanes.get(item_id)
        return {"lane": asdict(lane) if lane else None, "offline": self.is_offline(item_id),
                "transcript": self.lanes.transcript(item_id), "budget": self.budget(),
                "usage": self.usage(item_id)}

    # -- commands -------------------------------------------------------
    def start(self, item_id: str) -> Lane:
        """Start (or resume) the lane; waits START_CALL_TIMEOUT, since a start runs git first.
        LaneStartSlow when the wait ends with the start still running (it goes on)."""
        future = self._submit(self._start(item_id))
        try:
            return future.result(timeout=START_CALL_TIMEOUT)
        except TimeoutError:
            raise LaneStartSlow(f"lane start still running after {START_CALL_TIMEOUT}s",
                                future) from None

    def send(self, item_id: str, text: str) -> dict:
        role = self.remote_role(item_id)
        if role is not None or self.is_offline(item_id):
            return self._call(self._deliver(item_id, {"type": "send", "text": text}, role))
        return self._call(self._send(item_id, text), START_CALL_TIMEOUT)   # may start the lane

    def stop(self, item_id: str, *, note: str = "idle") -> Lane | None:
        return self._call(self._stop(item_id, note), STOP_CALL_TIMEOUT)

    def reply(self, item_id: str, prompt_id: str, *,
              answers: dict[str, str | list[str]] | None = None,
              decision: str | None = None, text: str = "") -> dict:
        """Answer the lane's pending prompt; returns the appended "answer" transcript entry."""
        return self._call(self._reply(item_id, prompt_id, answers, decision, text),
                          START_CALL_TIMEOUT)   # a reply to a stopped lane starts it

    def tick(self) -> list[str]:
        """Stop live lanes idle for >= cfg.idle_minutes; returns their ids. Off-loop callers only.
        Also stops remote lane requests older than REQUEST_STALE_S (not in the returned ids)."""
        return self._call(self._tick(), STOP_CALL_TIMEOUT)

    def handoff(self, item_id: str, *, to: str | None = None, unpin: bool = False) -> dict:
        """Move the item's lane to host ``to`` (``dragonos handoff``): stop it where it runs (the
        stop path pushes), pin ``to``, request the start there. A remote lane still stopping keeps
        ``extra.handoff_request`` and the tick finishes the move once the host mirrors ``stopped``.
        ``unpin`` only clears the pin. Returns ``{"item_id", "pin", "placed", "lane_state"}``."""
        return self._call(self._handoff(item_id, to=to, unpin=unpin), STOP_CALL_TIMEOUT)

    # -- loop-thread work -----------------------------------------------
    def _save_lane(self, lane: Lane) -> None:
        """Save the lane record; a changed state or prompt goes to the store's bus as a
        ``lane`` event (ids and states only; lane records stay files, so seq 0)."""
        self.lanes.save(lane)
        shape = (lane.state, lane.pending.id if lane.pending else None)
        if self._lane_published.get(lane.item_id) == shape:
            return
        self._lane_published[lane.item_id] = shape
        bus = getattr(self.store, "bus", None)
        if bus is None:
            return
        try:
            bus.publish(Event(0, _now(), "lane", lane.item_id,
                              {"state": shape[0], "pending": shape[1]}))
        except Exception as e:  # noqa: BLE001 - a subscriber never fails a lane
            log.warning("lanes: publish failed: %s", e)

    def _ledger(self, item_id: str, note: str) -> None:
        # Append-only: the item itself is never rewritten. A failed ledger write must not
        # strand a live lane, so it becomes a transcript note instead of an exception.
        try:
            if item_id == ORCHESTRATOR_ID:
                self.store.ledger_free(item_id, by="dragonos", note=note)
            else:
                self.store.ledger(item_id, by="dragonos", note=note)
        except Exception as e:
            with contextlib.suppress(Exception):
                self.lanes.append(item_id, {"kind": "note", "text": f"ledger write failed: {e}"})

    def _lane_server(self, item_id: str, cwd: str):
        """This session's ``dragonos_lane`` server; its handlers run on the loop thread."""
        async def on_note(note: dict) -> str:
            await self._write_handoff(item_id, note["done"], note["next"], note["open"], cwd)
            return "note saved"

        async def on_grade(results: list) -> str:
            return self._grade(item_id, results)
        return make_lane_server(on_note, on_grade)

    def _read_server(self, ref: str, *, session: bool):
        """The ``dragon_read`` server of session ``ref`` (``session``) or item lane ``ref`` (Task 9), None
        without a store access. The caller says which: an item id may look like a sid."""
        if self.store_access is None:
            return None
        return read_server(self.store_access, ref, session=session)

    def _lane_state(self, item_id: str) -> str | None:
        try:
            lane = self.lanes.get(item_id)
        except Exception:
            return None
        return lane.state if lane is not None else None

    async def _tick(self) -> list[str]:
        now, limit = self.clock(), self.cfg.idle_minutes * 60
        # Only lanes between turns (state "idle", which includes a pending prompt); a lane
        # mid-turn is never idle-stopped, however quiet: the owner's Stop ends it.
        # The orchestrator is exempt: one long-lived session whose ticks are plain sends.
        idle = [item_id for item_id, s in list(self._sessions.items())
                if item_id != ORCHESTRATOR_ID and s.stopping is None
                and s.ready is not None and s.ready.done()
                and now - s.last_mono >= limit and self._lane_state(item_id) == "idle"]
        # Side by side: each stop may wait out its lane's wrap-up turn (WRAPUP_TIMEOUT_S).
        results = await asyncio.gather(*(self._stop(item_id, "idle") for item_id in idle),
                                       return_exceptions=True)
        stopped = [item_id for item_id, r in zip(idle, results)
                   if not isinstance(r, BaseException)]
        self._stale_requests()
        self._deny_dead_prompts()   # isolates each lane itself; never raises
        await self._handoff_requests()
        try:
            await self._session_tick()   # owner sessions park; they are never idle-stopped
        except Exception as e:  # noqa: BLE001 - the lanes' tick result stands
            log.warning("sessions: park check failed: %s", e)
        return stopped

    async def _wrapup(self, item_id: str, session: LaneSession) -> None:
        """Send WRAPUP_TEXT and wait for its result, at most WRAPUP_TIMEOUT_S in all. A system turn
        through the lane's TurnGate in the lane's mode (G14); one the gate still holds when the time is
        out is dropped. A permission prompt it raises stays unanswered; the close that follows cancels it."""
        text = wrapup_text(item_id, _rubric.open_ids(session.rubric))
        session.turn_done.clear()
        if session.stop_shutdown:   # a shutdown joined while is_dirty ran: its wakeup is gone
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + WRAPUP_TIMEOUT_S

        async def send() -> None:
            session.turn_done.clear()   # a held turn: the result of the turn before is not its own
            self.lanes.append(item_id, {"kind": "owner", "role": "context", "text": text})
            lane = self.lanes.get(item_id)
            if lane is not None:
                lane.state, lane.last_activity = "running", _now()
                self._save_lane(lane)
            session.last_mono = self.clock()
            await session.client.query(text)

        try:
            await asyncio.wait_for(self._lane_turn(session, "system", send), WRAPUP_TIMEOUT_S)
        except asyncio.TimeoutError:
            self._stop_note(item_id, "wrap-up turn not sent: held past the timeout")
            return
        except Exception as e:  # noqa: BLE001 - the stop goes on without the turn
            self._stop_note(item_id, f"wrap-up turn not sent: {e}")
            return
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(session.turn_done.wait(), max(0.0, deadline - loop.time()))
