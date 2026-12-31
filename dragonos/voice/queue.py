"""Store items -> ``Question`` list (moved from an earlier version's dragon/store_adapter.py: the mapping only).

The v1 gates stay: an item's ``voice_approvable`` comes from the class allowlist
(``dragonos.cards.card_only_fields``, shared with the desk confirm floor) when the item is an approval, is marked
major or carries a class;
an item without a class that is neither approval nor major is voice-approvable.

Item text is untrusted: ids and ``updated`` reach the talk seed and the notes outside the untrusted block,
so both are held to a strict shape (bad ids are skipped, a bad ``updated`` gives no nonce).

Plan 4c Task 4: laptop items (``source: laptop``, filed by ``/v1``) and lane prompts are TV cards too. A
permission card offers allow only when the voice allowlist passes (``bridge_api.stored_allowable`` for a
stored item, ``lane_prompt_allowable`` for a lane); otherwise it is deny-only with ``KEYBOARD_HINT``.

Plan 4c Task 6: a TV draft (``source: tv``, ``extra.draft`` True) is Dragon's draft card: source
"conversation", kind "task", class "code" (voice-approvable), options Start / Cancel, the brief as its body.

Plan 5c Task 4: every store question is built from the item's card (``item_json``'s ``card``; a hand-built
dict without one gets ``cards.card_for``): title = the card question, body = the face text (P4: the card's
why, plus "<label>: <description>" of the recommended option when it has one, R25; laptop permission/relay keep "" or ``KEYBOARD_HINT`` with the command as the code artifact; a laptop
ask/continue whose question was trimmed shows the full text), ``why``, ``details`` (server-side) and
``meta``. Option labels are the card's (the gate hears the words on screen, B6); ids, order and
``recommended`` are the item's. Laptop option sets stay as they were (C8).
"""
from __future__ import annotations

import datetime as _dt
import logging
import re

from dragonos import cards
from dragonos.bridge_api import (DENY_ONLY_OPTIONS, KEYBOARD_HINT, PERMISSION_OPTIONS, lane_allowable,
                                 render_tool_call, stored_allowable)
from dragonos.desk.bridge_v1 import LAPTOP_SOURCE, TEXT_OPTION
from dragonos.voice import drafts
from dragonos.voice.gate import PERMISSION_KINDS, TEXT_KINDS
from dragonos.voice.protocol import Artifact, Option, Question
from dragonos.voice.say import SOURCE_LABEL

log = logging.getLogger("dragonos.voice.queue")

BODY_MAX = 2000
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,79}")  # DragonOS ids look like OPS-1@76a672c7
UPDATED_RE = re.compile(r"[0-9T:.+\-Z]{1,40}")
TV_LABEL_RE = re.compile(r"[A-Z][A-Z0-9 ]{0,15}")


def tv_label(it: dict) -> str:
    """The card's label: ``extra.tv_label`` when it is a short upper-case word (``TV_LABEL_RE``; an owner
    adapter sets it), else the item's kind in capitals."""
    extra = it.get("extra")
    label = extra.get("tv_label") if isinstance(extra, dict) else None
    if isinstance(label, str) and TV_LABEL_RE.fullmatch(label):
        return label
    return it["kind"].upper()


def _nonempty_str(v: object) -> bool:
    return isinstance(v, str) and bool(v)


def _options(raw: object) -> list[Option] | None:
    """Options with any recommended one first (stable otherwise), keeping the flag (B9); None when
    malformed."""
    if not isinstance(raw, list):
        return None
    if not all(isinstance(o, dict) and _nonempty_str(o.get("id")) and isinstance(o.get("label"), str)
               for o in raw):
        return None
    ordered = sorted(raw, key=lambda o: not o.get("recommended"))  # sorted is stable
    return [Option(o["id"], o["label"], bool(o.get("recommended"))) for o in ordered]


# --- the card (Plan 5c) ---------------------------------------------------------------------------------

def _text(v: object) -> str:
    return v if isinstance(v, str) else ""


