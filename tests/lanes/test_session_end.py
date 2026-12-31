"""v0.13.0 Task 16 (spec G10, G14, Exercise 12): the session-end record card."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace

import pytest

from dragonos.claudehome.sync import Area, ClaudeHome
from dragonos.config import ClaudeHomeConfig, Config, SessionsConfig
from dragonos.lanes import session_end
from dragonos.lanes.errors import LaneInvalid
from dragonos.lanes.records import Session
from dragonos.lanes.runner import Runner
from dragonos.lanes.session_end import RECORD_TURN_TEXT, apply_record, record_card
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store
from lanehost.test_sessions_laptop import _new, _settled, call, env_back, served  # noqa: F401 - fixtures
from .fake import init, make_factory, result, said

ITEM = {"kind": "task", "title": "Write the follow-up", "project": "demo", "body": "after the call"}
NOTE = {"ref": "demo", "text": "decided to keep the old layout"}
STATUS = {"project": "demo", "text": "layout settled"}


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def git(cwd, *args) -> str:
    return subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout


@pytest.fixture
def rig(store_root, tmp_path):
    """``rig(script, **sessions)``: a laptop runner (sessions run here) whose store has project ``demo``."""
    saved = dict(os.environ)   # a session connect strips CLAUDE* markers from os.environ
    made = []

    def make(script=None, **sessions):
        store = Store(store_root)
        folder = tmp_path / "work"
        folder.mkdir(exist_ok=True)
        store.save_project(Project(slug="demo", path=folder.as_posix(), name="demo"))
        cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"],
                     lanes_dir=tmp_path / "lanes", sessions=SessionsConfig(**sessions))
        created: list = []
        r = Runner(store, cfg, client_factory=make_factory(script or {}, created))
        r.start_thread()
        made.append(r)
        return SimpleNamespace(r=r, created=created, folder=folder.as_posix(), store=store, cfg=cfg)

    yield make
    for r in made:
        r.shutdown()
    os.environ.clear()
    os.environ.update(saved)


def _talked(s, *, mode="ask", name="work") -> str:
    """A free session that ran one owner turn; its sid."""
    sid = s.r.session_create(name=name, host="laptop", folder=s.folder, mode=mode).sid
    s.r.session_send(sid, "tidy the notes")
    wait(lambda: s.r.session_records.get(sid).state == "idle" and s.r.session_records.get(sid).turns == 1)
    return sid


def _card(s, sid):
    return session_end.find_card(s.r.session_records.get(sid))


def _ledger(store, key) -> list[str]:
    return [ln.rsplit(" · ", 1)[-1] for ln in store.ledger_for(key)]


TURN_AND_RECORD = {0: [init("c-1"), said("tidied"), result("c-1")], 1: [said("nothing"), result("c-1")]}


@pytest.fixture
def home(tmp_path):
    """A Claude home over a temp bare remote (never a real one) whose ``memory/x.md`` is ``x v1``; its live memory
    folder pulled once (as a session's first turn does)."""
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    seed = tmp_path / "seed"
    (seed / "memory").mkdir(parents=True)
    (seed / "memory" / "x.md").write_bytes(b"x v1\n")
    (seed / "memory" / "MEMORY.md").write_bytes(b"# Memory\n")
    git(seed, "init", "-q", "-b", "main")
    git(seed, "add", "-A")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    git(seed, "remote", "add", "origin", str(bare))
    git(seed, "push", "-q", "origin", "main")
    clone = tmp_path / "home-clone"
    subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True)
    git(clone, "config", "user.name", "lap")
    git(clone, "config", "user.email", "lap@t")
    live = tmp_path / "live-memory"
    live.mkdir()
    cfg = Config(store=tmp_path / "home-store", claude_home=ClaudeHomeConfig(repo=str(bare), path=clone))
    h = ClaudeHome(cfg, host="laptop", clone=clone, areas=[Area("memory", live)])
    assert h.pull(force=True).ok and (live / "x.md").read_text() == "x v1\n"
    return SimpleNamespace(home=h, live=live, bare=bare, clone=clone)


