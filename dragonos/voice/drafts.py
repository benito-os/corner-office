"""New task from the TV: a draft store item the owner shapes by voice, then starts as a lane.

Moved from an earlier version's dragon/tasks.py lines 60-131: ``TRIGGERS``, ``CANCEL_WORDS``, ``SEED``,
``BRIEF_MAX``, ``NO_BRIEF``, ``trigger``, ``is_cancel``, ``clean_brief``, ``mentioned_project`` and
``parse_reply`` keep Dragon's text and rules; they take the projects map (slug -> path of
``store.list_projects()``) where Dragon took ``cfg.projects``. ``draft_text`` is Dragon's
``server._draft_text``. Dragon's ``Launcher``, hook settings, init watcher and ``save_task`` stay behind:
"ship it start" starts a Plan 2 lane (``Runner.start``) through ``answer_item`` instead.

A draft is an ordinary store item: ``kind: task``, ``source: tv``, id ``TV-<n>``, state ``needs-owner``,
options Start / Cancel, ``extra.draft`` True (``"started"`` once its lane started). The store is
authoritative: its ``updated`` is the card's nonce, so a brief edited after the owner's words never starts.
"""
from __future__ import annotations

import re

from dragonos import rubric
from dragonos.store.items import Item, Option
from dragonos.voice.gate import normalize

DRAFT_SOURCE = "tv"
ID_PREFIX = "TV"
KIND = "task"
BRIEF_MAX = 1500
START = Option("start", "Start", True)
CANCEL = Option("cancel", "Cancel")
NO_BRIEF = "No brief yet. Say what the task is."
STARTED = "started"     # extra["draft"] once the lane started: no longer a draft

# "new task ...", "start a task ...": anywhere a free remark could go (not on laptop questions).
TRIGGERS = ("new task", "start a new task", "start a task", "a new task")
CANCEL_WORDS: frozenset[str] = frozenset({"cancel", "cancel it", "cancel the task", "cancel that",
                                          "discard", "discard it", "forget it", "scrap it"})

SEED = """You are helping the owner write the brief for a new Claude Code task, by voice from the TV.
The task will run in one of these projects (name: folder): {projects}.
Rules:
- Ask a short question if anything important is unclear. If the project is not clear, ask which one,
  naming only the projects above.
- Whenever the brief or the project changes, end your reply with these lines, exactly:
  PROJECT: <one project name from the list>
  BRIEF: <the whole brief as one paragraph, written as instructions to the coding session>
- Always restate the WHOLE brief on the BRIEF line, never a diff. Never start the brief with '-'.
- Before those lines say at most one short spoken sentence. No lists, no markdown.
- You cannot start the task. The owner starts it by saying the confirmation phrase on the TV."""

