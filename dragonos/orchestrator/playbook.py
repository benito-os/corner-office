"""The orchestrator's playbook (its CLAUDE.md) and the per-tick prompt."""
from __future__ import annotations

import hashlib
import json
import shutil
from importlib.resources import files
from pathlib import Path

from dragonos.config import DEFAULT_SURFACE, Surface
from dragonos.placement import capability_phrase
from dragonos.store.store import Store

# Plan 5c B2: the Cards instructions ride every tick prompt (an existing playbook file is
# the owner's and is never rewritten); new installs also get them as a playbook section.
CARDS = ("list_items(rough=true); rewrite up to 10 with set_card in plain words; keep every "
         "option id; never add or remove options; prefer the owner's own phrasing from the "
         "title; for why ask what the owner needs to know in one line.")

# v0.12.0 D3: the rubric rule rides the tick prompt (before Cards) until the playbook is current; the
# current skill says it in step 4.
RUBRIC = "transition to done only when every rubric criterion is met; otherwise done_check."

_PLAYBOOK_TEMPLATE = """\
# DragonOS orchestrator

You are the orchestrator for this DragonOS store. You run on a timer, one short turn per tick, and you hold no rights to send, merge, publish or pay. Everything you change goes through the dragonos tools; they refuse what the rules forbid and record what you did.

Each tick:
1. import_queues.
2. list_items(state="needs-owner"): any item without a recommended option gets one from you: read it (get_item, read_pickup for its project), pick the option a careful operator would choose, and call recommend with one sentence of why. Do not answer for the owner; do not re-recommend an item that already has a recommendation.
3. list_projects, then read_pickup for projects whose pickup doc has a "Next" list: file_item(kind="task", pickup_line=<the line>) for each next step not already filed. Mark major=true only for work the owner wrote down as theirs.
4. list_items(state="in-progress") and state="blocked": when get_item shows the work finished (a lane said "Done:", a ledger line says so), call transition to done for small items, done_check for the rest. Otherwise leave them.
5. When the tick prompt says the brief is due, call render_brief with a short note (two or three lines: what needs the owner first, what changed, what you are watching).
6. End with one line: "Tick: filed F, recommended R, closed C, done-checks D, notes N, brief yes|no."

@@CAPABILITY@@

Rules: never drop an item; never close a proposal, an approval or a major item yourself; never edit files; keep each tick under a few minutes of work. Items that wait for the owner (decision-queue asks, anything with options and no answer) are theirs to close: recommend, never transition them.
""" + f"""
## Cards

Each tick: {CARDS}
"""


def playbook_text(surface: Surface = DEFAULT_SURFACE) -> str:
    """The playbook with the capability sentence built from the surface (spec G3)."""
    return _PLAYBOOK_TEMPLATE.replace("@@CAPABILITY@@", capability_phrase(surface))


PLAYBOOK = playbook_text()

PLAYBOOK_VERSION = 2
_PLACEHOLDER = "{capability_phrase}"


def skill_text() -> str:
    """The packaged SKILL.md, frontmatter included (newlines normalised to LF)."""
    text = files("dragonos.orchestrator").joinpath("SKILL.md").read_text(encoding="utf-8")
    return text.replace("\r\n", "\n")


def render(surface: Surface = DEFAULT_SURFACE) -> str:
    """The version-2 playbook: the skill body without frontmatter, capability sentence filled."""
    text = skill_text()
    if text.startswith("---\n"):
        text = text.split("\n---\n", 1)[1]
    return text.replace(_PLACEHOLDER, capability_phrase(surface))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _paths(store: Store) -> tuple[Path, Path]:
    base = Path(store.root) / "orchestrator"
    return base / "CLAUDE.md", base / "playbook.json"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _record(store: Store, text: str) -> None:
    _write(_paths(store)[1], json.dumps({"version": PLAYBOOK_VERSION, "sha256": _sha(text)}) + "\n")


def _recorded(record_path: Path) -> dict | None:
    try:
        data = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def ensure_playbook(store: Store, surface: Surface = DEFAULT_SURFACE) -> Path:
    """Write <store>/orchestrator/CLAUDE.md from the skill only when it is missing, and record it."""
    path = _paths(store)[0]
    if not path.exists():
        text = render(surface)
        _write(path, text)
        _record(store, text)
    return path


def playbook_state(store: Store, surface: Surface = DEFAULT_SURFACE) -> tuple[str, int | None]:
    """("current" | "behind" | "edited", recorded version). A missing file reads behind.

    Behind: an untouched older text, either the recorded one (sha matches the record) or the v1 template
    rendered with this surface (a 0.11.0 file has no record). Anything else is edited by hand."""
    path, record_path = _paths(store)
    if not path.exists():
        return "behind", None
    live = _read(path)
    if live == render(surface):
        return "current", PLAYBOOK_VERSION
    rec = _recorded(record_path)
    if rec is not None and rec.get("sha256") == _sha(live):
        version = rec.get("version")
        return "behind", version if isinstance(version, int) else None
    if rec is None and live == playbook_text(surface):
        return "behind", 1
    return "edited", rec.get("version") if rec and isinstance(rec.get("version"), int) else None


def upgrade(store: Store, surface: Surface = DEFAULT_SURFACE, *, replace: bool = False, today: str) -> str:
    """Bring the live playbook to the packaged version; one line for the CLI."""
    state, version = playbook_state(store, surface)
    path = _paths(store)[0]
    text = render(surface)
    if state == "current":
        return "current"
    if state == "behind":
        _write(path, text)
        _record(store, text)
        return f"upgraded v{version if version is not None else '?'} -> v{PLAYBOOK_VERSION}"
    if replace:
        backup = path.with_name(f"CLAUDE.md.bak-{today}")
        shutil.copyfile(path, backup)
        _write(path, text)
        _record(store, text)
        return f"replaced: old file kept as {backup.name}; now v{PLAYBOOK_VERSION}"
    _write(path.with_name("CLAUDE.md.new"), text)
    return "edited by hand: wrote CLAUDE.md.new; merge it, or run upgrade --replace"


def tick_prompt(now: str, *, brief_due: bool, paused_reason: str = "", current: bool = False) -> str:
    """The user prompt for one orchestrator tick. The Rubric and Cards lines ride it until the playbook
    is current."""
    text = f"Tick at {now}. Brief due: {'yes' if brief_due else 'no'}."
    if paused_reason:
        text += f" Resumed after pause: {paused_reason}."
    text += "\nFollow the playbook in CLAUDE.md and end with the Tick: line."
    if not current:
        text += "\nRubric: " + RUBRIC + "\nCards: " + CARDS
    return text
