"""VoiceEngine, screen half: queue from the store, screens, control, seen, choose, badge, idle, layout.

Driven directly with a real tmp Store, a recording hub double, a fake clock, an inline executor and
FakeSpeaker. Dragon cases (an earlier version) ported here are re-expressed on this harness; each
names its Dragon source in its docstring.
"""
from __future__ import annotations

import threading
from concurrent.futures import Future
from datetime import datetime

import pytest

from dragonos.config import VoiceConfig
from dragonos.desk.sessions import Session
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.voice.engine import EngineError, TvState, VoiceEngine
from dragonos.voice.readend import content_digest
from dragonos.voice.say import RECAP_S
from dragonos.voice.speech import FakeSpeaker

ALL_DONE = "That's everything for now."


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class InlineExecutor:
    def __init__(self) -> None:
        self.calls = 0

    def submit(self, fn, *args, **kwargs):
        self.calls += 1
        f: Future = Future()
        try:
            f.set_result(fn(*args, **kwargs))
        except Exception as e:  # noqa: BLE001
            f.set_exception(e)
        return f

    def shutdown(self, wait=True, cancel_futures=False):
        pass


class RecordingHub:
    """The EventHub surface the engine uses: send, add_listener; attach/detach/store_event fire them."""

    def __init__(self) -> None:
        self.frames: list[tuple[str, dict]] = []
        self.listeners: list[tuple] = []

    def add_listener(self, on_attach=None, on_detach=None, on_store_event=None):
        self.listeners.append((on_attach, on_detach, on_store_event))

    def send(self, session_id, frame):
        self.frames.append((session_id, frame))
        return len(self.frames)

    def broadcast(self, frame):
        self.frames.append(("*", frame))

    def attach(self, session, resync=True):
        for a, _, _ in self.listeners:
            if a:
                a(session, resync)

    def detach(self, session):
        for _, d, _ in self.listeners:
            if d:
                d(session)

    def store_event(self, event):
        for _, _, s in self.listeners:
            if s:
                s(event)

    def of(self, sid: str, kind: str | None = None) -> list[dict]:
        return [f for s, f in self.frames if s == sid and (kind is None or f["type"] == kind)]

    def types(self, sid: str) -> list[str]:
        return [f["type"] for f in self.of(sid)]

    def says(self, sid: str) -> list[str]:
        return [f["text"] for f in self.of(sid, "say")]

    def clear(self) -> None:
        self.frames.clear()


def tv(sid: str = "tv-1", device: str = "tv") -> Session:
    return Session(id=sid, device=device, kind="tv", mode="tv", created=0.0, seen_at=0.0)


def desk(sid: str = "desk-1") -> Session:
    return Session(id=sid, device="laptop", kind="desk", mode="desk", created=0.0, seen_at=0.0)


def file(store: Store, iid: str, title: str | None = None, body: str = "", klass: str | None = None,
         kind: str = "task") -> None:
    store.save(Item(id=iid, kind=kind, state="needs-owner", title=title or f"Thing {iid}", body=body,
                    klass=klass, options=[Option("approve", "Approve", True), Option("skip", "Skip")]))


@pytest.fixture
def h(tmp_path):
    store = Store(tmp_path / "store")
    hub = RecordingHub()
    clock = FakeClock()
    wall = {"now": datetime(2026, 10, 29, 12, 0)}
    made = []

    def build(vcfg: VoiceConfig | None = None) -> VoiceEngine:
        engine = VoiceEngine(store, hub, vcfg or VoiceConfig(), desk_lock=threading.Lock(),
                             speaker=FakeSpeaker(), clock=clock, wallclock=lambda: wall["now"],
                             executor=InlineExecutor())
        made.append(engine)
        return engine

    class H:
        pass

    x = H()
    x.store, x.hub, x.clock, x.wall, x.build = store, hub, clock, wall, build
    yield x
    for e in made:
        e.close()
    store.close()


def ids(engine: VoiceEngine, device: str = "tv") -> list[str]:
    return [q.id for q in engine.visible(device)]


def open_session(h, engine, session=None):
    """attach + star, then forget the frames (Dragon's owner_session)."""
    s = session or tv()
    h.hub.attach(s, True)
    engine.control(s, "star")
    h.hub.clear()
    return s


# --- the brief's cases -----------------------------------------------------------------------------------


def test_attach_sends_config_then_front_question(h):
    file(h.store, "T-1", "First thing")
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    frames = h.hub.of(s.id)
    assert [f["type"] for f in frames] == ["config", "question", "queue"]
    assert frames[0] == {"type": "config", "phrase": "ship it"}
    q = frames[1]
    assert q["question"]["id"] == "T-1" and q["show_seq"] == 1 and "label" not in q   # 5c B7
    assert q["question"]["meta"]["kind"] == "task" and q["question"]["title"] == "First thing"
    assert q["question"]["hint"] == 'say "ship it" and the number · "later" puts it away · "help"'
    assert q["digest"] == content_digest(engine.visible("tv")[0])
    assert frames[2]["current"] == "T-1"
    assert frames[2]["items"] == [{"id": "T-1", "source": "routine", "title": "First thing", "label": "TASK"}]


def test_star_opens_session_and_recaps_once(h):
    file(h.store, "T-1", "First thing")
    file(h.store, "T-2", "Second thing")
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    front = engine.visible("tv")[0]
    h.hub.clear()
    engine.control(s, "star")
    assert h.hub.types(s.id) == ["question", "queue", "say"]
    assert h.hub.says(s.id) == [f"2 waiting. First: {front.title}."]
    assert engine.state(s.id).session_live
    h.hub.clear()
    h.clock.now += 30
    engine.control(s, "blank")
    engine.control(s, "star")       # reopened inside RECAP_S: no second recap
    assert h.hub.says(s.id) == []
    h.clock.now += RECAP_S
    engine.control(s, "blank")
    engine.control(s, "star")
    assert h.hub.says(s.id) == [f"2 waiting. First: {front.title}."]


def test_next_previous_wrap_and_goto(h):
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    first, second = ids(engine)
    s = open_session(h, engine)
    engine.control(s, "previous")       # UP from the first wraps to the last
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == second
    engine.control(s, "next")           # DOWN from the last wraps to the first
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == first
    engine.control(s, "goto", 2)
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == second
    h.hub.clear()
    engine.control(s, "goto", 5)
    assert h.hub.of(s.id) == [{"type": "say", "text": "There's no item 5.", "wav_b64": h.hub.of(s.id)[0]["wav_b64"]}]
    assert engine.state(s.id).shown == second


def test_later_past_last_says_all_done_and_marks(h):
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "later")
    assert h.hub.types(s.id) == ["say", "screen", "queue"]
    assert h.hub.says(s.id) == [ALL_DONE]
    assert h.hub.of(s.id, "screen") == [{"type": "screen", "state": "mark"}]
    assert not engine.state(s.id).session_live


def test_blank_wipes_black_and_ends_session(h):
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "blank")
    assert h.hub.types(s.id) == ["wipe", "screen", "queue"]
    assert h.hub.of(s.id, "screen") == [{"type": "screen", "state": "black"}]
    assert h.hub.of(s.id, "queue")[0]["current"] is None
    st = engine.state(s.id)
    assert not st.session_live and st.shown is None and st.last == "T-1"


def test_idle_wipe_mark_when_waiting_black_when_empty(h):
    file(h.store, "T-1")
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)            # shown, no session: idle_s
    h.hub.clear()
    h.clock.now += 59
    engine.tick()
    assert h.hub.of(s.id) == []
    h.clock.now += 2
    engine.tick()
    assert h.hub.types(s.id) == ["wipe", "screen", "queue"]
    assert h.hub.of(s.id, "screen") == [{"type": "screen", "state": "mark"}]
    h.hub.clear()
    h.clock.now += 100
    engine.tick()                     # once per idle period
    assert h.hub.of(s.id) == []
    assert ids(engine) == ["T-1"]     # the wipe clears the screen, not the queue

    engine.control(s, "star")         # a live session showing a card: idle_reading_s
    h.hub.clear()
    h.clock.now += 61
    engine.tick()
    assert h.hub.of(s.id) == []
    h.clock.now += 120
    engine.tick()
    assert h.hub.of(s.id, "screen") == [{"type": "screen", "state": "mark"}]
    assert not engine.state(s.id).session_live


