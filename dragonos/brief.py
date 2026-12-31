"""The morning brief: a markdown digest of the store, written to <store>/briefs/{date}.md."""
from __future__ import annotations

import datetime as _dt
import re
from pathlib import Path

from dragonos import clock
from dragonos.cards import trim
from dragonos.desk.bridge_v1 import LAPTOP_SOURCE
from dragonos.lanes.records import ORCHESTRATOR_ID, LaneStore, _atomic_write
from dragonos.maillinks import is_mail_source
from dragonos.notices import is_notice
from dragonos.store.events import Event
from dragonos.store.items import Item
from dragonos.store.store import Store, _now, read_text_with_retry

SECTIONS = ("NEEDS YOU", "NOTICES", "DONE", "WATCHING", "LANES")   # v0.14.5: NEEDS YOU = decisions only
TOP_SECTION = "ON TOP: UNANSWERED"   # v0.18.0: only when a card is pinned; it comes first
TOP_KEY = "brief_top"                # extra the waker sets (dragonos.waker.proactive); one brief date shows it
TOP_BY = "dragonos"
_NOTE_HEADING = "From the orchestrator"
TITLE_CUT = 90      # the redacted copy's titles
LABEL_CUT = 24      # the redacted copy's recommended label
CARD_SOURCE = "brief"   # the Morning brief card (dragonos.brief_card): a brief never lists itself


def _parse_utc(stamp: str) -> _dt.datetime | None:
    """An aware UTC datetime from a stamp ending in Z, carrying an offset, or naive (UTC)."""
    text = str(stamp or "").strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        when = _dt.datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=_dt.timezone.utc)
    return when.astimezone(_dt.timezone.utc)


def _merge_mark(item: Item) -> dict:
    """What the merge-card rule (dragonos.merge_cards) recorded on the card, else {}."""
    mark = item.extra.get("merge_prs") if isinstance(item.extra, dict) else None
    return mark if isinstance(mark, dict) else {}


def _still_open(item: Item) -> str:
    """`` · still open: Web #1, Web #3`` on a merge card that lost some PRs, else ""."""
    labels = _merge_mark(item).get("open")
    return f" · still open: {', '.join(labels)}" if isinstance(labels, list) and labels else ""


def _needs_you(item: Item) -> str:
    line = f"- {item.id} · {item.project or '-'} · {item.title}"
    recommended = next((o for o in item.options if o.recommended), None)
    if recommended is not None:
        line += f" · recommended: {recommended.label}"
    return line + _still_open(item)


AUTO_DONE = "answered by dragonos at expiry (not you)"
AUTO_TOP = "will be answered at the next check if left"


MERGE_DONE = "closed by dragonos: its PRs are done (not you)"   # dragonos.merge_cards.BRIEF_CLOSED
MERGE_MOVED = "closed by dragonos: its PRs are done or on a newer card (not you)"   # merge_cards.BRIEF_MOVED


def _by_dragonos(item: Item) -> str:
    """v0.18.0: `` · answered by dragonos at expiry (not you)`` for an answer the waker gave; `` · closed by
    dragonos: its PRs are done (not you)`` for a merge card the merge-card rule closed; else ""."""
    answer = item.answer if isinstance(item.answer, dict) else {}
    if answer.get("by") == TOP_BY:
        return f" · {AUTO_DONE}"
    mark = _merge_mark(item)
    if item.state != "done" or mark.get("closed") != "prs-done":
        return ""
    moved = any("on newer card" in str(d) for d in mark.get("dropped") or [])
    return f" · {MERGE_MOVED if moved else MERGE_DONE}"


def _done(item: Item) -> str:
    option_id = (item.answer or {}).get("option_id") if isinstance(item.answer, dict) else None
    return f"- {item.id} · {item.title} · {option_id or item.state}{_by_dragonos(item)}"


def _cut(text: str, n: int) -> str:
    return trim(str(text or ""), n)[0]


def _redacted_needs_you(item: Item) -> str:
    line = f"- {item.id} · {item.project or '-'} · {_cut(item.title, TITLE_CUT)}"
    recommended = next((o for o in item.options if o.recommended), None)
    if recommended is not None:
        line += f" · recommended: {_cut(recommended.label, LABEL_CUT)}"
    return line + _still_open(item)


