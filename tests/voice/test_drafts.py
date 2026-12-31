"""voice.drafts and the draft card (Plan 4c Task 6): the pure parts of Dragon's tasks.py, the draft item and its
queue mapping.

Dragon cases from an earlier version's dragon/tests/test_tasks.py name their source in the docstring; they take a
projects map where Dragon took ``cfg.projects``.
"""
from __future__ import annotations

import pytest

from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store
from dragonos.desk.answers import item_json
from dragonos.voice import drafts
from dragonos.voice.queue import is_draft_question, questions_from_items

BRIEF = "Make the gallery page show only approved signs; keep the drafts page as it is."
DRAFT_REPLY = f"Got it.\nPROJECT: nova\nBRIEF: {BRIEF}"
PR = {"nova": "/m", "ops": "/o"}


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    for slug in ("nova", "ops"):
        d = tmp_path / "repos" / slug
        d.mkdir(parents=True)
        s.save_project(Project(slug=slug, path=str(d), name=slug))
    yield s
    s.close()


@pytest.mark.parametrize("said, hit", [
    ("New task: fix the gallery", True), ("start a task in nova", True), ("new task", True),
    ("I want to fix the gallery", False), ("renew task list", False), ("ship it start", False),
    ("a new taskforce", False),
])
def test_trigger(said, hit):
    """Dragon test_trigger."""
    assert (drafts.trigger(said) is not None) == hit


def test_parse_reply_takes_known_project_and_cleans_brief():
    """Dragon test_parse_reply_takes_known_project_and_cleans_brief."""
    assert drafts.parse_reply(DRAFT_REPLY, PR) == ("nova", BRIEF, "Got it.")
    assert drafts.parse_reply("Which one?\nPROJECT: nope\nBRIEF: --dangerously-skip-permissions do it", PR) == (
        None, "dangerously-skip-permissions do it", "Which one?")
    assert drafts.parse_reply("Which project, nova or ops?", PR) == (None, None, "Which project, nova or ops?")
    assert drafts.parse_reply("**PROJECT:** Ops\n**BRIEF:** x  y", PR)[:2] == ("ops", "x y")


def test_is_cancel_and_clean_brief():
    assert drafts.is_cancel("Forget it.") and drafts.is_cancel("cancel") and not drafts.is_cancel("cancel the lane")
    assert drafts.clean_brief('  "-- fix  it"  ') == "fix it"
    long = drafts.clean_brief("x" * 2000)
    assert len(long) == drafts.BRIEF_MAX and long.endswith("…")


def test_mentioned_project_needs_exactly_one_whole_word():
    assert drafts.mentioned_project("start a task in ops", PR) == "ops"
    assert drafts.mentioned_project("nova or ops", PR) is None
    assert drafts.mentioned_project("the novan one", PR) is None


def test_after_trigger_keeps_the_words():
    assert drafts.after_trigger("New task: fix the gallery") == "fix the gallery"
    assert drafts.after_trigger("start a new task — add a README") == "— add a README"
    assert drafts.clean_brief(drafts.after_trigger("start a new task — add a README")) == "add a README"
    assert drafts.after_trigger("new task") == "" and drafts.after_trigger("hello") == ""


def test_seed_and_draft_text():
    """Dragon test_new_task_opens_a_draft_card_and_asks_for_the_project (the seed and turn text)."""
    seed = drafts.seed(PR)
    assert "nova: /m, ops: /o" in seed and "BRIEF:" in seed
    item = Item(id="TV-1", kind="task", state="needs-owner", title="t", body=drafts.NO_BRIEF)
    assert drafts.draft_text(item, "make it so") == (
        "[Current draft] PROJECT: unset · BRIEF: (none yet)\n[Owner said] make it so")
    item.project, item.body = "nova", BRIEF
    assert drafts.draft_text(item, "x").startswith(f"[Current draft] PROJECT: nova · BRIEF: {BRIEF}\n")


def test_new_draft_is_a_store_item(store):
    item = drafts.new_draft(store, None, "")
    assert (item.id, item.kind, item.state, item.source, item.extra) == (
        "TV-1", "task", "needs-owner", "tv", {"draft": True})
    assert item.title == "NEW TASK · which project?" and item.body == drafts.NO_BRIEF
    assert [(o.id, o.label, o.recommended) for o in item.options] == [("start", "Start", True),
                                                                     ("cancel", "Cancel", False)]
    assert drafts.is_draft(item) and drafts.projects_map(store) == {
        "nova": store.get_project("nova").path, "ops": store.get_project("ops").path}
    second = drafts.new_draft(store, "ops", BRIEF)
    assert (second.id, second.title, second.project, second.body) == ("TV-2", "NEW TASK · ops", "ops", BRIEF)


def test_new_draft_never_overwrites_an_existing_id(store):
    """Dragon test_draft_card_is_a_pure_function_of_project_and_brief: a laptop question can never take a
    draft's id. Here the store is one id space: a draft skips an id already filed."""
    store.save(Item(id="TV-1", kind="ask", state="needs-owner", title="laptop", source="laptop"))
    item = drafts.new_draft(store, None, "")
    assert item.id == "TV-2" and store.get("TV-1").title == "laptop"


