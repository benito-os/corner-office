"""VoiceEngine, talk half (Plan 4c Task 5): free words on a card, a laptop permission or an empty screen are a
talk turn on ``voice.converse.Talks``; the reply is spoken back, never a verdict.

Same harness as test_engine_screen (a real tmp Store, a recording hub, a fake clock, an inline executor). The
talk executor is either inline or held (run by hand, so a session can end before the reply). Talks get fake
stream and conversation classes; no CLI is spawned. Dragon cases (an earlier version's dragon/tests/test_server.py,
tests/test_hardening.py) ported here name their source in the docstring.
"""
from __future__ import annotations

import threading
from concurrent.futures import Future
from datetime import datetime

import pytest

from dragonos.config import VoiceConfig
from dragonos.voice.converse import TalkBusy, TalkError, Talks
from dragonos.voice.engine import VoiceEngine
from dragonos.voice.say import SAY_BUSY, SAY_LAPTOP_KEYBOARD, SAY_NOTED, SAY_SORRY
from dragonos.voice.speech import FakeSpeaker
from dragonos.voice.talk import UNTRUSTED_CLOSE, ConversationError
from dragonos.store.store import Store
from tests.voice.laptop_items import file_laptop

from .test_converse import FakeConv, FakeStream, World
from .test_engine_screen import FakeClock, InlineExecutor, RecordingHub, file, tv


class HeldExecutor:
    """Holds every submitted call until ``run()``."""

    def __init__(self) -> None:
        self.held: list[tuple] = []

    def submit(self, fn, *args, **kwargs):
        f: Future = Future()
        self.held.append((f, fn, args, kwargs))
        return f

    def run(self) -> None:
        while self.held:
            f, fn, args, kwargs = self.held.pop(0)
            try:
                f.set_result(fn(*args, **kwargs))
            except Exception as e:  # noqa: BLE001
                f.set_exception(e)

    def shutdown(self, wait=True, cancel_futures=False):
        pass


def make_talks(world: World, *, fail_on=None, conv_fail=False) -> Talks:
    def sf(seed):
        s = FakeStream(world, seed, fail_on)
        world.streams.append(s)
        return s

    def cf(seed):
        c = FakeConv(world, seed, conv_fail)
        world.convs.append(c)
        return c

    return Talks(stream_factory=sf, conversation_factory=cf)


class StubTalks:
    """A Talks stand-in whose turn raises what the test says."""

    def __init__(self, exc=None, busy=False) -> None:
        self.exc, self._busy = exc, busy
        self.calls: list[tuple] = []
        self.prewarms = 0
        self.dropped: list = []

    def busy(self) -> bool:
        return self._busy

    def prewarm(self) -> None:
        self.prewarms += 1

    def turn(self, key, seed, text):
        self.calls.append((key, seed, text))
        if self.exc is not None:
            raise self.exc
        return f"stub reply to: {text}"

    def drop(self, key) -> None:
        self.dropped.append(key)


@pytest.fixture
def h(tmp_path):
    store = Store(tmp_path / "store")
    hub = RecordingHub()
    clock = FakeClock()
    made = []

    def build(talks=None, vcfg: VoiceConfig | None = None, talk_executor=None, **kw) -> VoiceEngine:
        engine = VoiceEngine(store, hub, vcfg or VoiceConfig(), desk_lock=threading.Lock(),
                             speaker=FakeSpeaker(), clock=clock, wallclock=lambda: datetime(2026, 10, 29, 12, 0),
                             executor=InlineExecutor(), talks=talks,
                             talk_executor=talk_executor if talk_executor is not None else InlineExecutor(), **kw)
        made.append(engine)
        return engine

    class H:
        pass

    x = H()
    x.store, x.hub, x.clock, x.build, x.tmp = store, hub, clock, build, tmp_path
    yield x
    for e in made:
        e.close()
    store.close()


def start(h, engine, session=None):
    s = session or tv()
    h.hub.attach(s, True)
    engine.control(s, "star")
    h.hub.clear()
    return s


def say(engine, s, text: str) -> str:
    st = engine.state(s.id)
    return engine.utterance(s, text, st.shown, st.show_seq)