def test_idle_wipe_black_when_nothing_waits(h):
    """Dragon test_ux10_reopen::test_idle_with_nothing_shown_is_60s_and_black."""
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    engine.control(s, "star")
    assert h.hub.of(s.id, "screen")[-1] == {"type": "screen", "state": "pending", "live": True}
    h.hub.clear()
    h.clock.now += 61
    engine.tick()
    assert h.hub.types(s.id)[:2] == ["wipe", "screen"]
    assert h.hub.of(s.id, "screen") == [{"type": "screen", "state": "black"}]


def test_arrival_banner_every_time_line_rate_limited(h):
    file(h.store, "T-1", "First thing")
    engine = h.build()
    s = open_session(h, engine)
    file(h.store, "T-2", "Second thing")
    engine.refresh()
    assert h.hub.types(s.id) == ["queue", "notice", "say"]       # strip first, then the banner
    assert h.hub.of(s.id, "queue")[0]["current"] == "T-1"
    assert h.hub.of(s.id, "notice") == [{"type": "notice", "text": "TASK · Second thing"}]
    assert h.hub.says(s.id) == ["New item: Second thing."]
    h.hub.clear()
    h.clock.now += 5
    file(h.store, "T-3", "Third thing")
    engine.refresh()
    assert h.hub.of(s.id, "notice") == [{"type": "notice", "text": "TASK · Third thing"}]
    assert h.hub.says(s.id) == []                                  # spoken line rate-limited, banner not
    assert engine.state(s.id).shown == "T-1"                       # never interrupts the current item
    h.hub.clear()
    h.clock.now += 20
    file(h.store, "T-4", "Fourth thing")
    engine.refresh()
    assert h.hub.says(s.id) == ["New item: Fourth thing."]


def test_quiet_hours_no_wake_no_speech(h):
    """Also Dragon test_ux12_deny_only::test_quiet_hours_no_wake_no_speech_but_strip_and_badge and
    ::test_quiet_hours_live_session_sees_item_silently (store items in place of laptop prompts)."""
    h.wall["now"] = datetime(2026, 10, 29, 23, 0)
    engine = h.build(VoiceConfig(quiet_hours="22:00-07:00"))
    dark = tv("tv-dark")
    h.hub.attach(dark, True)                       # connected, no owner session
    live = tv("tv-live", device="tv2")
    h.hub.attach(live, True)
    engine.control(live, "star")
    engine.control(live, "later")                  # all clear, session ends (the 2 a.m. TV)
    h.hub.clear()
    h.clock.now += 10
    file(h.store, "T-1", "First thing")
    engine.refresh()
    for s in (dark, live):
        assert h.hub.of(s.id, "question") == [] and h.hub.says(s.id) == []
        assert h.hub.of(s.id, "queue")[-1]["current"] is None
        assert [i["id"] for i in h.hub.of(s.id, "queue")[-1]["items"]] == ["T-1"]
    assert engine.badge("tv")["count"] == 1
    # a live session sees a new item silently: banner, no line
    engine.control(live, "star")
    h.hub.clear()
    h.clock.now += 60
    file(h.store, "T-2", "Second thing")
    engine.refresh()
    assert h.hub.of(live.id, "notice") == [{"type": "notice", "text": "TASK · Second thing"}]
    assert h.hub.says(live.id) == []


def test_outside_quiet_hours_a_new_item_still_wakes(h):
    """Dragon test_ux12_deny_only::test_outside_quiet_hours_a_new_item_still_wakes and test_clear_relay::
    test_new_item_wakes_clear_with_banner_and_spoken_line."""
    h.wall["now"] = datetime(2026, 10, 29, 20, 0)
    engine = h.build(VoiceConfig(quiet_hours="22:30-07:00"))
    s = open_session(h, engine)
    engine.control(s, "later")                     # nothing left: clear, session ends
    assert h.hub.of(s.id, "screen")[-1] == {"type": "screen", "state": "clear", "live": False}
    h.hub.clear()
    h.clock.now += 10                              # the all-done line has finished playing
    file(h.store, "T-1", "First thing")
    engine.refresh()
    assert h.hub.types(s.id) == ["question", "queue", "notice", "say"]
    assert h.hub.of(s.id, "notice")[0]["text"] == "TASK · First thing"
    assert h.hub.says(s.id) == ["New item: First thing."]


def test_desk_answer_while_shown_moves_on(h):
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    first, second = ids(engine)
    s = open_session(h, engine)
    h.store.transition(first, "done", by="owner", note="desk: approve")
    h.hub.store_event(type("E", (), {"kind": "item", "key": first, "payload": {"state": "done"}})())
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == second
    assert ids(engine) == [second]
    h.hub.clear()
    h.store.transition(second, "done", by="owner", note="desk: approve")
    engine.refresh()
    assert h.hub.types(s.id) == ["wipe", "screen", "queue"]
    assert h.hub.of(s.id, "screen") == [{"type": "screen", "state": "black"}]
    assert engine.state(s.id).shown is None and engine.state(s.id).seen == {}


def test_ledger_event_does_not_refresh(h):
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    h.store.transition("T-1", "done", by="owner", note="desk: approve")
    h.hub.store_event(type("E", (), {"kind": "ledger", "key": "T-1", "payload": {}})())
    assert h.hub.of(s.id) == [] and ids(engine) == ["T-1"]


def test_edit_while_shown_reshows(h):
    file(h.store, "T-1", body="rename it")
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    seq, digest = st.show_seq, st.shown_digest
    engine.seen(s, "T-1", seq)
    q = engine.visible("tv")[0]
    assert not engine._unread(st, q, "approve", h.clock())
    file(h.store, "T-1", body="rename it AND delete it")
    engine.refresh()
    frame = h.hub.of(s.id, "question")[-1]
    assert frame["question"]["id"] == "T-1" and frame["show_seq"] == seq + 1
    assert frame["digest"] != digest and "AND delete" in frame["question"]["body"]
    new_q = engine.visible("tv")[0]
    assert engine._unread(st, new_q, "approve", h.clock())        # read the old text, not this one
    engine.seen(s, "T-1", seq)                                     # the old screen's seen no longer counts
    assert engine._unread(st, new_q, "approve", h.clock())
    engine.seen(s, "T-1", seq + 1)
    assert not engine._unread(st, new_q, "approve", h.clock())


def test_same_content_refresh_does_not_reshow(h):
    file(h.store, "T-1", body="same")
    engine = h.build()
    s = open_session(h, engine)
    engine.refresh()
    assert h.hub.of(s.id, "question") == []


