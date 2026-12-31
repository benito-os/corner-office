"""VoiceEngine, voice half: utterances through the gate, the undo hold and its commit, card-only set-aside,
ledger notes, help, layout phrases, speech failures and audio.

Same harness as test_engine_screen (a real tmp Store, a recording hub, a fake clock, an inline executor).
Store stamps (``updated``) tick one second per write here, so every save has its own nonce. Dragon cases
(an earlier version) ported here name their source in the docstring.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest

import dragonos.store.store as store_mod
from dragonos.config import VoiceConfig
from dragonos.desk.answers import answer_item
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.voice import notes as notes_mod
from dragonos.voice.engine import LAST_PASSED_ON, EngineError, VoiceEngine
from dragonos.voice.say import (
    HELP_LINES, MAX_REMARKS, MAX_UTTERANCE_CHARS, SAY_AGAIN, SAY_ALL_DONE, SAY_ALREADY_ANSWERED,
    SAY_CARD_KEPT, SAY_CARD_UNSAVED, SAY_CHANGED, SAY_GONE, SAY_HELP, SAY_MISSED, SAY_NOTED,
    SAY_NOTHING_TO_UNDO, SAY_SORRY, SAY_TOO_LONG, SAY_UNDO_CANT, SAY_UNREAD, short,
)
from dragonos.voice.speech import FakeSpeaker, FakeTranscriber, NoTranscriber, SpeechError

from .test_engine_screen import FakeClock, InlineExecutor, RecordingHub, file, tv

DONE = "Done."
CARD_SAY = SAY_CARD_KEPT.format(option="approve")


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

    def build(vcfg: VoiceConfig | None = None, **kw) -> VoiceEngine:
        kw.setdefault("speaker", FakeSpeaker())
        engine = VoiceEngine(store, hub, vcfg or VoiceConfig(), desk_lock=threading.Lock(), clock=clock,
                             wallclock=lambda: datetime(2026, 10, 29, 12, 0), executor=InlineExecutor(), **kw)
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


def card(store: Store, iid: str, title: str | None = None) -> None:
    """A card-only approval (class money): never answered by voice."""
    file(store, iid, title, klass="money", kind="approval")


def start(h, engine, session=None, *, star: bool = True):
    s = session or tv()
    h.hub.attach(s, True)
    if star:
        engine.control(s, "star")
    h.hub.clear()
    return s


def look(engine, s) -> None:
    """The client read the card on screen to the end."""
    st = engine.state(s.id)
    engine.seen(s, st.shown, st.show_seq)


def say(engine, s, text: str) -> str:
    """Words said against what the screen shows now."""
    st = engine.state(s.id)
    return engine.utterance(s, text, st.shown, st.show_seq)


def shown(engine, s) -> str | None:
    return engine.state(s.id).shown


def lines(h, iid: str) -> list[str]:
    return h.store.ledger_for(iid)


def queue_ids(frame: dict) -> list[str]:
    return [i["id"] for i in frame["items"]]


# --- the brief's cases -----------------------------------------------------------------------------------


def test_ship_it_1_holds_then_commits(h):
    """Dragon test_store_server test_verdict_posts_to_desk_then_resolves (with the 4b undo hold)."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    look(engine, s)
    assert say(engine, s, "ship it 1") == "answer"
    assert h.hub.says(s.id)[0] == DONE
    assert h.store.get(first).state == "needs-owner"                # held, not yet committed
    queues = h.hub.of(s.id, "queue")
    assert queues and all(first not in queue_ids(f) for f in queues)
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] != first
    assert engine.badge("tv")["count"] == 1
    h.clock.now += 19.9
    engine.tick()
    assert h.store.get(first).state == "needs-owner"
    h.clock.now += 0.2
    engine.tick()
    assert h.store.get(first).state == "done"
    assert "tv: approve" in lines(h, first)[-1]
    assert h.store.get(first).answer == {"option_id": "approve", "text": ""}


def test_undo_within_window_restores(h):
    file(h.store, "T-1", "Rename the digest.")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    title = h.store.get(first).title
    look(engine, s)
    say(engine, s, "ship it 1")
    before = list(lines(h, first))
    h.clock.now += 5
    h.hub.clear()
    assert say(engine, s, "undo") == "undo"
    assert h.hub.says(s.id) == [f"Undone. {title.rstrip('.')} is back."]
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == first
    assert first in queue_ids(h.hub.of(s.id, "queue")[-1])
    assert lines(h, first) == before                                  # nothing was written
    h.clock.now += 30
    engine.tick()
    assert h.store.get(first).state == "needs-owner"
    h.hub.clear()
    say(engine, s, "undo")                                            # only once
    assert h.hub.says(s.id) == [SAY_NOTHING_TO_UNDO]


def test_undo_late(h):
    """Dragon test_ux8_undo test_undo_after_window_is_too_late."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    look(engine, s)
    say(engine, s, "ship it 1")
    h.clock.now += 25
    h.hub.clear()
    assert say(engine, s, "undo") == "undo"
    assert h.hub.says(s.id) == ["Too late to undo that one; it went in as approve."]
    assert h.store.get(first).state == "done"
    assert [q.id for q in engine.visible("tv")] == [i for i in ("T-1", "T-2") if i != first]


def test_nothing_to_undo(h):
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    assert say(engine, s, "take that back") == "undo"
    assert h.hub.says(s.id) == [SAY_NOTHING_TO_UNDO] == ["There's nothing to undo."]


def test_stale_show_seq_changed(h):
    """Dragon test_ux3_refusal_copy test_changed_screen_says_changed_not_answered."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    st = engine.state(s.id)
    assert engine.utterance(s, "ship it 1", st.shown, st.show_seq - 1) == "changed"
    assert h.hub.says(s.id) == ["The screen changed while you were talking. Have a look and say it again."]
    assert engine._hold.ids() == set()
    assert engine.utterance(s, "ship it 1", "T-9", st.show_seq) == "changed"     # another id named
    assert engine._hold.ids() == set() and h.store.get("T-1").state == "needs-owner"


def test_verdict_needs_shown_id_and_seq(h):
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    st = engine.state(s.id)
    assert engine.utterance(s, "ship it 1", None, st.show_seq) == "changed"
    assert engine.utterance(s, "ship it 1", st.shown, None) == "changed"
    assert h.hub.says(s.id) == [SAY_CHANGED, SAY_CHANGED]
    assert engine._hold.ids() == set()
    assert engine.utterance(s, "ship it 1", st.shown, st.show_seq) == "answer"