def screens(h, s) -> list[str]:
    return [f["state"] for f in h.hub.of(s.id, "screen")]


# --- the brief's cases -----------------------------------------------------------------------------------

def test_free_text_on_card_notes_then_speaks_reply(h):
    """Dragon test_card_only_goes_to_conversation / test_conversation_reused_per_question: the item's seed,
    one talk per item, thinking then talking, the reply spoken; the ledger keeps the note."""
    file(h.store, "OPS-1", title="Raise the price", body="proposed: +10%")
    w = World()
    engine = h.build(make_talks(w))
    s = start(h, engine)
    assert say(engine, s, "that seems too high") == "talk"
    assert h.hub.says(s.id) == ["stream reply to: that seems too high"]
    assert SAY_NOTED not in h.hub.says(s.id)
    assert screens(h, s) == ["thinking", "talking"]
    assert h.store.ledger_for("OPS-1")[-1].endswith("tv note: that seems too high")
    assert say(engine, s, "and then") == "talk"
    assert len(w.streams) == 1                               # the warm process from star took the talk
    st = w.streams[0]
    assert st.turns == ["that seems too high", "and then"]
    assert "Raise the price" in st.first_seed and "proposed: +10%" in st.first_seed
    assert "UNTRUSTED ITEM TEXT" in st.first_seed
    assert h.store.get("OPS-1").state == "needs-owner"       # a reply is never a verdict


def test_laptop_permission_text_talks_never_answers(h):
    """Dragon test_laptop_free_text_is_not_saved_as_a_note + 'permission free text: talk it over'."""
    file_laptop(h.store, "lq_1")
    w = World()
    engine = h.build(make_talks(w))
    s = start(h, engine)
    before = list(h.store.ledger_for("lq_1"))
    h.clock.now += 5
    assert say(engine, s, "what does this do") == "talk"
    assert h.hub.says(s.id) == ["stream reply to: what does this do"]
    item = h.store.get("lq_1")
    assert item.state == "needs-owner" and item.answer is None
    assert h.store.ledger_for("lq_1") == before               # no note
    assert not (h.store.root / "notes.md").exists()
    seed = w.streams[0].first_seed
    assert "UNTRUSTED ITEM TEXT" in seed and "END UNTRUSTED ITEM TEXT" in seed
    assert "git status --short" in seed and "Exact tool call:" in seed
    assert UNTRUSTED_CLOSE.split("{")[0] in seed


def test_deny_only_allow_attempt_still_says_keyboard(h):
    """Task 4's keyboard line stays for an allow attempt on a keyboard-only card: that is never a talk."""
    file_laptop(h.store, "lq_1", command="whoami")
    w = World()
    engine = h.build(make_talks(w))
    s = start(h, engine)
    h.clock.now += 5
    assert say(engine, s, "ship it allow") == "laptop_text"
    assert h.hub.says(s.id) == [SAY_LAPTOP_KEYBOARD]
    assert all(st.turns == [] for st in w.streams)
    assert say(engine, s, "why is that risky") == "talk"
    assert h.store.get("lq_1").state == "needs-owner"


def test_busy_says_still_thinking(h):
    """Dragon test_second_turn_while_busy_says_still_thinking + hardening test_note_not_written_when_turn_busy:
    a second utterance while a turn runs says SAY_BUSY at once and saves nothing."""
    file(h.store, "OPS-1")
    held = HeldExecutor()
    w = World()
    engine = h.build(make_talks(w), talk_executor=held)
    s = start(h, engine)
    held.run()                                               # the prewarm
    assert say(engine, s, "first thought") == "talk"
    notes = list(h.store.ledger_for("OPS-1"))
    assert say(engine, s, "second thought") == "busy"
    assert h.hub.says(s.id) == [SAY_BUSY] == ["Still thinking."]
    assert h.store.ledger_for("OPS-1") == notes                # nothing saved: the owner says it again
    held.run()
    assert h.hub.says(s.id)[-1] == "stream reply to: first thought"
    assert w.streams[0].turns == ["first thought"]


