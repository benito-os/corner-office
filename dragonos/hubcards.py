"""A hub's own cards (Hubs build Phase 9, offload design §1.2, §2.1, §2.2; config ``hubs.cards``, off by default).

Pure: the request's rules, the class table, the item it becomes and the rows ``GET /api/hub/cards`` returns. No I/O
but what a caller passes in (a store, a config); ``dragonos.desk.hub_routes`` serves them to a ``hub`` device.

A card is filed only for one of the hub's own projects (``hubs.map.<hub>.projects``, read at request time). The
caller's text is untrusted (``maillinks.UNTRUSTED_SOURCES``): control, format (bidi, zero-width), private-use,
surrogate and separator characters are dropped (``roles.filing.plain`` rules; newlines are kept in ``body`` only);
a length over the limit, a secret or an absolute path is refused naming the field (never cut or rewritten: a cut
changes a decision). Nothing is parsed from the text. The item carries ``extra = {"hub": {hub, device, key,
asked_class, raised}}`` and nothing else from the caller: never ``major``, ``release``, ``github``, ``payloads``,
``proposed``, ``alert``, ``card``, ``images`` or ``links``.

Classes (design §2.2): none or a voice class is a plain ``ask``; ``other`` is a card-only ``ask``; a held class is an
``approval`` that always holds; ``release`` is refused (a release card comes from ``dragonos release card``); any
other word is refused. The queue import's word table (``config.queue_surface``) also runs over question, why and
body: a held-class word raises the card to that class, a release word raises a lower class to ``other``; a class is
never lowered. No class has an effect: the source is ``hub`` (``desk.answers`` records the answer and nothing else).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import re
import unicodedata
from dataclasses import dataclass

from dragonos.cards import QUESTION_MAX, VOICE_OK, WHY_MAX, voice_class_ok
from dragonos.store.items import Item, Option
from dragonos.waker.cards import redact, redact_paths

SOURCE = "hub"
PREFIX = "HUB"
BODY_MAX = 2000                 # characters of the caller's body
REQUEST_MAX = 8 * 1024          # bytes of the request body (413 past it)
CALLS_PER_MINUTE = 60           # per token, a memory window (429)
LABEL_MAX = 24
DESC_MAX = 100
OPTIONS_MIN, OPTIONS_MAX = 2, 4
OPEN_ROWS = 10                  # GET: at most this many open and answered rows
ANSWERED_DAYS = 7
KEY_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
OPTION_ID_RE = re.compile(r"[a-z][a-z0-9-]{0,23}")
HUB_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")    # devices.HUB_SLUG_RE
LIVE = ("open", "needs-owner", "in-progress", "blocked")
PLAIN_CLASSES = tuple(sorted(VOICE_OK))            # code, design, discussion, docs, mockup, pr
OTHER = "other"
HELD_CLASSES = ("listing", "pricing", "money", "customer", "customer-text", "legal", "identity", "config")
RELEASE = "release"
ACCEPTED = (*PLAIN_CLASSES, OTHER, *HELD_CLASSES)
KEYS = frozenset({"question", "why", "body", "class", "options", "recommended", "project", "key"})
OPTION_KEYS = frozenset({"id", "label", "description"})
WITHDRAWN_NOTE = "withdrawn by the hub"


class CardRefused(Exception):
    """A refused card: the HTTP status and the JSON body (``error`` names the field and the fix)."""

    def __init__(self, status: int, body: dict):
        super().__init__(body.get("error", ""))
        self.status = status
        self.body = body


def by(hub: str) -> str:
    """The ledger actor of a hub's own writes (filed, withdrawn)."""
    return f"adapter:hub-{hub}"


ID_SEP = "."   # a hub slug and a key never hold one, so HUB-<hub>.<key> names one hub's one key (audit fix 5)


def item_id(hub: str, key: str) -> str:
    """``HUB-<hub>.<key>``: hub ``demo`` with key ``site-x`` and hub ``demo-site`` with key ``x`` differ."""
    return f"{PREFIX}-{hub}{ID_SEP}{key}"


