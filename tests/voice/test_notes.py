"""Remark/ask classification (ported from Dragon tests/test_ux6_notes.py test_asks, test_remarks) and the
free-note file ``<store>/notes.md``."""
from __future__ import annotations

import re

import pytest

from dragonos.voice import notes


@pytest.mark.parametrize("said", ["explain", "Explain that.", "no", "what changed on this one", "why is it blue?",
                                  "can you explain the ring", "tell me more", "hmm", "is this the old one"])
def test_asks(said):
    assert notes.classify(said) == notes.ASK


@pytest.mark.parametrize("said", ["the tail is too long", "make the slashes thinner", "why not make it shorter",
                                  "can you make the dots rounder", "keep the old colour for the door",
                                  "remind me about the shed move", "and the dots rounder", "first thought"])
def test_remarks(said):
    assert notes.classify(said) == notes.REMARK


STAMP = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"


def test_append_free_note_format(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    p = notes.append_free_note(store, "remind me about the   shed move", notes.REMARK)
    assert p == store / "notes.md"
    notes.append_free_note(store, "what's `this`?", notes.ASK)
    raw = p.read_bytes()
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert text.startswith("# DragonOS TV notes\n")
    assert text.count("# DragonOS TV notes") == 1  # the header only on first use
    lines = [ln for ln in text.splitlines() if ln.startswith("- ")]
    assert len(lines) == 2
    assert re.fullmatch(rf'- {STAMP} · free · "remind me about the shed move"', lines[0])
    assert re.fullmatch(rf"- {STAMP} · free · \"what's 'this'\?\" · ask", lines[1])


def test_append_free_note_creates_the_store_folder(tmp_path):
    p = notes.append_free_note(tmp_path / "new-store", "first thought", notes.REMARK)
    assert p.is_file() and p.parent == tmp_path / "new-store"
