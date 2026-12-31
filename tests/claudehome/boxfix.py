"""Box-side Claude home helpers (Task 15): a temp bare remote seeded with a skill and a map, a box clone of it in a
sessions-uid home, and a box session host on the fake box. Never a real remote."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from dragonos.claudehome import boxlinks, layout
from dragonos.claudehome.sync import ClaudeHome
from dragonos.config import ClaudeHomeConfig, Config, SessionsConfig
from dragonos.lanehost.client import BoxClient
from dragonos.lanes.runner import Runner
from dragonos.sessionhost.main import SessionHost
from lanehost.fake_box import TOKEN
from lanes.fake import make_factory

from .conftest import Clock, git, w

SKILL = "skills/tidy/SKILL.md"


def seed_remote(tmp_path: Path, *, push: bool = True) -> Path:
    """A bare remote with the layout: memory, ``map/CLAUDE.md`` (``# map``), the skill ``tidy``. ``push=False``:
    the remote stays empty (the owner has not pushed yet)."""
    bare = tmp_path / "box-remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    live = tmp_path / "box-seed-live"
    w(live / "memory" / "MEMORY.md", "# Memory Index\n")
    w(live / "CLAUDE.md", "# map\n- home/\n")
    w(live / "skills" / "tidy" / "SKILL.md", "---\nname: tidy\n---\nTidy up.\n")
    seed = tmp_path / "box-seed"
    layout.init(seed, memory_dir=live / "memory", map_file=live / "CLAUDE.md", skills_dir=live / "skills",
                skills=None, skip=("synced",))
    git(seed, "add", "-A")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    git(seed, "remote", "add", "origin", str(bare))
    if push:
        git(seed, "push", "-q", "origin", "main")
    return bare


def box_clone(bare: Path, home: Path) -> Path:
    clone = home / "claude-home"
    clone.parent.mkdir(parents=True, exist_ok=True)
    if git(bare, "for-each-ref").strip():
        subprocess.run(["git", "clone", "-q", "-c", "core.autocrlf=false", str(bare), str(clone)], check=True)
    else:   # an empty remote: an inited clone with origin set
        subprocess.run(["git", "init", "-q", "-b", "main", str(clone)], check=True)
        git(clone, "remote", "add", "origin", str(bare))
    git(clone, "config", "user.name", "box")
    git(clone, "config", "user.email", "box@t")
    return clone


def box_home(tmp_path: Path, clone: Path, projects: Path, **hooks) -> ClaudeHome:
    """A box ClaudeHome as the session host builds it (no areas, laptop-authored paths never committed)."""
    cfg = Config(store=tmp_path / "unused", claude_home=ClaudeHomeConfig(path=clone))
    return ClaudeHome(cfg, host="box", clone=clone, areas=[], clock=Clock(), authored=boxlinks.BOX_HELD,
                      **hooks)


def remote_file(bare: Path, rel: str) -> str:
    return git(bare, "show", f"main:{rel}")


def make_box_host(fake_box, tmp_path: Path, script=None, *, clock=None, created=None, dragon=False, home=None,
                  name="cfg"):
    """A started box session host whose home holds the clone (``<home>/claude-home``). ``dragon``: the Dragon host
    (harden H3); ``home``/``name``: another uid's home and config folder (two hosts in one test)."""
    created = [] if created is None else created
    clock = clock or Clock(1000.0)
    home = home or tmp_path / "home"

    def runner_factory(store, cfg, *, lanes):
        return Runner(store, cfg, lanes=lanes, client_factory=make_factory(script or {}, created), clock=clock)

    cfg = Config(store=tmp_path / "unused-store", host_role="vps", lane_hosts=["vps"], remote_lane_hosts=["laptop"],
                 orchestrator=True, desk_url=fake_box.url, sessions=SessionsConfig(max_live=3))
    host = SessionHost(cfg, BoxClient(fake_box.url, TOKEN, timeout=5), runner_factory=runner_factory,
                       clock=clock, mem_reader=lambda: None, root=tmp_path / name, home=home,
                       sleep=lambda s: None, dragon=dragon)
    host.start()
    return SimpleNamespace(h=host, created=created, clock=clock, home=home)