def test_seen_end_stale_seq_ignored(h):
    """Also Dragon test_scroll::test_stale_seen_end_is_ignored."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    first, second = ids(engine)
    s = open_session(h, engine)
    st = engine.state(s.id)
    engine.seen(s, second, st.show_seq)            # not the card on screen
    engine.seen(s, first, st.show_seq - 1)         # an older screen
    assert st.seen == {}
    q = engine.visible("tv")[0]
    assert engine._unread(st, q, "approve", h.clock())
    with pytest.raises(ValueError):
        engine.seen(s, first, "1")
    with pytest.raises(ValueError):
        engine.seen(s, first, True)
    engine.seen(s, first, st.show_seq)
    at = st.seen[first][1]
    h.clock.now += 5
    engine.seen(s, first, st.show_seq)             # a re-sent seen keeps the first time
    assert st.seen[first][1] == at


def test_choose_says_the_words(h):
    file(h.store, "T-1", "Code thing")
    file(h.store, "T-2", "Money thing", klass="money")
    engine = h.build()
    s = open_session(h, engine)
    engine.choose(s, "T-1", "approve")
    engine.choose(s, "T-2", "approve")
    assert h.hub.says(s.id) == ["To choose that, say: ship it 1.",              # 5c: the chip number
                                "This one can't be approved by voice. Say approve and I'll note that you'd choose it."]
    assert engine.selected == {"T-1": "approve", "T-2": "approve"}       # selection only
    with pytest.raises(EngineError) as e:
        engine.choose(s, "T-9", "approve")
    assert (e.value.status, e.value.body) == (404, {"error": "unknown item"})
    with pytest.raises(EngineError) as e:
        engine.choose(s, "T-1", "nope")
    assert (e.value.status, e.value.body) == (404, {"error": "unknown option"})
    assert h.store.get("T-1").state == "needs-owner"


def test_choose_uses_the_configured_phrase(h):
    file(h.store, "T-1")
    engine = h.build(VoiceConfig(phrase="make it so"))
    s = open_session(h, engine)
    engine.choose(s, "T-1", "skip")
    assert h.hub.says(s.id) == ["To choose that, say: make it so 2."]


def test_regular_layout_and_idle_fallback(h):
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    seq = st.show_seq
    engine.control(s, "regular")
    assert h.hub.types(s.id) == ["layout", "queue"]
    assert h.hub.of(s.id, "layout") == [{"type": "layout", "name": "regular"}]
    assert st.layout == "regular" and st.shown is None and st.show_seq == seq + 1
    assert h.hub.of(s.id, "queue")[0]["current"] is None
    h.hub.clear()
    h.clock.now += 61
    engine.tick()                                   # idle wipe: back to quiet
    assert h.hub.types(s.id)[:3] == ["layout", "wipe", "screen"]
    assert h.hub.of(s.id, "layout") == [{"type": "layout", "name": "quiet"}]
    assert st.layout == "quiet"
    engine.control(s, "regular")
    h.hub.clear()
    engine.control(s, "goto", 1)                    # any show leaves regular first
    assert h.hub.types(s.id) == ["layout", "question", "queue"]
    assert h.hub.of(s.id, "layout") == [{"type": "layout", "name": "quiet"}]
    h.hub.clear()
    engine.control(s, "next")                       # already quiet: no layout frame
    assert "layout" not in h.hub.types(s.id)


def test_quiet_control_leaves_regular_once(h):
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "quiet")
    assert h.hub.of(s.id, "layout") == []
    engine.control(s, "regular")
    h.hub.clear()
    engine.control(s, "quiet")
    assert h.hub.of(s.id, "layout") == [{"type": "layout", "name": "quiet"}]
    assert engine.state(s.id).layout == "quiet"


def test_desk_sessions_get_no_voice_frames(h):
    file(h.store, "T-1")
    engine = h.build()
    d = desk()
    h.hub.attach(d, True)
    engine.control(d, "star")
    engine.seen(d, "T-1", 1)
    engine.choose(d, "T-1", "approve")
    file(h.store, "T-2")
    engine.refresh()
    h.clock.now += 1000
    engine.tick()
    h.hub.detach(d)
    assert h.hub.of(d.id) == []
    assert engine.state(d.id) is None


def test_notices_stay_off_the_tv(h):
    """v0.14.6: a notice (a flag whose one option is a recommended "Seen") is not in the TV
    queue, so not on the strip, the badge or the open recap; a major one-option flag still is."""
    file(h.store, "T-1", "Real decision")
    h.store.save(Item(id="N-1", kind="flag", state="needs-owner", title="Routine ran late",
                      options=[Option("seen", "Seen", True)]))
    h.store.save(Item(id="M-1", kind="flag", state="needs-owner", title="Box disk full", major=True,
                      options=[Option("seen", "Seen", True)]))
    engine = h.build()
    assert sorted(ids(engine)) == ["M-1", "T-1"]
    assert engine.badge("tv")["count"] == 2
    s = tv()
    h.hub.attach(s, True)
    h.hub.clear()
    engine.control(s, "star")
    assert h.hub.says(s.id)[0].startswith("2 waiting.")
    assert all(i["id"] != "N-1" for i in h.hub.of(s.id, "queue")[-1]["items"])


def test_badge_shape(h):
    engine = h.build()
    assert engine.badge("tv") == {"count": 0, "source": "", "title": ""}
    file(h.store, "T-1", "A very long title " * 6)
    file(h.store, "T-2")
    engine.refresh()
    out = engine.badge("tv")
    front = engine.visible("tv")[0]
    assert out["count"] == 2 and out["source"] == "TASK"
    assert len(out["title"]) <= 60 and out["title"] == (front.title if len(front.title) <= 60 else out["title"])


def test_visible_hooks_hide_held_and_set_aside(h, monkeypatch):
    """Task 5 fills the two hooks; the queue frame, the badge and navigation all go through visible()."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    first, second = ids(engine)
    monkeypatch.setattr(engine, "_held_ids", lambda: {first})
    assert ids(engine) == [second] and engine.badge("tv")["count"] == 1
    monkeypatch.setattr(engine, "_held_ids", lambda: set())
    monkeypatch.setattr(engine, "_set_aside_ids", lambda device: {second} if device == "tv" else set())
    assert ids(engine) == [first] and ids(engine, "other") == [first, second]


def test_speech_runs_on_the_executor_and_sets_say_until(h):
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    calls = engine._executor.calls
    engine.control(s, "goto", 9)
    assert engine._executor.calls == calls + 1
    say = h.hub.of(s.id, "say")[0]
    assert say["wav_b64"] != ""                    # FakeSpeaker's silent WAV header
    assert engine.state(s.id).say_until > h.clock()


def test_tts_off_is_caption_only(h):
    file(h.store, "T-1")
    engine = h.build(VoiceConfig(tts=False))
    s = open_session(h, engine)
    engine.control(s, "goto", 9)
    assert h.hub.of(s.id, "say") == [{"type": "say", "text": "There's no item 9.", "wav_b64": ""}]


def test_speech_never_runs_under_the_engine_lock(h):
    file(h.store, "T-1")
    engine = h.build()
    seen = []

    class Probe:
        def synthesize(self, text):
            seen.append(engine._lock._is_owned())
            return b""

    engine.speaker = Probe()
    s = open_session(h, engine)                     # the recap is spoken too
    engine.control(s, "goto", 9)
    assert seen == [False, False]


def test_detach_ends_the_session_and_reattach_shows_the_front(h):
    """Dragon test_server::test_reconnect_resends_pending_question; test_ux9::
    test_reconnect_then_utterance_is_not_refused (its screen half: a new stream shows the item again)."""
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    h.hub.detach(s)
    assert engine.state(s.id) is None
    h.hub.attach(s, False)                          # replayed from the ring: no config, the front again
    assert h.hub.types(s.id) == ["question", "queue"]
    assert not engine.state(s.id).session_live


def test_replay_attach_with_a_live_screen_sends_nothing(h):
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    h.hub.attach(s, False)                          # a second tab replaced the stream; state kept
    assert h.hub.of(s.id) == [] and engine.state(s.id).session_live


def test_start_and_close_run_the_tick_thread(h):
    engine = h.build()
    engine.start()
    assert engine._thread is not None and engine._thread.is_alive()
    engine.close()
    assert not engine._thread.is_alive()
    engine.close()                                  # idempotent


def test_tvstate_set_shown_and_end_session():
    st = TvState()
    st.set_shown(None, 5.0)
    assert st.show_seq == 0                         # None over None does not bump
    st.set_shown("A", 5.0)
    assert (st.shown, st.last, st.show_seq, st.shown_at) == ("A", "A", 1, 5.0)
    st.set_shown("A", 9.0)                          # same id: the dwell clock keeps running
    assert (st.show_seq, st.shown_at) == (2, 5.0)
    st.set_shown("B", 9.0)
    assert st.shown_at == 9.0
    st.session_live, st.clear = True, True
    st.seen["B"] = ("d", 1.0)
    st.end_session()
    assert (st.session_live, st.clear, st.shown, st.last, st.seen, st.epoch) == (False, False, None, "B", {}, 1)
    assert st.layout == "quiet"


# --- Dragon test_server.py --------------------------------------------------------------------------------


def test_queued_question_sent_after_hello(h):
    """Dragon test_server::test_queued_question_sent_after_hello (the nonce is the item's updated stamp)."""
    file(h.store, "T-1")
    h.build()
    s = tv()
    h.hub.attach(s, True)
    q = h.hub.of(s.id, "question")[0]["question"]
    assert q["id"] == "T-1" and q["nonce"] == h.store.get("T-1").updated


