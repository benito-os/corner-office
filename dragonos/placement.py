"""Placement (Plan 5e): which host role a lane for an item starts on.

Pure functions only. A host lists the capability words it has (config ``capabilities``); an item's needs
are its explicit ``extra["needs"]`` or words parsed from its title and body. ``place()`` honours a pin
(``extra["host_pin"]``) first, then a ``fixed`` project's own host, then the first role (box first) that
has a directory for the project and covers the needs, else the project's default host with ``fits``
false."""
from __future__ import annotations

from dataclasses import dataclass

from dragonos.config import DEFAULT_SURFACE, Surface
from dragonos.lanes.hosts import display_host
from dragonos.maillinks import is_mail_source
from dragonos.store.items import Item
from dragonos.store.projects import Project, host_dir

ROLE_ORDER: tuple[str, ...] = ("vps", "laptop")

# v0.12.0 (spec G2): the capability words and the needs rules come from config (``cfg.surface``). These two
# names are the generic defaults, kept importable for one release; callers that hold a Config pass its surface.
CAPABILITIES: tuple[str, ...] = DEFAULT_SURFACE.capability_words
_PHRASES: tuple[tuple[str, tuple[str, ...]], ...] = DEFAULT_SURFACE.needs_rules


def role_word(role: str) -> str:
    """The display word for a host role: ``box`` for ``vps`` and ``box``, others as is
    (``lanes.hosts.display_host``)."""
    return display_host(role)


def parse_needs(text: str, surface: Surface = DEFAULT_SURFACE) -> list[str]:
    """Sorted, de-duplicated capability words whose ``surface.needs_rules`` regexes match ``text``
    (case-insensitive). The generic default surface has no rules: it parses nothing."""
    text = text or ""
    return sorted({word for word, pats in surface.compiled_rules() if any(p.search(text) for p in pats)})


def effective_needs(item: Item, surface: Surface = DEFAULT_SURFACE) -> list[str]:
    """``item.extra["needs"]`` (words of ``surface`` only, sorted) when the key is present, else the words
    parsed from the title and body. An explicit list, even an empty one, wins over the parser."""
    if is_mail_source(item.source):
        return []   # Hubs build Phase 7b: capability words are never parsed out of untrusted mail text
    extra = item.extra if isinstance(item.extra, dict) else {}
    if "needs" in extra:
        raw = extra["needs"]
        if not isinstance(raw, list):
            return []
        return sorted({w for w in raw if isinstance(w, str) and w in surface.capability_words})
    return parse_needs(f"{item.title or ''}\n{item.body or ''}", surface)


@dataclass(frozen=True)
class Placement:
    role: str
    reason: str
    needs: list[str]
    pinned: bool
    fits: bool


def _covers(caps: list[str] | None, needs: list[str]) -> bool:
    """Unknown capabilities (None) fit only an item that needs nothing."""
    if caps is None:
        return not needs
    return set(needs) <= set(caps)


def ordered(roles: list[str]) -> list[str]:
    """``roles`` in ROLE_ORDER (box first), roles not in it after, in their given order."""
    known = sorted((r for r in roles if r in ROLE_ORDER), key=ROLE_ORDER.index)
    return known + [r for r in roles if r not in ROLE_ORDER]


_ordered = ordered   # the old name, kept for one release


def capability_phrase(surface: Surface = DEFAULT_SURFACE) -> str:
    """The one capability sentence (spec G3): feeds the playbook, the set_needs description and the CLI help."""
    return ("set_needs(id, needs, note) adds capability words (" + ", ".join(surface.capability_words)
            + ") to an item's needs; it is add-only (a union, nothing is ever removed).")


def _needs_text(needs: list[str]) -> str:
    return "needs " + (", ".join(needs) if needs else "nothing")


def place(project: Project, item: Item, caps: dict[str, list[str] | None],
          roles: list[str], *, surface: Surface = DEFAULT_SURFACE) -> Placement:
    """Where a lane for ``item`` starts. ``caps[role]`` None (or missing) means the role's capabilities
    are unknown. A pin to a role in ``roles`` with a directory for the project beats everything (R4);
    a ``fixed`` project then uses its own host as before; an ``auto`` project takes the first role that
    has a directory and covers the needs, else its default host with ``fits`` false. ``surface`` gives the
    needs words and rules (``cfg.surface``)."""
    needs = effective_needs(item, surface)
    extra = item.extra if isinstance(item.extra, dict) else {}
    pin = extra.get("host_pin")
    if isinstance(pin, str) and pin in roles and host_dir(project, pin) is not None:
        return Placement(pin, f"{role_word(pin)} · pinned", needs, True, True)
    if getattr(project, "placement", "fixed") != "auto":
        return Placement(project.host, f"{role_word(project.host)} · fixed", needs, False, True)
    for role in ordered(list(roles)):
        if host_dir(project, role) is not None and _covers(caps.get(role), needs):
            return Placement(role, f"{role_word(role)} · {_needs_text(needs)}", needs, False, True)
    return Placement(project.host, f"{role_word(project.host)} · {_needs_text(needs)}; no host has it",
                     needs, False, False)