def test_locked_option_unread_then_ok(h):
    """Dragon test_scroll test_non_approval_verdicts_are_not_locked (+ the locked half)."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    assert say(engine, s, "ship it 1") == "unread"
    assert h.hub.says(s.id) == ["Read to the end first — it's still scrolling."]
    assert engine._hold.ids() == set()
    look(engine, s)
    assert say(engine, s, "ship it 1") == "answer"
    second = shown(engine, s)
    assert second != first
    assert say(engine, s, "ship it skip") == "answer"                 # NEVER_LOCKED: no read needed
    assert engine._hold.ids() == {first, second}


def test_edit_while_shown_refuses_old_words(h):
    """Review Focus 4: the body is edited after it was read; words said for the old screen never answer the
    new text. Dragon test_store_server test_changed_item_on_desk_refreshes_the_card (its answer half)."""
    file(h.store, "T-1", body="rename it")
    engine = h.build()
    s = start(h, engine)
    st = engine.state(s.id)
    old_seq = st.show_seq
    look(engine, s)
    file(h.store, "T-1", body="rename it AND delete it")
    engine.refresh()
    assert st.show_seq == old_seq + 1
    assert engine.utterance(s, "ship it 1", "T-1", old_seq) == "changed"
    assert engine.utterance(s, "ship it 1", "T-1", st.show_seq) == "unread"
    assert h.hub.says(s.id)[-2:] == [SAY_CHANGED, SAY_UNREAD]
    assert engine._hold.ids() == set()
    look(engine, s)
    assert say(engine, s, "ship it 1") == "answer"
    held = engine._hold.flush()
    assert held[0].nonce == h.store.get("T-1").updated               # bound to the edited filing


def test_show_seq_never_repeats_after_a_stream_drop(h):
    """Final review I2: the server drops the stream, the card is edited, the page reconnects from the ring.
    The re-show gets a new show_seq, so seen and words said for the old card at the old seq never count."""
    file(h.store, "T-1", body="rename it")
    engine = h.build()
    s = start(h, engine)
    old_seq = engine.state(s.id).show_seq
    look(engine, s)
    h.hub.detach(s)                                   # a keepalive write failed: the stream is gone
    file(h.store, "T-1", body="rename it AND delete it")
    engine.refresh()
    h.hub.clear()
    h.hub.attach(s, False)                            # the reconnect replays the ring
    q = h.hub.of(s.id, "question")[-1]
    assert q["question"]["id"] == "T-1" and q["show_seq"] > old_seq
    engine.seen(s, "T-1", old_seq)                    # the old page's seen for the old card
    assert engine.utterance(s, "ship it 1", "T-1", old_seq) == "changed"
    assert h.hub.says(s.id)[-1] == SAY_CHANGED
    assert engine._hold.ids() == set() and h.store.get("T-1").state == "needs-owner"


def test_show_seq_is_engine_wide(h):
    """Two TVs draw from one counter: no seq is ever handed out twice."""
    file(h.store, "T-1")
    engine = h.build()
    a, b = start(h, engine, tv("tv-a", "tv")), start(h, engine, tv("tv-b", "tv"))
    assert engine.state(a.id).show_seq != engine.state(b.id).show_seq


def test_answered_elsewhere_before_hold(h):
    """Dragon test_store_server test_verdict_409_leaves_queue: the desk answered it, the TV still shows the
    old frame (no bus event yet)."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    look(engine, s)
    answer_item(h.store, None, first, "skip", "", "desk")
    assert say(engine, s, "ship it 1") == "gone"
    assert h.hub.says(s.id) == [SAY_ALREADY_ANSWERED] == ["That one has already been answered."]
    assert [f["question"]["id"] for f in h.hub.of(s.id, "question")] == [i for i in ("T-1", "T-2") if i != first]
    assert engine._hold.ids() == set()
    assert h.store.get(first).answer == {"option_id": "skip", "text": ""}
    assert engine._last == LAST_PASSED_ON


def test_card_only_never_commits(h):
    """Dragon test_store_server test_card_only_store_item_never_posts, test_ux2 card-only cases."""
    card(h.store, "M-1", "Raise the price")
    engine = h.build()
    s = start(h, engine)
    assert shown(engine, s) == "M-1"
    assert say(engine, s, "ship it 1") == "card"                      # locked option, unread: still a card
    assert h.hub.says(s.id)[0] == CARD_SAY == (
        "I can't approve this one by voice; it needs the card. I've noted your choice: approve. It's set aside.")
    assert "tv: owner would choose Approve (needs card)" in lines(h, "M-1")[-1]
    assert " · by: owner · " in lines(h, "M-1")[-1]
    h.clock.now += 30
    engine.tick()
    assert h.store.get("M-1").state == "needs-owner"
    assert engine.badge("tv")["count"] == 0
    assert engine.badge("kitchen")["count"] == 1                     # another device still has it
    assert "M-1" not in queue_ids(h.hub.of(s.id, "queue")[-1])
    file(h.store, "M-1", "Raise the price", body="proposed: +5%", klass="money", kind="approval")
    engine.refresh()                                                  # re-filed: a new updated
    assert engine.badge("tv")["count"] == 1


def test_card_only_with_a_noun_label_reads_as_a_choice(h):
    """Plan 5c polish: a noun label ("Second reading") reads "your choice: ...", not "you'd Second reading"."""
    h.store.save(Item(id="M-2", kind="approval", state="needs-owner", title="Which reading?", body="", klass="money",
                      options=[Option("second", "Second reading", True), Option("skip", "Skip")]))
    engine = h.build()
    s = start(h, engine)
    assert shown(engine, s) == "M-2"
    assert say(engine, s, "ship it 1") == "card"
    assert h.hub.says(s.id)[0] == (
        "I can't approve this one by voice; it needs the card. I've noted your choice: second reading. It's set aside.")


