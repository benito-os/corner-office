"""The laptop copy's manifest (spec G10): ``{relpath: sha256}`` of the live files as last synced.

The live folders are copied into the Claude home clone and back (never a junction, never a symlink); what moves
is decided by content hash against the last synced manifest (``diff``).
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Union

Tree = Union[Path, Mapping[str, str]]


@dataclass
class Changes:
    """Live-side changes since the last sync, as clone relpaths (posix)."""
    new: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.new or self.changed or self.deleted)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def scan(root: Path, prefix: str = "") -> dict[str, str]:
    """``{prefix + relpath: sha256}`` of the regular files under ``root`` (a file: itself under ``prefix``).
    Links are never followed; a missing root is empty."""
    root = Path(root)
    if root.is_symlink():
        return {}
    if root.is_file():
        return {prefix: sha256_file(root)}
    if not root.is_dir():
        return {}
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            out[f"{prefix}/{rel}" if prefix else rel] = sha256_file(p)
    return out


def _tree(t: Tree) -> Mapping[str, str]:
    return scan(t) if isinstance(t, (str, Path)) else t


def diff(live: Tree, clone: Tree, last: Mapping[str, str]) -> Changes:
    """What the live side changed since ``last`` that the clone does not hold yet: new (not in ``last``),
    changed (hash moved since ``last``) and deleted (in ``last``, gone live, still in the clone)."""
    live_m, clone_m = _tree(live), _tree(clone)
    out = Changes()
    for rel, sha in sorted(live_m.items()):
        if clone_m.get(rel) == sha:
            continue
        if rel not in last:
            out.new.append(rel)
        elif last[rel] != sha:
            out.changed.append(rel)
    for rel in sorted(last):
        if rel not in live_m and rel in clone_m:
            out.deleted.append(rel)
    return out


class Manifest:
    """The last synced ``{relpath: sha256}``, one JSON file (written atomically)."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> dict[str, str]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def save(self, files: Mapping[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(dict(sorted(files.items())), indent=1), encoding="utf-8")
        os.replace(tmp, self.path)
