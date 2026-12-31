"""The orchestrator's complete capability surface: store tools served as an in-process MCP server.

Every tool reads or writes only through ``Store`` and ``LaneStore`` (plus the
decision-queue adapter and the brief writer). No tool sends mail, pushes, merges or
pays. Every store change is ledgered ``by: orchestrator`` and counted in ``Changes``.
A handler never raises: refusals and unexpected failures come back as text starting
``error: ``.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import re
from dataclasses import asdict, dataclass, fields
from typing import Any, Awaitable, Callable

from claude_agent_sdk import create_sdk_mcp_server, tool

from dragonos import clock
from dragonos import rubric as _rubric
from dragonos.adapters.decision_queue import _today, import_file, project_file_detail
from dragonos.brief import is_brief_date, write_brief
from dragonos.merge_cards import check_before_brief
from dragonos.cards import (DESC_MAX, LABEL_MAX, QUESTION_MAX, WHY_MAX, card_for, card_to_json,
                            fixed_labels, polish_card, same_label, stored_label_problem)
from dragonos.config import DEFAULT_SURFACE, Config, Surface, proactive_import_kw as _proactive_kw, queue_surface
from dragonos.desk.bridge_v1 import LAPTOP_SOURCE
from dragonos.release.model import SOURCE as RELEASE_SOURCE   # Hubs Phase 6: release cards are "no item" here
from dragonos.desk.server import item_json
from dragonos.maillinks import is_mail_source
from dragonos.lanes.records import LaneStore
from dragonos.placement import capability_phrase, effective_needs
from dragonos.store.items import KINDS, STATES, Item, ItemParseError, Option
from dragonos.store.projects import rebase
from dragonos.store.store import Store, read_text_with_retry

log = logging.getLogger("dragonos.orchestrator")

TOOL_NAMES = ("list_items", "get_item", "list_projects", "read_pickup", "import_queues",
              "file_item", "recommend", "transition", "done_check", "note", "render_brief",
              "set_card", "set_needs", "set_rubric")
SERVER_NAME = "dragonos"
MCP_TOOL_NAMES = tuple(f"mcp__{SERVER_NAME}__{n}" for n in TOOL_NAMES)  # what allowed_tools needs
SOURCE = "orchestrator"
BY = "orchestrator"
ID_PREFIX = "ORC"
SMALL_KINDS = frozenset({"task", "ask", "flag", "change"})
CLOSED = frozenset({"done", "dropped"})
PICKUP_MAX = 8000
_CUT = " …[cut]"
LEDGER_LINES = 10
CARD_BUDGET = 10        # set_card calls per tick (Plan 5c §5)
CARD_DETAILS_MAX = 2000  # list_items(rough=true) cuts each card's details here

Handler = Callable[[dict], Awaitable[dict]]


@dataclass
class Changes:
    """What a tick changed; the tick loop reads it afterwards."""
    filed: int = 0
    recommended: int = 0
    closed: int = 0
    moved: int = 0          # transitions other than → done
    done_checks: int = 0
    notes: int = 0
    imported: int = 0
    brief: bool = False
    cards: int = 0          # set_card rewrites; reported, but not activity (C10)
    needs: int = 0          # set_needs calls that stored a list
    rubrics: int = 0        # set_rubric calls that stored a rubric (v0.12.0 D3)

    def any(self) -> bool:
        """Whether the tick changed anything; card polish alone still counts as idle."""
        return any(bool(getattr(self, f.name)) for f in fields(self) if f.name != "cards")


class _Refuse(Exception):
    """A rule refused the call; the message becomes "error: <message>"."""


def _text(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}]}


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


def _str(args: dict, name: str, *, required: bool = True, default: str = "") -> str:
    value = args.get(name)
    if value is None:
        if required:
            raise _Refuse(f"missing argument: {name}")
        return default
    if not isinstance(value, str):
        raise _Refuse(f"{name} must be a string")
    return value


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")


def _key(text: str) -> str:
    return text.strip().casefold()


def _options(raw: Any) -> list[Option]:
    """Parse ``[{id?, label, recommended?}]``; ids default to the label's slug, made unique."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _Refuse("options must be a list")
    options: list[Option] = []
    used: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise _Refuse("each option must be an object with a label")
        label = entry.get("label")
        if not isinstance(label, str) or not label.strip():
            raise _Refuse("each option needs a non-empty label")
        given = entry.get("id")
        base = (given.strip() if isinstance(given, str) else "") or _slug(label) or "option"
        oid, n = base, 2
        while oid in used:
            oid = f"{base}-{n}"
            n += 1
        used.add(oid)
        options.append(Option(oid, label.strip(), entry.get("recommended") is True))
    return options


