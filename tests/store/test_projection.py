"""Task 2 (Plan 4a): markdown projections of store.db and crash catch-up."""
import sys
from pathlib import Path

import pytest
import yaml

from dragonos.store import projection
from dragonos.store.items import Item, dumps
from dragonos.store.store import Store

GITIGNORE_LINES = ["store.db", "store.db-wal", "store.db-shm", "backups/", "lanes/",
                   "projection.lock", "sessions/"]


@pytest.fixture
def store(store_root):
    s = Store(store_root)
    yield s
    s.close()


def _ledger_rows(s: Store) -> list[str]:
    return [r[0] for r in s.conn.execute("SELECT line FROM ledger ORDER BY seq")]


def _watermark(s: Store) -> int:
    row = s.conn.execute("SELECT value FROM meta WHERE key = 'projected_seq'").fetchone()
    return int(row[0])


def _top_seq(s: Store) -> int:
    return s.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM ledger").fetchone()[0]


def test_item_projection_is_byte_identical(store):
    path = store.items_dir / "P-1.md"
    store.save(Item(id="P-1", kind="ask", state="needs-owner", title="pick one",
                    body="Body text\n", extra={"queue_id": "Q-7"}))
    assert path.read_bytes() == dumps(store.get("P-1")).encode("utf-8")
    store.transition("P-1", "done", by="owner", note="picked go", answer={"option_id": "go"})
    assert path.read_bytes() == dumps(store.get("P-1")).encode("utf-8")
    row = store.conn.execute("SELECT file_mtime_ns, file_size, projected_at FROM items "
                             "WHERE id = 'P-1'").fetchone()
    st = path.stat()
    assert (row["file_mtime_ns"], row["file_size"]) == (st.st_mtime_ns, st.st_size)
    assert row["projected_at"] is not None
    assert not list(store.items_dir.glob("*.tmp"))


def test_ledger_projection_appends_in_seq_order(store):
    store.save(Item(id="P-1", kind="ask", state="needs-owner", title="t"))
    store.transition("P-1", "in-progress", by="dragonos", note="a\nb")
    store.ledger("P-1", by="orchestrator", note="looked at it")
    before = store.ledger_path.read_bytes()
    store.ledger_free("orchestrator", by="orchestrator", note="tick skipped: busy")
    store.transition("P-1", "done", by="owner")
    after = store.ledger_path.read_bytes()
    assert after.startswith(before) and len(after) > len(before)
    assert after.decode("utf-8").split("\n") == _ledger_rows(store) + [""]
    assert len(_ledger_rows(store)) == 4
    assert _watermark(store) == _top_seq(store)
    assert projection.project_ledger(store) == 0    # nothing above the watermark
    assert store.ledger_path.read_bytes() == after


def test_counters_projection(store, monkeypatch):
    for _ in range(3):
        store.next_id("ORC")
    assert yaml.safe_load(store.counters_path.read_text(encoding="utf-8")) == {"ORC": 3}
    writes = []
    real = projection._write_atomic
    monkeypatch.setattr(projection, "_write_atomic",
                        lambda path, text: (writes.append(path), real(path, text)))
    projection.project_counters(store)             # same bytes: not rewritten
    assert writes == []
    monkeypatch.undo()
    store.next_id("AB")
    assert yaml.safe_load(store.counters_path.read_text(encoding="utf-8")) == {"AB": 1, "ORC": 3}


def test_nested_write_projects_after_the_outer_commit(store):
    with store.write():
        store.save(Item(id="N-1", kind="ask", state="open", title="t"))
        store.transition("N-1", "needs-owner", by="dragonos")
        assert not (store.items_dir / "N-1.md").exists()
        assert store.ledger_path.read_text(encoding="utf-8") == ""
    assert (store.items_dir / "N-1.md").read_bytes() == dumps(store.get("N-1")).encode("utf-8")
    assert store.ledger_path.read_text(encoding="utf-8").count("\n") == 1


