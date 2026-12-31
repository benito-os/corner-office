"""Queue stepping (Dragon ``_advance`` / ``_goto`` wrap rules, as pure functions)."""
from __future__ import annotations

from dragonos.voice.nav import goto_index, step_index

IDS = ["a", "b", "c"]


def test_step_wraps_forward_and_back():
    assert step_index(IDS, "a", 1) == 1
    assert step_index(IDS, "c", 1) == 0
    assert step_index(IDS, "a", -1) == 2
    assert step_index(IDS, "b", -1) == 0


def test_step_when_current_missing():
    assert step_index(IDS, None, 1) == 0
    assert step_index(IDS, None, -1) == 2
    assert step_index(IDS, "gone", 1) == 0
    assert step_index(IDS, "gone", -1) == 2


def test_step_single_item_or_empty_is_none():
    assert step_index(["a"], "a", 1) is None
    assert step_index(["a"], "a", -1) is None
    assert step_index([], None, 1) is None
    assert step_index(["a"], None, 1) == 0  # one item that is not shown yet


def test_goto_bounds():
    assert goto_index(1, 3) == 0
    assert goto_index(3, 3) == 2
    assert goto_index(0, 3) is None
    assert goto_index(4, 3) is None
    assert goto_index(-1, 3) is None
    assert goto_index(1, 0) is None
