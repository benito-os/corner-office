"""Recipes for the TV new task (v0.12.0 D7, spec G9): load, match, fill, check (dragonos.recipes)."""
from __future__ import annotations

from pathlib import Path

import pytest

from dragonos import recipes
from dragonos.voice import drafts

PR_REVIEW = """---
name: PR review
say: [pr review, review prs]
project: my-app
needs: [browser]
done_when: [every open PR has a card]
---
Review the open PRs on {project}. {detail}
"""


def _write(root: Path, slug: str, text: str) -> Path:
    d = recipes.recipes_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{slug}.md"
    p.write_text(text, encoding="utf-8")
    return p


def _recipe(slug: str, say, body: str = "Do {detail}", **kw) -> recipes.Recipe:
    return recipes.Recipe(slug=slug, name=kw.get("name", slug), say=tuple(say), project=kw.get("project"),
                          needs=tuple(kw.get("needs", ())), done_when=tuple(kw.get("done_when", ())),
                          body=body)


def test_recipes_dir_is_under_the_store(tmp_path):
    assert recipes.recipes_dir(tmp_path) == tmp_path / "recipes"


def test_load_parses_the_spec_example(tmp_path):
    _write(tmp_path, "pr-review", PR_REVIEW)
    found, problems = recipes.load(tmp_path)
    assert problems == []
    assert found == [recipes.Recipe(slug="pr-review", name="PR review", say=("pr review", "review prs"),
                                    project="my-app", needs=("browser",),
                                    done_when=("every open PR has a card",),
                                    body="Review the open PRs on {project}. {detail}")]


def test_load_without_a_directory_is_empty(tmp_path):
    assert recipes.load(tmp_path) == ([], [])


def test_load_bad_file_is_a_problem_never_a_raise(tmp_path):
    _write(tmp_path, "good", PR_REVIEW)
    _write(tmp_path, "nofence", "name: x\n")
    _write(tmp_path, "badyaml", "---\nname: [x\n---\nbody\n")
    _write(tmp_path, "nosay", "---\nname: x\n---\nbody\n")
    _write(tmp_path, "nobody", "---\nname: x\nsay: [x]\n---\n\n")
    _write(tmp_path, "typo", "---\nname: x\nsay: [x]\ndone-when: [y]\n---\nbody\n")
    (recipes.recipes_dir(tmp_path) / "notes.txt").write_text("ignored", encoding="utf-8")
    found, problems = recipes.load(tmp_path)
    assert [r.slug for r in found] == ["good"]
    assert [p.split(":")[0] for p in problems] == [
        "recipes/badyaml.md", "recipes/nobody.md", "recipes/nofence.md", "recipes/nosay.md", "recipes/typo.md"]
    assert "unknown key done-when" in problems[-1]


def test_load_reads_crlf_and_a_lone_string(tmp_path):
    _write(tmp_path, "one", "---\r\nname: One\r\nsay: do one\r\n---\r\nDo {detail}\r\n")
    [r], problems = recipes.load(tmp_path)
    assert problems == [] and r.say == ("do one",) and r.body == "Do {detail}"


def test_match_exact_on_normalised_words():
    r = _recipe("pr-review", ["pr review"])
    assert recipes.match("PR Review, garden-ops", [r]) == (r, "garden-ops")
    assert recipes.match("pr review", [r]) == (r, "")
    assert recipes.match("pr-review now", [r]) is None   # "prreview" is one word, not two


def test_longer_say_wins():
    short, long_ = _recipe("pr", ["pr"]), _recipe("pr-review", ["pr review"])
    assert recipes.match("pr review the docs", [short, long_]) == (long_, "the docs")
    assert recipes.match("pr review the docs", [long_, short]) == (long_, "the docs")
    assert recipes.match("pr the docs", [short, long_]) == (short, "the docs")


def test_no_fuzzy():
    rs = [_recipe("pr-review", ["pr review"])]
    assert recipes.match("pr reviews garden-ops", rs) is None
    assert recipes.match("pr revue", rs) is None
    assert recipes.match("the pr review", rs) is None   # a prefix of the words, never anywhere in them
    assert recipes.match("", rs) is None


def test_fill_detail_and_project():
    r = _recipe("pr-review", ["pr review"], body="Review the open PRs on {project}.\n\n{detail}")
    assert recipes.fill(r, "my-app", "Start with the oldest.") == (
        "Review the open PRs on my-app. Start with the oldest.")


def test_missing_project_falls_back():
    r = _recipe("pr-review", ["pr review"], body="Review the open PRs on {project}. {detail}")
    assert recipes.fill(r, None, "") == "Review the open PRs on the project."


def test_fill_caps_at_brief_max_and_leaves_other_braces():
    r = _recipe("big", ["big"], body="{detail} {x}")
    out = recipes.fill(r, None, "a" * (drafts.BRIEF_MAX + 50))
    assert len(out) == drafts.BRIEF_MAX and out.endswith("…")
    assert recipes.fill(r, None, "hi") == "hi {x}"