def test_free_text_is_a_ledger_note(h):
    """Dragon test_server test_routine_remark_saved_as_note_and_model_told (ledger, not notes.md)."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    assert say(engine, s, "make it shorter") == "note"
    assert "tv note: make it shorter" in lines(h, "T-1")[-1]
    assert say(engine, s, "why is this here") == "note"
    assert "tv ask: why is this here" in lines(h, "T-1")[-1]
    assert h.hub.says(s.id) == [SAY_NOTED, SAY_NOTED] == ["Noted.", "Noted."]
    assert all(" · by: owner · " in ln for ln in lines(h, "T-1")[-2:])
    assert not (h.store.root / "notes.md").exists()
    look(engine, s)
    say(engine, s, "ship it 1")
    engine.close()
    assert h.store.get("T-1").answer == {"option_id": "approve", "text": "make it shorter"}   # asks left out


def test_free_text_with_nothing_shown_goes_to_notes_md(h):
    """Dragon test_server test_free_conversation_remark_saved_as_free_note."""
    engine = h.build()
    s = start(h, engine)
    assert say(engine, s, "remind me about the shed move") == "note"
    assert say(engine, s, "what is due today") == "note"
    text = (h.store.root / "notes.md").read_text(encoding="utf-8")
    got = [ln for ln in text.splitlines() if ln.startswith("- ")]
    assert len(got) == 2
    assert got[0].endswith('· free · "remind me about the shed move"')
    assert got[1].endswith('· free · "what is due today" · ask')
    assert h.hub.says(s.id) == [SAY_NOTED, SAY_NOTED]


def test_help_card_and_line(h):
    """Dragon test_ux11_help test_help_says_list_and_shows_card_without_note_or_turn."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    before = list(lines(h, "T-1"))
    assert say(engine, s, "what can I say") == "help"
    (frame,) = h.hub.of(s.id, "help")
    assert len(frame["lines"]) == 8 and frame["lines"] == [ln.format(phrase="ship it") for ln in HELP_LINES]
    assert not any("send it" in ln for ln in frame["lines"])
    assert h.hub.says(s.id) == [SAY_HELP.format(phrase="ship it")]
    assert h.hub.of(s.id, "question") == []                          # the item stays on screen
    assert lines(h, "T-1") == before and not (h.store.root / "notes.md").exists()


def test_help_with_nothing_shown_and_the_configured_phrase(h):
    """Dragon test_ux11_help test_help_with_nothing_shown, test_help_uses_the_configured_phrase."""
    engine = h.build(VoiceConfig(phrase="Make it so"))
    s = start(h, engine)
    assert say(engine, s, "help") == "help"
    frame = h.hub.of(s.id, "help")[0]
    assert frame["lines"][0].startswith("“make it so 2”") and "ship it" not in " ".join(frame["lines"])
    assert h.hub.says(s.id)[0].startswith("Say make it so and a number")


def test_layout_phrases(h):
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    assert say(engine, s, "regular mode") == "layout"
    assert h.hub.of(s.id, "layout")[-1] == {"type": "layout", "name": "regular"}
    assert engine.state(s.id).layout == "regular"
    assert say(engine, s, "quiet mode") == "layout"
    assert h.hub.of(s.id, "layout")[-1] == {"type": "layout", "name": "quiet"}
    assert engine.state(s.id).layout == "quiet"


def test_two_tv_sessions_one_answers(h):
    """A holds an answer: B, showing the same item, moves on at once; the commit ledgers once. Dragon
    test_server test_question_answered_elsewhere_is_not_reapproved, test_two_clients_approve_only_what_each_shows
    (their spoken halves)."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    a = start(h, engine, tv("tv-a", "tv"))
    b = start(h, engine, tv("tv-b", "kitchen"))
    first = shown(engine, a)
    assert shown(engine, b) == first
    b_seq = engine.state(b.id).show_seq
    look(engine, a)
    look(engine, b)
    say(engine, a, "ship it 1")
    assert shown(engine, b) != first
    assert h.hub.of(b.id, "question")[-1]["question"]["id"] != first
    assert first not in queue_ids(h.hub.of(b.id, "queue")[-1])
    assert engine.utterance(b, "ship it 1", first, b_seq) == "changed"       # B's old words
    h.clock.now += 21
    engine.tick()
    assert h.store.get(first).state == "done"
    assert sum("tv: approve" in ln for ln in lines(h, first)) == 1


def test_two_tv_sessions_last_item_held_wipes_the_other(h):
    file(h.store, "T-1")
    engine = h.build()
    a = start(h, engine, tv("tv-a", "tv"))
    b = start(h, engine, tv("tv-b", "kitchen"))
    look(engine, a)
    say(engine, a, "ship it 1")
    assert h.hub.of(a.id, "screen")[-1] == {"type": "screen", "state": "clear", "live": True}
    assert h.hub.types(b.id)[-3:] == ["wipe", "screen", "queue"]
    assert h.hub.of(b.id, "screen")[-1]["state"] == "black"


def test_close_flushes_held_answers(h):
    """Review Focus 1: serve shutdown commits held answers, never drops them."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    look(engine, s)
    say(engine, s, "ship it 1")
    h.clock.now += 3
    engine.close()
    assert h.store.get(first).state == "done"
    assert "tv: approve" in lines(h, first)[-1]
    engine.close()                                                    # idempotent
    assert sum("tv: approve" in ln for ln in lines(h, first)) == 1


# --- Hearth v0.11.0 B3 (ledger R4): the held frame and the undo control ----------------------------------

HELD_END = {"type": "held", "label": None}


def _held_two_tvs(h, title: str | None = None):
    """Two TVs; a answers the card it shows by voice (both cards carry ``title``). Returns (engine, a, b, first)."""
    file(h.store, "T-1", title)
    file(h.store, "T-2", title)
    engine = h.build()
    a = start(h, engine)
    b = start(h, engine, tv("tv-b", "kitchen"))
    first = shown(engine, a)
    look(engine, a)
    assert say(engine, a, "ship it 1") == "answer"
    return engine, a, b, first


def test_hold_sends_held_frame_to_the_answering_tv(h):
    title = "Rename the digest file before the Friday cutover, please."
    engine, a, b, first = _held_two_tvs(h, title)
    frames = h.hub.of(a.id)
    done_at = next(i for i, f in enumerate(frames) if f["type"] == "say" and f["text"] == DONE)
    held = [f for f in frames if f["type"] == "held"]
    assert held == [{"type": "held", "label": "Approve", "title": short(title, 40), "ms": 20000}]
    assert len(held[0]["title"]) <= 40 and held[0]["title"] != title
    assert frames.index(held[0]) > done_at                            # right after the "Done."
    assert h.hub.of(b.id, "held") == []                               # only the answering TV


def test_undo_control_undoes_and_clears_strip(h):
    engine, a, b, first = _held_two_tvs(h, "Rename the digest.")
    before = list(lines(h, first))
    h.clock.now += 5
    h.hub.clear()
    engine.control(a, "undo")
    assert h.hub.says(a.id) == ["Undone. Rename the digest is back."]   # the voice "undo" words
    assert h.hub.of(a.id, "question")[-1]["question"]["id"] == first
    assert lines(h, first) == before
    assert h.hub.of(a.id, "held") == [HELD_END] and h.hub.of(b.id, "held") == [HELD_END]
    h.clock.now += 30
    engine.tick()
    assert h.store.get(first).state == "needs-owner"


