"""Answering an item: the one writer path for an owner's answer (desk click, TV, voice).

``answer_item`` is the body of ``POST /api/items/<id>/answer``; other callers (the voice
engine) call it too and hold the desk lock while they do, as the endpoint does.
"""
from __future__ import annotations

import datetime as _dt
import logging
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Mapping

from dragonos import images as _images
from dragonos import maillinks as _maillinks
from dragonos.maillinks import HUB_SOURCE
from dragonos import rubric as _rubric
from dragonos.adapters.decision_queue import SOURCE as QUEUE_SOURCE
from dragonos.adapters.decision_queue import project_file_detail
from dragonos.adapters.gmail_queue import refusal as gmail_refusal
from dragonos.bridge_api import stored_allowable
from dragonos.cards import (LABEL_MAX, QUESTION_MAX, SOURCE_LABELS, age_text, card_for, card_only, card_to_json,
                            confirm_text, payload_digest, payload_text, trim)
from dragonos.desk import alert_answers
from dragonos.desk import release_answers
from dragonos.desk.bridge_v1 import LAPTOP_SOURCE, TEXT_OPTION, laptop_expired
from dragonos.lanes.runner import LaneBudget, LaneError, Runner
from dragonos.roles import CARD_SOURCES as ROLE_CARD_SOURCES
from dragonos.roles import answers as role_answers
from dragonos.store.items import Item
from dragonos.store.projects import host_dir, path_key, rebase
from dragonos.store.store import Conflict, Store
from dragonos.voice import drafts

log = logging.getLogger("dragonos.desk")


def item_json(item: Item, *, project_name: str | None = None,
              now: _dt.datetime | None = None) -> dict:
    """Item fields as a JSON-ready dict, with ``klass`` emitted as ``class``, and the item's
    ``card`` (Plan 5c; ``project_name`` is the project's display name, ``now`` defaults to UTC now)."""
    data = asdict(item)
    data["class"] = data.pop("klass")
    if isinstance(data.get("extra"), dict):
        # Hubs build Phase 7b: the row carries only the links that may render (Gmail thread / search forms), and a
        # mail brief only as the card's view (card.mail_brief), not the raw brief a second time
        if "links" in data["extra"]:
            data["extra"]["links"] = _maillinks.safe_links(data["extra"]["links"])
        if item.source == "mail-brief":
            data["extra"].pop("mail_brief", None)
    when = now if now is not None else _dt.datetime.now(_dt.timezone.utc)
    try:
        data["card"] = card_to_json(card_for(item, project_name=project_name, now=when))
    except Exception as e:  # noqa: BLE001 - one odd item never makes /api/items 500
        log.warning("desk: item %s has no card (%s: %s); showing a minimal one", item.id, type(e).__name__, e)
        data["card"] = _fallback_card(item, project_name, when)
    return data


def _s(v: object) -> str:
    return v if isinstance(v, str) else ""


def _fallback_card(item: Item, project_name: str | None, now: _dt.datetime) -> dict:
    """The minimal card when ``card_for`` fails: the title as the question, no why, the item's options
    (recommended first), the body as details; rough, by the parser."""
    options = []
    raw = item.options if isinstance(item.options, list) else []
    for o in sorted(raw, key=lambda o: not getattr(o, "recommended", False)):
        oid = _s(getattr(o, "id", ""))
        if oid:
            label = trim(_s(getattr(o, "label", "")), LABEL_MAX)[0] or oid
            options.append({"id": oid, "label": label, "recommended": bool(getattr(o, "recommended", False))})
    updated, created = _s(item.updated), _s(item.created)
    try:
        age = age_text(updated if item.state == "needs-owner" else created, now)
    except Exception:  # noqa: BLE001 - the fallback itself never raises
        age = ""
    source = _s(item.source)
    meta = {"project": _s(project_name) or _s(item.project), "kind": _s(item.kind),
            "source_label": SOURCE_LABELS.get(source, source), "age": age, "major": bool(item.major),
            "updated": updated, "created": created, "series": False}
    try:
        only = bool(card_only(item))
    except Exception:  # noqa: BLE001 - the fallback itself never raises
        only = False
    try:
        block = _rubric.summary((item.extra if isinstance(item.extra, dict) else {}).get("rubric"))
    except Exception:  # noqa: BLE001 - the fallback itself never raises
        block = None
    try:
        shown = _images.view(item)
    except Exception:  # noqa: BLE001 - the fallback itself never raises
        shown = []
    return {"question": trim(_s(item.title), QUESTION_MAX)[0] or _s(item.id), "why": "", "options": options,
            "meta": meta, "details": _s(item.body), "face_details": False, "rough": True, "by": "parser",
            "card_only": only, "rubric": block, "images": shown}


