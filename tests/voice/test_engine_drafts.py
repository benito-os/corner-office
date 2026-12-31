"""VoiceEngine, new task from the TV (Plan 4c Task 6): "new task ..." opens a draft store item on this TV, the
owner shapes it by voice (a talk turn whose PROJECT / BRIEF lines are saved), and "ship it start" starts a lane.

Same harness as test_engine_laptop (a real tmp Store with one second per write, a recording hub, a fake clock,
an inline executor). Talks and the runner are fakes: no CLI is spawned and no lane really starts. Dragon cases
(an earlier version) ported here name their source in the docstring.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

import dragonos.store.store as store_mod
from dragonos.config import VoiceConfig
from dragonos.lanes.runner import LaneBudget, LaneError, LaneOffline
from dragonos.store.projects import Project
from dragonos.store.store import Store
from dragonos.voice import drafts
from dragonos.voice.engine import VoiceEngine
from dragonos.voice.say import (
    SAY_ALREADY_ANSWERED, SAY_BRIEF_UPDATED, SAY_BUSY, SAY_CANCELLED, SAY_CHANGED,
    SAY_NO_BRIEF, SAY_NO_PROJECTS, SAY_PHRASE_AND_CHIP, SAY_START_FAILED, SAY_TOO_SOON, SAY_UNDO_CANT,
    SAY_UNREAD,
)
from dragonos.voice.speech import FakeSpeaker
from tests.voice.laptop_items import FakeRunner, file_laptop

from .test_engine_screen import FakeClock, InlineExecutor, RecordingHub, file, tv

REPLY = "PROJECT: demo\nBRIEF: Add a README."
STARTED = "Started in demo. Its questions will show up here."


class FakeTalks:
    """Talks stand-in: scripted replies (default REPLY); records every turn."""

    def __init__(self, replies=None) -> None:
        self.replies = list(replies or [])
        self.calls: list[tuple] = []
        self.dropped: list = []

    def busy(self) -> bool:
        return False

    def prewarm(self) -> None:
        pass

    def turn(self, key, seed, text):
        self.calls.append((key, seed, text))
        return self.replies.pop(0) if self.replies else REPLY

    def drop(self, key) -> None:
        self.dropped.append(key)


class StartRunner(FakeRunner):
    def __init__(self, fail: BaseException | None = None) -> None:
        super().__init__()
        self.fail = fail

    def start(self, item_id: str):
        if self.fail is not None:
            raise self.fail
        return super().start(item_id)


@pytest.fixture
def h(tmp_path, monkeypatch):
    stamp = {"t": datetime(2026, 10, 29, 12, 0, 0, tzinfo=timezone.utc)}

    def tick_now() -> str:   # one second per store write: every save gets its own ``updated``
        stamp["t"] += timedelta(seconds=1)
        return stamp["t"].strftime("%Y-%m-%dT%H:%M:%SZ")

    monkeypatch.setattr(store_mod, "_now", tick_now)
    store = Store(tmp_path / "store")
    for slug in ("demo", "ops"):
        d = tmp_path / "repos" / slug
        d.mkdir(parents=True)
        store.save_project(Project(slug=slug, path=str(d), name=slug))
    hub = RecordingHub()
    clock = FakeClock()
    made = []

    def build(talks="fake", runner="fake", vcfg: VoiceConfig | None = None) -> VoiceEngine:
        x.talks = FakeTalks() if talks == "fake" else talks
        x.runner = StartRunner() if runner == "fake" else runner
        engine = VoiceEngine(store, hub, vcfg or VoiceConfig(), desk_lock=threading.Lock(), runner=x.runner,
                             speaker=FakeSpeaker(), clock=clock, wallclock=lambda: datetime(2026, 10, 29, 12, 0),
                             executor=InlineExecutor(), talks=x.talks, talk_executor=InlineExecutor())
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


def say(engine, s, text: str, **kw) -> str:
    st = engine.state(s.id)
    return engine.utterance(s, text, kw.get("shown_id", st.shown), kw.get("show_seq", st.show_seq))


def look(engine, s) -> None:
    st = engine.state(s.id)
    engine.seen(s, st.shown, st.show_seq)


def ready(h, engine, s) -> None:
    """The owner reads the card to the end and it stays up past the dwell."""
    look(engine, s)
    h.clock.now += 2


def shown(engine, s):
    return engine.state(s.id).shown


def opened(h, engine, s, text: str = "new task add a readme") -> None:
    assert say(engine, s, text) == "draft"
    h.hub.clear()


# --- the brief's cases -----------------------------------------------------------------------------------

def test_new_task_opens_a_draft_item_on_screen(h):
    """Dragon test_new_task_opens_a_draft_card_and_asks_for_the_project."""
    engine = h.build(talks=FakeTalks(["Which project, demo or ops?"]))
    s = start(h, engine)
    assert say(engine, s, "new task make the gallery only show approved signs") == "draft"
    item = h.store.get("TV-1")
    assert (item.kind, item.source, item.extra, item.state, item.body) == (
        "task", "tv", {"draft": True}, "needs-owner", drafts.NO_BRIEF)
    assert shown(engine, s) == "TV-1"
    q = h.hub.of(s.id, "question")[-1]["question"]
    assert (q["title"], q["why"], q["kind"], q["source"], q["voice_approvable"]) == (   # 5c: the card
        "Start this task?", "NEW TASK · which project?", "task", "conversation", True)
    [(key, seed, text)] = h.talks.calls
    assert key == "TV-1" and "demo: " in seed and "ops: " in seed and "BRIEF:" in seed
    assert text == ("[Current draft] PROJECT: unset · BRIEF: (none yet)\n"
                    "[Owner said] new task make the gallery only show approved signs")
    assert h.hub.says(s.id) == ["Which project, demo or ops?"]


def test_reply_updates_the_brief_and_reshows(h):
    """Dragon test_edit_by_talking_updates_brief_and_bumps_show_seq."""
    engine = h.build()
    s = start(h, engine)
    seq_before = {}

    def note_seq(_key, _seed, _text):
        seq_before["seq"] = engine.state(s.id).show_seq
        return REPLY
    h.talks.turn = note_seq
    assert say(engine, s, "new task add a readme") == "draft"
    item = h.store.get("TV-1")
    assert (item.body, item.title, item.project) == ("Add a README.", "NEW TASK · demo", "demo")
    frames = h.hub.of(s.id, "question")
    assert frames[-1]["question"]["body"] == "Add a README." and frames[-1]["show_seq"] > seq_before["seq"]
    assert h.hub.says(s.id) == [SAY_BRIEF_UPDATED]
    h.talks.turn = FakeTalks(["Narrowed it.\nBRIEF: Add a short README."]).turn
    assert say(engine, s, "make it short") == "talk"
    assert h.store.get("TV-1").body == "Add a short README." and h.hub.says(s.id)[-1] == "Narrowed it."


def test_start_needs_read_and_dwell(h):
    """Dragon test_start_needs_the_card_on_screen_long_enough (+ read to the end)."""
    engine = h.build()
    s = start(h, engine)
    opened(h, engine, s)
    assert say(engine, s, "ship it start") == "unread"
    assert h.hub.says(s.id) == [SAY_UNREAD]
    look(engine, s)
    h.clock.now += 1
    assert say(engine, s, "ship it start") == "too_soon"
    assert h.hub.says(s.id)[-1] == SAY_TOO_SOON
    assert h.runner.started == [] and h.store.get("TV-1").state == "needs-owner"
    h.clock.now += 1
    assert say(engine, s, "ship it start") == "answer"
    assert h.runner.started == ["TV-1"]


def test_start_runs_a_lane(h):
    """Dragon test_ship_it_start_launches_exactly_the_brief."""
    engine = h.build()
    s = start(h, engine)
    opened(h, engine, s)
    ready(h, engine, s)
    assert say(engine, s, "ship it start") == "answer"
    assert h.runner.started == ["TV-1"]
    item = h.store.get("TV-1")
    assert (item.state, item.options, item.extra["draft"], item.body) == (
        "in-progress", [], "started", "Add a README.")
    assert h.hub.says(s.id) == [STARTED]
    assert h.hub.of(s.id, "screen")[-1]["state"] == "clear"
    assert h.store.ledger_for("TV-1")[-1].endswith("by: owner · tv: start")
    assert [q.id for q in engine.visible("tv")] == [] and "TV-1" in h.talks.dropped
    assert say(engine, s, "undo") == "undo" and h.hub.says(s.id)[-1] == SAY_UNDO_CANT


def test_start_budget_rolls_back(h):
    """Dragon test_second_launch_refused_while_first_running: the Runner's budget says no."""
    engine = h.build(runner=StartRunner(LaneBudget("2 lanes live")))
    s = start(h, engine)
    opened(h, engine, s)
    ready(h, engine, s)
    assert say(engine, s, "ship it start") == "answer"
    assert h.hub.says(s.id) == ["Can't start it: 2 lanes live."]
    item = h.store.get("TV-1")
    assert item.state == "needs-owner" and [o.id for o in item.options] == ["start", "cancel"]
    assert item.extra["draft"] is True and shown(engine, s) == "TV-1"
    assert h.store.ledger_for("TV-1")[-1].endswith("by: dragonos · lane did not start: 2 lanes live")