def test_enqueue_while_connected_pushes_question(h):
    """Dragon test_server::test_enqueue_while_connected_pushes_question."""
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    assert h.hub.of(s.id, "queue") == [{"type": "queue", "items": [], "current": None}]
    file(h.store, "T-1")
    engine.refresh()
    assert h.hub.of(s.id, "question")[0]["question"]["id"] == "T-1"


def test_star_keeps_shown_question(h):
    """Dragon test_server::test_star_keeps_shown_question and ::test_star_resends_shown_question_when_session_live
    (screen half: star re-sends the card, never a wipe)."""
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "star")
    assert h.hub.types(s.id) == ["question", "queue"]
    assert h.hub.of(s.id, "question")[0]["question"]["id"] == "T-1"


def test_blank_unbinds_and_star_reshows(h):
    """Dragon test_server::test_blank_ends_session_and_unbinds_question (screen half; the spoken words over black
    are Task 5) and ::test_blank_sends_wipe_and_black."""
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "blank")
    assert engine.state(s.id).shown is None
    h.hub.clear()
    engine.control(s, "star")
    assert h.hub.of(s.id, "question")[0]["question"]["id"] == "T-1"
    assert engine.state(s.id).session_live


def test_blank_without_session_still_wipes(h):
    """Dragon test_server::test_blank_sends_wipe_and_black (hello only, no star)."""
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    h.hub.clear()
    engine.control(s, "blank")
    assert h.hub.types(s.id)[:2] == ["wipe", "screen"]
    assert h.hub.of(s.id, "screen")[0]["state"] == "black"


def test_idle_wipe_ends_session(h):
    """Dragon test_server::test_idle_wipe_ends_session and ::test_idle_wipe_sends_mark_while_items_wait."""
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    h.clock.now += 181
    engine.tick()
    assert h.hub.types(s.id)[:2] == ["wipe", "screen"]
    assert h.hub.of(s.id, "screen")[0]["state"] == "mark"
    st = engine.state(s.id)
    assert not st.session_live and st.shown is None


def test_later_with_nothing_left_shows_clear_and_ends_session(h):
    """Dragon test_server::test_later_with_nothing_left_shows_clear_and_ends_session and
    ::test_later_key_with_nothing_left_says_everything_first."""
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "later")
    assert h.hub.types(s.id) == ["say", "screen", "queue"]
    assert h.hub.says(s.id) == [ALL_DONE]
    assert h.hub.of(s.id, "screen") == [{"type": "screen", "state": "clear", "live": False}]
    st = engine.state(s.id)
    assert not st.session_live and st.clear


def test_session_is_per_connection(h):
    """Dragon test_server::test_session_is_per_connection."""
    file(h.store, "T-1")
    engine = h.build()
    a = open_session(h, engine, tv("tv-a", "tv-a"))
    b = open_session(h, engine, tv("tv-b", "tv-b"))
    engine.control(a, "blank")
    assert not engine.state(a.id).session_live and engine.state(b.id).session_live
    assert h.hub.of(b.id) == []


def test_two_screens_move_independently(h):
    """Dragon test_server::test_two_clients_approve_only_what_each_shows (screen half: a's later leaves b alone)."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    first, second = ids(engine)
    a = open_session(h, engine, tv("tv-a", "tv-a"))
    b = open_session(h, engine, tv("tv-b", "tv-b"))
    engine.control(a, "later")
    assert h.hub.of(a.id, "question")[-1]["question"]["id"] == second
    assert h.hub.of(b.id, "question") == [] and engine.state(b.id).shown == first


def test_queue_frame_follows_hello_show_and_answer(h):
    """Dragon test_server::test_queue_frame_follows_hello_show_and_answer (the answer is a desk answer here)."""
    for iid in ("T-7", "T-8", "T-9"):
        file(h.store, iid)
    engine = h.build()
    order = ids(engine)
    s = tv()
    h.hub.attach(s, True)
    q = h.hub.of(s.id, "queue")[-1]
    assert [i["id"] for i in q["items"]] == order and q["current"] == order[0]
    assert q["items"][0] == {"id": order[0], "source": "routine", "title": f"Thing {order[0]}", "label": "TASK"}
    engine.control(s, "star")
    engine.control(s, "next")
    assert h.hub.of(s.id, "queue")[-1]["current"] == order[1]
    h.store.transition(order[1], "done", by="owner", note="desk: approve")
    engine.refresh()
    q = h.hub.of(s.id, "queue")[-1]
    assert [i["id"] for i in q["items"]] == [order[0], order[2]] and q["current"] in (order[0], order[2])


def test_queue_frame_on_enqueue_and_withdraw_and_empty(h):
    """Dragon test_server::test_queue_frame_on_enqueue_and_withdraw_and_empty (store items; the laptop prompt's
    position ahead of the queue is laptop/bridge and is dropped)."""
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    assert h.hub.of(s.id, "queue")[-1] == {"type": "queue", "items": [], "current": None}
    file(h.store, "T-7")
    engine.refresh()
    assert h.hub.of(s.id, "queue")[-1]["current"] == "T-7"
    file(h.store, "T-8")
    engine.refresh()
    q = h.hub.of(s.id, "queue")[-1]
    assert [i["id"] for i in q["items"]] == ["T-7", "T-8"] and q["current"] == "T-7"
    h.store.transition("T-8", "dropped", by="owner", note="desk: drop")
    engine.refresh()
    assert [i["id"] for i in h.hub.of(s.id, "queue")[-1]["items"]] == ["T-7"]


def test_up_down_goto_move_through_the_queue(h):
    """Dragon test_server::test_up_down_goto_move_through_the_queue (the goto index checks are endpoint 400s,
    tests/desk/test_voice_api.py)."""
    for iid in ("T-7", "T-8", "T-9"):
        file(h.store, iid)
    engine = h.build()
    o = ids(engine)
    s = open_session(h, engine)
    shown = lambda: h.hub.of(s.id, "question")[-1]["question"]["id"]  # noqa: E731
    engine.control(s, "previous")
    assert shown() == o[2]
    engine.control(s, "next")
    assert shown() == o[0]
    engine.control(s, "goto", 2)
    assert shown() == o[1]
    engine.control(s, "previous")
    assert shown() == o[0]
    h.hub.clear()
    engine.control(s, "goto", 7)
    assert h.hub.says(s.id) == ["There's no item 7."] and h.hub.of(s.id, "question") == []


@pytest.mark.parametrize("cmd, want", [(("previous", None), 2), (("goto", 3), 2), (("goto", 2), 1),
                                       (("next", None), 1)])
def test_voice_navigation_moves_like_the_keys(h, cmd, want):
    """Dragon test_server::test_voice_navigation_moves_like_the_keys, through _nav (Task 5 parses the words)."""
    for iid in ("T-7", "T-8", "T-9"):
        file(h.store, iid)
    engine = h.build()
    o = ids(engine)
    s = open_session(h, engine)
    with engine._op():
        engine._nav(engine.state(s.id), cmd)
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == o[want]
    assert h.hub.says(s.id) == []


def test_voice_goto_out_of_range_says_so(h):
    """Dragon test_server::test_voice_goto_out_of_range_says_so."""
    file(h.store, "T-7")
    engine = h.build()
    s = open_session(h, engine)
    with engine._op():
        engine._nav(engine.state(s.id), ("goto", 5))
    assert h.hub.says(s.id) == ["There's no item 5."] and h.hub.of(s.id, "question") == []


def test_voice_zoom_scroll_and_blank(h):
    """Dragon test_server::test_voice_zoom_sends_view, ::test_voice_blank_acts_like_the_blank_key and
    test_scroll::test_spoken_scroll_sends_scroll_frame (the frames _nav sends)."""
    file(h.store, "T-7")
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    with engine._op():
        for cmd in (("zoom", None), ("unzoom", None), ("scroll_down", None), ("scroll_up", None)):
            engine._nav(st, cmd)
    assert h.hub.of(s.id) == [{"type": "view", "zoom": True}, {"type": "view", "zoom": False},
                              {"type": "scroll", "dir": "down"}, {"type": "scroll", "dir": "up"}]
    h.hub.clear()
    with engine._op():
        engine._nav(st, ("blank", None))
    assert h.hub.types(s.id)[:2] == ["wipe", "screen"] and not st.session_live


def test_client_wiped_ends_session_and_star_resends(h):
    """Dragon test_server::test_client_wiped_ends_session_and_star_resends (screen half) and test_ux9::
    test_words_over_black_never_approve_what_comes_back (screen half: nothing is shown after wiped)."""
    file(h.store, "T-7")
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "wiped")
    assert h.hub.types(s.id) == ["queue"]               # the client already wiped; no echo
    assert h.hub.of(s.id, "queue")[0]["current"] is None
    assert engine.state(s.id).shown is None
    h.hub.clear()
    engine.control(s, "star")
    assert h.hub.of(s.id, "question")[0]["question"]["id"] == "T-7"


def test_withdraw_removes_store_question(h):
    """Dragon test_server::test_withdraw_removes_store_question and test_store_server::
    test_poll_withdraws_shown_item, plus ::test_withdraw_to_empty_sends_wipe_and_black."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    first, second = ids(engine)
    s = open_session(h, engine)
    h.store.transition(first, "dropped", by="owner", note="desk: drop")
    engine.refresh()
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == second
    assert ids(engine) == [second]
    h.hub.clear()
    h.store.transition(second, "done", by="owner", note="desk: approve")
    engine.refresh()
    assert h.hub.types(s.id)[:2] == ["wipe", "screen"]
    assert ids(engine) == []


