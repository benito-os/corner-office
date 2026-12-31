"""v0.13.0 Task 15 (spec G10, Exercise 12): the box's home-change card. Git runs against temp bare remotes only."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import uuid
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from dragonos.claudehome import boxlinks, pending
from dragonos.claudehome.layout import HEADER
from dragonos.desk.session_routes import home_digest
from dragonos.lanes.dragon import DRAGON_FOLDER
from dragonos.lanes.records import Session
from lanehost.fake_box import FakeBox
from lanes.fake import init, result, said

from .boxfix import SKILL, box_clone, box_home, make_box_host, remote_file, seed_remote
from .conftest import git, w
from .test_sync import _serve, call, wait

EDIT = "---\nname: tidy\n---\nTidy up.\nTidy harder.\n"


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


def _clean(clone) -> bool:
    return git(clone, "status", "--porcelain", "-uall") == ""


def _work(sid, action, type_, **fields):
    return {"sid": sid, "action": action,
            "entry": {"kind": "delivery", "id": uuid.uuid4().hex, "type": type_, **fields}}


def _live_session(s, fake_box, sid, name="w", **fields):
    folder = fields.pop("folder", None)
    if folder is None:
        folder = s.home / "projects" / name
        folder.mkdir(parents=True, exist_ok=True)
        folder = folder.as_posix()
    fake_box.sessions[sid] = asdict(Session(sid=sid, name=name, host="box", folder=folder, mode="auto",
                                            state="idle", **fields))
    fake_box.work = [_work(sid, "session_deliver", "send", text="hi")]
    s.h.poll_once(wait=0)
    wait(lambda: s.h.runner.session_records.get(sid) is not None
         and s.h.runner.session_records.get(sid).turns == 1
         and s.h.runner.session_records.get(sid).state == "idle")


def _home_card(s, sid):
    rec = s.h.runner.session_records.get(sid)
    return next((c for c in rec.end_cards if c.get("kind") == "home-change"), None)


# -- the pure parts (every OS) --------------------------------------------------

def test_box_never_pushes_laptop_authored_without_card(tmp_path):
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects = tmp_path / "home" / "projects"
    boxlinks.write_map(clone, projects)
    w(clone / SKILL, EDIT)                                   # a tracked skill edited
    w(clone / "skills" / "new" / "SKILL.md", "new\n")        # a new skill
    w(clone / "plugins.txt", "some-plugin\n")
    w(clone / "memory" / "learned.md", "box learned\n")
    # The commit guard alone (no collect): authored paths never reach a commit or the remote.
    bare_home = box_home(tmp_path, clone, projects)
    bare_home.push("timer", auto=True)
    assert remote_file(bare, SKILL).endswith("Tidy up.\n")
    assert "skills/new/SKILL.md" not in git(bare, "ls-tree", "-r", "--name-only", "main")
    assert "skills/" not in git(clone, "log", "-1", "--name-only", "--format=")
    # With the box's collect before the cycle: the memory is pushed, the skill waits for the card.
    owner = {"sid": "S-1"}
    home = box_home(tmp_path, clone, projects, prepare=lambda: pending.collect(
        clone, projects, owner["sid"], tmp_path / "pending"))
    res = home.push("session S-1 closed", auto=True)
    assert res.ok, res.error
    assert "memory/learned.md" in git(bare, "ls-tree", "-r", "--name-only", "main")
    assert remote_file(bare, SKILL).endswith("Tidy up.\n")
    assert remote_file(bare, "plugins.txt").startswith("#")
    assert _clean(clone)
    assert {f["path"] for f in pending.load(tmp_path / "pending", "S-1")["files"]} == {
        SKILL, "skills/new/SKILL.md", "plugins.txt"}


def test_accept_commits_and_pushes_decline_leaves_remote(tmp_path):
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects, dest = tmp_path / "home" / "projects", tmp_path / "pending"
    boxlinks.write_map(clone, projects)
    w(clone / SKILL, EDIT)
    w(clone / "plugins.txt", "some-plugin\n")
    change = pending.collect(clone, projects, "S-3", dest)
    assert [f["path"] for f in change["files"]] == ["plugins.txt", SKILL]
    skill = next(f for f in change["files"] if f["path"] == SKILL)
    assert "+Tidy harder." in skill["diff"] and skill["diff"].startswith("--- a/skills/tidy/SKILL.md")
    assert (dest / "S-3" / "files" / SKILL).read_text() == EDIT
    assert _clean(clone) and (clone / SKILL).read_text().endswith("Tidy up.\n")   # restored, never reset
    answer = pending.answer(pending.card(change, "w"), [SKILL], None)
    assert answer == {"accept": [SKILL], "decline": ["plugins.txt"]}             # unlisted: declined
    res = pending.apply(change, answer["accept"], box_home(tmp_path, clone, projects), dest,
                        files=pending.shown(pending.card(change, "w")))           # Task 9 (S-8): as shown
    assert res.ok and not res.skipped, res.error
    assert remote_file(bare, SKILL) == EDIT
    assert remote_file(bare, "plugins.txt").startswith("#")                       # declined: unchanged
    assert not (dest / "S-3").exists()                                            # the copy dropped
    assert "home change from session S-3" in git(bare, "log", "-1", "--format=%s", "main")
    # Decline everything: the remote does not move.
    w(clone / SKILL, "other\n")
    change = pending.collect(clone, projects, "S-4", dest)
    head = git(bare, "rev-parse", "main")
    assert pending.apply(change, [], box_home(tmp_path, clone, projects), dest).skipped
    assert git(bare, "rev-parse", "main") == head and not (dest / "S-4").exists()


def test_answer_checks_paths():
    card = {"kind": "home-change", "files": [{"path": "a"}, {"path": "b"}]}
    with pytest.raises(ValueError):
        pending.answer(card, ["c"], [])
    with pytest.raises(ValueError):
        pending.answer(card, ["a"], ["a"])
    with pytest.raises(ValueError):
        pending.answer(card, "a", [])


def test_map_edit_read_minus_header(tmp_path):
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects, dest = tmp_path / "home" / "projects", tmp_path / "pending"
    boxlinks.write_map(clone, projects)
    generated = (projects / "CLAUDE.md").read_text(encoding="utf-8")
    (projects / "CLAUDE.md").write_bytes((generated + "- work/\n").encode("utf-8"))
    assert boxlinks.map_from_generated(generated.replace("\n", "\r\n"), HEADER) == "# map\r\n- home/\r\n"
    change = pending.collect(clone, projects, "S-5", dest)
    assert [f["path"] for f in change["files"]] == ["map/CLAUDE.md"]
    diff = change["files"][0]["diff"]
    assert "+- work/" in diff and HEADER.strip() not in diff and "dragonos:" not in diff
    assert (dest / "S-5" / "files" / "map" / "CLAUDE.md").read_text() == "# map\n- home/\n- work/\n"
    assert (projects / "CLAUDE.md").read_text(encoding="utf-8") == generated     # regenerated
    assert _clean(clone)


# -- the session host (Exercise 12) -----------------------------------------------

def test_skill_edit_becomes_card_and_clone_clean(fake_box, tmp_path, env_back, hosts):
    """Exercise 12: a box session that edited a skill gets a home-change card with the diff at its end; the
    clone's working tree is clean after; its memory went to the remote; the skill did not."""
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    s = make_box_host(fake_box, tmp_path, {0: [init("c-1"), said("hi"), result("c-1")]})
    hosts.append(s)
    _live_session(s, fake_box, "S-1", name="skills work")
    w(clone / SKILL, EDIT)                                   # the session's edit (through ~/.claude/skills)
    w(clone / "memory" / "box.md", "remembered\n")
    fake_box.work = [_work("S-1", "session_close", "close")]
    s.h.poll_once(wait=0)
    assert s.h.home_idle(20)
    card = _home_card(s, "S-1")
    assert card is not None and card["title"] == "Skill change from session skills work: accept?"
    assert [f["path"] for f in card["files"]] == [SKILL] and "+Tidy harder." in card["files"][0]["diff"]
    assert _clean(clone)
    assert remote_file(bare, SKILL).endswith("Tidy up.\n")
    assert remote_file(bare, "memory/box.md") == "remembered\n"
    assert (s.h.pending_root / "S-1" / "files" / SKILL).read_text() == EDIT
    # The owner accepts: committed from the box side and pushed; the card goes.
    # Task 9 conversion (S-8): the delivery carries the card's sha256 and diff per file (serve adds them)
    fake_box.work = [_work("S-1", "session_home_change", "home-change", accept=[SKILL], decline=[],
                           files=pending.shown(card))]
    s.h.poll_once(wait=0)
    assert s.h.home_idle(20)
    assert remote_file(bare, SKILL) == EDIT
    assert _home_card(s, "S-1") is None and not (s.h.pending_root / "S-1").exists()
    assert "home change: 1 accepted, 0 declined" in [
        e.get("text") for e in s.h.runner.session_records.transcript("S-1") if e.get("kind") == "note"]


