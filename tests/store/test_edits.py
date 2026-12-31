"""Task 3 (Plan 4a): the sweep imports owner edits of items/*.md (storage design §4.4)."""
import os
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from dragonos.store import projection
from dragonos.store.items import Item, Option, dumps, loads
from dragonos.store.store import Store


@pytest.fixture
def store(store_root):
    s = Store(store_root)
    yield s
    s.close()


def _path(s: Store, item_id: str) -> Path:
    return s.items_dir / f"{item_id}.md"


def _edit(s: Store, item_id: str, text: str) -> None:
    """The owner saves the file in an editor: new bytes, and an mtime past the recorded one
    (a write within the filesystem's timestamp resolution must still count as an edit)."""
    path = _path(s, item_id)
    path.write_text(text, encoding="utf-8", newline="\n")
    row = s.conn.execute("SELECT file_mtime_ns FROM items WHERE id = ?", (item_id,)).fetchone()
    if row is not None and row[0] is not None:
        bumped = row[0] + 2_000_000_000
        os.utime(path, ns=(bumped, bumped))


def _lines(s: Store) -> list[str]:
    return [r[0] for r in s.conn.execute("SELECT line FROM ledger ORDER BY seq")]


def _recorded(s: Store, item_id: str):
    return tuple(s.conn.execute("SELECT file_mtime_ns, file_size FROM items WHERE id = ?",
                                (item_id,)).fetchone())


def _stat(path: Path):
    st = path.stat()
    return st.st_mtime_ns, st.st_size


def _names(s: Store) -> list[str]:
    return [p.name for p, _ in s.errors]


def test_edit_replaces_owner_fields_and_ledgers(store):
    store.save(Item(id="E-1", kind="ask", state="open", title="old title", body="old\n",
                    source="adapter:x", source_path="q.md"))
    before = store.get("E-1")
    top = store.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
    edited = loads(_path(store, "E-1").read_text(encoding="utf-8"))
    edited.title, edited.body = "new title", "new body\n"
    edited.options = [Option("a", "Yes", True)]
    edited.extra = {"note_key": "kept"}
    edited.created, edited.updated = "2001-01-01T00:00:00Z", "2001-01-01T00:00:00Z"
    edited.source = "forged"
    # The owner's own YAML style: a comment, which normalisation removes.
    _edit(store, "E-1", dumps(edited).replace("---\n", "---\n# mine\n", 1))

    result = store.sweep()

    assert result.imported == ["E-1"]
    assert result.conflicts == [] and result.inserted == [] and result.errors == []
    row = store.get("E-1")
    assert (row.title, row.body, row.extra) == ("new title", "new body\n", {"note_key": "kept"})
    assert row.options == [Option("a", "Yes", True)]
    assert row.created == before.created and row.updated != "2001-01-01T00:00:00Z"
    assert (row.source, row.source_path, row.state) == ("adapter:x", "q.md", "open")
    assert _lines(store)[-1].endswith("· E-1 · open→open · by: owner · edited in file")
    # Re-projected: normalised bytes, recorded stamp, nothing left to import.
    assert _path(store, "E-1").read_bytes() == dumps(row).encode("utf-8")
    assert _recorded(store, "E-1") == _stat(_path(store, "E-1"))
    assert [e.key for e in store.events_since(top)] == ["E-1", "E-1"]   # save + ledger
    n = len(_lines(store))
    again = store.sweep()
    assert again.imported == [] and len(_lines(store)) == n


def test_edit_state_change_goes_through_transition(store):
    store.save(Item(id="S-1", kind="ask", state="open", title="t"))
    item = store.get("S-1")
    item.state = "needs-owner"
    _edit(store, "S-1", dumps(item))

    assert store.sweep().imported == ["S-1"]
    assert store.get("S-1").state == "needs-owner"
    assert _lines(store)[-1].endswith("· S-1 · open→needs-owner · by: owner · edited in file")
    assert _path(store, "S-1").read_bytes() == dumps(store.get("S-1")).encode("utf-8")

    # An unknown state is refused: errors entry, row unchanged, file left for the owner.
    n = len(_lines(store))
    text = dumps(store.get("S-1")).replace("state: needs-owner", "state: finished")
    _edit(store, "S-1", text)
    result = store.sweep()
    assert result.imported == [] and [name for name, _ in result.errors] == ["S-1.md"]
    assert "S-1.md" in _names(store)
    assert store.get("S-1").state == "needs-owner" and len(_lines(store)) == n
    assert _path(store, "S-1").read_text(encoding="utf-8") == text