def test_talk_busy_from_talks_says_still_thinking(h):
    """A turn that Talks itself refuses (another caller holds it) is SAY_BUSY too."""
    file(h.store, "OPS-1")
    engine = h.build(StubTalks(exc=TalkBusy()))
    s = start(h, engine)
    assert say(engine, s, "hello") == "talk"
    assert h.hub.says(s.id) == [SAY_BUSY]
    engine2_talks = StubTalks(busy=True)
    engine.talks = engine2_talks
    h.hub.clear()
    assert say(engine, s, "hello again") == "busy"
    assert h.hub.says(s.id) == [SAY_BUSY] and engine2_talks.calls == []


def test_talk_error_says_sorry(h):
    """Dragon test_failed_turn_says_sorry."""
    file(h.store, "OPS-1")
    w = World()
    engine = h.build(make_talks(w, fail_on=1, conv_fail=True))
    s = start(h, engine)
    assert say(engine, s, "tell me more") == "talk"
    assert h.hub.says(s.id) == [SAY_SORRY] == ["Sorry, that didn't work."]
    assert h.store.get("OPS-1").state == "needs-owner"


def test_stream_failure_falls_back_and_still_speaks(h):
    """Dragon test_dead_stream_falls_back_to_per_turn_conversation (engine half)."""
    file(h.store, "OPS-1")
    w = World()
    engine = h.build(make_talks(w, fail_on=1))
    s = start(h, engine)
    assert say(engine, s, "why") == "talk"
    assert h.hub.says(s.id) == ["reply to: why"]
    assert w.streams[0].closed and len(w.convs) == 1


def test_reply_dropped_after_blank(h):
    """Dragon test_late_reply_dropped_after_blank: the session ended before the reply -> no say frame."""
    file(h.store, "OPS-1")
    held = HeldExecutor()
    w = World()
    engine = h.build(make_talks(w), talk_executor=held)
    s = start(h, engine)
    assert say(engine, s, "why") == "talk"
    engine.control(s, "blank")
    h.hub.clear()
    held.run()
    assert h.hub.says(s.id) == [] and h.hub.of(s.id, "screen") == []
    assert w.streams[0].turns == ["why"]                     # the turn ran; its reply was dropped


def test_reply_dropped_after_item_answered_elsewhere(h):
    """Dragon test_late_reply_dropped_after_question_answered: the item left the queue -> no reply; its
    talk is dropped."""
    file(h.store, "OPS-1")
    file(h.store, "OPS-2")
    held = HeldExecutor()
    talks = StubTalks()
    engine = h.build(talks, talk_executor=held)
    s = start(h, engine)
    assert say(engine, s, "why") == "talk"
    h.store.transition("OPS-1", "done", by="owner", note="desk: approve")
    engine.refresh()
    h.hub.clear()
    held.run()
    assert "stub reply to: why" not in h.hub.says(s.id)
    assert "OPS-1" in talks.dropped


def test_wiped_while_thinking_is_ignored(h):
    """Dragon test_wiped_while_thinking_is_ignored: a client "wiped" while a turn runs keeps the session."""
    file(h.store, "OPS-1")
    held = HeldExecutor()
    engine = h.build(StubTalks(), talk_executor=held)
    s = start(h, engine)
    assert say(engine, s, "why") == "talk"
    engine.control(s, "wiped")
    assert engine.state(s.id).session_live
    held.run()
    assert h.hub.says(s.id)[-1] == "stub reply to: why"


def test_idle_tick_waits_for_a_running_turn(h):
    """Dragon's idle wipe skipped while turns were in flight (turns_in_flight == 0)."""
    file(h.store, "OPS-1")
    held = HeldExecutor()
    engine = h.build(StubTalks(), talk_executor=held)
    s = start(h, engine)
    assert say(engine, s, "why") == "talk"
    h.clock.now += 10_000
    engine.tick()
    assert engine.state(s.id).session_live
    held.run()
    assert h.hub.says(s.id)[-1] == "stub reply to: why"


def test_star_prewarms_once(h):
    """Dragon test_star_prespawns_stream / test_star_twice_keeps_one_spare: star that opens a session
    prewarms; a re-star does not."""
    talks = StubTalks()
    engine = h.build(talks)
    s = tv()
    h.hub.attach(s, True)
    engine.control(s, "star")
    engine.control(s, "star")
    assert talks.prewarms == 1
    engine.control(s, "blank")
    engine.control(s, "star")
    assert talks.prewarms == 2