def test_withdraw_of_an_unshown_item_leaves_the_screen(h):
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    first, second = ids(engine)
    s = open_session(h, engine)
    h.store.transition(second, "done", by="owner", note="desk: approve")
    engine.refresh()
    assert h.hub.types(s.id) == ["queue"] and engine.state(s.id).shown == first


def test_later_without_session_is_silent(h):
    """Dragon test_server::test_later_without_session_is_silent."""
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    h.hub.clear()
    engine.control(s, "later")
    assert h.hub.of(s.id, "screen") == [{"type": "screen", "state": "black"}]
    assert h.hub.says(s.id) == []
    engine.control(s, "next")
    assert h.hub.says(s.id) == []


def test_star_after_blank_reshows_last_item_if_still_pending(h):
    """Dragon test_server::test_star_after_blank_reshows_last_item_if_still_pending."""
    for iid in ("T-7", "T-8", "T-9"):
        file(h.store, iid)
    engine = h.build()
    o = ids(engine)
    s = open_session(h, engine)
    engine.control(s, "next")
    engine.control(s, "blank")
    h.hub.clear()
    engine.control(s, "star")
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == o[1]
    engine.control(s, "wiped")
    h.store.transition(o[1], "done", by="owner", note="desk: approve")   # answered elsewhere meanwhile
    engine.refresh()
    h.hub.clear()
    engine.control(s, "star")
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == o[0]


def test_star_without_question_is_pending_live(h):
    """Dragon test_server::test_star_without_question_is_free_conversation (screen half) and test_final::
    test_restar_with_empty_queue_keeps_the_free_talk (its screen frame)."""
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    h.hub.clear()
    engine.control(s, "star")
    assert h.hub.types(s.id) == ["wipe", "screen", "queue"]
    assert h.hub.of(s.id, "screen") == [{"type": "screen", "state": "pending", "live": True}]
    engine.control(s, "star")
    assert h.hub.of(s.id, "screen")[-1] == {"type": "screen", "state": "pending", "live": True}


# --- Dragon test_scroll.py (server side) ------------------------------------------------------------------


def test_question_frame_carries_show_seq_and_the_server_digest(h):
    """Dragon test_scroll::test_question_frame_carries_show_seq and ::test_question_frame_carries_the_server_digest."""
    file(h.store, "T-1")
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    engine.control(s, "star")
    frame = h.hub.of(s.id, "question")[-1]
    st = engine.state(s.id)
    assert frame["show_seq"] == st.show_seq
    assert frame["digest"] == st.shown_digest == engine._digest(engine.visible("tv")[0])


def test_approval_locked_until_seen_end_then_unlocked(h):
    """Dragon test_scroll::test_approval_locked_until_seen_end_then_unlocked and ::
    test_seen_end_at_the_same_moment_as_the_words_counts, as _unread checks (Task 5 speaks the words)."""
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    q = engine.visible("tv")[0]
    assert engine._unread(st, q, "approve", h.clock())
    assert not engine._unread(st, q, "skip", h.clock())           # NEVER_LOCKED
    assert not engine._unread(st, q, None, h.clock())             # free text
    engine.seen(s, "T-1", st.show_seq)
    assert not engine._unread(st, q, "approve", h.clock())        # the same moment counts


def test_seen_end_after_the_words_does_not_unlock(h):
    """Dragon test_scroll::test_seen_end_during_transcription_does_not_unlock (the words' time is earlier)."""
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    spoken = h.clock()
    h.clock.now += 1
    engine.seen(s, "T-1", st.show_seq)
    assert engine._unread(st, engine.visible("tv")[0], "approve", spoken)


def test_star_reshow_keeps_seen(h):
    """Dragon test_scroll::test_star_reshow_keeps_seen and the first half of
    ::test_reshow_same_content_keeps_seen_changed_content_resets (the second half: test_edit_while_shown_reshows)."""
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    engine.seen(s, "T-1", st.show_seq)
    engine.control(s, "star")
    assert not engine._unread(st, engine.visible("tv")[0], "approve", h.clock())


def test_session_end_forgets_seen(h):
    """Dragon test_scroll::test_session_end_forgets_seen."""
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    engine.seen(s, "T-1", st.show_seq)
    engine.control(s, "blank")
    engine.control(s, "star")
    assert engine._unread(st, engine.visible("tv")[0], "approve", h.clock())


def test_seen_end_for_one_card_does_not_unlock_the_next(h):
    """Dragon test_scroll::test_seen_end_for_one_card_does_not_unlock_the_next."""
    file(h.store, "T-7")
    file(h.store, "T-8")
    engine = h.build()
    first, second = ids(engine)
    s = open_session(h, engine)
    st = engine.state(s.id)
    engine.seen(s, first, st.show_seq)
    engine.control(s, "next")
    q = {x.id: x for x in engine.visible("tv")}
    assert engine._unread(st, q[second], "approve", h.clock())
    engine.control(s, "previous")                         # back: still read (same content)
    assert not engine._unread(st, q[first], "approve", h.clock())


def test_seen_end_binds_to_what_was_shown_not_to_later_content(h):
    """Dragon test_scroll::test_seen_end_binds_to_what_was_shown_not_to_later_content: the queue changed in place
    without a re-show, so seen counts for the shown digest only."""
    file(h.store, "T-1", body="rename")
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    import dataclasses
    with engine._op():
        engine._queue[0] = dataclasses.replace(engine._queue[0], body="delete everything")
    engine.seen(s, "T-1", st.show_seq)
    assert engine._unread(st, engine.visible("tv")[0], "approve", h.clock())


def test_black_paths_forget_seen(h):
    """Dragon test_scroll::test_black_paths_forget_seen (withdraw to empty; next without a session)."""
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    engine.seen(s, "T-1", st.show_seq)
    assert st.seen
    h.store.transition("T-1", "done", by="owner", note="desk: approve")
    engine.refresh()
    assert h.hub.of(s.id, "screen")[-1]["state"] == "black" and st.seen == {}
    file(h.store, "T-2")
    engine.refresh()
    s2 = tv("tv-2", "tv2")
    h.hub.attach(s2, True)
    st2 = engine.state(s2.id)
    engine.seen(s2, "T-2", st2.show_seq)
    assert st2.seen
    engine.control(s2, "next")                            # no session, nothing else: black
    assert h.hub.of(s2.id, "screen")[-1]["state"] == "black" and st2.seen == {}


