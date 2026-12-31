"""Item routes of the desk server, composed into ``DeskHandler`` as a mixin: items, answers, needs,
notes, projects, status, and the list routes (undo, later, bulk).
"""
from __future__ import annotations

import logging
import re
import uuid
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from dragonos import __version__
from dragonos.cards import stored_card_problem
from dragonos.desk.answers import AnswerError, answer_item, item_json
from dragonos.desk.bridge_v1 import LAPTOP_SOURCE
from dragonos.desk.lane_routes import NO_MOVE_FOR_SESSION_HOST
from dragonos.desk.devices import role_of
from dragonos.desk.plumbing import _Reply
from dragonos.lanes.hosts import memory_line
from dragonos.lanes.lanetools import MAX_FIELD
from dragonos.lanes.remote import SESSION_HOST
from dragonos.lanes.storetools import LEDGER_MAX
from dragonos.maillinks import is_mail_source
from dragonos.notices import is_notice
from dragonos.store.backup import last_backup
from dragonos.store.items import Item
from dragonos.store.store import _now
from dragonos.voice.say import UNDO_S

log = logging.getLogger("dragonos.desk")

BULK_MAX = 50   # v0.12.2 G2.3 (R7): items per POST /api/bulk
CONFIRM_RE = re.compile(r"[0-9a-fA-F]{64}")   # the answer body's optional card-only confirm digest
ANSWER_VIA = ("desk", "tv", "phone")  # an answer's "via" (its session's mode): "<via>: <option_id>"


