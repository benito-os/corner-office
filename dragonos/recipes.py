"""Recipes for the TV new task (v0.12.0 D7, spec G9): named brief templates the owner keeps in the store.

A recipe is ``<store>/recipes/<slug>.md``: YAML front matter (``name``, ``say``, optional ``project``,
``needs``, ``done_when``) and a body with at most two slots, ``{project}`` and ``{detail}``. "new task <say>
[detail]" seeds the draft from the filled body (``voice.drafts.recipe_draft``). Recipes are owner files:
the store's sweep reads ``items/`` only, so nothing here is ever projected or swept. The store ships none;
``docs/recipes-example.md`` holds one example.

Pure: ``load`` reads the directory and never raises (a bad file is a problem line); nothing writes.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from dragonos.rubric import MAX_CRITERIA
from dragonos.voice.gate import normalize

DIR_NAME = "recipes"
SLOTS = ("project", "detail")
NO_PROJECT = "the project"
_FENCE = "---\n"
_SLOT_RE = re.compile(r"\{([^{}]*)\}")
_KEYS = frozenset({"name", "say", "project", "needs", "done_when"})
_DETAIL_LEAD = " ,;:"
CONNECTORS = ("on", "for", "in", "at", "of", "to")


@dataclass(frozen=True)
class Recipe:
    slug: str
    name: str
    say: tuple[str, ...]
    project: str | None
    needs: tuple[str, ...]
    done_when: tuple[str, ...]
    body: str


def recipes_dir(store_root) -> Path:
    return Path(store_root) / DIR_NAME


def _words(value, key: str) -> tuple[str, ...]:
    """A list of non-empty strings (a lone string reads as a list of one); ValueError otherwise."""
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"{key} must be a list of words")
    return tuple(" ".join(v.split()) for v in value)


def _split(text: str) -> tuple[str, str]:
    text = text.replace("\r\n", "\n").lstrip("\ufeff")
    if not text.startswith(_FENCE):
        raise ValueError("missing opening front matter fence")
    rest = text[len(_FENCE):]
    idx = rest.find("\n---\n")
    if idx != -1:
        return rest[: idx + 1], rest[idx + 5:]
    if rest.endswith("\n---"):
        return rest[:-4], ""
    raise ValueError("missing closing front matter fence")


def parse(slug: str, text: str) -> Recipe:
    """One recipe file; ValueError (the reason) when it is not one."""
    front, body = _split(text)
    try:
        data = yaml.safe_load(front)
    except yaml.YAMLError as e:
        raise ValueError(f"invalid YAML: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("front matter is not a mapping")
    unknown = sorted(str(k) for k in data if k not in _KEYS)
    if unknown:
        raise ValueError(f"unknown key {', '.join(unknown)}")
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name is missing")
    say = _words(data.get("say"), "say")
    if not say:
        raise ValueError("say is missing")
    if any(not normalize(s) for s in say):
        raise ValueError("a say has no words")
    project = data.get("project")
    if project is not None and (not isinstance(project, str) or not project.strip()):
        raise ValueError("project must be a project slug")
    body = body.strip()
    if not body:
        raise ValueError("the body (the brief) is empty")
    return Recipe(slug=slug, name=" ".join(name.split()), say=say,
                  project=project.strip() if project else None,
                  needs=_words(data.get("needs"), "needs"),
                  done_when=_words(data.get("done_when"), "done_when"), body=body)


def load(store_root) -> tuple[list[Recipe], list[str]]:
    """(the recipes sorted by slug, problems): an unreadable or bad file is a problem, never a raise."""
    d = recipes_dir(store_root)
    recipes: list[Recipe] = []
    problems: list[str] = []
    try:
        paths = sorted(p for p in d.iterdir() if p.suffix == ".md" and p.is_file())
    except OSError:
        return recipes, problems   # no recipes directory: no recipes
    for p in paths:
        try:
            recipes.append(parse(p.stem.lower(), p.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError, ValueError) as e:
            problems.append(f"{DIR_NAME}/{p.name}: {e}")
    return recipes, problems


def _rest(text: str, n: int) -> str:
    """``text`` after its first ``n`` words (tokens that normalise to nothing are skipped, as
    ``drafts.after_trigger`` does)."""
    tokens = text.split()
    if n == 0:
        return " ".join(tokens)
    for i, tok in enumerate(tokens):
        if normalize(tok):
            n -= 1
        if n == 0:
            return " ".join(tokens[i + 1:]).lstrip(_DETAIL_LEAD).strip()
    return ""


def match(text: str, recipes) -> tuple[Recipe, str] | None:
    """(the recipe, the detail) when ``text`` (the words after the trigger) starts with one of a recipe's
    ``say``, word for word on normalised words; the longest ``say`` wins. No fuzzy matching."""
    said = normalize(text or "").split()
    best: tuple[int, Recipe] | None = None
    for r in recipes:
        for s in r.say:
            want = normalize(s).split()
            if want and said[: len(want)] == want and (best is None or len(want) > best[0]):
                best = (len(want), r)
    if best is None:
        return None
    return best[1], _rest(text, best[0])


def strip_project(detail: str, slug: str | None) -> str:
    """``detail`` without the chosen project's name: the first run of one to three words that spell the slug
    (hyphen or spaces, any case) goes, with one connector word (``CONNECTORS``) right before it. ``detail``
    unchanged when there is no slug or no such run."""
    if not slug:
        return detail
    want = normalize(slug).replace(" ", "")
    tokens = detail.split()
    if not want:
        return detail
    for i in range(len(tokens)):
        for n in (1, 2, 3):
            if i + n <= len(tokens) and "".join(normalize(t) for t in tokens[i:i + n]) == want:
                start = i - 1 if i and normalize(tokens[i - 1]) in CONNECTORS else i
                rest = tokens[:start] + tokens[i + n:]
                return " ".join(rest).strip(_DETAIL_LEAD)
    return detail


def fill(recipe: Recipe, project: str | None, detail: str) -> str:
    """The body with ``{project}`` (``the project`` when there is none) and ``{detail}`` filled, as one
    clean brief (``drafts.clean_brief``: one paragraph, at most ``BRIEF_MAX``)."""
    from dragonos.voice.drafts import clean_brief   # drafts imports this module lazily too
    text = recipe.body.replace("{project}", project or NO_PROJECT).replace("{detail}", detail or "")
    return clean_brief(text)


def check(store_root, words) -> list[str]:
    """Problems with the recipes: bad front matter, a slot other than ``{project}`` / ``{detail}``, a ``say``
    used by two recipes, a ``needs`` word not in ``words`` (the surface's capability words)."""
    recipes, problems = load(store_root)
    known = set(words)
    owner: dict[str, str] = {}
    for r in recipes:
        where = f"{DIR_NAME}/{r.slug}.md"
        for slot in _SLOT_RE.findall(r.body):
            if slot not in SLOTS:
                problems.append(f"{where}: unknown slot {{{slot}}} (only {{project}} and {{detail}})")
        if len(r.done_when) > MAX_CRITERIA:
            problems.append(f"{where}: done_when has more than {MAX_CRITERIA} criteria (the rest are dropped)")
        for w in r.needs:
            if w not in known:
                problems.append(f"{where}: needs word '{w}' is not a capability word "
                                f"({', '.join(words)})")
        for s in dict.fromkeys(normalize(s) for s in r.say):
            if s in owner:
                problems.append(f"{where}: say '{s}' is also in {DIR_NAME}/{owner[s]}.md")
            else:
                owner[s] = r.slug
    return problems
