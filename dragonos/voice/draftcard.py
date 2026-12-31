"""The TV's side of a draft (Plan 4c Task 6): what the engine runs, under the desk lock, for a new task.

The lines and the order of the checks are Dragon's; the draft itself is a store item
(``voice.drafts``) and Start goes through ``answer_item``, which starts a Plan 2 lane. Every function here
writes the store, so the caller holds the desk lock and never the engine lock.
"""
from __future__ import annotations

import logging

from dragonos.desk.answers import AnswerError, answer_item
from dragonos.store.items import Item
from dragonos.voice import drafts
from dragonos.voice.protocol import Question
from dragonos.voice.say import (SAY_ALREADY_ANSWERED, SAY_BRIEF_UPDATED, SAY_BUDGET, SAY_CANCELLED, SAY_CHANGED,
                                SAY_NO_BRIEF, SAY_NO_PROJECTS, SAY_SORRY, SAY_START_FAILED, SAY_STARTED,
                                SAY_WHICH_PROJECT)

log = logging.getLogger("dragonos.voice.drafts")


def which_project(projects: dict[str, str]) -> str:
    return SAY_WHICH_PROJECT.format(names=" or ".join(projects)) if projects else SAY_NO_PROJECTS


def status_line(item: Item, projects: dict[str, str]) -> str:
    """What to say about a draft edited without a talk: what it still needs, else "Here's the brief."."""
    if not item.project or item.project not in projects:
        return which_project(projects)
    if not drafts.brief_of(item):
        return SAY_NO_BRIEF
    return SAY_BRIEF_UPDATED


def open_draft(store, text: str, *, words_as_brief: bool,
               capability_words=()) -> tuple[Item | None, dict[str, str], str]:
    """"new task ...": (the draft to show, the projects map, the line to say when no talk follows).

    The waiting draft is reused; else a new one, with the project the words name and, when no talk follows
    (``words_as_brief``), the words after the trigger as its brief. No projects: (None, {}, SAY_NO_PROJECTS).
    v0.12.0 D7: words that name a recipe (``drafts.recipe_draft``) seed the brief, project, needs and rubric
    from it, talk or not; a recipe never starts a lane (the draft still waits for Start)."""
    projects = drafts.projects_map(store)
    if not projects:
        return None, projects, SAY_NO_PROJECTS
    words = drafts.after_trigger(text)
    item = drafts.open_draft(store)
    seeded = drafts.recipe_draft(store, words, projects, capability_words) if words.strip() else None
    if seeded is not None:
        project, brief, fields = seeded
        if item is None:
            item = drafts.new_draft(store, project, brief, fields)
            log.info("voice: new task draft %s from recipe %s (project %s)", item.id, fields["recipe"],
                     item.project or "unset")
        else:
            item = drafts.apply_recipe(store, item.id, project, brief, fields) or item
    elif item is None:
        brief = drafts.clean_brief(words) if words_as_brief else ""
        item = drafts.new_draft(store, drafts.mentioned_project(text, projects), brief)
        log.info("voice: new task draft %s (project %s)", item.id, item.project or "unset")
    elif words_as_brief and words.strip():
        item = drafts.edit(store, item.id, *drafts.words_edit(words, projects)) or item
    return item, projects, status_line(item, projects) if words_as_brief else ""


def apply_reply(store, item_id: str, reply: str) -> str:
    """Apply a drafting reply's PROJECT / BRIEF lines to the draft (Dragon ``_draft_reply``); the words to
    say: the spoken part, else "Here's the brief." when the draft changed, else "Sorry, that didn't work."."""
    projects = drafts.projects_map(store)
    project, brief, spoken = drafts.parse_reply(reply, projects)
    changed = drafts.edit(store, item_id, project, brief) is not None
    return spoken or (SAY_BRIEF_UPDATED if changed else SAY_SORRY)


def apply_words(store, item_id: str, text: str) -> str:
    """No talk: the owner's words on the draft card are the draft (``drafts.words_edit``); the line to say."""
    projects = drafts.projects_map(store)
    rest = drafts.done_when(text)
    if rest is not None:   # v0.12.0 D3: "done when ..." sets the draft's rubric, never its brief
        item = drafts.set_rubric(store, item_id, rest)
    else:
        item = drafts.edit(store, item_id, *drafts.words_edit(text, projects))
    if item is None:
        try:
            item = store.get(item_id)
        except KeyError:
            return SAY_ALREADY_ANSWERED
    return status_line(item, projects)


def refusal_line(store, e: AnswerError) -> str:
    err = e.body.get("error")
    if e.status == 429:
        return SAY_BUDGET.format(reason=str(err).rstrip(". "))
    if err == "draft incomplete":
        if e.body.get("missing") == "brief":
            return SAY_NO_BRIEF
        return which_project(drafts.projects_map(store))
    if err == "stale":
        return SAY_CHANGED
    if e.status == 404 or err == "not answerable":
        return SAY_ALREADY_ANSWERED
    if e.status == 400:
        return SAY_SORRY
    return SAY_START_FAILED   # lanes are not running, or the lane refused to start


def commit(store, runner, q: Question, option_id: str) -> tuple[str, bool]:
    """Start or cancel the draft on screen through ``answer_item`` (via tv, expect_updated = the card's
    nonce): (the line to say, whether it went through)."""
    try:
        reply = answer_item(store, runner, q.id, option_id, "", "tv", expect_updated=q.nonce)
    except AnswerError as e:
        log.info("voice: draft %s %s refused: %s", q.id, option_id, e.body)
        return refusal_line(store, e), False
    except Exception:  # noqa: BLE001 - any start bug leaves the draft waiting, never a stuck card
        log.exception("voice: draft %s %s failed", q.id, option_id)
        return (SAY_START_FAILED if option_id == drafts.START.id else SAY_SORRY), False
    if option_id == drafts.CANCEL.id:
        return SAY_CANCELLED, True
    return SAY_STARTED.format(project=reply.get("project")), True
