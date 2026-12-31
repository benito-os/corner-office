"""The store: SQLite (``store.db``) authoritative, markdown files as its projections."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, fields
from pathlib import Path
from typing import Callable

import yaml

from dragonos.store.events import Bus, Event
from dragonos.store.events import events_since as _events_since
from dragonos.store.items import _KEYS as _ITEM_KEYS
from dragonos.store.items import STATES, Item, ItemParseError, Option, _iso, loads
from dragonos.store.projects import Project
from dragonos.store.schema import migrate_schema, open_db

# Always used with fullmatch: "$" would also accept a trailing newline.
_ID_RE = re.compile(r"[A-Za-z0-9._-]+")
# Item ids may also carry "@" (adapter ids such as OPS-1@3f2a9c1b).
_ITEM_ID_RE = re.compile(r"[A-Za-z0-9._@-]+")
# Who may appear after "by:" in the ledger (fullmatch).
_BY_RE = re.compile(r"owner|dragonos|orchestrator|adapter:[A-Za-z0-9._-]+")
# Lane ids no item may take (dragonos.lanes.records.ORCHESTRATOR_ID; records imports this module).
RESERVED_ITEM_IDS = frozenset({"orchestrator"})
# A top-level ``paused:`` line of a project.yml (v0.18.0 planner: the pause route edits only this line).
_PAUSED_LINE_RE = re.compile(r"paused[ \t]*:")
# Row-only sources (Plan 4c): their items are never projected to items/<id>.md and a stray file
# naming one is never imported, so nothing with file access can rewrite what the owner approves.
# Hubs build Phase 7b: the mail sources too (dragonos.maillinks.MAIL_SOURCES): untrusted mail text never lands in
# items/<id>.md, so nothing of it is committed with the store (store.db is git-ignored).
# Hubs Phase 6: release cards too (their text is bound by a content hash; a file in items/ never becomes one).
ROW_ONLY_SOURCES = frozenset({"laptop", "gmail-queue", "mail-brief", "release",
                              # Hubs build Phase 8: dragonos.roles.ROLE_SOURCES (untrusted role text)
                              "roles-opportunities", "roles-monday", "roles-notice",
                              # Hubs build Phase 9: dragonos.hubcards.SOURCE (untrusted hub text; filed only through
                              # POST /api/hub/cards, never from a file in items/)
                              "hub"})
# Sources only DragonOS itself files (dragonos.adapters.plugin.RESERVED_SOURCES less the row-only ones): a new file in
# items/ naming one is refused by the sweep, never imported as such an item.
SWEEP_REFUSED_SOURCES = frozenset({"decision-queue", "tv", "orchestrator", "lane"})
log = logging.getLogger("dragonos.store")
_LINE_BREAKS_RE =re.compile(r"[\r\n  \x85]+")


def _one_line(text: str) -> str:
    """Collapse any line break (CR, LF, U+2028/U+2029/U+0085) to one space."""
    return _LINE_BREAKS_RE.sub(" ", str(text))


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _retry(fn, attempts: int = 50, delay: float = 0.01):
    """Windows refuses to replace a file another thread has open (and to open one being
    replaced) with PermissionError; the lane loop writes while the desk reads, so retry briefly."""
    for attempt in range(attempts):
        try:
            return fn()
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay)


def replace_with_retry(src: str | Path, dst: str | Path) -> None:
    _retry(lambda: os.replace(src, dst))


def read_text_with_retry(path: str | Path) -> str:
    return _retry(lambda: Path(path).read_text(encoding="utf-8"))


def file_sha(mtime_ns: int, size: int, data: bytes) -> str:
    """``items.file_sha``: the sha256 of an item file's bytes, tied to the (mtime, size)
    they had (schema version 2). Only valid while that pair is the row's recorded pair."""
    return f"{mtime_ns}:{size}:{hashlib.sha256(data).hexdigest()}"


def _json(value) -> str:
    def default(v):
        if isinstance(v, (_dt.datetime, _dt.date)):
            return _iso(v)
        raise TypeError(f"not JSON serialisable: {type(v).__name__}")
    return json.dumps(value, ensure_ascii=False, default=default)


def _options_json(options: list[Option]) -> str:
    # Same shape as the front matter (dumps): "recommended" only when true.
    return _json([{"id": o.id, "label": o.label, **({"recommended": True} if o.recommended else {})}
                  for o in options])