def test_edit_state_refused_by_transition_restores_the_row(store, monkeypatch):
    store.save(Item(id="S-2", kind="ask", state="open", title="t"))
    item = store.get("S-2")
    item.state, item.title = "done", "new"
    _edit(store, "S-2", dumps(item))
    real = Store.transition

    def refuse(self, item_id, to, **kw):
        if kw.get("note") == "edited in file":
            raise ValueError("refused")
        return real(self, item_id, to, **kw)
    monkeypatch.setattr(Store, "transition", refuse)

    result = store.sweep()
    assert result.imported == [] and [name for name, _ in result.errors] == ["S-2.md"]
    row = store.get("S-2")
    assert (row.state, row.title) == ("open", "t")       # the whole import rolled back
    assert _path(store, "S-2").read_bytes() == dumps(row).encode("utf-8")   # row wins


def test_edit_conflict_row_wins(store):
    store.save(Item(id="C-1", kind="ask", state="open", title="row title"))
    mine = store.get("C-1")
    mine.title = "owner title"
    owner_text = dumps(mine)
    _edit(store, "C-1", owner_text)
    # The row changes before the sweep sees the edit: the projection leaves the owner's file.
    store.transition("C-1", "needs-owner", by="orchestrator", note="asked")
    assert _path(store, "C-1").read_text(encoding="utf-8") == owner_text

    result = store.sweep()

    assert result.conflicts == ["C-1"] and result.imported == []
    row = store.get("C-1")
    assert (row.title, row.state) == ("row title", "needs-owner")
    copies = sorted(store.items_dir.glob("C-1.md.conflict-*"))
    assert len(copies) == 1
    stamp = copies[0].name[len("C-1.md.conflict-"):]
    assert len(stamp) == 16 and stamp[8] == "T" and stamp.endswith("Z")
    assert copies[0].read_text(encoding="utf-8") == owner_text
    assert _lines(store)[-1].endswith(
        f"· C-1 · needs-owner→needs-owner · by: dragonos · edit conflict: {copies[0].name}")
    assert _path(store, "C-1").read_bytes() == dumps(row).encode("utf-8")
    assert copies[0].name in _names(store)
    store.list_items()
    assert copies[0].name in _names(store)        # still shown until the owner merges
    n = len(_lines(store))
    again = store.sweep()
    assert again.conflicts == [] and len(_lines(store)) == n
    assert copies[0].read_text(encoding="utf-8") == owner_text   # never touched again


def test_new_file_inserts(store):
    text = dumps(Item(id="ORC-9", kind="task", state="open", title="from the editor",
                      body="by hand\n", created="2001-01-01T00:00:00Z"))
    _path(store, "ORC-9").write_text(text, encoding="utf-8", newline="\n")

    result = store.sweep()

    assert result.inserted == ["ORC-9"] and result.errors == []
    row = store.get("ORC-9")
    assert (row.title, row.body, row.state) == ("from the editor", "by hand\n", "open")
    assert row.created != "2001-01-01T00:00:00Z"
    assert _lines(store)[-1].endswith("· ORC-9 · open→open · by: owner · created in file")
    assert _path(store, "ORC-9").read_bytes() == dumps(row).encode("utf-8")
    assert _recorded(store, "ORC-9") == _stat(_path(store, "ORC-9"))


def test_new_file_with_a_counter_prefix_is_reported(store):
    store.next_id("ORC")
    _path(store, "ORC-9").write_text(
        dumps(Item(id="ORC-9", kind="task", state="open", title="t")), encoding="utf-8")
    result = store.sweep()
    assert result.inserted == [] and [name for name, _ in result.errors] == ["ORC-9.md"]
    assert store.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0


def test_bad_id_file_reported(store):
    path = store.items_dir / "bad id!.md"
    text = dumps(Item(id="bad id!", kind="ask", state="open", title="t"))
    path.write_text(text, encoding="utf-8")
    result = store.sweep()
    assert result.inserted == [] and [name for name, _ in result.errors] == ["bad id!.md"]
    assert "bad id!.md" in _names(store)
    assert store.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    assert path.read_text(encoding="utf-8") == text


def test_deleted_file_is_restored(store):
    store.save(Item(id="D-1", kind="ask", state="open", title="t"))
    _path(store, "D-1").unlink()

    result = store.sweep()

    assert result.reprojected == ["D-1"]
    assert _path(store, "D-1").read_bytes() == dumps(store.get("D-1")).encode("utf-8")
    assert _lines(store)[-1].endswith("· D-1 · open→open · by: dragonos · file restored")
    assert _recorded(store, "D-1") == _stat(_path(store, "D-1"))


