"""Daily VACUUM INTO backups (storage design §4.6)."""
import os
import sqlite3
import time

import pytest

from dragonos.store import backup as backup_mod
from dragonos.store.items import Item
from dragonos.store.store import Store


@pytest.fixture
def store(store_root):
    s = Store(store_root)
    yield s
    s.close()


def test_backup_daily_and_prune(store, monkeypatch):
    store.save(Item(id="K-1", kind="ask", state="open", title="kept"))
    assert backup_mod.last_backup(store) is None
    monkeypatch.setattr(backup_mod, "_local_today", lambda: "2026-10-26")
    first = backup_mod.backup(store, keep=2)
    assert first == store.root / "backups" / "store-2026-10-26.db" and first.is_file()
    conn = sqlite3.connect(first)
    try:
        assert conn.execute("SELECT id, title FROM items").fetchall() == [("K-1", "kept")]
    finally:
        conn.close()
    assert backup_mod.backup(store, keep=2) is None          # once per local day
    for day in ("2026-10-27", "2026-10-28"):
        monkeypatch.setattr(backup_mod, "_local_today", lambda day=day: day)
        assert backup_mod.backup(store, keep=2) == store.root / "backups" / f"store-{day}.db"
    names = sorted(p.name for p in (store.root / "backups").iterdir())
    assert names == ["store-2026-10-27.db", "store-2026-10-28.db"]   # oldest pruned, no temp
    assert backup_mod.last_backup(store) == "2026-10-28"
    assert ".gitignore" in {p.name for p in store.root.iterdir()}
    assert "backups/" in (store.root / ".gitignore").read_text(encoding="utf-8").splitlines()


def test_backup_force_replaces_today(store, monkeypatch):
    monkeypatch.setattr(backup_mod, "_local_today", lambda: "2026-10-29")
    first = backup_mod.backup(store, keep=2)
    store.save(Item(id="K-2", kind="ask", state="open", title="later"))
    assert backup_mod.backup(store, keep=2) is None
    assert backup_mod.backup(store, keep=2, force=True) == first
    conn = sqlite3.connect(first)
    try:
        assert conn.execute("SELECT id FROM items").fetchall() == [("K-2",)]
    finally:
        conn.close()
    assert sorted(p.name for p in first.parent.iterdir()) == [first.name]


def test_backup_prunes_stale_temps_and_never_overwrites(store, monkeypatch):
    directory = store.root / "backups"
    directory.mkdir(exist_ok=True)
    stale = directory / ".store-2026-10-01.db.11-22.tmp"     # a process killed mid-VACUUM
    stale.write_bytes(b"stale")
    old = time.time() - 2 * backup_mod.STALE_TEMP_SECONDS
    os.utime(stale, (old, old))
    fresh = directory / ".store-2026-10-26.db.33-44.tmp"     # another process, right now
    fresh.write_bytes(b"busy")
    monkeypatch.setattr(backup_mod, "_local_today", lambda: "2026-10-26")
    target = directory / "store-2026-10-26.db"

    class Racing:
        """Another process writes today's backup while this one runs VACUUM INTO."""
        root = store.root

        class conn:
            @staticmethod
            def execute(sql, params=()):
                store.conn.execute(sql, params)
                target.write_bytes(b"theirs")

    assert backup_mod.backup(Racing, keep=5) is None
    assert target.read_bytes() == b"theirs"                  # never overwritten
    assert not stale.exists() and fresh.read_bytes() == b"busy"
    assert sorted(p.name for p in directory.iterdir()) == [fresh.name, target.name]