def test_rolled_back_write_projects_nothing(store):
    with pytest.raises(RuntimeError):
        with store.write():
            store.save(Item(id="R-1", kind="ask", state="open", title="t"))
            raise RuntimeError("boom")
    assert not (store.items_dir / "R-1.md").exists()
    store.save(Item(id="R-2", kind="ask", state="open", title="t"))
    assert not (store.items_dir / "R-1.md").exists()


def test_catch_up_after_crash(store_root, monkeypatch):
    s = Store(store_root)
    with monkeypatch.context() as m:
        # The process "dies" between COMMIT and the projection: nothing is written.
        m.setattr(Store, "_project_after_commit", lambda self, pending: None)
        s.save(Item(id="C-1", kind="ask", state="needs-owner", title="t"))
        s.transition("C-1", "done", by="owner", note="yes")
        s.ledger_free("orchestrator", by="orchestrator", note="tick")
        s.next_id("ORC")
        s.next_id("ORC")
    assert not (store_root / "items" / "C-1.md").exists()
    assert s.ledger_path.read_text(encoding="utf-8") == ""
    assert not s.counters_path.exists()
    assert _watermark(s) == 0
    s.close()

    s2 = Store(store_root)
    try:
        assert (store_root / "items" / "C-1.md").read_bytes() == \
            dumps(s2.get("C-1")).encode("utf-8")
        assert s2.ledger_path.read_text(encoding="utf-8").split("\n") == _ledger_rows(s2) + [""]
        assert _watermark(s2) == _top_seq(s2) == 2
        assert yaml.safe_load(s2.counters_path.read_text(encoding="utf-8")) == {"ORC": 2}
        # A second open appends nothing: the watermark held.
        ledger = s2.ledger_path.read_bytes()
    finally:
        s2.close()
    s3 = Store(store_root)
    s3.close()
    assert (store_root / "ledger.md").read_bytes() == ledger


def test_projection_catches_up_after_held_file(store, monkeypatch):
    store.save(Item(id="H-1", kind="ask", state="needs-owner", title="t"))
    path = store.items_dir / "H-1.md"
    held = None
    if sys.platform == "win32":
        # An open handle (Python opens without FILE_SHARE_DELETE) makes os.replace fail
        # with PermissionError, as an editor holding the file does.
        held = open(path, "rb")
    else:
        def refuse(src, dst):
            raise PermissionError(13, "held by an editor", str(dst))
        monkeypatch.setattr(projection, "replace_with_retry", refuse)
    try:
        item = store.transition("H-1", "done", by="owner", note="yes")   # does not raise
        assert item.state == "done" and store.get("H-1").state == "done"
        assert len(store.errors) == 1 and store.errors[0][0] == path
        store.list_items()                      # the failure stays visible across lists
        assert len(store.errors) == 1
        assert "needs-owner" in path.read_text(encoding="utf-8")   # old projection stands
        # The ledger line still projected: only the held file is behind.
        assert store.ledger_path.read_text(encoding="utf-8").count("\n") == 1
    finally:
        if held is not None:
            held.close()
        monkeypatch.undo()
    assert not list(store.items_dir.glob("*.tmp"))
    projection.catch_up(store, force=True)   # as on open: ignores the backoff
    assert path.read_bytes() == dumps(store.get("H-1")).encode("utf-8")
    assert store.errors == []


def test_failed_projection_backs_off_then_retries_on_a_later_write(store, monkeypatch):
    store.save(Item(id="H-1", kind="ask", state="needs-owner", title="t"))
    held = store.items_dir / "H-1.md"
    real = projection.replace_with_retry
    clock = [1000.0]
    calls = []
    holding = [True]

    def replace(src, dst):
        if Path(dst) == held:
            calls.append(dst)
            if holding[0]:
                raise PermissionError(13, "held", str(dst))
        return real(src, dst)
    monkeypatch.setattr(projection, "replace_with_retry", replace)
    monkeypatch.setattr(projection, "_monotonic", lambda: clock[0])

    store.transition("H-1", "done", by="owner")
    assert len(calls) == 1 and len(store.errors) == 1
    clock[0] += 10                     # within the backoff: the held path is not retried
    store.save(Item(id="H-2", kind="ask", state="open", title="other"))
    assert len(calls) == 1
    assert (store.items_dir / "H-2.md").read_bytes() == dumps(store.get("H-2")).encode("utf-8")
    clock[0] += projection.RETRY_BACKOFF   # past it: retried, still held
    store.save(Item(id="H-3", kind="ask", state="open", title="third"))
    assert len(calls) == 2 and len(store.errors) == 1
    holding[0] = False
    clock[0] += projection.RETRY_BACKOFF + 1
    store.save(Item(id="H-4", kind="ask", state="open", title="fourth"))
    assert len(calls) == 3
    assert held.read_bytes() == dumps(store.get("H-1")).encode("utf-8")
    assert store.errors == []