@pytest.mark.parametrize("how", ["say", "control"])
def test_another_tv_cannot_undo_this_tvs_answer(h, how):
    """Only the answering TV may undo its voice answer; the strip rule alone did not
    stop a spoken "undo" or the undo control on another TV."""
    engine, a, b, first = _held_two_tvs(h, "Rename the digest.")
    h.clock.now += 5
    h.hub.clear()
    if how == "say":
        say(engine, b, "undo")
    else:
        engine.control(b, "undo")
    assert h.hub.says(b.id) == [SAY_NOTHING_TO_UNDO]
    assert h.hub.of(a.id, "held") == []                       # a's strip and hold stay
    h.clock.now += 30
    engine.tick()
    assert h.store.get(first).state == "done"


def test_undo_control_late_says_too_late(h):
    engine, a, b, first = _held_two_tvs(h)
    h.clock.now += 25
    h.hub.clear()
    engine.control(a, "undo")
    assert h.hub.says(a.id) == ["Too late to undo that one; it went in as approve."]
    assert h.store.get(first).state == "done"
    assert all(f["question"]["id"] != first for f in h.hub.of(a.id, "question"))   # no re-show
    # Review Focus 2, server half: every TV drops the strip, and before the "Too late" line
    assert h.hub.of(a.id, "held") == [HELD_END] and h.hub.of(b.id, "held") == [HELD_END]
    frames = h.hub.of(a.id)
    late = next(i for i, f in enumerate(frames) if f["type"] == "say" and f["text"].startswith("Too late"))
    assert frames.index(HELD_END) < late


def test_card_note_in_the_window_clears_the_strip(h):
    """Fix round 1: a card-only attempt (a card note) during the window moves the last answer off the hold, so
    "undo" can no longer reach it: every TV drops the strip, the hold still commits."""
    file(h.store, "T-1")
    card(h.store, "M-1")
    engine = h.build()
    a = start(h, engine)
    b = start(h, engine, tv("tv-b", "kitchen"))
    while shown(engine, a) != "T-1":
        engine.control(a, "next")
    look(engine, a)
    assert say(engine, a, "ship it 1") == "answer"
    assert shown(engine, a) == "M-1"
    h.hub.clear()
    assert say(engine, a, "approve") == "card"
    assert h.hub.of(a.id, "held") == [HELD_END] and h.hub.of(b.id, "held") == [HELD_END]
    h.hub.clear()
    engine.control(a, "undo")                                         # nothing this TV can undo now
    assert h.hub.says(a.id) == [SAY_UNDO_CANT]
    h.clock.now += 20.1
    engine.tick()
    assert h.store.get("T-1").state == "done"


def test_second_tv_answer_clears_the_first_tvs_strip(h):
    """Fix round 1: TV B answers inside TV A's window. A's strip goes (Back on A must never undo B's answer);
    B gets its own strip; undo on B undoes B's answer only."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    a = start(h, engine)
    b = start(h, engine, tv("tv-b", "kitchen"))
    first = shown(engine, a)
    look(engine, a)
    say(engine, a, "ship it 1")
    engine.control(b, "star")                                         # B shows what is left
    second = shown(engine, b)
    assert second not in (None, first)
    look(engine, b)
    h.hub.clear()
    assert say(engine, b, "ship it 1") == "answer"
    assert h.hub.of(a.id, "held") == [HELD_END]
    assert [f["label"] for f in h.hub.of(b.id, "held")] == ["Approve"]
    h.hub.clear()
    engine.control(b, "undo")
    assert h.hub.of(b.id, "question")[-1]["question"]["id"] == second
    assert h.hub.of(a.id, "held") == [HELD_END] and h.hub.of(b.id, "held") == [HELD_END]
    h.clock.now += 20.1
    engine.tick()
    assert h.store.get(first).state == "done" and h.store.get(second).state == "needs-owner"


def test_commit_clears_strip(h):
    engine, a, b, first = _held_two_tvs(h)
    h.hub.clear()
    h.clock.now += 20.1
    engine.tick()
    assert h.store.get(first).state == "done"
    assert h.hub.of(a.id, "held") == [HELD_END] and h.hub.of(b.id, "held") == [HELD_END]


def test_close_flush_clears_strip(h):
    engine, a, b, first = _held_two_tvs(h)
    h.hub.clear()
    h.clock.now += 3
    engine.close()
    assert h.store.get(first).state == "done"
    assert h.hub.of(a.id, "held") == [HELD_END] and h.hub.of(b.id, "held") == [HELD_END]


def test_hold_commit_after_desk_answer(h):
    """Review Focus 2: the desk answers during the hold; the TV's answer is dropped with a ledger line."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    say(engine, s, "ship it 1")
    h.clock.now += 5
    answer_item(h.store, None, "T-1", "skip", "", "desk")
    engine.refresh()
    h.clock.now += 16
    engine.tick()
    item = h.store.get("T-1")
    assert item.state == "done" and item.answer == {"option_id": "skip", "text": ""}
    assert sum("needs-owner→done" in ln for ln in lines(h, "T-1")) == 1
    assert "tv answer approve not applied: not answerable" in lines(h, "T-1")[-1]
    assert " · by: dragonos · " in lines(h, "T-1")[-1]


def test_hold_commit_after_desk_edit_is_stale(h, caplog):
    file(h.store, "T-1", body="one")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    say(engine, s, "ship it 1")
    file(h.store, "T-1", body="two")       # edited at the desk during the hold
    engine.refresh()
    assert engine.badge("tv")["count"] == 0                           # still held: hidden
    h.hub.clear()
    with caplog.at_level(logging.WARNING, logger="dragonos.voice.engine"):
        h.clock.now += 21
        engine.tick()
    assert h.store.get("T-1").state == "needs-owner"
    assert "tv answer approve not applied: stale" in lines(h, "T-1")[-1]
    assert "not applied" in caplog.text
    assert engine.badge("tv")["count"] == 1                           # back where the owner can see it
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == "T-1"


def test_tts_failure_caption_only(h, caplog):
    """Review Focus 5; Dragon test_server test_speech_error_sends_caption_only."""
    class BrokenSpeaker:
        def __init__(self) -> None:
            self.calls = 0

        def synthesize(self, text: str) -> bytes:
            self.calls += 1
            raise SpeechError("piper is gone")

    file(h.store, "T-1")
    sp = BrokenSpeaker()
    engine = h.build(speaker=sp)
    s = start(h, engine, star=False)       # no recap: the words open the session on the card shown
    with caplog.at_level(logging.WARNING, logger="dragonos.voice.engine"):
        look(engine, s)
        assert say(engine, s, "ship it 1") == "answer"
        assert say(engine, s, "help") == "help"
    saids = h.hub.of(s.id, "say")
    assert sp.calls == 2 and [f["text"] for f in saids][0] == DONE and len(saids) == 2
    assert all(f["wav_b64"] == "" for f in saids)
    assert sum("tts failed" in r.getMessage() for r in caplog.records) == 1
    h.clock.now += 21
    engine.tick()
    assert h.store.get("T-1").state == "done"                         # answers commit regardless