class AnswerError(Exception):
    """A refused answer: the HTTP status and JSON body to answer with."""

    def __init__(self, status: int, body: dict):
        super().__init__(body)
        self.status = status
        self.body = body


def notify(runner: Runner | None, note: str) -> None:
    """Tell the orchestrator the owner acted; a failure never fails the request."""
    if runner is None:
        return
    try:
        runner.notify_owner_action(note)
    except Exception as e:  # noqa: BLE001 - the owner's action already succeeded
        log.warning("desk: orchestrator not notified (%s): %s", note, e)


def _remote_live(runner: Runner, item_id: str) -> bool:
    """The item's lane runs (or was requested) on a remote lane host."""
    try:
        if runner.remote_role(item_id) is None:
            return False
        lane = runner.lanes.get(item_id)
    except Exception as e:  # noqa: BLE001 - the answer is saved; a bad lane file is not fatal
        log.warning("desk: lane %s unreadable: %s", item_id, e)
        return False
    return lane is not None and lane.state in ("requested", "running", "idle")


def _stop_lane(runner: Runner | None, item_id: str, reply: dict) -> None:
    """Closing an item stops its live lane (here, or on a remote lane host: a request is cancelled,
    a running or idle lane there becomes stop_requested); a failure never undoes the saved answer."""
    reply["lane_stopped"] = False
    # v0.13.0 G9: a task made from a session stops with its item too (its session closes).
    session_open = getattr(runner, "session_lane_open", None)
    if runner is None or (item_id not in runner.live_ids() and not _remote_live(runner, item_id)
                          and not (session_open is not None and session_open(item_id))):
        return
    try:
        runner.stop(item_id, note="item closed")
    except Exception as e:  # noqa: BLE001 - the answer is saved; report the lane
        log.warning("desk: lane %s not stopped: %s", item_id, e)
        reply["lane_error"] = str(e)
    else:
        reply["lane_stopped"] = True


def _queue_file(store: Store, runner: Runner | None, item: Item) -> tuple[Path, dict]:
    """The item's queue file on this host and the ``project_file_detail`` keywords.
    Without a runner (no lanes, unit tests) or a store project: ``source_path`` as is."""
    cfg = getattr(runner, "cfg", None)
    if cfg is None or not item.project:
        return Path(item.source_path), {}
    try:
        project = store.get_project(item.project)
    except KeyError:
        return Path(item.source_path), {}
    role = cfg.host_role
    path, base = rebase(project, item.source_path, role), host_dir(project, role)
    if path is None or base is None:
        raise ValueError(f"project has no path on {role}")
    if not path_key(path).startswith(path_key(base).rstrip("/") + "/"):
        return path, {}   # a file outside the project's directory: matched by its path
    return path, {"base": base, "project": project.slug}


def _project_queue(store: Store, runner: Runner | None, item: Item, reply: dict) -> None:
    """Write the answer back to its decision-queue file; report what happened in ``reply``."""
    reply["queue_branch"] = None
    try:
        path, keywords = _queue_file(store, runner, item)
        result = project_file_detail(store, path, **keywords)
    except Exception as e:  # noqa: BLE001 - the answer is saved; report the file
        log.warning("desk: queue file %s not updated: %s", item.source_path, e)
        reply["queue_file"] = f"not updated: {e}"
        return
    # the edit is local and uncommitted; the page names the branch
    reply["queue_branch"] = result.branch
    if item.extra.get("queue_id") not in result.moved:
        if result.skipped.get(item.extra.get("queue_id")) == "nonce changed":
            reply["queue_file"] = ("not written: the line's nonce changed since"
                                   " import; dragonos import re-opens it")
        else:
            reply["queue_file"] = "not written: line not under ## Open"


def tv_may_allow(item: Item) -> bool:
    """May the TV (voice) answer ``allow`` on this laptop item? Only when the classifier said so when it
    was filed and the stored tool input still renders to exactly the body (``stored_allowable``, the
    same test the TV queue's chips use). The one gate for a spoken allow."""
    return stored_allowable(item.extra, item.body)