def _card(it: dict, now: _dt.datetime | None) -> dict | None:
    """The item's card as JSON: ``it["card"]`` (``item_json``), else ``cards.card_for`` on the dict read back
    as an Item, with odd field types (a hand-built or edited dict) made harmless first. None (with a
    warning) when that still fails: the caller skips the item (R12b)."""
    card = it.get("card")
    if isinstance(card, dict) and isinstance(card.get("question"), str):
        return card
    from dragonos.lanehost.hoststore import item_from_json   # the inverse of item_json
    clean = dict(it)
    for key in ("body", "created", "updated"):
        clean[key] = _text(clean.get(key))
    for key in ("project", "source", "source_path", "class"):
        if not isinstance(clean.get(key), str):
            clean[key] = None
    clean["major"] = bool(clean.get("major"))
    if not isinstance(clean.get("deliverables"), list):
        clean["deliverables"] = []
    if not isinstance(clean.get("answer"), dict):
        clean["answer"] = None
    when = now if now is not None else _dt.datetime.now(_dt.timezone.utc)
    try:
        return cards.card_to_json(cards.card_for(item_from_json(clean), project_name=None, now=when))
    except Exception as e:  # noqa: BLE001 - one odd dict never takes the queue down
        log.warning("store item %r skipped: no card (%s)", it.get("id"), e)
        return None


def card_meta(card: dict) -> dict:
    """``Question.meta``: the header fields of the card's meta (age already text, C14)."""
    meta = card.get("meta") if isinstance(card.get("meta"), dict) else {}
    out = {"project": _text(meta.get("project")), "kind": _text(meta.get("kind")),
           "source_label": _text(meta.get("source_label")), "age": _text(meta.get("age")),
           "series": meta.get("series") is True}
    rub = card.get("rubric")   # v0.12.0 D3: the TV reads the count only ("1 of 2"), never the lines
    if isinstance(rub, dict) and isinstance(rub.get("met"), int) and isinstance(rub.get("total"), int) \
            and rub["total"] > 0:
        out["rubric"] = f"{rub['met']} of {rub['total']}"
    shown = card.get("images")   # v0.16.0: the card's images (url, label, alt, caption, size), large on the TV
    if isinstance(shown, list):
        keep = ("url", "label", "alt", "caption", "width", "height")
        imgs = [{k: i[k] for k in keep if k in i} for i in shown
                if isinstance(i, dict) and isinstance(i.get("url"), str) and i["url"].startswith("/api/images/")]
        if imgs:
            out["images"] = imgs
    return out


def _card_options(card: dict) -> list:
    options = card.get("options")
    return options if isinstance(options, list) else []


def _labelled(opts: list[Option], card: dict) -> list[Option]:
    """The item's options (ids, order) with the card's labels and recommended flags (B6)."""
    by_id = {o["id"]: o for o in _card_options(card)
             if isinstance(o, dict) and isinstance(o.get("id"), str)}
    out = []
    for o in opts:
        c = by_id.get(o.id, {})
        label = c.get("label") if _nonempty_str(c.get("label")) else o.label
        recommended = c["recommended"] if isinstance(c.get("recommended"), bool) else o.recommended
        out.append(Option(o.id, label, recommended))
    return out


def _face(card: dict) -> dict:
    """The Question fields every store card shares."""
    return dict(why=_text(card.get("why")), details=_text(card.get("details")), meta=card_meta(card))


def store_face(card: dict, proposed: str | None = None) -> str:
    """R25: a store card's face text: the why, plus "<label>: <description>" of the recommended option
    when it has one (the proposed text Approve approves), so the read-to-end digest covers it.

    R28: with ``proposed`` (a decision-queue item's ``extra.proposed``) the second line is
    "<recommended label>: <the full proposed text>", whatever the card's description says (that is cut to
    100 characters, and a stored card may drop or paraphrase it); only BODY_MAX caps it."""
    lines = [_text(card.get("why"))]
    rec = next((o for o in _card_options(card) if isinstance(o, dict) and o.get("recommended") is True), None)
    label = rec.get("label") if rec is not None and _nonempty_str(rec.get("label")) else None
    if proposed is not None:
        lines.append(f"{label or 'Approve'}: {proposed}")
    elif label and _nonempty_str(rec.get("description")):
        lines.append(f"{label}: {rec['description']}")
    return "\n".join(line for line in lines if line)[:BODY_MAX]