def _recommended(options: list[Option]) -> int:
    return sum(1 for o in options if o.recommended)


def _stamp(text: str, who: str = BY) -> str:
    return f"\n\n[{who} {_today()}] {text}"


def _local_today() -> str:
    return clock.local_today()   # the process clock's zone (config ``timezone``)


def _utc_now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _card_text(value: Any, name: str, limit: int) -> str:
    """A card field with whitespace collapsed, refused when over ``limit`` characters."""
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise _Refuse(f"{name} must be a string")
    text = " ".join(value.split())
    if len(text) > limit:
        raise _Refuse(f"{name} longer than {limit}")
    return text


def _card_options(raw: Any, item: Item) -> list[dict]:
    """``[{id, label, description?}]`` for ``set_card``: the item's own ids, each once, no
    ``recommended`` key, labels and descriptions within the card limits and gate-safe."""
    if not isinstance(raw, list) or not all(isinstance(o, dict) for o in raw):
        raise _Refuse("options must be a list of {id, label, description?}")
    ids = [o.get("id") for o in raw]
    item_ids = {o.id for o in item.options}
    if (not all(isinstance(i, str) for i in ids) or len(set(ids)) != len(ids)
            or set(ids) != item_ids):
        raise _Refuse("options must keep the item's option ids")
    if any("recommended" in o for o in raw):
        raise _Refuse("set_card never sets recommended; use recommend")
    fixed = fixed_labels(item)
    options = []
    for o in raw:
        entry = {"id": o["id"], "label": _card_text(o.get("label"), "label", LABEL_MAX)}
        if o["id"] in fixed and not same_label(entry["label"], fixed[o["id"]]):
            raise _Refuse(f"the label of {o['id']} is fixed")      # R26: what an answer means
        if o["id"] in fixed:
            entry["label"] = fixed[o["id"]]                         # stored as the parser spells it
        description = _card_text(o.get("description"), "description", DESC_MAX)
        if description:
            entry["description"] = description
        options.append(entry)
    reason = stored_label_problem(item, options)
    if reason:
        raise _Refuse(reason)
    return options


def build_handlers(store: Store, lanes: LaneStore, cfg: Config, changes: Changes, *,
                   local_today: Callable[[], str] = _local_today) -> dict[str, Handler]:
    """The tool handlers bound to these objects, keyed by ``TOOL_NAMES``.
    ``local_today`` names the default brief date (the local day, like the runner's due check)."""
    plain = plain_handlers(store, lanes, cfg, changes, local_today=local_today)
    return {name: _guard(name, plain[name]) for name in TOOL_NAMES}