def test_parse_error_leaves_file(store):
    store.save(Item(id="P-1", kind="ask", state="open", title="t"))
    before = store.get("P-1")
    broken = "---\nid: P-1\ntitle: [unclosed\n---\nbody\n"
    _edit(store, "P-1", broken)
    n = len(_lines(store))

    result = store.sweep()

    assert [name for name, _ in result.errors] == ["P-1.md"] and result.imported == []
    assert _path(store, "P-1").read_bytes() == broken.encode("utf-8")
    assert store.get("P-1") == before and len(_lines(store)) == n
    store.sweep()
    assert _names(store).count("P-1.md") == 1        # reported once, not once per sweep


def test_conflict_files_ignored(store):
    store.save(Item(id="A-1", kind="ask", state="open", title="row"))
    before = store.get("A-1")
    other = dumps(Item(id="A-1", kind="ask", state="done", title="conflict copy"))
    (store.items_dir / "A-1.md.conflict-20261028T000000Z").write_text(other, encoding="utf-8")
    (store.items_dir / "Z-1.md.conflict-20261028T000000Z").write_text(
        dumps(Item(id="Z-1", kind="ask", state="open", title="orphan")), encoding="utf-8")

    result = store.sweep()

    assert result.imported == result.inserted == result.conflicts == []
    assert store.get("A-1") == before
    assert [i.id for i in store.list_items()] == ["A-1"]
    assert (store.items_dir / "A-1.md.conflict-20261028T000000Z").read_text(
        encoding="utf-8") == other


@contextmanager
def _held(path: Path, monkeypatch):
    """An editor, antivirus or sync client holding the file: on Windows a real open handle
    (os.replace onto it fails), elsewhere a refusing replace for that path."""
    if sys.platform == "win32":
        handle = open(path, "rb")
        try:
            yield
        finally:
            handle.close()
        return
    real = projection.replace_with_retry

    def refuse(src, dst):
        if Path(dst) == path:
            raise PermissionError(13, "held by an editor", str(dst))
        return real(src, dst)
    with monkeypatch.context() as m:
        m.setattr(projection, "replace_with_retry", refuse)
        yield


def _copies(s: Store, item_id: str) -> list[Path]:
    return sorted(s.items_dir.glob(f"{item_id}.md.conflict-*"))


def _count(s: Store, text: str) -> int:
    return sum(text in line for line in _lines(s))


def test_new_row_keeps_rowless_file_as_conflict(store):
    path = _path(store, "ORC-9")
    owner_text = dumps(Item(id="ORC-9", kind="task", state="open", title="the owner's own",
                            body="by hand\n"))
    path.write_text(owner_text, encoding="utf-8", newline="\n")   # no row, never swept

    store.save(Item(id="ORC-9", kind="task", state="open", title="orchestrator item"))

    copies = _copies(store, "ORC-9")
    assert len(copies) == 1 and copies[0].read_text(encoding="utf-8") == owner_text
    assert _lines(store)[-1].endswith(
        f"· ORC-9 · open→open · by: dragonos · edit conflict: {copies[0].name}")
    assert path.read_bytes() == dumps(store.get("ORC-9")).encode("utf-8")
    assert copies[0].name in _names(store)
    n = len(_lines(store))
    again = store.sweep()
    assert again.conflicts == [] and len(_lines(store)) == n and len(_copies(store, "ORC-9")) == 1


def test_held_file_edit_is_imported_once(store, monkeypatch):
    store.save(Item(id="H-1", kind="ask", state="open", title="row"))
    path = _path(store, "H-1")
    mine = store.get("H-1")
    mine.title = "owner edit"
    _edit(store, "H-1", dumps(mine))

    with _held(path, monkeypatch):
        results = [store.sweep() for _ in range(3)]
        assert path in [p for p, _ in store.errors]          # the re-projection failed

    assert [r.imported for r in results] == [["H-1"], [], []]
    assert [r.conflicts for r in results] == [[], [], []]
    assert _count(store, "edited in file") == 1 and _count(store, "edit conflict") == 0
    assert _copies(store, "H-1") == []
    assert store.get("H-1").title == "owner edit"
    # Released: the next sweep's catch-up re-projects the row over the handled file.
    store.sweep()
    assert path.read_bytes() == dumps(store.get("H-1")).encode("utf-8")
    assert store.errors == []
    assert _count(store, "edited in file") == 1 and _count(store, "edit conflict") == 0