def test_tts_failure_streak_warns_once_then_again_after_a_success(h, caplog):
    class Flaky:
        def __init__(self) -> None:
            self.fail = True

        def synthesize(self, text: str) -> bytes:
            if self.fail:
                raise SpeechError("down")
            return FakeSpeaker().synthesize(text)

    sp = Flaky()
    engine = h.build(speaker=sp)
    s = start(h, engine)
    with caplog.at_level(logging.WARNING, logger="dragonos.voice.engine"):
        say(engine, s, "undo")
        say(engine, s, "undo")
        assert sum("tts failed" in r.getMessage() for r in caplog.records) == 1
        sp.fail = False
        say(engine, s, "undo")
        assert h.hub.of(s.id, "say")[-1]["wav_b64"] != ""
        sp.fail = True
        say(engine, s, "undo")
    assert sum("tts failed" in r.getMessage() for r in caplog.records) == 2
    assert [f["wav_b64"] == "" for f in h.hub.of(s.id, "say")] == [True, True, False, True]


def test_tts_off_sends_no_wav(h):
    file(h.store, "T-1")
    engine = h.build(VoiceConfig(tts=False))
    s = start(h, engine)
    look(engine, s)
    say(engine, s, "ship it 1")
    assert h.hub.of(s.id, "say")[0] == {"type": "say", "text": DONE, "wav_b64": ""}


def test_audio_routes_transcript(h):
    """Dragon test_server test_audio_path_uses_transcriber."""
    file(h.store, "T-1")
    engine = h.build(transcriber=FakeTranscriber(["ship it 1"]))
    s = start(h, engine)
    look(engine, s)
    st = engine.state(s.id)
    assert engine.audio(s, b"\x00\x00" * 1600, 16000, st.shown, st.show_seq) == ("answer", "ship it 1")
    assert h.hub.says(s.id) == [DONE]
    assert engine._hold.ids() == {"T-1"}


def test_audio_without_backend_says_missed(h):
    file(h.store, "T-1")
    engine = h.build(transcriber=NoTranscriber())
    s = start(h, engine)
    st = engine.state(s.id)
    assert engine.audio(s, b"\x00\x00" * 1600, 16000, st.shown, st.show_seq) == ("missed", "")
    assert h.hub.says(s.id) == ["Sorry, I didn't catch that."] == [SAY_MISSED]


def test_audio_transcriber_error_says_missed(h, caplog):
    class Boom:
        def transcribe(self, pcm, rate):
            raise RuntimeError("model gone")

    engine = h.build(transcriber=Boom())
    s = start(h, engine)
    assert engine.audio(s, b"\x00\x00", 16000, None, None) == ("missed", "")
    assert h.hub.says(s.id) == [SAY_MISSED]
    assert engine.state(s.id).audio_busy is False


def test_audio_busy_on_the_same_session(h):
    file(h.store, "T-1")
    go, inside = threading.Event(), threading.Event()

    class Slow:
        def transcribe(self, pcm, rate):
            inside.set()
            go.wait(5)
            return "make it shorter"

    engine = h.build(transcriber=Slow())
    s = start(h, engine)
    st = engine.state(s.id)
    out = {}
    t = threading.Thread(target=lambda: out.update(r=engine.audio(s, b"\x00\x00", 16000, st.shown,
                                                                  st.show_seq)))
    t.start()
    assert inside.wait(5)
    for _ in range(2):
        with pytest.raises(EngineError) as e:
            engine.audio(s, b"\x00\x00", 16000, st.shown, st.show_seq)
        assert (e.value.status, e.value.body) == (429, {"error": "busy"})
    assert h.hub.says(s.id) == [SAY_AGAIN]                            # once per BUSY_SAY_S
    h.clock.now += 5
    with pytest.raises(EngineError):
        engine.audio(s, b"\x00\x00", 16000, st.shown, st.show_seq)
    assert h.hub.says(s.id) == [SAY_AGAIN, SAY_AGAIN]
    go.set()
    t.join(5)
    assert out["r"] == ("note", "make it shorter")
    assert engine.state(s.id).audio_busy is False


def test_seen_during_transcription_does_not_unlock(h):
    """Dragon test_scroll test_seen_end_during_transcription_does_not_unlock (its audio half): the words
    were spoken before the card was read to the end."""
    file(h.store, "T-1")
    holder = {}

    class SeenMeanwhile:
        def transcribe(self, pcm, rate):
            h.clock.now += 1
            look(holder["engine"], holder["s"])
            return "ship it 1"

    engine = h.build(transcriber=SeenMeanwhile())
    s = start(h, engine)
    holder.update(engine=engine, s=s)
    st = engine.state(s.id)
    assert engine.audio(s, b"\x00\x00", 16000, st.shown, st.show_seq) == ("unread", "ship it 1")
    assert engine._hold.ids() == set()


# --- routing: the rest of the gate --------------------------------------------------------------------------


def test_utterance_without_session_opens_it(h):
    """Dragon test_server test_utterance_without_session_opens_it (free words are a note, not a talk)."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine, star=False)
    st = engine.state(s.id)
    assert not st.session_live
    assert say(engine, s, "tell me more") == "note"
    assert st.session_live
    assert h.hub.of(s.id, "question") == []                          # the card on screen is not re-sent
    look(engine, s)
    assert say(engine, s, "ship it 1") == "answer"


def test_utterance_over_black_opens_and_never_approves_what_comes_back(h):
    """Dragon test_ux9_session_open test_words_over_black_never_approve_what_comes_back (spoken half)."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    old_seq = engine.state(s.id).show_seq
    engine.control(s, "wiped")
    h.hub.clear()
    assert engine.utterance(s, "ship it 1", None, old_seq) == "changed"
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == "T-1"   # star brought it back
    assert engine._hold.ids() == set()


def test_reconnect_then_utterance_is_not_refused(h):
    """Dragon test_ux9_session_open test_reconnect_then_utterance_is_not_refused (spoken half)."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    h.hub.detach(s)
    h.hub.attach(s, True)
    frame = h.hub.of(s.id, "question")[-1]
    engine.seen(s, "T-1", frame["show_seq"])
    assert engine.utterance(s, "ship it 1", "T-1", frame["show_seq"]) == "answer"


def test_approval_phrase_alone_on_a_single_option(h):
    """Dragon test_server test_approval_phrase_answers."""
    h.store.save(Item(id="T-1", kind="task", state="needs-owner", title="One way",
                      options=[Option("approve", "Approve")]))
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    assert say(engine, s, "ship it") == "answer"
    assert h.hub.says(s.id)[0] == DONE


def test_numbered_option_approves_by_voice(h):
    """Dragon test_server test_numbered_option_approves_by_voice."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    assert say(engine, s, "ship it 2") == "answer"                    # skip: never locked
    engine.close()
    assert h.store.get("T-1").answer["option_id"] == "skip"


