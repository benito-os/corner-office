"""SQLite schema of the store (storage design §4.2) and the connection pragmas (§4.3)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 2

# Spec §4.2 verbatim, plus items.projected_at (by design: the hand-edit conflict
# rule compares a row's `updated` with the time of its last projection).
_DDL_V1 = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)",
    """CREATE TABLE items (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, state TEXT NOT NULL, title TEXT NOT NULL,
  project TEXT, source TEXT, source_path TEXT, class TEXT, major INTEGER NOT NULL DEFAULT 0,
  options TEXT NOT NULL DEFAULT '[]',
  deliverables TEXT NOT NULL DEFAULT '[]',
  answer TEXT,
  extra TEXT NOT NULL DEFAULT '{}',
  body TEXT NOT NULL DEFAULT '',
  created TEXT NOT NULL, updated TEXT NOT NULL,
  file_mtime_ns INTEGER, file_size INTEGER,
  projected_at TEXT
)""",
    "CREATE INDEX items_state_updated ON items (state, updated DESC)",
    "CREATE INDEX items_project_state ON items (project, state)",
    "CREATE INDEX items_kind ON items (kind)",
    "CREATE INDEX items_source ON items (source, source_path)",
    """CREATE TABLE ledger (
  seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, key TEXT NOT NULL,
  from_state TEXT, to_state TEXT, by TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
  line TEXT NOT NULL
)""",
    "CREATE INDEX ledger_key_seq ON ledger (key, seq)",
    "CREATE TABLE counters (prefix TEXT PRIMARY KEY, n INTEGER NOT NULL)",
    """CREATE TABLE events (
  seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL,
  key TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '{}'
)""",
)

# Version 2 (Plan 4a final fix wave): items.file_sha = "<mtime_ns>:<size>:<sha256 hex>" of
# the item file bytes the store last wrote or handled. Valid only while its mtime and size
# equal file_mtime_ns and file_size, so a writer that did not set it cannot mislead.
# It tells a touched file (same bytes, new mtime) from an owner edit.
_DDL_V2 = (
    "ALTER TABLE items ADD COLUMN file_sha TEXT",
)


def open_db(path: Path) -> sqlite3.Connection:
    """Open (creating) the database with the store's pragmas.

    Autocommit mode (``isolation_level=None``): the store issues ``BEGIN IMMEDIATE``
    itself, so every write takes the database write lock before it reads.
    """
    conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    """The stored schema version; 0 when the database has no schema yet."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'meta'").fetchone()
    if row is None:
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return int(row[0]) if row and row[0] else 0


def migrate_schema(conn: sqlite3.Connection) -> bool:
    """Bring the schema to SCHEMA_VERSION (forward only). Returns True when it created
    the version 1 tables. Runs inside the caller's transaction when one is open,
    otherwise in its own ``BEGIN IMMEDIATE`` (two processes opening a new store at once
    serialise here; the second finds the schema present)."""
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        version = schema_version(conn)
        created = False
        if version < 1:
            for statement in _DDL_V1:
                conn.execute(statement)
            created = True
        if version < 2:
            for statement in _DDL_V2:
                conn.execute(statement)
        # Later versions: `if version < 3: ...`.
        if version < SCHEMA_VERSION:
            conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                         "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                         (str(SCHEMA_VERSION),))
        if own:
            conn.execute("COMMIT")
        return created
    except BaseException:
        if own:
            conn.execute("ROLLBACK")
        raise


def fts5_available(conn: sqlite3.Connection) -> bool:
    """Whether this sqlite3 build has FTS5 (a `dragonos status` line; full-text is later)."""
    try:
        options = {row[0] for row in conn.execute("PRAGMA compile_options")}
    except sqlite3.Error:
        options = set()
    if "ENABLE_FTS5" in options:
        return True
    # Some builds load FTS5 without the compile option: probe in temp, rolled back.
    if conn.in_transaction:
        return False
    try:
        conn.execute("BEGIN")
        try:
            conn.execute("CREATE VIRTUAL TABLE temp.dragonos_fts5_probe USING fts5(x)")
            return True
        finally:
            conn.execute("ROLLBACK")
    except sqlite3.Error:
        return False