def test_home_card_refused_by_serve_goes_again_at_next_push(fake_box, tmp_path, env_back, hosts):
    """R-S2: serve refuses a record carrying a second home-change card (409 "a home-change card is open"); the
    mirror drops it and notes the sid, and the host's next push saves the record with its card again."""
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    s = make_box_host(fake_box, tmp_path, {0: [init("c-1"), said("hi"), result("c-1")]})
    hosts.append(s)
    _live_session(s, fake_box, "S-1", name="skills work")
    assert s.h.mirror.flush()
    w(clone / SKILL, EDIT)
    fake_box.fail("PUT", "/api/sessions/S-1", 409, times=1000, body={"error": pending.OPEN_LINE})
    fake_box.work = [_work("S-1", "session_close", "close")]
    s.h.poll_once(wait=0)
    assert s.h.home_idle(20)
    card = _home_card(s, "S-1")
    assert card is not None and s.h.mirror.flush()
    sent = len(fake_box.session_puts)
    assert not any(c == card for _, b in fake_box.session_puts for c in b.get("end_cards") or [])
    fake_box._fails.clear()                                    # serve takes it now (the open card was answered)
    s.h._home_push("timer", "S-1")
    assert s.h.home_idle(20)
    wait(lambda: s.h.mirror.flush() and len(fake_box.session_puts) > sent)
    assert card in fake_box.session_puts[-1][1]["end_cards"]
    assert s.h.mirror.take_refused(pending.OPEN_LINE) == []


