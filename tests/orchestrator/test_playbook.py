"""Orchestrator playbook template and tick prompt."""
from pathlib import Path

import hashlib
import json

import yaml

from dragonos.config import DEFAULT_SURFACE
from dragonos.orchestrator.playbook import (PLAYBOOK, PLAYBOOK_VERSION, ensure_playbook, playbook_state,
                                            playbook_text, render, skill_text, tick_prompt, upgrade)
from dragonos.store.store import Store
from surfaces import OWNER

CARDS_LINE = (
    "Cards: list_items(rough=true); rewrite up to 10 with set_card in plain words; keep every "
    "option id; never add or remove options; prefer the owner's own phrasing from the title; "
    "for why ask what the owner needs to know in one line."
)
RUBRIC_LINE = ("Rubric: transition to done only when every rubric criterion is met; "
               "otherwise done_check.")


def test_playbook_template_key_lines():
    assert PLAYBOOK.startswith("# DragonOS orchestrator\n\n")
    assert PLAYBOOK.endswith("\n")
    assert (
        '6. End with one line: "Tick: filed F, recommended R, closed C, '
        'done-checks D, notes N, brief yes|no."\n'
    ) in PLAYBOOK
    assert (
        "Rules: never drop an item; never close a proposal, an approval or a major "
        "item yourself; never edit files; keep each tick under "
        "a few minutes of work. Items that wait for the owner (decision-queue asks, "
        "anything with options and no answer) are theirs to close: recommend, never "
        "transition them.\n"
    ) in PLAYBOOK
    for tool in ("import_queues", "list_items", "get_item", "read_pickup", "recommend",
                 "list_projects", "file_item", "transition", "done_check", "render_brief",
                 "set_card"):
        assert tool in PLAYBOOK


def test_ensure_playbook_writes_template_and_creates_dir(store_root: Path):
    store = Store(store_root)
    path = ensure_playbook(store)
    assert path == store_root / "orchestrator" / "CLAUDE.md"
    assert path.read_text(encoding="utf-8") == render(DEFAULT_SURFACE)


def test_ensure_playbook_never_overwrites_edited_file(store_root: Path):
    store = Store(store_root)
    path = ensure_playbook(store)
    path.write_text("# my own playbook\n", encoding="utf-8")
    again = ensure_playbook(store)
    assert again == path
    assert path.read_text(encoding="utf-8") == "# my own playbook\n"


# Plan 5c B2: the Cards paragraph is appended to every tick prompt (pins updated deliberately).

def test_tick_prompt_brief_due():
    assert tick_prompt("2026-10-28T09:00", brief_due=True) == (
        "Tick at 2026-10-28T09:00. Brief due: yes.\n"
        "Follow the playbook in CLAUDE.md and end with the Tick: line.\n"
        + RUBRIC_LINE + "\n" + CARDS_LINE   # v0.12.0 D3 (Task 9 conversion)
    )


def test_tick_prompt_brief_not_due():
    assert tick_prompt("2026-10-28T09:15", brief_due=False) == (
        "Tick at 2026-10-28T09:15. Brief due: no.\n"
        "Follow the playbook in CLAUDE.md and end with the Tick: line.\n"
        + RUBRIC_LINE + "\n" + CARDS_LINE   # v0.12.0 D3 (Task 9 conversion)
    )


def test_tick_prompt_with_paused_reason():
    assert tick_prompt("2026-10-28T10:00", brief_due=False,
                       paused_reason="budget cap") == (
        "Tick at 2026-10-28T10:00. Brief due: no. Resumed after pause: budget cap.\n"
        "Follow the playbook in CLAUDE.md and end with the Tick: line.\n"
        + RUBRIC_LINE + "\n" + CARDS_LINE   # v0.12.0 D3 (Task 9 conversion)
    )


# -- Plan 5c Task 3 (B2): the Cards instructions ride the tick prompt and the shipped playbook --

def test_tick_prompt_has_cards_section():
    text = tick_prompt("2026-10-30T09:00", brief_due=False)
    for needle in ("set_card", "list_items(rough=true)", "never add or remove options",
                   "keep every option id"):
        assert needle in text
    assert text.endswith(CARDS_LINE)


def test_playbook_has_cards_section():
    assert "\n## Cards\n" in PLAYBOOK
    rules = PLAYBOOK.index("\nRules: ")
    cards = PLAYBOOK.index("\n## Cards\n")
    assert cards > rules                       # after the rules
    section = PLAYBOOK[cards:]
    for needle in ("set_card", "list_items(rough=true)", "never add or remove options",
                   "keep every option id", "up to 10"):
        assert needle in section
    assert PLAYBOOK.count("Tick: filed F") == 1


def test_playbook_capability_sentence_comes_from_the_surface():
    import dataclasses
    from dragonos.orchestrator.playbook import playbook_text
    from dragonos.placement import capability_phrase
    from surfaces import OWNER
    assert capability_phrase() in PLAYBOOK
    zebra = dataclasses.replace(OWNER, capability_words=("zebra-cap",))
    assert capability_phrase(zebra) in playbook_text(zebra)
    assert "plotter" not in playbook_text(zebra)


