"""Project model, discovery of project folders, and first-run bootstrap."""
from __future__ import annotations

import os
import re
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING

from dragonos.config import DEFAULT_SURFACE, Surface

if TYPE_CHECKING:
    from dragonos.store.store import Store

# v0.12.0 (spec G2): config ``pickup_names`` and ``skip_names`` (``cfg.surface``); these names are the generic
# defaults, kept importable for one release.
PICKUP_NAMES = DEFAULT_SURFACE.pickup_names
HANDOFF_GLOB = "HANDOFF-*.md"
SKIP_NAMES = DEFAULT_SURFACE.skip_names


@dataclass
class Project:
    slug: str
    path: str
    name: str
    pickup: str | None = None
    goal: str = ""
    progress: str = ""
    next: str = ""
    host: str = "vps"
    sync: str = "vps"
    private: bool = False
    tags: list[str] = field(default_factory=list)
    # The project's directory per host role ({"laptop": ..., "vps": ...}); empty = ``path``
    # on every host (legacy sidecars).
    paths: dict[str, str] = field(default_factory=dict)
    # Plan 5e: "fixed" = lanes start on ``host`` (as v0.7.0); "auto" = placement picks a host by
    # the item's needs (dragonos.placement). Old sidecars load as "fixed".
    placement: str = "fixed"
    # v0.12.0 D6: usage ceiling per local day (API-equivalent USD); 0 = off; None = the host default
    # (config ``usage_ceiling_day``). The sidecar carries the key only when set.
    usage_ceiling_day: float | None = None
    # v0.18.0 (hubs spec §11): the owner's pause, the planner's only hand-set status. The sidecar carries the key
    # only when true, so an existing project.yml round-trips byte for byte.
    paused: bool = False


def host_dir(project: Project, role: str) -> Path | None:
    """The project's directory on host ``role``: ``paths[role]``, else ``path`` when the
    project names no per-host paths, else None (the project is not on that host)."""
    paths = project.paths or {}
    if role in paths:
        return Path(paths[role])
    return Path(project.path) if not paths else None


_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")


def pure_path(value: str) -> PurePath:
    """``value`` as a pure path of its own flavour (a drive letter or UNC prefix means
    Windows), so a laptop path parses the same on the box and back."""
    if _DRIVE_RE.match(value) or value.startswith("\\\\"):
        return PureWindowsPath(value)
    return PurePosixPath(value)


def _parts(p: PurePath) -> list[str]:
    parts = list(p.parts)
    return [x.casefold() for x in parts] if isinstance(p, PureWindowsPath) else parts


def _under(value: PurePath, root: PurePath) -> tuple[str, ...] | None:
    """The parts of ``value`` below ``root`` (same flavour, Windows case-folded), or None."""
    if type(value) is not type(root):
        return None
    v, r = _parts(value), _parts(root)
    if len(v) < len(r) or v[:len(r)] != r:
        return None
    return value.parts[len(r):]


def rebase(project: Project, value: str | None, role: str) -> Path | None:
    """A project file named in ``value`` (a pickup doc, a queue's ``source_path``) on host
    ``role``. None -> None; relative -> under ``host_dir(project, role)``; absolute under
    ``project.path`` or any ``paths`` value -> re-rooted onto ``host_dir(project, role)``
    (deepest root wins); any other absolute path -> as is. None too when the project has
    no directory on ``role``."""
    if value is None:
        return None
    target = host_dir(project, role)
    pure = pure_path(str(value))
    if not pure.is_absolute():
        return None if target is None else target / pure.as_posix()
    best: tuple[str, ...] | None = None
    for root in (project.path, *(project.paths or {}).values()):
        if not root:
            continue
        rest = _under(pure, pure_path(str(root)))
        if rest is not None and (best is None or len(rest) < len(best)):
            best = rest
    if best is None:
        return Path(value)
    return None if target is None else target.joinpath(*best)


def _skipped(rel_parts: tuple[str, ...], surface: Surface = DEFAULT_SURFACE) -> bool:
    return any(p in surface.skip_names or p.startswith(".") for p in rel_parts)


def _find_pickup(directory: Path, surface: Surface = DEFAULT_SURFACE) -> Path | None:
    for name in surface.pickup_names:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    for candidate in sorted(directory.glob(HANDOFF_GLOB)):
        if candidate.is_file():
            return candidate
    return None


def _is_private(directory: Path) -> bool:
    try:
        text = (directory / "CLAUDE.md").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return "never published" in text.lower()


def path_key(path: str | Path) -> str:
    """Canonical POSIX form of ``path`` for comparisons (case-folded on Windows)."""
    text = Path(path).resolve().as_posix()
    return text.casefold() if os.name == "nt" else text


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")


def discover(roots: list[Path], *, max_depth: int = 3, surface: Surface = DEFAULT_SURFACE) -> list[Project]:
    """Project folders under ``roots``: a folder with ``.git`` or a pickup file (``surface.pickup_names``,
    else a ``HANDOFF-*.md``); folders named in ``surface.skip_names`` or starting with ``.`` are skipped."""
    projects: list[Project] = []
    used: set[str] = set()
    for root in roots:
        root = Path(root)
        queue: deque[tuple[Path, int]] = deque([(root, 0)])
        while queue:
            directory, depth = queue.popleft()
            if depth >= max_depth:
                continue
            try:
                children = sorted(c for c in directory.iterdir() if c.is_dir())
            except OSError:
                continue
            for child in children:
                try:
                    if _skipped(child.relative_to(root).parts, surface):
                        continue
                    pickup = _find_pickup(child, surface)
                    is_project = (child / ".git").exists() or pickup is not None
                    private = _is_private(child) if is_project else False
                except OSError:
                    continue
                if not is_project:
                    queue.append((child, depth + 1))
                    continue
                base = _slugify(child.name) or "project"
                slug, n = base, 2
                while slug in used:
                    slug = f"{base}-{n}"
                    n += 1
                used.add(slug)
                projects.append(Project(
                    slug=slug,
                    path=child.absolute().as_posix(),
                    name=child.name,
                    pickup=pickup.absolute().as_posix() if pickup else None,
                    private=private,
                ))
    return projects


def bootstrap(store: "Store", roots: list[Path], *, surface: Surface = DEFAULT_SURFACE) -> list[Project]:
    """Save a sidecar for each discovered project the store does not have yet.

    Existing sidecars are matched by path, never by slug, so a project that
    appears later never takes over (or shifts) an existing slug. A new project
    gets its name's slug, or the first free ``-2``, ``-3`` ... suffix.
    """
    known = store.list_projects()
    paths = {path_key(p.path) for p in known}
    used = {p.slug for p in known}
    created: list[Project] = []
    for project in discover(roots, surface=surface):
        key = path_key(project.path)
        if key in paths:
            continue
        base = _slugify(project.name) or "project"
        slug, n = base, 2
        while slug in used:
            slug = f"{base}-{n}"
            n += 1
        project.slug = slug
        store.save_project(project)
        paths.add(key)
        used.add(slug)
        created.append(project)
    return created
