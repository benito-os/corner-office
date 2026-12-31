"""VoiceEngine, the list hold (v0.12.2 G1): answers swiped on a phone or desk list are held UNDO_S, undoable by the
device that held them, committed by the tick or by close, and never reached by the TV's own hold, ``_last`` or undo.

Same harness as test_engine_voice (a real tmp Store with one-second stamps, a recording hub, a fake clock).
"""
from __future__ import annotations

import pytest

from dragonos.desk.answers import AnswerError
from dragonos.store.items import Item, Option
from dragonos.voice.undo import Held

from .laptop_items import file_laptop
from .test_engine_screen import file
from .test_engine_voice import card, h, lines, look, say, shown, start  # noqa: F401 - h is the fixture

PHONE = "phone-1"


def nonce(h, iid: str) -> str:
    return h.store.get(iid).updated


def hold(engine, h, iid: str, option: str = "approve", device: str = PHONE, via: str = "phone",
         group: str = "") -> Held:
    return engine.hold_answer(device, via, iid, option, nonce(h, iid), group)


def refused(fn, *args) -> AnswerError:
    with pytest.raises(AnswerError) as e:
        fn(*args)
    return e.value


def test_list_hold_commits_after_window(h):
    file(h.store, "T-1")
    engine = h.build()
    held = hold(engine, h, "T-1")
    assert (held.via, held.device, held.group, held.label) == ("phone", PHONE, "", "Approve")
    h.clock.now += 19.9
    engine.tick()
    assert h.store.get("T-1").state == "needs-owner"
    h.clock.now += 0.1
    engine.tick()
    assert h.store.get("T-1").state == "done"
    assert h.store.get("T-1").answer == {"option_id": "approve", "text": ""}
    assert "phone: approve" in lines(h, "T-1")[-1]
    assert engine.held_info(PHONE) == {}


def test_list_undo_inside_window_restores(h):
    file(h.store, "T-1")
    engine = h.build()
    before = nonce(h, "T-1")
    held = hold(engine, h, "T-1")
    h.clock.now += 5
    assert engine.undo_answer(PHONE, "T-1") is held
    assert engine.held_info(PHONE) == {}
    assert [q.id for q in engine.visible("tv")] == ["T-1"]
    h.clock.now += 30
    engine.tick()
    item = h.store.get("T-1")
    assert item.state == "needs-owner" and item.updated == before


def test_list_undo_late_409(h):
    file(h.store, "T-1")
    engine = h.build()
    hold(engine, h, "T-1")
    h.clock.now += 20
    engine.tick()
    e = refused(engine.undo_answer, PHONE, "T-1")
    assert (e.status, e.body) == (409, {"error": "too late"})
    assert h.store.get("T-1").state == "done"


def test_list_undo_past_window_before_the_tick_409(h):
    file(h.store, "T-1")
    engine = h.build()
    hold(engine, h, "T-1")
    h.clock.now += 20
    e = refused(engine.undo_answer, PHONE, "T-1")
    assert (e.status, e.body) == (409, {"error": "too late"})
    engine.tick()
    assert h.store.get("T-1").state == "done"


def test_undo_other_device_403(h):
    file(h.store, "T-1")
    engine = h.build()
    hold(engine, h, "T-1")
    e = refused(engine.undo_answer, "phone-2", "T-1")
    assert (e.status, e.body) == (403, {"error": "not yours"})
    assert set(engine.held_info(PHONE)) == {"T-1"}


def test_close_commits_list_holds(h):
    file(h.store, "T-1")
    engine = h.build()
    hold(engine, h, "T-1")
    h.clock.now += 3
    engine.close()
    assert h.store.get("T-1").state == "done"
    assert "phone: approve" in lines(h, "T-1")[-1]


def test_hold_after_close_is_refused(h):
    file(h.store, "T-1")
    engine = h.build()
    engine.close()
    e = refused(hold, engine, h, "T-1")
    assert e.status == 503
    assert h.store.get("T-1").state == "needs-owner"