def _remote_text(bare: Path, rel: str) -> str:
    return git(bare, "show", f"main:{rel}")


# -- Exercise 12: a laptop session through serve -----------------------------------

def test_record_card_lists_proposals_and_memory(served, login, tmp_path, home):
    """A session that called propose_record (one item, one note) and changed one memory file gets one record card
    at Close listing both and the file; Record all files the item and the note; Revert restores the file from
    home_base in the test remote."""
    s = served
    s.store.save_project(Project(slug="demo", path="/srv/demo", name="demo"))
    cookie = login(s.server, "phone")
    folder = tmp_path / "work"
    folder.mkdir()
    lap = s.host({0: [init("c-1"), said("noted"), result("c-1")]},
                 laptop_root=tmp_path)   # harden G3: a laptop session's folder is inside laptop_root
    lap.h.claude_home = home.home
    lap.h.poll_once(wait=0)
    sid = _new(s, cookie, folder, mode="ask", name="work")["sid"]
    assert call(s, "POST", f"/api/sessions/{sid}/send", {"text": "remember the layout"}, cookie=cookie)[0] == 200
    lap.h.poll_once(wait=0)
    wait(lambda: lap.h.runner.session_records.get(sid).turns == 1)
    _settled(lap.h, s, sid)
    base = lap.h.runner.session_records.get(sid).home_base
    assert base == home.home.head()
    # The session's propose_record (the host's read tool posts it to serve) and its memory edit.
    status, _ = call(s, "POST", f"/api/sessions/{sid}/proposals", {"items": [ITEM], "notes": [NOTE]},
                     token=s.token)
    assert status == 200
    (home.live / "x.md").write_bytes(b"x v2: the layout stays\n")

    assert call(s, "POST", f"/api/sessions/{sid}/close", {}, cookie=cookie)[0] == 200
    close = [e for e in s.records.transcript(sid) if e.get("type") == "close"][-1]
    assert close["record_turn"] is False          # proposals are there: no record turn
    lap.h.poll_once(wait=0)
    assert lap.h.home_idle(20)
    assert lap.h.mirror.flush()
    assert _remote_text(home.bare, "memory/x.md") == "x v2: the layout stays\n"   # the end push came first

    card = session_end.find_card(s.records.get(sid))
    assert card is not None and [c["kind"] for c in s.records.get(sid).end_cards] == ["record"]
    assert card["title"] == "Session work wants to record: 1 item, 1 note, 1 memory file"
    assert [(ln["id"], ln["text"]) for ln in card["lines"]] == [
        ("items-0", "item (task, demo): Write the follow-up"),
        ("notes-0", "note on demo: decided to keep the old layout")]
    assert card["memory"] == ["memory/x.md"] and card["options"] == ["record_all", "record_none"]
    status, needs = call(s, "GET", "/api/sessions?needs=owner", cookie=cookie)
    assert status == 200 and [r["card"]["id"] for r in needs if r.get("sid") == sid] == [card["id"]]
    assert lap.created[0].queries == ["remember the layout"]   # no record turn was sent

    status, out = call(s, "POST", f"/api/sessions/{sid}/reply",
                       {"card": "record", "option": "record_all", "revert": ["memory/x.md"]}, cookie=cookie)
    assert status == 200, out
    assert out["items"][0]["created"] is True and out["notes"] == 1 and out["revert"] == ["memory/x.md"]
    item = s.store.get(out["items"][0]["id"])
    assert (item.title, item.project, item.kind) == ("Write the follow-up", "demo", "task")
    assert f"decided to keep the old layout (via session {sid})" in _ledger(s.store, "demo")
    assert session_end.find_card(s.records.get(sid)) is None   # gone from serve's copy at once
    again = call(s, "POST", f"/api/sessions/{sid}/reply", {"card": "record", "option": "record_all"},
                 cookie=cookie)
    assert again[0] == 409   # answered once only

    lap.h.poll_once(wait=0)                        # the host's ``record`` work: the revert, then the card's end
    assert lap.h.home_idle(20)
    assert _remote_text(home.bare, "memory/x.md") == "x v1\n"
    assert (home.live / "x.md").read_text() == "x v1\n"
    assert lap.h.mirror.flush()
    assert session_end.find_card(lap.h.runner.session_records.get(sid)) is None
    assert session_end.find_card(s.records.get(sid)) is None
    notes = [e["text"] for e in s.records.transcript(sid) if e.get("kind") == "note"]
    assert "memory reverted: memory/x.md" in notes
    assert s.runner.session_work("laptop") == []


