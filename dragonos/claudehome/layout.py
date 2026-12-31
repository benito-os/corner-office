"""The Claude home layout and ``dragonos claude-home init`` (spec G10, G17).

A Claude home is a private git repo the owner makes from the laptop's live files::

    memory/                the laptop memory folder's files
    map/CLAUDE.md          the projects root map
    skills/<name>/         the owner's own user skills (an explicit list, or every one but ``skip``)
    plugins.txt            plugin ids the box installs by list (one per line)
    box/settings.json      the box's user settings (reviewed by the owner; no hooks)
    box/CLAUDE.header.md   the box's note on top of the generated map
    conflicts/             losers kept by the sync

``init`` writes it into a folder for review and never pushes: the owner creates the private repo, adds the
remote, reviews and pushes (``NEXT_STEPS``).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

HEADER = "You are on the box; laptop paths map to projects/<repo>.\n"
BOX_SETTINGS = {"permissions": {"defaultMode": "auto"}, "enabledPlugins": {}}
PLUGINS_TXT = "# plugin ids to install on the box, one per line (the box installs them with the CLI)\n"
GITIGNORE = ".cred/\n*.cred\n*-token\n.env\n"
MARKER = "box/CLAUDE.header.md"   # what makes a folder a Claude home (with memory/)
NEXT_STEPS = (
    "next steps (nothing was pushed):",
    "  1. create a PRIVATE repo for it on your git host",
    "  2. git -C <dest> remote add origin <the private repo's clone URL>",
    "  3. review every file (memory, map, skills, box/settings.json, plugins.txt), then commit",
    "  4. git -C <dest> push -u origin main",
)


class InitError(ValueError):
    """``init`` refused (a busy folder that is not a Claude home, a missing source)."""


def slug(folder: str | os.PathLike) -> str:
    """The CLI's folder slug for ``~/.claude/projects/<slug>``: every character outside [A-Za-z0-9] is '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(folder))


def claude_config_dir() -> Path:
    """The CLI's own home (``CLAUDE_CONFIG_DIR``, else ``~/.claude``)."""
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(env) if env else Path.home() / ".claude"


def live_memory_dir(root: str | os.PathLike, claude_dir: Path | None = None) -> Path:
    """The CLI's auto-memory folder of the folder ``root`` (the owner's memory is the projects root's)."""
    return (claude_dir or claude_config_dir()) / "projects" / slug(root) / "memory"


def skill_names(skills_dir: Path, skills: list[str] | None, skip: tuple[str, ...]) -> list[str]:
    """The skill folders to carry: the explicit list, else every folder under ``skills_dir``; never ``skip``."""
    if skills is not None:
        names = list(skills)
    elif skills_dir.is_dir():
        names = sorted(p.name for p in skills_dir.iterdir() if p.is_dir() and not p.is_symlink())
    else:
        names = []
    return [n for n in names if n not in skip]


def is_claude_home(dest: Path) -> bool:
    return (dest / MARKER).is_file() and (dest / "memory").is_dir()


def _copy_tree(src: Path, dst: Path, rel: str, written: list[str]) -> None:
    """Copy regular files only (a link is never followed or made)."""
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
        for name in sorted(filenames):
            s = Path(dirpath) / name
            if s.is_symlink() or not s.is_file():
                continue
            sub = s.relative_to(src).as_posix()
            d = dst / sub
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(s, d)
            written.append(f"{rel}/{sub}")


def _write_once(path: Path, text: str, rel: str, written: list[str]) -> None:
    """The owner's own files (box/*, plugins.txt) are written only when missing."""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    written.append(rel)


def init(dest: Path, *, memory_dir: Path, map_file: Path, skills_dir: Path, skills: list[str] | None,
         skip: tuple[str, ...]) -> list[str]:
    """Write the layout into ``dest`` from the live files; the relpaths written. ``git init`` when ``dest`` is not
    a repo; never a remote, a commit or a push. A non-empty ``dest`` that is not a Claude home is refused; over
    an existing one the laptop copies (memory, map, skills) are refreshed and the owner's files kept."""
    dest = Path(dest)
    if dest.exists() and not dest.is_dir():
        raise InitError(f"{dest} is a file")
    if dest.is_dir() and any(dest.iterdir()) and not is_claude_home(dest):
        raise InitError(f"{dest} is not empty and is not a Claude home")
    if not Path(memory_dir).is_dir():
        raise InitError(f"no memory folder at {memory_dir}")
    written: list[str] = []
    dest.mkdir(parents=True, exist_ok=True)
    _copy_tree(Path(memory_dir), dest / "memory", "memory", written)
    (dest / "memory").mkdir(exist_ok=True)
    if Path(map_file).is_file():
        (dest / "map").mkdir(exist_ok=True)
        shutil.copyfile(map_file, dest / "map" / "CLAUDE.md")
        written.append("map/CLAUDE.md")
    for name in skill_names(Path(skills_dir), skills, skip):
        src = Path(skills_dir) / name
        if src.is_dir() and not src.is_symlink():
            _copy_tree(src, dest / "skills" / name, f"skills/{name}", written)
    _write_once(dest / "plugins.txt", PLUGINS_TXT, "plugins.txt", written)
    _write_once(dest / "box" / "settings.json", json.dumps(BOX_SETTINGS, indent=2) + "\n", "box/settings.json",
                written)
    _write_once(dest / MARKER, HEADER, MARKER, written)
    _write_once(dest / "conflicts" / ".keep", "", "conflicts/.keep", written)
    _write_once(dest / ".gitignore", GITIGNORE, ".gitignore", written)
    if not (dest / ".git").exists():
        from dragonos.claudehome import sync   # the sync's runner: git never prompts (harden H5)
        try:
            r = sync.default_run_git(["init", "-q", "-b", "main"], cwd=dest, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise InitError(f"git init: {e}") from None
        if r.returncode != 0:
            raise InitError(f"git init: {(r.stderr or r.stdout or '').strip() or r.returncode}")
    return written