def test_held_file_conflict_is_kept_once(store, monkeypatch):
    store.save(Item(id="H-2", kind="ask", state="needs-owner", title="row"))
    path = _path(store, "H-2")
    owner_text = dumps(Item(id="H-2", kind="ask", state="needs-owner", title="owner edit",
                            body="x\n"))
    with _held(path, monkeypatch):
        store.transition("H-2", "done", by="owner", note="desk")   # projection fails: dirty
        _edit(store, "H-2", owner_text)                            # the owner saves in place
        results = [store.sweep() for _ in range(3)]

    assert [r.conflicts for r in results] == [["H-2"], [], []]
    copies = _copies(store, "H-2")
    assert len(copies) == 1 and copies[0].read_text(encoding="utf-8") == owner_text
    assert _count(store, "edit conflict") == 1
    store.sweep()
    assert path.read_bytes() == dumps(store.get("H-2")).encode("utf-8")
    assert store.get("H-2").state == "done"
    assert len(_copies(store, "H-2")) == 1 and _count(store, "edit conflict") == 1


def test_touched_file_is_not_a_conflict(store, monkeypatch):
    store.save(Item(id="T-1", kind="ask", state="open", title="t"))
    path = _path(store, "T-1")

    def touch():
        st = path.stat()
        os.utime(path, ns=(st.st_mtime_ns + 2_000_000_000, st.st_mtime_ns + 2_000_000_000))

    touch()                                     # antivirus or sync: same bytes, new mtime
    store.transition("T-1", "needs-owner", by="dragonos")
    assert path.read_bytes() == dumps(store.get("T-1")).encode("utf-8")

    with monkeypatch.context() as m:            # the projection is lost (a crash) ...
        m.setattr(Store, "_project_after_commit", lambda self, pending: None)
        store.transition("T-1", "done", by="dragonos")
    touch()                                     # ... then the old projection is touched
    result = store.sweep()

    assert result.conflicts == [] and result.imported == []
    assert _copies(store, "T-1") == [] and _count(store, "edit conflict") == 0
    assert path.read_bytes() == dumps(store.get("T-1")).encode("utf-8")
    assert store.get("T-1").state == "done"


def test_held_no_op_save_is_normalised_after_release(store, monkeypatch):
    store.save(Item(id="N-1", kind="ask", state="open", title="t"))
    path = _path(store, "N-1")
    # The owner saves without changing anything the row takes (a YAML comment).
    _edit(store, "N-1", dumps(store.get("N-1")).replace("---\n", "---\n# mine\n", 1))
    n = len(_lines(store))
    with _held(path, monkeypatch):
        first = store.sweep()
        assert first.conflicts == [] and first.imported == []
        assert path in [p for p, _ in store.errors]          # the normalisation failed
        store.sweep()
    assert len(_lines(store)) == n                           # no ledger line for a no-op
    result = store.sweep()                                   # released: retried, healed
    assert result.conflicts == [] and result.imported == []
    assert path.read_bytes() == dumps(store.get("N-1")).encode("utf-8")
    assert store.errors == [] and len(_lines(store)) == n
    assert _recorded(store, "N-1") == _stat(path)
    assert store.sweep() == projection.SweepResult()         # settled


def test_conflict_copy_is_not_repeated_after_a_failed_note(store, monkeypatch):
    store.save(Item(id="C-2", kind="ask", state="open", title="row title"))
    mine = store.get("C-2")
    mine.title = "owner title"
    owner_text = dumps(mine)
    _edit(store, "C-2", owner_text)
    store.transition("C-2", "needs-owner", by="orchestrator", note="asked")
    real = Store.ledger

    def fail(self, item_id, *, by, note):
        if note.startswith("edit conflict"):
            raise sqlite3.OperationalError("database is locked")
        return real(self, item_id, by=by, note=note)
    with monkeypatch.context() as m:
        m.setattr(Store, "ledger", fail)
        first = store.sweep()
    assert first.conflicts == [] and "C-2.md" in [name for name, _ in first.errors]
    assert len(_copies(store, "C-2")) == 1          # the copy was made, the note was not
    assert _path(store, "C-2").read_text(encoding="utf-8") == owner_text   # left alone

    second = store.sweep()

    assert second.conflicts == ["C-2"]
    copies = _copies(store, "C-2")
    assert len(copies) == 1 and copies[0].read_text(encoding="utf-8") == owner_text
    assert _count(store, "edit conflict") == 1
    assert _lines(store)[-1].endswith(f"edit conflict: {copies[0].name}")
    assert _path(store, "C-2").read_bytes() == dumps(store.get("C-2")).encode("utf-8")


