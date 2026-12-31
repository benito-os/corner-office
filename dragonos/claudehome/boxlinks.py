"""The Claude home on the box session host (spec G10, box side): links into the clone and the generated map.

The box's sessions run as their own uid; its home holds the clone (``~/claude-home``) and the CLI's home::

    ~/.claude/skills         -> <clone>/skills            (a Linux symlink; never on Windows)
    ~/.claude/settings.json  -> <clone>/box/settings.json
    ~/.claude/agents         -> <clone>/agents            (Hubs build Phase 8: only with config roles.agents_sync)
    projects/CLAUDE.md          generated: box/CLAUDE.header.md + MAP_MARK + map/CLAUDE.md

The map is generated (not linked) so the box's header never travels back: a session's edit to it is read as the
file minus the header (``map_from_generated``). Memory needs no link: every box session gets the clone's
``memory/`` through the CLI's ``autoMemoryDirectory`` setting (P2, ruling B-55).

The map, the skills, ``plugins.txt`` and ``box/*`` are laptop-authored (``LAPTOP_AUTHORED``): the box pulls them
and never commits them on its own (``claudehome.pending``: a box edit becomes the session's home-change card).

Hubs build Phase 8: ``agents/`` (the role agent definitions and their guard; the owner merges changes to it in the
Claude home repo) is ``GUARDED`` and flows one way, from the repo to each machine. No machine ever collects, commits
or pushes it: the box's cycle leaves it out of every commit (``BOX_HELD``), a box edit under the clone's ``agents/``
becomes a home-change card that can never be accepted (``pending.apply`` refuses the path), and the laptop has no
``agents`` area, sets a clone edit there aside (restored from HEAD) and leaves the folder out of its commits. The
link lands in the same change as the exclusion, because a box sync commits every path it does not hold back.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from dragonos.claudehome.layout import HEADER, MARKER

log = logging.getLogger("dragonos.claudehome")

LAPTOP_AUTHORED = ("map/", "skills/", "plugins.txt", "box/")
GUARDED = ("agents/",)                  # Hubs build Phase 8: repo -> machines only; never collected anywhere
BOX_HELD = LAPTOP_AUTHORED + GUARDED    # what the box's sync cycle never commits
MAP_FILE = "map/CLAUDE.md"
GENERATED = "CLAUDE.md"        # under the box's projects root (Dragon's folder)
MAP_MARK = ("<!-- dragonos: the lines above are the box's own; the map below comes from the Claude home "
            "(map/CLAUDE.md) -->\n")
KEPT_FILE = "dragonos-map-kept"   # in the clone's .git: a first install's own file, kept until its card is answered
BASE_FILE = "dragonos-map-base"   # in the clone's .git: the generated text last written (per clone, never committed)
ASIDE = ".pre-dragonos"       # a real file or folder where a link goes is moved aside once, never deleted
AGENTS_RELINKED = ("agents: ~/.claude/agents was a real folder, not the link to the Claude home; moved aside and "
                   "linked again")   # a fixed line: serve files it as a notice (desk.host_routes)


def _under(rel: str, prefixes: tuple[str, ...]) -> bool:
    for p in prefixes:
        if p.endswith("/") and (rel.startswith(p) or rel == p[:-1]):
            return True
        if rel == p:
            return True
    return False


def is_authored(rel: str) -> bool:
    """True for a clone relpath the laptop authors (the box never commits it without the owner's card)."""
    return _under(rel, LAPTOP_AUTHORED)


def is_guarded(rel: str) -> bool:
    """True for a clone relpath under ``GUARDED`` (``agents/``): changed only in the repo, never from a machine."""
    return _under(rel, GUARDED)


def is_held(rel: str) -> bool:
    """True for a clone relpath the box never commits on its own (``BOX_HELD``)."""
    return is_authored(rel) or is_guarded(rel)


def generated(header: str, map_text: str) -> str:
    """``projects/CLAUDE.md``: the header, the mark line, the map."""
    if header and not header.endswith("\n"):
        header += "\n"
    return header + MAP_MARK + map_text


def map_from_generated(text: str, header: str) -> str:
    """The map part of a (maybe edited) generated file: after the mark line; without the mark, the text after the
    header when it still starts with it, else the whole text."""
    mark = MAP_MARK.rstrip("\n")
    i = text.find(mark)
    if i >= 0:
        rest = text[i + len(mark):]
        return rest[2:] if rest.startswith("\r\n") else rest[1:] if rest.startswith("\n") else rest
    if header and text.startswith(header):
        return text[len(header):]
    return text


def read_text(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8", "replace")
    except OSError:
        return None


def header_of(clone: Path) -> str:
    text = read_text(Path(clone) / MARKER)
    return text if text is not None else HEADER


def map_base(clone: Path) -> str | None:
    """The generated text last written (kept in the clone's ``.git``): what an unedited ``projects/CLAUDE.md``
    holds. None before the first write."""
    return read_text(Path(clone) / ".git" / BASE_FILE)


def save_base(clone: Path, text: str) -> None:
    path = Path(clone) / ".git" / BASE_FILE
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(text.encode("utf-8"))
    os.replace(tmp, path)


def map_edited(clone: Path, projects: Path) -> str | None:
    """The box's live ``projects/CLAUDE.md`` when a session edited it since the last write (it differs from
    ``map_base``), else None (no base yet: never an edit)."""
    live, base = read_text(Path(projects) / GENERATED), map_base(clone)
    return live if live is not None and base is not None and live != base else None


def map_kept(clone: Path) -> str | None:
    """The owner's own ``projects/CLAUDE.md`` a first install found (``hand_made``), kept while its home-change
    card waits; None otherwise."""
    return read_text(Path(clone) / ".git" / KEPT_FILE)


def keep(clone: Path, text: str) -> None:
    (Path(clone) / ".git" / KEPT_FILE).write_bytes(text.encode("utf-8"))


def unkeep(clone: Path) -> None:
    """The card was answered: the generated map takes over at the next write."""
    try:
        (Path(clone) / ".git" / KEPT_FILE).unlink()
    except FileNotFoundError:
        pass


def generated_for(clone: Path) -> str:
    """The generated text the clone's header and map make now."""
    return generated(header_of(clone), read_text(Path(clone) / MAP_FILE) or "")


def hand_made(clone: Path, projects: Path) -> str | None:
    """First install (no ``map_base`` yet): the live ``projects/CLAUDE.md`` when it exists and differs from the
    generated text (the owner's own file: kept, and offered on the home-change card), else None."""
    if map_base(clone) is not None:
        return None
    live = read_text(Path(projects) / GENERATED)
    return live if live is not None and live != generated_for(clone) else None


def write_map(clone: Path, projects: Path, *, force: bool = False) -> bool:
    """Generate ``projects/CLAUDE.md`` from the clone; True when written. Never over an uncollected edit (the live
    file differs from the last generated text, ``map_edited``) unless ``force`` (the collect took it)."""
    clone, projects = Path(clone), Path(projects)
    text = generated_for(clone)
    target = projects / GENERATED
    live = read_text(target)
    if live == text:
        if map_base(clone) != text:
            save_base(clone, text)
        return False
    if live is not None and live == map_kept(clone):
        return False   # a first install's own file: kept until its card is answered
    if not force and (map_edited(clone, projects) is not None or hand_made(clone, projects) is not None):
        return False   # a session's edit waits for the next collect (never reverted silently, G10)
    projects.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".dragonos-tmp")
    tmp.write_bytes(text.encode("utf-8"))
    os.replace(tmp, target)
    save_base(clone, text)
    return True


def _link(link: Path, target: Path, *, always: bool = False) -> bool:
    """``link`` -> ``target`` (a symlink). A link elsewhere is replaced; a real file or folder is moved aside to
    ``<name>.pre-dragonos`` once (when that name is taken, nothing is touched and False comes back). ``always``
    (Hubs build Phase 8, the agents link): a taken name moves it to ``<name>.pre-dragonos.<n>`` instead, so the
    link always comes back."""
    if link.is_symlink():
        if Path(os.readlink(link)) == target:
            return True
        link.unlink()
    elif link.exists():
        aside = link.with_name(link.name + ASIDE)
        n = 1
        while always and (aside.exists() or aside.is_symlink()):
            aside = link.with_name(f"{link.name}{ASIDE}.{n}")
            n += 1
        if aside.exists() or aside.is_symlink():
            log.warning("claudehome: %s is not a link and %s exists: left as it is", link, aside.name)
            return False
        os.replace(link, aside)
        log.info("claudehome: %s moved aside to %s", link, aside.name)
    os.symlink(target, link, target_is_directory=target.is_dir())
    return True


def apply(home: Path, clone: Path, projects: Path, *, agents: bool = False) -> list[str]:
    """The box's links in the sessions uid's ``home`` (its ``.claude/skills`` and ``.claude/settings.json`` into
    the clone; with ``agents`` (config ``roles.agents_sync``, off by default) also ``.claude/agents``) and the
    generated map under ``projects``. Idempotent. On Windows (tests) only the map is written: no symlink is ever made
    there. Switching ``agents`` off later leaves an existing link as it is. The lines to report: ``AGENTS_RELINKED``
    when the agents link had been replaced by a real folder (moved aside, linked again)."""
    home, clone, projects = Path(home), Path(clone), Path(projects)
    write_map(clone, projects)
    if os.name == "nt":
        return []
    claude = home / ".claude"
    claude.mkdir(parents=True, exist_ok=True)
    (clone / "skills").mkdir(exist_ok=True)
    _link(claude / "skills", clone / "skills")
    if (clone / "box" / "settings.json").is_file():
        _link(claude / "settings.json", clone / "box" / "settings.json")
    lines: list[str] = []
    if agents:
        (clone / "agents").mkdir(exist_ok=True)
        link = claude / "agents"
        replaced = link.exists() and not link.is_symlink()
        if _link(link, clone / "agents", always=True) and replaced:
            lines.append(AGENTS_RELINKED)
    return lines