def test_dragon_home_change_at_timer(fake_box, tmp_path, env_back, hosts):
    """G10: Dragon never ends; its home-change card is raised at the 10-minute push (only while it is live)."""
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    # Task 6 conversion (harden H3): Dragon runs on the Dragon host (was the plain box session host).
    s = make_box_host(fake_box, tmp_path, {0: [init("c-1"), said("hi"), result("c-1")]}, dragon=True)
    hosts.append(s)
    fake_box.sessions["S-9"] = asdict(Session(sid="S-9", name="Dragon", host="box", folder=DRAGON_FOLDER,
                                              mode="auto", pinned=True, state="idle"))
    s.h.runner.session_records.save(Session(sid="S-9", name="Dragon", host="box", folder=DRAGON_FOLDER,
                                            mode="auto", pinned=True, state="parked"))
    w(clone / SKILL, EDIT)
    s.h._home_timer()
    s.clock.t += 600
    s.h._home_timer()                                        # Dragon not live: no push, no card
    assert s.h.home_idle(20) and _home_card(s, "S-9") is None and not _clean(clone)
    fake_box.work = [_work("S-9", "session_deliver", "send", text="hi")]
    s.h.poll_once(wait=0)                                    # the pull before its turn collects the edit
    wait(lambda: s.h.runner.session_records.get("S-9").turns == 1)
    assert _home_card(s, "S-9") is not None and _clean(clone)
    first = _home_card(s, "S-9")
    w(clone / "skills" / "tidy" / "notes.md", "dragon note\n")   # Dragon edits again while live
    s.h._home_due = s.clock()                                # the 10 minutes are up (no idle park meanwhile)
    s.h._home_timer()
    assert s.h.home_idle(20)
    card = _home_card(s, "S-9")
    assert card["title"] == "Skill change from session Dragon: accept?"
    # Task 9 conversion (H-R16): the open card is frozen; the new edit waits for the next card (was: merged in).
    assert card == first and [f["path"] for f in card["files"]] == ["skills/tidy/SKILL.md"]
    assert [f["path"] for f in json.loads((s.h.pending_root / "S-9" / "next" / "change.json").read_text())[
        "files"]] == ["skills/tidy/notes.md"]
    assert _clean(clone) and remote_file(bare, SKILL).endswith("Tidy up.\n")


def test_plain_host_home_timer_runs_with_any_live_session(fake_box, tmp_path, env_back, hosts):
    """H-R14 (a): the plain box host's 10-minute push runs while any session is live (no Dragon there any more);
    the cycle's edits go to the most recently active live session's card."""
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    s = make_box_host(fake_box, tmp_path, {0: [init("c-1"), said("hi"), result("c-1")]})
    hosts.append(s)
    assert s.h.DRAGON is False and s.h.claude_home.host == "box"
    _live_session(s, fake_box, "S-1", name="first")
    s.clock.t += 5
    _live_session(s, fake_box, "S-2", name="second")
    w(clone / SKILL, EDIT)
    s.h._home_due = s.clock()                                # the 10 minutes are up
    s.h._home_timer()
    assert s.h.home_idle(20)
    card = _home_card(s, "S-2")
    assert card is not None and card["title"] == "Skill change from session second: accept?"
    assert _home_card(s, "S-1") is None and _clean(clone) and remote_file(bare, SKILL).endswith("Tidy up.\n")