def hub_of_item(item: Item) -> str | None:
    """The hub a hub card was filed by (``extra.hub.hub``), or None for any other item."""
    if item.source != SOURCE or not isinstance(item.extra, dict):
        return None
    block = item.extra.get("hub")
    hub = block.get("hub") if isinstance(block, dict) else None
    return hub if isinstance(hub, str) and HUB_RE.fullmatch(hub) else None


def held(item: Item) -> bool:
    """A held class (or kind approval): the hub learns the card was answered, never how."""
    return item.kind == "approval" or (isinstance(item.klass, str) and item.klass in HELD_CLASSES)


# -- text ------------------------------------------------------------------------------------------------------------
def plain(text: str, *, newlines: bool = False) -> str:
    """Untrusted text as plain text: control, format (bidi, zero-width), private-use, surrogate, unassigned and line or
    paragraph separator characters dropped; tabs become a space; newlines kept only when ``newlines`` (at most two
    in a row, trailing spaces trimmed); never cut."""
    out = []
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch == "\n":
            out.append("\n" if newlines else " ")
        elif ch == "\t":
            out.append(" ")
        elif unicodedata.category(ch) not in ("Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp"):
            out.append(ch)
    text = "".join(out)
    if not newlines:
        return " ".join(text.split())
    lines = [" ".join(line.split()) for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip("\n")


def _field(raw: dict, name: str, limit: int, *, required: bool = True, newlines: bool = False) -> str:
    val = raw.get(name)
    if val is None and not required:
        return ""
    if not isinstance(val, str):
        raise CardRefused(400, {"error": f"{name} must be text", "field": name})
    text = plain(val, newlines=newlines)
    if required and not text:
        raise CardRefused(400, {"error": f"{name} is empty (fix: write it)", "field": name})
    if len(text) > limit:
        raise CardRefused(400, {"error": f"{name} is {len(text)} characters; the limit is {limit} (fix: shorten it, "
                                         "nothing is cut for you)", "field": name, "limit": limit})
    if redact(text) != text:
        raise CardRefused(400, {"error": f"{name} holds what looks like a secret (fix: take it out)", "field": name})
    if redact_paths(text) != text:
        raise CardRefused(400, {"error": f"{name} holds an absolute path (fix: name the file relative to the repo)",
                                "field": name})
    return text


# -- classes ---------------------------------------------------------------------------------------------------------
def asked_class(raw: object) -> str | None:
    """The class the hub sent, checked: None or one of ``ACCEPTED``; ``release`` and anything else is refused."""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise CardRefused(400, {"error": "class must be text", "field": "class"})
    if raw == RELEASE:
        raise CardRefused(400, {"error": "class release is refused: a release card comes from `dragonos release "
                                         "card`, run by the owner", "field": "class"})
    if raw not in ACCEPTED:
        raise CardRefused(400, {"error": f"class must be one of {', '.join(ACCEPTED)} (or left out)",
                                "field": "class"})
    return raw


def word_class(surface, *texts: str) -> str | None:
    """The strictest class the word table finds in ``texts`` (``decision_queue.card_class``'s rule, every row of
    ``surface.card_classes`` read, not only the first match): the first held-class row that matches, else ``other``
    when a release row (or any other class the table names) matches, else None."""
    haystack = "\n".join(texts).lower()
    found = [name for name, words in surface.card_classes if any(w in haystack for w in words)]
    for name in found:
        if name in HELD_CLASSES:
            return name
    for name in found:
        if not voice_class_ok(name):
            return OTHER   # release words (and an owner's own class): card-only, no effect
    return None


def _rank(klass: str | None) -> int:
    if klass in HELD_CLASSES:
        return 2
    if klass == OTHER:
        return 1
    return 0


def final_class(asked: str | None, words: str | None) -> str | None:
    """``asked`` raised to ``words`` when that is stricter; never lowered."""
    return words if _rank(words) > _rank(asked) else asked


def kind_of(klass: str | None) -> str:
    return "approval" if klass in HELD_CLASSES else "ask"


# -- a request -------------------------------------------------------------------------------------------------------
@dataclass
class Card:
    hub: str
    device: str
    key: str
    project: str
    question: str
    why: str
    body: str
    options: list[tuple[str, str, str]]   # (id, label, description)
    recommended: str | None
    asked: str | None
    klass: str | None

    @property
    def id(self) -> str:
        return item_id(self.hub, self.key)


def default_key(question: str, option_ids: list[str], today: _dt.date) -> str:
    """The tool's default: ``<UTC date>-<6 hex of sha256(question + option ids)>``."""
    digest = hashlib.sha256((question + "".join(option_ids)).encode("utf-8")).hexdigest()[:6]
    return f"{today.isoformat()}-{digest}"


def check(raw: object, hub: str, device: str, projects: tuple[str, ...], surface) -> Card:
    """The card a hub's request asks for, or ``CardRefused``. ``projects`` are the hub's own (``hubs.map``)."""
    if not isinstance(raw, dict):
        raise CardRefused(400, {"error": "body must be a JSON object"})
    unknown = sorted(str(k) for k in raw if k not in KEYS)
    if unknown:
        raise CardRefused(400, {"error": f"unknown field(s) {', '.join(unknown)}: a card takes only "
                                         f"{', '.join(sorted(KEYS))}", "field": unknown[0]})
    question = _field(raw, "question", QUESTION_MAX)
    why = _field(raw, "why", WHY_MAX)
    body = _field(raw, "body", BODY_MAX, required=False, newlines=True)
    opts = raw.get("options")
    if not isinstance(opts, list) or not OPTIONS_MIN <= len(opts) <= OPTIONS_MAX:
        raise CardRefused(400, {"error": f"options must be a list of {OPTIONS_MIN} to {OPTIONS_MAX}",
                                "field": "options"})
    options: list[tuple[str, str, str]] = []
    for n, o in enumerate(opts):
        where = f"options[{n}]"
        if not isinstance(o, dict) or set(o) - OPTION_KEYS:
            raise CardRefused(400, {"error": f"{where} must be {{id, label[, description]}}", "field": where})
        oid = o.get("id")
        if not isinstance(oid, str) or not OPTION_ID_RE.fullmatch(oid):
            raise CardRefused(400, {"error": f"{where}.id must match {OPTION_ID_RE.pattern}", "field": f"{where}.id"})
        if oid in (x[0] for x in options):
            raise CardRefused(400, {"error": f"{where}.id {oid} is listed twice", "field": f"{where}.id"})
        label = _field(o, "label", LABEL_MAX)
        desc = _field(o, "description", DESC_MAX, required=False)
        options.append((oid, label, desc))
    rec = raw.get("recommended")
    if rec is not None and (not isinstance(rec, str) or rec not in (x[0] for x in options)):
        raise CardRefused(400, {"error": "recommended must be one option id (or left out)", "field": "recommended"})
    project = raw.get("project")
    if project is None and len(projects) == 1:
        project = projects[0]
    if not isinstance(project, str) or not project:
        raise CardRefused(400, {"error": f"project is required: one of {', '.join(projects)}", "field": "project"})
    if project not in projects:
        raise CardRefused(403, {"error": f"project {plain(project)[:64]} is not this hub's (fix: one of "
                                         f"{', '.join(projects)})", "field": "project"})
    key = raw.get("key")
    if key is None:
        key = default_key(question, [o[0] for o in options], _dt.datetime.now(_dt.timezone.utc).date())
    if not isinstance(key, str) or not KEY_RE.fullmatch(key):
        raise CardRefused(400, {"error": f"key must match {KEY_RE.pattern}", "field": "key"})
    asked = asked_class(raw.get("class"))
    # audit fix 6: option labels and descriptions reach the card's face and body too, so the word table reads them
    klass = final_class(asked, word_class(surface, question, why, body, *(t for o in options for t in o[1:] if t)))
    return Card(hub=hub, device=device, key=key, project=project, question=question, why=why, body=body,
                options=options, recommended=rec, asked=asked, klass=klass)


def to_item(card: Card) -> Item:
    """The store item: source ``hub``, ``needs-owner``, title the question, body the why then the body (and each
    option's description, when given, as a plain line), and ``extra.hub`` only."""
    parts = [card.why]
    if card.body:
        parts.append(card.body)
    described = [f"{label}: {desc}" for _id, label, desc in card.options if desc]
    if described:
        parts.append("\n".join(described))
    return Item(id=card.id, kind=kind_of(card.klass), state="needs-owner", title=card.question,
                body="\n\n".join(parts), project=card.project, source=SOURCE, klass=card.klass,
                options=[Option(oid, label, recommended=oid == card.recommended) for oid, label, _ in card.options],
                extra={"hub": {"hub": card.hub, "device": card.device, "key": card.key, "asked_class": card.asked,
                               "raised": card.klass != card.asked}})


# -- counts and rows -------------------------------------------------------------------------------------------------
def _when(stamp: object) -> _dt.datetime | None:
    if not isinstance(stamp, str):
        return None
    try:
        return _dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return None


def own_cards(items: list[Item], hub: str) -> list[Item]:
    return [it for it in items if hub_of_item(it) == hub]


def filed_counts(mine: list[Item], now: _dt.datetime, tz) -> tuple[int, int, int]:
    """(filed in the rolling hour, filed on the local day of ``now`` in ``tz``, live) from the store, withdrawn cards
    included, so a serve restart resets nothing."""
    hour_ago = now - _dt.timedelta(hours=1)
    local = now.astimezone(tz) if tz is not None else now.astimezone()
    hour = day = live = 0
    for it in mine:
        made = _when(it.created)
        if made is not None and made > hour_ago:
            hour += 1
        if made is not None and (made.astimezone(tz) if tz is not None else made.astimezone()).date() == local.date():
            day += 1
        if it.state in LIVE:
            live += 1
    return hour, day, live


def retry_after(mine: list[Item], now: _dt.datetime, tz, per_hour: int, per_day: int) -> int | None:
    """Seconds until one more card may be filed, or None while under both caps."""
    hour, day, _ = filed_counts(mine, now, tz)
    waits = []
    if day >= per_day:
        local = now.astimezone(tz) if tz is not None else now.astimezone()
        midnight = (local + _dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        waits.append(int((midnight - local).total_seconds()) + 1)
    if hour >= per_hour:
        made = sorted(m for m in (_when(it.created) for it in mine)
                      if m is not None and m > now - _dt.timedelta(hours=1))
        oldest = made[-per_hour] if len(made) >= per_hour else made[0]
        waits.append(max(1, int((oldest + _dt.timedelta(hours=1) - now).total_seconds()) + 1))
    return max(waits) if waits else None


def rows(items: list[Item], hub: str, projects: tuple[str, ...], now: _dt.datetime) -> dict:
    """``GET /api/hub/cards``: this hub's own open cards and those answered in the last 7 days (at most 10 each,
    newest first), and per source the count of other needs-owner cards on its projects. Never a body, an answer's
    text or another source's text; a held class's option is null."""
    mine = own_cards(items, hub)
    live = sorted((it for it in mine if it.state in LIVE), key=lambda it: (it.created, it.id), reverse=True)
    week_ago = now - _dt.timedelta(days=ANSWERED_DAYS)
    answered = sorted((it for it in mine if it.state == "done" and isinstance(it.answer, dict)
                       and (_when(it.updated) or week_ago) > week_ago),
                      key=lambda it: (it.updated, it.id), reverse=True)
    open_rows = []
    for it in live[:OPEN_ROWS]:
        made = _when(it.created)
        open_rows.append({"id": it.id, "class": it.klass, "title": it.title,
                          "age_days": max(0, (now - made).days) if made else 0,
                          "key": (it.extra.get("hub") or {}).get("key")})
    answered_rows = []
    for it in answered[:OPEN_ROWS]:
        option = it.answer.get("option_id")
        answered_rows.append({"id": it.id, "class": it.klass, "answered_at": it.updated,
                              "option": None if held(it) or not isinstance(option, str) else option})
    other: dict[str, int] = {}
    mine_ids = {it.id for it in mine}
    for it in items:
        if it.state == "needs-owner" and it.project in projects and it.id not in mine_ids:
            src = it.source if isinstance(it.source, str) and it.source else "none"
            other[src] = other.get(src, 0) + 1
    return {"open": open_rows, "answered": answered_rows, "other_open": dict(sorted(other.items()))}