def _row_item(row: sqlite3.Row) -> Item:
    return Item(
        id=row["id"], kind=row["kind"], state=row["state"], title=row["title"],
        body=row["body"], project=row["project"], source=row["source"],
        source_path=row["source_path"], klass=row["class"], major=bool(row["major"]),
        options=[Option(str(o["id"]), str(o["label"]), bool(o.get("recommended", False)))
                 for o in json.loads(row["options"])],
        deliverables=json.loads(row["deliverables"]),
        created=row["created"], updated=row["updated"],
        answer=None if row["answer"] is None else json.loads(row["answer"]),
        extra=json.loads(row["extra"]),
    )


def _item_params(item: Item) -> dict:
    return {
        "id": item.id, "kind": item.kind, "state": item.state, "title": item.title,
        "project": item.project, "source": item.source, "source_path": item.source_path,
        "class": item.klass, "major": 1 if item.major else 0,
        "options": _options_json(item.options), "deliverables": _json(list(item.deliverables)),
        "answer": None if item.answer is None else _json(item.answer),
        "extra": _json(item.extra), "body": item.body,
        "created": item.created, "updated": item.updated,
    }


_INSERT_ITEM = (
    "INSERT INTO items (id, kind, state, title, project, source, source_path, class, major, "
    "options, deliverables, answer, extra, body, created, updated, file_mtime_ns, file_size, "
    "projected_at, file_sha) VALUES (:id, :kind, :state, :title, :project, :source, "
    ":source_path, :class, :major, :options, :deliverables, :answer, :extra, :body, "
    ":created, :updated, :file_mtime_ns, :file_size, :projected_at, :file_sha)")

# save() on an existing row: everything but id and state (state moves by transition only).
_UPDATE_ITEM = (
    "UPDATE items SET kind = :kind, title = :title, project = :project, source = :source, "
    "source_path = :source_path, class = :class, major = :major, options = :options, "
    "deliverables = :deliverables, answer = :answer, extra = :extra, body = :body, "
    "created = :created, updated = :updated, projected_at = NULL WHERE id = :id")

# A ledger.md line as _ledger_line writes it; the note may itself contain " · ".
_LEDGER_LINE_RE = re.compile(
    r"(?P<ts>\S+) · (?P<key>[A-Za-z0-9._@-]+) · "
    r"(?:(?P<from>[a-z-]+)→(?P<to>[a-z-]+)|tick) · by: (?P<by>\S+)(?: · (?P<note>.*))?")


def _ledger_line(ts: str, key: str, from_state: str | None, to_state: str | None,
                 by: str, note: str) -> str:
    move = "tick" if from_state is None else f"{from_state}→{to_state}"
    line = f"{ts} · {key} · {move} · by: {by}"
    return f"{line} · {note}" if note else line


class Conflict(Exception):
    """A ``transition`` (or ``save``) whose ``expect_*`` check failed: ``field`` ("state" or "updated")
    and the row's ``actual`` value. Nothing was written."""

    def __init__(self, field: str, actual: str):
        super().__init__(f"{field} is {actual!r}")
        self.field = field
        self.actual = actual


class _Pending:
    """What the current outermost transaction wrote, to project after its COMMIT."""
    __slots__ = ("items", "ledger", "counters", "events")

    def __init__(self) -> None:
        self.items: dict[str, None] = {}   # ordered set of item ids
        self.ledger = False
        self.counters = False
        self.events: list[Event] = []      # to publish after the projection

    def __bool__(self) -> bool:
        return bool(self.items) or self.ledger or self.counters