def _laptop_refusal(item: Item, option_id: str, text: str, via: str) -> AnswerError | None:
    """The extra rules for a laptop item's answer (``source: laptop``), or None when it may go."""
    if option_id not in {o.id for o in item.options}:
        return AnswerError(400, {"error": "unknown option"})
    if option_id == TEXT_OPTION and not text.strip():
        return AnswerError(400, {"error": "text is required"})
    if via == "tv" and option_id == "allow" and not tv_may_allow(item):
        return AnswerError(403, {"error": "allow needs the keyboard"})
    return None


def _move(store: Store, item_id: str, to: str, note: str, expect_updated: str | None) -> Item:
    """``store.transition`` by the owner from ``needs-owner``; a Conflict is the 409 answer_item gives."""
    try:
        return store.transition(item_id, to, by="owner", note=note, expect_state="needs-owner",
                                expect_updated=expect_updated)
    except Conflict as c:
        if c.field == "updated":
            raise AnswerError(409, {"error": "stale", "updated": c.actual}) from None
        raise AnswerError(409, {"error": "not answerable", "state": c.actual}) from None


def _answer_draft(store: Store, runner: Runner | None, item: Item, option_id: str, via: str,
                  expect_updated: str | None) -> dict:
    """A TV draft (Plan 4c Task 6): ``cancel`` drops it; ``start`` needs a brief, a known project and the
    lanes, moves it to ``in-progress`` (options cleared, ``extra.draft`` = "started") and starts its lane.
    A lane that does not start puts the draft back (``needs-owner``, options restored): 429 over budget,
    409 otherwise. Drafts call no answer hooks; a started lane is told to the orchestrator as "lane start"."""
    if option_id == drafts.CANCEL.id:
        return item_json(_move(store, item.id, "dropped", f"{via}: cancel", expect_updated))
    if option_id != drafts.START.id:
        raise AnswerError(400, {"error": "unknown option"})
    if not drafts.brief_of(item).strip():
        raise AnswerError(409, {"error": "draft incomplete", "missing": "brief"})
    if not item.project or item.project not in drafts.projects_map(store):
        raise AnswerError(409, {"error": "draft incomplete", "missing": "project"})
    if runner is None:
        raise AnswerError(409, {"error": "lanes are not running"})
    started = _move(store, item.id, "in-progress", f"{via}: start", expect_updated)
    started.options, started.extra = [], {**started.extra, "draft": drafts.STARTED}
    store.save(started)
    try:
        runner.start(item.id)
    except Exception as e:
        _restore_draft(store, item.id, e)
        if isinstance(e, LaneBudget):
            raise AnswerError(429, {"error": str(e)}) from None
        if isinstance(e, LaneError):   # LaneOffline too
            raise AnswerError(409, {"error": str(e)}) from None
        raise
    notify(runner, "lane start")   # as the desk's lane start does
    reply = item_json(store.get(item.id))
    reply["lane_started"] = True
    return reply


def _restore_draft(store: Store, item_id: str, error: Exception) -> None:
    """The lane did not start: the draft waits on the owner again, with its options."""
    item = store.get(item_id)
    item.options, item.extra = [drafts.START, drafts.CANCEL], {**item.extra, "draft": True}
    store.save(item)
    store.transition(item_id, "needs-owner", by="dragonos", note=f"lane did not start: {error}")


def _run_hook(store: Store, item: Item, hook: Callable[[Store, Item], None], reply: dict) -> None:
    """An owner adapter's ``on_answer`` (``dragonos.adapters.plugin``), after the answer committed. A failure
    never undoes the answer: it is logged, ledgered on the item and named in ``reply["adapter"]``."""
    try:
        hook(store, item)
    except Exception as e:  # noqa: BLE001 - the answer is saved; report the write-back
        log.warning("desk: adapter %s: answer on %s not written back: %s", item.source, item.id, e)
        try:
            store.ledger(item.id, by="dragonos", note=f"adapter {item.source}: answer not written back: {e}")
        except Exception:  # noqa: BLE001 - the warning above still says it
            log.exception("desk: could not ledger the adapter failure on %s", item.id)
        reply["adapter"] = f"failed: {e}"
    else:
        reply["adapter"] = "written"


