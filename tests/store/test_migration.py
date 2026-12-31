"""First-open build and `dragonos migrate --check` (storage design §5, Review Focus 5)."""
import shutil
from pathlib import Path

import pytest

from dragonos import config as cfgmod
from dragonos.cli import main
from dragonos.store.store import Store

FIXTURE = Path(__file__).parent / "fixtures" / "markdown_store"


@pytest.fixture
def fixture_store(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "store"
    shutil.copytree(FIXTURE, root)
    cfg = tmp_path / "cfg" / "config.yml"
    monkeypatch.setenv("DRAGONOS_CONFIG", str(cfg))
    cfgmod.save(cfgmod.Config(store=root), cfg)
    return root


def test_first_open_builds_once_and_reports_corrupt(tmp_path):
    root = tmp_path / "store"
    shutil.copytree(FIXTURE, root)
    bad = root / "items" / "BAD-1.md"
    bad.write_text("---\nid: BAD-1\n", encoding="utf-8")
    s = Store(root)
    assert s.built_from_files == (3, 5)
    assert [p.name for p, _ in s.errors] == ["BAD-1.md"]
    s.close()
    again = Store(root)
    try:
        assert again.built_from_files is None
        assert len(again.list_items()) == 3 and len(again.ledger_tail(100)) == 5
        again.sweep()
        assert [p.name for p, _ in again.errors] == ["BAD-1.md"]   # still reported, not fatal
        assert bad.read_text(encoding="utf-8") == "---\nid: BAD-1\n"
    finally:
        again.close()


def test_migrate_check_passes_after_build(fixture_store, capsys):
    root = fixture_store
    assert main(["migrate", "--check"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == \
        "store: projections match 3 items, 5 ledger lines"
    # A .conflict-* copy is the owner's to merge, not a mismatch.
    (root / "items" / "ORC-2.md.conflict-20261028T000000Z").write_text("x", encoding="utf-8")
    assert main(["migrate", "--check"]) == 0
    capsys.readouterr()

    path = root / "items" / "ORC-2.md"
    path.write_bytes(path.read_bytes() + b"hand edit\n")
    assert main(["migrate", "--check"]) == 1
    out = capsys.readouterr().out
    assert "ORC-2" in out and "ORC-3" not in out and "OPS-7" not in out
    assert "ledger.md" not in out
    assert out.splitlines()[-1] == "run dragonos status to import owner edits, then check again"

    with open(root / "ledger.md", "a", encoding="utf-8", newline="\n") as f:
        f.write("2026-10-28T00:00:00Z · ORC-2 · open→open · by: owner · forged\n")
    (root / "items" / "ORC-3.md").unlink()
    assert main(["migrate", "--check"]) == 1
    out = capsys.readouterr().out
    assert "ledger.md" in out and "ORC-2" in out and "ORC-3" in out
    assert "OPS-7" not in out


def test_card_at_round_trips_as_string(tmp_path):
    root = tmp_path / "store"
    shutil.copytree(FIXTURE, root)
    s = Store(root)
    try:
        card = s.get("ORC-2").extra["card"]
        assert isinstance(card["at"], str) and card["at"] == "2026-10-22T09:00:00+00:00"
        assert card["by"] == "orchestrator"
    finally:
        s.close()
