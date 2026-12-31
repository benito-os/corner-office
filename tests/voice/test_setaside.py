"""SetAside: card-only items one device set aside, bound to the item's nonce, kept in a private yml file."""
from __future__ import annotations

import yaml

from dragonos.voice.setaside import SetAside


def test_memory_only_add_and_ids():
    s = SetAside(None)
    s.add("T-1", "2026-10-29T12:00:00Z")
    assert s.ids({"T-1": "2026-10-29T12:00:00Z", "T-2": "x"}) == {"T-1"}


def test_file_shape_and_reload(tmp_path):
    p = tmp_path / "devices" / "tv.yml"
    s = SetAside(p)
    s.add("T-1", "2026-10-29T12:00:00Z")
    assert yaml.safe_load(p.read_text(encoding="utf-8")) == {"set_aside": {"T-1": "2026-10-29T12:00:00Z"}}
    again = SetAside(p)
    assert again.ids({"T-1": "2026-10-29T12:00:00Z"}) == {"T-1"}


def test_changed_nonce_drops_the_entry_and_rewrites_the_file(tmp_path):
    p = tmp_path / "devices" / "tv.yml"
    s = SetAside(p)
    s.add("T-1", "2026-10-29T12:00:00Z")
    s.add("T-2", "2026-10-29T12:00:01Z")
    assert s.ids({"T-1": "2026-10-29T13:00:00Z", "T-2": "2026-10-29T12:00:01Z"}) == {"T-2"}
    assert yaml.safe_load(p.read_text(encoding="utf-8")) == {"set_aside": {"T-2": "2026-10-29T12:00:01Z"}}


def test_an_item_gone_from_the_queue_is_dropped(tmp_path):
    p = tmp_path / "tv.yml"
    s = SetAside(p)
    s.add("T-1", "n1")
    assert s.ids({}) == set()
    assert yaml.safe_load(p.read_text(encoding="utf-8")) == {"set_aside": {}}


def test_no_nonce_is_kept_as_empty():
    s = SetAside(None)
    s.add("T-1", None)
    assert s.ids({"T-1": None}) == {"T-1"}
    assert s.ids({"T-1": "now-set"}) == set()


def test_unreadable_and_malformed_files_start_empty(tmp_path):
    bad = tmp_path / "bad.yml"
    bad.write_text("{not: [yaml", encoding="utf-8")
    assert SetAside(bad).ids({"T-1": "n"}) == set()
    odd = tmp_path / "odd.yml"
    odd.write_text("set_aside: [1, 2]\n", encoding="utf-8")
    assert SetAside(odd).ids({"T-1": "n"}) == set()
    mixed = tmp_path / "mixed.yml"
    mixed.write_text("set_aside: {T-1: n, 3: x, T-2: [1]}\n", encoding="utf-8")
    assert SetAside(mixed).ids({"T-1": "n", "T-2": "n"}) == {"T-1"}


def test_remove_drops_entry_and_saves(tmp_path):
    """v0.12.2 G2.1: a list's Later is taken back with ``remove``; the file no longer lists it; an unknown id is
    a no-op (the file is not rewritten)."""
    p = tmp_path / "devices" / "phone-1.yml"
    s = SetAside(p)
    s.add("T-1", "n1")
    s.add("T-2", "n2")
    s.remove("T-1")
    assert yaml.safe_load(p.read_text(encoding="utf-8")) == {"set_aside": {"T-2": "n2"}}
    assert SetAside(p).ids({"T-1": "n1", "T-2": "n2"}) == {"T-2"}
    before = p.stat().st_mtime_ns
    s.remove("nope")
    assert p.stat().st_mtime_ns == before
    assert s.ids({"T-1": "n1", "T-2": "n2"}) == {"T-2"}