def _release_answer(store: Store, item: Item, option_id: str, text: str, via: str, releases, runner,
                    confirmed: str | None, expect_updated: str | None, now: float | None) -> Item | None:
    """``release_answers.handle`` with this desk's ``releases`` block (Hubs Phase 6)."""
    from dragonos import __version__
    if releases is None:
        releases = getattr(getattr(runner, "cfg", None), "releases", None)
    when = _dt.datetime.fromtimestamp(time.time() if now is None else now, _dt.timezone.utc)
    try:
        return release_answers.handle(store, item, option_id, text, via, releases=releases, digest=confirmed,
                                      expect_updated=expect_updated, now=when, version=__version__)
    except release_answers.ReleaseRefused as e:
        raise AnswerError(e.status, e.body) from None


def _hub_answer(store: Store, item: Item, option_id: str, via: str, note: str, expect_updated: str | None) -> dict:
    """Hubs build Phase 9: a hub's card (source ``hub``) takes one of its own options and is recorded through the
    normal transition (so the waker's ``card-answered`` reaches the hub) and nothing else follows: no adapter hook, no
    queue write, no lane stop, no orchestrator note. Never on the TV; no free text (the conversation is the Claude
    app)."""
    if via == "tv":
        raise AnswerError(409, {"error": "card-only", "detail": "a hub card is answered on the phone or the desk"})
    if option_id not in {o.id for o in item.options}:
        raise AnswerError(400, {"error": "unknown option"})
    try:
        done = store.transition(item.id, "done", by="owner", note=note, answer={"option_id": option_id, "text": ""},
                                expect_state="needs-owner", expect_updated=expect_updated)
    except Conflict as c:
        if c.field == "updated":
            raise AnswerError(409, {"error": "stale", "updated": c.actual}) from None
        raise AnswerError(409, {"error": "not answerable", "state": c.actual}) from None
    return item_json(done)