class Store:
    """The store: ``store.db`` (SQLite, WAL) is authoritative; ``items/*.md``,
    ``ledger.md`` and ``counters.yml`` are projections of it. Projects stay files.

    One connection per thread. Every write is one ``BEGIN IMMEDIATE`` transaction (item
    row, ledger row, counter and event together); the database lock serialises writers
    across threads and processes. ``write()`` nests through savepoints, so a caller can
    hold the write lock across a read-check-write sequence of several store calls.
    """

    def __init__(self, root: Path):
        self.root = Path(root)
        self.items_dir = self.root / "items"
        self.projects_dir = self.root / "projects"
        self.ledger_path = self.root / "ledger.md"
        self.counters_path = self.root / "counters.yml"
        self.db_path = self.root / "store.db"
        self.items_dir.mkdir(parents=True, exist_ok=True)
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        if not self.ledger_path.exists():
            self.ledger_path.write_text("", encoding="utf-8", newline="\n")
        self.errors: list[tuple[Path, str]] = []
        # Item files the first-open build could not read; kept in errors across lists.
        self._file_errors: list[tuple[Path, str]] = []
        # (items, ledger lines) on the open that built store.db from the files; else None.
        self.built_from_files: tuple[int, int] | None = None
        self._local = threading.local()
        # Projection state (dragonos.store.projection): failures by path, kept in errors.
        self._projection_errors: dict[Path, str] = {}
        self._projection_rlock = threading.RLock()
        self._projection_depth = 0
        # Path -> time.monotonic() before which an after-commit catch-up skips it.
        self._projection_not_before: dict[Path, float] = {}
        # The last sweep's reports: item files it could not import, .conflict-* files present.
        self._sweep_errors: dict[Path, str] = {}
        # Stray item files of row-only items the sweep already warned about (once per file).
        self._row_only_warned: set[Path] = set()
        # Every committed write's events, after its projection (dragonos.store.events).
        self.bus = Bus()
        self._open()
        from dragonos.store import projection
        try:
            projection.write_gitignore(self.root)
        except OSError as e:
            self._file_errors.append((self.root / ".gitignore", str(e)))
            self.errors.append((self.root / ".gitignore", str(e)))
        projection.catch_up(self, force=True)

    def sweep(self):
        """Import the owner's edits of items/*.md and catch up the projections
        (projection.sweep_edits). Never inside write(); never raises."""
        from dragonos.store import projection
        return projection.sweep_edits(self)

    # -- connection and transactions -------------------------------------
    @property
    def conn(self) -> sqlite3.Connection:
        """This thread's connection (opened on first use)."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = open_db(self.db_path)
            self._local.conn = conn
            self._local.depth = 0
            self._local.pending = _Pending()
        return conn

    def close(self) -> None:
        """Close this thread's connection (other threads' close with their thread)."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            self._local.conn = None
            conn.close()

    @contextmanager
    def write(self):
        """``BEGIN IMMEDIATE`` ... ``COMMIT`` (``ROLLBACK`` on any exception). Nested
        calls on the same thread join the outer transaction through a savepoint."""
        conn = self.conn
        depth = self._local.depth
        name = f"dragonos_sp{depth}"
        conn.execute("BEGIN IMMEDIATE" if depth == 0 else f"SAVEPOINT {name}")
        self._local.depth = depth + 1
        if depth == 0:
            self._local.pending = _Pending()
        events_mark = len(self._local.pending.events)
        try:
            yield conn
        except BaseException:
            self._local.depth = depth
            # A rolled-back savepoint's events never landed: do not publish them.
            del self._local.pending.events[events_mark:]
            if conn.in_transaction:
                if depth == 0:
                    conn.execute("ROLLBACK")
                else:
                    conn.execute(f"ROLLBACK TO {name}")
                    conn.execute(f"RELEASE {name}")
            raise
        self._local.depth = depth
        if depth:
            conn.execute(f"RELEASE {name}")
            return
        try:
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        pending, self._local.pending = self._local.pending, _Pending()
        if pending:
            self._project_after_commit(pending)
        for event in pending.events:
            self._publish(event)

    def _publish(self, event: Event) -> None:
        """Hand one event to the bus; a subscriber's failure never reaches the writer."""
        try:
            self.bus.publish(event)
        except Exception as e:  # noqa: BLE001
            log.warning("bus: publish of %s %s failed: %s", event.kind, event.key, e)

    def _project_after_commit(self, pending: _Pending) -> None:
        """Write the projections of what the outermost transaction committed. Runs after
        COMMIT (no SQLite lock held) and never raises; while an earlier projection is
        still failing, a full catch-up retries it (each failed path after its backoff)."""
        from dragonos.store import projection
        if self._projection_errors:
            projection.catch_up(self)
            return
        for item_id in pending.items:
            projection.project_item(self, item_id)
        if pending.ledger:
            projection.project_ledger(self)
        if pending.counters:
            projection.project_counters(self)

    def _open(self) -> None:
        with self.write() as conn:
            if not migrate_schema(conn):
                return
            built = self._build_from_files(conn)
            top = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM ledger").fetchone()[0]
            # The imported lines are already in ledger.md: the projection starts after them.
            conn.execute("INSERT INTO meta (key, value) VALUES ('projected_seq', ?)",
                         (str(top),))
            # ...and they are these bytes of it (projection.project_ledger recovery).
            conn.execute("INSERT INTO meta (key, value) VALUES ('projected_size', ?)",
                         (str(self.ledger_path.stat().st_size),))
        self.built_from_files = built

    def _build_from_files(self, conn: sqlite3.Connection) -> tuple[int, int] | None:
        """First open (storage design §5 step 2): the files become rows."""
        paths = sorted(self.items_dir.glob("*.md"))
        ledger_text = read_text_with_retry(self.ledger_path)
        if not paths and not ledger_text.strip() and not self.counters_path.exists():
            return None
        now = _now()
        n_items = 0
        for path in paths:
            try:
                st = path.stat()
                raw = _retry(path.read_bytes)
                # As read_text did: universal newlines.
                text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                item = loads(text, path=str(path))
            except ItemParseError as e:
                self._file_errors.append((path, e.reason))
                continue
            except (OSError, UnicodeDecodeError) as e:
                self._file_errors.append((path, str(e)))
                continue
            if item.id != path.stem:
                self._file_errors.append((path, f"id {item.id!r} does not match the file name"))
                continue
            if not _ITEM_ID_RE.fullmatch(item.id) or item.id in RESERVED_ITEM_IDS:
                self._file_errors.append((path, f"invalid item id: {item.id!r}"))
                continue
            if item.source in ROW_ONLY_SOURCES:
                log.warning("store: %s ignored: %s items are row-only", path.name, item.source)
                self._file_errors.append((path, f"ignored: {item.source} items are row-only"))
                continue
            try:
                conn.execute(_INSERT_ITEM, {
                    **_item_params(item), "file_mtime_ns": st.st_mtime_ns,
                    "file_size": st.st_size, "projected_at": now,
                    "file_sha": file_sha(st.st_mtime_ns, st.st_size, raw)})
            except (TypeError, ValueError, sqlite3.Error) as e:
                self._file_errors.append((path, f"not stored: {e}"))
                continue
            n_items += 1
        lines = [ln for ln in ledger_text.splitlines() if ln.strip()]
        for line in lines:
            m = _LEDGER_LINE_RE.fullmatch(line)
            if m is None:
                row = ("", "", None, None, "", "", line)
            else:
                row = (m["ts"], m["key"], m["from"], m["to"], m["by"], m["note"] or "", line)
            conn.execute("INSERT INTO ledger (ts, key, from_state, to_state, by, note, line) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)", row)
        if self.counters_path.exists():
            try:
                data = yaml.safe_load(read_text_with_retry(self.counters_path))
            except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
                self._file_errors.append((self.counters_path, str(e)))
                data = None
            for prefix, n in (data.items() if isinstance(data, dict) else ()):
                if isinstance(prefix, str) and _ID_RE.fullmatch(prefix) \
                        and isinstance(n, int) and not isinstance(n, bool):
                    conn.execute("INSERT INTO counters (prefix, n) VALUES (?, ?)", (prefix, n))
                else:
                    self._file_errors.append(
                        (self.counters_path, f"bad counter {prefix!r}: {n!r}"))
        conn.execute("INSERT INTO meta (key, value) VALUES ('migrated_from', ?)", (now,))
        self.errors = list(self._file_errors)
        return n_items, len(lines)

    def _insert_ledger(self, conn: sqlite3.Connection, ts: str, key: str,
                       from_state: str | None, to_state: str | None, by: str,
                       note: str) -> None:
        line = _ledger_line(ts, key, from_state, to_state, by, note)
        self._local.pending.ledger = True
        conn.execute("INSERT INTO ledger (ts, key, from_state, to_state, by, note, line) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (ts, key, from_state, to_state, by, note, line))

    def _insert_event(self, conn: sqlite3.Connection, kind: str, key: str,
                      payload: dict) -> None:
        ts = _now()
        cur = conn.execute("INSERT INTO events (ts, kind, key, payload) VALUES (?, ?, ?, ?)",
                           (ts, kind, key, _json(payload)))
        self._local.pending.events.append(Event(cur.lastrowid, ts, kind, key, dict(payload)))

    @staticmethod
    def _row(conn: sqlite3.Connection, item_id: str) -> Item:
        if not isinstance(item_id, str) or not _ITEM_ID_RE.fullmatch(item_id):
            raise KeyError(item_id)
        row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise KeyError(item_id)
        return _row_item(row)

    # -- items ----------------------------------------------------------
    def list_items(self, *, state: str | None = None, kind: str | None = None,
                   project: str | None = None, source: str | None = None) -> list[Item]:
        self.errors = (list(self._file_errors) + list(self._projection_errors.items())
                       + list(self._sweep_errors.items()))
        where, params = [], []
        for column, value in (("state", state), ("kind", kind), ("project", project), ("source", source)):
            if value is not None:
                where.append(f"{column} = ?")
                params.append(value)
        sql = "SELECT * FROM items"
        if where:
            sql += " WHERE " + " AND ".join(where)
        # Ties on `updated` break by file name, as the file engine's sorted scan did.
        sql += " ORDER BY updated DESC, id || '.md'"
        return [_row_item(r) for r in self.conn.execute(sql, params)]

    def items_with_extra(self, key: str) -> list[Item]:
        """The items whose ``extra`` has ``key`` set to a non-null value, filtered in SQL (the lane
        tick's ``handoff_request`` pass reads no other row). Ordered by id."""
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"invalid extra key: {key!r}")
        sql = "SELECT * FROM items WHERE json_extract(extra, ?) IS NOT NULL ORDER BY id"
        return [_row_item(r) for r in self.conn.execute(sql, (f"$.{key}",))]

    def get(self, item_id: str) -> Item:
        return self._row(self.conn, item_id)

    def save(self, item: Item, *, touch: bool = True, expect_updated: str | None = None) -> None:
        """Insert a new item, or update an existing one's fields and stamp ``updated``.

        ``touch=False`` (Plan 5c B4) keeps an existing row's ``updated`` as read under the
        write lock, never the caller's copy: a card rewrite is not a decision change, so
        the desk's ``expect_updated`` and the TV nonce stay valid. A new row is stamped
        as usual. The event and the projection are the same either way.

        State belongs to ``transition``: a save never changes an existing row's state.
        The row is re-read inside the transaction; when the caller's state is stale
        (another thread or process transitioned the item since the caller read it),
        the row's state and answer stand and are copied onto ``item``; otherwise the
        caller's answer is written too.

        ``expect_updated`` (follow-ups 0.10.1 item 12) is checked against the existing row's
        ``updated`` inside the transaction: a mismatch raises ``Conflict("updated", <actual>)``
        and writes nothing; a missing row is a ``KeyError``.
        """
        if not isinstance(item.id, str) or not _ITEM_ID_RE.fullmatch(item.id):
            raise ValueError(f"invalid item id: {item.id!r}")
        if item.id in RESERVED_ITEM_IDS:
            raise ValueError("reserved id")
        with self.write() as conn:
            row = conn.execute("SELECT state, answer, created, updated FROM items "
                               "WHERE id = ?", (item.id,)).fetchone()
            if expect_updated is not None:
                if row is None:
                    raise KeyError(item.id)
                if row["updated"] != expect_updated:
                    raise Conflict("updated", row["updated"])
            now = _now()
            item.updated = row["updated"] if row is not None and not touch else now
            if row is None:
                if not item.created:
                    item.created = now
                conn.execute(_INSERT_ITEM, {**_item_params(item), "file_mtime_ns": None,
                                            "file_size": None, "projected_at": None,
                                            "file_sha": None})
            else:
                item.created = row["created"] or item.created or now
                if item.state != row["state"]:
                    item.state = row["state"]
                    item.answer = None if row["answer"] is None else json.loads(row["answer"])
                conn.execute(_UPDATE_ITEM, _item_params(item))
            self._insert_event(conn, "item", item.id, {"state": item.state, "kind": item.kind})
            self._local.pending.items[item.id] = None

    def transition(self, item_id: str, to: str, *, by: str, note: str = "",
                   answer: dict | None = None, expect_state: str | None = None,
                   expect_updated: str | None = None) -> Item:
        """Move an item to ``to`` with its ledger line. ``expect_state`` / ``expect_updated``
        are checked against the row inside the write transaction: a mismatch raises
        ``Conflict`` and writes nothing."""
        if to not in STATES:
            raise ValueError(f"unknown state: {to!r}")
        if not isinstance(by, str) or not _BY_RE.fullmatch(by):
            raise ValueError(f"invalid ledger actor: {by!r}")
        note = _one_line(note)
        with self.write() as conn:
            item = self._row(conn, item_id)   # read under the write lock: no lost update
            if expect_state is not None and item.state != expect_state:
                raise Conflict("state", item.state)
            if expect_updated is not None and item.updated != expect_updated:
                raise Conflict("updated", item.updated)
            previous = item.state
            item.state = to
            if answer is not None:
                item.answer = answer
            item.updated = _now()
            conn.execute("UPDATE items SET state = ?, answer = ?, updated = ?, "
                         "projected_at = NULL WHERE id = ?",
                         (item.state, None if item.answer is None else _json(item.answer),
                          item.updated, item.id))
            self._insert_ledger(conn, item.updated, item.id, previous, to, by, note)
            self._insert_event(conn, "item", item.id, {"state": item.state, "kind": item.kind})
            self._local.pending.items[item.id] = None
        return item

    def set_extra(self, item_id: str, fields: dict, *, by: str, note: str | None = None,
                  merge: Callable[[dict], dict | tuple[dict, str] | None] | None = None) -> Item:
        """Merge ``fields`` into the item's ``extra`` (a None value deletes the key) under the
        write lock, with one ledger line ``extra: <keys>`` (``note``, when given, is that line instead;
        v0.16.0); the projection follows. ``updated`` is kept (Plan 5e: a handoff note is not a decision
        change, so the desk's ``expect_updated`` stays valid). KeyError for a missing item.

        ``merge`` (v0.16.0, the image attach): called under the write lock with a copy of the current extra,
        it returns the fields to merge (``fields`` is then ignored), or ``(fields, note)`` with the ledger line,
        or None to write nothing at all (no ledger line, no event): a read-modify-write that loses no concurrent
        update."""
        if not isinstance(by, str) or not _BY_RE.fullmatch(by):
            raise ValueError(f"invalid ledger actor: {by!r}")

        def check(fields: object) -> None:
            if not isinstance(fields, dict) or not fields \
                    or not all(isinstance(k, str) and k for k in fields):
                raise ValueError("set_extra needs a non-empty dict of named fields")
            reserved = sorted(k for k in fields if k in _ITEM_KEYS or k == "body")
            if reserved:   # an item field, not an extra: it would clobber the file's front matter
                raise ValueError(f"set_extra cannot set item fields: {', '.join(reserved)}")

        if merge is None:
            check(fields)
        with self.write() as conn:
            item = self._row(conn, item_id)   # read under the write lock: no lost update
            extra = dict(item.extra) if isinstance(item.extra, dict) else {}
            if merge is not None:
                fields = merge(dict(extra))
                if fields is None:
                    return item
                if isinstance(fields, tuple):   # (fields, the ledger note)
                    fields, note = fields
                check(fields)
            for key, value in fields.items():
                if value is None:
                    extra.pop(key, None)
                else:
                    extra[key] = value
            item.extra = extra
            conn.execute("UPDATE items SET extra = ?, projected_at = NULL WHERE id = ?",
                         (_json(extra), item.id))
            self._insert_ledger(conn, _now(), item.id, item.state, item.state, by,
                                _one_line(note if note else "extra: " + ", ".join(sorted(fields))))
            self._insert_event(conn, "item", item.id, {"state": item.state, "kind": item.kind})
            self._local.pending.items[item.id] = None
        return item

    def ledger(self, item_id: str, *, by: str, note: str) -> None:
        """Append an event line for an item (state→same state) without rewriting the item."""
        if not isinstance(by, str) or not _BY_RE.fullmatch(by):
            raise ValueError(f"invalid ledger actor: {by!r}")
        note = _one_line(note)
        with self.write() as conn:
            item = self._row(conn, item_id)
            self._insert_ledger(conn, _now(), item.id, item.state, item.state, by, note)
            self._insert_event(conn, "ledger", item.id, {})

    def ledger_free(self, key: str, *, by: str, note: str) -> None:
        """Append an event line keyed by a non-item id (e.g. the orchestrator lane)."""
        if not isinstance(key, str) or not _ID_RE.fullmatch(key):
            raise ValueError(f"invalid ledger key: {key!r}")
        if not isinstance(by, str) or not _BY_RE.fullmatch(by):
            raise ValueError(f"invalid ledger actor: {by!r}")
        note = _one_line(note)
        with self.write() as conn:
            self._insert_ledger(conn, _now(), key, None, None, by, note)
            self._insert_event(conn, "ledger", key, {})

    def ledger_tail(self, n: int = 50) -> list[str]:
        if n <= 0:
            return []
        rows = self.conn.execute("SELECT line FROM ledger ORDER BY seq DESC LIMIT ?",
                                 (n,)).fetchall()
        return [r[0] for r in reversed(rows)]

    def ledger_for(self, item_id: str, n: int = 50) -> list[str]:
        """The last ``n`` ledger lines for one item (or ledger key), oldest first."""
        if n <= 0:
            return []
        rows = self.conn.execute(
            "SELECT line FROM ledger WHERE key = ? ORDER BY seq DESC LIMIT ?",
            (item_id, n)).fetchall()
        return [r[0] for r in reversed(rows)]

    def ledger_latest(self, *, by: str | None = None, from_state: str | None = None,
                      note_prefix: str | None = None, notes: tuple[str, ...] | None = None,
                      moved: bool = False, keys: tuple[str, ...] | None = None,
                      per_first_word: bool = False) -> list[dict]:
        """The newest ledger row per key among the rows matching every filter given (v0.18.0 planner), as dicts
        ``{ts, key, from_state, to_state, by, note}``, in key order. ``notes``: the note is one of these, exactly;
        ``moved``: the row changed the item's state (``to_state`` set and not ``from_state``); ``keys``: only these
        keys (read through the ledger's key index); ``per_first_word`` (with ``note_prefix``): the newest row per key
        and per the note's first word after the prefix (a repo name). Read-only."""
        conds, args = [], []
        if keys is not None:
            conds.append(f"key IN ({', '.join('?' for _ in keys)})" if keys else "0")
            args += list(keys)
        if by is not None:
            conds.append("by = ?")
            args.append(by)
        if from_state is not None:
            conds.append("from_state = ?")
            args.append(from_state)
        if note_prefix:
            conds.append("substr(note, 1, ?) = ?")
            args += [len(note_prefix), note_prefix]
        if notes is not None:
            conds.append(f"note IN ({', '.join('?' for _ in notes)})" if notes else "0")
            args += list(notes)
        if moved:
            conds.append("to_state IS NOT NULL AND from_state IS NOT NULL AND to_state != from_state")
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        group = "key"
        if per_first_word and note_prefix:
            rest = f"substr(note, {len(note_prefix) + 1})"
            group = (f"key, substr({rest}, 1, CASE WHEN instr({rest}, ' ') > 0 THEN instr({rest}, ' ') - 1 "
                     f"ELSE length({rest}) END)")
        rows = self.conn.execute(
            "SELECT ts, key, from_state, to_state, by, note FROM ledger WHERE seq IN "
            f"(SELECT MAX(seq) FROM ledger {where} GROUP BY {group}) ORDER BY key, seq", args).fetchall()
        return [{k: r[k] for k in ("ts", "key", "from_state", "to_state", "by", "note")} for r in rows]

    def change_marks(self) -> tuple[int, int]:
        """(the newest event seq, the newest ledger seq): every item or ledger write moves one of them (v0.18.0
        planner cache key). Two primary-key reads."""
        ev = self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
        lg = self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM ledger").fetchone()[0]
        return int(ev), int(lg)

    def events_since(self, seq: int, limit: int = 500) -> list[Event]:
        return _events_since(self.conn, seq, limit)

    # -- id counters ----------------------------------------------------
    def next_id(self, prefix: str) -> str:
        """Return "{prefix}-{n}" with n one past the last id handed out for this prefix."""
        if not isinstance(prefix, str) or not _ID_RE.fullmatch(prefix):
            raise ValueError(f"invalid id prefix: {prefix!r}")
        with self.write() as conn:
            conn.execute("INSERT INTO counters (prefix, n) VALUES (?, 1) "
                         "ON CONFLICT (prefix) DO UPDATE SET n = n + 1", (prefix,))
            n = conn.execute("SELECT n FROM counters WHERE prefix = ?",
                             (prefix,)).fetchone()[0]
            self._local.pending.counters = True   # next_id writes no event: project inline
        return f"{prefix}-{n}"

    # -- projects -------------------------------------------------------
    def save_project(self, project: Project) -> None:
        if not _ID_RE.fullmatch(project.slug):
            raise ValueError(f"invalid project slug: {project.slug!r}")
        directory = self.projects_dir / project.slug
        directory.mkdir(parents=True, exist_ok=True)
        data = asdict(project)
        if data.get("usage_ceiling_day") is None:   # v0.12.0 D6: only when set
            data.pop("usage_ceiling_day", None)
        if data.get("paused") is not True:   # v0.18.0 planner: only when paused
            data.pop("paused", None)
        text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        fd = tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="\n", dir=directory,
            suffix=".tmp", delete=False)
        try:
            with fd:
                fd.write(text)
            replace_with_retry(fd.name, directory / "project.yml")
        except BaseException:
            Path(fd.name).unlink(missing_ok=True)
            raise
        self._publish(Event(0, _now(), "project", project.slug))   # sidecars stay files

    def set_project_paused(self, slug: str, paused: bool) -> Project:
        """Set ``paused`` in ``projects/<slug>/project.yml`` by editing that one line (v0.18.0 planner): replace it,
        or append ``paused: true`` when it is absent; resuming removes it. Comments, key order and keys this
        version does not know survive. KeyError for an unknown project; ValueError when the edited file no longer
        loads as ``slug`` (the file is then left as it was)."""
        if not _ID_RE.fullmatch(slug) or slug in (".", ".."):
            raise KeyError(slug)
        path = self.projects_dir / slug / "project.yml"
        try:
            text = _retry(path.read_bytes).decode("utf-8")   # bytes: a CRLF file is read as written
        except FileNotFoundError:
            raise KeyError(slug) from None
        eol = "\r\n" if "\r\n" in text else "\n"   # a CRLF file stays CRLF
        lines = [ln for ln in text.splitlines(keepends=True) if not _PAUSED_LINE_RE.match(ln)]
        if paused:
            at = next((i for i, ln in enumerate(text.splitlines(keepends=True)) if _PAUSED_LINE_RE.match(ln)), None)
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += eol
            if at is None:
                lines.append(f"paused: true{eol}")
            else:
                lines.insert(min(at, len(lines)), f"paused: true{eol}")
        new = "".join(lines)
        directory = path.parent
        fd = tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=directory, suffix=".tmp",
                                         delete=False)
        try:
            with fd:
                fd.write(new)
            project = self._load_project(Path(fd.name))
            if project.slug != slug or project.paused is not paused:
                raise ValueError(f"project {slug}: project.yml names {project.slug!r} or did not take paused")
            if new != text:
                replace_with_retry(fd.name, path)
        except BaseException:
            Path(fd.name).unlink(missing_ok=True)
            raise
        Path(fd.name).unlink(missing_ok=True)
        self._publish(Event(0, _now(), "project", slug))
        return project

    @staticmethod
    def _load_project(path: Path) -> Project:
        data = yaml.safe_load(read_text_with_retry(path))
        if not isinstance(data, dict):
            raise ValueError("project sidecar is not a mapping")
        known = {f.name for f in fields(Project)}
        project = Project(**{k: v for k, v in data.items() if k in known})
        if project.placement not in ("auto", "fixed"):
            log.warning("project %s: placement '%s' is not auto or fixed; treated as fixed",
                        project.slug, project.placement)
        if not isinstance(project.paused, bool):   # v0.18.0 planner: a hand edit that is not true/false
            log.warning("project %s: paused %r is not true or false; treated as false",
                        project.slug, project.paused)
            project.paused = False
        return project

    def list_projects(self) -> list[Project]:
        projects: list[Project] = []
        for path in sorted(self.projects_dir.glob("*/project.yml")):
            try:
                projects.append(self._load_project(path))
            except (OSError, UnicodeDecodeError, ValueError, TypeError, yaml.YAMLError) as e:
                self.errors.append((path, str(e)))
        projects.sort(key=lambda p: p.slug)
        return projects

    def get_project(self, slug: str) -> Project:
        if not _ID_RE.fullmatch(slug):
            raise KeyError(slug)
        path = self.projects_dir / slug / "project.yml"
        try:
            return self._load_project(path)
        except FileNotFoundError:
            raise KeyError(slug) from None
        except (OSError, UnicodeDecodeError, ValueError, TypeError, yaml.YAMLError) as e:
            self.errors.append((path, str(e)))
            raise KeyError(slug) from None