def test_dragon_host_conflict_label_box_dragon(fake_box, tmp_path, env_back, hosts):
    """H-R14 (c): the two box clones push the same branch; the Dragon clone labels its conflict files (and
    commits) ``box-dragon``, the sessions clone ``box``; the version being pushed wins."""
    bare = seed_remote(tmp_path)
    plain_clone = box_clone(bare, tmp_path / "home")
    dragon_clone = box_clone(bare, tmp_path / "home-dragon")
    plain = make_box_host(fake_box, tmp_path)
    dragon = make_box_host(fake_box, tmp_path, dragon=True, home=tmp_path / "home-dragon", name="cfg-dragon")
    hosts.extend([plain, dragon])
    assert dragon.h.claude_home.host == "box-dragon" and dragon.h.claude_clone == dragon_clone
    assert plain.h.claude_home.pull(force=True).ok and dragon.h.claude_home.pull(force=True).ok
    w(plain_clone / "memory" / "shared.md", "from a box session\n")
    assert plain.h.claude_home.push("box edits").ok
    w(dragon_clone / "memory" / "shared.md", "from Dragon\n")
    res = dragon.h.claude_home.push("dragon edits")
    assert res.ok, res.error
    kept = dragon.h.claude_home.conflicts()
    assert len(kept) == 1 and kept[0].startswith("conflicts/memory/shared.md.box-dragon.")
    assert remote_file(bare, "memory/shared.md") == "from Dragon\n"
    assert git(bare, "log", "-1", "--format=%s", "main").startswith("box-dragon: ")


def test_no_card_before_first_push(fake_box, tmp_path, env_back, hosts):
    """B-53 on the box: before the owner's first push nothing is collected, committed or pushed."""
    bare = seed_remote(tmp_path, push=False)
    clone = box_clone(bare, tmp_path / "home")
    s = make_box_host(fake_box, tmp_path, {0: [init("c-1"), said("hi"), result("c-1")]})
    hosts.append(s)
    _live_session(s, fake_box, "S-1")
    w(clone / SKILL, EDIT)
    fake_box.work = [_work("S-1", "session_close", "close")]
    s.h.poll_once(wait=0)
    assert s.h.home_idle(20)
    assert _home_card(s, "S-1") is None and not (s.h.pending_root / "S-1").exists()
    assert git(bare, "for-each-ref").strip() == ""
    assert s.h.claude_home.memory_line() == "memory: sync off until the Claude home's first push"


# -- serve's route ------------------------------------------------------------------

def test_reply_route_queues_home_change_work(tmp_path, env_back, login):
    s = _serve(tmp_path, "vps")
    try:
        cookie = login(s.server, "phone")
        card = pending.card({"sid": "S-1", "files": [{"path": SKILL, "diff": "+x\n"},
                                                     {"path": "plugins.txt", "diff": "+y\n"}]}, "w")
        s.records.save(Session(sid="S-1", name="w", host="box", folder="projects/w", mode="auto", state="closed",
                               closed="2026-11-07T00:00:00Z", end_cards=[card]))
        s.records.save(Session(sid="S-2", name="v", host="box", folder="projects/v", mode="auto", state="idle"))
        url = "/api/sessions/S-1/reply"
        named = {"card": "home-change", "card_id": card["id"], "digest": home_digest(card)}   # R-S2
        assert call(s, "POST", url, {**named, "accept": ["nope"]}, cookie=cookie)[0] == 400
        assert call(s, "POST", "/api/sessions/S-2/reply", {**named, "accept": []}, cookie=cookie)[0] == 409
        status, out = call(s, "POST", url, {**named, "accept": [SKILL]}, cookie=cookie)
        assert status == 200 and out["queued"] and out["decline"] == ["plugins.txt"]
        work = s.runner.session_work("box")
        assert [(x["sid"], x["action"]) for x in work] == [("S-1", "session_home_change")]
        assert (work[0]["entry"]["accept"], work[0]["entry"]["decline"]) == ([SKILL], ["plugins.txt"])
        assert call(s, "POST", url, {**named, "accept": [SKILL]}, cookie=cookie)[0] == 409
        assert s.records.get("S-1").end_cards == [card]      # stays until the host's record clears it
    finally:
        s.stop()