def test_tv_undo_never_takes_a_list_hold(h):
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    other = "T-2" if first == "T-1" else "T-1"
    look(engine, s)
    assert say(engine, s, "ship it 1") == "answer"            # the TV holds ``first``
    hold(engine, h, other)                                      # the phone holds the other
    h.clock.now += 2
    assert say(engine, s, "undo") == "undo"
    info = engine.held_info(PHONE)
    assert set(info) == {other} and info[other]["mine"] is True
    assert [q.id for q in engine.visible("tv")] == [first]
    h.clock.now += 20
    engine.tick()
    assert h.store.get(first).state == "needs-owner"
    assert h.store.get(other).state == "done"


def test_list_undo_never_takes_a_tv_hold(h):
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    assert say(engine, s, "ship it 1") == "answer"
    e = refused(engine.undo_answer, PHONE, "T-1")
    assert (e.status, e.body) == (409, {"error": "too late"})
    info = engine.held_info(PHONE)
    assert info["T-1"]["mine"] is False and info["T-1"]["group"] == ""
    h.clock.now += 20
    engine.tick()
    assert h.store.get("T-1").state == "done"
    assert "tv: approve" in lines(h, "T-1")[-1]


def test_list_held_item_off_tv_visible(h):
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    hold(engine, h, first)
    assert first not in [q.id for q in engine.visible("tv")]
    assert shown(engine, s) != first
    assert engine.badge("tv")["count"] == 1


def test_held_info_ms_left_mine_and_group(h):
    file(h.store, "T-1")
    engine = h.build()
    hold(engine, h, "T-1", group="g-1")
    h.clock.now += 5
    assert engine.held_info(PHONE) == {"T-1": {"label": "Approve", "ms_left": 15000, "mine": True, "group": "g-1"}}
    assert engine.held_info("phone-2")["T-1"]["mine"] is False


def test_second_hold_replaces_the_first(h):
    file(h.store, "T-1")
    engine = h.build()
    hold(engine, h, "T-1")
    hold(engine, h, "T-1", "skip")
    h.clock.now += 20
    engine.tick()
    assert h.store.get("T-1").answer == {"option_id": "skip", "text": ""}


def test_hold_refuses_another_devices_list_hold(h):
    file(h.store, "T-1")
    engine = h.build()
    first = hold(engine, h, "T-1")
    e = refused(hold, engine, h, "T-1", "skip", "phone-2")
    assert (e.status, e.body["error"]) == (409, "held")
    info = engine.held_info(PHONE)
    assert info["T-1"]["mine"] is True and info["T-1"]["label"] == "Approve"
    assert engine.undo_answer(PHONE, "T-1") is first


def test_same_device_rehold_replaces(h):
    file(h.store, "T-1")
    engine = h.build()
    hold(engine, h, "T-1")
    second = hold(engine, h, "T-1", "skip")
    assert engine.held_info(PHONE)["T-1"]["label"] == "Skip"
    assert engine.undo_answer(PHONE, "T-1") is second


def test_hold_refuses_card_only(h):
    card(h.store, "C-1")
    engine = h.build()
    e = refused(hold, engine, h, "C-1")
    assert (e.status, e.body["error"]) == (409, "card-only")
    assert engine.held_info(PHONE) == {}


def test_hold_refuses_stale(h):
    file(h.store, "T-1")
    engine = h.build()
    old = nonce(h, "T-1")
    file(h.store, "T-1", body="edited")
    e = refused(engine.hold_answer, PHONE, "phone", "T-1", "approve", old)
    assert (e.status, e.body["error"]) == (409, "stale")
    assert engine.held_info(PHONE) == {}


def test_hold_refuses_not_found_and_not_answerable(h):
    file(h.store, "T-1")
    engine = h.build()
    e = refused(engine.hold_answer, PHONE, "phone", "T-9", "approve", None)
    assert (e.status, e.body["error"]) == (404, "not found")
    h.store.transition("T-1", "in-progress", by="owner")
    e = refused(hold, engine, h, "T-1")
    assert (e.status, e.body["error"]) == (409, "not answerable")


