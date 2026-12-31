"""Owner-driven sessions in the lane runner (v0.13.0, R1): ``SessionMixin`` on ``Runner``, the per-session
``TurnGate`` and the SDK options of a session (``session_options``).

A session is a record under ``<store>/sessions/<sid>/`` (``SessionStore``). It has no process until its first
message; the first turn connects a client, and a session that stays quiet for ``sessions.park_minutes`` parks
(the client closes, ``claude_session_id`` is kept, an open card stays open); the next message resumes it by id.
A free session is never idle-stopped. The card gate, the stream consumer, the transcript entries and the
run/seq stamp are the lanes' own, keyed by record kind (R3).

Turns (spec G14): an owner turn runs in the session's mode; a system turn in its own mode (``ask`` unless
given; never bypass). The ``TurnGate`` never hands the CLI a turn of another mode while a turn is in flight: it
holds it in DragonOS's queue, switches with ``set_permission_mode`` once the result is in (probe P1) and
restores the session's mode after a system turn. An owner message during an owner turn of the same mode goes
straight to the CLI's queue. A mode change mid-turn waits for the result and leaves one transcript note (R5).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Awaitable, Callable, Mapping

from claude_agent_sdk import StreamEvent

from dragonos.config import Config, claude_home_path
from dragonos.gate.gitshim import ENV_RUNNERS, POPPED_RUNNERS
from dragonos.gate.install import gate_env, laptop_git_env, session_tmp
from dragonos.lanes.context import reply_prompt
from dragonos.lanes.dragon import DRAGON_PROMPT, NO_TURN, STORE_MCP_NAMES, STORE_SERVER
from dragonos.lanes.errors import (SESSION_PARKED_STOP, LaneError, LaneInvalid, LaneNotFound, LaneStartSlow,
                                   errtext, failtext)
from dragonos.lanes.gate import RecordKind, reply_entry
from dragonos.lanes.lanestate import LaneSession, _is_ready, _usage_delta
from dragonos.lanes.modes import SDK_MODE, make_hook, money_config_words
from dragonos.lanes.records import (
    LIVE_SESSION_STATES,
    SESSION_HOSTS,
    SESSION_MODES,
    Lane,
    Prompt,
    Session,
    SessionStore,
)
from dragonos.lanes import session_end
from dragonos.lanes.session_cards import card_json
from dragonos.lanes.storetools import READ_MCP_NAMES, READ_SERVER, ProposalCap, cap_proposals, check_proposal
from dragonos.lanes.transcript import entries_from_message
from dragonos.store.items import Item
from dragonos.store.projects import _parts, host_dir, pure_path
from dragonos.store.store import _now
from dragonos.voice.talk import STARTUP_ENV, STRIPPED_ENV, child_env

log = logging.getLogger("dragonos.lanes")

SESSION_ENV = "DRAGONOS_SESSION"
SETTING_SOURCES = ["user", "project", "local"]   # spec G3: the owner's whole context
SYSTEM_MODE = "ask"             # a system turn's mode unless given; bypass never (G14, R11)
TOOL_INPUT_CUT = 80             # characters of a tool input on a ``tool`` frame
TOOL_ERROR_CUT = 200            # characters of the error line on a ``tool`` frame
# Spec G13: the thread line of a session whose turn a restart cut off (nothing is re-sent on its own).
RESTART_LINE = "interrupted by a restart; send a message to continue"
# The states a restart parks (nothing of this host is live before its loop runs).
RESTART_PARKS = frozenset({"starting", "working", "asks", "idle"})
# A remote session's work (``session_work``): delivery type -> work action of the session host (Task 12).
WORK_ACTIONS = {"start": "session_start", "send": "session_deliver", "reply": "session_reply",
                "interrupt": "session_stop", "close": "session_close", "mode": "session_mode",
                "park": "session_park",   # park (Task 12): a remote session-backed lane's owner stop
                "withdraw": "session_withdraw",   # Task 13: a card serve's dead-prompt sweep denied (G13)
                "home-change": "session_home_change",   # Task 15: the owner's answer to a home-change card
                "record": "session_record",   # Task 16: an answered record card (its reverts, the card's end)
                "owner-command": "session_owner_command"}   # hook v3 H-R1: the owner's confirmed command (laptop)
# Task 11 (spec G9): Make it a task, and the stop of a lane that points at a session.
ATTACHED_CLOSE = "stop the lane or move the item"   # Close is not offered for an attached session
NO_WORKTREE_NOTE = "no lane worktree: nothing pushed"   # the stop card of a session-backed lane
TASK_SOURCE = "session"         # an item made from a session
TASK_ID_PREFIX = "SES"
NO_PROJECT = "inbox"            # the project of a task whose folder belongs to no project
NOT_A_TASK = "Dragon is not a task"
RECORD_POLL_S = 0.05            # Task 16: how often the record turn's wait looks at the turn gate
CALL_TIMEOUT = 60               # the runner's sync-wrapper wait (``runner.CALL_TIMEOUT``)
# A call that may connect a client waits past the SDK's 60 s initialize wait, so a slow start ends with its start
# note (``start_failure_note``), not the wrapper's "no answer in 60 s" (Task 2 fix round 1).
CONNECT_CALL_TIMEOUT = 90
START_CANCELLED_NOTE = "session failed to start: the start was cancelled"
INTERRUPT_PARK_S = 15           # v0.13.1 F-8: an interrupted turn's result must come by then, or the session parks
INTERRUPT_PARK_NOTE = "stopped; parked after no answer"
GUARD_NOTE = "session refused"  # v0.13.1 H2 (S-2): the thread's line when the host's guard refuses a connect


def no_guard(rec: Session) -> None:
    """The default ``Runner.session_guard``: every record connects as it is (serve's own runner)."""


# -- environment and options --------------------------------------------

# CLAUDE* names a session keeps: the subscription login (the box's service env file carries the OAuth
# token), the CLI's home, and talk.py's startup switches. Every other parent CLAUDE* marker goes.
KEEP_ENV = frozenset({"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", *STARTUP_ENV})


def _parent_only(name: str) -> bool:
    """A variable no session child may inherit: credentials/provider routing (talk.py) or a parent CLAUDE*
    marker outside KEEP_ENV."""
    return name in STRIPPED_ENV or (name.startswith("CLAUDE") and name not in KEEP_ENV)


def strip_git_runner_env() -> list[str]:
    """Pop the six git command-runner variables (``gitshim.ENV_RUNNERS``) from this process's environment (V-11).
    The SDK merges ``options.env`` over ``os.environ``, so only removing them here keeps a session or lane from
    inheriting one (set at all, each would make every git call a card). Host-side git that needs one passes it in
    its own subprocess env (``claudehome.sync`` does). Called by ``strip_parent_env`` and at every lane start."""
    gone = [name for name in ENV_RUNNERS if name in os.environ]
    for name in gone:
        POPPED_RUNNERS.setdefault(name, os.environ[name])
        os.environ.pop(name, None)
    return gone


def strip_parent_env() -> list[str]:
    """Remove the STRIPPED_ENV names and every CLAUDE* variable outside KEEP_ENV from this process's
    environment; the names removed. The SDK merges ``options.env`` over ``os.environ``, so leaving them out of
    the options is not enough (probe, Task 1). One-way and idempotent: nothing in DragonOS reads them back."""
    gone = [name for name in list(os.environ) if _parent_only(name)]
    for name in gone:
        os.environ.pop(name, None)
    return gone + strip_git_runner_env()


def session_env(sid: str, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """talk.py's stripped child env without any parent CLAUDE* variable, the six git command-runner variables
    (V-11: a host that sets ``GIT_SSH_COMMAND`` itself must not make every git call a card), plus
    ``DRAGONOS_SESSION``; ``extra`` (the gate's env, the laptop's PAT) is merged last."""
    env = {k: v for k, v in child_env().items() if not _parent_only(k) and k not in ENV_RUNNERS}
    env[SESSION_ENV] = sid
    if extra:
        env.update(extra)
    return env


def _store_guard(owner_turn: Callable[[], bool]):
    """A PreToolUse hook of the pinned session: a ``dragon_store`` tool outside an open owner turn is denied
    (spec G8; the CLI never asks the card gate for an allowed tool, so the hook says it)."""
    async def guard(input_data, tool_use_id, context):
        name = (input_data or {}).get("tool_name") or ""
        if name.startswith(f"mcp__{STORE_SERVER}__") and not owner_turn():
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": NO_TURN}}
        return {}
    return guard


def session_roots(cfg: Config, memory_dir: str | None, tmp: str) -> list[str]:
    """The session hook's roots beside the folder (harden H5, S-9): the memory folder sessions write to (any
    other write into the Claude home clone, map, skills, ``plugins.txt``, ``box/*``, asks: the card) and the
    session's own temp dir ``tmp`` (``install.session_tmp``; never the host's shared temp, R-H8). ``memory_dir``
    is the session's ``autoMemoryDirectory`` (the one value both come from, Task 9): the box host's
    ``<its clone>/memory``, the laptop's live memory folder; without it the configured clone's ``memory``."""
    memory = memory_dir or (claude_home_path(cfg.claude_home) / "memory").as_posix()
    return [memory, tmp]


def session_options(session: Session, cfg: Config, *, read_server, store_server=None,
                    get_mode: Callable[[], str] | None = None,
                    owner_turn: Callable[[], bool] | None = None, memory_dir: str | None = None,
                    extra_env: Mapping[str, str] | None = None, gated: bool = False) -> dict:
    """Client factory options of a free or pinned session (spec G3): the owner's user, project and local
    settings (no ``strict_mcp_config``), the stripped env, the session's mode, streamed deltas and the
    PreToolUse hook of ``modes`` (it reads ``get_mode()`` per call: the mode of the turn in flight). The
    hook's roots are ``session_roots(cfg, memory_dir, tmp)``: the memory folder and the session's own temp dir.
    ``extra_env`` (Task 7: ``install.gate_env`` and the laptop's PAT env) is merged into the env last;
    ``dragon_read`` when given, and
    ``dragon_store`` only for the pinned session; their tools are allowed tools (past the card gate), by name
    (``storetools.READ_MCP_NAMES``, ``dragon.STORE_MCP_NAMES``). The pinned session also gets Dragon's prompt
    appended to the ``claude_code`` preset and a second PreToolUse hook that denies a store tool unless
    ``owner_turn()`` (an owner turn with its nonce is in flight; none given: never). ``memory_dir`` (Task 14,
    P2): the CLI's ``autoMemoryDirectory`` flag setting, so the session reads and writes the owner's memory
    folder whatever its own folder. ``gated`` (the runner's ``gated``, v0.13.2 Task 9): the git/gh shims are
    first on the session's ``PATH``, so the hook drops its git and gh tables."""
    servers: dict = {}
    if read_server is not None:
        servers[READ_SERVER] = read_server
    if store_server is not None and session.pinned:
        servers[STORE_SERVER] = store_server
    tmp = str(session_tmp(cfg, session.sid))
    hook = make_hook(get_mode or (lambda: session.mode), folder=session.folder,
                     roots=session_roots(cfg, memory_dir, tmp),
                     money_config_words=money_config_words(cfg), gated=gated)
    options = {
        "cwd": session.folder,
        "cli_path": cfg.claude_cli,
        "setting_sources": list(SETTING_SOURCES),
        "env": session_env(session.sid, {"TMPDIR": tmp, "TEMP": tmp, "TMP": tmp, **(extra_env or {})}),
        "permission_mode": SDK_MODE[session.mode],
        "include_partial_messages": True,
        "hooks": {"PreToolUse": [hook]},
        "allowed_tools": [*(READ_MCP_NAMES if READ_SERVER in servers else ()),
                          *(STORE_MCP_NAMES if STORE_SERVER in servers else ())],
    }
    if session.pinned:
        options["system_prompt"] = {"type": "preset", "preset": "claude_code", "append": DRAGON_PROMPT}
    if STORE_SERVER in servers:
        options["hooks"]["PreToolUse"].append(_store_guard(owner_turn or (lambda: False)))
    if servers:
        options["mcp_servers"] = servers
    if session.claude_session_id:
        options["resume"] = session.claude_session_id
    if memory_dir:
        options["settings"] = json.dumps({"autoMemoryDirectory": memory_dir})
    return options


CLI_TAIL_LINES = 5


def start_failure_note(e: BaseException, client) -> str:
    """A session start failure as the owner's thread shows it (v0.13.1 L7-1): the exception's type and text,
    then the CLI's last ``CLI_TAIL_LINES`` stderr lines when the client kept any (``client.stderr_ring``)."""
    def one_line(text: str) -> str:   # a ProcessError's text carries newlines (Task 2 ruling)
        return " ".join(text.split())

    note = f"session failed to start: {one_line(errtext(e))}"
    ring = getattr(client, "stderr_ring", None)
    lines = [one_line(line) for line in ring.tail(CLI_TAIL_LINES)] if ring is not None else []
    return f"{note}; CLI said: {' | '.join(lines)}" if lines else note


# -- the turn gate -------------------------------------------------------

class TurnGate:
    """Which turn the CLI may get now, and in which mode (spec G14). Loop thread only.

    ``set_mode(mode)`` switches the client (a DragonOS mode; the caller maps it to the SDK's). ``mode`` is
    the mode the CLI runs in now (the PreToolUse hook reads it); ``session_mode`` the session's own, restored
    once nothing is in flight. ``applied(mode)`` is called when a session mode change takes effect.

    ``same_mode`` (an item lane's gate, Task 6): any turn in the mode the CLI runs now goes straight to the
    CLI's queue, so an owner message during a lane's long first prompt is not held as in 0.12.0; only a turn
    of another mode waits (G14 forbids only that)."""

    def __init__(self, set_mode: Callable[[str], Awaitable[None]], mode: str, *,
                 applied: Callable[[str], None] | None = None, same_mode: bool = False):
        self._set_mode = set_mode
        self._applied = applied
        self._same_mode = same_mode
        self.mode = mode
        self.session_mode = mode
        self.next_mode: str | None = None   # a session mode change waiting for the result
        self.kind: str | None = None        # "owner" | "system": the turn in flight
        self.pending = 0                    # queries sent whose result has not come
        self._reserved = False              # a turn owns the gate and is switching or sending
        self._busy = False                  # restoring the mode after a result
        self._waiters: deque[asyncio.Future] = deque()
        self._settler: asyncio.Task | None = None

    def busy(self) -> bool:
        return self.pending > 0 or self._reserved or self._busy or bool(self._waiters)

    def waiting(self) -> bool:
        return bool(self._waiters)

    def _straight(self, kind: str, mode: str) -> bool:
        # An owner message during an owner turn of the same mode: the CLI queues it (verified).
        if self._busy or self._reserved or self._waiters or mode != self.mode:
            return False
        if self._same_mode:
            return self.next_mode is None
        return kind == "owner" and self.kind == "owner" and self.pending > 0

    def holds(self, kind: str, mode: str) -> bool:
        """Whether a turn of this kind and mode would wait in DragonOS's queue now."""
        return not self._straight(kind, mode) and self.busy()

    async def turn(self, kind: str, mode: str, send: Callable[[], Awaitable[None]]) -> None:
        """Send one turn (``send`` queries the client) once the gate allows it, in ``mode``."""
        if self._straight(kind, mode):
            await self._send(send)
            return
        if self.busy():
            waiter = asyncio.get_running_loop().create_future()
            self._waiters.append(waiter)
            try:
                await waiter   # _wake reserves the gate for us before it resolves this
            except asyncio.CancelledError:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
                elif waiter.done() and not waiter.cancelled():
                    self._reserved = False   # woken as it was cancelled: pass the gate on
                    self._wake()
                raise
        else:
            self._reserved = True
        try:
            if mode != self.mode:
                await self._switch(mode)
            self.kind = kind
        except BaseException:
            self._reserved = False
            self._wake()
            raise
        self._reserved = False
        await self._send(send)

    async def _send(self, send) -> None:
        self.pending += 1
        try:
            await send()
        except BaseException:
            self.pending -= 1
            if self.pending == 0:
                self._idle()
            raise

    async def _switch(self, mode: str) -> None:
        await self._set_mode(mode)
        self.mode = mode

    def on_result(self) -> None:
        """A turn's result is in; with nothing left in flight the session's mode comes back."""
        if self.pending > 0:
            self.pending -= 1
        if self.pending == 0 and not self._busy:
            self._idle()

    def _idle(self) -> None:
        self._busy = True   # before the task runs: no turn may slip in ahead of the restore
        self._settler = asyncio.get_running_loop().create_task(self._settle())

    async def _settle(self) -> None:
        changed = False
        try:
            if self.next_mode is not None:
                self.session_mode, self.next_mode, changed = self.next_mode, None, True
            if self.mode != self.session_mode:
                await self._switch(self.session_mode)
            if changed and self._applied is not None:
                self._applied(self.session_mode)
        except Exception as e:  # noqa: BLE001 - a dead client: the session's end handles it
            log.warning("sessions: mode restore failed: %s", failtext(e))
        finally:
            self._busy = False
            self.kind = None
            self._wake()

    def _wake(self) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                self._reserved = True
                waiter.set_result(None)
                return

    async def set_session_mode(self, mode: str) -> bool:
        """Change the session's mode: now when nothing is in flight (True), else after the result (False)."""
        if self.busy():
            self.next_mode = mode
            return False
        self._reserved = True
        try:
            self.session_mode, self.next_mode = mode, None
            if self.mode != mode:
                await self._switch(mode)
        finally:
            self._reserved = False
            self._wake()
        if self._applied is not None:
            self._applied(mode)
        return True

    def cancel_waiters(self) -> int:
        """Drop the held turns (the session is closing); how many there were."""
        n = 0
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.cancel()
                n += 1
        return n


@dataclass
class OwnerSession(LaneSession):
    """Loop-thread state of one live owner session (the lane fields the gate and close paths use)."""
    gate: TurnGate | None = None
    cost_base: float = 0.0   # the connection's running total_cost_usd so far (results add the increase)
    tools: dict = field(default_factory=dict)   # tool_use id -> (name, short input) until its result


def _cursor(stored: dict | None) -> dict:
    return {k: stored[k] for k in ("n", "run", "seq") if k in stored} if stored else {}


def _inside(folder: str, directory: str) -> bool:
    """``folder`` is ``directory`` or below it, compared as pure paths of their own flavour (a laptop path
    reads the same on the box), case-folded on Windows."""
    a, b = pure_path(folder), pure_path(directory)
    if type(a) is not type(b):
        return False
    pa, pb = _parts(a), _parts(b)
    return len(pa) >= len(pb) and pa[:len(pb)] == pb


class SessionMixin:
    """Owner sessions on ``Runner`` (R1). Needs the Runner's store, cfg, clock, client_factory, _call, _spawn,
    _stamp, _seqs, _seq_lock, _close, _disconnect, _cancel_pending, _consume, _can_use_tool and _clear_pending.
    Its live sessions are ``_owner_sessions`` (B-4: never the lanes' ``_sessions``)."""

    def _session_setup(self, records: SessionStore | None = None) -> None:
        sc = self.cfg.sessions
        self.session_records = records if records is not None else SessionStore(
            self.store, rotate_mb=sc.rotate_mb, rotate_keep=sc.rotate_keep)
        # D9 run/seq from the lanes' counter, keyed apart from item ids.
        self.session_records.stamp = lambda sid, entry: self._stamp(("session", sid), entry)
        self._owner_sessions: dict[str, OwnerSession] = {}   # mutated on the loop thread only
        self._session_published: dict[str, str] = {}         # sid -> last state sent as a frame
        # Transport hooks (Task 7): (sid, frame) for delta, text, tool, card, answer, done, state frames.
        # ``on_delta``, when set, takes the delta frames instead of ``on_thread``.
        self.on_thread: Callable[[str, dict], None] | None = None
        self.on_delta: Callable[[str, dict], None] | None = None
        # Server factories per session record: the read tools (Task 9: the runner's ``_read_server``, none
        # without a store access) and the pinned store tools (Task 10).
        self.session_read_server: Callable[[Session], object] | None = (
            lambda rec: self._read_server(rec.sid, session=True))
        self.session_store_server: Callable[[Session], object] | None = None
        # Task 14 (P2): the auto-memory folder a session's CLI uses (the laptop host sets the root's); None: the
        # CLI's own per-folder default.
        self.session_memory_dir: Callable[[Session], str | None] | None = None
        # Task 10 (R18): Dragon's owner-turn nonces, per sid, oldest first: pushed when the owner turn goes to
        # the CLI, taken off at its result. This process's memory only (never a record, a file or an env).
        self._dragon_nonces: dict[str, deque[str]] = {}
        # Task 16 (G10): the record card goes up as the close ends here (no Claude home on this runner); a host
        # with a Claude home turns this off and raises it after its end push (``session_record_card``).
        self.record_card_at_close = True
        # v0.13.1 H2 (S-2): ``session_guard(rec)`` runs on every connect after the record read; it raises
        # LaneError to refuse. A host sets its own (``LaneHost._session_guard``); the default lets all through.
        self.session_guard: Callable[[Session], None] = no_guard
        # Harden H2/H3: whether a session is Dragon (store tools, the owner-turn nonce, no record turn). Serve's runner
        # reads its own record; a host sets its own (``LaneHost``: its ``DRAGON``), so a local record's ``pinned`` is
        # never read there.
        self.session_pinned: Callable[[Session], bool] = lambda rec: bool(rec.pinned)

    # -- sync wrappers (off-loop callers) --------------------------------
    def session_create(self, *, name: str, host: str, folder: str, mode: str, item_id: str = "",
                       pinned: bool = False) -> Session:
        return self._call(self._session_create(name, host, folder, mode, item_id, pinned))

    def session_send(self, sid: str, text: str, *, device: str = "", system: bool = False,
                     mode: str | None = None, nonce: str | None = None) -> dict:
        """``{"queued", "state"}``: queued when the turn waits in DragonOS's queue for a turn in flight.
        ``nonce`` (Task 10): serve's nonce of a pinned session's owner turn, kept in memory for that turn."""
        return self._call(self._session_send(sid, text, device, system, mode, nonce), CONNECT_CALL_TIMEOUT)

    def dragon_nonce(self, sid: str) -> str | None:
        """The nonce of the pinned session's owner turn in flight (loop thread), else None: a system turn,
        no live client, or no owner turn with a nonce."""
        live = self._owner_sessions.get(sid)
        if live is None or live.stopping is not None or live.gate is None or live.gate.kind != "owner":
            return None
        nonces = self._dragon_nonces.get(sid)
        return nonces[0] if nonces else None

    def session_reply(self, sid: str, prompt_id: str, *, answers=None, decision: str | None = None,
                      text: str = "") -> dict:
        return self._call(self._session_reply(sid, prompt_id, answers, decision, text), CONNECT_CALL_TIMEOUT)

    def session_interrupt(self, sid: str) -> None:
        self._call(self._session_interrupt(sid))

    def session_park(self, sid: str) -> Session:
        return self._call(self._session_park(sid, "owner"))

    def session_close(self, sid: str, *, task_ended: bool = False, record_turn: bool | None = None) -> Session:
        """Close a free session; an attached one is refused (``ATTACHED_CLOSE``): it stops with its task
        (``task_ended``: a session host's ``close`` work, which serve decided). ``record_turn`` (Task 16): serve's
        word on the record turn (it holds the proposals); None decides from this record. The record turn may take
        ``sessions.record_turn_s``, so the call waits that long on top of the usual."""
        return self._call(self._session_close(sid, task_ended=task_ended, record_turn=record_turn),
                          timeout=CALL_TIMEOUT + self.cfg.sessions.record_turn_s)

    def session_record_card(self, sid: str, changed_memory: list[str], proposals: dict | None = None) -> dict | None:
        """Task 16 (G10): raise the session's record card (``session_end.record_card``) from its proposals (serve's
        copy when given: a host's record has none) and the memory files changed; the card, or None (none due)."""
        return self._call(self._session_record_card(sid, changed_memory, proposals))

    def session_record_reply(self, sid: str, reply: dict, *, home=None) -> dict:
        """The owner's answer to the record card of a session this runner holds (``session_end.apply_record``):
        the store writes here, the reverts in ``home`` (None: none here, they come back in ``revert``)."""
        return self._call(self._session_record_reply(sid, reply, home))

    def session_record_done(self, sid: str, card_id: str, line: str) -> None:
        """A host's end of an answered record card: the card off the record (``session_end.answered``), one line."""
        self._call(self._session_record_done(sid, card_id, line))

    def session_reopen(self, sid: str) -> Session:
        return self._call(self._session_reopen(sid))

    def session_set_mode(self, sid: str, mode: str) -> Session:
        return self._call(self._session_set_mode(sid, mode), CONNECT_CALL_TIMEOUT)   # may wait on a connect

    def session_propose(self, sid: str, batch: list, *, source: str = "") -> Session:
        """Task 9: one ``propose_record`` call's checked entries (``storetools.check_batch``) into the session's
        ``proposals``, all in one save (serve's route for a host's proposal on a session this runner holds).
        ``source`` (harden S-12): the calling device's name, kept as each entry's ``from``."""
        return self._call(self._session_propose(sid, batch, source))

    def session_ring(self, sid: str, on: bool) -> Session:
        """Spec G11: the session's Ring anyway flag and its transcript note (the push effect is Task 17)."""
        return self._call(self._session_ring(sid, on))

    # -- restart and remote work (Task 8) ---------------------------------
    def sessions_on_start(self) -> list[str]:
        """Spec G13, before the loop exists: this host's sessions left ``starting``/``working``/``asks``/
        ``idle`` have no process, so they rest: ``parked`` (``idle`` when there is no Claude session id to
        resume). One with a turn in flight (``working``) gets ``RESTART_LINE``; nothing is re-sent. An open
        card stays open (a free session's answer resumes it). Another host's records are never touched.
        The sids rested."""
        rested = []
        for rec in self.session_records.list():
            try:
                if rec.host != self.cfg.host_role or rec.state not in RESTART_PARKS:
                    continue
                in_flight = rec.state == "working"
                rec.state = "parked" if rec.claude_session_id else "idle"
                self._save_session(rec)
                if in_flight:
                    self._session_note_entry(rec.sid, RESTART_LINE)
                rested.append(rec.sid)
            except Exception as e:  # noqa: BLE001 - one record must not stop the start
                log.warning("sessions: could not rest %s on start: %s", rec.sid, failtext(e))
        return rested

    def session_work(self, role: str, *, pinned: bool | None = None) -> list[dict]:
        """What host ``role`` has to do for its sessions, from the files (a restart loses nothing): one
        ``{"sid", "action", "entry"}`` per waiting delivery, oldest first, the action from its type
        (``WORK_ACTIONS``). The host acknowledges each with a ``delivered`` entry. Reads only. ``pinned`` (harden
        H3, serve's records): True only Dragon's work (the Dragon host's poll), False all but Dragon's."""
        work: list[dict] = []
        for rec in sorted(self.session_records.list(), key=lambda s: s.sid):
            if rec.host != role or (pinned is not None and bool(rec.pinned) != pinned):
                continue
            try:
                waiting = self.session_records.undelivered(rec.sid)
            except (OSError, UnicodeDecodeError) as e:
                log.warning("sessions: transcript of %s unreadable: %s", rec.sid, errtext(e))
                continue
            for entry in waiting:
                action = WORK_ACTIONS.get(entry.get("type"))
                if action is not None:
                    work.append({"sid": rec.sid, "action": action, "entry": entry})
        return work

    # -- Make it a task, Open a session on this (Task 11, spec G9) --------
    def session_attach(self, sid: str) -> Item:
        """Make it a task: a task item for the free session ``sid`` and a lane record pointing at it (G9). The
        session keeps its mode, folder and branch (no worktree); its owner turns stay its own, in its mode.
        Again on an attached session: its item. LaneError for Dragon or a closed session."""
        return self._call(self._session_attach(sid))

    def session_open_on_item(self, item_id: str, first_line: str = "") -> dict:
        """Open a session on this (G9): ``{"sid" | "item_id", "started"}``. A task made from a session: that
        session's thread. A live or parked lane (a record still running, or one with a Claude session to
        resume): its thread; nothing starts until the owner types. No lane: today's Start (placement,
        worktree, the item prompt as the first turn), then ``first_line`` as the owner's message after it.
        LaneNotFound for an unknown item; the start's own errors otherwise."""
        try:
            self.store.get(item_id)
        except KeyError:
            raise LaneNotFound(f"item not found: {item_id}") from None
        lane = self.lanes.get(item_id)
        if lane is not None and lane.session:
            return {"sid": lane.session, "started": False}
        if lane is not None and (lane.state != "stopped" or lane.session_id):
            return {"item_id": item_id, "started": False}
        line = first_line.strip()
        try:
            self.start(item_id)
        except LaneStartSlow as slow:
            # The start goes on (git is slow): the owner's line follows it once it is done, never lost.
            if line:
                slow.future.add_done_callback(lambda f: self._after_slow_start(item_id, line, f))
            return {"item_id": item_id, "started": True}
        if line:
            self.send(item_id, line)   # a remote host's start: a delivery after the request
        return {"item_id": item_id, "started": True}

    def _after_slow_start(self, item_id: str, line: str, future) -> None:
        """The owner's first line after a start that outlived the call (``LaneStartSlow``): sent on the loop
        once the start is done (a failed start drops it, with a lane note)."""
        if future.cancelled() or future.exception() is not None:
            log.warning("sessions: %s: start failed; first line not sent", item_id)
            return
        # Any thread (a future already done runs this in the caller's): the send goes on the loop.
        self.loop.call_soon_threadsafe(lambda: self._spawn(self._first_line(item_id, line)))

    async def _first_line(self, item_id: str, line: str) -> None:
        try:
            role = self.remote_role(item_id)
            if role is not None or self.is_offline(item_id):
                await self._deliver(item_id, {"type": "send", "text": line}, role)
            else:
                await self._send(item_id, line)
        except Exception as e:  # noqa: BLE001 - a background task: the note says it
            self._stop_note(item_id, f"first line not sent: {failtext(e)}")

    def session_lane_open(self, item_id: str) -> bool:
        """The item's lane points at a session that is not closed (an answer to the item stops it, G9)."""
        try:
            lane = self.lanes.get(item_id)
            rec = self.session_records.get(lane.session) if lane is not None and lane.session else None
        except (OSError, ValueError):
            return False
        return rec is not None and rec.state != "closed"

    def _session_project(self, rec: Session) -> str:
        """The store project whose folder on the session's host holds the session's folder (the deepest one),
        else ``NO_PROJECT``."""
        best, depth = NO_PROJECT, -1
        for project in self.store.list_projects():
            directory = host_dir(project, rec.host)
            if directory is None or not _inside(rec.folder, str(directory)):
                continue
            n = len(_parts(pure_path(str(directory))))
            if n > depth:
                best, depth = project.slug, n
        return best

    def _task_body(self, sid: str) -> str:
        """The first owner message and the last Done line (the last line of the newest assistant text)."""
        first = next((e.get("text") for e in self.session_records.transcript(sid, after=0)
                      if e.get("kind") == "owner" and e.get("role") != "context"
                      and isinstance(e.get("text"), str) and e["text"].strip()), "")
        done = ""
        for entry in reversed(self.session_records.transcript(sid)):
            text = entry.get("text")
            if entry.get("kind") == "text" and isinstance(text, str) and text.strip():
                done = [ln for ln in text.strip().splitlines() if ln.strip()][-1].strip()
                break
        return "\n\n".join(part.strip() for part in (first, done) if part and part.strip())

    def _free_task_id(self) -> str:
        while True:
            item_id = self.store.next_id(TASK_ID_PREFIX)
            try:
                self.store.get(item_id)
            except KeyError:
                return item_id

    async def _session_attach(self, sid: str) -> Item:
        rec = self._session_get(sid)
        if self.session_pinned(rec):
            raise LaneError(NOT_A_TASK)
        if rec.item_id:
            try:
                return self.store.get(rec.item_id)
            except KeyError:
                pass   # its item is gone: a new one
        if rec.state == "closed":
            raise LaneError("session closed; reopen it first")
        mode = "ask" if rec.mode == "bypass" else rec.mode   # G14: a task never runs unattended in bypass
        item = Item(id=self._free_task_id(), kind="task", state="in-progress", title=rec.name,
                    body=self._task_body(sid), project=self._session_project(rec), source=TASK_SOURCE,
                    extra={"session": sid, "lane_mode": mode})
        self.store.save(item)
        self.store.ledger(item.id, by="owner", note=f"made a task from session {sid}")
        now = _now()
        live = rec.state in LIVE_SESSION_STATES or rec.state == "waiting-host"
        self._save_lane(Lane(item_id=item.id, host=rec.host, cwd=rec.folder, session_id=rec.claude_session_id,
                             state="idle" if live else "stopped", started=now, last_activity=now, run=rec.run,
                             mode=mode, session=sid))
        self._ledger(item.id, f"lane points at session {sid}")
        if not live:   # a stop line the dead-prompt sweep keeps: nothing ended, the session's card stays (G13)
            self._ledger(item.id, f"lane stopped: {SESSION_PARKED_STOP}")
        rec = self._session_get(sid)
        rec.item_id = item.id
        self._save_session(rec)
        self._session_note_entry(sid, f"made a task: {item.id}")
        self._frame(sid, {"type": "state", "state": rec.state})   # the list's row gets its badge
        return self.store.get(item.id)

    def _attached_lane(self, rec: Session | None) -> Lane | None:
        """The lane record that points at this attached session, else None."""
        if rec is None or not rec.item_id:
            return None
        try:
            lane = self.lanes.get(rec.item_id)
        except (OSError, ValueError):
            return None
        return lane if lane is not None and lane.session == rec.sid else None

    def _session_lane_sync(self, rec: Session) -> None:
        """The attached lane carries the session's Claude session id (the item's lane view shows it)."""
        lane = self._attached_lane(rec)
        if lane is not None and rec.claude_session_id and lane.session_id != rec.claude_session_id:
            lane.session_id = rec.claude_session_id
            self._save_lane(lane)

    def _session_lane_resumed(self, sid: str) -> None:
        """A process for an attached session whose lane was stopped: the lane runs again (as a send resumes a
        stopped lane today)."""
        lane = self._attached_lane(self.session_records.get(sid))
        if lane is None or lane.state != "stopped":
            return
        lane.state, lane.last_activity = "idle", _now()
        self._save_lane(lane)
        self._ledger(lane.item_id, "lane resumed")
        self._mark_in_progress(lane.item_id)   # B-5: a no-op for an item already in-progress

    def _session_lane_ended(self, sid: str, note: str) -> None:
        """An attached session lost its process without a stop: its lane is stopped with a stop line (so the
        dead-prompt sweep denies a permission card on it, as on any lane that ended without the owner's Stop)."""
        lane = self._attached_lane(self.session_records.get(sid))
        if lane is None or lane.state == "stopped":
            return
        lane.state, lane.last_activity = "stopped", _now()
        self._save_lane(lane)
        self._ledger(lane.item_id, f"lane stopped: {note}")

    # -- records, frames -------------------------------------------------
    def _session_kind(self) -> RecordKind:
        return RecordKind("session", self._owner_sessions, self.session_records.get,
                          self._save_session, self._session_append, self._no_ledger, "asks",
                          "working", frozenset({"parked", "closed"}), opened=self._session_card,
                          noun="session")

    def _no_ledger(self, sid: str, note: str) -> None:
        """R5: a session's transcript is its ledger; the card entries are already there."""

    def _session_get(self, sid: str) -> Session:
        try:
            rec = self.session_records.get(sid)
        except ValueError:
            rec = None
        if rec is None:
            raise LaneNotFound(f"session not found: {sid}")
        return rec

    def _save_session(self, rec: Session) -> None:
        self.session_records.save(rec)
        if rec.item_id:
            self._session_lane_sync(rec)
        if self._session_published.get(rec.sid) != rec.state:
            self._session_published[rec.sid] = rec.state
            self._frame(rec.sid, {"type": "state", "state": rec.state})

    def _session_append(self, sid: str, entry: dict) -> dict | None:
        stored = self.session_records.append(sid, entry)
        self._take_deleted()
        return stored

    def _take_deleted(self) -> None:
        """B-8: one ledger line per rotated transcript file the store deleted (keyed by the sid)."""
        for name in self.session_records.pop_deleted():
            note = f"session transcript deleted: {name}"
            ledger_free = getattr(self.store, "ledger_free", None)
            if ledger_free is None:   # a host's store: no ledger here
                log.info("sessions: %s", note)
                continue
            try:
                ledger_free(name.split("/", 1)[0], by="dragonos", note=note)
            except Exception as e:  # noqa: BLE001 - the transcript line is in; only the record is lost
                log.warning("sessions: %s (ledger line failed: %s)", note, failtext(e))

    def _frame(self, sid: str, frame: dict, *, delta: bool = False) -> None:
        callback = (self.on_delta or self.on_thread) if delta else self.on_thread
        if callback is None:
            return
        try:
            callback(sid, frame)
        except Exception as e:  # noqa: BLE001 - a listener never fails a session
            log.warning("sessions: %s: thread frame failed: %s", sid, failtext(e))

    def _session_card(self, sid: str, prompt: Prompt) -> None:
        # The card's class rides along (G7): a card-only one opens the confirm sheet on the page.
        self._frame(sid, {"type": "card", "prompt": card_json(prompt, self.cfg.surface)})

    def _session_note_entry(self, sid: str, text: str) -> None:
        self._session_append(sid, {"kind": "note", "text": text})

    def _session_own_tool(self, sid: str, tool_name: str) -> str | None:
        """``allow`` (a read tool; a store tool of the pinned session in an open owner turn), ``deny`` (a store
        tool anywhere else, G8), or None (the card gate decides)."""
        if tool_name in READ_MCP_NAMES:
            return "allow"
        if not tool_name.startswith(f"mcp__{STORE_SERVER}__"):
            return None
        rec = self.session_records.get(sid)
        return "allow" if (rec is not None and self.session_pinned(rec) and tool_name in STORE_MCP_NAMES
                           and self.dragon_nonce(sid) is not None) else "deny"

    def session_propose_here(self, sid: str, batch: list, source: str = "") -> Session:
        """Loop thread (the read server's ``propose_record`` runs there): append a batch of ``(kind, entry)``
        to the session's ``proposals``, each checked again, in one save (all or none); the session-end card
        reads them (G10). ``source``: the caller's device name, each entry's ``from`` (serve's route). ValueError
        on a bad entry or sid; ``ProposalCap`` past PROPOSALS_MAX of a kind (harden S-12, every caller)."""
        checked = [(kind, check_proposal(kind, entry)) for kind, entry in batch]
        if source:
            checked = [(kind, {**entry, "from": source}) for kind, entry in checked]
        try:
            rec = self.session_records.get(sid)
        except ValueError:
            rec = None
        if rec is None:
            raise ValueError(f"no session {sid}")
        cap_proposals(rec.proposals, checked)
        proposals = rec.proposals if isinstance(rec.proposals, dict) else {}
        for kind, entry in checked:
            proposals.setdefault(kind, []).append(entry)
        rec.proposals = proposals
        self._save_session(rec)
        return rec

    async def _session_propose(self, sid: str, batch: list, source: str = "") -> Session:
        self._session_get(sid)
        try:
            return self.session_propose_here(sid, batch, source)
        except ProposalCap as e:
            raise LaneError(str(e)) from None   # 409 on serve's route
        except ValueError as e:
            raise LaneInvalid(str(e)) from None

    def _next_nonce(self, sid: str) -> None:
        nonces = self._dragon_nonces.get(sid)
        if nonces:
            nonces.popleft()
        if not nonces:
            self._dragon_nonces.pop(sid, None)

    def _drop_nonce(self, sid: str, nonce: str) -> None:
        nonces = self._dragon_nonces.get(sid)
        if nonces and nonce in nonces:
            nonces.remove(nonce)
        if not nonces:
            self._dragon_nonces.pop(sid, None)

    def _session_rest(self, sid: str, note: str) -> None:
        """The session has no process now: parked (or idle when it never got a Claude session id)."""
        rec = self.session_records.get(sid)
        if rec is None or rec.state == "closed":
            return
        rec.state = "parked" if rec.claude_session_id else "idle"
        self._save_session(rec)
        self._session_note_entry(sid, note)
        self._session_lane_ended(sid, note)

    # -- loop-thread work ------------------------------------------------
    async def _session_create(self, name, host, folder, mode, item_id, pinned) -> Session:
        if mode not in SESSION_MODES:
            raise LaneError(f"unknown mode: {mode}")
        if host not in SESSION_HOSTS:
            raise LaneError(f"unknown host: {host}")
        now = _now()
        rec = Session(sid=self.session_records.new_sid(), name=name, host=host, folder=folder,
                      mode=mode, state="idle", item_id=item_id, pinned=pinned, created=now,
                      last_activity=now)
        self._save_session(rec)
        return rec

    async def _session_connect(self, sid: str) -> OwnerSession:
        """The live session, connecting a client first when it has none (resumed by id when it has one). A failed
        connect closes the gate listener it opened unless a live session of ``sid`` owns it."""
        try:
            return await self._session_connect_once(sid)
        except BaseException:
            self._gate_drop_unowned("session", sid)
            raise

    async def _session_connect_once(self, sid: str) -> OwnerSession:
        while True:
            live = self._owner_sessions.get(sid)
            if live is None:
                break
            if live.stopping is not None:
                await asyncio.shield(live.stopping)
                continue
            ok = await asyncio.shield(live.ready)
            if ok and self._owner_sessions.get(sid) is live:
                return live
            raise LaneError("session stopped while starting")
        rec = self._session_get(sid)
        if rec.state == "closed":
            raise LaneError("session closed; reopen it first")
        # H2 (S-2): the host's guard on every connect (mode, folder, pinned), before any option is built, so an
        # edited local session.yml never reaches the CLI. It settles a copy (the host's folder, its own pinned):
        # the options are built from that copy; the record keeps its fields.
        view = replace(rec)
        try:
            self.session_guard(view)
        except LaneError as e:
            self._session_note_entry(sid, f"{GUARD_NOTE}: {e}")
            raise
        loop = asyncio.get_running_loop()
        live = OwnerSession(client=None, ready=loop.create_future(), last_mono=self.clock())
        live.gate = TurnGate(lambda m: live.client.set_permission_mode(SDK_MODE[m]), view.mode,
                             applied=lambda m: self._session_mode_applied(sid, m))
        # v0.13.2 Task 6: the session's git/gh gate listener, before the options (Task 7 puts the env in).
        memory_dir = self.session_memory_dir(view) if self.session_memory_dir else None
        tmp = str(session_tmp(self.cfg, sid))
        if getattr(self, "gate_server", None) is not None:
            live.gate_env = self._gate_open("session", sid, folder=view.folder,
                                            roots=session_roots(self.cfg, memory_dir, tmp))
        if live.gate_env:
            live.gate_kind, live.gate_rid = "session", sid
        extra_env = gate_env(self.cfg, sid, live.gate_env, gate_on=getattr(self, "gated", False))
        if self.cfg.host_role == "laptop":   # V-3: only the laptop's sessions carry the PAT (box sessions never)
            extra_env.update(laptop_git_env(self.cfg, shutil.which("gh") or "gh"))
        read = self.session_read_server(view) if self.session_read_server else None
        store_server = (self.session_store_server(view)
                        if view.pinned and self.session_store_server else None)
        options = session_options(view, self.cfg, read_server=read, store_server=store_server,
                                  get_mode=lambda: live.gate.mode,
                                  owner_turn=lambda: self.dragon_nonce(sid) is not None,
                                  memory_dir=memory_dir, extra_env=extra_env,
                                  gated=getattr(self, "gated", False))
        strip_parent_env()
        run = uuid.uuid4().hex[:12]   # D9: every connect is a new run
        with self._seq_lock:
            self._seqs[("session", sid)] = [run, 0]
        rec.run, rec.state = run, "starting"
        self._save_session(rec)
        live.client = self.client_factory(options, self._can_use_tool(sid, "session"))
        self._owner_sessions[sid] = live   # reserved before the first await
        try:
            try:
                await live.client.connect()
            except Exception as e:
                if self._owner_sessions.get(sid) is live:
                    self._owner_sessions.pop(sid, None)
                await self._disconnect(live)
                note = start_failure_note(e, live.client)
                self._session_rest(sid, note)
                raise LaneError(note) from e
            except asyncio.CancelledError:
                # A sync call that gave up (``_call`` cancels) or a shutdown: never a half-started session.
                if self._owner_sessions.get(sid) is live:
                    self._owner_sessions.pop(sid, None)
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.shield(self._disconnect(live))   # best effort: the CLI must not leak
                self._session_rest(sid, START_CANCELLED_NOTE)
                raise
            if self._owner_sessions.get(sid) is not live:
                await self._disconnect(live)
                raise LaneError("session stopped while starting")
            live.consumer = loop.create_task(self._consume(sid, live, "session"))
            rec = self._session_get(sid)
            rec.state = "asks" if rec.pending is not None else "idle"
            rec.last_activity = _now()
            self._save_session(rec)
            self._session_lane_resumed(sid)
            live.ready.set_result(True)
            return live
        finally:
            if not live.ready.done():
                live.ready.set_result(False)

    async def _session_send(self, sid: str, text: str, device: str, system: bool,
                            mode: str | None, nonce: str | None = None) -> dict:
        rec = self._session_get(sid)
        if rec.state == "closed":
            raise LaneError("session closed; reopen it first")
        if mode is not None and mode not in SESSION_MODES:
            raise LaneError(f"unknown mode: {mode}")
        if system or not self.session_pinned(rec):
            nonce = None   # a system turn opens no window; only Dragon's owner turns carry one
        if system:
            kind = "system"
            turn_mode = SYSTEM_MODE if mode in (None, "bypass") else mode
            entry = {"kind": "owner", "role": "context", "text": text}
        else:
            kind = "owner"
            if mode is not None:
                await self._session_set_mode(sid, mode)
            turn_mode = mode or rec.mode
            entry = {"kind": "owner", "text": text, "device": device}
        live = await self._session_connect(sid)
        self._session_append(sid, entry)
        if not system:
            rec = self._session_get(sid)
            rec.last_owner_turn = rec.last_activity = _now()
            self._save_session(rec)
        held = live.gate.holds(kind, turn_mode)
        turn = live.gate.turn(kind, turn_mode, lambda: self._session_query(sid, live, text, nonce))
        if held:
            self._spawn(self._session_held(sid, turn))
        else:
            await turn
        return {"queued": held, "state": self._session_get(sid).state}

    async def _session_held(self, sid: str, turn) -> None:
        try:
            await turn
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a background task: the session's end is noted already
            log.warning("sessions: %s: held turn not sent: %s", sid, failtext(e))

    async def _session_query(self, sid: str, live: OwnerSession, text: str, nonce: str | None = None) -> None:
        if self._owner_sessions.get(sid) is not live or live.stopping is not None:
            raise LaneError("session stopped")
        if nonce:   # the owner turn's window opens as it goes to the CLI (its result closes it)
            self._dragon_nonces.setdefault(sid, deque()).append(nonce)
        rec = self.session_records.get(sid)
        if rec is not None:
            if rec.pending is None:
                rec.state = "working"
            rec.last_activity = _now()
            self._save_session(rec)
        live.last_mono = self.clock()
        try:
            await live.client.query(text)
        except Exception as e:
            if nonce:
                self._drop_nonce(sid, nonce)
            await self._session_detach(sid)
            self._session_rest(sid, f"session error: {failtext(e)}")
            raise LaneError(f"session send failed: {failtext(e)}") from e

    async def _session_note(self, sid: str, text: str) -> None:
        """The owner's note on an allowed call, as the owner's next message (like the lanes' _note)."""
        try:
            await self._session_send(sid, text, "", False, None)
        except Exception as e:  # noqa: BLE001 - a background task
            log.warning("sessions: %s: owner note not sent: %s", sid, failtext(e))

    def _on_session_message(self, sid: str, live: OwnerSession, message: object) -> None:
        if self._owner_sessions.get(sid) is not live:
            return
        live.last_mono = self.clock()
        if isinstance(message, StreamEvent):
            event = message.event or {}
            d = event.get("delta") or {}
            if event.get("type") == "content_block_delta" and d.get("type") == "text_delta" \
                    and d.get("text"):
                self._frame(sid, {"type": "delta", "text": d["text"]}, delta=True)
            return   # deltas are never stored
        rec = self.session_records.get(sid)
        if rec is None:
            return
        finished = False
        for entry in entries_from_message(message):
            stored = self._session_append(sid, entry)
            kind, cur = entry["kind"], _cursor(stored)
            if kind == "system" and entry.get("session_id"):
                rec.claude_session_id = entry["session_id"]
            elif kind == "text":
                self._frame(sid, {"type": "text", "text": entry["text"], **cur})
            elif kind == "tool_use":
                live.tools[entry["id"]] = (entry["name"], str(entry["input"])[:TOOL_INPUT_CUT])
            elif kind == "tool_result":
                name, short = live.tools.pop(entry["tool_use_id"], ("", ""))
                ok = not entry["is_error"]
                lines = str(entry.get("text") or "").strip().splitlines()
                line = "ok" if ok else ((lines[0] if lines else "") or "error")[:TOOL_ERROR_CUT]
                self._frame(sid, {"type": "tool", "name": name, "input": short, "ok": ok,
                                  "result": line, **cur})
            elif kind == "result":
                finished = True
                turn = live.gate.kind if live.gate is not None else None
                if turn == "owner":
                    self._next_nonce(sid)
                if entry.get("session_id"):
                    rec.claude_session_id = entry["session_id"]
                rec.turns += int(entry.get("num_turns") or 0)
                added, live.cost_base = _usage_delta(live.cost_base, entry.get("cost_usd"))
                rec.cost_usd = round(rec.cost_usd + (added or 0.0), 9)
                self._frame(sid, {"type": "done", "subtype": entry.get("subtype"),
                                  "duration_ms": getattr(message, "duration_ms", None),
                                  "turns": entry.get("num_turns"), "is_error": entry.get("is_error"),
                                  "turn": turn or "owner", **cur})
        rec.last_activity = _now()
        if finished:
            live.turn_done.set()
            live.gate.on_result()
            rec.state = "asks" if rec.pending is not None else (
                "working" if live.gate.pending else "idle")
        self._save_session(rec)

    async def _session_stream_ended(self, sid: str, live: OwnerSession, note: str) -> None:
        """The client went away under us (not a park or close): parked; an open card stays open."""
        if self._owner_sessions.get(sid) is not live or live.stopping is not None:
            return
        self._owner_sessions.pop(sid, None)   # first: the card's cancel then keeps the card
        self._dragon_nonces.pop(sid, None)
        live.gate.cancel_waiters()
        self._cancel_pending(live)
        await self._disconnect(live)
        self._session_rest(sid, note)

    async def _session_reply(self, sid: str, prompt_id: str, answers, decision, text: str) -> dict:
        rec = self._session_get(sid)
        prompt = rec.pending
        if prompt is None:
            raise LaneError("no pending prompt")
        if prompt.id != prompt_id:
            raise LaneError("prompt id mismatch")
        text = text or ""
        entry = reply_entry(prompt, answers, decision, text)
        live = self._owner_sessions.get(sid)
        future = live.pending_future if live is not None else None
        if future is not None and not future.done():
            # Live: the SDK callback waits; cleared here so a second reply cannot slip in.
            self._clear_pending(sid, prompt.id, kind="session")
            self._answered(sid, entry)
            live.last_mono = self.clock()
            future.set_result((entry.get("answers"), entry.get("decision"), text))
            return entry
        # Parked (or a card left by an earlier run): the call is gone with that turn, so the answer
        # goes in as text on the resumed session, a system turn (spec G14).
        if rec.state == "closed":
            raise LaneError("session closed; reopen it first")
        self._gate_remember_late("session", sid, prompt, entry.get("decision"))
        live = await self._session_connect(sid)
        rec = self._session_get(sid)
        if rec.pending is None or rec.pending.id != prompt.id:
            raise LaneError("no pending prompt")   # answered by a concurrent reply
        rec.pending = None
        self._save_session(rec)
        words = reply_prompt(prompt, entry.get("answers"), entry.get("decision"), text)
        try:
            await live.gate.turn("system", SYSTEM_MODE,
                                 lambda: self._session_query(sid, live, words))
        except Exception as e:
            rec = self.session_records.get(sid)
            if rec is not None and rec.pending is None:
                rec.pending = prompt   # undelivered: keep it answerable
                self._save_session(rec)
            raise LaneError(f"session reply failed: {failtext(e)}") from e
        self._answered(sid, entry)
        return entry

    def _answered(self, sid: str, entry: dict) -> None:
        stored = self._session_append(sid, entry)
        frame = {k: v for k, v in (stored or entry).items() if k != "kind"}
        self._frame(sid, {**frame, "type": "answer"})

    async def _session_interrupt(self, sid: str) -> None:
        self._session_get(sid)
        live = self._owner_sessions.get(sid)
        if live is None or live.stopping is not None or not _is_ready(live):
            return
        in_flight = live.gate.pending > 0   # a result is due only for a turn the CLI has
        live.turn_done.clear()
        await live.client.interrupt()
        self._session_note_entry(sid, "interrupted by the owner")
        if in_flight:
            self._spawn(self._interrupt_watch(sid, live))

    async def _interrupt_watch(self, sid: str, live: OwnerSession) -> None:
        """F-8: the CLI ends an interrupted turn with a result (``error_during_execution``); when none comes in
        ``INTERRUPT_PARK_S`` the session parks, so a Stop never leaves it busy."""
        try:
            await asyncio.wait_for(live.turn_done.wait(), INTERRUPT_PARK_S)
            return
        except asyncio.TimeoutError:
            pass
        await self._session_stream_ended(sid, live, INTERRUPT_PARK_NOTE)

    async def _session_set_mode(self, sid: str, mode: str) -> Session:
        if mode not in SESSION_MODES:
            raise LaneError(f"unknown mode: {mode}")
        rec = self._session_get(sid)
        live = self._owner_sessions.get(sid)
        if live is not None and live.stopping is None:
            await asyncio.shield(live.ready)
            if self._owner_sessions.get(sid) is live and _is_ready(live):
                if rec.mode != mode or live.gate.next_mode is not None:
                    await live.gate.set_session_mode(mode)
                return self._session_get(sid)
        self._session_mode_applied(sid, mode)   # no process: the next connect uses it
        return self._session_get(sid)

    def _session_mode_applied(self, sid: str, mode: str) -> None:
        """R5: the record's mode and one transcript note ``mode: <old> -> <new>``."""
        rec = self.session_records.get(sid)
        if rec is None or rec.mode == mode:
            return
        old, rec.mode = rec.mode, mode
        # The note first: a reader that sees the new mode on the record always finds its note.
        self._session_note_entry(sid, f"mode: {old} -> {mode}")
        self._save_session(rec)

    async def _session_detach(self, sid: str) -> int:
        """Close the session's client (an open card stays on the record); the held turns dropped."""
        live = self._owner_sessions.get(sid)
        if live is None:
            return 0
        if live.stopping is not None:
            await asyncio.shield(live.stopping)
            return 0
        live.stopping = asyncio.get_running_loop().create_future()
        try:
            self._owner_sessions.pop(sid, None)   # first: the card's cancel then keeps the card
            self._dragon_nonces.pop(sid, None)    # no client, no owner turn
            dropped = live.gate.cancel_waiters() if live.gate is not None else 0
            await self._close(live)
            return dropped
        finally:
            live.stopping.set_result(None)

    async def _session_park(self, sid: str, why: str) -> Session:
        # A shutdown that cuts a turn off says so (G13), like the next start would after a crash.
        cut = why == "shutdown" and self._session_get(sid).state == "working"
        dropped = await self._session_detach(sid)
        rec = self._session_get(sid)
        if rec.state not in ("parked", "closed"):
            rec.state = "parked"
            self._save_session(rec)
            self._session_note_entry(sid, f"parked: {why}")
        if dropped:
            self._session_note_entry(sid, f"{dropped} held message(s) not sent")
        if cut:
            self._session_note_entry(sid, RESTART_LINE)
        return rec

    async def _session_ring(self, sid: str, on: bool) -> Session:
        rec = self._session_get(sid)
        if rec.ring_anyway != on:
            rec.ring_anyway = on
            self._save_session(rec)
            self._session_note_entry(sid, f"ring anyway: {'on' if on else 'off'}")
        return rec

    async def _session_close(self, sid: str, *, task_ended: bool = False,
                             record_turn: bool | None = None) -> Session:
        """Close the session. An attached one only when its task's lane ends with the item (``task_ended``,
        the stop path); the owner's Close is refused (G9: stop the lane or move the item). Task 16 (G10): first the
        record turn when one is due, then the close; the record card follows (here, or after a host's end push).
        Closing withdraws an open permission or question card, never an end card: the record card is raised at
        the close and stays until answered (Reopen keeps it)."""
        rec = self._session_get(sid)
        if rec.state == "closed":
            return rec
        if rec.item_id and not task_ended:
            raise LaneError(ATTACHED_CLOSE)
        view = replace(rec, pinned=self.session_pinned(rec))   # H2: a host's own pinned, never the record's
        if not view.pinned and (session_end.needs_record_turn(view) if record_turn is None else record_turn):
            await self._record_turn(sid)
        await self._session_detach(sid)
        rec = self._session_get(sid)
        if rec.pending is not None:
            self._clear_pending(sid, rec.pending.id, "session closed: card withdrawn", kind="session")
            rec = self._session_get(sid)
        rec.state, rec.closed = "closed", _now()
        self._save_session(rec)
        self._session_note_entry(sid, "session closed")
        if self.record_card_at_close:
            await self._session_record_card(sid, [], None)
            rec = self._session_get(sid)
        return rec

    # -- the session-end record card (Task 16, spec G10) ------------------
    async def _record_turn(self, sid: str) -> None:
        """One system turn asking the session for its proposals (``RECORD_TURN_TEXT``) in the G14 mode, waited for
        at most ``sessions.record_turn_s``; a failure or the time running out is one transcript line and the close
        goes on. A parked session is resumed for it."""
        limit = self.cfg.sessions.record_turn_s
        mode = session_end.record_turn_mode(self._session_get(sid))
        try:
            await asyncio.wait_for(self._record_turn_run(sid, mode), timeout=limit)
        except asyncio.TimeoutError:
            self._session_note_entry(sid, f"record turn: no result in {limit} s")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the close never fails on the record turn
            self._session_note_entry(sid, f"record turn not sent: {failtext(e)}")

    async def _record_turn_run(self, sid: str, mode: str) -> None:
        await self._session_send(sid, session_end.RECORD_TURN_TEXT, "", True, mode)
        live = self._owner_sessions.get(sid)
        while live is not None and self._owner_sessions.get(sid) is live and live.stopping is None \
                and live.gate.busy():
            await asyncio.sleep(RECORD_POLL_S)

    async def _session_record_card(self, sid: str, changed_memory: list[str],
                                   proposals: dict | None) -> dict | None:
        rec = self._session_get(sid)
        view = replace(rec, pinned=self.session_pinned(rec),   # H2: a host's own pinned, never the record's
                       proposals=rec.proposals if proposals is None else proposals)
        card = session_end.record_card(view, changed_memory)
        if card is None:
            return None
        rec.end_cards = session_end.with_card(rec, card)
        self._save_session(rec)
        self._session_note_entry(sid, card["title"])
        return card

    async def _session_record_reply(self, sid: str, reply: dict, home) -> dict:
        rec = self._session_get(sid)
        try:
            out = session_end.apply_record(self.store, rec, reply, home, cfg=self.cfg)
        except ValueError as e:
            raise LaneInvalid(str(e)) from None
        await self._session_record_done(sid, out["card"], session_end.summary_line(out))
        return out

    async def _session_record_done(self, sid: str, card_id: str, line: str) -> None:
        rec = self._session_get(sid)
        if not any(c.get("id") == card_id for c in rec.end_cards):
            return
        self._save_session(session_end.answered(rec, card_id))
        self._session_note_entry(sid, line)

    async def _session_reopen(self, sid: str) -> Session:
        rec = self._session_get(sid)
        if rec.state != "closed":
            return rec
        rec.state = "parked" if rec.claude_session_id else "idle"
        rec.closed = ""
        self._save_session(rec)
        self._session_note_entry(sid, "session reopened")
        return rec

    async def _session_tick(self) -> list[str]:
        """Park the live sessions quiet for ``sessions.park_minutes`` (idle, or waiting on a card); the sids.
        A turn at work, or one with held messages, never parks. Sessions are never idle-stopped."""
        now, limit = self.clock(), self.cfg.sessions.park_minutes * 60
        due = []
        for sid, live in list(self._owner_sessions.items()):
            if live.stopping is not None or not _is_ready(live) or live.gate.waiting() \
                    or now - live.last_mono < limit:
                continue
            rec = self.session_records.get(sid)
            if rec is not None and rec.state in ("idle", "asks"):
                due.append(sid)
        parked = []
        for sid in due:
            try:
                lane = self._attached_lane(self.session_records.get(sid))
                if lane is not None:   # an attached session's quiet is its lane's idle stop (G9)
                    await self._stop(lane.item_id, "idle")
                else:
                    await self._session_park(sid, "idle")
                parked.append(sid)
            except Exception as e:  # noqa: BLE001 - one session must not stop the others
                log.warning("sessions: could not park %s: %s", sid, failtext(e))
        return parked