def test_skip_option_is_not_navigation(h):
    """Dragon test_server test_skip_option_is_not_navigation: "skip" alone names a chip, so it is a note."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    assert say(engine, s, "skip") == "note"
    assert shown(engine, s) == first and "tv note: skip" in lines(h, first)[-1]
    assert say(engine, s, "ship it skip") == "answer"


@pytest.mark.parametrize("said", ["next", "next item", "Next one.", "move on", "skip this", "skip this one",
                                  "later", "not now", "come back to this"])
def test_navigation_phrase_acts_like_later(h, said):
    """Dragon test_server test_navigation_phrase_acts_like_later; test_scroll
    test_navigation_and_card_only_are_not_locked (an unread card)."""
    card(h.store, "M-1")
    file(h.store, "T-7")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    before = list(lines(h, first))
    assert say(engine, s, said) == "nav"
    assert shown(engine, s) != first
    assert h.hub.says(s.id) == [] and lines(h, first) == before


def test_navigation_on_last_item_ends_with_everything_and_mark(h):
    """Dragon test_server test_navigation_on_last_item_ends_with_everything_and_mark."""
    file(h.store, "T-7")
    engine = h.build()
    s = start(h, engine)
    assert say(engine, s, "next item") == "nav"
    assert h.hub.says(s.id) == [SAY_ALL_DONE]
    assert h.hub.of(s.id, "screen")[-1]["state"] == "mark"


def test_navigation_on_changed_screen_says_changed(h):
    """Dragon test_server test_navigation_on_changed_screen_says_changed."""
    file(h.store, "T-7")
    file(h.store, "T-8")
    engine = h.build()
    s = start(h, engine)
    other = next(i for i in ("T-7", "T-8") if i != shown(engine, s))
    st = engine.state(s.id)
    assert engine.utterance(s, "next", other, st.show_seq) == "changed"
    assert h.hub.of(s.id, "question") == []


def test_nav_with_nothing_shown(h):
    engine = h.build()
    s = start(h, engine)
    assert say(engine, s, "zoom in") == "nav"
    assert h.hub.of(s.id, "view") == [{"type": "view", "zoom": True}]


def test_near_misses_prompt_and_never_answer_or_note(h):
    """Dragon test_ux4_near_miss test_near_miss_on_nova_item_prompts_without_note_or_turn (on a store item)."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    before = list(lines(h, "T-1"))
    assert say(engine, s, "shipped it approve") == "near"
    assert say(engine, s, "ship it to") == "near"
    assert say(engine, s, "ship it now") == "near"
    assert h.hub.says(s.id) == ["Did you mean: ship it approve? Say it again.",
                                "Did you mean: ship it 2? Say it again.",
                                "Say ship it and a chip's number, for example: ship it 1."]
    assert lines(h, "T-1") == before and engine._hold.ids() == set()
    look(engine, s)
    assert say(engine, s, "ship it approve") == "answer"


@pytest.mark.parametrize("said", ["ship it approve", "ship it approved", "approve", "Approved."])
def test_card_only_attempt_is_noted_explained_and_advances(h, said):
    """Dragon test_server test_card_only_attempt_is_noted_explained_and_advances."""
    card(h.store, "M-1")
    file(h.store, "T-7")
    engine = h.build()
    s = start(h, engine)
    while shown(engine, s) != "M-1":
        engine.control(s, "next")
    h.hub.clear()
    assert say(engine, s, said) == "card"
    assert h.hub.says(s.id) == [CARD_SAY]
    assert h.hub.of(s.id, "question")[-1]["question"]["id"] == "T-7"
    assert h.store.get("M-1").state == "needs-owner" and engine._hold.ids() == set()
    notes = [ln for ln in lines(h, "M-1") if "needs card" in ln]
    # Plan 5a Task 6 (R8): the set-aside note also carries the payload the desk would confirm.
    assert len(notes) == 1 and notes[0].endswith(
        "tv: owner would choose Approve (needs card) · payload: Approve: Thing M-1")
    assert [q.id for q in engine.visible("tv")] == ["T-7"]


def test_card_only_set_aside_ledgers_payload(h):
    """Plan 5a Task 6 (R8): the spoken refusal is unchanged; the ledger note names the exact payload
    (``cards.payload_text``) that the desk's confirm panel would show for that option."""
    from dragonos.cards import payload_text
    file(h.store, "M-1", "Raise the price", body="proposed: +5%\n\nmore", klass="money", kind="approval")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    assert say(engine, s, "ship it skip") == "card"
    assert h.hub.says(s.id)[0] == SAY_CARD_KEPT.format(option="skip")   # the spoken refusal is unchanged
    expected = payload_text(h.store.get("M-1"), "skip")
    assert expected == "Skip: proposed: +5%"
    assert lines(h, "M-1")[-1].endswith(f"tv: owner would choose Skip (needs card) · payload: {expected}")
    assert h.store.get("M-1").state == "needs-owner"


def test_card_only_attempt_on_changed_screen_says_changed(h):
    """Dragon test_server test_card_only_attempt_on_changed_screen_says_changed."""
    card(h.store, "M-1")
    engine = h.build()
    s = start(h, engine)
    st = engine.state(s.id)
    assert engine.utterance(s, "ship it approve", "T-7", st.show_seq) == "changed"
    assert engine.utterance(s, "approve", None, st.show_seq) == "changed"      # the client named nothing
    assert h.hub.says(s.id) == [SAY_CHANGED, SAY_CHANGED]
    assert h.hub.of(s.id, "question") == [] and not any("needs card" in ln for ln in lines(h, "M-1"))


def test_card_only_last_item_ends_with_everything_and_clear(h):
    """Dragon test_server test_card_only_last_item_ends_with_everything_and_clear (then "hello" reopens and
    is a free note)."""
    card(h.store, "M-1")
    engine = h.build()
    s = start(h, engine)
    assert say(engine, s, "approve") == "card"
    assert h.hub.says(s.id) == [CARD_SAY, SAY_ALL_DONE]
    assert h.hub.of(s.id, "screen")[-1]["state"] == "clear"
    assert say(engine, s, "hello") == "note"
    assert engine.state(s.id).session_live
    assert (h.store.root / "notes.md").read_text(encoding="utf-8").rstrip().endswith('"hello"')