def plain_handlers(store: Store, lanes: LaneStore, cfg: Config, changes: Changes, *,
                   local_today: Callable[[], str] = _local_today, by: str = BY, source: str = SOURCE,
                   id_prefix: str = ID_PREFIX, name: str | None = None) -> dict[str, Callable[[dict], str]]:
    """``build_handlers``' functions unguarded (each returns its text or raises ``_Refuse``). ``by`` (the
    ledger actor), ``source``, ``id_prefix`` and ``name`` (the word in ``filed by <name>`` and a note's stamp,
    default ``by``) are who ``file_item`` and ``note`` write as: the pinned Dragon session's ``file_task`` and
    ``note`` (v0.13.0 spec G8) use the same rules for the owner, named ``dragon``."""
    name = name or by

    def get(item_id: str) -> Item:
        try:
            item = store.get(item_id)
        except KeyError:
            raise _Refuse(f"no item {item_id}") from None
        except ItemParseError as e:
            raise _Refuse(f"unreadable item {item_id}: {e.reason}") from None
        if item.source in (LAPTOP_SOURCE, RELEASE_SOURCE):   # a laptop question (and a release) is the owner's alone
            raise _Refuse(f"no item {item_id}")
        if is_mail_source(item.source):   # Hubs build Phase 7b: untrusted mail text never reaches an agent
            raise _Refuse(f"no item {item_id}")
        return item

    def project_names() -> dict[str, str]:
        return {p.slug: p.name for p in store.list_projects()}

    def project_exists(slug: str):
        try:
            return store.get_project(slug)
        except KeyError:
            raise _Refuse(f"no project {slug}") from None

    # -- reads ----------------------------------------------------------
    def list_items(args: dict) -> str:
        state = _str(args, "state", required=False) or None
        kind = _str(args, "kind", required=False) or None
        project = _str(args, "project", required=False) or None
        rough = args.get("rough") is True
        items = [i for i in store.list_items(state=state, kind=kind, project=project)
                 if i.source not in (LAPTOP_SOURCE, RELEASE_SOURCE)
                 and not is_mail_source(i.source)]   # release is the owner's; mail text never reaches an agent
        rows = []
        if rough:
            names, now = project_names(), _utc_now()
        for i in items:
            row = {"id": i.id, "kind": i.kind, "state": i.state, "title": i.title,
                   "project": i.project, "major": i.major,
                   "options": [asdict(o) for o in i.options], "updated": i.updated}
            if rough:     # needs-owner items whose current card is probably hard to read
                found = polish_card(i, project_name=names.get(i.project or ""), now=now)
                if found is None:
                    continue      # a card the orchestrator or the owner wrote is never re-offered
                card = card_to_json(found)
                if len(card["details"]) > CARD_DETAILS_MAX:
                    card["details"] = card["details"][:CARD_DETAILS_MAX] + _CUT
                row["card"] = card
            rows.append(row)
        return _json(rows)

    def get_item(args: dict) -> str:
        item = get(_str(args, "id"))
        mentions = store.ledger_for(item.id, LEDGER_LINES)
        lane = lanes.get(item.id)
        lane_json = None if lane is None else {
            "state": lane.state, "pending": lane.pending.kind if lane.pending else None}
        return _json({"item": item_json(item), "ledger": mentions[-LEDGER_LINES:],
                      "lane": lane_json})

    def list_projects(args: dict) -> str:
        return _json([{"slug": p.slug, "name": p.name, "path": p.path, "pickup": p.pickup,
                       "host": p.host, "next": p.next} for p in store.list_projects()])

    def pickup_text(slug: str) -> str:
        project = project_exists(slug)
        if not project.pickup:
            raise _Refuse(f"no pickup doc for {slug}")
        path = rebase(project, project.pickup, cfg.host_role)
        if path is None:
            raise _Refuse(f"project has no path on {cfg.host_role}")
        try:
            return read_text_with_retry(path)
        except (OSError, UnicodeDecodeError) as e:
            raise _Refuse(f"unreadable: {e}") from None

    def free_id() -> str:
        """next_id, skipping any id that already has a row (never overwrite). The
        database decides: an item file with no row does not hold its id."""
        while True:
            item_id = store.next_id(id_prefix)
            try:
                store.get(item_id)
            except KeyError:
                return item_id

    def waits_for_owner(item: Item) -> bool:
        return item.source in ("decision-queue", LAPTOP_SOURCE) or (
            item.state == "needs-owner" and bool(item.options) and not item.answer)

    def read_pickup(args: dict) -> str:
        text = pickup_text(_str(args, "slug"))
        return text if len(text) <= PICKUP_MAX else text[:PICKUP_MAX] + _CUT

    # -- writes ---------------------------------------------------------
    def import_queues(args: dict) -> str:
        from dragonos.cli import find_queues, queue_base  # cli imports the runner: keep it lazy
        files = find_queues(store, cfg.host_role, surface=cfg.surface)
        new = updated = projected = 0
        failed: list[str] = []
        for path, slug in files:
            try:
                base = queue_base(store, slug, cfg.host_role)
                n, u = import_file(store, path, project=slug, base=base, surface=queue_surface(cfg),
                                   **_proactive_kw(cfg))
                new += n
                updated += u
                changes.imported += n + u
                projected += project_file_detail(store, path, base=base, project=slug).count
            except Exception as e:  # noqa: BLE001 - one bad file must not stop the run
                log.warning("orchestrator: import of %s failed: %s", path.as_posix(), e)
                failed.append(f"{path.as_posix()}: {e}")
        text = f"files: {len(files)} new: {new} updated: {updated} projected: {projected}"
        if failed:
            text += f" errors: {len(failed)} ({'; '.join(failed)})"
        return text

    def file_item(args: dict) -> str:
        kind = _str(args, "kind")
        if kind not in KINDS:
            raise _Refuse(f"unknown kind {kind!r}; one of {', '.join(sorted(KINDS))}")
        if kind == "done-check":
            raise _Refuse("use done_check to file a done-check")
        title = _str(args, "title").strip()
        if not title:
            raise _Refuse("title is empty")
        slug = _str(args, "project")
        project_exists(slug)
        body = _str(args, "body", required=False)
        pickup_line = _str(args, "pickup_line", required=False).strip()
        major = args.get("major") is True
        if major and not pickup_line:
            raise _Refuse("major needs an owner-written source")
        if major:
            try:
                found = pickup_line in pickup_text(slug)
            except _Refuse:
                found = False
            if not found:
                raise _Refuse(f"pickup_line not found in {slug}'s pickup doc")
        options = _options(args.get("options"))
        if _recommended(options) > 1:
            raise _Refuse("at most one option may be recommended")
        with store.write():
            for other in store.list_items(project=slug):
                # A pickup line is filed once, ever (a done or dropped one is not refiled);
                # a title only matches a live item.
                if pickup_line and _key(str(other.extra.get("pickup_line") or "")) \
                        == _key(pickup_line):
                    return _json({"id": other.id, "created": False})
                if other.state not in CLOSED and _key(other.title) == _key(title):
                    return _json({"id": other.id, "created": False})
            item = Item(id=free_id(), kind=kind,
                        state="needs-owner" if options else "open", title=title, body=body,
                        project=slug, source=source, major=major, options=options,
                        extra={"pickup_line": pickup_line} if pickup_line else {})
            store.save(item)
            store.ledger(item.id, by=by, note=f"filed by {name}")
        changes.filed += 1
        return _json({"id": item.id, "created": True})

    def _pick_existing(item: Item, raw) -> None:
        """Mark one of the item's own options recommended; never replace or add options."""
        ids = [o.id for o in item.options]
        refusal = f"this item already has options; pick one of: {', '.join(ids)}"
        if not isinstance(raw, list) or not raw:
            raise _Refuse(refusal)
        chosen: list[str] = []
        for entry in raw:
            oid = entry.get("id") if isinstance(entry, dict) else None
            oid = oid.strip() if isinstance(oid, str) else ""
            if oid not in ids:
                raise _Refuse(refusal)
            if entry.get("recommended") is True:
                chosen.append(oid)
        if len(chosen) != 1:
            raise _Refuse("exactly one option must be recommended")
        for o in item.options:
            o.recommended = o.id == chosen[0]

    def recommend(args: dict) -> str:
        item_id = _str(args, "id")
        note = _str(args, "note")
        with store.write():
            item = get(item_id)
            if item.state in CLOSED:
                raise _Refuse("item is closed")
            if item.kind == "done-check":
                raise _Refuse("done-check items keep their yes/no options")
            label = "re-recommended" if _recommended(item.options) else "recommended"
            if item.options:
                _pick_existing(item, args.get("options"))
            else:
                options = _options(args.get("options"))
                if not options or _recommended(options) != 1:
                    raise _Refuse("exactly one option must be recommended")
                item.options = options
            item.body += _stamp(note)
            store.save(item)
            if item.state == "open":
                item = store.transition(item.id, "needs-owner", by=BY, note=label)
            else:
                store.ledger(item.id, by=BY, note=label)
        changes.recommended += 1
        return _json(item_json(item))

    def transition(args: dict) -> str:
        item_id = _str(args, "id")
        to = _str(args, "to")
        note = _str(args, "note", required=False)
        if to not in STATES:
            raise _Refuse(f"unknown state {to!r}")
        if to == "dropped":
            raise _Refuse("the orchestrator never drops items")
        with store.write():
            item = get(item_id)
            if item.state in CLOSED:
                raise _Refuse("item is already closed")
            if waits_for_owner(item):
                raise _Refuse("item waits for the owner")
            if to == "done":
                if item.kind not in SMALL_KINDS or item.major:
                    raise _Refuse("only small items (task, ask, flag, change, not major) may "
                                  "be closed by the orchestrator; use done_check")
                left = _rubric.open_ids(_rubric.of_item(item))   # v0.12.0 D3: closes on its criteria
                if left:
                    raise _Refuse(f"rubric open ({', '.join(left)}): use done_check")
            if item.state in ("open", "needs-owner") and to not in ("in-progress", "blocked"):
                raise _Refuse("open or needs-owner items may only go to in-progress or blocked")
            if item.state in ("in-progress", "blocked") and to not in ("open", "done"):
                raise _Refuse("in-progress or blocked items may only go to open or done")
            item = store.transition(item.id, to, by=BY, note=note)
        if to == "done":
            changes.closed += 1
        else:
            changes.moved += 1
        return _json(item_json(item))

    def done_check(args: dict) -> str:
        target_id = _str(args, "id")
        note = _str(args, "note")
        with store.write():
            target = get(target_id)
            if target.kind == "done-check":
                raise _Refuse("a done-check cannot target a done-check")
            if target.state in CLOSED:
                raise _Refuse("item is closed")
            for other in store.list_items(kind="done-check"):
                if other.state not in CLOSED and other.extra.get("target") == target.id:
                    return _json({"id": other.id, "created": False})
            table = _rubric.table(_rubric.of_item(target))   # v0.12.0 D3: the rubric rides the note
            item = Item(id=free_id(), kind="done-check", state="needs-owner",
                        title=f"Done? {target.title}",
                        body=f"{note}\n\n{table}" if table else note, project=target.project,
                        source=SOURCE,
                        options=[Option("yes", "Yes, it is done", True),
                                 Option("no", "Not yet")],
                        extra={"target": target.id})
            store.save(item)
            store.ledger(item.id, by=BY, note=f"done-check filed for {target.id}")
        changes.done_checks += 1
        return _json({"id": item.id, "created": True})

    def note(args: dict) -> str:
        item_id = _str(args, "id")
        text = _str(args, "text").strip()
        if not text:
            raise _Refuse("text is empty")
        with store.write():
            item = get(item_id)
            item.body += _stamp(text, name)
            store.save(item)
            store.ledger(item.id, by=by, note="note" if name == by else f"note by {name}")
        changes.notes += 1
        return _json(item_json(item))

    def render_brief(args: dict) -> str:
        date = _str(args, "date", required=False).strip() or local_today()
        text = _str(args, "note", required=False)
        if is_brief_date(date):   # the merge-card rule first (a refused date writes nothing at all)
            check_before_brief(store, cfg)
        try:
            path = write_brief(store, lanes, date, note=text)
        except ValueError as e:
            raise _Refuse(f"invalid date {date!r}: {e}") from None
        changes.brief = True
        return f"brief written: {path.as_posix()}"

    def set_card(args: dict) -> str:
        """Rewrite a rough card (Plan 5c §5): extra.card only, never updated (B4)."""
        item_id = _str(args, "id")
        with store.write():               # read-modify-write under one write lock
            item = get(item_id)           # refuses laptop items as "no item"
            if item.state in CLOSED:
                raise _Refuse("item is closed")
            stored = item.extra.get("card") if isinstance(item.extra, dict) else None
            # A card with no by is the owner's, as card_for reads it.
            if isinstance(stored, dict) and stored.get("by", "owner") == "owner":
                raise _Refuse("the owner wrote this card")
            if changes.cards >= CARD_BUDGET:
                raise _Refuse("card budget for this tick")
            options = _card_options(args.get("options"), item)
            question = _card_text(_str(args, "question"), "question", QUESTION_MAX)
            if not question:
                raise _Refuse("empty question")
            why = _card_text(_str(args, "why", required=False), "why", WHY_MAX)
            now = _utc_now()
            extra = dict(item.extra) if isinstance(item.extra, dict) else {}
            extra["card"] = {"question": question, "why": why, "options": options,
                             "by": BY, "at": now.isoformat(timespec="seconds")}
            item.extra = extra
            store.save(item, touch=False)
            store.ledger(item.id, by=BY, note=f"card: {question}")
            names = project_names()
        changes.cards += 1
        return _json(card_to_json(card_for(item, project_name=names.get(item.project or ""),
                                           now=now)))

    def set_needs(args: dict) -> str:
        """Add capability words to an item's needs (Plan 5e): a union, never a removal."""
        item_id = _str(args, "id")
        words = args.get("needs")
        if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
            raise _Refuse("needs must be a list of strings")
        for w in words:
            if w not in cfg.surface.capability_words:
                raise _Refuse(f"unknown capability: {w}")
        note = _str(args, "note", required=False).strip()
        with store.write():
            item = get(item_id)
            if item.state in CLOSED:
                raise _Refuse("item is closed")
            stored = effective_needs(item, cfg.surface)
            union = sorted(set(stored) | set(words))
            if union == stored:
                # Nothing new: no write, so an item still on parsed words keeps no explicit key
                # (an explicit list would freeze its needs against later text, final review T8).
                return _json(item_json(item))
            item = store.set_extra(item.id, {"needs": union}, by=BY)
            if note:
                store.ledger(item.id, by=BY, note=f"needs: {note}")
        changes.needs += 1
        return _json(item_json(item))

    def set_rubric(args: dict) -> str:
        """Give an item its outcome rubric (v0.12.0 D3): once, before any lane, never on a closed item."""
        item_id = _str(args, "id")
        raw = args.get("criteria")
        if not isinstance(raw, list) or not raw or len(raw) > _rubric.MAX_CRITERIA \
                or not all(isinstance(c, str) for c in raw):
            raise _Refuse(f"criteria must be 1 to {_rubric.MAX_CRITERIA} texts")
        texts = [" ".join(c.split()) for c in raw]
        if not all(texts):
            raise _Refuse("a criterion is empty")
        if any(len(c) > _rubric.TEXT_MAX for c in texts):
            raise _Refuse(f"a criterion is longer than {_rubric.TEXT_MAX}")
        note = _str(args, "note", required=False).strip()
        with store.write():
            item = get(item_id)
            if item.state in CLOSED:
                raise _Refuse("item is closed")
            extra = item.extra if isinstance(item.extra, dict) else {}
            if extra.get("rubric"):
                raise _Refuse("the item already has a rubric")
            if lanes.get(item.id) is not None:
                raise _Refuse("the item has a lane; a rubric is set before its lane starts")
            criteria = [{"id": f"r{n}", "text": t, "met": None, "evidence": ""}
                        for n, t in enumerate(texts, 1)]
            item.extra = {**extra, "rubric": criteria}
            store.save(item, touch=False)      # not a decision change: the desk's nonce stays
            store.ledger(item.id, by=BY, note=f"rubric: {note}" if note else "rubric")
        changes.rubrics += 1
        return _json(item_json(item))

    plain = {"list_items": list_items, "get_item": get_item, "list_projects": list_projects,
             "read_pickup": read_pickup, "import_queues": import_queues,
             "file_item": file_item, "recommend": recommend, "transition": transition,
             "done_check": done_check, "note": note, "render_brief": render_brief,
             "set_card": set_card, "set_needs": set_needs, "set_rubric": set_rubric}
    return plain


