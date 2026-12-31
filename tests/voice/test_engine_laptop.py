"""VoiceEngine, laptop half (Plan 4c Task 4): laptop items and lane prompts on the TV under the voice allowlist.

Same harness as test_engine_voice (a real tmp Store, a recording hub, a fake clock, an inline executor).
Laptop items are filed as ``POST /v1/questions`` files them (``build_question`` + ``item_from_question``);
lane prompts come from a fake runner exposing ``lanes.list()``, ``lanes.get()``, ``reply()`` and
``is_offline()``. Dragon cases (an earlier version's dragon/tests/test_bridge_api.py 691-879 and 1694-1727,
tests/test_ux12_deny_only.py 40-100) ported here name their source in the docstring.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

import dragonos.store.store as store_mod
from dragonos.config import VoiceConfig
from dragonos.desk.answers import answer_item
from dragonos.store.events import Event
from dragonos.store.store import Store
from dragonos.voice import laptop
from dragonos.voice.say import (
    NOTICE_PUT_AWAY, SAY_ALREADY_ANSWERED, SAY_CHANGED, SAY_DENIED, SAY_DONE, SAY_LAPTOP_HOW,
    SAY_LAPTOP_KEYBOARD, SAY_NEW_KEYBOARD, SAY_SENT, SAY_TOO_SOON, SAY_UNDO_LAPTOP, SAY_UNREAD, SAY_WITHDRAWN,
)
from dragonos.voice.speech import FakeSpeaker
from tests.voice.laptop_items import FakeRunner, file_laptop, permission_prompt, question_prompt

from .test_engine_screen import FakeClock, InlineExecutor, RecordingHub, file, tv

PHRASE_HOW = SAY_LAPTOP_HOW.format(phrase="ship it")


@pytest.fixture
def h(tmp_path, monkeypatch):
    stamp = {"t": datetime(2026, 10, 29, 12, 0, 0, tzinfo=timezone.utc)}

    def tick_now() -> str:   # one second per store write: every save gets its own ``updated``
        stamp["t"] += timedelta(seconds=1)
        return stamp["t"].strftime("%Y-%m-%dT%H:%M:%SZ")

    monkeypatch.setattr(store_mod, "_now", tick_now)
    store = Store(tmp_path / "store")
    hub = RecordingHub()
    clock = FakeClock()
    made = []

    def build(vcfg: VoiceConfig | None = None, **kw):
        kw.setdefault("speaker", FakeSpeaker())
        kw.setdefault("desk_lock", threading.Lock())
        engine = laptop_engine(store, hub, vcfg or VoiceConfig(), clock=clock, **kw)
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


def laptop_engine(store, hub, vcfg, *, clock, **kw):
    from dragonos.voice.engine import VoiceEngine
    return VoiceEngine(store, hub, vcfg, clock=clock, wallclock=lambda: datetime(2026, 10, 29, 12, 0),
                       executor=InlineExecutor(), **kw)


def start(h, engine, session=None):
    s = session or tv()
    h.hub.attach(s, True)
    engine.control(s, "star")
    h.hub.clear()
    return s


def look(engine, s) -> None:
    st = engine.state(s.id)
    engine.seen(s, st.shown, st.show_seq)


def say(engine, s, text: str) -> str:
    st = engine.state(s.id)
    return engine.utterance(s, text, st.shown, st.show_seq)


def shown(engine, s) -> str | None:
    return engine.state(s.id).shown


def item_event(h, iid: str) -> None:
    h.hub.store_event(Event(1, "t", "item", iid, {}))


def lane_event(h, iid: str) -> None:
    h.hub.store_event(Event(0, "t", "lane", iid, {}))


def queue_ids(frame: dict) -> list[str]:
    return [i["id"] for i in frame["items"]]


# --- store laptop items -----------------------------------------------------------------------------------

def test_safe_permission_allow_by_phrase(h):
    """Dragon test_spoken_phrase_allow_answers_200_allow: the spoken phrase plus allow, after the dwell."""
    file_laptop(h.store, "lq_1")
    engine = h.build()
    s = start(h, engine)
    assert shown(engine, s) == "lq_1"
    look(engine, s)
    h.clock.now += 2
    assert say(engine, s, "ship it allow") == "answer"
    assert h.hub.says(s.id) == [SAY_DONE]
    item = h.store.get("lq_1")
    assert item.state == "done" and item.answer == {"option_id": "allow", "text": ""}
    assert h.store.ledger_for("lq_1")[-1].endswith("by: owner · tv: allow")
    assert engine._hold.ids() == set() and engine._committing == {}       # no undo hold for laptop answers
    assert [q.id for q in engine.visible("tv")] == []


def test_allow_too_soon(h):
    """Dragon test_permission_allow_needs_dwell_on_screen."""
    file_laptop(h.store, "lq_1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    h.clock.now += 1.0
    assert say(engine, s, "ship it allow") == "too_soon"
    assert h.hub.says(s.id) == [SAY_TOO_SOON] == ["Take a moment to read it, then say it again."]
    assert h.store.get("lq_1").state == "needs-owner"
    h.clock.now += 0.6                                                     # 1.6 s on screen
    assert say(engine, s, "ship it allow") == "answer"
    assert h.store.get("lq_1").answer["option_id"] == "allow"


def test_allow_needs_the_card_read_to_the_end(h):
    file_laptop(h.store, "lq_1")
    engine = h.build()
    s = start(h, engine)
    h.clock.now += 2
    assert say(engine, s, "ship it allow") == "unread"
    assert h.hub.says(s.id) == [SAY_UNREAD]
    assert h.store.get("lq_1").state == "needs-owner"


def test_deny_needs_no_dwell(h):
    """Dragon test_deny_needs_no_dwell (nor the card read to the end)."""
    file_laptop(h.store, "lq_1")
    engine = h.build()
    s = start(h, engine)
    assert say(engine, s, "no") == "answer"
    assert h.hub.says(s.id) == [SAY_DENIED] == ["Denied."]
    assert h.store.get("lq_1").answer == {"option_id": "deny", "text": ""}


def test_risky_allow_never_by_voice_but_no_denies(h):
    """Dragon test_risky_permission_never_allows_by_voice_but_no_denies."""
    file_laptop(h.store, "lq_1", command="whoami")
    engine = h.build()
    s = tv()
    h.hub.attach(s, True)
    [frame] = h.hub.of(s.id, "question")
    assert [o["id"] for o in frame["question"]["options"]] == ["deny"]
    assert frame["question"]["artifact"]["text"] == "whoami"
    engine.control(s, "star")
    look(engine, s)
    h.clock.now += 2
    h.hub.clear()
    assert say(engine, s, "ship it allow") == "laptop_text"
    assert h.hub.says(s.id) == [SAY_LAPTOP_KEYBOARD] == [
        "Allowing that needs the keyboard. Say deny to refuse it, or later."]
    assert h.store.get("lq_1").state == "needs-owner"
    h.hub.clear()
    assert say(engine, s, "no") == "answer"
    assert h.hub.says(s.id) == [SAY_DENIED]
    assert h.store.get("lq_1").answer["option_id"] == "deny"
    assert h.store.ledger_for("lq_1")[-1].endswith("tv: deny")


def test_laptop_free_text_on_a_permission_is_not_a_note(h):
    """Dragon test_laptop_free_text_is_not_saved_as_a_note: free words on a permission are never a note
    (Task 5 makes them a talk turn); the TV says how to answer."""
    file_laptop(h.store, "lq_1")
    engine = h.build()
    s = start(h, engine)
    before = list(h.store.ledger_for("lq_1"))
    assert say(engine, s, "what does this do") == "laptop_text"
    assert h.hub.says(s.id) == [PHRASE_HOW] == ["Say ship it allow, or no."]
    assert h.store.ledger_for("lq_1") == before
    assert not (h.store.root / "notes.md").exists()


def test_later_puts_deny_only_away(h):
    """ux12 test_later_parks_deny_only_off_strip_and_badge and
    test_later_on_allowable_laptop_prompt_still_just_moves."""
    file_laptop(h.store, "lq_k", command="whoami")
    file(h.store, "OPS-7", "Rename the digest OPS-7")
    engine = h.build()
    s = start(h, engine)
    assert shown(engine, s) == "lq_k" and engine.badge("tv")["count"] == 2
    assert say(engine, s, "later") == "later"
    assert [f["text"] for f in h.hub.of(s.id, "notice")] == [NOTICE_PUT_AWAY] == [
        "LAPTOP · put away · still open at the keyboard"]
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == "OPS-7"
    assert queue_ids(h.hub.of(s.id, "queue")[-1]) == ["OPS-7"]
    assert engine.badge("tv") == {"count": 1, "source": "TASK", "title": "Rename the digest OPS-7"}
    h.hub.clear()
    engine.control(s, "next")                              # navigation never wraps back onto it
    assert not [f for f in h.hub.of(s.id, "question") if f["question"]["id"] == "lq_k"]
    assert h.store.get("lq_k").state == "needs-owner"      # still open at the laptop
    assert [q.id for q in engine.visible("tv2")] == ["lq_k", "OPS-7"]   # another device still has it
    # an allowable laptop prompt: "later" just moves on
    file_laptop(h.store, "lq_1")
    item_event(h, "lq_1")
    engine.control(s, "goto", 1)
    assert shown(engine, s) == "lq_1"
    assert say(engine, s, "later") == "nav"
    assert shown(engine, s) == "OPS-7" and "lq_1" in [q.id for q in engine.visible("tv")]


def test_continue_free_text_goes_back_as_reply(h):
    """Dragon test_spoken_free_text_on_continue / test_continue_done."""
    file_laptop(h.store, "lq_d", kind="continue")
    file_laptop(h.store, "lq_c", kind="continue")          # newest first on a fresh queue
    engine = h.build()
    s = start(h, engine)
    assert shown(engine, s) == "lq_c"
    assert say(engine, s, "run the tests too") == "answer"
    assert h.hub.says(s.id) == [SAY_SENT] == ["Sent."]
    assert h.store.get("lq_c").answer == {"option_id": "_text", "text": "run the tests too"}
    assert shown(engine, s) == "lq_d"
    h.hub.clear()
    assert say(engine, s, "done") == "unread"               # an option on a text card needs the read
    look(engine, s)
    assert say(engine, s, "done") == "answer"
    assert h.hub.says(s.id)[-1] == SAY_DONE
    assert h.store.get("lq_d").answer == {"option_id": "done", "text": ""}


def test_ask_option_by_phrase(h):
    """Dragon test_ask_option_by_phrase."""
    file_laptop(h.store, "lq_a", kind="ask")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    assert say(engine, s, "ship it blue") == "answer"
    assert h.hub.says(s.id) == [SAY_SENT]
    assert h.store.get("lq_a").answer == {"option_id": "Blue", "text": ""}


def test_continue_nav_words_are_text_except_next(h):
    """Dragon test_continue_question_sends_new_nav_words_to_the_laptop_as_text and
    test_continue_question_still_navigates_on_next."""
    file(h.store, "OPS-1")
    file_laptop(h.store, "lq_c", kind="continue")
    engine = h.build()
    s = start(h, engine)
    assert shown(engine, s) == "lq_c"                      # laptop questions go ahead of routine items
    assert say(engine, s, "go back") == "answer"
    assert h.hub.says(s.id) == [SAY_SENT]
    assert h.store.get("lq_c").answer == {"option_id": "_text", "text": "go back"}
    file_laptop(h.store, "lq_c2", kind="continue")
    item_event(h, "lq_c2")
    engine.control(s, "goto", 1)
    assert shown(engine, s) == "lq_c2"
    h.hub.clear()
    assert say(engine, s, "scroll down") == "nav"
    assert h.hub.of(s.id, "scroll") == [{"type": "scroll", "dir": "down"}]
    assert say(engine, s, "next item") == "nav"
    assert shown(engine, s) == "OPS-1"
    assert h.store.get("lq_c2").state == "needs-owner"


def test_laptop_question_goes_ahead_of_routine_items(h):
    """Dragon test_laptop_question_goes_ahead_of_routine_items: the routine item stays on screen."""
    file(h.store, "OPS-1")
    engine = h.build()
    s = start(h, engine)
    assert shown(engine, s) == "OPS-1"
    file_laptop(h.store, "lq_1")
    item_event(h, "lq_1")
    assert [q.id for q in engine.visible("tv")] == ["lq_1", "OPS-1"]
    assert shown(engine, s) == "OPS-1"
    engine.control(s, "later")
    assert shown(engine, s) == "lq_1"


def test_withdraw_while_shown_says_withdrawn(h):
    """Review Focus 2 (TV side): dropped behind the screen (no event yet); the words say so."""
    file_laptop(h.store, "lq_1")
    engine = h.build()
    s = start(h, engine)
    h.store.transition("lq_1", "dropped", by="dragonos", note="laptop question withdrawn (keyboard)")
    assert say(engine, s, "no") == "withdrawn"
    assert h.hub.says(s.id) == [SAY_WITHDRAWN] == ["The laptop took that one back."]
    assert h.store.get("lq_1").state == "dropped" and h.store.get("lq_1").answer is None
    assert shown(engine, s) is None and h.hub.of(s.id, "wipe")


def test_mismatched_or_missing_shown_id_refuses_laptop_verdicts(h):
    """Dragon test_mismatched_or_missing_shown_id_refuses_verdicts (the laptop half)."""
    file_laptop(h.store, "lq_1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    h.clock.now += 5
    st = engine.state(s.id)
    for said in ("ship it allow", "deny"):
        assert engine.utterance(s, said, None, st.show_seq) == "changed"
        assert engine.utterance(s, said, "lq_zzz", st.show_seq) == "changed"
        assert engine.utterance(s, said, "lq_1", None) == "changed"
    assert set(h.hub.says(s.id)) == {SAY_CHANGED}
    assert h.store.get("lq_1").state == "needs-owner"


class GateTranscriber:
    """Blocks in transcribe() until released, then returns ``text``."""

    def __init__(self, text: str):
        self.text = text
        self.entered = threading.Event()
        self.release = threading.Event()

    def transcribe(self, pcm16: bytes, rate: int) -> str:
        self.entered.set()
        assert self.release.wait(10)
        return self.text


def test_withdraw_during_transcription_never_allows_the_next_question(h):
    """Dragon test_withdraw_during_transcription_never_allows_the_next_question."""
    tr = GateTranscriber("ship it allow")
    file_laptop(h.store, "lq_y")
    file_laptop(h.store, "lq_x")                            # newest first on a fresh queue
    engine = h.build(transcriber=tr)
    s = start(h, engine)
    assert shown(engine, s) == "lq_x"
    look(engine, s)
    h.clock.now += 5
    st = engine.state(s.id)
    out = {}
    t = threading.Thread(target=lambda: out.setdefault(
        "r", engine.audio(s, b"\0\0" * 100, 16000, st.shown, st.show_seq)))
    t.start()
    assert tr.entered.wait(5)
    h.store.transition("lq_x", "dropped", by="dragonos", note="laptop question withdrawn (keyboard)")
    item_event(h, "lq_x")
    assert shown(engine, s) == "lq_y"                       # auto-shown
    look(engine, s)
    h.clock.now += 5
    tr.release.set()
    t.join(10)
    assert out["r"] == ("changed", "ship it allow")
    assert h.hub.says(s.id)[-1] == SAY_CHANGED
    assert h.store.get("lq_y").state == "needs-owner"


def test_tv_and_desk_race_one_answer(h):
    """Review Focus 3: the desk answers between the TV's verdict and its deferred commit: one done
    transition (the desk's), and the TV says it was already answered."""
    file_laptop(h.store, "lq_1")

    class RaceLock:
        """The desk lock; the desk's answer lands just before the TV's commit takes it."""

        def __init__(self):
            self.lock = threading.Lock()
            self.raced = False

        def __enter__(self):
            if not self.raced:
                self.raced = True
                with self.lock:
                    answer_item(h.store, None, "lq_1", "deny", "", "desk")
            self.lock.acquire()
            return self

        def __exit__(self, *exc):
            self.lock.release()

    engine = h.build(desk_lock=RaceLock())
    s = start(h, engine)
    assert say(engine, s, "no") == "answer"
    assert h.hub.says(s.id) == [SAY_ALREADY_ANSWERED]
    ledger = h.store.ledger_for("lq_1")
    assert [ln for ln in ledger if ln.endswith(": deny")] == [ledger[-1]] and ledger[-1].endswith("desk: deny")
    assert h.store.get("lq_1").state == "done"


def test_undo_after_laptop_answer(h):
    file_laptop(h.store, "lq_1")
    engine = h.build()
    s = start(h, engine)
    say(engine, s, "no")
    h.hub.clear()
    assert say(engine, s, "undo") == "undo"
    assert h.hub.says(s.id) == [SAY_UNDO_LAPTOP] == ["That went to the laptop — I can't take it back."]
    assert h.store.get("lq_1").state == "done"


def test_expired_laptop_item_is_withdrawn_on_the_tv(h):
    file_laptop(h.store, "lq_1", expires_in=-5)
    engine = h.build()
    s = start(h, engine)
    assert say(engine, s, "no") == "answer"
    assert h.hub.says(s.id) == [SAY_WITHDRAWN]
    assert h.store.get("lq_1").state == "needs-owner"      # the sweep drops it; the TV never answers it


def test_laptop_arrival_cue(h):
    """Dragon test_laptop_arrival_cue_once_per_arrival_rate_limited and ux12
    test_deny_only_arrival_while_busy_says_keyboard."""
    file(h.store, "OPS-1")
    engine = h.build()
    s = start(h, engine)                                    # OPS-1 on screen, session open
    file_laptop(h.store, "lq_1")
    item_event(h, "lq_1")
    assert [f["text"] for f in h.hub.of(s.id, "notice")] == ["LAPTOP · needs permission"]
    assert h.hub.says(s.id) == ["New from the laptop: needs permission."]
    h.clock.now += 5
    h.hub.clear()
    file_laptop(h.store, "lq_2", kind="ask")
    item_event(h, "lq_2")
    assert [f["text"] for f in h.hub.of(s.id, "notice")] == ["LAPTOP · has a question"]
    assert h.hub.says(s.id) == []                           # within 20 s: no second spoken line
    h.clock.now += 16
    h.hub.clear()
    file_laptop(h.store, "lq_3", command="whoami")
    item_event(h, "lq_3")
    assert [f["text"] for f in h.hub.of(s.id, "notice")] == ["LAPTOP · needs the keyboard"]
    assert h.hub.says(s.id) == [SAY_NEW_KEYBOARD]
    assert shown(engine, s) == "OPS-1"


def test_no_arrival_cue_when_screen_idle_or_no_session(h):
    """Dragon test_no_arrival_cue_when_screen_idle_or_no_session."""
    engine = h.build()
    s = start(h, engine)                                    # nothing on screen
    file_laptop(h.store, "lq_1")
    item_event(h, "lq_1")
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == "lq_1"
    assert h.hub.says(s.id) == [] and h.hub.of(s.id, "notice") == []
    s2 = tv("tv-2", "tv2")
    file(h.store, "OPS-1")
    item_event(h, "OPS-1")
    h.hub.attach(s2, True)                                  # connected, no star
    h.hub.clear()
    file_laptop(h.store, "lq_9")
    item_event(h, "lq_9")
    assert h.hub.says(s2.id) == [] and h.hub.of(s2.id, "notice") == []


# --- lane prompts -----------------------------------------------------------------------------------------

def _lane_item(h, iid: str = "T-1", title: str = "Write the smoke test"):
    from dragonos.store.items import Item
    h.store.save(Item(id=iid, kind="task", state="in-progress", title=title))


def test_lane_prompt_allow_by_phrase(h):
    runner = FakeRunner()
    _lane_item(h)
    runner.add("T-1", h.tmp.as_posix(), permission_prompt("p1"))
    engine = h.build(runner=runner)
    s = start(h, engine)
    assert shown(engine, s) == "lane:T-1:p1"
    look(engine, s)
    h.clock.now += 2
    assert say(engine, s, "ship it allow") == "answer"
    assert runner.replies == [("T-1", "p1", {"answers": None, "decision": "allow", "text": ""})]
    assert h.hub.says(s.id) == [SAY_DONE]
    assert h.store.ledger_for("T-1")[-1].endswith("by: owner · tv: lane allow")
    assert [q.id for q in engine.visible("tv")] == []


def test_lane_prompt_risky_is_deny_only(h):
    runner = FakeRunner()
    _lane_item(h)
    runner.add("T-1", h.tmp.as_posix(), permission_prompt("p1", tool_input={"command": "whoami"}))
    engine = h.build(runner=runner)
    s = start(h, engine)
    look(engine, s)
    h.clock.now += 2
    assert say(engine, s, "ship it allow") == "laptop_text"
    assert h.hub.says(s.id) == [SAY_LAPTOP_KEYBOARD] and runner.replies == []
    assert say(engine, s, "no") == "answer"
    assert runner.replies == [("T-1", "p1", {"answers": None, "decision": "deny", "text": ""})]
    assert h.hub.says(s.id)[-1] == SAY_DENIED
    assert h.store.ledger_for("T-1")[-1].endswith("tv: lane deny")


def test_lane_ask_option_by_phrase(h):
    runner = FakeRunner()
    _lane_item(h)
    runner.add("T-1", h.tmp.as_posix(), question_prompt("q1"))
    engine = h.build(runner=runner)
    s = start(h, engine)
    look(engine, s)
    assert say(engine, s, "ship it blue") == "answer"
    assert runner.replies == [("T-1", "q1", {"answers": {"Which colour?": "Blue"}, "decision": None,
                                             "text": ""})]
    assert h.hub.says(s.id) == [SAY_SENT]
    runner.add("T-1", h.tmp.as_posix(), question_prompt("q2"))
    lane_event(h, "T-1")
    assert shown(engine, s) == "lane:T-1:q2"
    assert say(engine, s, "green, please") == "answer"
    assert runner.replies[-1] == ("T-1", "q2", {"answers": {"Which colour?": "green, please"},
                                                "decision": None, "text": ""})
    assert h.store.ledger_for("T-1")[-1].endswith("tv: lane reply")


def test_lane_prompt_answered_at_the_desk_meanwhile(h):
    runner = FakeRunner()
    _lane_item(h)
    runner.add("T-1", h.tmp.as_posix(), permission_prompt("p1"))
    engine = h.build(runner=runner)
    s = start(h, engine)
    runner.lanes.get("T-1").pending = None                   # answered at the desk, no event yet
    assert say(engine, s, "no") == "withdrawn"
    assert h.hub.says(s.id) == [SAY_WITHDRAWN] and runner.replies == []


def test_lane_event_refreshes_queue(h):
    runner = FakeRunner()
    file(h.store, "OPS-1")
    _lane_item(h)
    engine = h.build(runner=runner)
    s = start(h, engine)
    assert engine.badge("tv")["count"] == 1
    runner.add("T-1", h.tmp.as_posix(), permission_prompt("p1"))
    lane_event(h, "T-1")
    assert queue_ids(h.hub.of(s.id, "queue")[-1]) == ["lane:T-1:p1", "OPS-1"]
    assert [i["label"] for i in h.hub.of(s.id, "queue")[-1]["items"]] == ["LANE", "TASK"]
    assert engine.badge("tv")["count"] == 2
    assert [f["text"] for f in h.hub.of(s.id, "notice")] == ["LANE · needs permission"]
    h.hub.clear()
    lane_event(h, "OPS-1")                                  # a lane event for an item without a lane
    runner.lanes.get("T-1").pending = None
    lane_event(h, "T-1")
    assert queue_ids(h.hub.of(s.id, "queue")[-1]) == ["OPS-1"]


def test_no_runner_no_lane_questions(h):
    _lane_item(h)
    engine = h.build()
    assert engine.visible("tv") == []


def test_laptop_helpers():
    from dragonos.voice.protocol import Artifact, Option, Question
    assert laptop.LATER_WORDS == frozenset({"later", "not now", "come back to this"})
    assert laptop.PERMISSION_DWELL_S == 1.5
    assert laptop.TV_NAV_ON_TEXT == frozenset({("next", None), ("scroll_down", None), ("scroll_up", None),
                                               ("details", None)})   # 5c B12: "details" never answers
    assert laptop.store_option(None) == "_text" and laptop.store_option("deny") == "deny"
    assert laptop.reply_line("deny") == SAY_DENIED
    assert laptop.reply_line("allow") == laptop.reply_line("done") == SAY_DONE
    assert laptop.reply_line(None) == laptop.reply_line("Blue") == SAY_SENT
    perm = Question(id="lane:T:p", source="laptop", title="t", body="", options=[Option("allow", "Allow")],
                    artifact=Artifact("code", "", "x"), item_class=None, voice_approvable=True,
                    kind="permission")
    ask = Question(id="lane:T:q", source="laptop", title="t", body="Which colour?",
                   options=[Option("Red", "Red")], artifact=Artifact("none"), item_class=None,
                   voice_approvable=True, kind="ask")
    assert laptop.lane_reply_args(perm, permission_prompt(), "allow", "") == {"decision": "allow", "text": ""}
    assert laptop.lane_reply_args(ask, question_prompt(), "Red", "") == {"answers": {"Which colour?": "Red"},
                                                                         "text": ""}
    assert laptop.lane_reply_args(ask, question_prompt(), None, "teal") == {
        "answers": {"Which colour?": "teal"}, "text": ""}
    lq = Question(id="lq", source="laptop", title="t", body="", options=[Option("allow", "Allow"),
                  Option("deny", "Deny")], artifact=Artifact("code", "", "x"), item_class=None,
                  voice_approvable=True, kind="permission")
    assert laptop.verdict("ship it allow", lq, "ship it") == ("allow", "")
    assert laptop.verdict("what", lq, "ship it") is None


def test_lane_reply_fallback_keys_by_the_question_not_the_why():
    """R12a: on a lane ask the body is the item title (the why) when the question was not trimmed; when
    ``lane_ask`` cannot read the prompt any more, the answer is still keyed by the question text."""
    from dragonos.voice.queue import questions_from_lanes
    runner = FakeRunner()
    multi = [{"question": "Which colour?\nPick one.", "header": "C", "multiSelect": False,
              "options": [{"label": "Red", "description": "warm"}, {"label": "Blue"}]}]
    lane = runner.add("T-1", "C:/r/repo", question_prompt(questions=multi))
    [q] = questions_from_lanes([({"id": "T-1", "title": "Fix the build", "state": "running"}, lane)])
    assert q.body == "Fix the build" and q.details.startswith("Which colour?\nPick one.\n- Red")
    broken = question_prompt(questions=[])                  # lane_ask(broken) is None
    assert laptop.lane_reply_args(q, broken, "Red", "") == {"answers": {"Which colour?\nPick one.": "Red"},
                                                            "text": ""}
    assert laptop.lane_reply_args(q, broken, None, "teal") == {
        "answers": {"Which colour?\nPick one.": "teal"}, "text": ""}


def test_choose_line_on_a_laptop_card_is_numbered(h):
    """5c: OK on a laptop chip says the phrase and the chip number (numbers from Question.options, C8)."""
    file_laptop(h.store, "lq_1")
    engine = h.build()
    s = start(h, engine)
    q = engine.visible("tv")[0]
    n = [o.id for o in q.options].index("deny") + 1
    engine.choose(s, "lq_1", "deny")
    assert h.hub.says(s.id) == [f"To choose that, say: ship it {n}."]


def test_details_on_a_continue_card_is_not_text(h):
    """5c B12: "details" on a laptop text card sends the details frame; it is never sent to the laptop."""
    file_laptop(h.store, "lq_c", kind="continue")
    engine = h.build()
    s = start(h, engine)
    assert shown(engine, s) == "lq_c"
    q = engine.visible("tv")[0]
    assert say(engine, s, "Show details.") == "nav"
    assert h.hub.of(s.id, "details") == [{"type": "details", "text": q.details or q.body}]
    assert h.hub.says(s.id) == []
    assert h.store.get("lq_c").state == "needs-owner" and h.store.get("lq_c").answer is None