def test_card_only_note_failure_keeps_it(h, monkeypatch):
    card(h.store, "M-1")
    file(h.store, "T-7")
    engine = h.build()
    s = start(h, engine)
    while shown(engine, s) != "M-1":
        engine.control(s, "next")
    h.hub.clear()

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(h.store, "ledger", boom)
    assert say(engine, s, "approve") == "card"
    assert h.hub.says(s.id) == [SAY_CARD_UNSAVED]
    assert shown(engine, s) == "T-7"                                  # advanced
    assert "M-1" in [q.id for q in engine.visible("tv")]               # never set aside


def test_card_set_aside_persists_per_device_and_refile_shows_again(h):
    """Dragon test_ux2_card_only test_card_only_noted_relayed_parked_and_persisted and
    test_refiled_items_with_a_new_nonce_show_again_after_restart (no relay: a ledger note)."""
    state = h.tmp / "cfg"
    card(h.store, "M-1")
    file(h.store, "T-7")
    file(h.store, "T-8")
    engine = h.build(state_dir=state)
    s = start(h, engine)
    while shown(engine, s) != "M-1":
        engine.control(s, "next")
    say(engine, s, "ship it approve")
    assert "M-1" not in queue_ids(h.hub.of(s.id, "queue")[-1])
    assert engine.badge("tv")["count"] == 2
    for _ in range(3):                                                # navigation never loops back onto it
        engine.control(s, "next")
        assert shown(engine, s) in ("T-7", "T-8")
    assert (state / "devices" / "tv.yml").exists()
    engine.close()
    again = h.build(state_dir=state)                                  # a restart, same filing
    assert again.badge("tv")["count"] == 2 and again.badge("kitchen")["count"] == 3
    again.close()
    card(h.store, "M-1")                                              # re-filed: new updated
    fresh = h.build(state_dir=state)
    assert fresh.badge("tv")["count"] == 3
    assert "M-1" not in (state / "devices" / "tv.yml").read_text(encoding="utf-8")


def test_set_aside_dropped_when_the_desk_answers_it(h):
    """Dragon test_store_server test_parked_store_item_withdrawn_when_desk_drops_it."""
    state = h.tmp / "cfg"
    card(h.store, "M-1")
    engine = h.build(state_dir=state)
    s = start(h, engine)
    say(engine, s, "ship it approve")
    # Plan 5a Task 6: a card-only item needs the desk's confirm digest (v0.10.1: of confirm_text).
    from dragonos.cards import confirm_text, payload_digest
    answer_item(h.store, None, "M-1", "approve", "", "desk",
                confirm=payload_digest(confirm_text(h.store.get("M-1"), "approve",
                                                    now=datetime.now(timezone.utc))))
    engine.refresh()
    assert engine.visible("tv") == []
    assert "M-1" not in (state / "devices" / "tv.yml").read_text(encoding="utf-8")


def test_shown_item_set_aside_by_another_screen_says_gone(h):
    """Dragon test_ux3_refusal_copy test_answered_elsewhere_still_says_gone: another screen of the same device
    set the card aside while this one still shows it."""
    card(h.store, "M-1")
    engine = h.build()
    a = start(h, engine, tv("tv-a", "tv"))
    b = start(h, engine, tv("tv-b", "tv"))
    say(engine, a, "ship it approve")
    assert shown(engine, b) == "M-1"
    h.hub.clear()
    assert say(engine, b, "ship it approve") == "gone"
    assert h.hub.says(b.id) == [SAY_GONE]
    assert shown(engine, b) is None


def test_undo_after_card_note_says_it_was_passed_on(h):
    """Dragon test_ux8_undo test_undo_after_card_note_says_it_was_passed_on: the earlier answer still commits."""
    file(h.store, "T-7")
    card(h.store, "M-9")
    engine = h.build()
    s = start(h, engine)
    while shown(engine, s) != "T-7":
        engine.control(s, "next")
    look(engine, s)
    assert say(engine, s, "ship it approve") == "answer"
    assert shown(engine, s) == "M-9"
    assert say(engine, s, "approve") == "card"
    h.hub.clear()
    say(engine, s, "undo")
    assert h.hub.says(s.id) == [SAY_UNDO_CANT]
    h.clock.now += 21
    engine.tick()
    assert h.store.get("T-7").state == "done"


def test_undo_after_already_answered_does_not_reach_an_older_item(h):
    """Dragon test_store_server test_undo_after_409_does_not_reach_an_older_item."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    look(engine, s)
    say(engine, s, "ship it 1")
    second = shown(engine, s)
    look(engine, s)
    answer_item(h.store, None, second, "skip", "", "desk")
    assert say(engine, s, "ship it 1") == "gone"
    h.hub.clear()
    say(engine, s, "undo")
    assert h.hub.says(s.id) == [SAY_UNDO_CANT]
    h.clock.now += 21
    engine.tick()
    assert h.store.get(first).state == "done"


def test_undo_when_the_held_item_no_longer_needs_the_owner(h):
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    say(engine, s, "ship it 1")
    answer_item(h.store, None, "T-1", "skip", "", "desk")
    h.hub.clear()
    assert say(engine, s, "undo") == "undo"
    assert h.hub.says(s.id) == [SAY_UNDO_CANT]


def test_undo_a_later_answer_only(h):
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    first = shown(engine, s)
    look(engine, s)
    say(engine, s, "ship it 1")
    second = shown(engine, s)
    look(engine, s)
    say(engine, s, "ship it 1")
    say(engine, s, "undo")
    assert engine._hold.ids() == {first} and shown(engine, s) == second


def test_reopened_item_shows_again_and_answers_again(h):
    """Dragon test_store_server test_reopened_item_shows_again."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    say(engine, s, "ship it 1")
    h.clock.now += 21
    engine.tick()
    assert engine.visible("tv") == []
    h.store.transition("T-1", "needs-owner", by="owner", note="reopened")
    engine.refresh()
    assert shown(engine, s) == "T-1"
    look(engine, s)
    assert say(engine, s, "ship it 1") == "answer"
    engine.close()
    assert sum("tv: approve" in ln for ln in lines(h, "T-1")) == 2


def test_task_without_class_answered_by_voice(h):
    """Dragon test_store_server test_task_without_class_answered_by_voice."""
    file(h.store, "ORC-1", klass=None)
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    assert say(engine, s, "ship it 1") == "answer"
    engine.close()
    assert h.store.get("ORC-1").answer == {"option_id": "approve", "text": ""}