class ItemRoutesMixin:
    """Items, answers, needs, projects, status; undo, later and bulk."""

    def _item(self, raw_id: str) -> Item:
        try:
            item = self.store.get(unquote(raw_id))
        except KeyError:
            raise _Reply(404, {"error": "not found"}) from None
        if self._mail_hidden(item):
            raise _Reply(404, {"error": "not found"})
        return item

    # The callers that may see a mail item (Hubs build Phase 7b): the owner's phone and desk sessions. A TV session
    # (its regular layout embeds the desk), a lane or session host and the laptop never do: untrusted mail text.
    MAIL_KINDS = ("phone", "desk")

    def _hide_mail_id(self, item_id: str) -> None:
        """404 when ``item_id`` names a mail item this caller may not see (the routes that act on an id without
        ``_item``: answer, undo, later, bulk, image attach). An unknown id passes: the route answers it."""
        try:
            item = self.store.get(item_id)
        except KeyError:
            return
        if self._mail_hidden(item):
            raise _Reply(404, {"error": "not found"})

    def _mail_hidden(self, item: Item) -> bool:
        """True when ``item`` is a mail item and this request's caller may not see it (every route that reads an
        item by id answers 404 then, and ``GET /api/items`` leaves it out). a laptop question (its
        tool input: a Bash command, a Write's whole file) is hidden the same way from every token caller (no
        session: a lane host, a box session host), as its ledger already was (B-10)."""
        principal = getattr(self, "principal", None)
        session = getattr(principal, "session", None)
        if item.source == LAPTOP_SOURCE:
            return principal is None or session is None
        if not is_mail_source(item.source):
            return False
        return (principal is None or principal.kind not in self.MAIL_KINDS
                or getattr(session, "mode", None) not in (None, *self.MAIL_KINDS))

    def _ledger_limit(self) -> int:
        """``?limit=`` of a ledger read: 1 to LEDGER_MAX (the default); 400 when not a number."""
        q = {k: v[-1] for k, v in parse_qs(urlsplit(self.path).query).items() if v and v[-1]}
        try:
            return max(1, min(int(q.get("limit", LEDGER_MAX)), LEDGER_MAX))
        except ValueError:
            raise _Reply(400, {"error": "limit must be a number"}) from None

    def _item_ledger(self, raw_id: str) -> None:
        """``GET /api/items/<id>/ledger?limit=`` (v0.13.0 Task 9, a host's read tools): ``{id, lines}``, the
        item's last ledger lines (at most 50), oldest first; 404 an unknown item, and a laptop question (the
        owner's alone: the read tools never see it, as the orchestrator's reads do not, B-10)."""
        item = self._item(raw_id)
        if item.source == LAPTOP_SOURCE:
            raise _Reply(404, {"error": "not found"})
        self._json(200, {"id": item.id, "lines": self.store.ledger_for(item.id, self._ledger_limit())})

    def _project_ledger(self, raw_slug: str) -> None:
        """``GET /api/projects/<slug>/ledger?limit=``: ``{slug, lines}``, the project's own ledger lines
        (status lines, R10), at most 50; 404 an unknown project."""
        slug = unquote(raw_slug)
        try:
            project = self.store.get_project(slug)
        except (KeyError, ValueError):
            raise _Reply(404, {"error": "not found"}) from None
        self._json(200, {"slug": project.slug,
                         "lines": self.store.ledger_for(project.slug, self._ledger_limit())})

    def _needs_you(self, item: Item) -> tuple[bool, str | None]:
        """(needs_you, lane_state): needs-owner, or a lane prompt waiting on the owner."""
        lane = None
        if self.runner is not None:
            try:
                lane = self.runner.lanes.get(item.id)
            except Exception as e:  # noqa: BLE001 - one bad lane file must not hide the list
                log.warning("desk: lane %s unreadable: %s", item.id, e)
        # A closed item keeps its lane's last prompt for a resume, but no longer needs you.
        pending = (item.state not in ("done", "dropped")
                   and lane is not None and lane.pending is not None)
        return item.state == "needs-owner" or pending, lane.state if lane else None

    def _project_names(self) -> dict[str, str]:
        """Project slug -> display name, read once per request (cards show the name)."""
        return {p.slug: p.name for p in self.store.list_projects()
                if isinstance(p.slug, str) and isinstance(p.name, str) and p.name}

    def _item_json(self, item: Item, names: dict[str, str] | None = None,
                   held: dict[str, dict] | None = None, later: set[str] | None = None) -> dict:
        project = item.project if isinstance(item.project, str) else None
        data = item_json(item, project_name=(names or {}).get(project) if project else None)
        data["needs_you"], data["lane_state"] = self._needs_you(item)
        data["placement"] = self._placement(item)
        if held and item.id in held:   # v0.12.2 G1: an answer held for undo (the TV's or a list's)
            data["held"] = held[item.id]
        if later and item.id in later:   # v0.12.2 G2: this device set it aside (Later)
            data["later"] = True
        return data

    def _held(self) -> dict[str, dict]:
        """``engine.held_info`` for this session's device (``mine`` = its own list holds); {} without a
        session (a laptop's bearer read). Called under the desk lock: desk lock, then engine lock."""
        session = self.principal.session if self.principal is not None else None
        return self.engine.held_info(session.device) if session is not None else {}

    def _later_ids(self) -> set[str]:
        """``engine.later_ids`` for a phone or desk session's device; empty otherwise (a TV's own set-aside is
        its strip's business, a laptop has no session). Called under the desk lock: desk lock, then engine
        lock."""
        session = self.principal.session if self.principal is not None else None
        if session is None or session.kind not in ("phone", "desk"):
            return set()
        return self.engine.later_ids(session.device)

    def _projects(self) -> list[dict]:
        planner_on = getattr(getattr(self.cfg, "planner", None), "enabled", False) is True
        waiting = [i for i in self.store.list_items() if self._needs_you(i)[0] and not is_notice(i)]   # v0.14.5
        out = []
        for p in self.store.list_projects():
            out.append({
                "slug": p.slug, "name": p.name, "goal": p.goal, "progress": p.progress,
                "next": p.next, "host": p.host, "sync": p.sync, "private": p.private,
                "paths": dict(p.paths or {}), "placement": p.placement,
                "needs_input": sum(1 for i in waiting if i.project == p.slug),
            })
            if planner_on:   # v0.18.0: the planner's pause flag, only while the planner is on
                out[-1]["paused"] = p.paused is True
        out.sort(key=lambda d: (-d["needs_input"], str(d["name"]).lower()))
        return out

    def _status(self) -> dict:
        counts: dict[str, int] = {}
        card_errors: list[list[str]] = []
        need_you = notices = 0   # v0.14.5: the owner-facing number counts decisions only
        for it in self.store.list_items():  # resets store.errors
            counts[it.state] = counts.get(it.state, 0) + 1
            if self._needs_you(it)[0]:   # review 0.14.5: as the page counts: needs_you items, notices apart
                if is_notice(it):
                    notices += 1
                else:
                    need_you += 1
            reason = stored_card_problem(it)
            if reason:
                card_errors.append([f"card:{it.id}", reason])
        self.store.list_projects()  # appends project sidecar errors
        errors = [[Path(p).as_posix(), reason] for p, reason in self.store.errors]
        errors += card_errors
        if self.sync_errors is not None:
            try:
                errors += [list(e) for e in self.sync_errors()]
            except Exception:  # noqa: BLE001 - status still answers
                log.exception("desk: sync errors unavailable")
        brief_publish = None
        if self.brief_status is not None:
            try:
                brief_publish = self.brief_status()
            except Exception:  # noqa: BLE001 - status still answers
                log.exception("desk: brief publish status unavailable")
        return {
            "version": __version__,
            "store": self.store.root.as_posix(),
            "store_engine": "sqlite",
            "last_backup": last_backup(self.store),
            "counts": counts,
            "need_you": need_you,
            "notices": notices,
            "errors": errors,
            "ledger": self.store.ledger_tail(10),
            "lanes": self.runner.budget() if self.runner else None,
            "orchestrator": self.runner.orchestrator_view() if self.runner else None,
            "hosts": self.runner.hosts_view() if self.runner else {},
            "memory_line": memory_line(self.runner),   # Task 14: the Claude home's desk line
            "owner_command": self._owner_command_view(),   # hook v3 H-R1: the "Run a command" sheet, or None
            "brief_publish": brief_publish,
            "planner": getattr(getattr(self.cfg, "planner", None), "enabled", False) is True,   # v0.18.0
            "capability_words": list(self.cfg.surface.capability_words),   # v0.12.0 (spec G2)
            "surface": "defaults" if self.cfg.surface.is_default else "config",
            # final review I-3: the Dragon host's last poll; the phone's Dragon strip shows "offline" past it
            "dragon": self.dragon_lease.view() if getattr(self, "dragon_lease", None) is not None else None,
        }

    # -- handoff (Plan 5e) ----------------------------------------------
    NOTE_FIELDS = ("done", "next", "open", "branch", "head")

    def _write_note(self, item: Item, raw) -> dict:
        if not isinstance(raw, dict):
            raise _Reply(400, {"error": "note must be an object"})
        fields = {}
        for key in self.NOTE_FIELDS:
            value = raw.get(key, "")
            if not isinstance(value, str):
                raise _Reply(400, {"error": f"note {key} must be a string"})
            fields[key] = value.strip()[:MAX_FIELD]
        by = role_of(self.principal) or self.principal.kind   # a host's role, else the page's kind
        note = {"branch": fields["branch"], "head": fields["head"], "host_from": by, "written": _now(),
                "done": fields["done"], "next": fields["next"], "open": fields["open"]}
        self.store.set_extra(item.id, {"handoff": note}, by="owner")
        return note

    def _set_needs(self, raw_id: str) -> None:
        """``POST /api/items/<id>/needs {"needs": [...]}``: the owner's correction, stored as exactly
        that list (no union); 400 on a word outside the capability list. 200 ``{"needs"}``.
        ``{"needs": null}`` deletes the key: the item's words are parsed from its text again. 403 for the box
        session host (F-4)."""
        if role_of(self.principal) == SESSION_HOST:
            raise _Reply(403, {"error": NO_MOVE_FOR_SESSION_HOST})
        body = self._read_json()
        item = self._item(raw_id)
        needs = body.get("needs")
        if "needs" in body and needs is None:
            if "needs" in (item.extra if isinstance(item.extra, dict) else {}):
                self.store.set_extra(item.id, {"needs": None}, by="owner")
            self._json(200, {"needs": None})
            return
        if not isinstance(needs, list) or not all(isinstance(w, str) for w in needs):
            raise _Reply(400, {"error": "needs must be a list of capability words"})
        for word in needs:
            if word not in self.cfg.surface.capability_words:
                raise _Reply(400, {"error": f"unknown capability: {word}"})
        needs = list(dict.fromkeys(needs))
        self.store.set_extra(item.id, {"needs": needs}, by="owner")
        self._json(200, {"needs": needs})

    # -- answer ---------------------------------------------------------
    def _answer(self, raw_id: str) -> None:
        """Runs outside the desk lock (``do_POST``): the immediate answer takes it here; a held one
        (``hold: true``, phone and desk sessions, v0.12.2 G1) goes to ``engine.hold_answer``, which takes
        the desk lock and then the engine lock. 202 ``{"held": {id, label, ms, group}}``."""
        body = self._answer_body()
        # ``via`` is the session's mode for every source, never the body's (laptop items since Plan
        # 4c, all of them since Plan 5), so the TV gate in answer_item cannot be talked around.
        session = self._principal_session()
        item_id, via = unquote(raw_id), session.mode
        self._hide_mail_id(item_id)
        if body["hold"]:
            if session.kind not in ("phone", "desk") or via not in ("phone", "desk"):
                raise _Reply(400, {"error": "hold is for lists"})
            if body["text"].strip():
                raise _Reply(400, {"error": "a text answer needs the card"})
            try:
                held = self.engine.hold_answer(session.device, via, item_id, body["option_id"],
                                               body["updated"])
            except AnswerError as e:
                raise _Reply(e.status, e.body) from None
            self._json(202, {"held": {"id": held.item_id, "label": held.label, "ms": int(UNDO_S * 1000),
                                      "group": held.group}})
            return
        with self.lock:
            try:
                reply = answer_item(self.store, self.runner, item_id, body["option_id"],
                                    body["text"], via, expect_updated=body["updated"],
                                    hooks=self.answer_hooks, confirm=body["confirm"],
                                    releases=getattr(self.cfg, "releases", None),
                                    roles=getattr(self.cfg, "roles", None))
            except AnswerError as e:
                raise _Reply(e.status, e.body) from None
        self._json(200, reply)

    def _undo(self, raw_id: str) -> None:
        """``POST /api/items/<id>/undo`` (phone and desk): take back this device's held list answer.
        200 ``{"undone": id}``; 403 not yours; 409 too late; 409 changed (the item was answered, edited or deleted
        since the hold: the hold is dropped, the other answer stands). Outside the desk lock here: the engine takes
        the desk lock, then the engine lock."""
        self._drain()   # the body, if any, says nothing
        session = self._principal_session()
        item_id = unquote(raw_id)
        self._hide_mail_id(item_id)
        try:
            self.engine.undo_answer(session.device, item_id)
        except AnswerError as e:
            raise _Reply(e.status, e.body) from None
        self._json(200, {"undone": item_id})

    # -- Later and the bulk route (v0.12.2 G2) ---------------------------------------------------------------
    @staticmethod
    def _later_flag(data: dict) -> bool:
        later = data.get("later")
        if not isinstance(later, bool):
            raise _Reply(400, {"error": "later must be true or false"})
        return later

    @staticmethod
    def _updated_of(data: dict) -> str | None:
        updated = data.get("updated")   # the item's stamp when the owner saw it
        if updated is not None and not isinstance(updated, str):
            raise _Reply(400, {"error": "updated must be a string"})
        return updated

    def _later(self, raw_id: str) -> None:
        """``POST /api/items/<id>/later {later, updated}`` (phone and desk): set the item aside on this session's
        device, or take it back. 200 ``{"later": bool}``; 404; 409 not waiting / stale. Outside the desk lock:
        ``engine.set_later`` takes it, then the engine lock."""
        body = self._read_json()
        later, updated = self._later_flag(body), self._updated_of(body)
        session = self._principal_session()
        self._hide_mail_id(unquote(raw_id))
        try:
            self.engine.set_later(session.device, unquote(raw_id), updated, later)
        except AnswerError as e:
            raise _Reply(e.status, e.body) from None
        self._json(200, {"later": later})

    def _bulk_items(self, body: dict, *, answer: bool) -> list[dict]:
        items = body.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= BULK_MAX:
            raise _Reply(400, {"error": f"items must be a list of 1 to {BULK_MAX}"})
        out = []
        for it in items:
            if not isinstance(it, dict) or not isinstance(it.get("id"), str) or not it["id"].strip():
                raise _Reply(400, {"error": "each item needs an id"})
            entry = {"id": it["id"].strip(), "updated": self._updated_of(it)}
            if answer:
                option_id = it.get("option_id")
                if not isinstance(option_id, str) or not option_id.strip():
                    raise _Reply(400, {"error": "option_id is required"})
                entry["option_id"] = option_id.strip()
            out.append(entry)
        return out

    def _bulk(self) -> None:
        """``POST /api/bulk`` (phone and desk, spec G2.3), outside the desk lock (the engine takes it per item):
        ``answer`` holds each item through ``hold_answer`` under one minted group (card-only and every other
        refusal come back per item, never held); ``later`` applies the Later rule per item; ``undo`` takes back
        this device's holds of a group still inside the window (``{"undone", "late", "changed"}``: a changed item
        was answered or edited elsewhere, its hold dropped). The body is checked whole before any item is touched
        (400)."""
        body = self._read_json()
        session = self._principal_session()
        action = body.get("action")
        if action == "undo":
            group = body.get("group")
            if not isinstance(group, str) or not group or len(group) > 64:
                raise _Reply(400, {"error": "group is required"})
            undone, late, changed = self.engine.undo_group(session.device, group)
            self._json(200, {"undone": undone, "late": late, "changed": changed})
            return
        if action not in ("answer", "later"):
            raise _Reply(400, {"error": "action must be answer, later or undo"})
        items = self._bulk_items(body, answer=action == "answer")
        for it in items:
            self._hide_mail_id(it["id"])
        results: list[dict] = []
        if action == "answer":
            via = session.mode
            if session.kind not in ("phone", "desk") or via not in ("phone", "desk"):
                raise _Reply(400, {"error": "hold is for lists"})
            group = uuid.uuid4().hex[:12]
            for it in items:
                try:
                    self.engine.hold_answer(session.device, via, it["id"], it["option_id"], it["updated"], group)
                    results.append({"id": it["id"], "ok": True})
                except AnswerError as e:
                    results.append({"id": it["id"], "ok": False, "error": str(e.body.get("error", e.status))})
                except Exception:   # one item never aborts the loop (earlier holds keep their group)
                    log.exception("bulk %s: item %s failed", action, it["id"])
                    results.append({"id": it["id"], "ok": False, "error": "internal"})
            self._json(200, {"group": group, "ms": int(UNDO_S * 1000), "results": results})
            return
        later = self._later_flag(body)
        for it in items:
            try:
                self.engine.set_later(session.device, it["id"], it["updated"], later)
                results.append({"id": it["id"], "ok": True})
            except AnswerError as e:
                results.append({"id": it["id"], "ok": False, "error": str(e.body.get("error", e.status))})
            except Exception:   # one item never aborts the loop (earlier holds keep their group)
                log.exception("bulk %s: item %s failed", action, it["id"])
                results.append({"id": it["id"], "ok": False, "error": "internal"})
        self._json(200, {"results": results})

    def _answer_body(self) -> dict:
        data = self._read_json()
        option_id, text = data.get("option_id"), data.get("text", "")
        if not isinstance(option_id, str) or not option_id.strip():
            raise _Reply(400, {"error": "option_id is required"})
        if not isinstance(text, str):
            raise _Reply(400, {"error": "text must be a string"})
        updated = data.get("updated")   # the item's stamp when the owner saw it
        if updated is not None and not isinstance(updated, str):
            raise _Reply(400, {"error": "updated must be a string"})
        confirm = data.get("confirm")   # SHA-256 hex of the confirm_text the owner confirmed (0.10.1)
        if confirm is not None and not (isinstance(confirm, str) and CONFIRM_RE.fullmatch(confirm)):
            raise _Reply(400, {"error": "confirm must be a 64-character hex string"})
        hold = data.get("hold", False)   # v0.12.2 G1: a list answer held UNDO_S (phone and desk)
        if not isinstance(hold, bool):
            raise _Reply(400, {"error": "hold must be true or false"})
        return {"option_id": option_id.strip(), "text": text, "updated": updated,
                "confirm": confirm.lower() if confirm is not None else None, "hold": hold}