@pytest.mark.parametrize("fail", [LaneError("project directory not found: x"), LaneOffline("offline"),
                                  RuntimeError("boom")])
def test_lane_failure_keeps_the_draft(h, fail):
    """Dragon test_launch_failure_keeps_the_draft / test_unexpected_launch_error_says_failed_and_logs_traceback /
    test_failed_launch_clears_launching: the draft waits again and can still be cancelled."""
    engine = h.build(runner=StartRunner(fail))
    s = start(h, engine)
    opened(h, engine, s)
    ready(h, engine, s)
    assert say(engine, s, "ship it start") == "answer"
    assert h.hub.says(s.id) == [SAY_START_FAILED]
    assert h.store.get("TV-1").state == "needs-owner" and shown(engine, s) == "TV-1"
    assert say(engine, s, "cancel") == "answer" and h.hub.says(s.id)[-1] == SAY_CANCELLED


def test_start_without_lanes_says_it_did_not_start(h):
    """Replaces Dragon test_launching_off_saves_the_brief: no runner, nothing starts, the draft stays."""
    engine = h.build(runner=None)
    s = start(h, engine)
    opened(h, engine, s)
    ready(h, engine, s)
    say(engine, s, "ship it start")
    assert h.hub.says(s.id) == [SAY_START_FAILED] and h.store.get("TV-1").state == "needs-owner"