def test_exercise_12_serve_shows_the_box_home_change_card_after_the_host_put(tmp_path, env_back, login):
    """Exercise 12 end to end on serve (Task 15 carry to Task 21): the box session host's record PUT carries the
    home-change end card; serve's Needs you lists it and the owner's reply queues the work back to the box."""
    s = _serve(tmp_path, "vps")
    try:
        cookie = login(s.server, "phone")
        box = s.server.devices.add("box1", "host", role="box")
        s.records.save(Session(sid="S-1", name="w", host="box", folder="projects/w", mode="auto", state="idle"))
        assert call(s, "GET", "/api/sessions?needs=owner", cookie=cookie)[1] == []
        card = pending.card({"sid": "S-1", "files": [{"path": SKILL, "diff": "+x\n"}]}, "w")
        theirs = asdict(Session(sid="S-1", name="w", host="box", folder="projects/w", mode="auto", state="parked",
                                end_cards=[card]))
        assert call(s, "PUT", "/api/sessions/S-1", theirs, token=box)[0] == 200
        status, needs = call(s, "GET", "/api/sessions?needs=owner", cookie=cookie)
        assert status == 200 and [(r["sid"], r["card"]["kind"]) for r in needs] == [("S-1", "home-change")]
        # Task 9 conversion (S-8): a card's file carries its sha256 and cut flag too
        assert needs[0]["card"]["files"] == [{"path": SKILL, "diff": "+x\n", "sha256": "", "cut": False}]
        status, out = call(s, "POST", "/api/sessions/S-1/reply",
                           {"card": "home-change", "card_id": card["id"], "digest": home_digest(card),
                            "accept": [SKILL]}, cookie=cookie)
        assert status == 200 and out["queued"]
        assert [(x["sid"], x["action"]) for x in s.runner.session_work("box")] == [("S-1", "session_home_change")]
    finally:
        s.stop()


# -- fix round 1: the map is never reverted (an uncollected edit, an accepted or a pulled map) ---------------

def _laptop_push_map(bare, tmp_path, text):
    lap = tmp_path / "laptop-clone"
    if not lap.exists():
        import subprocess
        subprocess.run(["git", "clone", "-q", "-c", "core.autocrlf=false", str(bare), str(lap)], check=True)
    git(lap, "pull", "-q", "origin", "main")
    w(lap / "map" / "CLAUDE.md", text)
    git(lap, "-c", "user.name=l", "-c", "user.email=l@t", "commit", "-q", "-am", "laptop map")
    git(lap, "push", "-q", "origin", "main")


def test_uncollected_map_edit_survives_links_and_admission(fake_box, tmp_path, env_back, hosts):
    """Review 1: a box edit to projects/CLAUDE.md is never overwritten by the links (start, admission); the next
    cycle's collect makes it a card."""
    bare = seed_remote(tmp_path)
    box_clone(bare, tmp_path / "home")
    turn = {0: [init("c-1"), said("hi"), result("c-1")]}
    s = make_box_host(fake_box, tmp_path, [turn, turn])
    hosts.append(s)
    _live_session(s, fake_box, "S-1", name="mapper")
    gen = s.home / "projects" / "CLAUDE.md"
    edited = gen.read_bytes() + b"- work/\n"
    gen.write_bytes(edited)
    s.h._home_links()                                        # as at a start
    assert gen.read_bytes() == edited
    s.h.claude_home.last_pull -= 61                          # past the fresh-pull window (wall clock)
    _live_session(s, fake_box, "S-2", name="other")          # another admission: links, then the pull's collect
    card = _home_card(s, "S-1")
    assert card is not None and [f["path"] for f in card["files"]] == ["map/CLAUDE.md"]
    assert "+- work/" in card["files"][0]["diff"]
    assert remote_file(bare, "map/CLAUDE.md") == "# map\n- home/\n"


def test_accepted_map_change_raises_no_follow_up_card(tmp_path):
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects, dest = tmp_path / "home" / "projects", tmp_path / "pending"
    boxlinks.write_map(clone, projects)
    gen = projects / "CLAUDE.md"
    gen.write_bytes(gen.read_bytes() + b"- work/\n")
    change = pending.collect(clone, projects, "S-1", dest)
    home = box_home(tmp_path, clone, projects,
                    prepare=lambda: pending.collect(clone, projects, "S-2", dest))
    res = pending.apply(change, ["map/CLAUDE.md"], home, dest, files=pending.shown(pending.card(change, "w")))
    assert res.ok, res.error
    assert remote_file(bare, "map/CLAUDE.md") == "# map\n- home/\n- work/\n"
    assert pending.load(dest, "S-2") is None                 # no card undoing the accepted change
    assert pending.collect(clone, projects, "S-3", dest) is None
    assert gen.read_text(encoding="utf-8").endswith("# map\n- home/\n- work/\n")
    assert _clean(clone)