def test_watermark_failure_after_append_does_not_duplicate_lines(store_root, monkeypatch):
    s = Store(store_root)
    s.save(Item(id="W-1", kind="ask", state="needs-owner", title="t"))
    s.transition("W-1", "in-progress", by="dragonos")
    with monkeypatch.context() as m:
        def fail(store, seq, size):
            raise OSError("disk full")
        m.setattr(projection, "_set_watermark", fail)
        s.transition("W-1", "done", by="owner", note="yes")
        s.ledger_free("orchestrator", by="orchestrator", note="tick")
    assert _watermark(s) == 1                        # the append landed, the mark did not
    # The tick line waits: the ledger path is in its backoff after the failure.
    assert s.ledger_path.read_text(encoding="utf-8").count("\n") == 2
    tick = _ledger_rows(s)[2].encode("utf-8")
    s.close()
    with open(store_root / "ledger.md", "ab") as f:  # a crash mid-append: a partial line
        f.write(tick[:25])                           # (the start of the next row's line)

    s2 = Store(store_root)
    try:
        assert s2.ledger_path.read_text(encoding="utf-8").split("\n") == _ledger_rows(s2) + [""]
        assert _watermark(s2) == _top_seq(s2) == 3
        size = s2.conn.execute("SELECT value FROM meta WHERE key = 'projected_size'").fetchone()
        assert int(size[0]) == s2.ledger_path.stat().st_size
        s2.transition("W-1", "needs-owner", by="dragonos")
        assert s2.ledger_path.read_text(encoding="utf-8").split("\n") == _ledger_rows(s2) + [""]
    finally:
        s2.close()


def test_foreign_ledger_tail_is_kept_not_counted(store_root, monkeypatch):
    s = Store(store_root)
    s.save(Item(id="F-1", kind="ask", state="open", title="t"))
    s.transition("F-1", "needs-owner", by="dragonos")
    owner = "my own note about F-1\n".encode("utf-8")
    with open(store_root / "ledger.md", "ab") as f:   # the owner appends past projected_size
        f.write(owner)
    with monkeypatch.context() as m:
        # The process "dies" between COMMIT and the projection of the next two rows.
        m.setattr(Store, "_project_after_commit", lambda self, pending: None)
        s.transition("F-1", "done", by="owner", note="yes")
        s.ledger_free("orchestrator", by="orchestrator", note="tick")
    s.close()

    s2 = Store(store_root)
    try:
        rows = _ledger_rows(s2)
        text = s2.ledger_path.read_bytes().decode("utf-8")
        assert text.split("\n") == [rows[0], owner.decode().rstrip("\n"), rows[1], rows[2], ""]
        assert _watermark(s2) == _top_seq(s2) == 3
        s2.transition("F-1", "open", by="dragonos")          # later appends: once each
        text = s2.ledger_path.read_text(encoding="utf-8")
        assert text.count("my own note") == 1
        assert [ln for ln in text.splitlines() if ln != owner.decode().rstrip("\n")] == \
            _ledger_rows(s2)
    finally:
        s2.close()


def test_catch_up_never_raises(store_root, monkeypatch):
    def boom(store):
        raise RuntimeError("scan failed")
    monkeypatch.setattr(projection, "_dirty_items", boom)
    s = Store(store_root)                            # catch_up on open: recorded, not raised
    try:
        assert [p for p, _ in s.errors] == [s.db_path]
        s.save(Item(id="E-1", kind="ask", state="open", title="t"))   # still returns
        assert s.get("E-1").title == "t"
        assert len(s.errors) == 1 and "scan failed" in s.errors[0][1]
        monkeypatch.undo()
        projection.catch_up(s, force=True)
        assert s.errors == []
        assert (s.items_dir / "E-1.md").exists()
    finally:
        s.close()


