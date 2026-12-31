"""voice.converse.Talks (Plan 4c Task 5): one warm claude process at most, one talk per key.

Fake stream and conversation classes record start, turn and close; no CLI is ever spawned. Dragon cases
(an earlier version's dragon/tests/test_server.py 669-930) ported here name their source in the docstring.
"""
from __future__ import annotations

import threading

import pytest

from dragonos.voice.converse import TalkBusy, TalkError, Talks
from dragonos.voice.talk import ConversationError


class World:
    """Every fake process made, so the tests can count the live ones."""

    def __init__(self) -> None:
        self.streams: list[FakeStream] = []
        self.convs: list[FakeConv] = []
        self.max_live = 0

    def live(self) -> int:
        return sum(1 for s in self.streams if s.started and not s.closed)

    def note(self) -> None:
        self.max_live = max(self.max_live, self.live())


class FakeStream:
    def __init__(self, world: World, seed: str, fail_on: int | None = None, start_fails: bool = False):
        self.world, self.seed, self.fail_on, self.start_fails = world, seed, fail_on, start_fails
        self.started = False
        self.closed = False
        self.turns: list[str] = []
        self.first_seed: str | None = None
        self.session_id: str | None = None
        self.gate: threading.Event | None = None
        self.entered = threading.Event()

    def start(self) -> None:
        if self.start_fails:
            raise ConversationError("could not start claude")
        self.started = True
        self.world.note()

    def turn(self, text: str) -> str:
        self.start()
        if not self.turns:
            self.first_seed = self.seed
        self.turns.append(text)
        self.entered.set()
        if self.gate is not None:
            assert self.gate.wait(5)
        if self.closed:
            raise ConversationError("closed")
        if self.fail_on == len(self.turns):
            raise ConversationError("stream died")
        self.session_id = "sess-1"
        return f"stream reply to: {text}"

    def close(self) -> None:
        self.closed = True


class FakeConv:
    def __init__(self, world: World, seed: str, fail: bool = False):
        self.world, self.seed, self.fail = world, seed, fail
        self.turns: list[str] = []
        self.session_id: str | None = None
        self.resumed: str | None = None

    def turn(self, text: str) -> str:
        if not self.turns:
            self.resumed = self.session_id
        self.turns.append(text)
        if self.fail:
            raise ConversationError("per-turn died")
        self.session_id = self.session_id or "sess-2"
        return f"reply to: {text}"


def make(world: World, *, fail_on=None, start_fails=False, conv_fail=False, streams=True) -> Talks:
    def stream_factory(seed: str) -> FakeStream:
        s = FakeStream(world, seed, fail_on, start_fails)
        world.streams.append(s)
        return s

    def conversation_factory(seed: str) -> FakeConv:
        c = FakeConv(world, seed, conv_fail)
        world.convs.append(c)
        return c

    return Talks(stream_factory=stream_factory if streams else None, conversation_factory=conversation_factory)


def test_prewarm_spawns_one_process_and_is_idempotent():
    """Dragon test_star_prespawns_stream / test_star_twice_keeps_one_spare."""
    w = World()
    talks = make(w)
    talks.prewarm()
    talks.prewarm()
    assert len(w.streams) == 1 and w.streams[0].started and w.streams[0].seed == ""
    assert w.streams[0].turns == []          # warm, nothing sent yet
    talks.turn("OPS-1", "seed one", "why")
    talks.prewarm()                           # the talk holds the live process: no second one
    assert len(w.streams) == 1 and w.live() == 1


def test_prewarm_without_stream_factory_does_nothing():
    w = World()
    talks = make(w, streams=False)
    talks.prewarm()
    assert w.streams == []
    assert talks.turn("OPS-1", "s", "hi") == "reply to: hi"
    assert [c.seed for c in w.convs] == ["s"]


def test_prewarm_failure_never_raises_and_warns_once_per_streak(caplog):
    w = World()
    talks = make(w, start_fails=True)
    with caplog.at_level("WARNING", logger="dragonos.voice.converse"):
        talks.prewarm()
        talks.prewarm()
    assert len([r for r in caplog.records if "prewarm" in r.getMessage()]) == 1
    assert w.live() == 0


def test_first_turn_adopts_the_warm_process_with_its_seed():
    """Dragon test_star_prespawns_stream: the pre-spawned process takes the item's talk and its seed."""
    w = World()
    talks = make(w)
    talks.prewarm()
    assert talks.turn("OPS-1", "SEED-1", "why") == "stream reply to: why"
    assert talks.turn("OPS-1", "SEED-1", "and then") == "stream reply to: and then"
    assert len(w.streams) == 1
    s = w.streams[0]
    assert s.first_seed == "SEED-1" and s.turns == ["why", "and then"]
    assert w.convs == []                      # the per-turn runner is never used


def test_free_talk_adopts_the_warm_process():
    """Dragon test_free_conversation_uses_prespawned_stream: key None, seed ""."""
    w = World()
    talks = make(w)
    talks.prewarm()
    assert talks.turn(None, "", "hi") == "stream reply to: hi"
    assert len(w.streams) == 1 and w.streams[0].first_seed == ""


def test_one_talk_per_key_reused():
    """Dragon test_conversation_reused_per_question."""
    w = World()
    talks = make(w, streams=False)
    talks.turn("OPS-1", "s", "why")
    talks.turn("OPS-1", "s", "and then")
    assert len(w.convs) == 1 and w.convs[0].turns == ["why", "and then"]