def test_unchanged_files_are_skipped(store):
    store.save(Item(id="U-1", kind="ask", state="open", title="t"))
    n = len(_lines(store))
    result = store.sweep()
    assert result == projection.SweepResult()
    assert len(_lines(store)) == n


# -- Plan 5c Task 2 (B3, C16): the sweep stamps an owner card edit, and only that ---------------

_ORCH_AT = "2026-10-30T09:00:00+00:00"


def _carded(s: Store) -> Item:
    card = {"question": "Ship the docs?", "why": "they are ready", "by": "orchestrator",
            "at": _ORCH_AT,
            "options": [{"id": "a", "label": "Ship"}, {"id": "b", "label": "Wait"}]}
    s.save(Item(id="C-1", kind="ask", state="needs-owner", title="ship docs", body="b\n",
                source="orchestrator", options=[Option("a", "Ship", True), Option("b", "Wait")],
                extra={"card": card}))
    return s.get("C-1")


def test_sweep_owner_card_edit_stamps_owner(store):
    _carded(store)
    edited = loads(_path(store, "C-1").read_text(encoding="utf-8"))
    edited.extra["card"]["question"] = "Ship the docs today?"
    _edit(store, "C-1", dumps(edited))
    assert store.sweep().imported == ["C-1"]
    row = store.get("C-1")
    card = row.extra["card"]
    assert card["question"] == "Ship the docs today?" and card["by"] == "owner"
    assert isinstance(card["at"], str) and card["at"] != _ORCH_AT
    assert card["at"].endswith("+00:00") and "." not in card["at"]
    # the stamp survives the projection round trip as a string
    again = loads(_path(store, "C-1").read_text(encoding="utf-8"))
    assert again.extra["card"] == card and isinstance(again.extra["card"]["at"], str)


def test_sweep_other_field_edit_keeps_card_by(store):
    before = _carded(store)
    edited = loads(_path(store, "C-1").read_text(encoding="utf-8"))
    edited.title = "ship the docs now"
    _edit(store, "C-1", dumps(edited))
    assert store.sweep().imported == ["C-1"]
    row = store.get("C-1")
    assert row.title == "ship the docs now"
    assert row.extra["card"] == before.extra["card"]          # by orchestrator, at unchanged


def test_sweep_file_forging_by_and_at_keeps_row_stamp(store):
    before = _carded(store)
    edited = loads(_path(store, "C-1").read_text(encoding="utf-8"))
    edited.extra["card"]["by"] = "owner"
    edited.extra["card"]["at"] = "2001-01-01T00:00:00+00:00"
    edited.title = "retitled"
    _edit(store, "C-1", dumps(edited))
    store.sweep()
    assert store.get("C-1").extra["card"] == before.extra["card"]   # by/at are not content


def test_sweep_card_removed_in_file_is_removed(store):
    _carded(store)
    edited = loads(_path(store, "C-1").read_text(encoding="utf-8"))
    del edited.extra["card"]
    _edit(store, "C-1", dumps(edited))
    store.sweep()
    assert "card" not in store.get("C-1").extra


def test_sweep_owner_adds_card(store):
    store.save(Item(id="C-2", kind="ask", state="needs-owner", title="t", source="orchestrator",
                    options=[Option("a", "Ship")]))
    edited = loads(_path(store, "C-2").read_text(encoding="utf-8"))
    edited.extra["card"] = {"question": "Ship it?", "options": [{"id": "a", "label": "Ship"}]}
    _edit(store, "C-2", dumps(edited))
    store.sweep()
    card = store.get("C-2").extra["card"]
    assert card["by"] == "owner" and isinstance(card["at"], str) and card["question"] == "Ship it?"


_OLD = "2026-01-02T03:04:05Z"


def _backdate(s: Store, item_id: str) -> None:
    """The row's updated set to a past stamp (the clock has one-second resolution)."""
    with s.write() as conn:
        conn.execute("UPDATE items SET updated = ? WHERE id = ?", (_OLD, item_id))


