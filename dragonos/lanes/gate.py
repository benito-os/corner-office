"""The tool gate of the lane runner, composed into ``Runner`` as a mixin: ``can_use_tool``, the owner's
permission cards and their denials.
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Callable

from dragonos.lanes.context import reply_prompt
from dragonos.lanes.errors import IDLE_DENY_NOTE, LANE_ENDED_DENY_NOTE, SESSION_PARKED_STOP, LaneError
from dragonos.lanes.lanestate import LaneSession, _age_s, _display_input
from dragonos.lanes.lanetools import LANE_MCP_NAMES
from dragonos.lanes.records import ORCHESTRATOR_ID, Prompt, add_withdrawn
from dragonos.lanes.sdkopts import BROWSER_ASK_TOOLS, BROWSER_DENY_TOOLS, BROWSER_TOOL_PREFIX
from dragonos.lanes.storetools import READ_MCP_NAMES
from dragonos.store.store import _now

log = logging.getLogger("dragonos.lanes")


def _gate_verb(tool: str, argv: list[str]) -> str:
    """A gate card's title verb (Task 11 minor: serve reads it, the page never parses the command text): git's
    subcommand after its global options, gh's first word that is not a flag; "" when it is not a plain word."""
    if tool == "git":
        from dragonos.gate.gitshim import split_globals
        verb = split_globals(list(argv))[1] or ""
    else:
        verb = next((w for w in argv if w and not w.startswith("-")), "")
    return verb if re.fullmatch(r"[a-z][a-z-]{0,30}", verb or "") else ""

# v0.12.1 T4-a: a remote host's lane record can reach the box before its stop ledger line (two mirror
# ops); a stopped record of another host this fresh is decided on a later tick.
DEAD_PROMPT_GRACE_S = 120
# The note of a stop ledger line; a line a lane host mirrored carries `` (<role>)`` (R14).
_STOP_LINE_RE = re.compile(r"(?:lane stopped: (?P<why>.+?)|lane stale on start)(?: \([\w.-]+\))?")


@dataclass(frozen=True)
class RecordKind:
    """What the card gate needs of one kind of record (R3: one gate keyed by (kind, id)): the live
    sessions of that kind, the record store's get/save/append, its ledger, and the record states for
    an open card, an answered one and an ended session."""
    kind: str                        # "lane" | "session"
    live: dict                       # id -> live session state (LaneSession or a subclass)
    get: Callable
    save: Callable
    append: Callable
    ledger: Callable[[str, str], None]
    asks: str                        # record state while a card is open
    answered: str                    # record state once a card is answered and the turn goes on
    ended: frozenset                 # record states an answer leaves as they are
    opened: Callable | None = None   # (id, Prompt) after a card is written
    noun: str = "lane"


def reply_entry(prompt: Prompt, answers, decision, text: str) -> dict:
    """The ``answer`` transcript entry for the owner's reply to ``prompt``; LaneError when it does not fit."""
    if prompt.kind == "question":
        if not answers:
            raise LaneError("answers required")
        return {"kind": "answer", "prompt_id": prompt.id, "answers": dict(answers), "text": text}
    if decision not in ("allow", "deny"):
        raise LaneError("decision required")
    return {"kind": "answer", "prompt_id": prompt.id, "decision": decision, "text": text}