@pytest.mark.parametrize("said", ["cancel", "ship it cancel", "ship it 2", "Forget it."])
def test_cancel_drops_the_draft(h, said):
    """Dragon test_cancel_discards_the_draft."""
    engine = h.build()
    s = start(h, engine)
    opened(h, engine, s)
    assert say(engine, s, said) == "answer"   # cancel needs no read or dwell
    assert h.hub.says(s.id) == [SAY_CANCELLED]
    assert h.store.get("TV-1").state == "dropped" and h.runner.started == []
    assert h.store.ledger_for("TV-1")[-1].endswith("by: owner · tv: cancel")
    assert h.hub.of(s.id, "screen")[-1]["state"] == "clear"


def test_no_talks_uses_the_words_as_brief(h):
    engine = h.build(talks=None)
    s = start(h, engine)
    assert say(engine, s, "new task demo add a readme") == "draft"
    item = h.store.get("TV-1")
    assert (item.body, item.project, item.title) == ("demo add a readme", "demo", "NEW TASK · demo")
    assert h.hub.says(s.id) == [SAY_BRIEF_UPDATED]
    assert say(engine, s, "add a readme and a licence") == "draft"   # no talk: the words are the brief
    assert h.store.get("TV-1").body == "add a readme and a licence"


def test_no_talks_asks_for_what_is_missing(h):
    engine = h.build(talks=None)
    s = start(h, engine)
    say(engine, s, "new task add a readme")
    assert h.hub.says(s.id) == ["Which project? demo or ops."]
    say(engine, s, "ops")
    item = h.store.get("TV-1")
    assert (item.project, item.body) == ("ops", "add a readme") and h.hub.says(s.id)[-1] == SAY_BRIEF_UPDATED


def test_new_task_on_laptop_card_is_not_a_trigger(h):
    file_laptop(h.store, "lq_1", kind="continue")
    engine = h.build()
    s = start(h, engine)
    assert shown(engine, s) == "lq_1"
    assert say(engine, s, "new task add a readme") != "draft"
    assert [i.id for i in h.store.list_items() if drafts.is_draft(i)] == []


# --- the rest of Dragon's server-flow cases ----------------------------------------------------------------