def test_hold_refuses_laptop_and_draft(h):
    file_laptop(h.store, "lq_1")
    h.store.save(Item(id="D-1", kind="task", state="needs-owner", title="NEW TASK", source="tv",
                      extra={"draft": True}, options=[Option("start", "Start"), Option("cancel", "Cancel")]))
    engine = h.build()
    e = refused(hold, engine, h, "lq_1", "allow")
    assert (e.status, e.body["error"]) == (409, "not holdable")
    e = refused(hold, engine, h, "D-1", "start")
    assert (e.status, e.body["error"]) == (409, "not holdable")
    assert engine.held_info(PHONE) == {}


def test_hold_refuses_text_and_unknown_option(h):
    file(h.store, "T-1")
    engine = h.build()
    assert refused(hold, engine, h, "T-1", "_text").status == 400
    assert refused(hold, engine, h, "T-1", "nope").status == 400
    assert engine.held_info(PHONE) == {}


def test_hold_refuses_a_tv_via_and_a_tv_held_item(h):
    file(h.store, "T-1")
    engine = h.build()
    assert refused(hold, engine, h, "T-1", "approve", PHONE, "tv").status == 400
    s = start(h, engine)
    look(engine, s)
    assert say(engine, s, "ship it 1") == "answer"
    e = refused(hold, engine, h, "T-1")
    assert (e.status, e.body["error"]) == (409, "held")


def test_list_commit_after_change_ledgers_not_applied(h):
    file(h.store, "T-1")
    engine = h.build()
    hold(engine, h, "T-1")
    h.store.transition("T-1", "in-progress", by="owner")
    h.clock.now += 20
    engine.tick()
    assert h.store.get("T-1").state == "in-progress"
    assert "phone answer approve not applied" in lines(h, "T-1")[-1]


def test_list_undo_after_a_later_answer_409_changed(h):
    """Fix wave 6: the phone holds, the desk card answers within the window; Undo must not say undone while the
    desk's answer stands. The item is re-read under the desk lock: changed -> the hold is dropped, 409 changed."""
    file(h.store, "T-1")
    engine = h.build()
    hold(engine, h, "T-1")
    h.store.transition("T-1", "done", by="owner")   # the desk card's answer
    h.clock.now += 5
    e = refused(engine.undo_answer, PHONE, "T-1")
    assert (e.status, e.body["error"]) == (409, "changed")
    assert engine.held_info(PHONE) == {}
    h.clock.now += 30
    engine.tick()
    assert h.store.get("T-1").state == "done"
    assert not any("phone answer" in line for line in lines(h, "T-1"))   # dropped, never committed


def test_list_undo_after_an_edit_409_changed(h):
    """Still needs-owner but a newer version than the hold's nonce: changed too."""
    file(h.store, "T-1")
    engine = h.build()
    hold(engine, h, "T-1")
    h.clock.now += 1
    item = h.store.get("T-1")
    item.title = "T-1 edited"
    h.store.save(item)
    assert h.store.get("T-1").updated != engine._list_hold.get("T-1").nonce
    e = refused(engine.undo_answer, PHONE, "T-1")
    assert (e.status, e.body["error"]) == (409, "changed")
    assert engine.held_info(PHONE) == {}


def test_hold_undo_and_commit_publish_change_frames(h):
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    h.hub.clear()

    def changes():
        return [f for s, f in h.hub.frames if s == "*" and f["type"] == "change"]

    hold(engine, h, "T-1")
    assert changes()[-1] == {"type": "change", "kind": "item", "key": "T-1", "state": "needs-owner"}
    engine.undo_answer(PHONE, "T-1")
    assert len(changes()) == 2
    hold(engine, h, "T-2")
    h.clock.now += 20
    engine.tick()
    assert changes()[-1] == {"type": "change", "kind": "item", "key": "T-2", "state": "done"}