def test_scrolling_control_keeps_the_server_awake(h):
    """Dragon test_scroll::test_scrolling_control_keeps_the_server_awake and
    ::test_scrolling_negative_control_without_it_the_idle_wipe_fires."""
    for scrolling, wiped in ((True, False), (False, True)):
        file(h.store, "T-1")
        engine = h.build()
        s = open_session(h, engine, tv(f"tv-{scrolling}"))
        for _ in range(5):
            h.clock.now += 40
            if scrolling:
                engine.control(s, "scrolling")
            engine.tick()
        assert bool(h.hub.of(s.id, "wipe")) is wiped
        engine.close()


def test_scrolling_ignored_without_session_or_on_a_read_card(h):
    """Dragon test_scroll::test_scrolling_ignored_without_session_or_on_a_read_card."""
    file(h.store, "T-1")
    for read in (False, True):
        engine = h.build()
        s = tv(f"tv-{read}")
        h.hub.attach(s, True)
        st = engine.state(s.id)
        if read:
            engine.control(s, "star")
            engine.seen(s, "T-1", st.show_seq)
        for _ in range(5):
            h.clock.now += 40
            engine.control(s, "scrolling")
            engine.tick()
        assert h.hub.of(s.id, "wipe"), read
        engine.close()


def test_scrolling_rate_limited_and_capped(h):
    """Dragon test_scroll::test_scrolling_rate_limited_and_capped."""
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    for _ in range(5):                                   # a burst inside 5 s counts once
        engine.control(s, "scrolling")
    assert st.alive_n == 1
    for _ in range(40):
        h.clock.now += 5
        engine.control(s, "scrolling")
    assert st.alive_n == 30                              # SCROLL_ALIVE_MAX per shown card


# --- Dragon test_ux10_reopen.py, test_final.py, test_clear_relay.py ---------------------------------------


def test_recap_one_item_and_empty_queue(h):
    """Dragon test_ux10_reopen::test_recap_one_item_and_empty_queue."""
    file(h.store, "T-7", "Rename the digest")
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    engine.control(s, "star")
    assert h.hub.says(s.id) == ["One waiting: Rename the digest."]
    h.store.transition("T-7", "done", by="owner", note="desk: approve")
    engine.refresh()
    s2 = tv("tv-2", "tv2")
    h.hub.attach(s2, True)
    engine.control(s2, "star")
    assert h.hub.says(s2.id) == []                       # nothing waiting: silent


def test_open_recap_off_is_silent(h):
    file(h.store, "T-7")
    engine = h.build(VoiceConfig(open_recap=False))
    s = tv()
    h.hub.attach(s, True)
    engine.control(s, "star")
    assert h.hub.says(s.id) == []


def test_recap_strips_the_label_prefix_and_a_trailing_dot(h):
    """Dragon _recap: "TASK · x" titles drop the label; at most 50 characters, no trailing dot."""
    file(h.store, "T-7", "TASK · Rename the digest.")
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    engine.control(s, "star")
    assert h.hub.says(s.id) == ["One waiting: Rename the digest."]


def test_idle_waits_180s_while_reading_then_mark(h):
    """Dragon test_ux10_reopen::test_idle_waits_180s_while_reading_then_mark."""
    file(h.store, "T-7")
    engine = h.build()
    s = open_session(h, engine)
    h.clock.now += 61
    engine.tick()
    assert h.hub.of(s.id, "wipe") == []
    h.clock.now += 120
    engine.tick()
    assert h.hub.of(s.id, "screen")[-1]["state"] == "mark"


def test_custom_idle_limits(h):
    file(h.store, "T-7")
    engine = h.build(VoiceConfig(idle_s=10, idle_reading_s=20))
    s = open_session(h, engine)
    h.clock.now += 15
    engine.tick()
    assert h.hub.of(s.id, "wipe") == []
    h.clock.now += 6
    engine.tick()
    assert h.hub.of(s.id, "wipe")


def test_idle_wipe_after_clear_means_no_spoken_wake(h):
    """Dragon test_final::test_idle_wipe_after_clear_means_no_spoken_wake."""
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "later")
    assert h.hub.of(s.id, "screen")[-1]["state"] == "clear"
    h.clock.now += 61
    engine.tick()
    assert h.hub.of(s.id, "wipe")
    h.clock.now += 3600
    h.hub.clear()
    file(h.store, "T-7")
    engine.refresh()
    assert h.hub.of(s.id, "question")
    assert h.hub.says(s.id) == [] and h.hub.of(s.id, "notice") == []   # no voice into a black screen


def test_client_wiped_after_clear_means_no_spoken_wake(h):
    """Dragon test_final::test_client_wiped_after_clear_means_no_spoken_wake (the clear comes from the last
    item leaving here; the TV's answer is Task 5)."""
    file(h.store, "T-7")
    engine = h.build()
    s = open_session(h, engine)
    with engine._op():
        engine._all_clear(engine.state(s.id), end=False)
    engine.control(s, "wiped")
    h.clock.now += 10
    h.hub.clear()
    file(h.store, "T-8")
    engine.refresh()
    assert h.hub.says(s.id) == []


def test_question_frame_carries_per_option_lock_flags_and_config_phrase(h):
    """Dragon test_final::test_question_frame_carries_per_option_lock_flags_and_config_phrase."""
    h.store.save(Item(id="T-1", kind="task", state="needs-owner", title="x",
                      options=[Option("approve", "Approve"), Option("hold", "Hold"), Option("accept", "Accept")]))
    h.build(VoiceConfig(phrase="make it so"))
    s = tv()
    h.hub.attach(s, True)
    assert h.hub.of(s.id)[0] == {"type": "config", "phrase": "make it so"}
    q = h.hub.of(s.id, "question")[0]
    assert [(o["id"], o["locked"]) for o in q["question"]["options"]] == [
        ("approve", True), ("hold", False), ("accept", True)]


def test_after_answer_last_item_shows_clear_and_keeps_the_session(h):
    """Dragon test_clear_relay::test_answering_the_last_item_shows_clear_and_keeps_the_session (screen half:
    _after_answer once the answered item has left the visible queue)."""
    file(h.store, "T-7")
    engine = h.build()
    s = open_session(h, engine)
    h.store.transition("T-7", "done", by="owner", note="tv: approve")
    with engine._op():
        engine._queue = []
        engine._after_answer(engine.state(s.id))
    assert h.hub.of(s.id, "screen") == [{"type": "screen", "state": "clear", "live": True}]
    assert h.hub.of(s.id, "wipe") == [] and engine.state(s.id).session_live
    assert h.hub.of(s.id, "queue")[-1]["current"] is None


def test_after_answer_with_more_left_shows_the_next_item(h):
    """Dragon test_clear_relay::test_answering_with_more_left_shows_the_next_item_not_clear."""
    file(h.store, "T-7")
    file(h.store, "T-8")
    engine = h.build()
    first, second = ids(engine)
    s = open_session(h, engine)
    with engine._op():
        engine._queue = [q for q in engine._queue if q.id != first]
        engine._after_answer(engine.state(s.id))
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == second
    assert not [f for f in h.hub.of(s.id, "screen") if f["state"] == "clear"]


def test_later_on_the_last_remaining_item_is_the_mark_not_clear(h):
    """Dragon test_clear_relay::test_later_on_the_last_remaining_item_is_the_mark_not_clear."""
    file(h.store, "T-7")
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "later")
    assert h.hub.of(s.id, "screen")[-1]["state"] == "mark"


def test_new_item_after_clear_live_is_spoken_too(h):
    """Dragon test_clear_relay::test_new_item_after_answer_to_clear_is_spoken_too (a store item for the laptop
    prompt)."""
    engine = h.build()
    s = open_session(h, engine)
    with engine._op():
        engine._all_clear(engine.state(s.id), end=False)
    h.clock.now += 3
    h.hub.clear()
    file(h.store, "T-7", "First thing")
    engine.refresh()
    assert h.hub.of(s.id, "question")[0]["question"]["id"] == "T-7"
    assert h.hub.of(s.id, "notice")[0]["text"] == "TASK · First thing"
    assert h.hub.says(s.id) == ["New item: First thing."]


def test_wake_line_skipped_while_still_speaking(h):
    """Dragon test_clear_relay::test_wake_line_skipped_while_still_speaking."""
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "later")                 # says "That's everything for now." (the clock never moves)
    h.hub.clear()
    file(h.store, "T-8")
    engine.refresh()
    assert h.hub.of(s.id, "notice")[0]["text"].startswith("TASK · ")
    assert h.hub.says(s.id) == []