def test_project_named_in_the_request_is_preset(h):
    """Dragon test_project_named_in_the_request_is_preset."""
    engine = h.build(talks=FakeTalks(["What should it do?"]))
    s = start(h, engine)
    say(engine, s, "start a task in ops")
    assert h.store.get("TV-1").title == "NEW TASK · ops"
    shown_q = h.hub.of(s.id, "question")[-1]["question"]
    assert (shown_q["title"], shown_q["why"]) == ("Start this task?", "NEW TASK · ops")   # 5c: the card


def test_new_task_on_a_card_opens_the_draft_and_start_moves_on(h):
    """Dragon test_ship_it_one_starts_and_draft_goes_ahead_of_the_queue: "new task" over another card opens
    the draft on this TV; "ship it 1" starts it and the other card comes back."""
    file(h.store, "OPS-7")
    engine = h.build()
    s = start(h, engine)
    assert shown(engine, s) == "OPS-7"
    opened(h, engine, s)
    assert shown(engine, s) == "TV-1"
    ready(h, engine, s)
    say(engine, s, "ship it 1")
    assert h.runner.started == ["TV-1"] and h.hub.says(s.id) == [STARTED]
    assert shown(engine, s) == "OPS-7"


def test_existing_draft_is_reused(h):
    engine = h.build()
    s = start(h, engine)
    opened(h, engine, s)
    say(engine, s, "next")
    opened(h, engine, s, "new task")
    assert shown(engine, s) == "TV-1" and [i.id for i in h.store.list_items() if drafts.is_draft(i)] == ["TV-1"]


@pytest.mark.parametrize("said", ["shipped it start", "ship it go"])
def test_near_miss_of_start_is_a_prompt_not_a_brief_edit(h, said):
    """Dragon test_near_miss_of_start_is_a_prompt_not_a_brief_edit (UX-4)."""
    engine = h.build()
    s = start(h, engine)
    opened(h, engine, s)
    ready(h, engine, s)
    n = len(h.talks.calls)
    assert say(engine, s, said) == "near"
    text = h.hub.says(s.id)[-1]
    assert text.startswith("Did you mean: ship it start?") or text == SAY_PHRASE_AND_CHIP.format(phrase="ship it")
    assert len(h.talks.calls) == n and h.runner.started == []


@pytest.mark.parametrize("said", ["start", "ship it", "Start it please"])
def test_start_needs_the_phrase_and_the_option(h, said):
    """Dragon test_start_needs_the_phrase_and_the_option: anything else is a drafting turn."""
    engine = h.build(talks=FakeTalks([REPLY, "Say ship it start when ready."]))
    s = start(h, engine)
    opened(h, engine, s)
    ready(h, engine, s)
    assert say(engine, s, said) == "talk"
    assert h.hub.says(s.id) == ["Say ship it start when ready."] and h.runner.started == []
    assert h.talks.calls[-1][2].endswith(f"[Owner said] {said}")
    assert "PROJECT: demo · BRIEF: Add a README." in h.talks.calls[-1][2]


@pytest.mark.parametrize("kw", [{"shown_id": None}, {"shown_id": "OPS-7"}, {"show_seq": None}])
def test_start_needs_the_shown_id(h, kw):
    """Dragon test_start_needs_the_shown_id."""
    engine = h.build()
    s = start(h, engine)
    opened(h, engine, s)
    ready(h, engine, s)
    assert say(engine, s, "ship it start", **kw) == "changed"
    assert h.hub.says(s.id) == [SAY_CHANGED] and h.runner.started == []


def test_brief_change_between_words_and_verdict_never_starts_the_new_brief(h):
    """Dragon test_brief_change_between_words_and_verdict_never_launches_the_new_brief /
    test_start_refused_when_the_card_changed_after_the_words: words said at the old show_seq change nothing."""
    engine = h.build(talks=FakeTalks([REPLY, "Changed.\nBRIEF: Delete the gallery page."]))
    s = start(h, engine)
    opened(h, engine, s)
    ready(h, engine, s)
    old_seq = engine.state(s.id).show_seq
    say(engine, s, "actually change it")
    assert h.store.get("TV-1").body == "Delete the gallery page."
    assert say(engine, s, "ship it start", show_seq=old_seq) == "changed"
    assert h.hub.says(s.id)[-1] == SAY_CHANGED and h.runner.started == []


