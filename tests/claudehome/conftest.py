"""Claude home test helpers: a temp bare remote (never a real one), clones of it, live folders."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragonos.claudehome import layout
from dragonos.claudehome.sync import Area, ClaudeHome
from dragonos.config import ClaudeHomeConfig, Config


def git(cwd, *args) -> str:
    return subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=cwd, capture_output=True,
                          text=True, check=True).stdout


def w(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def remote(tmp_path):
    """A bare remote seeded with a Claude home (``memory/MEMORY.md``, ``memory/x.md``)."""
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    mem = tmp_path / "seed-live" / "memory"
    w(mem / "MEMORY.md", "# Memory Index\n- [x](x.md)\n")
    w(mem / "x.md", "x v1\n")
    w(tmp_path / "seed-live" / "CLAUDE.md", "# map\n")
    (tmp_path / "seed-live" / "skills").mkdir()
    seed = tmp_path / "seed"
    layout.init(seed, memory_dir=mem, map_file=tmp_path / "seed-live" / "CLAUDE.md",
                skills_dir=tmp_path / "seed-live" / "skills", skills=None, skip=("synced",))
    git(seed, "add", "-A")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    git(seed, "remote", "add", "origin", str(bare))
    git(seed, "push", "-q", "origin", "main")
    return bare


@pytest.fixture
def make_home(tmp_path, remote):
    """``make_home(name, host)``: a clone of the remote plus an empty live memory folder, as a ClaudeHome."""
    def make(name: str, host: str = "laptop", *, clock=None, run_git=None, lines=None, **ch):
        clone = tmp_path / name / "clone"
        subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
        git(clone, "config", "user.name", name)
        git(clone, "config", "user.email", f"{name}@t")
        live = tmp_path / name / "live-memory"
        live.mkdir(parents=True)
        cfg = Config(store=tmp_path / name / "store",
                     claude_home=ClaudeHomeConfig(repo=str(remote), path=clone, **ch))
        kw = {} if run_git is None else {"run_git": run_git}
        home = ClaudeHome(cfg, host=host, clock=clock or Clock(), areas=[Area("memory", live)],
                          on_line=(lines.append if lines is not None else None), **kw)
        return SimpleNamespace(home=home, live=live, clone=clone, cfg=cfg)
    return make