def _redacted_done(item: Item) -> str:
    option_id = (item.answer or {}).get("option_id") if isinstance(item.answer, dict) else None
    return f"- {item.id} · {_cut(item.title, TITLE_CUT)} · {option_id or item.state}{_by_dragonos(item)}"


def top_pinned(item: Item, date: str) -> bool:
    """A needs-owner decision the waker pinned for the brief of ``date``: pinned and not yet shown, or shown on
    that same date (a brief rewritten later that day keeps it on top); never on a later date's brief."""
    top = item.extra.get(TOP_KEY) if isinstance(item.extra, dict) else None
    if not isinstance(top, dict) or item.state != "needs-owner" or is_notice(item):
        return False
    if top.get("line_hash") and _line_hash(item) != top["line_hash"]:
        return False   # the queue line changed since the pin: never put a different ask on top
    shown = top.get("shown")
    return not shown or shown == date


def _line_hash(item: Item) -> str | None:
    from dragonos.adapters import decision_queue as dq   # lazy: the adapter imports config and the store
    return dq.line_hash(dq.current_line(item)) if item.source == dq.SOURCE else None


def _top_line(item: Item, redacted: bool) -> str:
    top = item.extra.get(TOP_KEY) or {}
    days = top.get("days")
    line = _redacted_needs_you(item) if redacted else _needs_you(item)
    line += f" · unanswered {days} d" if isinstance(days, int) else ""
    return line + (f" · {AUTO_TOP}" if top.get("auto") is True else "")


def render_brief(store: Store, lanes: LaneStore, date: str, *, note: str = "",
                 redacted: bool = False, now: _dt.datetime | None = None) -> str:
    """``date`` titles the brief; DONE covers the 24 h before render time (``now``, default the clock). Laptop questions
    (``source: laptop``) are live prompts, not work: they stay out of every section, and so do the Morning brief
    cards themselves (``source: brief``).

    ``redacted`` is the copy brief publishing pushes: items of private projects (``Project.private``)
    are left out (items with no project stay), titles are cut at 90 characters (whitespace collapsed),
    LANES carries item id and state only (no host, no pause reason) and there is no note section.

    NEEDS YOU lists the decisions; NOTICES the needs-owner items ``notices.is_notice`` calls notices (v0.14.5).
    v0.18.0: decisions the waker pinned (``top_pinned``) move from NEEDS YOU to a first section, ``TOP_SECTION``,
    which is there only when something is pinned."""
    # Hubs build Phase 7b: mail items (untrusted mail text) stay out of the brief; the mail brief is its own notice
    items = [i for i in store.list_items() if i.source not in (LAPTOP_SOURCE, CARD_SOURCE)
             and not is_mail_source(i.source)]
    hidden: set[str] = set()
    if redacted:
        private = {p.slug for p in store.list_projects() if p.private}
        hidden = {i.id for i in items if i.project and i.project in private}
        items = [i for i in items if i.id not in hidden]
    end = now or _dt.datetime.now(_dt.timezone.utc)
    start = end - _dt.timedelta(hours=24)

    def recent(item: Item) -> bool:
        when = _parse_utc(item.updated)
        return when is not None and start < when <= end

    top = [i for i in items if top_pinned(i, date)]
    on_top = {i.id for i in top}
    live = [lane for lane in lanes.list()
            if lane.state in ("running", "idle") and lane.item_id != ORCHESTRATOR_ID]
    if redacted:
        kept = {i.id for i in items}
        body = {
            "NEEDS YOU": [_redacted_needs_you(i) for i in items if i.state == "needs-owner" and not is_notice(i)
                          and i.id not in on_top],
            "NOTICES": [_redacted_needs_you(i) for i in items if is_notice(i)],
            "DONE": [_redacted_done(i) for i in items if i.state in ("done", "dropped") and recent(i)],
            "WATCHING": [f"- {i.id} · {i.state} · {_cut(i.title, TITLE_CUT)}" for i in items
                         if i.state in ("in-progress", "blocked")],
            # only lanes on an item the copy keeps: never a private, laptop or unknown item's id
            "LANES": [f"- {lane.item_id} · {lane.state}" for lane in live
                      if lane.item_id in kept],
        }
    else:
        body = {
            "NEEDS YOU": [_needs_you(i) for i in items if i.state == "needs-owner" and not is_notice(i)
                          and i.id not in on_top],
            "NOTICES": [_needs_you(i) for i in items if is_notice(i)],
            "DONE": [_done(i) for i in items if i.state in ("done", "dropped") and recent(i)],
            "WATCHING": [f"- {i.id} · {i.state} · {i.title}" for i in items
                         if i.state in ("in-progress", "blocked")],
            "LANES": [f"- {lane.item_id} · {lane.state} · host {lane.host}" for lane in live],
        }
    orch_lane = lanes.get(ORCHESTRATOR_ID)
    if orch_lane is not None and orch_lane.orch and orch_lane.orch.get("paused"):
        body["LANES"].append("- orchestrator paused" if redacted
                             else f"- orchestrator paused: {orch_lane.orch['paused']}")

    parts = [f"# Brief {date}\n"]
    if top:
        parts.append(f"## {TOP_SECTION}\n\n" + "\n".join(_top_line(i, redacted) for i in top) + "\n")
    for name in SECTIONS:
        lines = body[name] or ["- nothing"]
        parts.append(f"## {name}\n\n" + "\n".join(lines) + "\n")
    if note and not redacted:
        parts.append(f"## {_NOTE_HEADING}\n\n{note}\n")
    return "\n".join(parts)