class GateMixin:
    """The tool gate and permission cards."""

    def _records(self, kind: str = "lane") -> RecordKind:
        if kind == "lane":
            return RecordKind("lane", self._sessions, self.lanes.get, self._save_lane,
                              self.lanes.append, self._ledger, "idle", "running",
                              frozenset({"stopped"}))
        return self._session_kind()   # SessionMixin (lanes/sessions.py)

    def _deny_dead_prompts(self) -> list[str]:
        """v0.12.1 G4 (R9): deny the permission cards of stopped lanes that ended without the owner's
        Stop; the item ids denied. The item's newest stop ledger line decides: ``lane stopped: owner``
        or ``handoff`` (a mirrored `` (<role>)`` too) keeps the card (0.12.0 R14: an answer resumes the
        lane); ``lane stopped: idle`` denies it as ``idle stop: denied``; anything else (shutdown,
        stale on start, an error, item closed, no line) as ``lane ended: denied``. Questions stay.
        Live and starting lanes and the orchestrator are never looked at; neither is a store without
        ``ledger_for`` (the laptop: its ``_mark_stale`` denies instead). A stopped record of another
        host younger than DEAD_PROMPT_GRACE_S waits (T4-a). One lane's failure is logged. A lane that points
        at a session (Task 11, G13) is read the same way, its card on the session's record (live: the
        session has a process here); a free session's card is never touched."""
        ledger_for = getattr(self.store, "ledger_for", None)
        if ledger_for is None:
            return []
        denied: list[str] = []
        try:
            lanes = self.lanes.list()
        except Exception as e:  # noqa: BLE001 - the tick and the start go on
            log.warning("lanes: dead prompt check: cannot list lanes: %s", e)
            return denied
        for lane in lanes:
            item_id = lane.item_id
            try:
                # Task 11 (G13): a lane that points at a session keeps its card on the session's record; it
                # is a lane's card all the same (denied once the lane ended without the owner's Stop).
                ref, kind, pending, records = item_id, "lane", lane.pending, self.lanes
                live = item_id in self._sessions or item_id in self._starting
                if lane.session:
                    rec = self.session_records.get(lane.session)
                    ref, kind, records = lane.session, "session", self.session_records
                    pending = rec.pending if rec is not None else None
                    live = lane.session in self._owner_sessions
                if pending is None or pending.kind != "permission" \
                        or lane.state != "stopped" or item_id == ORCHESTRATOR_ID or live:
                    continue
                if lane.host != self.cfg.host_role:
                    age = _age_s(lane.last_activity)
                    if age is not None and age < DEAD_PROMPT_GRACE_S:
                        continue
                prompt_id = pending.id
                if any(e.get("type") == "reply" and e.get("prompt_id") == prompt_id
                       for e in records.undelivered(ref)):
                    continue   # the owner's answer is queued for an offline host: it decides
                why = None
                for line in reversed(ledger_for(item_id, 50)):
                    parts = line.split(" · ", 4)
                    match = _STOP_LINE_RE.fullmatch(parts[4]) if len(parts) == 5 else None
                    if match is not None:
                        why = match.group("why") or ""
                        break
                if why in ("owner", "handoff") or (lane.session and why == SESSION_PARKED_STOP):
                    continue
                if why == "idle":
                    note, ledger = IDLE_DENY_NOTE, "lane permission denied: idle stop"
                else:
                    note, ledger = LANE_ENDED_DENY_NOTE, "lane permission denied: lane ended"
                self._clear_pending(ref, prompt_id, note, kind)
                if kind == "session" and lane.host != self.cfg.host_role:
                    # Task 13 (B-45): the host still holds the card; it withdraws it without a process (a
                    # ``withdraw`` delivery), and serve's merge never takes back a prompt id of ``withdrawn``
                    # (on the record: it outlives transcript rotation). One withdraw per card.
                    rec = records.get(ref)
                    if rec is not None and add_withdrawn(rec, prompt_id):
                        self._records(kind).save(rec)
                        records.append(ref, {"kind": "delivery", "id": uuid.uuid4().hex, "type": "withdraw",
                                             "prompt_id": prompt_id})
                        self.hosts.notify()
                self._ledger(item_id, ledger)
                denied.append(item_id)
            except Exception as e:  # noqa: BLE001 - one lane must not stop the others
                log.warning("lanes: could not deny the dead prompt of %s: %s", item_id, e)
        return denied

    def _can_use_tool(self, item_id: str, kind: str = "lane"):
        async def can_use_tool(tool_name, input_data, context):
            # Runs on the loop inside the SDK's control-request handling: it only awaits.
            from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

            if kind != "lane":
                return await self._gate_call(item_id, self._records(kind), tool_name, input_data)
            if item_id == ORCHESTRATOR_ID:
                # Never a desk prompt: its allowed_tools are its whole surface.
                if tool_name == "AskUserQuestion":
                    return PermissionResultDeny(
                        message="the orchestrator files items instead of asking; use file_item")
                return PermissionResultDeny(message="orchestrator tools only")
            session = self._sessions.get(item_id)
            if session is None:
                return PermissionResultDeny(message="lane stopped")
            # R2/R9/R10: browser clicks run without a desk card per call; file upload and evaluate
            # still ask; the BROWSER_DENY_TOOLS are refused outright.
            if tool_name in BROWSER_DENY_TOOLS:
                short = tool_name[len(BROWSER_TOOL_PREFIX):]
                return PermissionResultDeny(message=f"{short} is disabled for lanes")
            if tool_name.startswith(BROWSER_TOOL_PREFIX) and tool_name not in BROWSER_ASK_TOOLS:
                return PermissionResultAllow()
            if tool_name in LANE_MCP_NAMES:   # R10, D8: the lane's own tools, never a desk card
                return PermissionResultAllow()
            if tool_name in READ_MCP_NAMES:   # v0.13.0 Task 9 (R13): the read tools, by name only
                return PermissionResultAllow()
            return await self._gate_call(item_id, self._records(), tool_name, input_data)
        return can_use_tool

    async def _gate_call(self, item_id: str, rk: RecordKind, tool_name: str, input_data: dict):
        """The owner's card for one tool call of a live lane or session, and the SDK answer from it."""
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

        session = rk.live.get(item_id)
        if session is None:
            return PermissionResultDeny(message=f"{rk.noun} stopped")
        own = self._session_own_tool(item_id, tool_name) if rk.kind != "lane" else None
        if own == "allow":
            return PermissionResultAllow()   # its dragon_read tools; Dragon's store tools in an owner turn
        if own == "deny":   # a store tool outside Dragon's open owner turn (G8): never a card
            return PermissionResultDeny(message="no open owner turn")
        async with session.prompt_lock:   # parallel tool calls ask one at a time
            if rk.live.get(item_id) is not session or rk.get(item_id) is None:
                return PermissionResultDeny(message=f"{rk.noun} stopped")
            # A lane calls _ask as before (tests patch it with that signature).
            extra = () if rk.kind == "lane" else (rk.kind,)
            answers, decision, text = await self._ask(item_id, session, tool_name,
                                                      input_data, *extra)
        if tool_name == "AskUserQuestion":
            answers = answers or {}
            updated = {"questions": input_data.get("questions", []), "answers": answers}
            if text:
                # The CLI's own field for notes the user added to a selection.
                updated["annotations"] = {q: {"notes": text} for q in answers}
            return PermissionResultAllow(updated_input=updated)
        if decision == "allow":
            if text:
                # Sent as a follow-up message once this callback has returned.
                note = f"Owner's note on the {tool_name} call: {text}"
                follow = (self._note(item_id, session, note) if rk.kind == "lane"
                          else self._session_note(item_id, note))
                asyncio.get_running_loop().call_soon(self._spawn, follow)
            return PermissionResultAllow()
        return PermissionResultDeny(
            message="owner denied in the desk" + (f": {text}" if text else ""))

    # -- the git/gh gate (v0.13.2 Task 6) ----------------------------------
    def _gate_mode(self, kind: str, rid: str) -> str:
        """The mode the CLI of session or lane ``rid`` runs in now (its TurnGate), "" when not live."""
        live = self._records(kind).live.get(rid)
        gate = getattr(live, "gate", None) if live is not None else None
        return getattr(gate, "mode", "") or ""

    def _gate_open(self, kind: str, rid: str, *, folder: str = "", roots=()) -> dict[str, str]:
        """Open the gate listener of a session or lane about to connect (before its options are made); the env
        its shims need, {} without a ``gate_server`` or when the socket cannot be made (logged: the shim then
        denies a listed effect with ``no gate``)."""
        server = getattr(self, "gate_server", None)
        if server is None:
            return {}
        try:
            return server.open(kind, rid, folder=folder, roots=list(roots))
        except OSError as e:
            log.warning("gate: %s %s: no listener: %s", kind, rid, e)
            return {}

    def _gate_close(self, session: LaneSession) -> None:
        """Close the listener ``session`` opened, unless another live session of the same id owns it now."""
        server = getattr(self, "gate_server", None)
        rid = getattr(session, "gate_rid", "")
        if server is None or not rid:
            return
        if self._records(session.gate_kind).live.get(rid) not in (None, session):
            return
        try:
            server.close(rid)
        except Exception as e:  # noqa: BLE001 - a close never fails the session's end
            log.warning("gate: %s: close failed: %s", rid, e)

    def _gate_remember_late(self, kind: str, rid: str, prompt, decision) -> None:
        """The owner allowed a gate card whose call is gone (its session or lane stopped, the reply goes in as
        text): remember the allow, so the model's retry of the same call passes without a second card (Task 6
        deferred minor)."""
        held = getattr(self, "_gate_card_keys", {}).pop((kind, rid), None)
        server = getattr(self, "gate_server", None)
        if held is None or server is None or decision != "allow":
            return
        key, tool, command = held
        if prompt.tool == tool and (prompt.input or {}).get("command") == command:
            server.remember(key)

    def _gate_drop_unowned(self, kind: str, rid: str) -> None:
        """A start or connect of ``rid`` failed after ``_gate_open``: close its listener unless a live session or
        lane of that id owns it (Task 6 deferred minor: no listener outlives a failed start)."""
        server = getattr(self, "gate_server", None)
        if server is None or self._records(kind).live.get(rid) is not None:
            return
        try:
            server.close(rid)
        except Exception as e:  # noqa: BLE001 - the start's own error is the one raised
            log.warning("gate: %s: close failed: %s", rid, e)

    async def _shim_call(self, kind: str, rid: str, req: dict) -> tuple[str, str]:
        """One listed git/gh effect a shim of session or lane ``rid`` asks about (``protocol.parse_request``):
        ``(decision, reason)``. Bypass denies with ``BYPASS_SUFFIX`` and no card; a remembered allow passes; else
        the session's card (``tool = "gate:<tool>"``), one at a time on its ``prompt_lock`` as ``_gate_call``.
        The owner's allow is remembered even when the shim's connection is gone (Review Focus 2)."""
        from dragonos.gate.listener import request_key
        from dragonos.lanes.modes import BYPASS_SUFFIX

        rk = self._records(kind)
        session = rk.live.get(rid)
        if session is None or (kind == "lane" and rid == ORCHESTRATOR_ID):
            return "deny", f"{rk.noun} stopped"
        if self._gate_mode(kind, rid) == "bypass":
            return "deny", f"{req['effect']}: {BYPASS_SUFFIX}"
        server = getattr(self, "gate_server", None)
        key = request_key(rid, req)
        if server is not None and server.remembered(key):
            return "allow", ""
        tool = "gate:" + req["tool"]
        data = {"effect": req["effect"], "command": " ".join(req["argv"]), "cwd": req["cwd"],
                "verb": _gate_verb(req["tool"], req["argv"])}   # Task 11 minor: the card's title verb, read here
        async with session.prompt_lock:   # one card at a time, the SDK's own cards included
            if rk.live.get(rid) is not session or rk.get(rid) is None:
                return "deny", f"{rk.noun} stopped"
            if self._gate_mode(kind, rid) == "bypass":   # the mode changed while this call waited
                return "deny", f"{req['effect']}: {BYPASS_SUFFIX}"
            if server is not None and server.remembered(key):   # the same call, allowed while this one waited
                return "allow", ""
            extra = () if kind == "lane" else (kind,)
            keys = self.__dict__.setdefault("_gate_card_keys", {})
            keys[(kind, rid)] = (key, tool, data["command"])   # an allow that outlives this call still counts
            _answers, decision, text = await self._ask(rid, session, tool, data, *extra)
            keys.pop((kind, rid), None)
        if decision == "allow":
            if server is not None:
                server.remember(key)
            return "allow", text or ""
        return "deny", "owner denied in the desk" + (f": {text}" if text else "")

    async def _ask(self, item_id: str, session: LaneSession, tool_name: str,
                   input_data: dict, kind: str = "lane") -> tuple:
        """Park a Prompt in the record (lane.yml, session.yml) and wait for the owner. CancelledError
        if the lane or session stops."""
        rk = self._records(kind)
        question = tool_name == "AskUserQuestion"
        prompt = Prompt(id=uuid.uuid4().hex, kind="question" if question else "permission",
                        created=_now())
        entry = {"kind": "prompt", "prompt_id": prompt.id, "prompt_kind": prompt.kind}
        if question:
            prompt.questions = list(input_data.get("questions", []))
            entry["questions"] = prompt.questions
        else:
            # Display copy only: the SDK answers with the original input_data.
            prompt.tool, prompt.input = tool_name, _display_input(input_data)
            # Plan 4c: the TV may allow only a call shown whole (voice.queue.lane_prompt_allowable).
            prompt.exact = prompt.input == input_data
            entry["tool"], entry["input"] = prompt.tool, prompt.input
        future = asyncio.get_running_loop().create_future()
        session.pending_future = future
        try:
            lane = rk.get(item_id)
            lane.pending, lane.state = prompt, rk.asks
            rk.save(lane)
            rk.append(item_id, entry)
            rk.ledger(item_id, "lane asks" if question else f"lane permission: {tool_name}")
            if rk.opened is not None:
                rk.opened(item_id, prompt)
            try:
                reply = await future
            except asyncio.CancelledError:
                if rk.live.get(item_id) is session and session.stopping is None:
                    # Still live, so the SDK withdrew the request (the CLI abandoned it):
                    # nothing is waiting for an answer any more.
                    self._clear_pending(item_id, prompt.id, f"{rk.noun} withdrew its prompt",
                                        kind)
                # Otherwise the lane stopped: lane.pending stays for a reply after stop.
                raise
        finally:
            if session.pending_future is future:
                session.pending_future = None
            if not future.done():
                future.cancel()
        self._clear_pending(item_id, prompt.id, kind=kind)
        return reply

    def _clear_pending(self, item_id: str, prompt_id: str, note: str | None = None,
                       kind: str = "lane") -> None:
        rk = self._records(kind)
        lane = rk.get(item_id)
        if lane is None or lane.pending is None or lane.pending.id != prompt_id:
            return
        lane.pending = None
        if note is None and lane.state not in rk.ended:
            lane.state = rk.answered   # answered: the turn goes on
        rk.save(lane)
        if note:
            rk.append(item_id, {"kind": "note", "text": note})

    def _cancel_pending(self, session: LaneSession) -> None:
        if session.pending_future is not None and not session.pending_future.done():
            session.pending_future.cancel()

    async def _reply(self, item_id: str, prompt_id: str, answers, decision, text: str) -> dict:
        lane = self.lanes.get(item_id)
        prompt = lane.pending if lane is not None else None
        if prompt is None:
            raise LaneError("no pending prompt")
        if prompt.id != prompt_id:
            raise LaneError("prompt id mismatch")
        text = text or ""
        entry = reply_entry(prompt, answers, decision, text)
        if self.remote_role(item_id) is not None or self.is_offline(item_id):
            # Hosted elsewhere: a delivery for the owning host; the prompt stays pending.
            fields = {k: v for k, v in entry.items() if k != "kind"}
            return await self._deliver(item_id, {"type": "reply", **fields}, None)
        session = self._sessions.get(item_id)
        future = session.pending_future if session is not None else None
        if future is not None and not future.done():
            # Live: the SDK callback is waiting. Same loop thread, so set it directly; pending
            # is cleared here so a second reply cannot slip in before the callback resumes.
            self._clear_pending(item_id, prompt.id)
            self.lanes.append(item_id, entry)
            session.last_mono = self.clock()
            future.set_result((entry.get("answers"), entry.get("decision"), text))
            return entry
        # Stopped (or a prompt left by an earlier session): the tool call is gone with that
        # turn, so the answer goes in as text on the resumed session.
        self._gate_remember_late("lane", item_id, prompt, entry.get("decision"))
        session = await self._settled(item_id)
        if session is None:
            await self._start(item_id)
            session = self._sessions.get(item_id)
            if session is None:
                raise LaneError("lane stopped while starting")
        else:
            await self._wait_ready(item_id, session)
        lane = self.lanes.get(item_id)
        if lane.pending is None or lane.pending.id != prompt.id:
            raise LaneError("no pending prompt")   # answered by a concurrent reply
        lane.pending, lane.state, lane.last_activity = None, "running", _now()
        self._save_lane(lane)
        session.last_mono = self.clock()
        words = reply_prompt(prompt, entry.get("answers"), entry.get("decision"), text)
        try:   # a reply delivered after a stop: a system turn in the lane's mode (G14)
            await self._lane_turn(session, "system", lambda: session.client.query(words))
        except Exception as e:
            await self._end_session(item_id, session, f"lane error: {e}")
            lane = self.lanes.get(item_id)
            if lane is not None and lane.pending is None:
                lane.pending = prompt   # undelivered: keep it answerable
                self._save_lane(lane)
            raise LaneError(f"lane reply failed: {e}") from e
        self.lanes.append(item_id, entry)   # only once delivered; filled in place
        return entry

    def _deny_on_idle(self, item_id: str, deny_note: str = IDLE_DENY_NOTE,
                      why: str = "idle stop") -> None:
        """v0.12.0 D8: a permission prompt still waiting when the idle stop comes ends as a deny.
        The stop path has closed the session (its callback was cancelled, so the SDK never got an
        allow); here the prompt leaves lane.pending (the card leaves the queue) with the note
        ``idle stop: denied``. A question stays, so a later answer still resumes the lane; an
        owner stop or a shutdown keeps either kind. A usage ceiling stop does the same with
        ``usage stop: denied`` (``deny_note``/``why``)."""
        try:
            lane = self.lanes.get(item_id)
            if lane is not None and lane.pending is not None \
                    and lane.pending.kind == "permission":
                self._clear_pending(item_id, lane.pending.id, deny_note)
                self._ledger(item_id, f"lane permission denied: {why}")
        except Exception as e:  # noqa: BLE001 - the lane still stops
            log.warning("lanes: could not deny the waiting prompt of %s: %s", item_id, e)
