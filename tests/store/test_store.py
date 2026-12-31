import pytest

from dragonos.store.items import Item
from dragonos.store.store import Store


def test_save_and_list(store_root):
    s = Store(store_root)
    s.save(Item(id="A-1", kind="ask", state="open", title="one"))
    s.save(Item(id="A-2", kind="task", state="needs-owner", title="two"))
    assert [i.id for i in s.list_items(state="needs-owner")] == ["A-2"]
    assert (store_root / "items" / "A-1.md").exists()


def test_transition_writes_ledger(store_root):
    s = Store(store_root)
    s.save(Item(id="A-1", kind="ask", state="needs-owner", title="one"))
    s.transition("A-1", "done", by="owner", note="picked go", answer={"option_id": "go"})
    assert s.get("A-1").state == "done" and s.get("A-1").answer == {"option_id": "go"}
    line = s.ledger_tail(1)[0]
    assert " · A-1 · needs-owner→done · by: owner · picked go" in line


def test_bad_file_is_reported_not_fatal(store_root):
    s = Store(store_root)
    s.save(Item(id="A-1", kind="ask", state="open", title="good"))
    (store_root / "items" / "bad.md").write_text("---\nid: bad\n", encoding="utf-8")
    s.sweep()   # the SQLite engine reports hand-written files on the sweep, not on list
    assert [i.id for i in s.list_items()] == ["A-1"]
    assert s.errors and s.errors[0][0].name == "bad.md"


def test_unknown_state_rejected(store_root):
    s = Store(store_root)
    s.save(Item(id="A-1", kind="ask", state="open", title="one"))
    with pytest.raises(ValueError):
        s.transition("A-1", "finished", by="owner")


# -- final review: ledger lines stay one line, `by` is checked -----------------

def test_transition_collapses_line_breaks_and_checks_by(store_root):
    from dragonos.store.items import Item
    s = Store(store_root)
    s.save(Item(id="L-1", kind="ask", state="needs-owner", title="t"))
    s.transition("L-1", "in-progress", by="adapter:decision-queue",
                 note="a\r\nb\nc\u2028d\u2029e\x85f")
    s.transition("L-1", "needs-owner", by="dragonos")
    lines = s.ledger_path.read_text(encoding="utf-8").split("\n")
    assert len(lines) == 3 and lines[2] == ""
    assert lines[0].endswith("by: adapter:decision-queue · a b c d e f")
    for bad in ("owner\nX", "lane-1", "adapter:", "adapter:a b", "Owner", ""):
        with pytest.raises(ValueError):
            s.transition("L-1", "done", by=bad)
    assert s.get("L-1").state == "needs-owner"
    assert len(s.ledger_tail(100)) == 2


# -- Plan 2: append-only ledger events, Windows replace retry --------------------

def test_ledger_appends_without_rewriting_item(store_root):
    s = Store(store_root)
    s.save(Item(id="L-1", kind="ask", state="needs-owner", title="one"))
    before = (store_root / "items" / "L-1.md").read_bytes()
    s.ledger("L-1", by="dragonos", note="lane started\nnow")
    assert (store_root / "items" / "L-1.md").read_bytes() == before
    line = s.ledger_tail(1)[0]
    assert line.endswith(" · L-1 · needs-owner→needs-owner · by: dragonos · lane started now")
    with pytest.raises(ValueError):
        s.ledger("L-1", by="lane", note="x")
    with pytest.raises(KeyError):
        s.ledger("nope", by="dragonos", note="x")


def test_replace_with_retry_outlasts_a_transient_permission_error(tmp_path, monkeypatch):
    import os

    from dragonos.store import store as store_mod
    src, dst = tmp_path / "a.tmp", tmp_path / "b.txt"
    src.write_text("new", encoding="utf-8")
    real, calls = os.replace, []

    def flaky(a, b):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        real(a, b)

    monkeypatch.setattr(store_mod.os, "replace", flaky)
    store_mod.replace_with_retry(src, dst)
    assert dst.read_text(encoding="utf-8") == "new" and len(calls) == 3


