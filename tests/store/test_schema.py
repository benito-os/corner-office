import os
import sqlite3

import pytest

from dragonos.store import projection, schema
from dragonos.store.items import Item
from dragonos.store.store import Store


def test_open_db_sets_pragmas(tmp_path):
    conn = schema.open_db(tmp_path / "store.db")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
        assert conn.row_factory is schema.sqlite3.Row
    finally:
        conn.close()


def test_migrate_schema_creates_tables_and_version(tmp_path):
    conn = schema.open_db(tmp_path / "store.db")
    try:
        assert schema.migrate_schema(conn) is True
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert tables == {"meta", "items", "ledger", "counters", "events"}
        indexes = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL")}
        assert indexes == {"items_state_updated", "items_project_state", "items_kind",
                           "items_source", "ledger_key_seq"}
        cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
        assert {"file_mtime_ns", "file_size", "projected_at", "file_sha"} <= cols
        version = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
        assert version == "2" == str(schema.SCHEMA_VERSION)
        assert schema.migrate_schema(conn) is False  # idempotent
        assert conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 1
        assert not conn.in_transaction
    finally:
        conn.close()


def _stats(root):
    return {p.name: (p.stat().st_mtime_ns, p.stat().st_size)
            for p in sorted((root / "items").iterdir())}


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 35), reason="needs DROP COLUMN")
def test_v1_store_upgrades_in_place(store_root):
    s = Store(store_root)
    for i in range(1, 4):
        s.save(Item(id=f"V-{i}", kind="ask", state="open", title=f"t{i}"))
    s.transition("V-1", "needs-owner", by="dragonos")
    s.close()
    # Make it the version 1 database the previous release wrote: no file_sha column.
    conn = sqlite3.connect(str(store_root / "store.db"))
    conn.execute("ALTER TABLE items DROP COLUMN file_sha")
    conn.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    stats = _stats(store_root)
    ledger = (store_root / "ledger.md").read_bytes()

    s2 = Store(store_root)
    try:
        assert "file_sha" in {r[1] for r in s2.conn.execute("PRAGMA table_info(items)")}
        assert s2.conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == "2"
        assert [r[0] for r in s2.conn.execute("SELECT file_sha FROM items")] == [None] * 3
        assert s2.sweep() == projection.SweepResult()
        assert _stats(store_root) == stats
        assert (store_root / "ledger.md").read_bytes() == ledger
        assert s2.errors == []

        # NULL sha: a touched clean file is read and found unchanged, never a conflict.
        path = store_root / "items" / "V-2.md"
        st = path.stat()
        os.utime(path, ns=(st.st_mtime_ns + 2_000_000_000,) * 2)
        result = s2.sweep()
        assert result.conflicts == [] and result.imported == []
        assert list((store_root / "items").glob("V-2.md.conflict-*")) == []
        assert (store_root / "ledger.md").read_bytes() == ledger
        assert s2.errors == []
    finally:
        s2.close()