def test_start_with_a_stale_nonce_is_refused(h):
    """The desk edited the draft after the card was shown: the store's ``updated`` no longer matches."""
    engine = h.build()
    s = start(h, engine)
    opened(h, engine, s)
    ready(h, engine, s)
    q = engine._pending("TV-1")
    item = h.store.get("TV-1")
    item.body = "Something else."
    h.store.save(item)
    from dragonos.voice import draftcard
    assert draftcard.commit(h.store, h.runner, q, "start") == (SAY_CHANGED, False)
    assert h.runner.started == []


def test_start_without_session_needs_a_new_read(h):
    """Dragon test_start_without_session_is_refused (UX-9): the words reopen the session, but the card must be
    read again first."""
    engine = h.build()
    s = start(h, engine)
    opened(h, engine, s)
    ready(h, engine, s)
    engine.control(s, "wiped")
    h.hub.clear()
    assert say(engine, s, "ship it start", shown_id="TV-1") == "unread"
    assert h.hub.says(s.id)[-1] == SAY_UNREAD and h.runner.started == []


def test_unknown_project_is_never_set_and_start_asks(h):
    """Dragon test_unknown_project_is_never_set_and_start_asks."""
    engine = h.build(talks=FakeTalks(["Sure.\nPROJECT: secret-repo\nBRIEF: Add a README."]))
    s = start(h, engine)
    opened(h, engine, s)
    item = h.store.get("TV-1")
    assert item.title == "NEW TASK · which project?" and item.body == "Add a README."
    ready(h, engine, s)
    say(engine, s, "ship it start")
    assert h.hub.says(s.id) == ["Which project? demo or ops."] and h.runner.started == []


def test_start_with_no_brief_yet_is_refused(h):
    """Dragon test_start_with_no_brief_yet_is_refused."""
    engine = h.build(talks=FakeTalks(["What should it do?"]))
    s = start(h, engine)
    opened(h, engine, s, "new task in demo")
    ready(h, engine, s)
    say(engine, s, "ship it start")
    assert h.hub.says(s.id) == [SAY_NO_BRIEF] and h.runner.started == []


def test_i_want_to_is_free_talk_not_a_task(h):
    """Dragon test_i_want_to_is_free_talk_not_a_task (M1)."""
    engine = h.build(talks=FakeTalks(["Sure.", "Okay."]))
    s = start(h, engine)
    assert say(engine, s, "I want to know what's next") == "talk"
    assert [i.id for i in h.store.list_items() if drafts.is_draft(i)] == []
    assert all("BRIEF:" not in seed for _k, seed, _t in h.talks.calls)


def test_no_projects_configured(tmp_path):
    """Dragon test_no_projects_configured."""
    store = Store(tmp_path / "store")
    hub = RecordingHub()
    engine = VoiceEngine(store, hub, VoiceConfig(), desk_lock=threading.Lock(), speaker=FakeSpeaker(),
                         clock=FakeClock(), executor=InlineExecutor(), talks=FakeTalks(),
                         talk_executor=InlineExecutor())
    try:
        s = tv()
        hub.attach(s, True)
        engine.control(s, "star")
        hub.clear()
        engine.utterance(s, "new task fix it", None, engine.state(s.id).show_seq)
        assert hub.says(s.id) == [SAY_NO_PROJECTS] and store.list_items() == []
    finally:
        engine.close()
        store.close()


def test_cancel_after_start_is_already_answered(h):
    """Dragon test_cancel_during_launch_is_refused: the started draft no longer takes a cancel."""
    engine = h.build()
    s = start(h, engine)
    opened(h, engine, s)
    ready(h, engine, s)
    q = engine._pending("TV-1")
    say(engine, s, "ship it start")
    from dragonos.voice import draftcard
    assert draftcard.commit(h.store, h.runner, q, "cancel") == (SAY_ALREADY_ANSWERED, False)
    assert h.store.get("TV-1").state == "in-progress"


def test_busy_talk_opens_nothing(h):
    talks = FakeTalks()
    talks.busy = lambda: True
    engine = h.build(talks=talks)
    s = start(h, engine)
    assert say(engine, s, "new task add a readme") == "busy"
    assert h.hub.says(s.id) == [SAY_BUSY] and h.store.list_items() == []


# --- v0.12.0 D7: recipes (spec G9, Exercise 8) -----------------------------------------------------------

PR_RECIPE = """---
name: PR review
say: [pr review, review prs]
project: ops
needs: [browser, gpu]
done_when: [every open PR has a card; the oldest first]
---
Review the open PRs on {project}. {detail}
"""