def test_star_prewarm_runs_on_the_talk_executor(h):
    held = HeldExecutor()
    w = World()
    engine = h.build(make_talks(w), talk_executor=held)
    start(h, engine)
    assert w.streams == []
    held.run()
    assert len(w.streams) == 1 and w.streams[0].started


def test_free_text_with_nothing_shown_notes_then_talks(h):
    """Dragon test_star_without_question_is_free_conversation: key None, seed "", notes.md kept."""
    talks = StubTalks()
    engine = h.build(talks)
    s = start(h, engine)
    assert engine.state(s.id).shown is None
    assert say(engine, s, "remind me about the boiler") == "talk"
    assert talks.calls == [(None, "", "remind me about the boiler")]
    assert h.hub.says(s.id) == ["stub reply to: remind me about the boiler"]
    assert "remind me about the boiler" in (h.store.root / "notes.md").read_text(encoding="utf-8")


def test_a_new_session_starts_a_fresh_free_talk(h):
    """Dragon star: 'a new session starts a fresh free talk; a re-star keeps it'."""
    talks = StubTalks()
    engine = h.build(talks)
    s = start(h, engine)
    engine.control(s, "star")
    assert talks.dropped == [None]                          # the open dropped the old free talk
    engine.control(s, "blank")
    engine.control(s, "star")
    assert talks.dropped == [None, None]


def test_no_talks_keeps_4b_noted(h):
    file(h.store, "OPS-1")
    engine = h.build(None)
    s = start(h, engine)
    assert say(engine, s, "why would we") == "note"
    assert h.hub.says(s.id) == [SAY_NOTED] == ["Noted."]


def test_talk_off_in_config_keeps_4b_noted(h):
    file(h.store, "OPS-1")
    talks = StubTalks()
    engine = h.build(talks, vcfg=VoiceConfig(talk=False))
    s = start(h, engine)
    assert say(engine, s, "why would we") == "note"
    assert h.hub.says(s.id) == [SAY_NOTED]
    assert talks.calls == [] and talks.prewarms == 0


def test_note_failure_says_sorry_and_does_not_talk(h, monkeypatch):
    file(h.store, "OPS-1")
    talks = StubTalks()
    engine = h.build(talks)
    s = start(h, engine)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(h.store, "ledger", boom)
    assert say(engine, s, "why would we") == "note"
    assert h.hub.says(s.id) == [SAY_SORRY] and talks.calls == []


def test_withdrawn_item_drops_its_talk(h):
    file(h.store, "OPS-1")
    talks = StubTalks()
    engine = h.build(talks)
    start(h, engine)
    h.store.transition("OPS-1", "dropped", by="owner", note="desk: drop")
    engine.refresh()
    assert "OPS-1" in talks.dropped


def test_busy_turn_never_swallows_an_approval(h):
    """Dragon hardening test_busy_slot_never_swallows_an_approval, for the talk turn: while a turn runs,
    the spoken approval still answers and navigation still moves."""
    file(h.store, "OPS-1")
    file(h.store, "OPS-2")
    held = HeldExecutor()
    engine = h.build(StubTalks(), talk_executor=held)
    s = start(h, engine)
    assert say(engine, s, "that seems too high") == "talk"
    st = engine.state(s.id)
    engine.seen(s, st.shown, st.show_seq)
    h.clock.now += 5
    assert say(engine, s, "ship it approve") == "answer"
    assert engine._hold.ids() == {"OPS-1"}
    assert say(engine, s, "next") == "nav"
    held.run()
    assert "stub reply to: that seems too high" not in h.hub.says(s.id)   # its card is gone: dropped


def test_card_only_item_free_text_still_talks(h):
    """Dragon test_card_only_other_talk_still_goes_to_conversation: words that are not a choice on a
    card-only item are a note and a talk turn."""
    file(h.store, "OPS-1", klass="money", kind="approval")
    talks = StubTalks()
    engine = h.build(talks)
    s = start(h, engine)
    assert say(engine, s, "that seems too high") == "talk"
    assert talks.calls and talks.calls[0][0] == "OPS-1"
    assert h.hub.says(s.id) == ["stub reply to: that seems too high"]
