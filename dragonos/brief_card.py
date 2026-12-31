"""The "Morning brief" card (v0.14.1): the day's brief, delivered as one card at ``brief_hour``.

serve's store thread calls ``MorningCard.tick`` on every store tick (``SyncCycle.store_tick``). From
``brief_hour`` local time on, once a local day: when today's ``briefs/<date>.md`` does not exist yet, serve writes it
from the store (no model, as ``dragonos brief`` does), then files one card (source ``brief``, ids ``MB-<n>``,
``extra.brief_date``) whose body is the brief plus a "Dragon did (24 h)" section from the waker's ledger clone
(``waker.ledger_dir``, LEDGER.md lines stamped in the last 24 h) when that clone exists. Yesterday's live card is
closed first (``done``, by dragonos): there is never more than one. A brief rewritten later the same day (the CLI,
the orchestrator) refreshes today's card while it is still live; an answered card is never filed again that day.

The brief itself never lists a brief card (``render_brief`` skips source ``brief``), and the waker's precheck
ignores them, so the daily card wakes no triage.
"""
from __future__ import annotations

import datetime as _dt
import logging
import re
from pathlib import Path

from dragonos import clock
from dragonos.brief import CARD_SOURCE, SECTIONS, TOP_SECTION, _briefs_dir, _parse_utc, write_brief
from dragonos.lanes.records import LaneStore
from dragonos.store.items import Item, Option
from dragonos.store.store import Conflict, Store

SOURCE = CARD_SOURCE
PREFIX = "MB"
BY = "dragonos"
TV_LABEL = "BRIEF"
TITLE = "Morning brief"
DID_HEADING = "Dragon did (24 h)"
DID_MAX = 15            # ledger lines shown, newest last
BODY_MAX = 6000
LIVE = ("open", "needs-owner", "in-progress", "blocked")
SEEN = Option("seen", "Seen", recommended=True)
_STAMPED = re.compile(r"-\s+(\d{4}-\d{2}-\d{2}T\S+)\s")   # the waker's "- <iso> wake ..." lines
log = logging.getLogger("dragonos.brief_card")


def dragon_did(ledger_dir: Path | None, now: _dt.datetime, *, hours: int = 24, limit: int = DID_MAX) -> list[str] | None:
    """The ledger lines stamped in the ``hours`` before ``now`` (at most ``limit``, newest last); None when there is
    no ledger clone (no section at all)."""
    from dragonos.waker import ledger   # waker imports cards and the store; keep it lazy
    if not ledger.usable(ledger_dir):
        return None
    start = now - _dt.timedelta(hours=hours)
    out = []
    for line in ledger.tail(ledger_dir, 400):
        m = _STAMPED.match(line)
        when = _parse_utc(m.group(1)) if m else None
        if when is not None and start < when <= now:
            out.append(line.strip())
    return out[-limit:]


def _section_lines(text: str, name: str) -> list[str]:
    out, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip() == name
            continue
        if inside and line.startswith("- ") and line.strip() != "- nothing":
            out.append(line)
    return out


def card_text(brief: str, did: list[str] | None) -> tuple[str, str]:
    """(title, body) of the card for one brief's text and the Dragon-did lines (None = no ledger)."""
    counts = {name: len(_section_lines(brief, name)) for name in (TOP_SECTION, *SECTIONS)}
    need = f"{counts['NEEDS YOU'] + counts[TOP_SECTION]} need you" + (f" · {counts['NOTICES']} notices" if counts["NOTICES"] else "")
    summary = [need, f"{counts['DONE']} done in 24 h", f"{counts['WATCHING']} watching"]
    if did is not None:
        summary.append(f"Dragon did {len(did)}")
    sections = brief.split("\n## ", 1)
    rest = "## " + sections[1] if len(sections) == 2 else brief
    body = " · ".join(summary) + "\n\n" + rest.rstrip() + "\n"
    if did is not None:
        body += f"\n## {DID_HEADING}\n\n" + "\n".join(did or ["- nothing"]) + "\n"
    if len(body) > BODY_MAX:
        body = body[:BODY_MAX - 60].rstrip() + "\n\n- (cut: the full brief is on the desk, /api/brief)\n"
    return f"{TITLE} · {need}", body


def brief_cards(store: Store) -> list[Item]:
    return [it for it in store.items_with_extra("brief_date") if it.source == SOURCE]


def file_card(store: Store, date: str, title: str, body: str) -> Item | None:
    """Close earlier live brief cards, then file or refresh today's. None when today's was already answered."""
    today: Item | None = None
    for it in brief_cards(store):
        if it.extra.get("brief_date") == date:
            today = it
        elif it.state in LIVE:
            try:
                store.transition(it.id, "done", by=BY, note=f"replaced by the {date} brief", expect_state=it.state)
            except (Conflict, KeyError):
                pass
    if today is not None:
        if today.state not in LIVE:
            return None
        if (today.title, today.body) != (title, body):
            today.title, today.body = title, body
            store.save(today)
        return today
    item = Item(id=store.next_id(PREFIX), kind="flag", state="needs-owner", title=title, body=body,
                source=SOURCE, options=[SEEN], extra={"brief_date": date, "tv_label": TV_LABEL})
    store.save(item)
    return item


class MorningCard:
    """Files the day's card at ``brief_hour``. ``tick`` never raises."""

    def __init__(self, store: Store, cfg, *, now=None):
        self.store = store
        self.cfg = cfg
        self.now = now or clock.now          # aware local time (the process clock)
        self._done: tuple | None = None      # (date, brief mtime) last filed
        self._last_error: str | None = None  # logged once per distinct text

    def _brief_path(self, date: str) -> Path:
        return _briefs_dir(self.store) / f"{date}.md"

    def tick(self) -> None:
        try:
            local = self.now()
            if local.hour < self.cfg.brief_hour:
                return
            date = local.date().isoformat()
            path = self._brief_path(date)
            if not path.exists():
                write_brief(self.store, LaneStore(self.store), date)
            key = (date, path.stat().st_mtime_ns)
            if key == self._done:
                return
            ledger_dir = getattr(getattr(self.cfg, "waker", None), "ledger_dir", None)
            did = dragon_did(ledger_dir, local.astimezone(_dt.timezone.utc))
            title, body = card_text(path.read_text(encoding="utf-8"), did)
            file_card(self.store, date, title, body)
            self._done, self._last_error = key, None
        except Exception as e:  # noqa: BLE001 - the store thread must never stop for the card
            text = f"{type(e).__name__}: {e}"
            if text != self._last_error:   # the tick runs every few seconds: once per new failure
                log.warning("brief card failed: %s", text)
            self._last_error = text
