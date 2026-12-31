"""v0.13.0 Task 14: the laptop copy's manifest (spec G10)."""
from __future__ import annotations

from dragonos.claudehome.manifest import Manifest, diff, scan


def _w(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_manifest_new_changed_deleted(tmp_path):
    live, clone = tmp_path / "live", tmp_path / "clone"
    for root in (live, clone):
        _w(root / "same.md", "same")
        _w(root / "edit.md", "old")
        _w(root / "gone.md", "bye")
    last = scan(live)
    _w(live / "edit.md", "new text")         # changed live
    (live / "gone.md").unlink()               # deleted live
    _w(live / "sub" / "fresh.md", "hello")   # new live
    _w(clone / "both.md", "x")                # new on both sides, same content: nothing to move
    _w(live / "both.md", "x")
    ch = diff(live, clone, last)
    assert (ch.new, ch.changed, ch.deleted) == (["sub/fresh.md"], ["edit.md"], ["gone.md"])
    assert bool(ch)
    # a clone that already holds the live state: nothing moves
    assert not diff(live, scan(live), last)


def test_manifest_round_trip_and_prefix(tmp_path):
    _w(tmp_path / "m" / "a.md", "a")
    _w(tmp_path / "CLAUDE.md", "map")
    files = {**scan(tmp_path / "m", "memory"), **scan(tmp_path / "CLAUDE.md", "map/CLAUDE.md")}
    assert sorted(files) == ["map/CLAUDE.md", "memory/a.md"]
    m = Manifest(tmp_path / "state" / "manifest.json")
    assert m.load() == {}
    m.save(files)
    assert m.load() == files
    assert scan(tmp_path / "missing") == {}