def _briefs_dir(store: Store) -> Path:
    return store.root / "briefs"


_BRIEF_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def is_brief_date(text: str) -> bool:
    """A brief's name: a real calendar date written ``YYYY-MM-DD`` exactly. ``date.fromisoformat`` alone also takes
    ``2026-W53-1`` and ``20261223`` (3.11+), whose files would sort after every real brief."""
    if not _BRIEF_DATE_RE.fullmatch(text):
        return False
    try:
        _dt.date.fromisoformat(text)
    except ValueError:
        return False
    return True


def brief_paths(directory: Path) -> list[Path]:
    """The brief files in ``directory`` (named by a date), oldest first."""
    return sorted((p for p in directory.glob("*.md") if p.is_file() and is_brief_date(p.stem)), key=lambda p: p.name)


def write_brief(store: Store, lanes: LaneStore, date: str, *, note: str = "") -> Path:
    if not is_brief_date(date):  # the date names the file: refuse anything else
        raise ValueError(f"brief date must be YYYY-MM-DD: {date!r}")
    directory = _briefs_dir(store)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{date}.md"
    _atomic_write(target, render_brief(store, lanes, date, note=note))
    _mark_top_shown(store, date)
    bus = getattr(store, "bus", None)
    if bus is not None:
        try:
            bus.publish(Event(0, _now(), "brief", date))   # briefs stay files: in-memory only
        except Exception:  # noqa: BLE001 - a subscriber never fails the brief
            pass
    return target


def _mark_top_shown(store: Store, date: str) -> None:
    """v0.18.0: the pinned cards this brief put on top are shown, so only briefs of ``date`` show them (once). Only a
    brief for the local today marks them: a brief written for another date shows the pins and consumes nothing."""
    if date != clock.local_today():
        return
    for item in store.items_with_extra(TOP_KEY):
        top = item.extra.get(TOP_KEY)
        if item.source in (LAPTOP_SOURCE, CARD_SOURCE) or not top_pinned(item, date) or top.get("shown"):
            continue
        try:
            store.set_extra(item.id, {TOP_KEY: {**top, "shown": date}}, by=TOP_BY,
                            note=f"brief: on top of the {date} brief (once)")
        except KeyError:
            continue


def latest_brief(store: Store) -> tuple[str, str] | None:
    directory = _briefs_dir(store)
    if not directory.is_dir():
        return None
    paths = brief_paths(directory)
    if not paths:
        return None
    newest = paths[-1]
    return newest.stem, read_text_with_retry(newest)