def test_new_key_closes_the_old_process_one_alive_at_most():
    """Dragon test_second_question_spawns_its_own_stream, under the one-process rule: live count never > 1."""
    w = World()
    talks = make(w)
    talks.prewarm()
    for key in ("A", "B", "C"):
        assert talks.turn(key, f"seed {key}", f"about {key}") == f"stream reply to: about {key}"
        assert w.live() == 1
    assert w.max_live == 1
    assert [s.turns for s in w.streams] == [["about A"], ["about B"], ["about C"]]
    assert [s.closed for s in w.streams] == [True, True, False]
    # back to A: its process is gone; it carries on per-turn, resuming the session it had
    assert talks.turn("A", "seed A", "again") == "reply to: again"
    assert w.convs[0].seed == "seed A" and w.convs[0].resumed == "sess-1"
    assert w.live() == 1 and w.max_live == 1


def test_stream_failure_falls_back_to_per_turn_resume():
    """Dragon test_dead_stream_falls_back_to_per_turn_conversation / test_fallback_resumes_stream_session."""
    w = World()
    talks = make(w, fail_on=2)
    assert talks.turn("OPS-1", "SEED", "one") == "stream reply to: one"
    assert talks.turn("OPS-1", "SEED", "two") == "reply to: two"
    assert w.streams[0].closed
    [c] = w.convs
    assert c.seed == "SEED" and c.resumed == "sess-1"   # context carries over via --resume
    assert talks.turn("OPS-1", "SEED", "three") == "reply to: three"
    assert len(w.convs) == 1 and c.turns == ["two", "three"]   # the fallback is that key's talk now


def test_second_failure_raises_talk_error():
    """Dragon test_failed_turn_says_sorry (the Talks half)."""
    w = World()
    talks = make(w, fail_on=1, conv_fail=True)
    with pytest.raises(TalkError):
        talks.turn("OPS-1", "SEED", "why")
    assert w.streams[0].closed and len(w.convs) == 1
    assert not talks.busy()


def test_concurrent_turn_raises_busy():
    """Dragon test_second_turn_while_busy_says_still_thinking (the Talks half)."""
    w = World()
    talks = make(w)
    talks.prewarm()
    w.streams[0].gate = gate = threading.Event()
    out: dict = {}
    t = threading.Thread(target=lambda: out.setdefault("r", talks.turn("OPS-1", "s", "slow")))
    t.start()
    assert w.streams[0].entered.wait(5)
    assert talks.busy()
    with pytest.raises(TalkBusy):
        talks.turn("OPS-2", "s2", "fast")
    with pytest.raises(TalkBusy):
        talks.turn("OPS-1", "s", "same key")
    gate.set()
    t.join(5)
    assert out["r"] == "stream reply to: slow" and not talks.busy()
    assert len(w.streams) == 1


def test_drop_closes_the_talks_process_and_starts_over():
    """Dragon test_answered_question_closes_its_stream / test_blank_drops_conversations (per key)."""
    w = World()
    talks = make(w)
    talks.prewarm()
    talks.turn("OPS-1", "s", "why")
    talks.drop("OPS-1")
    talks.drop("OPS-1")                        # idempotent
    assert w.streams[0].closed and w.live() == 0
    talks.turn("OPS-1", "s", "again")
    assert len(w.streams) == 2 and w.streams[1].turns == ["again"]


def test_drop_during_a_turn_never_falls_back():
    """Dragon test_no_fallback_after_session_dropped_stream."""
    w = World()
    talks = make(w)
    talks.prewarm()
    w.streams[0].gate = gate = threading.Event()
    err: dict = {}

    def run():
        try:
            talks.turn("OPS-1", "s", "slow")
        except TalkError as e:
            err["e"] = e

    t = threading.Thread(target=run)
    t.start()
    assert w.streams[0].entered.wait(5)
    talks.drop("OPS-1")
    gate.set()
    t.join(5)
    assert "e" in err and w.convs == []


def test_close_closes_every_process():
    """Dragon test_server_close_closes_streams."""
    w = World()
    talks = make(w)
    talks.turn("A", "s", "x")
    talks.prewarm()                             # A holds the live one: nothing new
    talks.close()
    assert all(s.closed for s in w.streams)
    talks.prewarm()
    assert len(w.streams) == 1
    with pytest.raises(TalkError):
        talks.turn("A", "s", "y")


def test_close_closes_the_warm_process():
    w = World()
    talks = make(w)
    talks.prewarm()
    talks.close()
    talks.close()
    assert w.streams[0].closed


def test_retired_talk_dropped_when_fallback_fails():
    """Dragon hardening test_retired_talk_dropped_when_fallback_fails: a retired talk whose per-turn
    fallback cannot be made is forgotten, so its key starts a fresh talk instead of hitting the closed one."""
    w = World()
    calls = {"n": 0}

    def sf(seed):
        s = FakeStream(w, seed)
        w.streams.append(s)
        return s

    def cf(seed):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("no runner")
        c = FakeConv(w, seed)
        w.convs.append(c)
        return c

    talks = Talks(stream_factory=sf, conversation_factory=cf)
    talks.turn("A", "seed A", "one")
    talks.turn("B", "seed B", "two")          # retires A's process; A's fallback cannot be made
    assert w.streams[0].closed and w.live() == 1
    assert talks.turn("A", "seed A", "three") == "stream reply to: three"   # a fresh talk for A
    assert w.streams[2].first_seed == "seed A" and w.max_live == 1