def _proposed(it: dict) -> str | None:
    """R28: a decision-queue item's ``extra.proposed``, whitespace collapsed; None when absent or empty."""
    extra = it.get("extra") if isinstance(it.get("extra"), dict) else {}
    proposed = extra.get("proposed")
    if it.get("source") != "decision-queue" or not isinstance(proposed, str):
        return None
    return " ".join(proposed.split()) or None


def _permission_view(allowable: bool) -> tuple[list[Option], str]:
    """(options, body) of a laptop or lane permission card: allow/deny, or deny-only with the hint."""
    if allowable:
        return list(PERMISSION_OPTIONS), ""
    return list(DENY_ONLY_OPTIONS), KEYBOARD_HINT


def _laptop_question(it: dict, nonce: str | None, card: dict) -> Question | None:
    """A ``source: laptop`` item (filed by ``/v1``) as its TV card, or None when malformed. The option sets
    are the laptop's own (C8); the title is the card question; P4 bodies."""
    extra = it.get("extra") if isinstance(it.get("extra"), dict) else {}
    kind = extra.get("laptop_kind")
    if not isinstance(kind, str) or kind not in PERMISSION_KINDS | TEXT_KINDS:   # a list is unhashable
        log.warning("laptop item %r skipped: unknown laptop_kind %r", it["id"], kind)
        return None
    body = it.get("body") if isinstance(it.get("body"), str) else ""
    face = _face(card)
    common = dict(id=it["id"], source="laptop", title=_text(card.get("question")) or it["title"],
                  item_class=None, nonce=nonce, origin="store", label=SOURCE_LABEL["laptop"], kind=kind,
                  **face)
    if kind in PERMISSION_KINDS:
        allowable = stored_allowable(extra, body)   # the same test answer_item's TV gate uses
        options, shown = _permission_view(allowable)
        return Question(body=shown, options=options, artifact=Artifact("code", "", body),
                        voice_approvable=allowable, **common)
    opts = _options(it.get("options"))
    if opts is None:
        log.warning("laptop item %r skipped: options must be a list of {id, label}", it["id"])
        return None
    full = body or it["title"]
    trimmed = cards.trim(full, cards.QUESTION_MAX)[1]
    return Question(body=full[:BODY_MAX] if trimmed else face["why"],
                    options=[o for o in opts if o.id != TEXT_OPTION],
                    artifact=Artifact("none"), voice_approvable=True, **common)


def is_draft_item(it: dict) -> bool:
    """``drafts.is_draft`` on an item dict."""
    extra = it.get("extra") if isinstance(it.get("extra"), dict) else {}
    return it.get("source") == drafts.DRAFT_SOURCE and extra.get("draft") is True


def is_draft_question(q: Question) -> bool:
    """A TV draft's card (only drafts map to a store card from source "conversation")."""
    return q.origin == "store" and q.source == "conversation" and q.kind == drafts.KIND


def draft_question(it: dict, nonce: str | None, card: dict | None = None) -> Question:
    """The draft card: the card question ("Start this task?") and why (the draft title); the body stays
    the brief, because the brief is what Start approves (it is also the card's details)."""
    card = card if card is not None else (_card(it, None) or {})
    body = it.get("body") if isinstance(it.get("body"), str) else ""
    return Question(id=it["id"], source="conversation", title=_text(card.get("question")) or it["title"],
                    body=body[:BODY_MAX],
                    options=[Option(drafts.START.id, drafts.START.label),
                             Option(drafts.CANCEL.id, drafts.CANCEL.label)],
                    artifact=Artifact("none"), item_class="code", voice_approvable=True, nonce=nonce,
                    kind=drafts.KIND, origin="store", label=None, **_face(card))


