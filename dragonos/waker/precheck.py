"""The no-model pass: what changed since the cursor, read from ``store.db`` opened read-only.

A change is: an owner ledger row (``by = 'owner'``) after the cursor's ``ledger_seq``; an item written after the
cursor's ``event_seq`` (events table) that is new (its first event is after the cursor) (not the waker's own cards), a live
routine failure card (``box-routine``, ``routine_key`` ending ``:failed``) or a GitHub PR item; the ledger clone's
HEAD moved; a ``wake after: <ISO>`` line in ``jobs/*.md`` that has passed (once per note and time); the wake flag.

At most ``MAX_CHANGES`` changes go to one triage (v0.14.3): the scan pages in seq order and its ``ledger_seq`` /
``event_seq`` stop just before the first change that did not fit, so the rest is the next wake's page. A
``wake after`` line that did not fit is not marked fired.
"""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from dragonos.waker import SOURCE
from dragonos.waker.cards import clip
from dragonos.waker.state import iso, parse_iso

QUEUE_SOURCE = "decision-queue"   # dragonos.adapters.decision_queue.SOURCE
BRIEF_SOURCE = "brief"   # dragonos.brief.CARD_SOURCE (not imported: the waker stays slim)
# Hubs build Phase 7b: dragonos.maillinks.MAIL_SOURCES (untrusted mail text: never in a triage prompt); Hubs build
# Phase 8: the role sources too (dragonos.maillinks.UNTRUSTED_SOURCES: role text, and an answer is no news)
MAIL_SOURCES = frozenset({"gmail-queue", "mail-brief", "roles-opportunities", "roles-monday", "roles-notice"})
# Hubs build Phase 9: a hub's own card (dragonos.hubcards.SOURCE): hub text, never in a triage prompt. Only the
# proactive hub events read it (``scan(..., hub_cards=True)``), so ``card-answered`` still reaches the hub.
HUB_SOURCE = "hub"
UNTRUSTED = MAIL_SOURCES | {HUB_SOURCE}   # never in a triage prompt or NOW.md's text

MAX_CHANGES = 40
WAKE_AFTER_RE = re.compile(r"(?im)^\s*[-*]?\s*wake after:\s*(\S+)\s*$")
LIVE = ("open", "needs-owner", "in-progress", "blocked")


@dataclass
class Scan:
    ledger_seq: int = 0
    event_seq: int = 0
    ledger_head: str = ""
    changes: list[dict] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    wake_after_fired: list[str] = field(default_factory=list)
    ledger_max: int = 0    # the heads now; ledger_seq / event_seq stop short of them when a page is full
    event_max: int = 0
    more: bool = False     # changes left for the next page

    @property
    def full(self) -> bool:
        return len(self.changes) >= MAX_CHANGES

    def add(self, reason: str, change: dict) -> bool:
        """Add one change; False (nothing added, ``more`` set) when the page is full."""
        if self.full:
            self.more = True
            return False
        if reason not in self.reasons:
            self.reasons.append(reason)
        self.changes.append({"why": reason, **change})
        return True


def connect_ro(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def git_head(repo: Path | None) -> str:
    if repo is None or not (Path(repo) / ".git").exists():
        return ""
    try:
        p = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                           timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def heads(db: Path) -> tuple[int, int]:
    """(max ledger seq, max event seq) now."""
    with closing(connect_ro(db)) as conn:
        lseq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM ledger").fetchone()[0]
        eseq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
    return int(lseq), int(eseq)


def _extra(row: sqlite3.Row) -> dict:
    try:
        val = json.loads(row["extra"] or "{}")
    except (TypeError, ValueError):
        return {}
    return val if isinstance(val, dict) else {}


def _item_change(row: sqlite3.Row) -> dict:
    return {"item": row["id"], "source": row["source"] or "", "state": row["state"],
            "title": clip(row["title"], 200), "project": row["project"] or ""}


def scan(db: Path, cursor: dict, *, ledger_dir: Path | None, now: datetime, hub_cards: bool = False) -> Scan:
    """The page of changes after ``cursor``. A hub card (source ``hub``) is skipped unless ``hub_cards`` (only the
    proactive hub events pass it): the waker's triage never reads one."""
    s = Scan()
    skip = MAIL_SOURCES if hub_cards else MAIL_SOURCES | {HUB_SOURCE}
    last_seq, last_eseq = int(cursor.get("ledger_seq", 0)), int(cursor.get("event_seq", 0))
    head = git_head(ledger_dir)   # first: one change at most, so it always fits the page
    s.ledger_head = head
    if head and cursor.get("ledger_head") and head != cursor.get("ledger_head"):
        s.add("ledger", {"head": head[:12]})
    with closing(connect_ro(db)) as conn:
        s.ledger_max = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM ledger").fetchone()[0])
        s.event_max = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
        s.ledger_seq, s.event_seq = s.ledger_max, s.event_max
        for r in conn.execute("SELECT l.seq, l.key, l.to_state, l.note, i.title, i.source FROM ledger l "
                              "LEFT JOIN items i ON i.id = l.key WHERE l.seq > ? AND l.seq <= ? "
                              "AND l.by = 'owner' ORDER BY l.seq", (last_seq, s.ledger_max)).fetchall():
            if r["source"] == BRIEF_SOURCE or r["source"] in skip:   # "Seen" on a brief is not news
                continue
            if not s.add("owner", {"item": r["key"], "source": r["source"] or "", "to": r["to_state"] or "",
                                   "note": clip(r["note"], 300), "title": clip(r["title"] or "", 200)}):
                s.ledger_seq = int(r["seq"]) - 1
                break
        seen: set[str] = set()
        for ev in conn.execute("SELECT seq, key FROM events WHERE seq > ? AND seq <= ? AND kind = 'item' "
                               "ORDER BY seq", (last_eseq, s.event_max)).fetchall():
            iid = ev["key"]
            if iid in seen:
                continue
            seen.add(iid)
            row = conn.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone()
            if row is None or row["source"] in (SOURCE, BRIEF_SOURCE) or row["source"] in skip:
                continue
            if row["source"] == "box-routine" and row["state"] in LIVE \
                    and str(_extra(row).get("routine_key", "")).endswith(":failed"):
                change = ("routine-failed", _item_change(row))
            elif row["source"] == "github":
                change = ("pr", _item_change(row))
            elif row["source"] == QUEUE_SOURCE and row["state"] == "needs-owner":
                continue   # a queue question already waits on the owner; a triage card would copy it
            elif conn.execute("SELECT MIN(seq) FROM events WHERE key = ? AND kind = 'item'",
                              (iid,)).fetchone()[0] > last_eseq:
                change = ("new-item", _item_change(row))
            else:
                continue
            if not s.add(*change):
                s.event_seq = int(ev["seq"]) - 1
                break
    fired = set(cursor.get("wake_after_fired") or [])
    if ledger_dir is not None and (Path(ledger_dir) / "jobs").is_dir():
        for note in sorted((Path(ledger_dir) / "jobs").glob("*.md")):
            try:
                text = note.read_text(encoding="utf-8")
            except OSError:
                continue
            for m in WAKE_AFTER_RE.finditer(text):
                when = parse_iso(m.group(1))
                tag = f"{note.stem}@{m.group(1)}"
                if when is not None and when <= now and tag not in fired \
                        and s.add("wake-after", {"job": note.stem, "after": iso(when)}):
                    s.wake_after_fired.append(tag)
    return s
