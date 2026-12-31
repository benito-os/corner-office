"""Lane routes of the desk server, composed into ``DeskHandler`` as a mixin: lane actions, the handoff
and the orchestrator tick.
"""
from __future__ import annotations

import logging

from dragonos.desk.answers import notify
from dragonos.desk.bridge_v1 import LAPTOP_SOURCE
from dragonos.desk.devices import role_of
from dragonos.desk.plumbing import _Reply
from dragonos.lanes.records import LANE_MODES
from dragonos.lanes.remote import SESSION_HOST
from dragonos.lanes.runner import LAPTOP_NO_LANE, LaneBudget, LaneError, LaneOffline
from dragonos.store.store import _now
from dragonos.voice.queue import lane_prompt_allowable

# F-4 (spec G2): the box session host never moves a lane or rewrites needs (handoff, needs routes).
NO_MOVE_FOR_SESSION_HOST = "no handoff or needs for the box session host"

log = logging.getLogger("dragonos.desk")

MAX_SEND = 8000  # characters in one owner message to a lane
NO_LANE_VIEW = {"lane": None, "offline": True, "transcript": [], "budget": None}
NO_ORCHESTRATOR = {"enabled": False, "state": "off"}


class LaneRoutesMixin:
    """Lane actions, handoff, orchestrator tick."""

    # -- orchestrator ---------------------------------------------------
    def _tick_now(self) -> None:
        """Schedule one tick on the runner's loop (tick_now never runs it here): 202."""
        self._read_json()
        if self.runner is None:
            raise _Reply(409, {"error": "lanes are not running"})
        self._json(202, self.runner.tick_now())

    def _notify(self, note: str) -> None:
        notify(self.runner, note)

    # -- lanes ----------------------------------------------------------
    LANE_NOTES = {"start": "lane start", "send": "lane send", "reply": "lane reply"}

    LANE_ACTIONS = ("start", "send", "reply", "stop")

    def _lane(self, raw_id: str, action: str) -> None:
        body = self._read_json()
        args = getattr(self, f"_lane_{action}_args")(body)
        item = self._item(raw_id)
        if action == "start" and item.source == LAPTOP_SOURCE:
            raise _Reply(400, {"error": LAPTOP_NO_LANE})
        if action == "reply":
            # A lane prompt is answered from a live session only; a tv session (the TV's embedded desk)
            # allows only what the voice allowlist allows, as on the TV itself.
            session = self._principal_session()
            if session.mode == "tv" and args.get("decision") == "allow" and not self._tv_may_allow_lane(
                    item.id, args["prompt_id"]):
                raise _Reply(403, {"error": "allow needs the keyboard"})
        if self.runner is None:
            raise _Reply(409, {"error": "lanes are not running"})
        pointed = self._pointed_session(item.id) if action != "stop" else None
        if pointed is not None:   # Task 11: a task made from a session acts on that session
            self._json(200, self._lane_on_session(item.id, pointed, action, args, body))
            return
        try:
            done = getattr(self.runner, action)(item.id, **args)
        except LaneOffline as e:
            raise _Reply(409, {"error": str(e)}) from None
        except LaneBudget as e:
            raise _Reply(429, {"error": str(e)}) from None
        except LaneError as e:
            raise _Reply(409, {"error": str(e)}) from None
        if action in self.LANE_NOTES:
            self._notify(self.LANE_NOTES[action])
        if action == "start" and getattr(done, "state", None) == "requested":
            # A remote lane host starts it: accepted, not started.
            self._json(202, {"state": "requested", **self.runner.view(item.id)})
            return
        self._json(200, self.runner.view(item.id))

    def _pointed_session(self, item_id: str):
        """The session record a task's lane points at (Make it a task, G9), else None."""
        try:
            lane = self.runner.lanes.get(item_id)
            return self.session_records.get(lane.session) if lane is not None and lane.session else None
        except (OSError, ValueError):
            return None

    def _lane_on_session(self, item_id: str, rec, action: str, args: dict, body: dict) -> dict:
        """A lane action on a task made from a session (G9): start opens that session's thread (nothing
        starts), send is an owner message to the session (its own mode), reply answers the session's card (a
        card-only one needs its confirm digest, never from the TV). The lane view plus ``sid``. A stop takes
        the runner's own path (the lane stop rules minus git)."""
        local = self._session_local(rec.host)
        if action == "send":
            self._owner_send(rec, args["text"], self._principal_session().device, local)
            self._notify(self.LANE_NOTES[action])
        elif action == "reply":
            if self._principal_session().mode == "tv":
                raise _Reply(403, {"error": "a session card is answered on the phone"})
            self._session_reply(rec, body, local)
            self._notify(self.LANE_NOTES[action])
        return {"sid": rec.sid, **self.runner.view(item_id)}

    def _item_session(self, raw_id: str) -> None:
        """``POST /api/items/<id>/session {first_line?}``: Open a session on this (G9), the runner's
        ``session_open_on_item``: 200 ``{"sid" | "item_id", "started"}``. 400 a laptop question (no lane) or a
        bad line; 409 lanes off, offline or a refused start; 429 the budget."""
        body = self._session_body()
        first = body.get("first_line", "")
        if not isinstance(first, str) or len(first) > MAX_SEND:
            raise _Reply(400, {"error": f"first_line must be text of at most {MAX_SEND} characters"})
        item = self._item(raw_id)
        if item.source == LAPTOP_SOURCE:
            raise _Reply(400, {"error": LAPTOP_NO_LANE})
        if self.runner is None:
            raise _Reply(409, {"error": "lanes are not running"})
        try:
            out = self.runner.session_open_on_item(item.id, first.strip())
        except LaneBudget as e:
            raise _Reply(429, {"error": str(e)}) from None
        except LaneError as e:
            raise _Reply(409, {"error": str(e)}) from None
        if out.get("started"):
            self._notify(self.LANE_NOTES["start"])
        self._json(200, out)

    def _tv_may_allow_lane(self, item_id: str, prompt_id: str) -> bool:
        """False when ``prompt_id`` is the lane's pending permission and the TV may not allow it (no lane
        or another prompt: the runner answers that one with its own 409)."""
        try:
            lane = self.runner.lanes.get(item_id) if self.runner is not None else None
        except Exception:  # noqa: BLE001 - an unreadable lane: deny-only
            return False
        prompt = lane.pending if lane is not None else None
        if prompt is None or prompt.id != prompt_id:
            return True
        vcfg = self.engine.vcfg
        return lane_prompt_allowable(lane, prompt, deny_tools=vcfg.deny_tools, mcp_tools=vcfg.mcp_tools)

    @staticmethod
    def _lane_start_args(body: dict) -> dict:
        return {}

    @staticmethod
    def _lane_stop_args(body: dict) -> dict:
        return {"note": "owner"}

    @staticmethod
    def _lane_send_args(body: dict) -> dict:
        text = body.get("text")
        if not isinstance(text, str):
            raise _Reply(400, {"error": "text is required"})
        text = text.rstrip("\r\n")
        if not 1 <= len(text) <= MAX_SEND:
            raise _Reply(400, {"error": f"text must be 1-{MAX_SEND} characters"})
        return {"text": text}

    @staticmethod
    def _lane_reply_args(body: dict) -> dict:
        prompt_id, text = body.get("prompt_id"), body.get("text", "")
        if not isinstance(prompt_id, str) or not prompt_id.strip():
            raise _Reply(400, {"error": "prompt_id is required"})
        if not isinstance(text, str):
            raise _Reply(400, {"error": "text must be a string"})
        if ("answers" in body) == ("decision" in body):
            raise _Reply(400, {"error": "give exactly one of answers or decision"})
        if "answers" in body:
            if not isinstance(body["answers"], dict):
                raise _Reply(400, {"error": "answers must be an object"})
            for value in body["answers"].values():
                if not (isinstance(value, str) or (isinstance(value, list)
                                                   and all(isinstance(v, str) for v in value))):
                    raise _Reply(400, {"error":
                                       "answers values must be strings or lists of strings"})
            return {"prompt_id": prompt_id, "answers": body["answers"], "text": text}
        if body["decision"] not in ("allow", "deny"):
            raise _Reply(400, {"error": "decision must be allow or deny"})
        return {"prompt_id": prompt_id, "decision": body["decision"], "text": text}

    def _lane_mode(self, raw_id: str) -> None:
        """``POST /api/items/<id>/mode {"mode": "ask"|"auto"}`` (v0.13.0 G14): the task's lane mode, kept in
        ``extra.lane_mode`` with the ledger line ``lane mode: <mode>`` (R5); a lane copies it at its next
        start. Anything else, bypass included, is 400: nothing unattended runs in bypass. Needs no lanes.
        200 ``{"lane_mode"}``."""
        body = self._read_json()
        mode = body.get("mode")
        if not isinstance(mode, str) or mode not in LANE_MODES:
            raise _Reply(400, {"error": "lane mode must be ask or auto"})
        item = self._item(raw_id)
        self.store.set_extra(item.id, {"lane_mode": mode}, by="owner")
        self.store.ledger(item.id, by="owner", note=f"lane mode: {mode}")
        self._json(200, {"lane_mode": mode})

    def _handoff(self, raw_id: str) -> None:
        """``POST /api/items/<id>/handoff``: ``{"to": role}`` moves the lane there, ``{"unpin": true}``
        clears the pin: both write ``extra.handoff_request`` and answer 202 ``{"requested"}``; the lane
        tick finishes the move (409 when lanes are off or ``to`` is no lane host here);
        ``{"note": {done, next, open[, branch, head]}}`` writes ``extra.handoff`` with ``host_from``
        the caller's host role, else its kind (the laptop's ``dragonos handoff --note``), 200 ``{"handoff"}``.
        403 for the box session host (F-4, G2: its token is readable by every box session)."""
        if role_of(self.principal) == SESSION_HOST:
            raise _Reply(403, {"error": NO_MOVE_FOR_SESSION_HOST})
        body = self._read_json()
        item = self._item(raw_id)
        if sum(k in body for k in ("to", "unpin", "note")) != 1:
            raise _Reply(400, {"error": "give exactly one of to, unpin or note"})
        if "note" in body:
            self._json(200, {"handoff": self._write_note(item, body["note"])})
            return
        if "unpin" in body:
            if body["unpin"] is not True:
                raise _Reply(400, {"error": "unpin must be true"})
            args = {"unpin": True}
        else:
            if not isinstance(body["to"], str) or not body["to"].strip():
                raise _Reply(400, {"error": "to must be a host role"})
            args = {"to": body["to"].strip()}
        if self.runner is None:
            raise _Reply(409, {"error": "lanes are not running"})
        cfg = self.runner.cfg
        roles = list(dict.fromkeys(cfg.lane_hosts + cfg.remote_lane_hosts))
        if "to" in args and args["to"] not in roles:
            raise _Reply(409, {"error": f"{args['to']} is not a lane host here ({', '.join(roles)})"})
        # A request the lane tick finishes (as the box CLI's): the stop it may need waits out a
        # wrap-up turn and git, never under the desk lock (final review Issue 4).
        request = {"to": args.get("to"), "unpin": bool(args.get("unpin")), "at": _now(),
                   "by": role_of(self.principal) or self.principal.kind}
        self.store.set_extra(item.id, {"handoff_request": request}, by="owner")
        self._json(202, {"requested": request})