# -- the record turn ----------------------------------------------------------------

def test_no_card_when_nothing(rig):
    s = rig()
    sid = s.r.session_create(name="quiet", host="laptop", folder=s.folder, mode="ask").sid
    rec = s.r.session_close(sid)
    assert rec.state == "closed" and rec.end_cards == [] and s.created == []   # no turn, no card
    assert record_card(rec, []) is None
    assert record_card(rec, ["memory/x.md"])["memory"] == ["memory/x.md"]   # a changed file alone is a card


def test_record_turn_only_without_proposals_and_with_owner_turn(rig):
    s = rig(TURN_AND_RECORD)
    # An owner turn and no proposals: the record turn, a system turn.
    sid = _talked(s)
    s.r.session_close(sid)
    assert s.created[0].queries == ["tidy the notes", RECORD_TURN_TEXT]
    owner = [e for e in s.r.session_records.transcript(sid) if e.get("kind") == "owner"]
    assert owner[-1] == {**owner[-1], "role": "context", "text": RECORD_TURN_TEXT}
    # Proposals already queued: no record turn.
    other = _talked(s, name="proposer")
    s.r.session_propose(other, [("notes", NOTE)])
    s.r.session_close(other)
    assert s.created[1].queries == ["tidy the notes"]
    # No owner turn: no record turn (and no process at all).
    idle = s.r.session_create(name="idle", host="laptop", folder=s.folder, mode="ask").sid
    s.r.session_close(idle)
    assert len(s.created) == 2
    # Serve's word wins on a host (it holds the proposals).
    assert not session_end.needs_record_turn(Session(sid="S-9", name="n", host="box", folder="/f", mode="ask",
                                                     last_owner_turn="2026-11-07T00:00:00Z", pinned=True))


@pytest.mark.parametrize("mode,sdk", [("ask", "default"), ("auto", "auto"), ("bypass", "default")])
def test_record_turn_mode_follows_session(rig, mode, sdk):
    s = rig(TURN_AND_RECORD)
    sid = _talked(s, mode=mode)
    s.r.session_close(sid)
    client = s.created[0]
    assert client.queries[-1] == RECORD_TURN_TEXT
    assert client.query_modes[-1] == sdk           # G14: auto for an auto session, else ask; never bypass
    assert session_end.record_turn_mode(s.r.session_records.get(sid)) == ("auto" if mode == "auto" else "ask")


def test_record_turn_timeout_120s(rig):
    assert SessionsConfig().record_turn_s == 120   # the default: like the wrap-up
    s = rig({0: [init("c-1"), said("tidied"), result("c-1")]}, record_turn_s=1)   # the record turn never ends
    sid = _talked(s)
    started = time.monotonic()
    rec = s.r.session_close(sid)
    assert 0.9 <= time.monotonic() - started < 10
    assert rec.state == "closed" and s.created[0].disconnected
    notes = [e["text"] for e in s.r.session_records.transcript(sid) if e.get("kind") == "note"]
    assert "record turn: no result in 1 s" in notes


# -- the answer ------------------------------------------------------------------------

def _proposed(s, *batch) -> str:
    sid = _talked(s)
    s.r.session_propose(sid, list(batch))
    s.r.session_close(sid)
    return sid