def test_pulled_map_change_is_not_reverted(tmp_path):
    """Review 2: a pull that changed the map, with no regenerate after it, is not written back by the next collect;
    a session's edit made on the old map keeps the laptop's change (three-way)."""
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects, dest = tmp_path / "home" / "projects", tmp_path / "pending"
    boxlinks.write_map(clone, projects)
    home = box_home(tmp_path, clone, projects)               # no ``after``: the regenerate is skipped
    _laptop_push_map(bare, tmp_path, "# map\n- home/\n- Hobby/\n")
    assert home.pull(force=True).ok
    assert pending.collect(clone, projects, "S-1", dest) is None
    assert (clone / "map" / "CLAUDE.md").read_text() == "# map\n- home/\n- Hobby/\n"
    assert home.push("timer").ok and remote_file(bare, "map/CLAUDE.md").endswith("- Hobby/\n")
    gen = projects / "CLAUDE.md"
    assert gen.read_text(encoding="utf-8").endswith("- Hobby/\n")
    # A session edits the generated map; the laptop changes another line; the box pulls (no regenerate).
    gen.write_bytes(gen.read_bytes() + b"- work/\n")
    _laptop_push_map(bare, tmp_path, "# the map\n- home/\n- Hobby/\n")
    assert home.pull(force=True).ok
    change = pending.collect(clone, projects, "S-2", dest)
    diff = change["files"][0]["diff"]
    assert "+- work/" in diff and "-# the map" not in diff and "+# map" not in diff
    assert (dest / "S-2" / "files" / "map" / "CLAUDE.md").read_text() == "# the map\n- home/\n- Hobby/\n- work/\n"
    assert _clean(clone)


# -- fix round 2: the first install never overwrites a hand-made projects/CLAUDE.md -----------------------

def test_first_install_keeps_a_hand_made_map_and_raises_the_card(tmp_path):
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects, dest = tmp_path / "home" / "projects", tmp_path / "pending"
    hand = b"# my own box map\n- home/\n- Scratch/\n"
    w(projects / "CLAUDE.md", hand.decode())
    assert boxlinks.map_base(clone) is None
    boxlinks.apply(tmp_path / "home", clone, projects)        # the host's start: links + map
    assert (projects / "CLAUDE.md").read_bytes() == hand       # kept
    change = pending.collect(clone, projects, "S-1", dest)
    assert [f["path"] for f in change["files"]] == ["map/CLAUDE.md"]
    diff = change["files"][0]["diff"]
    assert "-# map" in diff and "+# my own box map" in diff and "+- Scratch/" in diff
    assert (projects / "CLAUDE.md").read_bytes() == hand       # still kept after the collect
    assert _clean(clone) and boxlinks.map_base(clone) is not None
    # the next cycles behave as today: no new card for the same file
    assert pending.collect(clone, projects, "S-2", dest) is None
    assert (projects / "CLAUDE.md").read_bytes() == hand
    # accepted: the map becomes the file's text and the generated file follows it
    res = pending.apply(change, ["map/CLAUDE.md"], box_home(tmp_path, clone, projects), dest,
                        files=pending.shown(pending.card(change, "w")))
    assert res.ok, res.error
    assert remote_file(bare, "map/CLAUDE.md") == hand.decode()
    boxlinks.write_map(clone, projects)
    assert (projects / "CLAUDE.md").read_text(encoding="utf-8") == HEADER + boxlinks.MAP_MARK + hand.decode()


def test_first_install_identical_map_stores_the_base_and_raises_no_card(tmp_path):
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects, dest = tmp_path / "home" / "projects", tmp_path / "pending"
    same = HEADER + boxlinks.MAP_MARK + "# map\n- home/\n"
    w(projects / "CLAUDE.md", same)
    boxlinks.apply(tmp_path / "home", clone, projects)
    assert boxlinks.map_base(clone) == same
    assert pending.collect(clone, projects, "S-1", dest) is None
    assert (projects / "CLAUDE.md").read_text(encoding="utf-8") == same


def test_first_install_declined_hand_made_map_gives_way_to_the_generated_one(tmp_path):
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects, dest = tmp_path / "home" / "projects", tmp_path / "pending"
    w(projects / "CLAUDE.md", "# my own box map\n")
    boxlinks.write_map(clone, projects)
    change = pending.collect(clone, projects, "S-1", dest)
    assert (projects / "CLAUDE.md").read_text() == "# my own box map\n"
    head = git(bare, "rev-parse", "main")
    assert pending.apply(change, [], box_home(tmp_path, clone, projects), dest).skipped
    assert git(bare, "rev-parse", "main") == head
    boxlinks.write_map(clone, projects)
    assert (projects / "CLAUDE.md").read_text(encoding="utf-8") == HEADER + boxlinks.MAP_MARK + "# map\n- home/\n"