# -- Task 5 (D4): the playbook as a versioned skill file --

def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record(store_root: Path) -> dict:
    return json.loads((store_root / "orchestrator" / "playbook.json").read_text(encoding="utf-8"))


def test_skill_frontmatter_parses():
    text = skill_text()
    assert text.startswith("---\n")
    front = yaml.safe_load(text.split("---\n", 2)[1])
    assert front["name"] == "dragonos-orchestrator"
    assert front["metadata"]["version"] == PLAYBOOK_VERSION == 2
    assert front["description"].strip()
    body = render(OWNER)
    assert not body.startswith("---") and "{capability_phrase}" not in body
    assert body.startswith("# DragonOS orchestrator\n")


def test_fresh_store_current(store_root: Path):
    store = Store(store_root)
    path = ensure_playbook(store, OWNER)
    assert path.read_text(encoding="utf-8") == render(OWNER)
    assert _record(store_root) == {"version": 2, "sha256": _sha(render(OWNER))}
    assert playbook_state(store, OWNER) == ("current", 2)


def test_edited_playbook_gets_new_file(store_root: Path):
    store = Store(store_root)
    path = ensure_playbook(store, OWNER)
    (store_root / "orchestrator" / "playbook.json").unlink()      # the box: no record
    path.write_text("# my own playbook\n", encoding="utf-8")
    assert playbook_state(store, OWNER)[0] == "edited"
    msg = upgrade(store, OWNER, today="2026-11-05")
    assert "--replace" in msg and "CLAUDE.md.new" in msg
    assert (path.parent / "CLAUDE.md.new").read_text(encoding="utf-8") == render(OWNER)
    assert path.read_text(encoding="utf-8") == "# my own playbook\n"
    # a changed file with a record also reads edited
    path.write_text(render(OWNER) + "extra\n", encoding="utf-8")
    assert playbook_state(store, OWNER)[0] == "edited"


def test_upgrade_replace_keeps_backup(store_root: Path):
    store = Store(store_root)
    path = ensure_playbook(store, OWNER)
    path.write_text("# my own playbook\n", encoding="utf-8")
    upgrade(store, OWNER, replace=True, today="2026-11-05")
    assert (path.parent / "CLAUDE.md.bak-2026-11-05").read_text(encoding="utf-8") == "# my own playbook\n"
    assert path.read_text(encoding="utf-8") == render(OWNER)
    assert playbook_state(store, OWNER) == ("current", 2)


def test_behind_upgrades_in_place(store_root: Path):
    store = Store(store_root)
    v1 = playbook_text(OWNER)
    path = store_root / "orchestrator" / "CLAUDE.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(v1, encoding="utf-8", newline="\n")
    # untouched 0.11.0 file, no record: behind (v1)
    assert playbook_state(store, OWNER) == ("behind", 1)
    (path.parent / "playbook.json").write_text(json.dumps({"version": 1, "sha256": _sha(v1)}), encoding="utf-8")
    assert playbook_state(store, OWNER) == ("behind", 1)
    msg = upgrade(store, OWNER, today="2026-11-05")
    assert "v1" in msg and "v2" in msg
    assert path.read_text(encoding="utf-8") == render(OWNER)
    assert not (path.parent / "CLAUDE.md.new").exists()
    assert playbook_state(store, OWNER) == ("current", 2)
    assert upgrade(store, OWNER, today="2026-11-05") == "current"


def test_tick_prompt_cards_line_until_current():
    behind = tick_prompt("2026-11-05T09:00", brief_due=False)
    assert behind.endswith(CARDS_LINE)
    current = tick_prompt("2026-11-05T09:00", brief_due=False, current=True)
    assert "Cards:" not in current
    assert current == ("Tick at 2026-11-05T09:00. Brief due: no.\n"
                       "Follow the playbook in CLAUDE.md and end with the Tick: line.")


def test_skill_body_has_cards_as_a_tick_step():
    body = render(OWNER)
    assert "\n## Cards\n" not in body
    assert "6. Cards: list_items(rough=true)" in body
    assert body.count("Tick: filed F") == 1


def test_tick_prompt_rubric_line_until_current():
    """v0.12.0 D3 (Review Focus 5): the Rubric line rides the tick prompt, before Cards, until the
    playbook is current; the current skill says it in step 4."""
    from dragonos.orchestrator.playbook import RUBRIC
    assert "Rubric: " + RUBRIC == RUBRIC_LINE
    behind = tick_prompt("2026-11-05T09:00", brief_due=False)
    assert RUBRIC_LINE + "\n" + CARDS_LINE in behind
    current = tick_prompt("2026-11-05T09:00", brief_due=False, current=True)
    assert "Rubric:" not in current
    body = render(OWNER)
    step4 = next(line for line in body.splitlines() if line.startswith("4. "))
    assert "rubric" in step4 and "done_check" in step4 and "every criterion" in step4