def questions_from_items(items: list[dict], *, now: _dt.datetime | None = None) -> list[Question]:
    """One Question per item that needs the owner and has options, built from its card; malformed items
    are skipped with a warning each. Laptop items (``source: laptop``) come first (stable): a live session
    waits on them. ``now`` dates the age of a card built here (dicts without ``card``)."""
    out: list[Question] = []
    for it in items:
        if not isinstance(it, dict):
            log.warning("store item skipped: not an object (%s)", type(it).__name__)
            continue
        iid = it.get("id")
        if not (_nonempty_str(iid) and _nonempty_str(it.get("title")) and _nonempty_str(it.get("kind"))):
            log.warning("store item %r skipped: missing id, title or kind", iid)
            continue
        if not ID_RE.fullmatch(iid):
            log.warning("store item %r skipped: id must match %s", iid[:100], ID_RE.pattern)
            continue
        if it.get("state") != "needs-owner" or it.get("options") == []:
            continue
        opts = _options(it.get("options"))
        if opts is None:
            log.warning("store item %r skipped: options must be a list of {id, label}", iid)
            continue
        updated = it.get("updated")
        nonce = updated if isinstance(updated, str) and UPDATED_RE.fullmatch(updated) else None
        card = _card(it, now)
        if card is None:
            continue
        if it.get("source") == LAPTOP_SOURCE:
            if (lq := _laptop_question(it, nonce, card)) is not None:
                out.append(lq)
            continue
        if is_draft_item(it):
            out.append(draft_question(it, nonce, card))
            continue
        kind = it["kind"]
        item_class = it.get("class") if isinstance(it.get("class"), str) else None
        # Fail closed: any explicit class must be on the allowlist; no class gates only approval/major items.
        # One predicate with the desk's confirm floor (``cards.card_only_fields``).
        card_only = cards.card_only_fields(kind, item_class, bool(it.get("major")))
        face = _face(card)
        out.append(Question(
            id=iid,
            source="routine",
            title=_text(card.get("question")) or it["title"],
            body=store_face(card, _proposed(it)),   # P4 + R25/R28: the why, then what Approve approves
            options=_labelled(opts, card),
            artifact=Artifact("none"),
            item_class=item_class,
            voice_approvable=not card_only,
            nonce=nonce,
            origin="store",
            label=tv_label(it),
            **face,
        ))
    return sorted(out, key=lambda q: q.source != "laptop")   # sorted is stable


# --- lane prompts ---------------------------------------------------------------------------------------

LANE_PREFIX = "lane:"
LANE_LABEL = "LANE"


def lane_question_id(item_id: str, prompt_id: str) -> str:
    return f"{LANE_PREFIX}{item_id}:{prompt_id}"


def parse_lane_id(qid: str) -> tuple[str, str] | None:
    """(item id, prompt id) of a lane question id, else None (a store item's id)."""
    if not isinstance(qid, str) or not qid.startswith(LANE_PREFIX):
        return None
    item_id, sep, prompt_id = qid[len(LANE_PREFIX):].rpartition(":")
    return (item_id, prompt_id) if sep and item_id and prompt_id else None


def lane_prompt_allowable(lane, prompt, *, deny_tools=(), mcp_tools=()) -> bool:
    """May the TV allow this lane permission prompt? The one test for the TV card, the TV's commit and
    a tv session's lane reply on the desk: the shown input is the whole call (``Prompt.exact``) and
    ``bridge_api.lane_allowable`` passes in the lane's cwd."""
    try:
        if prompt is None or prompt.kind != "permission" or not isinstance(prompt.input, dict):
            return False
        return lane_allowable(prompt.tool, prompt.input, lane.cwd, exact=prompt.exact is True,
                              deny_tools=tuple(deny_tools or ()), mcp_tools=tuple(mcp_tools or ()))
    except Exception:  # noqa: BLE001 - any failure is deny-only
        log.exception("lane prompt classification failed; deny-only")
        return False