def test_approval_is_not_saved_as_a_note(h):
    """Dragon test_server test_approval_is_not_saved_as_a_note."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    say(engine, s, "ship it 1")
    engine.close()
    assert not any("tv note" in ln for ln in lines(h, "T-1"))
    assert not (h.store.root / "notes.md").exists()


def test_note_write_failure_says_sorry(h, monkeypatch, caplog):
    """Dragon test_server test_note_write_failure_tells_the_model_and_keeps_talking (no model here)."""
    engine = h.build()
    s = start(h, engine)

    def boom(*a, **k):
        raise OSError("read-only")
    monkeypatch.setattr(notes_mod, "append_free_note", boom)
    with caplog.at_level(logging.ERROR, logger="dragonos.voice.engine"):
        assert say(engine, s, "keep it") == "note"
    assert h.hub.says(s.id) == [SAY_SORRY]
    assert "could not save note" in caplog.text


def test_long_utterance_refused_not_noted(h):
    """Dragon test_hardening test_long_utterance_refused_not_noted."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    before = list(lines(h, "T-1"))
    assert say(engine, s, "x" * (MAX_UTTERANCE_CHARS + 1)) == "too_long"
    assert h.hub.says(s.id) == [SAY_TOO_LONG]
    assert lines(h, "T-1") == before


def test_blank_utterance_missed(h):
    engine = h.build()
    s = start(h, engine)
    assert say(engine, s, "   ") == "missed"
    assert h.hub.says(s.id) == [SAY_MISSED]


def test_remarks_capped(h):
    """Dragon test_hardening test_notes_capped: at most MAX_REMARKS remarks go with the answer; every one is
    still ledgered."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    for i in range(MAX_REMARKS + 3):
        say(engine, s, f"remark {i}")
    assert sum("tv note: remark" in ln for ln in h.store.ledger_for("T-1", 100)) == MAX_REMARKS + 3
    look(engine, s)
    say(engine, s, "ship it 1")
    engine.close()
    text = h.store.get("T-1").answer["text"]
    assert text.split(" / ") == [f"remark {i}" for i in range(MAX_REMARKS)]


def test_utterance_resets_idle_timer(h):
    """Dragon test_server test_utterance_resets_idle_timer."""
    card(h.store, "M-1")
    engine = h.build()
    s = start(h, engine)
    h.clock.now += 150                     # a card is shown: the limit is idle_reading_s (180)
    say(engine, s, "hm")
    h.clock.now += 150
    engine.tick()
    assert "wipe" not in h.hub.types(s.id)
    h.clock.now += 31
    engine.tick()
    assert "wipe" in h.hub.types(s.id)


def test_desk_sessions_are_ignored(h):
    from .test_engine_screen import desk
    file(h.store, "T-1")
    engine = h.build()
    d = desk()
    assert engine.utterance(d, "ship it 1", "T-1", 1) == "ignored"
    assert engine.audio(d, b"", 16000, None, None) == ("ignored", "")
    assert h.hub.frames == []


def test_commit_never_holds_the_engine_lock(h):
    """Lock order: the commit takes the desk lock only outside the engine lock."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    say(engine, s, "ship it 1")
    seen = []
    real = engine.desk_lock

    class Probe:
        def __enter__(self):
            seen.append(engine._lock._is_owned())
            return real.__enter__()

        def __exit__(self, *a):
            return real.__exit__(*a)

    engine.desk_lock = Probe()
    h.clock.now += 21
    engine.tick()
    assert seen == [False]
    assert h.store.get("T-1").state == "done"


def test_words_after_close_are_ignored(h):
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    engine.close()
    assert say(engine, s, "ship it 1") == "ignored"
    assert engine.audio(s, b"\x00\x00", 16000, None, None) == ("ignored", "")
    assert engine._hold.ids() == set() and h.store.get("T-1").state == "needs-owner"


# --- fix round 1 ---------------------------------------------------------------------------------------------


def test_audio_in_flight_across_close_holds_nothing(h):
    """An audio request transcribing while close() runs never holds an answer after close's flush (nothing
    would commit it); a hold made before close is committed."""
    file(h.store, "T-1")
    file(h.store, "T-2")
    inside, go = threading.Event(), threading.Event()

    class Slow:
        def transcribe(self, pcm, rate):
            inside.set()
            go.wait(5)
            return "ship it 1"

    engine = h.build(transcriber=Slow())
    s = start(h, engine)
    first = shown(engine, s)
    look(engine, s)
    assert say(engine, s, "ship it 1") == "answer"            # held before close
    second = shown(engine, s)
    look(engine, s)
    st = engine.state(s.id)
    out = {}
    t = threading.Thread(target=lambda: out.update(r=engine.audio(s, b"\x00\x00", 16000, st.shown,
                                                                  st.show_seq)))
    t.start()
    assert inside.wait(5)
    engine.close()
    go.set()
    t.join(5)
    assert out["r"] == ("ignored", "ship it 1")
    assert engine._hold.ids() == set()
    assert h.hub.says(s.id).count(DONE) == 1                  # only the answer made before close
    assert h.store.get(first).state == "done"
    assert h.store.get(second).state == "needs-owner"


def test_utterance_rechecks_closed_inside_the_lock(h):
    """close() between utterance's entry check and its op: the words are ignored, nothing is held."""
    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    real = engine._commit_due

    def close_meanwhile():
        real()
        engine._closed = True          # what close() sets before its flush
    engine._commit_due = close_meanwhile
    assert say(engine, s, "ship it 1") == "ignored"
    assert engine._hold.ids() == set() and h.hub.says(s.id) == []


def test_close_commits_every_hold_even_if_a_refresh_raises(h, caplog):
    file(h.store, "T-1")
    file(h.store, "T-2")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    say(engine, s, "ship it 1")
    look(engine, s)
    say(engine, s, "ship it 1")
    assert len(engine._hold.ids()) == 2
    real = engine.refresh
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("refresh broke")
        real()
    engine.refresh = flaky
    with caplog.at_level(logging.ERROR, logger="dragonos.voice.engine"):
        engine.close()
    assert h.store.get("T-1").state == "done" and h.store.get("T-2").state == "done"
    assert engine._committing == {} and engine._sender_stop
    assert "refresh broke" in caplog.text


def test_unexpected_commit_error_is_ledgered_as_internal(h, monkeypatch, caplog):
    import dragonos.voice.engine as engine_mod

    file(h.store, "T-1")
    engine = h.build()
    s = start(h, engine)
    look(engine, s)
    say(engine, s, "ship it 1")

    def boom(*a, **k):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(engine_mod, "answer_item", boom)
    with caplog.at_level(logging.WARNING, logger="dragonos.voice.engine"):
        h.clock.now += 21
        engine.tick()
    assert h.store.get("T-1").state == "needs-owner"
    last = lines(h, "T-1")[-1]
    assert "tv answer approve not applied: internal error" in last and " · by: dragonos · " in last
    assert "not applied: internal error" in caplog.text
    assert engine.badge("tv")["count"] == 1                   # back where the owner can see it