def _guard(name: str, fn: Callable[[dict], str]) -> Handler:
    async def handler(args: dict) -> dict:
        try:
            return _text(fn(args if isinstance(args, dict) else {}))
        except _Refuse as e:
            return _text(f"error: {e}")
        except Exception as e:  # noqa: BLE001 - a handler never raises to the SDK
            log.exception("orchestrator tool %s failed", name)
            return _text(f"error: unexpected: {type(e).__name__}: {e}")
    handler.__name__ = name
    return handler


# -- MCP wiring ---------------------------------------------------------

_OPTION = {"type": "object",
           "properties": {"id": {"type": "string"}, "label": {"type": "string"},
                          "recommended": {"type": "boolean"}},
           "required": ["label"]}


def _schema(props: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required)}


_S = {"type": "string"}

DESCRIPTIONS = {
    "list_items": "List store items, optionally filtered by state, kind or project slug; rough=true lists only needs-owner items whose card is hard to read, each with its current card (details cut at 2000 characters).",
    "get_item": "Show one item with its last ledger lines and its lane state, if any.",
    "list_projects": "List the store's projects with slug, name, path, pickup doc, host and next step.",
    "read_pickup": "Read a project's pickup doc (cut at 8000 characters); errors when the project has none or it is unreadable.",
    "import_queues": "Import every project's decision-queue file into the store and project owner answers back to it.",
    "file_item": "File a new item (kind, title, project, body, optional options with at most one recommended); a same-title live item or any item with the same pickup_line (done and dropped included) in the project is returned instead, major requires a pickup_line found verbatim in the pickup doc, and done-checks go through done_check.",
    "recommend": "Recommend one option and append your note (an item without options gets the options you give, an item with options only gets one of its own option ids marked), moving an open item to needs-owner; refused for done, dropped and done-check items.",
    "transition": "Move an item that does not wait for the owner (not from a decision queue, not needs-owner with unanswered options): open or needs-owner to in-progress or blocked, in-progress or blocked to open, or to done only for task, ask, flag or change items that are not major; never to dropped and never out of done or dropped.",
    "done_check": "Ask the owner to confirm an item is finished by filing one done-check item (yes recommended) for it; an open done-check for the same item is returned instead, and closed items are refused.",
    "note": "Append a dated orchestrator note to an item's body.",
    "render_brief": "Write the morning brief for a date (default today, local time) with an optional note from you.",
    # The brief's text with ". Never" joined by ";" (every description is one sentence).
    "set_card": "Rewrite a rough card in plain words: question (<= 90), why (<= 140), options with the item's own ids and short labels (<= 24, no numbers or command words), optional descriptions (<= 100); never changes the recommendation or the item's updated stamp; at most 10 per tick; refused for laptop, closed and owner-written cards.",
    "set_needs": "",   # built from the surface by tool_descriptions (spec G3)
    "set_rubric": "Give an item its outcome rubric: 1 to 6 criteria (each <= 200 characters) that say when it is done, with a note on where they come from; refused when the item already has a rubric, has a lane or is closed, and an item with a rubric goes to done only when every criterion is met.",
}