def test_next_id_counts_per_prefix_and_persists(store_root):
    s = Store(store_root)
    assert s.next_id("ORC") == "ORC-1" and s.next_id("ORC") == "ORC-2" and s.next_id("X") == "X-1"
    assert Store(store_root).next_id("ORC") == "ORC-3"
    assert (store_root / "counters.yml").exists()
    assert not list(store_root.glob("*.tmp"))
    with pytest.raises(ValueError):
        s.next_id("bad/prefix")
    with pytest.raises(ValueError):
        s.next_id("")


def test_ledger_accepts_orchestrator(store_root):
    s = Store(store_root)
    s.save(Item(id="O-1", kind="task", state="in-progress", title="one"))
    s.ledger("O-1", by="orchestrator", note="x")
    assert s.ledger_tail(1)[0].endswith(" · O-1 · in-progress→in-progress · by: orchestrator · x")
    s.transition("O-1", "done", by="orchestrator")
    assert s.ledger_tail(1)[0].endswith(" · O-1 · in-progress→done · by: orchestrator")
    with pytest.raises(ValueError):
        s.ledger("O-1", by="orchestrators", note="x")


def test_save_refuses_the_orchestrator_lane_id(store_root):
    from dragonos.lanes.records import ORCHESTRATOR_ID
    from dragonos.store.store import RESERVED_ITEM_IDS
    assert ORCHESTRATOR_ID in RESERVED_ITEM_IDS
    s = Store(store_root)
    with pytest.raises(ValueError, match="^reserved id$"):
        s.save(Item(id=ORCHESTRATOR_ID, kind="task", state="open", title="x"))
    assert list(s.items_dir.glob("*.md")) == []


def test_ledger_free_appends_without_an_item(store_root):
    s = Store(store_root)
    s.ledger_free("orchestrator", by="orchestrator", note="tick one\ntwo")
    assert s.ledger_tail(1)[0].endswith(" · orchestrator · tick · by: orchestrator · tick one two")
    s.ledger_free("orchestrator", by="dragonos", note="")
    assert s.ledger_tail(1)[0].endswith(" · orchestrator · tick · by: dragonos")
    assert list(s.items_dir.glob("*.md")) == []
    with pytest.raises(ValueError):
        s.ledger_free("a/b", by="dragonos", note="x")
    with pytest.raises(ValueError):
        s.ledger_free("orchestrator", by="lane", note="x")


# -- Plan 4a Task 1: SQLite engine -----------------------------------------------

import shutil  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

from dragonos.store.items import dumps, loads  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "markdown_store"


@pytest.fixture
def store(store_root):
    s = Store(store_root)
    yield s
    s.close()


def _py(code: str, timeout: float = 60):
    return subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True,
                          text=True, timeout=timeout)


def test_transition_is_atomic(store, monkeypatch):
    store.save(Item(id="T-1", kind="ask", state="open", title="one"))
    lines, events = len(store.ledger_tail(100)), len(store.events_since(0))

    def boom(*a, **k):
        raise RuntimeError("event insert failed")

    monkeypatch.setattr(store, "_insert_event", boom)
    with pytest.raises(RuntimeError):
        store.transition("T-1", "needs-owner", by="owner", note="x")
    monkeypatch.undo()
    assert store.get("T-1").state == "open"
    assert len(store.ledger_tail(100)) == lines
    assert len(store.events_since(0)) == events
    assert not store.conn.in_transaction


def test_cross_process_transition_no_lost_update(tmp_path):
    root = tmp_path / "store"
    s = Store(root)
    s.save(Item(id="OPS-1", kind="ask", state="open", title="before"))
    stale = s.get("OPS-1")
    r = _py("from pathlib import Path; from dragonos.store.store import Store; "
            f"Store(Path({str(root)!r})).transition('OPS-1', 'needs-owner', by='owner')")
    assert r.returncode == 0, r.stderr
    stale.title = "after"
    s.save(stale)
    final = s.get("OPS-1")
    assert final.state == "needs-owner" and final.title == "after"
    assert stale.state == "needs-owner"  # the caller's copy is told the truth
    s.close()