def test_wake_line_rate_limited(h):
    """Dragon test_clear_relay::test_wake_line_skipped_while_a_turn_runs_and_rate_limited (its rate-limit half;
    turns are 4c)."""
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "later")
    h.clock.now += 5
    file(h.store, "T-8")
    engine.refresh()
    assert h.hub.says(s.id)[-1].startswith("New item:")
    h.store.transition("T-8", "done", by="owner", note="desk: approve")
    engine.refresh()
    engine.control(s, "star")
    engine.control(s, "later")
    h.clock.now += 5                           # 10 s after the last wake line: under WAKE_CUE_S
    h.hub.clear()
    file(h.store, "T-9")
    engine.refresh()
    assert h.hub.of(s.id, "notice") and h.hub.says(s.id) == []


def test_blank_after_clear_means_no_wake_cue(h):
    """Dragon test_clear_relay::test_blank_after_clear_means_no_wake_cue."""
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "later")
    engine.control(s, "blank")
    h.hub.clear()
    file(h.store, "T-7")
    engine.refresh()
    assert h.hub.of(s.id, "question") and h.hub.of(s.id, "notice") == []


def test_star_reshowing_the_same_id_keeps_the_dwell_clock(h):
    """Dragon test_clear_relay::test_star_reshowing_the_same_id_keeps_the_dwell_clock,
    ::test_a_new_id_restarts_the_dwell_clock and ::test_opening_the_session_restarts_the_dwell_clock, as
    shown_at checks (the dwell gate itself is laptop-only)."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    st = engine.state(s.id)
    h.clock.now += 30
    engine.control(s, "star")                  # opening the session restarts it
    assert st.shown_at == h.clock()
    h.clock.now += 2
    engine.control(s, "star")                  # live: the same id re-shown keeps it
    assert st.shown_at == h.clock() - 2
    engine.control(s, "next")                  # a new id restarts it
    assert st.shown_at == h.clock()


def test_reopened_item_shows_again(h):
    """Dragon test_store_server::test_reopened_item_shows_again (its queue half; the TV's answer is Task 5)."""
    file(h.store, "T-1")
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    h.store.transition("T-1", "done", by="owner", note="desk: approve")
    engine.refresh()
    assert ids(engine) == []
    h.hub.clear()
    h.store.transition("T-1", "needs-owner", by="owner", note="reopened")
    engine.refresh()
    assert ids(engine) == ["T-1"]
    assert h.hub.of(s.id, "question")[0]["question"]["id"] == "T-1"


# --- fix round 1: ordered sender, layout on reconnect, arrivals vs regular -------------------------------


def test_batches_arrive_in_lock_order_even_when_a_say_is_slow(tmp_path):
    """Two threads: A's batch (say, then screen{mark}, queue) took the lock first, so all of it reaches the hub
    before B's batch, though A's line is still being synthesized when B runs. Real sender thread."""
    store = Store(tmp_path / "s")
    file(store, "T-1")
    hub = RecordingHub()
    entered, release = threading.Event(), threading.Event()

    class SlowSpeaker:
        def synthesize(self, text):
            entered.set()
            assert release.wait(5)
            return b""

    engine = VoiceEngine(store, hub, VoiceConfig(open_recap=False), desk_lock=threading.Lock(),
                         speaker=SlowSpeaker())
    assert not engine._sync
    a, b = tv("tv-a", "tv-a"), tv("tv-b", "tv-b")
    try:
        for s in (a, b):
            hub.attach(s, True)
        engine.control(a, "star")
        assert engine.drain(5)
        hub.clear()
        t = threading.Thread(target=engine.control, args=(a, "later"))
        t.start()
        t.join(5)
        assert entered.wait(5)              # A's say is being synthesized; A's thread already returned
        engine.control(b, "blank")          # B's batch, later in lock order
        assert hub.frames == []             # nothing jumps the queue
        release.set()
        assert engine.drain(5)
        order = [(sid, f["type"]) for sid, f in hub.frames]
        assert order == [("tv-a", "say"), ("tv-a", "screen"), ("tv-a", "queue"),
                         ("tv-b", "wipe"), ("tv-b", "screen"), ("tv-b", "queue")]
    finally:
        release.set()
        engine.close()
        store.close()
    assert not engine._sender.is_alive()


def test_quiet_falls_back_to_top_level(tmp_path):
    """Plan 5b: an empty voice.quiet_hours uses the top-level quiet_hours; a set one wins over it."""
    store = Store(tmp_path / "s")
    at_23 = lambda: datetime(2026, 10, 31, 23, 0)   # noqa: E731
    fallback = VoiceEngine(store, RecordingHub(), VoiceConfig(quiet_hours=""), desk_lock=threading.Lock(),
                           wallclock=at_23, quiet_hours="22:00-07:00")
    own = VoiceEngine(store, RecordingHub(), VoiceConfig(quiet_hours="09:00-10:00"),
                      desk_lock=threading.Lock(), wallclock=at_23, quiet_hours="22:00-07:00")
    neither = VoiceEngine(store, RecordingHub(), VoiceConfig(), desk_lock=threading.Lock(), wallclock=at_23)
    try:
        assert fallback._quiet() is True
        assert own._quiet() is False
        assert neither._quiet() is False
    finally:
        for e in (fallback, own, neither):
            e.close()
        store.close()


def test_default_wallclock_is_the_process_clock():
    from dragonos import clock
    assert VoiceEngine.__init__.__kwdefaults__["wallclock"] is clock.now


def test_close_drains_the_sender(tmp_path):
    store = Store(tmp_path / "s")
    hub = RecordingHub()
    engine = VoiceEngine(store, hub, VoiceConfig(), desk_lock=threading.Lock())
    s = tv()
    hub.attach(s, True)
    engine.control(s, "goto", 4)
    engine.close()
    assert hub.says(s.id) == ["There's no item 4."]
    store.close()


def test_resync_attach_resets_a_regular_live_screen(h):
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "regular")
    h.hub.clear()
    h.hub.attach(s, True)                           # the page reloaded (or fell out of the ring)
    assert h.hub.types(s.id) == ["layout", "config", "question", "queue"]
    assert h.hub.of(s.id, "layout") == [{"type": "layout", "name": "quiet"}]
    st = engine.state(s.id)
    assert st.layout == "quiet" and not st.session_live and st.shown == "T-1"


def test_replay_attach_keeps_a_regular_screen(h):
    file(h.store, "T-1")
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "regular")
    h.hub.clear()
    h.hub.attach(s, False)
    assert h.hub.of(s.id) == []
    st = engine.state(s.id)
    assert st.layout == "regular" and st.session_live


def test_arrival_while_regular_sends_no_layout_and_no_question(h):
    file(h.store, "T-1", "First thing")
    engine = h.build()
    s = open_session(h, engine)
    engine.control(s, "regular")
    h.hub.clear()
    file(h.store, "T-2", "Second thing")
    engine.refresh()
    assert h.hub.types(s.id) == ["queue", "say"]            # the strip and the line, no show
    assert h.hub.says(s.id) == ["New item: Second thing."]
    st = engine.state(s.id)
    assert st.layout == "regular" and st.shown is None
    h.hub.clear()
    h.clock.now += 5
    file(h.store, "T-3", "Third thing")
    engine.refresh()
    assert h.hub.types(s.id) == ["queue"]                  # the line is rate-limited
    engine.control(s, "next")                              # navigation leaves regular
    assert h.hub.types(s.id)[1:3] == ["layout", "question"]


def test_arrival_while_regular_in_quiet_hours_is_silent(h):
    h.wall["now"] = datetime(2026, 10, 29, 23, 0)
    engine = h.build(VoiceConfig(quiet_hours="22:00-07:00"))
    s = open_session(h, engine)
    engine.control(s, "regular")
    h.hub.clear()
    file(h.store, "T-2")
    engine.refresh()
    assert h.hub.types(s.id) == ["queue"]