def test_record_all_files_item_and_note(rig):
    s = rig(TURN_AND_RECORD)
    sid = _proposed(s, ("items", ITEM), ("notes", NOTE), ("status", STATUS))
    card = _card(s, sid)
    assert [ln["id"] for ln in card["lines"]] == ["items-0", "notes-0", "status-0"]
    assert card["title"] == "Session work wants to record: 1 item, 1 note, 1 status line"
    out = s.r.session_record_reply(sid, {"card": "record", "option": "record_all"})
    assert out["items"][0]["created"] is True and (out["notes"], out["status"], out["errors"]) == (1, 1, [])
    item = s.store.get(out["items"][0]["id"])
    assert (item.title, item.body, item.project, item.state) == ("Write the follow-up", "after the call", "demo",
                                                                 "open")
    assert f"filed by session {sid}" in _ledger(s.store, item.id)
    lines = _ledger(s.store, "demo")
    assert f"decided to keep the old layout (via session {sid})" in lines
    assert f"status: layout settled (via session {sid})" in lines
    rec = s.r.session_records.get(sid)
    assert _card(s, sid) is None and not any(rec.proposals.values())   # answered: taken
    with pytest.raises(LaneInvalid, match="no record card"):
        s.r.session_record_reply(sid, {"card": "record", "option": "record_all"})


def test_skip_toggle_and_record_none(rig):
    s = rig(TURN_AND_RECORD)
    sid = _proposed(s, ("items", ITEM), ("notes", NOTE))
    with pytest.raises(LaneInvalid, match="not on the card"):
        s.r.session_record_reply(sid, {"card": "record", "option": "record_all", "skip": ["items-7"]})
    with pytest.raises(LaneInvalid, match="option"):
        s.r.session_record_reply(sid, {"card": "record", "option": "maybe"})
    out = s.r.session_record_reply(sid, {"card": "record", "option": "record_all", "skip": ["items-0"]})
    assert (out["items"], out["notes"]) == ([], 1)
    assert [i for i in s.store.list_items(project="demo")] == []
    # Record none writes nothing at all.
    other = _proposed(s, ("items", ITEM), ("notes", {"ref": "demo", "text": "not this"}))
    out = s.r.session_record_reply(other, {"card": "record", "option": "record_none"})
    assert (out["items"], out["notes"], out["status"]) == ([], 0, 0)
    assert s.store.list_items(project="demo") == []
    assert not any("not this" in ln for ln in _ledger(s.store, "demo"))
    notes = [e["text"] for e in s.r.session_records.transcript(other) if e.get("kind") == "note"]
    assert notes[-1] == "record card: nothing recorded"


def test_revert_restores_from_home_base(home, store_root):
    base = home.home.head()
    (home.live / "x.md").write_bytes(b"x v2\n")
    (home.live / "new.md").write_bytes(b"made by the session\n")
    assert home.home.push("session S-1 closed").ok
    assert home.home.changed_memory_since(base) == ["memory/new.md", "memory/x.md"]
    rec = Session(sid="S-1", name="work", host="laptop", folder="/w", mode="ask", home_base=base,
                  proposals={"items": [], "notes": [], "status": []})
    rec.end_cards = [record_card(rec, home.home.changed_memory_since(base))]
    store = Store(store_root)
    out = apply_record(store, rec, {"card": "record", "option": "record_none",
                                    "revert": ["memory/x.md", "memory/new.md"]}, home.home)
    assert out["reverted"] == ["memory/x.md", "memory/new.md"] and out["errors"] == []
    assert _remote_text(home.bare, "memory/x.md") == "x v1\n"
    assert "memory/new.md" not in git(home.bare, "ls-tree", "-r", "--name-only", "main")   # new since base: gone
    assert (home.live / "x.md").read_text() == "x v1\n" and not (home.live / "new.md").exists()
    # No Claude home here: the paths come back for the host that has one.
    out = apply_record(store, rec, {"card": "record", "option": "record_none", "revert": ["memory/x.md"]}, None)
    assert (out["reverted"], out["revert"]) == ([], ["memory/x.md"])


def test_duplicate_item_returns_existing(rig):
    s = rig(TURN_AND_RECORD)
    s.store.save(Item(id="T-1", kind="task", state="open", title="Write the follow-up", project="demo"))
    sid = _proposed(s, ("items", ITEM))
    out = s.r.session_record_reply(sid, {"card": "record", "option": "record_all"})
    assert out["items"] == [{"id": "T-1", "created": False}]
    assert [i.id for i in s.store.list_items(project="demo")] == ["T-1"]
    # A line a rule refuses (no such project) is reported; the others go in.
    other = _proposed(s, ("items", {**ITEM, "title": "Elsewhere", "project": "nowhere"}), ("notes", NOTE))
    out = s.r.session_record_reply(other, {"card": "record", "option": "record_all"})
    assert out["notes"] == 1 and out["items"] == [] and out["errors"] == ["items-0: no project nowhere"]