def test_first_open_keeps_imported_files_until_their_row_changes(store_root):
    item = Item(id="IM-1", kind="ask", state="needs-owner", title="imported", body="b\n")
    text = dumps(item).replace("---\n", "---\n# the owner's comment\n", 1)
    assert text != dumps(item)
    path = store_root / "items" / "IM-1.md"
    path.parent.mkdir()
    path.write_bytes(text.encode("utf-8"))
    ledger = "2026-10-01T00:00:00Z · IM-1 · open→needs-owner · by: owner\n".encode("utf-8")
    (store_root / "ledger.md").write_bytes(ledger)

    s = Store(store_root)
    try:
        assert s.built_from_files == (1, 1)
        assert path.read_bytes() == text.encode("utf-8")      # not rewritten on open
        assert s.ledger_path.read_bytes() == ledger            # no duplicate lines
        s.transition("IM-1", "done", by="owner")
        assert path.read_bytes() == dumps(s.get("IM-1")).encode("utf-8")
        assert s.ledger_path.read_text(encoding="utf-8").split("\n") == _ledger_rows(s) + [""]
        assert len(_ledger_rows(s)) == 2
    finally:
        s.close()


def test_gitignore_written(store_root, tmp_path, monkeypatch):
    Store(store_root).close()
    assert (store_root / ".gitignore").read_text(encoding="utf-8").splitlines() == GITIGNORE_LINES

    # An existing .gitignore is never rewritten (v0.13.0: only a missing ``sessions/`` line is appended,
    # tests/lanes/test_session_records.py); one that has the line is left byte for byte.
    other = tmp_path / "other"
    other.mkdir()
    mine = b"notes/\r\nstore.db\r\n\xff\nsessions/\r\n"
    (other / ".gitignore").write_bytes(mine)
    Store(other).close()
    assert (other / ".gitignore").read_bytes() == mine

    from dragonos.cli import main
    tree = tmp_path / "tree"
    tree.mkdir()
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    fresh = tmp_path / "fresh"
    assert main(["init", "--root", str(tree), "--store", str(fresh)]) == 0
    assert (fresh / ".gitignore").read_text(encoding="utf-8").splitlines() == GITIGNORE_LINES
    (fresh / ".gitignore").unlink()
    assert main(["init", "--root", str(tree)]) == 0      # init writes it even when the db exists
    assert (fresh / ".gitignore").read_text(encoding="utf-8").splitlines() == GITIGNORE_LINES


def test_recipes_dir_never_swept(store):
    """v0.12.0 D7: recipes are owner files; the sweep reads items/ only, so <store>/recipes/ is never imported,
    projected, rewritten or listed as an error, item-shaped or not."""
    d = store.root / "recipes"
    d.mkdir()
    recipe = d / "pr-review.md"
    raw = b"---\r\nname: PR review\r\nsay: [pr review]\r\n---\r\nReview {project}. {detail}\r\n"
    recipe.write_bytes(raw)
    shaped = d / "Q-9.md"   # even a file shaped like an item
    shaped_raw = dumps(Item(id="Q-9", kind="ask", state="needs-owner", title="t")).encode("utf-8")
    shaped.write_bytes(shaped_raw)
    before = (recipe.stat().st_mtime_ns, shaped.stat().st_mtime_ns)
    store.save(Item(id="P-1", kind="ask", state="needs-owner", title="pick one"))
    result = store.sweep()
    projection.catch_up(store, force=True)
    assert store.list_items() == [store.get("P-1")] and not result.imported
    assert recipe.read_bytes() == raw and shaped.read_bytes() == shaped_raw
    assert (recipe.stat().st_mtime_ns, shaped.stat().st_mtime_ns) == before
    assert sorted(p.name for p in d.iterdir()) == ["Q-9.md", "pr-review.md"]
    assert not any("recipes" in str(path) for path, _ in store.errors)