def test_sweep_card_only_edit_keeps_updated(store):
    """R8b: an owner edit of extra.card alone is not a decision change: updated stays."""
    _carded(store)
    _backdate(store, "C-1")
    edited = loads(_path(store, "C-1").read_text(encoding="utf-8"))
    edited.extra["card"]["why"] = "the owner says so"
    _edit(store, "C-1", dumps(edited))
    assert store.sweep().imported == ["C-1"]
    row = store.get("C-1")
    assert row.extra["card"]["why"] == "the owner says so" and row.extra["card"]["by"] == "owner"
    assert row.updated == _OLD
    assert loads(_path(store, "C-1").read_text(encoding="utf-8")).updated == _OLD
    assert any("C-1" in ln and "edited in file" in ln for ln in store.ledger_tail(20))


def test_sweep_card_and_other_field_edit_bumps_updated(store):
    _carded(store)
    _backdate(store, "C-1")
    edited = loads(_path(store, "C-1").read_text(encoding="utf-8"))
    edited.extra["card"]["why"] = "the owner says so"
    edited.title = "ship the docs now"
    _edit(store, "C-1", dumps(edited))
    assert store.sweep().imported == ["C-1"]
    row = store.get("C-1")
    assert row.title == "ship the docs now" and row.updated != _OLD


def test_sweep_other_extra_key_edit_bumps_updated(store):
    _carded(store)
    _backdate(store, "C-1")
    edited = loads(_path(store, "C-1").read_text(encoding="utf-8"))
    edited.extra["pickup_line"] = "- ship it"
    _edit(store, "C-1", dumps(edited))
    assert store.sweep().imported == ["C-1"]
    assert store.get("C-1").updated != _OLD


def test_merge_card_is_pure_and_card_only():
    row = {"card": {"question": "q", "by": "orchestrator", "at": "x"}, "k": 1}
    same = {"card": {"question": "q", "by": "owner", "at": "y"}, "k": 2}
    assert projection._merge_card(row, same, "NOW") == {
        "card": {"question": "q", "by": "orchestrator", "at": "x"}, "k": 2}
    changed = {"card": {"question": "q2"}, "k": 2}
    out = projection._merge_card(row, changed, "NOW")
    assert out == {"card": {"question": "q2", "by": "owner", "at": "NOW"}, "k": 2}
    assert changed == {"card": {"question": "q2"}, "k": 2}          # inputs not mutated
    assert projection._merge_card(row, {"k": 2}, "NOW") == {"k": 2}
    assert projection._merge_card({}, {"card": "junk"}, "NOW") == {"card": "junk"}


# -- Plan 5e Task 5: set_extra ------------------------------------------

NOTE = {"branch": "dragon/X-1", "head": "abc", "host_from": "laptop",
        "written": "2026-10-31T09:00:00Z", "done": "d", "next": "n", "open": ""}


def test_set_extra_merges_saves_ledgers_and_projects(store):
    store.save(Item(id="X-1", kind="task", state="open", title="T", project="p",
                    extra={"needs": ["browser"]}))
    before = store.get("X-1").updated
    out = store.set_extra("X-1", {"handoff": NOTE, "unpushed": True}, by="dragonos")
    assert out.extra == {"needs": ["browser"], "handoff": NOTE, "unpushed": True}
    assert store.get("X-1").extra == out.extra
    assert store.get("X-1").updated == before          # not a decision change
    assert any(" · X-1 · open→open · by: dragonos · extra: handoff, unpushed" in ln
               for ln in _lines(store))
    on_disk = loads(_path(store, "X-1").read_text(encoding="utf-8"))
    assert on_disk.extra["handoff"] == NOTE and on_disk.extra["needs"] == ["browser"]


def test_set_extra_none_deletes_the_key(store):
    store.save(Item(id="X-1", kind="task", state="open", title="T", project="p",
                    extra={"unpushed": True, "needs": ["plotter"]}))
    out = store.set_extra("X-1", {"unpushed": None, "gone": None}, by="dragonos")
    assert out.extra == {"needs": ["plotter"]}
    assert "unpushed" not in loads(_path(store, "X-1").read_text(encoding="utf-8")).extra


def test_set_extra_missing_item_and_bad_actor(store):
    with pytest.raises(KeyError):
        store.set_extra("nope", {"handoff": NOTE}, by="dragonos")
    store.save(Item(id="X-1", kind="task", state="open", title="T", project="p"))
    with pytest.raises(ValueError):
        store.set_extra("X-1", {"handoff": NOTE}, by="laptop")
    with pytest.raises(ValueError, match="item fields: state"):
        store.set_extra("X-1", {"state": "done"}, by="dragonos")
    assert store.get("X-1").extra == {} and store.get("X-1").state == "open"