def test_card_survives_reopen(rig):
    s = rig(TURN_AND_RECORD)
    sid = _proposed(s, ("notes", NOTE))
    card = _card(s, sid)
    rec = s.r.session_records.get(sid)
    assert rec.state == "closed" and rec.end_cards == [card]   # raised at the close; the close never withdraws it
    rec = s.r.session_reopen(sid)
    assert rec.state == "parked" and rec.end_cards == [card]   # Reopen keeps it
    out = s.r.session_record_reply(sid, {"card": "record", "option": "record_all"})
    assert out["notes"] == 1 and s.r.session_records.get(sid).end_cards == []


def test_dragon_and_system_lanes_get_no_record_card(rig):
    s = rig(TURN_AND_RECORD)
    dragon = s.r.session_create(name="Dragon", host="laptop", folder=s.folder, mode="auto", pinned=True).sid
    s.r.session_send(dragon, "hello")
    wait(lambda: s.r.session_records.get(dragon).turns == 1)
    s.r.session_propose(dragon, [("notes", NOTE)])
    rec = s.r.session_close(dragon)
    assert s.created[0].queries == ["hello"] and rec.end_cards == []   # no record turn, no card
    assert record_card(rec, ["memory/x.md"]) is None
    # A session made a task gets its card when its task's lane ends it; an item lane is never a session record,
    # so nothing else raises one (proposals on an item lane stay in its transcript, R9).
    sid = _talked(s, name="task")
    item = s.r.session_attach(sid)
    s.r.session_propose(sid, [("notes", NOTE)])
    s.store.transition(item.id, "done", by="owner", note="answered")
    s.r.stop(item.id, note="item closed")
    assert session_end.find_card(s.r.session_records.get(sid)) is not None
    assert [r.sid for r in s.r.session_records.list() if r.end_cards] == [sid]


# -- fix round 1 -----------------------------------------------------------------------

def test_answer_takes_only_the_proposals_its_card_lists(rig):
    """A proposal made after a Reopen (the old card stays open) survives the answer to the old card."""
    s = rig(TURN_AND_RECORD)
    sid = _proposed(s, ("notes", NOTE))
    s.r.session_reopen(sid)
    later = {"ref": "demo", "text": "made after the reopen"}
    s.r.session_propose(sid, [("notes", later), ("status", STATUS)])
    s.r.session_record_reply(sid, {"card": "record", "option": "record_all"})
    rec = s.r.session_records.get(sid)
    assert rec.proposals == {"items": [], "notes": [later], "status": [STATUS]}
    # A memory-only card (the host's fallback when serve was away) takes no proposal at all.
    rec.end_cards = [record_card(replace(rec, proposals={"items": [], "notes": [], "status": []}), ["memory/x.md"])]
    rec = session_end.answered(rec, rec.end_cards[0]["id"])
    assert rec.end_cards == [] and rec.proposals == {"items": [], "notes": [later], "status": [STATUS]}


def test_revert_refused_when_base_is_unknown(home, store_root):
    (home.live / "x.md").write_bytes(b"x v2\n")
    assert home.home.push("session S-1 closed").ok
    for base in ("0" * 40, ""):
        rec = Session(sid="S-1", name="work", host="laptop", folder="/w", mode="ask", home_base=base)
        rec.end_cards = [record_card(rec, ["memory/x.md"])]
        out = apply_record(Store(store_root), rec, {"card": "record", "option": "record_none",
                                                    "revert": ["memory/x.md"]}, home.home)
        assert out["reverted"] == [] and out["errors"][0].startswith("revert: ")
        assert _remote_text(home.bare, "memory/x.md") == "x v2\n"   # never deleted