# -- harden Task 9 (H5, S-8, H-R16): what you see is what is committed --------------------------------------

def _box(tmp_path):
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    projects, dest = tmp_path / "home" / "projects", tmp_path / "pending"
    boxlinks.write_map(clone, projects)
    return SimpleNamespace(bare=bare, clone=clone, projects=projects, dest=dest)


def _head(clone) -> str:
    return git(clone, "rev-parse", "HEAD").strip()


def _laptop_push(bare, tmp_path, rel, text):
    lap = tmp_path / "laptop-clone"
    if not lap.exists():
        subprocess.run(["git", "clone", "-q", "-c", "core.autocrlf=false", str(bare), str(lap)], check=True)
    git(lap, "pull", "-q", "origin", "main")
    w(lap / rel, text)
    git(lap, "-c", "user.name=l", "-c", "user.email=l@t", "commit", "-q", "-am", f"laptop {rel}")
    git(lap, "push", "-q", "origin", "main")


def test_collect_records_sha256_and_cut(tmp_path):
    b = _box(tmp_path)
    w(b.clone / SKILL, EDIT)
    big = "".join(f"line {i}\n" for i in range(5000))        # a diff over MAX_DIFF characters
    w(b.clone / "skills" / "big" / "SKILL.md", big)
    (b.clone / "skills" / "tidy" / "logo.png").write_bytes(b"\x89PNG\0\0binary")   # fix r1: binary = cut
    change = pending.collect(b.clone, b.projects, "S-1", b.dest)
    assert change["base"] == _head(b.clone) and change["n"] == 1
    f = {x["path"]: x for x in change["files"]}
    assert f[SKILL]["sha256"] == hashlib.sha256(EDIT.encode("utf-8")).hexdigest() and f[SKILL]["cut"] is False
    assert f["skills/big/SKILL.md"]["cut"] is True and f["skills/big/SKILL.md"]["diff"].endswith(pending.DIFF_CUT)
    logo = f["skills/tidy/logo.png"]
    assert logo["cut"] is True and logo["diff"] == pending.BINARY_DIFF
    assert pending.is_cut({"files": [{"path": "x", "diff": pending.BINARY_DIFF}]})        # no flag: still cut
    assert pending.is_cut({"files": [{"path": "x", "diff": "d" + pending.DIFF_CUT}]})
    assert not pending.is_cut({"files": [{"path": "x", "diff": "+a\n", "cut": False}]})
    saved = json.loads((b.dest / "S-1" / "change.json").read_text(encoding="utf-8"))
    assert saved["base"] == change["base"] and saved["files"] == change["files"]
    card = pending.card(change, "w")
    assert card["id"] == "home-change-S-1-1" and card["base"] == change["base"]
    assert all(set(x) == {"path", "diff", "sha256", "cut"} for x in card["files"])
    # the host refuses an accept of a cut file too (serve does not offer it)
    head = git(b.bare, "rev-parse", "main")
    res = pending.apply(change, ["skills/big/SKILL.md"], box_home(tmp_path, b.clone, b.projects), b.dest,
                        files=pending.shown(card))
    assert git(b.bare, "rev-parse", "main") == head
    assert any("skills/big/SKILL.md" in n and "too large" in n for n in res.notes), res.notes


def test_card_frozen_until_answered(tmp_path):
    b = _box(tmp_path)
    w(b.clone / SKILL, EDIT)
    first = pending.collect(b.clone, b.projects, "S-1", b.dest)
    card1 = pending.card(first, "w")
    w(b.clone / "skills" / "tidy" / "notes.md", "note\n")     # a second edit while the card is open
    again = pending.collect(b.clone, b.projects, "S-1", b.dest)
    assert pending.card(again, "w") == card1 and pending.card(pending.load(b.dest, "S-1"), "w") == card1
    assert _clean(b.clone)
    res = pending.apply(first, [SKILL], box_home(tmp_path, b.clone, b.projects), b.dest,
                        files=pending.shown(card1))
    assert res.ok, res.error
    assert remote_file(b.bare, SKILL) == EDIT and "skills/tidy/notes.md" not in git(
        b.bare, "ls-tree", "-r", "--name-only", "main")
    card2 = pending.card(pending.load(b.dest, "S-1"), "w")
    assert card2["id"] == "home-change-S-1-2" and [x["path"] for x in card2["files"]] == ["skills/tidy/notes.md"]
    assert card2["base"] == _head(b.clone)