def answer_item(store: Store, runner: Runner | None, item_id: str, option_id: str, text: str,
                via: str, *, expect_updated: str | None = None, now: float | None = None,
                hooks: Mapping[str, Callable[[Store, Item], None]] | None = None,
                confirm: str | None = None, releases=None, roles=None) -> dict:
    """Answer a ``needs-owner`` item (state ``done``, ledger note ``<via>: <option_id>``).

    ``expect_updated`` is the ``updated`` stamp of the item the owner saw: when the item
    changed since, nothing is written (409 stale). Raises ``AnswerError``. The caller holds
    the desk lock. A laptop item (``source: laptop``) also needs one of its own option ids,
    text with ``_text``, and ``tv_may_allow`` for an allow said on the TV; one whose ``expires``
    is past at ``now`` (default: the wall clock) or unparsable is 409 ``expired``. Its answer goes
    back to the laptop through ``/v1``, so the orchestrator is not told and no lane is stopped.
    A TV draft (``voice.drafts.is_draft``) takes only ``start`` or ``cancel`` (``_answer_draft``).
    A gmail-nightly question (source ``gmail-queue``, Hubs build Phase 7b) is read-only: 409 ``read-only`` from every
    surface, before any write (``gmail_queue.refusal``; it is answered by email reply until a card path exists).
    ``hooks`` maps an item ``source`` to its owner adapter's answer hook (``plugin.answer_hooks``): after
    the answer commits, the item's hook runs (still under the desk lock), ``reply["adapter"]`` = "written"
    or "failed: <e>". Draft and laptop items never call hooks.
    A card-only item (``cards.card_only``, Plan 5a) is refused on the TV (409 ``card-only`` with the payload,
    whatever the client sends) and elsewhere needs ``confirm`` = ``cards.payload_digest`` of
    ``cards.confirm_text(item, option_id)`` (else 409 ``confirm``); both 409 bodies carry ``payload`` (what the
    panel shows) and ``confirm_text`` (what the digest covers: card question, why, payload); the ledger note then
    gains ``· confirm: <first 12 hex>``, and the write expects the version the payload was computed from.
    A release card (source ``release``, Hubs Phase 6) then goes to ``release_answers.handle`` with ``releases`` (the
    config's ``releases`` block; None = ``runner.cfg.releases`` when there is one, else off): Publish moves it to
    ``in-progress`` and writes the confirmation file; Hold and Ask for changes close it as usual.
    A role card (Opportunities or Monday, Hubs build Phase 8) then goes to ``roles.answers.handle`` with ``roles`` (the
    config's ``roles`` block; None = ``runner.cfg.roles`` when there is one, else off): each answer is one line of the
    card, recorded only; no hook, lane stop or orchestrator note follows."""
    try:
        item = store.get(item_id)
    except KeyError:
        raise AnswerError(404, {"error": "not found"}) from None
    if item.state != "needs-owner":
        raise AnswerError(409, {"error": "not answerable", "state": item.state})
    if expect_updated is not None and item.updated != expect_updated:
        raise AnswerError(409, {"error": "stale", "updated": item.updated})
    if drafts.is_draft(item):
        return _answer_draft(store, runner, item, option_id, via, expect_updated)
    read_only = gmail_refusal(item)   # Hubs build Phase 7b, R7: a gmail-nightly question is answered by email
    if read_only is not None:
        raise AnswerError(409, read_only)
    laptop = item.source == LAPTOP_SOURCE
    if laptop:
        if laptop_expired(item, time.time() if now is None else now):
            raise AnswerError(409, {"error": "not answerable", "state": item.state, "detail": "expired"})
        refusal = _laptop_refusal(item, option_id, text, via)
        if refusal is not None:
            raise refusal
    note = f"{via}: {option_id}"
    confirmed = None   # Hubs Phase 6: the digest a release Publish binds
    if card_only(item):
        payload = payload_text(item, option_id)
        when = _dt.datetime.fromtimestamp(time.time() if now is None else now, _dt.timezone.utc)
        text_to_confirm = confirm_text(item, option_id, now=when)
        if via == "tv":
            raise AnswerError(409, {"error": "card-only", "payload": payload,
                                    "confirm_text": text_to_confirm})
        digest = payload_digest(text_to_confirm)
        if confirm != digest:
            raise AnswerError(409, {"error": "confirm", "payload": payload,
                                    "confirm_text": text_to_confirm})
        note += f" · confirm: {digest[:12]}"
        confirmed = digest
        # The digest binds this version: a change before the write is stale, never a different payload.
        expect_updated = item.updated
    if item.source == HUB_SOURCE:   # Hubs build Phase 9: recorded only; no class of a hub card has an effect
        return _hub_answer(store, item, option_id, via, note, expect_updated)
    if item.source in ROLE_CARD_SOURCES:   # Hubs build Phase 8: recorded only; no agent acts on a role answer
        if roles is None:
            roles = getattr(getattr(runner, "cfg", None), "roles", None)
        try:
            got = role_answers.handle(store, item, option_id, via, roles=roles, note=note,
                                      expect_updated=expect_updated)
        except role_answers.RolesRefused as e:
            raise AnswerError(e.status, e.body) from None
        if got is not None:
            reply = item_json(got[0])
            reply["roles"] = got[1]
            return reply
    if item.source == release_answers.SOURCE:
        acted = _release_answer(store, item, option_id, text, via, releases, runner, confirmed, expect_updated, now)
        if acted is not None:
            reply = item_json(acted)
            reply["release"] = {"confirmed": True, "file": acted.extra["release"]["confirm"]["file"] or None}
            notify(runner, "answer")
            return reply
    if not laptop:   # v0.15.0: Investigate, Hand to laptop and Apply fix on an alert do not simply close it
        try:
            acted = alert_answers.handle(store, runner, item, option_id, text, via, move=_move,
                                         expect_updated=expect_updated)
        except alert_answers.AlertRefused as e:
            raise AnswerError(e.status, e.body) from None
        if acted is not None:
            reply = item_json(acted)
            if acted.state == "in-progress":
                reply["investigating"] = True
            else:
                reply["handed_to"] = acted.extra.get("handed_to")
                notify(runner, "lane start")
            return reply
    answer = {"option_id": option_id, "text": text}
    try:
        # The checks again, inside the write: another process may have moved the item.
        item = store.transition(item.id, "done", by="owner", note=note,
                                answer=answer, expect_state="needs-owner",
                                expect_updated=expect_updated)
    except Conflict as c:
        if c.field == "updated":
            raise AnswerError(409, {"error": "stale", "updated": c.actual}) from None
        raise AnswerError(409, {"error": "not answerable", "state": c.actual}) from None
    alert_answers.after_close(store, item, option_id)   # v0.15.0: Ignore mutes the alert key
    reply = item_json(item)
    if laptop:
        return reply
    if item.source == QUEUE_SOURCE and item.source_path:
        _project_queue(store, runner, item, reply)
    if hooks and item.source in hooks:
        _run_hook(store, item, hooks[item.source], reply)
    _stop_lane(runner, item.id, reply)
    notify(runner, "answer")
    return reply
