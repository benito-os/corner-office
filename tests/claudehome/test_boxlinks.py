"""v0.13.0 Task 15 (spec G10, box side): links into the clone, the generated map, memory by setting."""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict

import pytest

from dragonos.claudehome import boxlinks, pending
from dragonos.claudehome.layout import HEADER
from dragonos.lanes.records import Session
from lanehost.fake_box import FakeBox
from lanes.fake import init, result, said

from .boxfix import box_clone, box_home, make_box_host, remote_file, seed_remote
from .conftest import git, w
from .test_sync import Recorder, wait

POSIX = pytest.mark.skipif(os.name == "nt", reason="symlinks are made on the box (Linux) only; never on Windows")


@pytest.fixture
def fake_box():
    box = FakeBox().start()
    try:
        yield box
    finally:
        box.close()


@pytest.fixture
def env_back():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def hosts():
    made = []
    yield made
    for s in made:
        s.h.close(timeout=1)


@POSIX
def test_links_point_into_clone(tmp_path):
    clone = box_clone(seed_remote(tmp_path), tmp_path / "home")
    home, projects = tmp_path / "home", tmp_path / "home" / "projects"
    w(home / ".claude" / "settings.json", '{"mine": true}\n')    # a real file where the link goes
    boxlinks.apply(home, clone, projects)
    boxlinks.apply(home, clone, projects)                         # idempotent
    skills, settings = home / ".claude" / "skills", home / ".claude" / "settings.json"
    assert skills.is_symlink() and skills.resolve() == (clone / "skills").resolve()
    assert settings.is_symlink() and settings.resolve() == (clone / "box" / "settings.json").resolve()
    assert (home / ".claude" / "settings.json.pre-dragonos").read_text() == '{"mine": true}\n'   # moved, kept
    assert (skills / "tidy" / "SKILL.md").read_text().endswith("Tidy up.\n")


@POSIX
def test_links_go_in_the_sessions_uid_home(fake_box, tmp_path, env_back, hosts):
    box_clone(seed_remote(tmp_path), tmp_path / "home")
    s = make_box_host(fake_box, tmp_path)
    hosts.append(s)
    assert (s.home / ".claude" / "skills").is_symlink()
    assert (s.home / ".claude" / "settings.json").is_symlink()
    assert (s.home / "projects" / "CLAUDE.md").is_file()


def test_generated_map_has_header_and_never_travels_back(tmp_path):
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects = tmp_path / "home" / "projects"
    boxlinks.write_map(clone, projects)
    text = (projects / "CLAUDE.md").read_text(encoding="utf-8")
    assert text == HEADER + boxlinks.MAP_MARK + "# map\n- home/\n"
    assert boxlinks.map_from_generated(text, HEADER) == "# map\n- home/\n"
    # an untouched generated map is no edit; a box push leaves the remote's map as the laptop wrote it
    assert pending.collect(clone, projects, "S-1", tmp_path / "pending") is None
    home = box_home(tmp_path, clone, projects)
    assert home.push("timer", auto=True).ok
    assert remote_file(bare, "map/CLAUDE.md") == "# map\n- home/\n"
    assert HEADER.strip() not in remote_file(bare, "map/CLAUDE.md")
    assert git(clone, "status", "--porcelain") == ""


def test_box_session_memory_is_the_clone_by_setting(fake_box, tmp_path, env_back, hosts):
    """Ruling B-55 (P2 verified): no per-slug memory link; every box session's options carry
    ``autoMemoryDirectory`` = the clone's memory folder, whatever its folder."""
    clone = box_clone(seed_remote(tmp_path), tmp_path / "home")
    s = make_box_host(fake_box, tmp_path, {0: [init("c-1"), said("hi"), result("c-1")]})
    hosts.append(s)
    folder = s.home / "projects" / "repo"
    folder.mkdir(parents=True)
    fake_box.sessions["S-1"] = asdict(Session(sid="S-1", name="w", host="box", folder=folder.as_posix(),
                                              mode="auto", state="idle"))
    fake_box.work = [{"sid": "S-1", "action": "session_deliver",
                      "entry": {"kind": "delivery", "id": uuid.uuid4().hex, "type": "send", "text": "hi"}}]
    s.h.poll_once(wait=0)
    wait(lambda: s.h.runner.session_records.get("S-1").turns == 1)
    options = s.created[0].options
    assert json.loads(options["settings"]) == {"autoMemoryDirectory": (clone / "memory").as_posix()}
    assert options["cwd"] == folder.as_posix()
    assert not (s.home / ".claude" / "projects").exists() or not any(
        p.is_symlink() for p in (s.home / ".claude" / "projects").rglob("*"))


def test_box_admit_chains_the_lane_host_pull(fake_box, tmp_path, env_back, hosts):
    """Carry 2: ``SessionHost._admit`` (capacity) chains ``LaneHost._admit``: the pull runs before the turn."""
    log: list[str] = []
    s = make_box_host(fake_box, tmp_path, {0: [init("c-1"), said("hi"), result("c-1")]})
    hosts.append(s)
    s.h.claude_home = Recorder(log)
    folder = s.home / "projects" / "w"
    folder.mkdir(parents=True)
    fake_box.sessions["S-2"] = asdict(Session(sid="S-2", name="w", host="box", folder=folder.as_posix(),
                                              mode="auto", state="idle"))
    fake_box.work = [{"sid": "S-2", "action": "session_deliver",
                      "entry": {"kind": "delivery", "id": uuid.uuid4().hex, "type": "send", "text": "hi"}}]
    s.h.poll_once(wait=0)
    wait(lambda: s.h.runner.session_records.get("S-2").turns == 1)
    assert log == ["pull"]
    assert s.h.runner.session_records.get("S-2").home_base == "base123"