def tool_descriptions(surface: Surface = DEFAULT_SURFACE) -> dict[str, str]:
    """DESCRIPTIONS with set_needs built from the one capability sentence (spec G3)."""
    out = dict(DESCRIPTIONS)
    out["set_needs"] = capability_phrase(surface)[:-1] + "; a note is required; unknown words and closed items are refused."
    return out


DESCRIPTIONS["set_needs"] = tool_descriptions()["set_needs"]   # the generic default; the server rebuilds it per surface

_CARD_OPTION = {"type": "object",
                "properties": {"id": {"type": "string"}, "label": {"type": "string"},
                               "description": {"type": "string"}},
                "required": ["id", "label"]}

SCHEMAS = {
    "list_items": _schema({"state": _S, "kind": _S, "project": _S,
                           "rough": {"type": "boolean"}}),
    "get_item": _schema({"id": _S}, ("id",)),
    "list_projects": _schema({}),
    "read_pickup": _schema({"slug": _S}, ("slug",)),
    "import_queues": _schema({}),
    "file_item": _schema({"kind": _S, "title": _S, "project": _S, "body": _S,
                          "options": {"type": "array", "items": _OPTION},
                          "major": {"type": "boolean"}, "pickup_line": _S},
                         ("kind", "title", "project", "body")),
    "recommend": _schema({"id": _S, "options": {"type": "array", "items": _OPTION},
                          "note": _S}, ("id", "options", "note")),
    "transition": _schema({"id": _S, "to": {"type": "string", "enum": sorted(STATES)},
                           "note": _S}, ("id", "to")),
    "done_check": _schema({"id": _S, "note": _S}, ("id", "note")),
    "note": _schema({"id": _S, "text": _S}, ("id", "text")),
    "render_brief": _schema({"date": _S, "note": _S}),
    "set_card": _schema({"id": _S, "question": _S, "why": _S,
                         "options": {"type": "array", "items": _CARD_OPTION}},
                        ("id", "question", "why", "options")),
    "set_needs": _schema({"id": _S, "needs": {"type": "array", "items": _S}, "note": _S},
                         ("id", "needs", "note")),
    "set_rubric": _schema({"id": _S, "criteria": {"type": "array", "items": _S}, "note": _S},
                          ("id", "criteria", "note")),
}


def make_mcp_server(store: Store, lanes: LaneStore, cfg: Config, *, changes: Changes,
                    local_today: Callable[[], str] = _local_today):
    """The in-process SDK MCP server ``dragonos`` serving ``TOOL_NAMES`` over these objects."""
    handlers = build_handlers(store, lanes, cfg, changes, local_today=local_today)
    descriptions = tool_descriptions(cfg.surface)
    tools = [tool(name, descriptions[name], SCHEMAS[name])(handlers[name])
             for name in TOOL_NAMES]
    return create_sdk_mcp_server(SERVER_NAME, "1.0.0", tools)