def test_answer_elsewhere_while_regular_keeps_regular(h):
    """_after_answer's push to idle screens skips regular screens too."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    a = open_session(h, engine, tv("tv-a", "tv-a"))
    b = open_session(h, engine, tv("tv-b", "tv-b"))
    engine.control(b, "regular")
    h.hub.clear()
    with engine._op():
        engine._queue = engine._queue[1:]
        engine._after_answer(engine.state(a.id))
    assert "layout" not in h.hub.types(b.id) and "question" not in h.hub.types(b.id)


# --- Plan 5c Task 4: the TV question is built from the card --------------------------------------------

def _queue_item(store: Store, iid: str = "OPS-1") -> None:
    store.save(Item(id=iid, kind="decision", state="needs-owner", title="Rename the nightly digest",
                    body=f"- {iid} · Rename the nightly digest · proposed: call it daily", project="p1",
                    source="decision-queue",
                    options=[Option("yes", "yes", True), Option("no", "no"), Option("hold", "hold")],
                    extra={"proposed": "call it daily"}))


def _set_card(store: Store, question: str, iid: str = "OPS-1") -> None:
    """The real orchestrator tool (build_handlers' set_card): extra.card, Store.save(touch=False)."""
    import asyncio

    from dragonos.config import Config
    from dragonos.lanes.records import LaneStore
    from dragonos.orchestrator.tools import Changes, build_handlers
    tools = build_handlers(store, LaneStore(store), Config(store=store.root), Changes())
    out = asyncio.run(tools["set_card"]({
        "id": iid, "question": question, "why": "the digest runs every day now",
        "options": [{"id": "yes", "label": "Approve", "description": "rename it to daily"},
                    {"id": "no", "label": "Reject"}, {"id": "hold", "label": "Hold"}]}))   # R26: fixed labels
    text = out["content"][0]["text"]
    assert not text.startswith("error:"), text


def test_store_question_frame_is_the_card(h):
    _queue_item(h.store)
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    [frame] = h.hub.of(s.id, "question")
    q = frame["question"]
    assert q["title"] == "Rename the nightly digest" and q["why"] == ""
    assert q["body"] == "Approve: call it daily"          # R25: what Approve approves is on the face
    assert [(o["id"], o["label"], o.get("recommended", False)) for o in q["options"]] == [
        ("yes", "Approve", True), ("no", "Reject", False), ("hold", "Hold", False)]
    assert q["meta"]["source_label"] == "decision queue" and q["meta"]["project"] == "p1"
    assert "details" not in q and "proposed: call it daily" not in q["body"]
    [item] = h.hub.of(s.id, "queue")[-1]["items"]
    assert item["title"] == "Rename the nightly digest" and item["label"] == "DECISION"


def test_set_card_during_hold_still_commits(h):
    """Review Focus 3: set_card lands inside the undo hold of "ship it 2"; the commit still goes in as
    option 2 (set_card never bumps updated, so the hold's nonce stays valid): no "gone", no stale."""
    from dragonos.voice.say import SAY_GONE, UNDO_S
    _queue_item(h.store)
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    assert st.shown == "OPS-1"
    engine.seen(s, "OPS-1", st.show_seq)
    assert engine.utterance(s, "ship it 2", st.shown, st.show_seq) == "answer"
    before = h.store.get("OPS-1").updated
    _set_card(h.store, "Rename the digest to daily?")
    assert h.store.get("OPS-1").updated == before
    engine.refresh()                                  # the store event the set_card save fires
    assert engine.badge("tv")["count"] == 0           # still held: hidden
    h.clock.now += UNDO_S + 1
    engine.tick()
    item = h.store.get("OPS-1")
    assert item.state == "done" and item.answer == {"option_id": "no", "text": ""}
    assert SAY_GONE not in h.hub.says(s.id)
    assert not any("not applied" in ln for ln in h.store.ledger_for("OPS-1"))


def test_set_card_reshows_once(h):
    _queue_item(h.store)
    engine = h.build()
    s = open_session(h, engine)
    seq = engine.state(s.id).show_seq
    _set_card(h.store, "Rename the digest to daily?")
    engine.refresh()
    frames = h.hub.of(s.id, "question")
    assert len(frames) == 1 and frames[0]["show_seq"] == seq + 1
    q = frames[0]["question"]
    assert q["title"] == "Rename the digest to daily?" and q["why"] == "the digest runs every day now"
    assert [o["label"] for o in q["options"]] == ["Approve", "Reject", "Hold"]
    # R28: the face line is the item's proposed text, not the stored card's paraphrase of it
    assert q["body"] == "the digest runs every day now\nApprove: call it daily"
    h.hub.clear()
    engine.refresh()
    assert h.hub.of(s.id, "question") == []


# --- Plan 5c Task 5: "details", the numbered choose line ----------------------------------------------------

def _ops1(store: Store) -> None:
    """The OPS-1 line of the garden-ops fixture, as the decision-queue adapter files it."""
    from pathlib import Path

    from dragonos.adapters.decision_queue import parse
    path = Path(__file__).parent.parent / "adapters" / "fixtures" / "garden-ops-decision-queue.md"
    [ops1] = [i for i in parse(path.read_text(encoding="utf-8"), source_path=str(path))
              if i.extra.get("queue_id") == "OPS-1" and i.state == "needs-owner"]
    store.save(ops1)


def test_spoken_details_sends_frame_no_note(h):
    """B12: "details" sends the raw details in a details frame; no ledger line, no note, no answer, and
    the question frame itself never carried them (P2)."""
    _ops1(h.store)
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    q = engine.visible("tv")[0]
    assert st.shown == q.id and "nonce: 4KPZ" in q.details
    before = list(h.store.ledger_for(q.id))
    assert engine.utterance(s, "details", st.shown, st.show_seq) == "nav"
    assert h.hub.of(s.id, "details") == [{"type": "details", "text": q.details}]
    assert "nonce: 4KPZ" in h.hub.of(s.id, "details")[0]["text"]
    assert h.hub.says(s.id) == [] and h.hub.of(s.id, "question") == []    # the card stays on screen
    assert list(h.store.ledger_for(q.id)) == before
    assert h.store.get(q.id).state == "needs-owner" and not (h.store.root / "notes.md").exists()
    assert engine.state(s.id).shown == q.id


def test_details_frame_falls_back_to_the_body(h):
    file(h.store, "T-1", "First thing", body="the body")
    engine = h.build()
    s = open_session(h, engine)
    q = engine.visible("tv")[0]
    engine.control(s, "details")
    assert h.hub.of(s.id, "details") == [{"type": "details", "text": q.details or q.body}]


def test_details_with_nothing_shown(h):
    from dragonos.voice.say import SAY_NO_DETAILS
    engine = h.build()
    s = open_session(h, engine)
    assert engine.state(s.id).shown is None
    assert engine.utterance(s, "show me the details", None, None) == "nav"
    assert h.hub.says(s.id) == [SAY_NO_DETAILS] == ["Nothing on screen to show details for."]
    assert h.hub.of(s.id, "details") == []
    assert not (h.store.root / "notes.md").exists()
    h.hub.clear()
    engine.control(s, "details")
    assert h.hub.says(s.id) == [SAY_NO_DETAILS] and h.hub.of(s.id, "details") == []


def test_details_label_wins_over_the_nav_word(h):
    """An option labelled "Details" is the conversation's, not the nav word (as for other nav words)."""
    h.store.save(Item(id="T-1", kind="task", state="needs-owner", title="Pick one",
                      options=[Option("d", "Details"), Option("s", "Skip")]))
    engine = h.build()
    s = open_session(h, engine)
    st = engine.state(s.id)
    assert engine.utterance(s, "details", st.shown, st.show_seq) != "nav"
    assert h.hub.of(s.id, "details") == []


def test_choose_line_is_numbered(h):
    _queue_item(h.store)
    engine = h.build()
    s = open_session(h, engine)
    engine.choose(s, "OPS-1", "no")                       # the 2nd option, card label "Reject"
    assert h.hub.says(s.id) == ["To choose that, say: ship it 2."]
    h.hub.clear()
    engine.choose(s, "OPS-1", "hold")
    assert h.hub.says(s.id) == ["To choose that, say: ship it 3."]