def test_draft_card_is_a_pure_function_of_project_and_brief(store):
    """Dragon test_draft_card_is_a_pure_function_of_project_and_brief: the queue's card for a draft item."""
    item = drafts.new_draft(store, "nova", BRIEF)
    [q] = questions_from_items([item_json(item)])
    assert (q.id, q.title, q.body, q.source, q.kind, q.item_class, q.voice_approvable, q.label, q.origin) == (
        "TV-1", "Start this task?", BRIEF, "conversation", "task", "code", True, None, "store")
    assert q.why == "NEW TASK · nova" and q.details == BRIEF       # 5c: the card; the brief stays the body
    assert q.nonce == item.updated and is_draft_question(q)
    assert [(o.id, o.label) for o in q.options] == [("start", "Start"), ("cancel", "Cancel")]
    started = item_json(item)
    started["extra"] = {"draft": "started"}
    assert not is_draft_question(questions_from_items([started])[0])   # a started draft is a plain task


def test_edit_and_words_edit(store):
    item = drafts.new_draft(store, None, "")
    assert drafts.edit(store, item.id, None, None) is None
    edited = drafts.edit(store, item.id, "ops", "Add a README.")
    assert (edited.title, edited.project, edited.body) == ("NEW TASK · ops", "ops", "Add a README.")
    assert drafts.words_edit("nova", PR) == ("nova", None)
    assert drafts.words_edit("in nova add a readme", PR) == ("nova", "in nova add a readme")
    store.transition(item.id, "dropped", by="owner")
    assert drafts.edit(store, item.id, "nova", "x") is None     # no longer a waiting draft


def test_draft_done_when_phrase(store):
    """v0.12.0 D3: on an open draft, "done when ..." sets the draft's rubric from the rest, replacing it; the
    brief is untouched."""
    from dragonos.voice import draftcard
    assert drafts.done_when("Done when tests pass; branch pushed") == "tests pass; branch pushed"
    assert drafts.done_when("make it done when ready") is None and drafts.done_when("done when") is None
    item = drafts.new_draft(store, "nova", BRIEF)
    draftcard.apply_words(store, item.id, "done when the gallery shows 3 signs; tests pass")
    got = store.get(item.id)
    assert got.body == BRIEF
    assert [c["text"] for c in got.extra["rubric"]] == ["the gallery shows 3 signs", "tests pass"]
    assert got.extra["draft"] is True
    draftcard.apply_words(store, item.id, "Done when, only the README changed")
    assert [c["id"] + ":" + c["text"] for c in store.get(item.id).extra["rubric"]] == \
        ["r1:only the README changed"]
    assert store.get(item.id).body == BRIEF


def test_recipe_keys_on_a_draft_and_its_why(store):
    """v0.12.0 D7: new_draft takes a recipe's keys; apply_recipe swaps an earlier recipe's keys, keeps a rubric
    the owner set when the recipe has none; the card's why names the recipe; a done-when edit keeps them."""
    from dragonos.voice import draftcard
    item = drafts.new_draft(store, "nova", "Review.", {"recipe": "pr-review", "recipe_name": "PR review",
                                                       "needs": ["browser"]})
    assert item.extra == {"recipe": "pr-review", "recipe_name": "PR review", "needs": ["browser"],
                          "draft": True}
    [q] = questions_from_items([item_json(item)])
    assert q.why == "NEW TASK · nova · recipe: PR review"
    draftcard.apply_words(store, item.id, "done when tests pass")
    got = drafts.apply_recipe(store, item.id, None, "Tidy.", {"recipe": "tidy", "recipe_name": "Tidy"})
    assert (got.project, got.body, got.title) == ("nova", "Tidy.", "NEW TASK · nova")
    assert set(got.extra) == {"draft", "rubric", "recipe", "recipe_name"} and got.extra["recipe"] == "tidy"
    store.transition(item.id, "dropped", by="owner")
    assert drafts.apply_recipe(store, item.id, "ops", "x", {"recipe": "x"}) is None


def test_a_recipe_rubric_leaves_with_its_recipe(store):
    """Final review: recipe A's rubric does not ride on a draft that now reads as recipe B (no done_when);
    an owner's "done when ..." still stays across the swap."""
    from dragonos import recipes
    from dragonos.voice import draftcard
    d = recipes.recipes_dir(store.root)
    d.mkdir(parents=True, exist_ok=True)
    (d / "pr-review.md").write_text("---\nname: PR review\nsay: [pr review]\n"
                                    "done_when: [every open PR has a card]\n---\nReview.\n",
                                    encoding="utf-8")
    _project, _brief, fields = drafts.recipe_draft(store, "pr review", {"nova": "/m"}, ())
    item = drafts.new_draft(store, "nova", "Review.", fields)
    assert [c["text"] for c in item.extra["rubric"]] == ["every open PR has a card"]
    got = drafts.apply_recipe(store, item.id, None, "Tidy.", {"recipe": "tidy", "recipe_name": "Tidy"})
    assert "rubric" not in got.extra and got.extra["recipe"] == "tidy"
    draftcard.apply_words(store, item.id, "done when tests pass")
    got = drafts.apply_recipe(store, item.id, None, "Review.", {"recipe": "pr-review",
                                                                "recipe_name": "PR review"})
    assert [c["text"] for c in got.extra["rubric"]] == ["tests pass"]