def _recipe_file(h, text: str = PR_RECIPE, slug: str = "pr-review"):
    d = h.store.root / "recipes"
    d.mkdir(exist_ok=True)
    (d / f"{slug}.md").write_text(text, encoding="utf-8")


def test_recipe_detail_drops_project_word(h):
    """Exercise 3: the project word the owner said is not repeated in the brief."""
    _recipe_file(h)
    engine = h.build(talks=None)
    s = start(h, engine)
    assert say(engine, s, "new task pr review ops") == "draft"
    assert h.store.get("TV-1").body == "Review the open PRs on ops."


@pytest.mark.parametrize("talk", [False, True])
def test_draft_from_recipe(h, talk):
    """Exercise 8: the body is the filled recipe, extra.recipe the slug, needs filtered to the capability
    words, the rubric from done_when, the why names the recipe, and nothing starts."""
    _recipe_file(h)
    engine = h.build(talks=FakeTalks(["Here it is."]) if talk else None)
    s = start(h, engine)
    assert say(engine, s, "new task PR review, start with the oldest") == "draft"
    item = h.store.get("TV-1")
    assert item.body == "Review the open PRs on ops. start with the oldest"
    assert (item.project, item.state, item.title) == ("ops", "needs-owner", "NEW TASK · ops")
    assert item.extra["recipe"] == "pr-review" and item.extra["draft"] is True
    assert item.extra["needs"] == ["browser"]
    assert [(c["id"], c["text"]) for c in item.extra["rubric"]] == [
        ("r1", "every open PR has a card"), ("r2", "the oldest first")]
    q = h.hub.of(s.id, "question")[-1]["question"]
    assert (q["title"], q["why"]) == ("Start this task?", "NEW TASK · ops · recipe: PR review")
    assert h.runner.started == []
    if talk:   # the talk sees the seeded brief (it may shape it); its reply is said
        [(_key, _seed, text)] = h.talks.calls
        assert "BRIEF: Review the open PRs on ops." in text and h.hub.says(s.id) == ["Here it is."]
    else:
        assert h.hub.says(s.id) == [SAY_BRIEF_UPDATED]


def test_recipe_waits_for_start(h):
    """A recipe never starts a lane: Start on the phrase, read to the end, does."""
    _recipe_file(h)
    engine = h.build(talks=None)
    s = start(h, engine)
    say(engine, s, "new task review prs")
    assert h.runner.started == []
    ready(h, engine, s)
    say(engine, s, "ship it start")
    assert h.runner.started == ["TV-1"] and h.store.get("TV-1").extra["recipe"] == "pr-review"


def test_recipe_on_the_open_draft(h):
    """"new task <recipe>" with a draft waiting puts the recipe on that draft (no second draft)."""
    _recipe_file(h)
    engine = h.build(talks=None)
    s = start(h, engine)
    say(engine, s, "new task demo add a readme")
    say(engine, s, "new task pr review")
    [item] = h.store.list_items()
    assert (item.id, item.project, item.body) == ("TV-1", "ops", "Review the open PRs on ops.")
    assert item.extra["recipe"] == "pr-review"


def test_unknown_recipe_free_brief(h):
    """Words that name no recipe: today's free brief, byte for byte (recipes on disk or not)."""
    _recipe_file(h)
    engine = h.build(talks=None)
    s = start(h, engine)
    assert say(engine, s, "new task demo pr reviews please") == "draft"
    item = h.store.get("TV-1")
    assert (item.body, item.project, item.extra) == ("demo pr reviews please", "demo", {"draft": True})
    q = h.hub.of(s.id, "question")[-1]["question"]
    assert q["why"] == "NEW TASK · demo"


def test_bad_recipe_file_never_breaks_new_task(h):
    _recipe_file(h, "not a recipe", slug="broken")
    engine = h.build(talks=None)
    s = start(h, engine)
    assert say(engine, s, "new task demo add a readme") == "draft"
    assert h.store.get("TV-1").body == "demo add a readme"


def test_engine_takes_the_surface_capability_words(h):
    _recipe_file(h)
    engine = VoiceEngine(h.store, h.hub, VoiceConfig(), desk_lock=threading.Lock(), speaker=FakeSpeaker(),
                         clock=h.clock, executor=InlineExecutor(), capability_words=("gpu",))
    try:
        s = start(h, engine)
        say(engine, s, "new task pr review")
        assert h.store.get("TV-1").extra["needs"] == ["gpu"]
    finally:
        engine.close()