def test_check_clean_recipe_has_no_problem(tmp_path):
    _write(tmp_path, "pr-review", PR_REVIEW)
    assert recipes.check(tmp_path, ("browser", "desktop")) == []


def test_check_catches_duplicate_say(tmp_path):
    _write(tmp_path, "a", "---\nname: A\nsay: [pr review]\n---\nA {detail}\n")
    _write(tmp_path, "b", "---\nname: B\nsay: [PR Review!, other]\n---\nB {detail}\n")
    assert recipes.check(tmp_path, ("browser",)) == [
        "recipes/b.md: say 'pr review' is also in recipes/a.md"]


def test_check_unknown_slot(tmp_path):
    _write(tmp_path, "a", "---\nname: A\nsay: [a]\n---\nOn {project}: {detial}\n")
    [problem] = recipes.check(tmp_path, ("browser",))
    assert problem.startswith("recipes/a.md: unknown slot {detial}")


def test_check_unknown_needs_word(tmp_path):
    _write(tmp_path, "a", "---\nname: A\nsay: [a]\nneeds: [browser, gpu]\n---\nA\n")
    [problem] = recipes.check(tmp_path, ("browser", "desktop"))
    assert problem.startswith("recipes/a.md: needs word 'gpu' is not a capability word")


def test_check_reports_bad_files_and_long_rubrics(tmp_path):
    _write(tmp_path, "bad", "no fence\n")
    _write(tmp_path, "long", "---\nname: L\nsay: [l]\ndone_when: [a, b, c, d, e, f, g]\n---\nL\n")
    problems = recipes.check(tmp_path, ("browser",))
    assert problems[0].startswith("recipes/bad.md: missing opening front matter fence")
    assert problems[1] == "recipes/long.md: done_when has more than 6 criteria (the rest are dropped)"


@pytest.mark.parametrize("words", ["pr review my-app", "review prs: my-app"])
def test_recipe_draft_fields(tmp_path, words):
    """drafts.recipe_draft: the recipe's project (in the store) wins; needs keep capability words only;
    done_when becomes the rubric r1.."""
    _write(tmp_path, "pr-review", PR_REVIEW.replace("needs: [browser]", "needs: [browser, gpu]"))

    class S:
        root = tmp_path
    project, brief, extra = drafts.recipe_draft(S(), words, {"my-app": "/a", "other": "/o"}, ("browser",))
    assert project == "my-app"
    assert brief == "Review the open PRs on my-app."
    assert extra == {"recipe": "pr-review", "recipe_name": "PR review", "needs": ["browser"],
                     "rubric": [{"id": "r1", "text": "every open PR has a card", "met": None,
                                 "evidence": ""}]}


def test_recipe_draft_project_rule(tmp_path):
    """Recipe project not in the store: the project the detail names; none named: None (the draft asks)."""
    _write(tmp_path, "pr-review", PR_REVIEW.replace("project: my-app", "project: gone"))

    class S:
        root = tmp_path
    projects = {"demo": "/d", "ops": "/o"}
    assert drafts.recipe_draft(S(), "pr review ops first", projects, ())[0] == "ops"
    project, brief, extra = drafts.recipe_draft(S(), "pr review", projects, ("browser",))
    assert project is None and brief == "Review the open PRs on the project."
    assert drafts.recipe_draft(S(), "fix the readme", projects, ()) is None


@pytest.mark.parametrize("detail,slug,expected", [
    ("garden-ops", "garden-ops", ""),
    ("Garden-Ops, oldest first", "garden-ops", "oldest first"),
    ("on garden ops oldest first", "garden-ops", "oldest first"),
    ("gardenops", "garden-ops", ""),
    ("start with garden-ops then demo", "garden-ops", "start with then demo"),
    ("oldest first", "garden-ops", "oldest first"),
    ("garden-ops", None, "garden-ops"),
])
def test_strip_project_forms(detail, slug, expected):
    """The chosen project word (one to three tokens, hyphen or spaces) and a connector before it go."""
    assert recipes.CONNECTORS == ("on", "for", "in", "at", "of", "to")
    assert recipes.strip_project(detail, slug) == expected


def test_strip_project_partial_word_stays():
    """Only a whole-token run equal to the slug goes: a prefix of the slug stays."""
    assert recipes.strip_project("ops first", "garden-ops") == "ops first"
    assert recipes.strip_project("ops tools", "ops") == "tools"


def test_recipe_draft_strips_named_project(tmp_path):
    """The detail drops the project word it named; a hyphenated slug the mention cannot see stays."""
    _write(tmp_path, "pr-review", PR_REVIEW.replace("project: my-app\n", ""))

    class S:
        root = tmp_path
    project, brief, _extra = drafts.recipe_draft(S(), "pr review garden-ops", {"garden-ops": "/o", "demo": "/d"}, ())
    assert project is None and brief == "Review the open PRs on the project. garden-ops"
    project, brief, _extra = drafts.recipe_draft(S(), "pr review ops first", {"ops": "/o"}, ())
    assert project == "ops" and brief == "Review the open PRs on ops. first"
