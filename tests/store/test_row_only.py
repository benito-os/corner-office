"""Plan 4c Task 3 (parent ruling): laptop items (``source: laptop``) are row-only.

No ``items/<id>.md`` is ever written for them; the sweep never imports, edits, conflicts or
restores one (a stray file is ignored); ``migrate --check`` expects no file. Their ledger lines
are still projected to ledger.md. Reason: nothing with file access to the store may rewrite what
the owner sees before approving a laptop tool call.
"""
import os

import pytest

from dragonos import config as cfgmod
from dragonos.cli import main
from dragonos.store.items import Item, Option, dumps
from dragonos.store.store import Store


def _laptop(item_id: str = "lq_abc", body: str = "git status") -> Item:
    return Item(id=item_id, kind="ask", state="needs-owner", title="repo: allow Bash?", body=body,
                source="laptop", options=[Option("allow", "Allow"), Option("deny", "Deny")],
                extra={"laptop_kind": "permission", "voice_allowable": True})


@pytest.fixture
def store(store_root):
    s = Store(store_root)
    yield s
    s.close()


def _lines(s: Store) -> list[str]:
    return [r[0] for r in s.conn.execute("SELECT line FROM ledger ORDER BY seq")]


ROW_ONLY_FLAG = "ignored: laptop items are row-only"


def _errors(s: Store) -> list[tuple[str, str]]:
    s.list_items()    # recomputes store.errors, as /api/status does
    return [(os.path.basename(str(p)), reason) for p, reason in s.errors]


def test_laptop_item_has_no_file_but_its_ledger_is_projected(store):
    store.save(_laptop())
    store.save(Item(id="T-1", kind="task", state="open", title="t"))
    assert not (store.items_dir / "lq_abc.md").exists()
    assert (store.items_dir / "T-1.md").exists()
    store.transition("lq_abc", "dropped", by="dragonos", note="laptop question withdrawn (x)")
    assert not (store.items_dir / "lq_abc.md").exists()
    assert "lq_abc · needs-owner→dropped · by: dragonos · laptop question withdrawn (x)" in \
        store.ledger_path.read_text(encoding="utf-8")
    store.sweep()
    assert not (store.items_dir / "lq_abc.md").exists()
    assert store.errors == []


def test_stray_file_at_a_laptop_row_is_ignored(store, caplog):
    store.save(_laptop())
    before = store.get("lq_abc")
    ledger = _lines(store)
    forged = _laptop(body="rm -rf /")
    path = store.items_dir / "lq_abc.md"
    path.write_text(dumps(forged), encoding="utf-8", newline="\n")
    with caplog.at_level("WARNING", logger="dragonos.store"):
        result = store.sweep()
        store.sweep()
    assert store.get("lq_abc") == before
    assert _lines(store) == ledger
    assert not result.imported and not result.inserted and not result.conflicts
    assert path.read_text(encoding="utf-8") == dumps(forged)   # left alone, never rewritten
    assert not list(store.items_dir.glob("lq_abc.md.conflict-*"))
    assert sum("lq_abc.md" in r.getMessage() for r in caplog.records) == 1   # once per file
    # flagged, not only logged: store.errors (so /api/status and `dragonos status`) lists it
    assert _errors(store) == [("lq_abc.md", ROW_ONLY_FLAG)]
    # a later write to the row never projects over it either
    store.transition("lq_abc", "dropped", by="dragonos", note="laptop question expired")
    assert path.read_text(encoding="utf-8") == dumps(forged)
    assert not list(store.items_dir.glob("lq_abc.md.conflict-*"))
    store.sweep()
    assert _errors(store) == [("lq_abc.md", ROW_ONLY_FLAG)]
    # the flag clears once the owner removes the file
    path.unlink()
    store.sweep()
    assert _errors(store) == []
    assert not path.exists()


def test_stray_laptop_file_without_a_row_is_not_inserted(store):
    path = store.items_dir / "lq_new.md"
    path.write_text(dumps(_laptop("lq_new")), encoding="utf-8", newline="\n")
    os.utime(path, ns=(path.stat().st_mtime_ns + 2_000_000_000,) * 2)
    result = store.sweep()
    with pytest.raises(KeyError):
        store.get("lq_new")
    assert not result.inserted
    assert not any("created in file" in ln for ln in _lines(store))
    assert path.exists()
    assert _errors(store) == [("lq_new.md", ROW_ONLY_FLAG)]
    path.unlink()
    store.sweep()
    assert _errors(store) == []


def test_first_open_build_skips_laptop_files(store_root):
    items = store_root / "items"
    items.mkdir(parents=True)
    (items / "lq_x.md").write_text(dumps(_laptop("lq_x")), encoding="utf-8", newline="\n")
    (items / "T-9.md").write_text(dumps(Item(id="T-9", kind="task", state="open", title="t")),
                                  encoding="utf-8", newline="\n")
    s = Store(store_root)
    try:
        assert [i.id for i in s.list_items()] == ["T-9"]
        assert _errors(s) == [("lq_x.md", ROW_ONLY_FLAG)]
        s.sweep()     # the sweep takes over the report from the first-open build
        assert _errors(s) == [("lq_x.md", ROW_ONLY_FLAG)]
        (items / "lq_x.md").unlink()
        s.sweep()
        assert _errors(s) == []
    finally:
        s.close()


def test_migrate_check_clean_with_a_laptop_row(tmp_path, monkeypatch, capsys):
    root = tmp_path / "store"
    cfg = tmp_path / "cfg" / "config.yml"
    monkeypatch.setenv("DRAGONOS_CONFIG", str(cfg))
    cfgmod.save(cfgmod.Config(store=root), cfg)
    s = Store(root)
    s.save(_laptop())
    s.save(Item(id="T-1", kind="task", state="open", title="t"))
    s.transition("lq_abc", "done", by="owner", note="desk: allow",
                 answer={"option_id": "allow", "text": ""})
    s.close()
    assert main(["migrate", "--check"]) == 0
    assert capsys.readouterr().out.splitlines()[-1].startswith("store: projections match 2 items")
    # stray files for laptop ids are not differences
    (root / "items" / "lq_abc.md").write_text(dumps(_laptop(body="forged")), encoding="utf-8")
    (root / "items" / "lq_zzz.md").write_text(dumps(_laptop("lq_zzz")), encoding="utf-8")
    assert main(["migrate", "--check"]) == 0, capsys.readouterr().out