# v0.12.0 D3: "done when a; b" on an open draft sets its rubric (rubric.parse_done_when), replacing it.
_DONE_WHEN = re.compile(r"^\s*done\s+when\b[\s,:;.-]*(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)

_PROJECT_LINE = re.compile(r"^\s*\**PROJECT\**\s*:\s*\**\s*([A-Za-z0-9_-]+)", re.MULTILINE)
_BRIEF_LINE = re.compile(r"^\s*\**BRIEF\**\s*:\s*\**\s*(.+)$", re.MULTILINE)


def trigger(text: str) -> str | None:
    """If ``text`` starts a task draft, the text (stripped); else None."""
    said = normalize(text)
    for t in TRIGGERS:
        if said == t or said.startswith(t + " "):
            return text.strip()
    return None


def is_cancel(text: str) -> bool:
    return normalize(text) in CANCEL_WORDS


def clean_brief(text: str) -> str:
    """One paragraph, capped, never flag-like (so the argv element can never read as an option)."""
    brief = " ".join(text.split()).strip().strip('"').strip()
    brief = brief.lstrip("-–— ").strip()
    if len(brief) > BRIEF_MAX:
        brief = brief[: BRIEF_MAX - 1].rstrip() + "…"
    return brief


def mentioned_project(text: str, projects: dict[str, str]) -> str | None:
    """The one project named in ``text`` as a whole word, else None."""
    words = set(normalize(text).split())
    hits = [n for n in projects if n in words]
    return hits[0] if len(hits) == 1 else None


def parse_reply(reply: str, projects: dict[str, str]) -> tuple[str | None, str | None, str]:
    """(project or None, brief or None, spoken text) from a drafting reply. Unknown projects are dropped."""
    project = None
    for m in _PROJECT_LINE.finditer(reply):
        name = m.group(1).lower()
        project = name if name in projects else None
    brief = None
    for m in _BRIEF_LINE.finditer(reply):
        brief = clean_brief(m.group(1)) or None
    spoken = "\n".join(line for line in reply.splitlines()
                       if not _PROJECT_LINE.match(line) and not _BRIEF_LINE.match(line)).strip()
    return project, brief, spoken


# --- the draft item (DragonOS) ------------------------------------------------------------------------

def after_trigger(text: str) -> str:
    """The words after the trigger phrase ("new task fix it" -> "fix it"); "" when there is none."""
    said = normalize(text)
    hit = next((t for t in sorted(TRIGGERS, key=len, reverse=True)
                if said == t or said.startswith(t + " ")), None)
    if hit is None:
        return ""
    want, tokens = len(hit.split()), text.split()
    for i, tok in enumerate(tokens):
        if normalize(tok):
            want -= 1
        if want == 0:
            return " ".join(tokens[i + 1:])
    return ""


def is_draft(item: Item) -> bool:
    return item.source == DRAFT_SOURCE and item.extra.get("draft") is True


def draft_title(project: str | None) -> str:
    return f"NEW TASK · {project or 'which project?'}"


def brief_of(item: Item) -> str:
    """The draft's brief ("" while it has none)."""
    return "" if item.body in ("", NO_BRIEF) else item.body


def projects_map(store) -> dict[str, str]:
    """slug -> path of every project in the store (what a draft may name)."""
    return {p.slug: p.path for p in store.list_projects()}


def seed(projects: dict[str, str]) -> str:
    return SEED.format(projects=", ".join(f"{n}: {p}" for n, p in projects.items()))


def draft_text(item: Item, text: str) -> str:
    """One drafting turn: the draft as it is now, then the owner's words (Dragon ``_draft_text``)."""
    return (f"[Current draft] PROJECT: {item.project or 'unset'} · BRIEF: {brief_of(item) or '(none yet)'}\n"
            f"[Owner said] {text}")


def new_draft(store, project: str | None, brief: str, extra: dict | None = None) -> Item:
    """File a new draft (the caller holds the desk lock). An id already in the store (a laptop question may
    name its own) is skipped, never overwritten. ``extra`` adds keys (a recipe's) beside ``draft``."""
    for _ in range(100):
        item_id = store.next_id(ID_PREFIX)
        try:
            store.get(item_id)
        except KeyError:
            break
    else:  # pragma: no cover - a hundred taken ids in a row
        raise RuntimeError("no free draft id")
    store.save(Item(id=item_id, kind=KIND, state="needs-owner", title=draft_title(project),
                    body=brief or NO_BRIEF, project=project, source=DRAFT_SOURCE,
                    options=[START, CANCEL], extra={**(extra or {}), "draft": True}))
    return store.get(item_id)


# v0.12.0 D7: "new task <say> [detail]" seeds the draft from a recipe (dragonos.recipes). The keys a recipe
# sets on a draft: its slug, its name (the card's why shows it), its needs, its rubric.
RECIPE_KEYS = ("recipe", "recipe_name", "needs", "rubric")


def recipe_draft(store, words: str, projects: dict[str, str],
                 capability_words) -> tuple[str | None, str, dict] | None:
    """(project, brief, extra keys) when ``words`` (after the trigger) name a recipe in the store; None
    otherwise (today's free brief). The project is the recipe's when it is in the store, else the one the
    detail names, else None (the draft asks). ``needs`` keeps the capability words only; ``done_when``
    becomes the rubric (r1..)."""
    from dragonos import recipes   # recipes imports this module (clean_brief)
    found, _problems = recipes.load(store.root)
    hit = recipes.match(words, found)
    if hit is None:
        return None
    recipe, detail = hit
    project = recipe.project if recipe.project in projects else mentioned_project(detail, projects)
    detail = recipes.strip_project(detail, project)
    extra: dict = {"recipe": recipe.slug, "recipe_name": recipe.name}
    needs = sorted({w for w in recipe.needs if w in set(capability_words)})
    if needs:
        extra["needs"] = needs
    criteria = rubric.parse_done_when("; ".join(recipe.done_when))
    if criteria:
        extra["rubric"] = criteria
    return project, recipes.fill(recipe, project, detail), extra


def _criteria_texts(criteria) -> list | None:
    try:
        return [(c["id"], c["text"]) for c in criteria]
    except (TypeError, KeyError):
        return None


def _rubric_from_recipe(store, extra: dict) -> bool:
    """True when the draft's rubric is the one its earlier recipe set (same ids and texts as that recipe's
    ``done_when``); False for an owner-set rubric, no rubric, or a recipe no longer in the store."""
    slug, current = extra.get("recipe"), extra.get("rubric")
    if not slug or not current:
        return False
    from dragonos import recipes   # recipes imports this module (clean_brief)
    found, _problems = recipes.load(store.root)
    old = next((r for r in found if r.slug == slug), None)
    if old is None:
        return False
    criteria = rubric.parse_done_when("; ".join(old.done_when))
    return bool(criteria) and _criteria_texts(criteria) == _criteria_texts(current)


def apply_recipe(store, item_id: str, project: str | None, brief: str, fields: dict) -> Item | None:
    """Put a recipe on the waiting draft (the caller holds the desk lock): its brief, its project when it
    has one, and its keys (``RECIPE_KEYS``) in place of an earlier recipe's. A rubric that came from the
    earlier recipe goes with it; a rubric the owner set stays unless the recipe has one. The saved item,
    or None when it is no longer a waiting draft."""
    try:
        item = store.get(item_id)
    except KeyError:
        return None
    if not is_draft(item) or item.state != "needs-owner":
        return None
    drop = set(RECIPE_KEYS)
    if not _rubric_from_recipe(store, item.extra):
        drop.discard("rubric")   # the owner's own ("done when ...") stays unless the recipe has one
    kept = {k: v for k, v in item.extra.items() if k not in drop}
    item.extra = {**kept, **fields}
    if project is not None:
        item.project = project
    item.body = brief or NO_BRIEF
    item.title = draft_title(item.project)
    store.save(item)
    return store.get(item_id)


def open_draft(store) -> Item | None:
    """The draft waiting on the owner, if any (there is at most one in normal use; the oldest wins)."""
    drafts = [i for i in store.list_items(state="needs-owner") if is_draft(i)]
    return min(drafts, key=lambda i: (i.created, i.id)) if drafts else None


def edit(store, item_id: str, project: str | None, brief: str | None) -> Item | None:
    """Set a draft's project and/or brief (the caller holds the desk lock); the saved item, or None when it
    is no longer a waiting draft or nothing changed."""
    try:
        item = store.get(item_id)
    except KeyError:
        return None
    if not is_draft(item) or item.state != "needs-owner":
        return None
    changed = False
    if project is not None and project != item.project:
        item.project, changed = project, True
    if brief is not None and brief != brief_of(item):
        item.body, changed = brief, True
    if not changed:
        return None
    item.title = draft_title(item.project)
    store.save(item)
    return store.get(item_id)


def done_when(text: str) -> str | None:
    """The words after a leading "done when" ("done when tests pass" -> "tests pass"); None when the text
    does not start with it or nothing follows."""
    m = _DONE_WHEN.match(text or "")
    rest = m.group("rest").strip() if m else ""
    return rest or None


def set_rubric(store, item_id: str, text: str) -> Item | None:
    """Replace a waiting draft's rubric with the criteria in ``text`` (the caller holds the desk lock); the
    saved item, or None when it is no longer a waiting draft or ``text`` holds no criterion."""
    try:
        item = store.get(item_id)
    except KeyError:
        return None
    criteria = rubric.parse_done_when(text)
    if not is_draft(item) or item.state != "needs-owner" or not criteria:
        return None
    item.extra = {**item.extra, "rubric": criteria}
    store.save(item)   # touched: the card (and its nonce) changed under the owner's words
    return store.get(item_id)


def words_edit(text: str, projects: dict[str, str]) -> tuple[str | None, str | None]:
    """With no talk, the owner's words are the draft: (project, brief). A project name said alone only sets
    the project; otherwise the words are the whole brief and a project named in them is set too."""
    project = mentioned_project(text, projects)
    if project is not None and normalize(text) == project:
        return project, None
    return project, clean_brief(text) or None