def lane_ask(prompt) -> dict | None:
    """The one question of a question prompt the TV can show (one question, not multiSelect, at least one
    option label), else None: that prompt stays on the desk only."""
    qs = prompt.questions if isinstance(prompt.questions, list) else []
    if len(qs) != 1 or not isinstance(qs[0], dict):
        return None
    q = qs[0]
    labels = [o.get("label") for o in q.get("options") or [] if isinstance(o, dict)]
    if (q.get("multiSelect") or not isinstance(q.get("question"), str) or not q["question"].strip()
            or not labels or not all(_nonempty_str(lb) for lb in labels)):
        return None
    return q


def _lane_meta(it: dict, kind: str) -> dict:
    project = it.get("project") if isinstance(it.get("project"), str) else ""
    return {"project": project, "kind": kind, "source_label": cards.SOURCE_LABELS["lane"], "age": "",
            "series": False}


def _lane_details(q: dict) -> str:
    """The verbatim question prompt: its question, then one line per option (label, description)."""
    lines = [q["question"]]
    for o in q["options"]:
        desc = o.get("description") if isinstance(o.get("description"), str) else ""
        lines.append(f"- {o['label']}: {desc}" if desc else f"- {o['label']}")
    return "\n".join(lines)


def questions_from_lanes(pairs: list, *, deny_tools=(), mcp_tools=()) -> list[Question]:
    """One TV card per lane prompt waiting on the owner. ``pairs`` are (item dict, Lane); an item that is
    done or dropped, or a lane without a pending prompt, gives none. Permission prompts are deny-only
    unless ``lane_prompt_allowable``; a question prompt shows only as ``lane_ask`` allows.

    Plan 5c B11: title = the AskUserQuestion question (trimmed to 90) or "Allow <tool>?", why = the item
    title, details = the verbatim prompt or the exact tool input, ``meta.source_label`` "lane"."""
    out: list[Question] = []
    for it, lane in pairs:
        prompt = getattr(lane, "pending", None)
        if prompt is None or not isinstance(it, dict) or it.get("state") in ("done", "dropped"):
            continue
        why = cards.trim(it.get("title") if isinstance(it.get("title"), str) else lane.item_id,
                         cards.WHY_MAX)[0]
        common = dict(id=lane_question_id(lane.item_id, prompt.id), source="laptop", item_class=None,
                      nonce=prompt.id, origin="lane", label=LANE_LABEL, why=why)
        if prompt.kind == "permission":
            allowable = lane_prompt_allowable(lane, prompt, deny_tools=deny_tools, mcp_tools=mcp_tools)
            options, body = _permission_view(allowable)
            try:
                shown = render_tool_call(prompt.tool, prompt.input if isinstance(prompt.input, dict) else {})
            except Exception:  # noqa: BLE001 - an unrenderable input stays on the desk
                log.warning("lane prompt on %s skipped: input does not render", lane.item_id)
                continue
            title = cards.trim(f"Allow {prompt.tool}?", cards.QUESTION_MAX)[0]
            out.append(Question(title=title, body=body, options=options,
                                artifact=Artifact("code", "", shown), voice_approvable=allowable,
                                kind="permission", details=shown, meta=_lane_meta(it, "permission"),
                                **common))
            continue
        q = lane_ask(prompt)
        if q is None:
            continue
        labels = [o["label"] for o in q["options"]]
        title, trimmed = cards.trim(q["question"], cards.QUESTION_MAX)
        out.append(Question(title=title, body=q["question"][:BODY_MAX] if trimmed else why,
                            options=[Option(lb, lb) for lb in labels], artifact=Artifact("none"),
                            voice_approvable=True, kind="ask", details=_lane_details(q),
                            meta=_lane_meta(it, "ask"), **common))
    return out
