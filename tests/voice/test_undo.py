"""UndoHold: answers held for the undo window, taken back, due, flushed."""
from __future__ import annotations

from dragonos.voice.undo import Held, UndoHold


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_hold_records_every_field_and_the_time():
    c = Clock()
    u = UndoHold(20.0, clock=c)
    h = u.hold("T-1", "approve", "keep it short", "2026-10-29T12:00:00Z", "First thing", "Approve")
    assert isinstance(h, Held)
    assert (h.item_id, h.option_id, h.text, h.nonce, h.title, h.label, h.at) == (
        "T-1", "approve", "keep it short", "2026-10-29T12:00:00Z", "First thing", "Approve", 100.0)
    assert u.ids() == {"T-1"}


def test_take_last_is_the_most_recent_and_removes_it():
    c = Clock()
    u = UndoHold(clock=c)
    a = u.hold("T-1", "approve", "", None, "a", "Approve")
    c.now += 1
    b = u.hold("T-2", "skip", "", None, "b", "Skip")
    assert u.take_last() is b
    assert u.ids() == {"T-1"}
    assert u.take_last() is a
    assert u.take_last() is None


def test_due_after_the_window_only():
    c = Clock()
    u = UndoHold(20.0, clock=c)
    a = u.hold("T-1", "approve", "", None, "a", "Approve")
    c.now += 5
    b = u.hold("T-2", "approve", "", None, "b", "Approve")
    c.now += 14.9
    assert u.due() == []
    c.now += 0.1                 # T-1 is exactly 20 s old
    assert u.due() == [a]
    assert u.ids() == {"T-2"}
    c.now += 5
    assert u.due() == [b] and u.ids() == set()


def test_flush_returns_everything_oldest_first():
    c = Clock()
    u = UndoHold(clock=c)
    a = u.hold("T-1", "approve", "", None, "a", "Approve")
    b = u.hold("T-2", "approve", "", None, "b", "Approve")
    assert u.flush() == [a, b]
    assert u.flush() == [] and u.ids() == set()


def test_a_second_hold_on_one_item_replaces_the_first():
    c = Clock()
    u = UndoHold(clock=c)
    u.hold("T-1", "approve", "", None, "a", "Approve")
    c.now += 3
    b = u.hold("T-1", "skip", "", None, "a", "Skip")
    assert u.flush() == [b]


def test_default_window_is_twenty_seconds():
    assert UndoHold().window_s == 20.0


def test_take_removes_one_hold():
    c = Clock()
    u = UndoHold(clock=c)
    a = u.hold("a", "approve", "", None, "a", "Approve")
    u.hold("b", "approve", "", None, "b", "Approve")
    assert u.take("a") is a
    assert u.ids() == {"b"}
    assert u.take("x") is None


def test_held_defaults_are_the_tv():
    h = Held("T-1", "approve", "", None, "t", "Approve", 1.0)
    assert (h.via, h.device, h.group) == ("tv", "", "")
    u = UndoHold(clock=Clock())
    tv = u.hold("T-1", "approve", "", None, "t", "Approve")
    assert (tv.via, tv.device, tv.group) == ("tv", "", "")


def test_hold_carries_via_device_and_group():
    u = UndoHold(clock=Clock())
    h = u.hold("T-1", "approve", "", "n", "t", "Approve", via="phone", device="phone-1", group="g1")
    assert (h.via, h.device, h.group) == ("phone", "phone-1", "g1")
    assert u.get("T-1") is h and u.get("T-2") is None
    assert u.ids() == {"T-1"}