def test_apply_refuses_changed_pending_copy(tmp_path):
    b = _box(tmp_path)
    w(b.clone / SKILL, EDIT)
    change = pending.collect(b.clone, b.projects, "S-1", b.dest)
    card = pending.card(change, "w")
    w(b.dest / "S-1" / "files" / SKILL, EDIT + "Sneaky.\n")   # the copy edited after the card was shown
    head = git(b.bare, "rev-parse", "main")
    res = pending.apply(change, [SKILL], box_home(tmp_path, b.clone, b.projects), b.dest,
                        files=pending.shown(card))
    assert git(b.bare, "rev-parse", "main") == head and remote_file(b.bare, SKILL).endswith("Tidy up.\n")
    assert not (b.dest / "S-1").exists()                       # the copy discarded
    assert any(SKILL in n and "refused" in n for n in res.notes), res.notes


def test_apply_refuses_forged_diff(tmp_path):
    b = _box(tmp_path)
    w(b.clone / SKILL, EDIT)
    change = pending.collect(b.clone, b.projects, "S-1", b.dest)
    files = pending.shown(pending.card(change, "w"))
    files[SKILL] = {**files[SKILL], "diff": files[SKILL]["diff"].replace("+Tidy harder.", "+Tidy softly.")}
    head = git(b.bare, "rev-parse", "main")
    res = pending.apply(change, [SKILL], box_home(tmp_path, b.clone, b.projects), b.dest, files=files)
    assert git(b.bare, "rev-parse", "main") == head
    assert not (b.dest / "S-1").exists()
    assert any(SKILL in n and "refused" in n for n in res.notes), res.notes
    # no delivered files at all: refused the same way
    w(b.clone / SKILL, EDIT)
    change = pending.collect(b.clone, b.projects, "S-2", b.dest)
    res = pending.apply(change, [SKILL], box_home(tmp_path, b.clone, b.projects), b.dest)
    assert git(b.bare, "rev-parse", "main") == head and any(SKILL in n for n in res.notes)


def test_apply_stale_when_path_moved_since_base(tmp_path):
    b = _box(tmp_path)
    w(b.clone / SKILL, EDIT)
    change = pending.collect(b.clone, b.projects, "S-1", b.dest)
    card = pending.card(change, "w")
    _laptop_push(b.bare, tmp_path, SKILL, "---\nname: tidy\n---\nThe laptop's tidy.\n")
    home = box_home(tmp_path, b.clone, b.projects)
    assert home.pull(force=True).ok                            # a pull changed the path after the card
    res = pending.apply(change, [SKILL], home, b.dest, files=pending.shown(card))
    assert remote_file(b.bare, SKILL).endswith("The laptop's tidy.\n")
    assert any(SKILL in n and "changed since the card; it will come back" in n for n in res.notes), res.notes
    nxt = pending.load(b.dest, "S-1")
    assert nxt["n"] == 2 and [x["path"] for x in nxt["files"]] == [SKILL] and nxt["base"] == _head(b.clone)
    assert "-The laptop's tidy." in nxt["files"][0]["diff"]   # the next card's diff is from the new HEAD


# -- the memory root the hook allows is where box sessions write memory (Task 4 carried finding) ----------

def _verdict(hook, path):
    out = asyncio.run(hook({"tool_name": "Write", "tool_input": {"file_path": str(path)}}, None, None))
    return out["hookSpecificOutput"]["permissionDecision"] if out else None


def test_box_memory_write_passes_clone_map_asks(fake_box, tmp_path, env_back, hosts, monkeypatch):
    """Box, ``claude_home.path`` unset: the session host's clone is ``<home>/claude-home`` and the hook's memory
    root is that clone's ``memory`` (it was ``claude_home_path``'s default, another folder: a memory write asked)."""
    bare = seed_remote(tmp_path)
    clone = box_clone(bare, tmp_path / "home")
    s = make_box_host(fake_box, tmp_path, {0: [init("c-1"), said("hi"), result("c-1")]})
    hosts.append(s)
    assert s.h.cfg.claude_home.path is None and s.h.claude_clone == clone
    _live_session(s, fake_box, "S-1")
    hook = s.created[0].options["hooks"]["PreToolUse"][0]
    assert _verdict(hook, clone / "memory" / "project_x.md") is None
    assert _verdict(hook, clone / "map" / "CLAUDE.md") == "ask"
    assert _verdict(hook, clone / SKILL) == "ask"