def test_next_id_unique_across_processes(tmp_path):
    root = tmp_path / "store"
    s = Store(root)
    code = ("from pathlib import Path; from dragonos.store.store import Store; "
            f"s = Store(Path({str(root)!r})); "
            "print(' '.join(s.next_id('ORC') for _ in range(50)))")
    procs = [subprocess.Popen([sys.executable, "-c", code], cwd=REPO, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
             for _ in range(2)]
    ids = [s.next_id("ORC") for _ in range(50)]
    for p in procs:
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0, err
        ids += out.split()
    assert len(ids) == 150 and len(set(ids)) == 150
    assert s.next_id("ORC") == "ORC-151"
    s.close()


def test_events_recorded_in_seq_order(store):
    store.save(Item(id="E-1", kind="ask", state="open", title="one"))
    store.transition("E-1", "needs-owner", by="owner")
    store.ledger_free("orchestrator", by="orchestrator", note="tick")
    events = store.events_since(0)
    assert [e.seq for e in events] == [1, 2, 3]
    assert [(e.kind, e.key) for e in events] == [
        ("item", "E-1"), ("item", "E-1"), ("ledger", "orchestrator")]
    assert events[1].payload == {"state": "needs-owner", "kind": "ask"}
    assert [e.seq for e in store.events_since(1)] == [2, 3]
    assert [e.seq for e in store.events_since(1, limit=1)] == [2]


# -- Plan 5c Task 3 (B4): save(touch=False) keeps the row's updated ----------------------------

_OLD = "2026-01-02T03:04:05Z"


def _backdate(s: Store, item_id: str, stamp: str = _OLD) -> None:
    """Set the row's updated to a past stamp (the clock has one-second resolution)."""
    with s.write() as conn:
        conn.execute("UPDATE items SET updated = ? WHERE id = ?", (stamp, item_id))


def test_save_touch_false_keeps_row_updated(store):
    from dragonos.store.items import loads
    store.save(Item(id="K-1", kind="ask", state="open", title="one"))
    _backdate(store, "K-1")
    u0 = store.get("K-1").updated
    assert u0 == _OLD
    seq = store.events_since(0)[-1].seq
    item = store.get("K-1")
    item.extra = {"card": {"question": "q?"}}
    store.save(item, touch=False)
    row = store.get("K-1")
    assert row.updated == u0 and item.updated == u0
    assert row.extra == {"card": {"question": "q?"}}
    assert [(e.kind, e.key) for e in store.events_since(seq)] == [("item", "K-1")]
    on_disk = loads((store.items_dir / "K-1.md").read_text(encoding="utf-8"))
    assert on_disk.updated == u0 and on_disk.extra == row.extra
    # the default still stamps
    store.save(row)
    assert store.get("K-1").updated != u0


def test_save_touch_false_ignores_stale_caller_updated(store):
    store.save(Item(id="K-2", kind="ask", state="open", title="two"))
    _backdate(store, "K-2")
    stale = store.get("K-2")
    stale.updated = "2000-01-01T00:00:00Z"
    stale.title = "two again"
    store.save(stale, touch=False)
    row = store.get("K-2")
    assert row.updated == _OLD and row.title == "two again"


def test_save_touch_false_new_row_is_stamped(store):
    fresh = Item(id="K-3", kind="ask", state="open", title="three", updated="2000-01-01T00:00:00Z")
    store.save(fresh, touch=False)
    row = store.get("K-3")
    assert row.updated and row.updated != "2000-01-01T00:00:00Z" and row.created


def test_ledger_for_item(store):
    store.save(Item(id="F-1", kind="ask", state="open", title="one"))
    store.save(Item(id="F-2", kind="ask", state="open", title="two"))
    store.ledger("F-1", by="dragonos", note="first")
    store.ledger("F-2", by="dragonos", note="other")
    store.transition("F-1", "needs-owner", by="owner", note="second")
    lines = store.ledger_for("F-1")
    assert len(lines) == 2
    assert lines[0].endswith("· F-1 · open→open · by: dragonos · first")
    assert lines[1].endswith("· F-1 · open→needs-owner · by: owner · second")
    assert store.ledger_for("F-1", n=1) == lines[-1:]
    assert store.ledger_for("nope") == []


def test_first_open_imports_markdown_store(tmp_path):
    root = tmp_path / "store"
    shutil.copytree(FIXTURE, root)
    files = sorted((root / "items").glob("*.md"))
    ledger_lines = [ln for ln in (root / "ledger.md").read_text(encoding="utf-8").splitlines()
                    if ln.strip()]
    s = Store(root)
    assert s.built_from_files == (3, len(ledger_lines))
    for path in files:
        text = path.read_text(encoding="utf-8")
        item = s.get(path.stem)
        assert item == loads(text, path=str(path))
        assert dumps(item) == text
    assert s.ledger_tail(100) == ledger_lines
    assert s.ledger_for("ORC-3")[-1].endswith(
        "needs-owner→done · by: owner · picked go · via desk")
    row = s.conn.execute("SELECT * FROM ledger WHERE line = ?",
                         ("a line someone typed by hand",)).fetchone()
    assert row["key"] == "" and row["by"] == ""
    row = s.conn.execute(
        "SELECT * FROM ledger WHERE key = 'ORC-3' ORDER BY seq DESC").fetchone()
    assert (row["ts"], row["from_state"], row["to_state"], row["by"], row["note"]) == (
        "2026-10-24T12:30:00Z", "needs-owner", "done", "owner", "picked go · via desk")
    row = s.conn.execute("SELECT * FROM ledger WHERE key = 'orchestrator'").fetchone()
    assert (row["from_state"], row["to_state"], row["by"]) == (None, None, "orchestrator")
    assert s.next_id("ORC") == "ORC-4"
    meta = dict(tuple(r) for r in s.conn.execute("SELECT key, value FROM meta"))
    assert meta.get("migrated_from")
    for path in files:
        r = s.conn.execute("SELECT file_mtime_ns, file_size FROM items WHERE id = ?",
                           (path.stem,)).fetchone()
        st = path.stat()
        assert (r["file_mtime_ns"], r["file_size"]) == (st.st_mtime_ns, st.st_size)
    assert [i.id for i in s.list_items(state="needs-owner")] == ["OPS-7@3f2a9c1b"]
    assert s.errors == []
    s.close()
    again = Store(root)
    assert again.built_from_files is None
    assert len(again.list_items()) == 3 and len(again.ledger_tail(100)) == len(ledger_lines)
    again.close()


def test_first_open_skips_corrupt_file(tmp_path):
    root = tmp_path / "store"
    shutil.copytree(FIXTURE, root)
    bad = root / "items" / "BAD-1.md"
    bad.write_text("---\nid: BAD-1\n", encoding="utf-8")
    s = Store(root)
    assert s.built_from_files == (3, 5)
    assert [p.name for p, _ in s.errors] == ["BAD-1.md"]
    assert sorted(i.id for i in s.list_items()) == ["OPS-7@3f2a9c1b", "ORC-2", "ORC-3"]
    assert [p.name for p, _ in s.errors] == ["BAD-1.md"]  # still reported after a list
    assert bad.read_text(encoding="utf-8") == "---\nid: BAD-1\n"  # left alone
    with pytest.raises(KeyError):
        s.get("BAD-1")
    s.close()


def test_save_keeps_created_and_merges_answer_only_when_not_stale(store):
    store.save(Item(id="M-1", kind="ask", state="needs-owner", title="one"))
    created = store.get("M-1").created
    stale = store.get("M-1")
    store.transition("M-1", "done", by="owner", answer={"option_id": "go"})
    stale.body = "edited"
    stale.answer = None
    store.save(stale)
    got = store.get("M-1")
    assert got.state == "done" and got.answer == {"option_id": "go"} and got.body == "edited"
    assert got.created == created
    fresh = store.get("M-1")
    fresh.answer = None  # caller not stale: its answer is written
    store.save(fresh)
    assert store.get("M-1").answer is None


def test_write_nests_with_savepoints(store):
    store.save(Item(id="N-1", kind="ask", state="open", title="one"))
    with store.write():
        store.transition("N-1", "needs-owner", by="owner")
        with pytest.raises(KeyError):
            store.transition("missing", "done", by="owner")
        assert store.conn.in_transaction
    assert store.get("N-1").state == "needs-owner"
    with pytest.raises(RuntimeError):
        with store.write():
            store.transition("N-1", "blocked", by="owner")
            raise RuntimeError("abort")
    assert store.get("N-1").state == "needs-owner"


# -- Plan 4b Task 2: transition(expect_state=, expect_updated=) -------------------

def test_transition_expect_updated_conflict(store):
    from dragonos.store.store import Conflict
    store.save(Item(id="C-1", kind="ask", state="needs-owner", title="one"))
    current = store.get("C-1").updated
    before = (store.ledger_tail(100), len(store.events_since(0)))
    with pytest.raises(Conflict) as e:
        store.transition("C-1", "done", by="owner", expect_updated="2000-01-01T00:00:00Z")
    assert (e.value.field, e.value.actual) == ("updated", current)
    assert store.get("C-1").state == "needs-owner" and store.get("C-1").updated == current
    assert (store.ledger_tail(100), len(store.events_since(0))) == before
    item = store.transition("C-1", "done", by="owner", expect_updated=current,
                            expect_state="needs-owner")
    assert item.state == "done"


def test_transition_expect_state_conflict(store):
    from dragonos.store.store import Conflict
    store.save(Item(id="C-2", kind="ask", state="open", title="two"))
    before = store.ledger_tail(100)
    with pytest.raises(Conflict) as e:
        store.transition("C-2", "done", by="owner", expect_state="needs-owner")
    assert (e.value.field, e.value.actual) == ("state", "open")
    assert store.get("C-2").state == "open" and store.ledger_tail(100) == before


# -- follow-ups 0.10.1 item 12: save(expect_updated=) ------------------------------------------------------

def test_save_expect_updated_conflict(store):
    from dragonos.store.store import Conflict
    store.save(Item(id="C-9", kind="ask", state="open", title="one"))
    current = store.get("C-9").updated
    it = store.get("C-9")
    it.title = "two"
    with pytest.raises(Conflict) as e:
        store.save(it, expect_updated="stale")
    assert (e.value.field, e.value.actual) == ("updated", current)
    assert store.get("C-9").title == "one" and store.get("C-9").updated == current
    store.save(it, expect_updated=current)
    assert store.get("C-9").title == "two"


def test_ledger_latest_newest_row_per_key(tmp_path):
    """v0.18.0 planner: ``ledger_latest`` is the newest matching row per key; filters combine."""
    from dragonos.store.items import Item, Option
    store = Store(tmp_path / "store")
    store.save(Item(id="A-1", kind="ask", state="needs-owner", title="a", options=[Option("y", "Yes")]))
    store.transition("A-1", "done", by="owner", note="desk: y")
    store.ledger("A-1", by="adapter:github", note="github: merged abc")
    store.ledger_free("proj", by="owner", note="planner: paused")
    store.ledger_free("proj", by="owner", note="planner: resumed")
    rows = store.ledger_latest(by="owner", from_state="needs-owner")
    assert [(r["key"], r["to_state"], r["note"]) for r in rows] == [("A-1", "done", "desk: y")]
    assert [r["note"] for r in store.ledger_latest(note_prefix="github: merged")] == ["github: merged abc"]
    assert [r["note"] for r in store.ledger_latest(by="owner", note_prefix="planner: ")] == ["planner: resumed"]
    assert store.ledger_latest(note_prefix="planner: paused%") == []   # a prefix, never a LIKE pattern
    assert {r["key"] for r in store.ledger_latest()} == {"A-1", "proj"}
    assert set(rows[0]) == {"ts", "key", "from_state", "to_state", "by", "note"}


def test_ledger_latest_exact_notes_moved_and_change_marks(tmp_path):
    from dragonos.store.items import Item, Option
    store = Store(tmp_path / "store")
    before = store.change_marks()
    store.save(Item(id="A-1", kind="ask", state="needs-owner", title="a", options=[Option("y", "Yes")]))
    assert store.change_marks()[0] > before[0]
    store.ledger("A-1", by="owner", note="a note")                     # needs-owner -> needs-owner
    assert store.ledger_latest(by="owner", moved=True) == []
    store.transition("A-1", "done", by="owner", note="desk: y")
    assert [r["to_state"] for r in store.ledger_latest(by="owner", moved=True)] == ["done"]
    store.ledger_free("p", by="owner", note="planner: paused on phone")
    store.ledger_free("p", by="owner", note="planner: paused on phone, really")
    assert [r["note"] for r in store.ledger_latest(notes=("planner: paused on phone",))] == [
        "planner: paused on phone"]
    assert store.ledger_latest(notes=()) == []
    marks = store.change_marks()
    assert marks[1] >= 4 and store.change_marks() == marks
