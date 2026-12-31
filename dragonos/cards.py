"""One readable card per store item (Plan 5c).

A ``Card`` is what the desk, the phone and the TV put on the face of an item: a short ``question``, one
line of ``why``, the item's options with short labels, and ``meta`` for the header. ``details`` holds the
raw material (the source line, notes, re-import history, the exact tool input) and never reaches the face,
except for laptop permission / relay cards, whose exact tool input is the face (``face_details``).

``card_for`` is the single source. A stored card (``item.extra["card"]``, written by the orchestrator's
``set_card`` or by the owner editing the item file) wins when it is valid; otherwise the deterministic
parser card for the item's source is used, with ``rough`` set when that card is probably hard to read.

Rules every card keeps: the answer is the option id, so a card never adds, drops or reorders options and
never changes ``recommended`` (options come from ``item.options`` in item order, recommended first, stable).
A stored card only replaces the question, the why, and the option labels / descriptions; the well-known
ids (``FIXED_LABEL_IDS``: yes, no, hold, ...) keep the parser's label (R26). Stored cards are ignored on
laptop items: the permission face is always the parser's, verbatim.

Nothing here names an adapter: an adapter item's source label is its ``extra.tv_label`` (title-cased)
when that is a short upper-case word, else its ``source``. Pure: no I/O and no clock reads.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import re
import unicodedata
from dataclasses import dataclass

from dragonos import images as _images
from dragonos import maillinks as _maillinks
from dragonos import mailview as _mailview
from dragonos import rubric as _rubric
from dragonos.store.items import Item, Option

QUESTION_MAX = 90
WHY_MAX = 140
LABEL_MAX = 24
DESC_MAX = 100
MAX_FACE_OPTIONS = 4
ELLIPSIS = "…"

SOURCE_LABELS = {"decision-queue": "decision queue", "laptop": "Claude Code on the laptop", "tv": "TV",
                 "orchestrator": "orchestrator", "lane": "lane", "gmail-queue": "Gmail question",
                 "mail-brief": "mail brief",
                 # Hubs build Phase 8: dragonos.roles sources (named here without importing them: cards stays pure)
                 "roles-opportunities": "Opportunities", "roles-monday": "Monday card", "roles-notice": "roles"}
COMMAND_WORDS = frozenset("later next help details deny allow done undo yes no".split())
NUMBER_WORDS = frozenset((
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty "
    "first second third fourth fifth sixth seventh eighth ninth tenth").split())
ROUGH_MARKERS = ("nonce", "msgid", "re-posted", "status 20")

BY_VALUES = ("parser", "orchestrator", "owner")
STORED_BY = ("orchestrator", "owner")

# Copied from dragonos.voice.queue (cards must not import voice).
TV_LABEL_RE = re.compile(r"[A-Z][A-Z0-9 ]{0,15}")
# Local copies of the bridge / draft names (importing them would pull the server into a pure module).
LAPTOP_SOURCE = "laptop"
TEXT_OPTION = "_text"
TEXT_LABEL = "Reply"
PERMISSION_KINDS = frozenset({"permission", "relay"})
# R26: the well-known option ids whose label says what the answer means; a stored card (set_card or an
# owner file edit) may describe them but never relabel them.
FIXED_LABEL_IDS = frozenset({"yes", "no", "hold", "allow", "deny", "start", "cancel", TEXT_OPTION})
DRAFT_SOURCE = "tv"
QUEUE_SOURCE = "decision-queue"
ORCHESTRATOR_SOURCE = "orchestrator"
# Hubs Phase 6: dragonos.release.model.SOURCE / TEXT_OPTIONS, named here without importing them (cards stays pure)
RELEASE_SOURCE = "release"
RELEASE_TEXT_OPTIONS = ("changes",)
# Hubs build Phase 8: dragonos.roles.CARD_SOURCES (reserved; filed by dragonos.roles only), named without importing
PAYLOAD_SOURCES = frozenset({RELEASE_SOURCE, "roles-opportunities", "roles-monday"})
# Hubs build Phase 7b (config mail): dragonos.adapters.gmail_queue.SOURCE and dragonos.mail_brief.SOURCE, named here
# without importing them (cards stays pure)
GMAIL_SOURCE = "gmail-queue"
MAIL_BRIEF_SOURCE = "mail-brief"
GMAIL_READ_ONLY = "answer by email reply"   # gmail_queue.READ_ONLY_NOTE

DRAFT_QUESTION = "Start this task?"
DONE_CHECK_WHY = "the orchestrator thinks this is finished"
QUEUE_LABELS = {"yes": "Approve", "no": "Reject", "hold": "Hold"}
RESOLVED_WORDS_RE = re.compile(r"^\**\s*(RESOLVED|DONE|APPROVED|EXECUTED)\b")
SEGMENT_SEP = " · "
STAMP_LINE_RE = re.compile(r"^\[(re-import|re-opened|orchestrator) \d{4}-\d{2}-\d{2}\]")
ORCH_STAMP_RE = re.compile(r"\[orchestrator \d{4}-\d{2}-\d{2}\] *([^\n]*)")
_WORD_RE = re.compile(r"[a-z]+")
_TRIM_TAIL = " ,;:·-—"


@dataclass(frozen=True)
class CardOption:
    id: str
    label: str
    description: str = ""
    recommended: bool = False


@dataclass(frozen=True)
class Card:
    question: str
    why: str
    options: tuple[CardOption, ...]
    meta: dict
    details: str
    face_details: bool
    rough: bool
    by: str          # "parser" | "orchestrator" | "owner"
    text_options: tuple = ()  # Hubs Phase 6: option ids that need the answer box (a release card's Ask for changes)
    card_only: bool = False   # Hearth S1: card_only(item); the desk and the phone confirm on the option tap
    rubric: dict | None = None   # v0.12.0 D3: rubric.summary of extra.rubric (the one card-contract addition)
    images: tuple = ()           # v0.16.0: images.view(item), drafts first; [] on the wire when none
    # Hubs build Phase 7b: maillinks.safe_links(extra.links) (Gmail links only, at most four; on the wire only when
    # there is one); read_only (a gmail-nightly question: answered by email until a card path exists); mail_brief
    # (mailview.brief_view of a mail-brief notice). None of the three ever reaches the TV or a push.
    links: tuple = ()
    read_only: bool = False
    mail_brief: dict | None = None


# -- text helpers --------------------------------------------------------------------------------

def _collapse(text: object) -> str:
    return " ".join(text.split()) if isinstance(text, str) else ""


def trim(text: str, n: int) -> tuple[str, bool]:
    """``text`` with whitespace collapsed, cut to at most ``n`` characters (the ``…`` counts).

    The cut falls on the last space that leaves room for the marker, unless that space sits in the first
    half (a path or URL with one early space): then the text is cut hard. Returns (text, was_trimmed)."""
    text = _collapse(text)
    if len(text) <= n:
        return text, False
    room = max(n - 1, 0)
    space = text.rfind(" ", 0, room + 1)
    cut = text[:space].rstrip(_TRIM_TAIL) if space >= n // 2 else ""
    if not cut:
        cut = text[:room]
    return cut + ELLIPSIS, True


def _parse_stamp(stamp: object) -> _dt.datetime | None:
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    text = stamp.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        when = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=_dt.timezone.utc)


def age_text(stamp: str, now: _dt.datetime) -> str:
    """"now" under 2 minutes, then "12 m", "3 h", "2 d"; "" when ``stamp`` does not parse."""
    when = _parse_stamp(stamp)
    if when is None:
        return ""
    if now.tzinfo is None:
        now = now.replace(tzinfo=_dt.timezone.utc)
    seconds = (now - when).total_seconds()
    if seconds < 120:
        return "now"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} m"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} h"
    return f"{hours // 24} d"


def check_labels(labels: list[str]) -> str | None:
    """Why these option labels cannot go on a card's face, or None. Labels are spoken words on the TV, so
    they must be distinct, short, free of numbers (numbers pick chips) and free of command words."""
    seen: set[str] = set()
    for raw in labels:
        if not isinstance(raw, str):
            return "label is not text"
        label = _collapse(raw)
        if not label:
            return "empty label"
        if len(label) > LABEL_MAX:
            return f"label over {LABEL_MAX} characters: {label[:40]}"
        key = label.casefold()
        if key in seen:
            return f"duplicate label: {label}"
        seen.add(key)
        words = set(_WORD_RE.findall(label.lower()))
        if any(ch.isdigit() for ch in label) or words & NUMBER_WORDS:
            return f"label has a number: {label}"
        if words & COMMAND_WORDS:
            return f"label uses a command word: {label}"
    return None


def _first_line(body: object) -> str:
    """The first non-empty body line that is not a ``[re-import|re-opened|orchestrator date]`` stamp."""
    if not isinstance(body, str):
        return ""
    for line in body.split("\n"):
        line = line.strip()
        if line and not STAMP_LINE_RE.match(line):
            return line
    return ""


# -- options -------------------------------------------------------------------------------------

def _ordered(options: list[Option]) -> list[Option]:
    valid = [o for o in options or [] if isinstance(o, Option)]
    return sorted(valid, key=lambda o: not o.recommended)   # stable: item order otherwise


def _parser_options(item: Item, labels: dict | None = None,
                    descriptions: dict | None = None) -> tuple[CardOption, ...]:
    out = []
    for o in _ordered(item.options):
        label = (labels or {}).get(o.id)
        if label is None:
            label = TEXT_LABEL if o.id == TEXT_OPTION else o.label
        label = trim(label, LABEL_MAX)[0] or o.id
        desc = trim((descriptions or {}).get(o.id, ""), DESC_MAX)[0]
        out.append(CardOption(o.id, label, desc, bool(o.recommended)))
    return tuple(out)


# -- meta ----------------------------------------------------------------------------------------

def _tv_label(item: Item) -> str | None:
    label = item.extra.get("tv_label") if isinstance(item.extra, dict) else None
    return label if isinstance(label, str) and TV_LABEL_RE.fullmatch(label) else None


def _is_adapter(item: Item) -> bool:
    return item.source not in SOURCE_LABELS and _tv_label(item) is not None


HUB_SOURCE = "hub"   # Hubs build Phase 9: dragonos.hubcards.SOURCE, named here without importing it (cards stays pure)
_HUB_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")


def _source_label(item: Item) -> str:
    if _is_adapter(item):
        return _tv_label(item).title()
    source = item.source if isinstance(item.source, str) else ""
    if source == HUB_SOURCE:   # Hubs build Phase 9: tagged with the hub that filed it (wording N9, proposed)
        block = item.extra.get("hub") if isinstance(item.extra, dict) else None
        slug = block.get("hub") if isinstance(block, dict) else None
        return f"hub {slug}" if isinstance(slug, str) and _HUB_SLUG_RE.fullmatch(slug) else "hub"
    return SOURCE_LABELS.get(source, source)


def _session(item: Item) -> dict:
    session = item.extra.get("session") if isinstance(item.extra, dict) else None
    return session if isinstance(session, dict) else {}


def _meta(item: Item, project_name: str | None, now: _dt.datetime) -> dict:
    project = project_name or item.project or ""
    if item.source == LAPTOP_SOURCE and isinstance(_session(item).get("label"), str):
        project = _session(item)["label"]
    updated = item.updated if isinstance(item.updated, str) else ""
    created = item.created if isinstance(item.created, str) else ""
    meta = {"project": project if isinstance(project, str) else "", "kind": item.kind,
            "source_label": _source_label(item),
            "age": age_text(updated if item.state == "needs-owner" else created, now),
            "major": bool(item.major), "updated": updated, "created": created,
            "series": _tv_label(item) is not None}
    if isinstance(item.klass, str) and item.klass:
        meta["class"] = item.klass
    extra = item.extra if isinstance(item.extra, dict) else {}
    for key in ("pending", "unfinished"):   # an adapter follow-up in flight / one that failed (Plan 5a)
        value = extra.get(key)
        if isinstance(value, str) and value:
            meta[key] = value
    return meta


# -- parser cards by source ----------------------------------------------------------------------
# Each returns (question, why, options, details, face_details, rough).

def _laptop(item: Item):
    extra = item.extra if isinstance(item.extra, dict) else {}
    body = item.body if isinstance(item.body, str) else ""
    label = _session(item).get("label")
    label = label if isinstance(label, str) and label.strip() else ""
    cwd = extra.get("cwd")
    folder = re.split(r"[\\/]", cwd.rstrip("\\/"))[-1] if isinstance(cwd, str) and cwd.strip() else ""
    host = _session(item).get("host")
    host = host if isinstance(host, str) and host.strip() else ""
    options = _parser_options(item)
    kind = extra.get("laptop_kind")
    if isinstance(kind, str) and kind in PERMISSION_KINDS:   # an odd value (a list) is not hashable
        tool = extra.get("tool_name")
        tool = trim(tool, 30)[0] if isinstance(tool, str) and tool.strip() else "this tool"
        where = trim(label or folder, 40)[0]
        question = f"Allow {tool} in {where}?" if where else f"Allow {tool}?"
        why = trim(SEGMENT_SEP.join(p for p in (folder, host) if p), WHY_MAX)[0]
        return question, why, options, body, True, False
    question, cut = trim(body or item.title, QUESTION_MAX)
    return question, trim(label, WHY_MAX)[0], options, body, False, cut


def _draft(item: Item):
    """A TV draft: its title as the why, plus ``recipe: <name>`` when a recipe seeded it (v0.12.0 D7)."""
    extra = item.extra if isinstance(item.extra, dict) else {}
    recipe = extra.get("recipe_name") or extra.get("recipe")
    why = item.title
    if isinstance(recipe, str) and recipe.strip():
        why = f"{why}{SEGMENT_SEP}recipe: {_collapse(recipe)}"
    return (DRAFT_QUESTION, trim(why, WHY_MAX)[0], _parser_options(item), item.body or "",
            False, False)


def _done_check(item: Item):
    return (trim(item.title, QUESTION_MAX)[0], DONE_CHECK_WHY, _parser_options(item), item.body or "",
            False, False)


def _notes(item: Item) -> list:
    """``extra.notes`` when it is a list (an owner edit can write any YAML value there), else []."""
    notes = item.extra.get("notes") if isinstance(item.extra, dict) else None
    return notes if isinstance(notes, list) else []


def _queue_details(item: Item) -> str:
    details = item.body or ""
    missing = [n for n in _notes(item) if isinstance(n, str) and n not in details]
    if missing:
        details += "\n\nnotes:\n" + "\n".join(f"- {n}" for n in missing)
    return details


def _queue_open(item: Item):
    extra = item.extra if isinstance(item.extra, dict) else {}
    title = _collapse(item.title)
    question, _ = trim(title, QUESTION_MAX)
    deadline = []
    if _collapse(extra.get("by")):
        deadline.append(f"by {_collapse(extra['by'])}")
    if _collapse(extra.get("if_silent")):
        deadline.append(f"if silent: {_collapse(extra['if_silent'])}")
    why = trim(SEGMENT_SEP.join(deadline), WHY_MAX)[0]
    proposed = _collapse(extra.get("proposed"))
    options = _parser_options(item, labels=QUEUE_LABELS, descriptions={"yes": proposed} if proposed else None)
    lowered = title.lower()
    rough = len(title) > QUESTION_MAX or any(m in lowered for m in ROUGH_MARKERS) or not proposed
    return question, why, options, _queue_details(item), False, rough


def _queue_resolved(item: Item):
    segments = _collapse(item.title).split(SEGMENT_SEP)
    rest_pool = segments[1:] + [_collapse(n) for n in _notes(item) if isinstance(n, str)]
    start = next((i for i, seg in enumerate(rest_pool) if RESOLVED_WORDS_RE.match(seg)), None)
    rest = SEGMENT_SEP.join(rest_pool[start:] if start is not None else rest_pool)
    rest = _collapse(rest.replace("**", ""))
    rest = re.sub(r"^resolved\b[\s:]*", "", rest, flags=re.IGNORECASE)
    why = trim(f"resolved{SEGMENT_SEP}{rest}" if rest else "resolved", WHY_MAX)[0]
    return (trim(segments[0], QUESTION_MAX)[0], why, _parser_options(item), _queue_details(item),
            False, False)


def _gmail(item: Item):
    """A gmail-nightly question (read-only, gmail_queue R3/R7/R8): the item text as the question, ``by``, ``if silent``
    and how to answer as the why; the proposed action's sender or day count as its option's description."""
    extra = item.extra if isinstance(item.extra, dict) else {}
    if item.state != "needs-owner":
        answer = item.answer if isinstance(item.answer, dict) else {}
        said = _collapse(answer.get("text")) or _collapse(answer.get("option_id"))
        why = trim(f"resolved{SEGMENT_SEP}{said}" if said else "resolved", WHY_MAX)[0]
        return trim(item.title, QUESTION_MAX)[0], why, _parser_options(item), _queue_details(item), False, False
    parts = []
    for key, word in (("by", "by "), ("if_silent", "if silent: ")):
        if _collapse(extra.get(key)):
            parts.append(f"{word}{_collapse(extra[key])}")
    nonce = _collapse(extra.get("nonce"))
    parts.append(f"{GMAIL_READ_ONLY}, nonce {nonce}" if nonce else GMAIL_READ_ONLY)
    proposed = _collapse(extra.get("proposed"))
    descriptions = {}
    if proposed.startswith("always archive "):
        descriptions["always-archive"] = proposed
    elif proposed.startswith("remind "):
        days = proposed[len("remind "):].removesuffix("d")
        descriptions["remind"] = f"in {days} days" if days.isdigit() else proposed
    for o in item.options or []:
        if isinstance(o, Option) and o.recommended:
            descriptions[o.id] = f"proposed: {descriptions.get(o.id, proposed)}" if proposed else ""
    question, cut = trim(item.title, QUESTION_MAX)
    return (question, trim(SEGMENT_SEP.join(parts), WHY_MAX)[0], _parser_options(item, descriptions=descriptions),
            _queue_details(item), False, cut)


def _mail_brief_card(item: Item):
    """A mail-brief notice: its title, the counts line, Seen, the plain-text brief under Details."""
    view = _mailview.brief_view((item.extra if isinstance(item.extra, dict) else {}).get("mail_brief"))
    why = _mailview.brief_why(view) if view else ""
    return (trim(item.title, QUESTION_MAX)[0], trim(why, WHY_MAX)[0], _parser_options(item), item.body or "",
            False, False)


def _orchestrator(item: Item):
    title = _collapse(item.title)
    m = ORCH_STAMP_RE.search(item.body or "")
    why = trim(m.group(1) if m and m.group(1).strip() else _first_line(item.body), WHY_MAX)[0]
    return (trim(title, QUESTION_MAX)[0], why, _parser_options(item), item.body or "", False,
            len(title) > QUESTION_MAX)


def _generic(item: Item):
    question, q_cut = trim(item.title, QUESTION_MAX)
    why, w_cut = trim(_first_line(item.body), WHY_MAX)
    options = _parser_options(item)
    rough = q_cut or w_cut or (_is_adapter(item) and not options)
    return question, why, options, item.body or "", False, rough


def _release(item: Item):
    """A release card (Hubs Phase 6): the builder's question and why; its body is the face (as a laptop permission's
    exact input is), so ``details`` stays empty and the text is not shown twice."""
    extra = item.extra if isinstance(item.extra, dict) else {}
    block = extra.get("release") if isinstance(extra.get("release"), dict) else {}
    follow = extra.get("release_followup") if isinstance(extra.get("release_followup"), dict) else {}
    why = _collapse(block.get("why") or follow.get("why") or "")
    watch = extra.get("release_watch") if isinstance(extra.get("release_watch"), dict) else {}
    errors = watch.get("errors")
    if item.state == "in-progress" and isinstance(errors, int) and not isinstance(errors, bool) and errors > 0:
        why = f"{errors} read error{'s' if errors != 1 else ''} in a row{SEGMENT_SEP}{why}"   # design section 4
    return (trim(item.title, QUESTION_MAX)[0], trim(why, WHY_MAX)[0], _parser_options(item), "", True, False)


def _parser_card(item: Item):
    extra = item.extra if isinstance(item.extra, dict) else {}
    if item.source == RELEASE_SOURCE:
        return _release(item)
    if item.source == LAPTOP_SOURCE:
        return _laptop(item)
    if item.source == DRAFT_SOURCE and extra.get("draft") is True:
        return _draft(item)
    if item.kind == "done-check":
        return _done_check(item)
    if item.source == QUEUE_SOURCE:
        return _queue_open(item) if item.state == "needs-owner" else _queue_resolved(item)
    if item.source == ORCHESTRATOR_SOURCE:
        return _orchestrator(item)
    if item.source == GMAIL_SOURCE:
        return _gmail(item)
    if item.source == MAIL_BRIEF_SOURCE:
        return _mail_brief_card(item)
    return _generic(item)          # adapter items (valid extra.tv_label) and every other source


# -- stored cards --------------------------------------------------------------------------------

def fixed_labels(item: Item) -> dict[str, str]:
    """R26: ``{option id: the parser card's label}`` for the item's options whose id is well known
    (``FIXED_LABEL_IDS``); a stored card keeps these labels."""
    return {o.id: o.label for o in _parser_card(item)[2] if o.id in FIXED_LABEL_IDS}


def same_label(a: object, b: object) -> bool:
    """Equal after whitespace collapse, ignoring case."""
    return isinstance(a, str) and isinstance(b, str) and _collapse(a).casefold() == _collapse(b).casefold()


def stored_label_problem(item: Item, options: list[dict]) -> str | None:
    """Why a stored card's ``[{id, label}]`` cannot go on the face, or None. A fixed id (R26) whose label
    is the parser's own is not re-checked (a generic "Yes" is a command word but is the item's own chip);
    every other label goes through ``check_labels``; and the labels the card will show (fixed ids keep
    the parser's) must stay distinct, as written and as shown."""
    fixed = fixed_labels(item)
    to_check, shown = [], []
    for o in options:
        oid, label = o.get("id"), o.get("label")
        if oid in fixed and same_label(label, fixed[oid]):
            shown.append(fixed[oid])
            continue
        to_check.append(label)
        shown.append(fixed.get(oid, label))
    reason = check_labels(to_check)
    if reason:
        return reason
    for labels in ([o.get("label") for o in options], shown):   # as written, and as shown
        seen: set[str] = set()
        for label in labels:
            key = _collapse(label).casefold()
            if key in seen:
                return f"duplicate label: {_collapse(label)}"
            seen.add(key)
    return None


def stored_card_problem(item: Item) -> str | None:
    """None when ``extra.card`` is absent or valid; otherwise why it is ignored."""
    extra = item.extra if isinstance(item.extra, dict) else {}
    if "card" not in extra:
        return None
    card = extra["card"]
    if item.source == LAPTOP_SOURCE:
        return "stored cards are ignored on laptop items"
    if item.source == RELEASE_SOURCE:   # Hubs Phase 6: the digest binds the builder's text
        return "stored cards are ignored on release items"
    if not isinstance(card, dict):
        return "card is not a mapping"
    if not isinstance(card.get("question"), str):
        return "card question is not text"
    question = _collapse(card.get("question"))
    if not question:
        return "card question is empty"
    if len(question) > QUESTION_MAX:
        return f"card question over {QUESTION_MAX} characters"
    why = card.get("why", "")
    if why is not None and not isinstance(why, str):
        return "card why is not text"
    if len(_collapse(why)) > WHY_MAX:
        return f"card why over {WHY_MAX} characters"
    by = card.get("by", "owner")
    if by not in STORED_BY:
        return f"card by must be one of {', '.join(STORED_BY)}"
    options = card.get("options")
    if not isinstance(options, list) or not all(isinstance(o, dict) for o in options):
        return "card options must be a list of {id, label}"
    ids = [o.get("id") for o in options]
    if not all(isinstance(i, str) and i for i in ids):
        return "card option ids must be text"   # an owner YAML edit can write a list or mapping here
    item_ids = [o.id for o in item.options or [] if isinstance(o, Option)]
    if len(ids) != len(set(map(str, ids))) or set(ids) != set(item_ids):
        return f"card option ids {sorted(map(str, ids))} differ from the item's {sorted(item_ids)}"
    reason = stored_label_problem(item, options)
    if reason:
        return reason
    for o in options:
        desc = o.get("description", "")
        if desc is not None and not isinstance(desc, str):
            return f"description of {o['id']} is not text"
        if len(_collapse(desc)) > DESC_MAX:
            return f"description of {o['id']} over {DESC_MAX} characters"
    return None


def card_for(item: Item, *, project_name: str | None, now: _dt.datetime) -> Card:
    """The card for ``item``: its valid stored card, else the parser card for its source."""
    question, why, options, details, face_details, rough = _parser_card(item)
    by = "parser"
    if item.source in (LAPTOP_SOURCE, RELEASE_SOURCE):
        pass                                  # P6: the permission face is always the parser's (and a release card's)
    elif "card" in (item.extra if isinstance(item.extra, dict) else {}):
        if stored_card_problem(item) is None:
            card = item.extra["card"]
            fixed = {o.id: o.label for o in options if o.id in FIXED_LABEL_IDS}
            labels = {o["id"]: fixed.get(o["id"], o["label"]) for o in card["options"]}   # R26
            descriptions = {o["id"]: o.get("description") or "" for o in card["options"]}
            question, why = _collapse(card["question"]), _collapse(card.get("why"))
            options = _parser_options(item, labels=labels, descriptions=descriptions)
            by, rough = card.get("by", "owner"), False
        else:
            rough = True
    if item.source != LAPTOP_SOURCE and len(options) > MAX_FACE_OPTIONS:
        rough = True
    extra = item.extra if isinstance(item.extra, dict) else {}
    # the sections only while the notice is live: a closed one keeps its title, counts and Details text, so old
    # briefs do not grow every /api/items answer
    brief = (_mailview.brief_view(extra.get("mail_brief"))
             if item.source == MAIL_BRIEF_SOURCE and item.state == "needs-owner" else None)
    return Card(question=question, why=why, options=options, meta=_meta(item, project_name, now),
                details=details, face_details=face_details, rough=rough, by=by, text_options=_text_options(item),
                card_only=card_only(item),
                rubric=_rubric.summary(extra.get("rubric")),
                images=tuple(_images.view(item)), links=tuple(_maillinks.safe_links(extra.get("links"))),
                read_only=item.source == GMAIL_SOURCE, mail_brief=brief)


def _text_options(item: Item) -> tuple:
    """Hubs Phase 6: the option ids of a release card that need text (Ask for changes); () on every other card."""
    if item.source != RELEASE_SOURCE:
        return ()
    ids = {o.id for o in item.options or [] if isinstance(o, Option)}
    return tuple(i for i in RELEASE_TEXT_OPTIONS if i in ids)


def polish_card(item: Item, *, project_name: str | None, now: _dt.datetime) -> Card | None:
    """The card a polish pass may rewrite (list_items(rough=true)): a needs-owner, non-laptop item whose
    parser card is rough; a card the orchestrator or the owner wrote is never re-offered."""
    if item.source == LAPTOP_SOURCE or item.state != "needs-owner":
        return None
    card = card_for(item, project_name=project_name, now=now)
    return card if card.rough and card.by == "parser" else None


def card_to_json(card: Card) -> dict:
    """The card on the wire; ``text_options`` (Hubs Phase 6) only when the card has one, so every other card reads
    exactly as before."""
    out = _card_json(card)
    if card.text_options:
        out["text_options"] = list(card.text_options)
    return out


def _card_json(card: Card) -> dict:
    options = []
    for o in card.options:
        entry = {"id": o.id, "label": o.label}
        if o.description:
            entry["description"] = o.description
        entry["recommended"] = o.recommended
        options.append(entry)
    return {"question": card.question, "why": card.why, "options": options, "meta": dict(card.meta),
            "details": card.details, "face_details": card.face_details, "rough": card.rough, "by": card.by,
            "card_only": bool(card.card_only), "rubric": _rubric_json(card.rubric),
            "images": [dict(i) for i in card.images], **_mail_json(card)}


def _mail_json(card: Card) -> dict:
    """Hubs build Phase 7b keys, each only when set (an older card reads exactly as before)."""
    out: dict = {}
    if card.links:
        out["links"] = [dict(link) for link in card.links]
    if card.read_only:
        out["read_only"] = True
    if card.mail_brief is not None:
        out["mail_brief"] = card.mail_brief
    return out


def _rubric_json(block: dict | None) -> dict | None:
    """A copy of the card's rubric block (the item's own lists are never handed out)."""
    if not isinstance(block, dict):
        return None
    return {"met": block["met"], "total": block["total"], "lines": [dict(c) for c in block["lines"]]}


# -- the card-only floor (Plan 5a) -----------------------------------------------------------------
# One predicate for the voice gate (``voice.gate`` / ``voice.queue`` import it from here) and the desk's
# confirmation floor (``desk.answers``). Cards import nothing from ``voice``.

# The only classes that may be approved by voice. Everything else, including unknown, misspelled or
# obfuscated classes, is card-only.
VOICE_OK: frozenset[str] = frozenset({"code", "pr", "design", "mockup", "docs", "discussion"})
PAYLOAD_MAX = 400

_DASHES = re.compile(r"-+")


def _dropped(category: str) -> bool:
    """Punctuation (P*) and invisible format characters (Cf) are removed."""
    return category.startswith("P") or category == "Cf"


def _canonical_class(item_class: str) -> str:
    """Canonical class slug: lowercase; Cf chars dropped; any run of Unicode dashes (Pd), connectors such
    as ``_`` (Pc) or whitespace becomes one ``-``; other punctuation dropped; leading/trailing ``-``
    stripped."""
    out = []
    for ch in item_class.lower():
        cat = unicodedata.category(ch)
        if cat in ("Pd", "Pc") or ch.isspace():
            out.append("-")
        elif not _dropped(cat):
            out.append(ch)
    return _DASHES.sub("-", "".join(out)).strip("-")


def voice_class_ok(klass: object) -> bool:
    """True only when ``klass`` is a str whose canonical slug is in VOICE_OK (fails closed)."""
    return isinstance(klass, str) and _canonical_class(klass) in VOICE_OK


def card_only_fields(kind: str, klass: str | None, major: bool) -> bool:
    """A gated item (kind ``approval``, or ``major``, or any class) whose class is not on VOICE_OK."""
    gated = kind == "approval" or bool(major) or klass is not None
    return gated and not voice_class_ok(klass)


def _is_draft(item: Item) -> bool:
    """``voice.drafts.is_draft`` without importing voice: a TV draft is ``source: tv`` + ``extra.draft is
    True``."""
    extra = item.extra if isinstance(item.extra, dict) else {}
    return item.source == DRAFT_SOURCE and extra.get("draft") is True


def card_only(item: Item) -> bool:
    """True when the item may be answered only on the desk or the phone, through the confirm step. Laptop
    items and TV drafts never are (they have their own rules)."""
    if item.source == LAPTOP_SOURCE or _is_draft(item):
        return False
    klass = item.klass if isinstance(item.klass, str) else None
    return card_only_fields(item.kind, klass, bool(item.major))


def _first_paragraph(body: object) -> str:
    """The body's text up to the first blank line, stamp lines (as ``_first_line``) skipped, collapsed."""
    if not isinstance(body, str):
        return ""
    lines: list[str] = []
    for line in body.split("\n"):
        line = line.strip()
        if not line:
            if lines:
                break
            continue
        if STAMP_LINE_RE.match(line):
            continue
        lines.append(line)
    return _collapse(" ".join(lines))


def payload_text(item: Item, option_id: str) -> str:
    """``<option label>: <action>``, what the answer executes, at most PAYLOAD_MAX characters. The action is
    ``extra.payloads[<option id>]`` on a release card (Hubs Phase 6) or a role card (Hubs build Phase 8), else ``extra.proposed`` (whitespace collapsed)
    when non-empty, else the body's first paragraph, else the title. A label another option of the item shares
    reads ``<label> (<option id>)``. Pure: the same item and option give the same text."""
    options = [o for o in item.options or [] if isinstance(o, Option)]
    label = next((_collapse(o.label) for o in options if o.id == option_id), "") \
        or _collapse(option_id) or str(option_id)
    if any(o.id != option_id and _collapse(o.label) == label for o in options):
        label = f"{label} ({option_id})"
    extra = item.extra if isinstance(item.extra, dict) else {}
    # release cards and the role cards only (Hubs Phase 6 and 8: reserved sources DragonOS alone files)
    own = _option_payload(extra, option_id) if item.source in PAYLOAD_SOURCES else ""
    action = own or _collapse(extra.get("proposed")) or _first_paragraph(item.body) or _collapse(item.title)
    return trim(f"{label}: {action}", PAYLOAD_MAX)[0]


def _option_payload(extra: dict, option_id: str) -> str:
    """Hubs Phase 6: ``extra.payloads[<option id>]`` when it is text: that option's own action."""
    table = extra.get("payloads")
    value = table.get(option_id) if isinstance(table, dict) else None
    return _collapse(value) if isinstance(value, str) else ""


def confirm_text(item: Item, option_id: str, *, now: _dt.datetime) -> str:
    """What the confirm digest binds: the card's question and why, then ``payload_text``, one per line.
    The card's meta is left out (it moves with the clock), so the same item and option give the same
    text; a change to the question, the why, an option label or the action changes it."""
    card = card_for(item, project_name=None, now=now)
    return "\n".join([card.question, card.why, payload_text(item, option_id)])


def payload_digest(text: str) -> str:
    """The confirm digest the desk sends back: SHA-256 hex of ``confirm_text`` (UTF-8)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
