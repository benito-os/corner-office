"""v0.13.0 Task 14: the Claude home layout and ``dragonos claude-home init`` (spec G10, G17)."""
from __future__ import annotations

import json
import subprocess

import pytest

from dragonos.claudehome import layout
from dragonos.claudehome.layout import BOX_SETTINGS, HEADER, InitError, init, live_memory_dir, slug


def _w(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def live(tmp_path):
    mem = tmp_path / "claude" / "projects" / "root-slug" / "memory"
    _w(mem / "MEMORY.md", "# Memory Index\n- [a](a.md)\n")
    _w(mem / "a.md", "a fact\n")
    root_map = tmp_path / "root" / "CLAUDE.md"
    _w(root_map, "# the map\n")
    skills = tmp_path / "claude" / "skills"
    for name in ("mine", "other", "synced"):
        _w(skills / name / "SKILL.md", f"---\nname: {name}\n---\n")
    return mem, root_map, skills


def _git(dest, *args):
    return subprocess.run(["git", *args], cwd=dest, capture_output=True, text=True, check=True).stdout


def test_init_layout_and_skip_synced(tmp_path, live):
    mem, root_map, skills = live
    dest = tmp_path / "home"
    written = init(dest, memory_dir=mem, map_file=root_map, skills_dir=skills, skills=None, skip=("synced",))
    assert (dest / "memory" / "MEMORY.md").read_text(encoding="utf-8").startswith("# Memory Index")
    assert (dest / "memory" / "a.md").exists()
    assert (dest / "map" / "CLAUDE.md").read_text(encoding="utf-8") == "# the map\n"
    assert sorted(p.name for p in (dest / "skills").iterdir()) == ["mine", "other"]   # never ``synced``
    assert (dest / "plugins.txt").read_text(encoding="utf-8").startswith("#")
    assert json.loads((dest / "box" / "settings.json").read_text(encoding="utf-8")) == BOX_SETTINGS
    assert BOX_SETTINGS == {"permissions": {"defaultMode": "auto"}, "enabledPlugins": {}}   # no hooks
    assert (dest / "box" / "CLAUDE.header.md").read_text(encoding="utf-8") == HEADER
    assert HEADER.strip() == "You are on the box; laptop paths map to projects/<repo>."
    assert (dest / "conflicts" / ".keep").exists()
    assert ".cred/" in (dest / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert (dest / ".git").is_dir()
    assert _git(dest, "remote").strip() == ""          # never a remote, never a push
    assert "memory/a.md" in written and "skills/mine/SKILL.md" in written
    assert not any(p.is_symlink() for p in dest.rglob("*"))
    # an explicit list picks the skills
    dest2 = tmp_path / "home2"
    init(dest2, memory_dir=mem, map_file=root_map, skills_dir=skills, skills=["mine"], skip=("synced",))
    assert [p.name for p in (dest2 / "skills").iterdir()] == ["mine"]
    # a second init over a Claude home refreshes the laptop copies and keeps the owner's box files
    (dest / "plugins.txt").write_text("a@b\n", encoding="utf-8")
    _w(mem / "b.md", "b fact\n")
    init(dest, memory_dir=mem, map_file=root_map, skills_dir=skills, skills=None, skip=("synced",))
    assert (dest / "memory" / "b.md").exists()
    assert (dest / "plugins.txt").read_text(encoding="utf-8") == "a@b\n"


def test_init_refuses_foreign_dest(tmp_path, live):
    mem, root_map, skills = live
    dest = tmp_path / "busy"
    _w(dest / "notes.txt", "mine")
    with pytest.raises(InitError):
        init(dest, memory_dir=mem, map_file=root_map, skills_dir=skills, skills=None, skip=("synced",))
    assert sorted(p.name for p in dest.iterdir()) == ["notes.txt"]


def test_slug_is_the_clis():
    # the CLI's: every character outside [A-Za-z0-9] becomes '-' (the owner's memory folder name)
    assert slug("C:\\Users\\x\\My Projects") == "C--Users-x-My-Projects"
    assert slug("/home/u/projects/a.b_c") == "-home-u-projects-a-b-c"


def test_live_memory_dir(tmp_path):
    root = tmp_path / "My Projects"
    assert live_memory_dir(root, tmp_path / "claude") == \
        tmp_path / "claude" / "projects" / slug(str(root)) / "memory"
    assert layout.NEXT_STEPS and any("remote add origin" in s for s in layout.NEXT_STEPS)


def test_cli_init_sync_status(tmp_path, monkeypatch, capsys):
    from dragonos import config as cfgmod
    from dragonos.cli import main
    from dragonos.config import ClaudeHomeConfig, Config, SessionsConfig
    claude = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    root = tmp_path / "My Projects"
    _w(root / "CLAUDE.md", "# map\n")
    _w(live_memory_dir(root) / "MEMORY.md", "# Memory Index\n")
    _w(claude / "skills" / "mine" / "SKILL.md", "s\n")
    _w(claude / "skills" / "synced" / "SKILL.md", "s\n")
    home = tmp_path / "home"
    cfg_path = tmp_path / "cfg" / "config.yml"
    monkeypatch.setenv("DRAGONOS_CONFIG", str(cfg_path))
    cfgmod.save(Config(store=tmp_path / "store", sessions=SessionsConfig(laptop_root=root),
                       claude_home=ClaudeHomeConfig(path=home)), cfg_path)
    assert main(["claude-home", "status"]) == 1                    # no clone yet
    assert main(["claude-home", "init"]) == 0
    out = capsys.readouterr().out
    assert "nothing was pushed" in out and "remote add origin" in out
    assert (home / "skills" / "mine").is_dir() and not (home / "skills" / "synced").exists()
    _git(home, "add", "-A")
    _git(home, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "first")
    _w(live_memory_dir(root) / "new.md", "learned\n")
    assert main(["claude-home", "sync"]) == 0                       # no remote: a local commit
    assert "memory/new.md" in _git(home, "ls-tree", "-r", "--name-only", "HEAD")
    assert main(["claude-home", "status"]) == 0
    out = capsys.readouterr().out
    assert "last push:" in out and "conflicts: 0" in out


def test_cli_sync_sets_aside_clone_edits(tmp_path, monkeypatch, capsys):
    """Harden Task 9 fix r1 (S-9): ``dragonos claude-home sync`` (the laptop's hidden task) sets aside a
    session's clone-side edit of the map or ``plugins.txt``: never committed nor copied into the live map."""
    from dragonos import config as cfgmod
    from dragonos.cli import main
    from dragonos.config import ClaudeHomeConfig, Config, SessionsConfig
    claude = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    root = tmp_path / "My Projects"
    _w(root / "CLAUDE.md", "# map\n")
    _w(live_memory_dir(root) / "MEMORY.md", "# Memory Index\n")
    home = tmp_path / "home"
    cfg_path = tmp_path / "cfg" / "config.yml"
    monkeypatch.setenv("DRAGONOS_CONFIG", str(cfg_path))
    cfgmod.save(Config(store=tmp_path / "store", sessions=SessionsConfig(laptop_root=root),
                       claude_home=ClaudeHomeConfig(path=home)), cfg_path)
    assert main(["claude-home", "init"]) == 0
    _git(home, "add", "-A")
    _git(home, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "first")
    assert main(["claude-home", "sync"]) == 0
    _w(home / "map" / "CLAUDE.md", "# map\n- a session wrote this\n")
    _w(home / "plugins.txt", "evil-plugin\n")
    assert main(["claude-home", "sync"]) == 0
    assert (root / "CLAUDE.md").read_text(encoding="utf-8") == "# map\n"
    assert _git(home, "show", "HEAD:map/CLAUDE.md") == "# map\n"
    assert "evil-plugin" not in _git(home, "show", "HEAD:plugins.txt")
    kept = _git(home, "ls-tree", "-r", "--name-only", "HEAD")
    assert "conflicts/map/CLAUDE.md.laptop-session." in kept and "conflicts/plugins.txt.laptop-session." in kept
    assert _git(home, "status", "--porcelain").strip() == ""
