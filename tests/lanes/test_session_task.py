"""v0.13.0 Task 11 (spec G9, G13, Exercise 5): Make it a task (a free session becomes a task whose lane points
at it) and Open a session on this (an item's thread: today's Start when it has no lane, else nothing starts)."""
import os
import subprocess
import time
from types import SimpleNamespace

import pytest

from dragonos.config import Config, lanes_root
from dragonos.desk.answers import _stop_lane
from dragonos.desk.session_routes import SessionRoutesMixin
from dragonos.lanes import worktree
from dragonos.lanes.records import Lane, Prompt, Session
from dragonos.lanes.runner import LANE_ENDED_DENY_NOTE, LaneError, Runner
from dragonos.lanes.sessions import ATTACHED_CLOSE, NO_WORKTREE_NOTE
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store
from .fake import init, make_factory, result, said

OLD = "2026-01-01T00:00:00Z"


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


@pytest.fixture
def rig(store_root, tmp_path):
    """``rig(script, project=True, git_run=None, start=True)``: a runner of role laptop with a work folder; with
    ``project`` the store has project ``demo`` at that folder."""
    saved = dict(os.environ)
    made = []

    def make(script=None, *, project=True, git_run=None, start=True):
        store = Store(store_root)
        folder = tmp_path / "work"
        folder.mkdir(exist_ok=True)
        if project:
            store.save_project(Project(slug="demo", path=folder.as_posix(), name="demo"))
        cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"],
                     lanes_dir=tmp_path / "lanes")
        created: list = []
        kw = {"git_run": git_run} if git_run is not None else {}
        r = Runner(store, cfg, client_factory=make_factory(script or {}, created), **kw)
        if start:
            r.start_thread()
        made.append(r)
        return SimpleNamespace(r=r, created=created, folder=folder.as_posix(), store=store, cfg=cfg)

    yield make
    for r in made:
        r.shutdown()
    os.environ.clear()
    os.environ.update(saved)


def _talked(s, *, name="exercise", mode="auto", text="write hello.txt with one line, then show it") -> str:
    """A free session that ran one turn (its claude session id is c-1); its sid."""
    sid = s.r.session_create(name=name, host="laptop", folder=s.folder, mode=mode).sid
    s.r.session_send(sid, text)
    wait(lambda: s.r.session_records.get(sid).state == "idle" and s.r.session_records.get(sid).turns == 1)
    return sid


def _notes(entries) -> list[str]:
    return [e["text"] for e in entries if e.get("kind") == "note"]


def _ledger(store, item_id) -> list[str]:
    return [ln.rsplit(" · ", 1)[-1] for ln in store.ledger_for(item_id)]


ONE_TURN = {0: [init("c-1"), said("Wrote it.\nDone: hello.txt has one line"), result("c-1")],
            1: [result("c-1")]}


def test_make_it_a_task_fields(rig):
    s = rig(ONE_TURN)
    sid = _talked(s)
    item = s.r.session_attach(sid)
    # Exercise 5: a new item, in-progress, extra.session == sid, filed in the session's project.
    got = s.store.get(item.id)
    assert (got.kind, got.state, got.title, got.project) == ("task", "in-progress", "exercise", "demo")
    assert got.extra["session"] == sid and got.extra["lane_mode"] == "auto"
    assert got.body == "write hello.txt with one line, then show it\n\nDone: hello.txt has one line"
    assert "made a task from session " + sid in _ledger(s.store, item.id)
    # The lane view shows the session's claude_session_id; the lane points at the session, in its folder.
    lane = s.r.view(item.id)["lane"]
    assert lane["session_id"] == "c-1" and lane["session"] == sid
    assert (lane["host"], lane["cwd"], lane["mode"], lane["state"]) == ("laptop", s.folder, "auto", "idle")
    # The session gets the item; its mode and folder stay; no worktree, no branch.
    rec = s.r.session_records.get(sid)
    assert (rec.item_id, rec.mode, rec.folder) == (item.id, "auto", s.folder)
    assert not worktree.lane_path(lanes_root(s.cfg), "demo", item.id).exists()
    # The sessions list row carries the task badge.
    # Task 13 (G2): the row asks whether the laptop is away; here it is polling.
    row = SessionRoutesMixin._session_row(SimpleNamespace(session_records=s.r.session_records,
                                                         _laptop_away=lambda rec: False), rec)
    assert row["item_id"] == item.id
    # Make it a task twice: the same item.
    assert s.r.session_attach(sid).id == item.id
    # An owner turn of the attached session runs in the session's mode, on the same client.
    s.r.session_send(sid, "and one more")
    wait(lambda: s.r.session_records.get(sid).turns == 2)
    assert len(s.created) == 1 and s.created[0].query_modes == ["auto", "auto"]


def test_bypass_session_task_records_ask(rig):
    s = rig(ONE_TURN)
    sid = _talked(s, mode="bypass")
    item = s.r.session_attach(sid)
    assert s.store.get(item.id).extra["lane_mode"] == "ask"   # G14: nothing unattended runs in bypass
    assert s.r.lanes.get(item.id).mode == "ask"
    assert s.r.session_records.get(sid).mode == "bypass"     # the session keeps its mode for owner turns
    s.r.session_send(sid, "go on")
    wait(lambda: s.r.session_records.get(sid).turns == 2)
    assert s.created[0].query_modes == ["bypassPermissions", "bypassPermissions"]


def test_attach_inbox_when_no_project(rig):
    s = rig(ONE_TURN, project=False)
    sid = _talked(s, name="loose")
    item = s.r.session_attach(sid)
    assert s.store.get(item.id).project == "inbox"
    # Dragon is never a task; a closed session is reopened first.
    dragon = s.r.session_create(name="Dragon", host="laptop", folder=s.folder, mode="auto", pinned=True)
    with pytest.raises(LaneError, match="Dragon is not a task"):
        s.r.session_attach(dragon.sid)
    other = s.r.session_create(name="other", host="laptop", folder=s.folder, mode="ask")
    s.r.session_close(other.sid)
    with pytest.raises(LaneError, match="reopen"):
        s.r.session_attach(other.sid)


def test_stop_session_lane_no_git(rig, tmp_path):
    calls = []

    def spy(args, cwd, timeout=None):
        calls.append(args)
        raise AssertionError(f"git called: {args}")

    s = rig(ONE_TURN, git_run=spy)
    # The folder is a git checkout with work in it, but not a lane worktree: the stop leaves it alone.
    subprocess.run(["git", "init", "-q", s.folder], check=True)
    with open(os.path.join(s.folder, "hello.txt"), "w", encoding="utf-8") as f:
        f.write("hello\n")
    sid = _talked(s)
    item = s.r.session_attach(sid)
    lane = s.r.stop(item.id, note="owner")
    assert lane.state == "stopped" and calls == []
    assert subprocess.run(["git", "-C", s.folder, "status", "--porcelain"], capture_output=True, text=True,
                          check=True).stdout.strip() == "?? hello.txt"   # no WIP commit
    assert NO_WORKTREE_NOTE == "no lane worktree: nothing pushed"
    assert NO_WORKTREE_NOTE in _notes(s.r.lanes.transcript(item.id))
    extra = s.store.get(item.id).extra
    assert extra["handoff"]["next"] == NO_WORKTREE_NOTE and extra["handoff"]["branch"] == ""
    assert "unpushed" not in extra
    assert "lane stopped: owner" in _ledger(s.store, item.id)
    rec = s.r.session_records.get(sid)
    assert rec.state == "parked" and s.created[0].disconnected
    assert s.store.get(item.id).state == "in-progress"   # a stop never moves the item back


def test_item_done_closes_session(rig):
    s = rig(ONE_TURN)
    sid = _talked(s)
    item = s.r.session_attach(sid)
    s.store.transition(item.id, "done", by="owner", note="answered")
    reply: dict = {}
    _stop_lane(s.r, item.id, reply)   # the answer path: an answer stops the item's lane
    assert reply["lane_stopped"] is True
    rec = s.r.session_records.get(sid)
    assert rec.state == "closed" and rec.closed
    entries = s.r.session_records.transcript(sid)
    assert _notes(entries)[-1] == f"task {item.id}: done"   # the item's state on the session's last row
    assert s.r.lanes.get(item.id).state == "stopped"
    assert "lane stopped: item closed" in _ledger(s.store, item.id)
    # A closed session's item is not stopped again.
    again: dict = {}
    _stop_lane(s.r, item.id, again)
    assert again["lane_stopped"] is False


def test_close_refused_when_attached(rig):
    s = rig(ONE_TURN)
    sid = _talked(s)
    s.r.session_attach(sid)
    assert ATTACHED_CLOSE == "stop the lane or move the item"
    with pytest.raises(LaneError, match=ATTACHED_CLOSE):
        s.r.session_close(sid)
    assert s.r.session_records.get(sid).state == "idle"


def _item(store, item_id="X-1", **kw) -> Item:
    item = Item(id=item_id, kind="task", state=kw.pop("state", "open"), title="Fix the thing", project="demo",
                **kw)
    store.save(item)
    return item


def test_open_on_item_without_lane_starts(rig):
    s = rig({0: [init("l-1"), result("l-1")], 1: [result("l-1")]})
    _item(s.store)
    out = s.r.session_open_on_item("X-1", "and check the logs first")
    assert out == {"item_id": "X-1", "started": True}
    wait(lambda: len(s.created) == 1 and len(s.created[0].queries) == 2)
    first, second = s.created[0].queries
    assert "Fix the thing" in first                       # today's Start: the item prompt is the first turn
    assert second == "and check the logs first"           # then the owner's line, after the prompt
    assert s.r.lanes.get("X-1").session == ""
    assert s.store.get("X-1").state == "in-progress"
    with pytest.raises(LaneError):
        s.r.session_open_on_item("NOPE-1")


def test_open_on_item_with_parked_lane_starts_nothing(rig):
    s = rig(ONE_TURN)
    _item(s.store, state="in-progress")
    s.r.lanes.save(Lane(item_id="X-1", host="laptop", cwd=s.folder, session_id="old", state="stopped",
                        last_activity=OLD))
    assert s.r.session_open_on_item("X-1", "hello") == {"item_id": "X-1", "started": False}
    # A task made from a session: its thread is the session's; nothing starts until the owner types.
    sid = _talked(s)
    item = s.r.session_attach(sid)
    s.r.stop(item.id, note="owner")
    n = len(s.created)
    assert s.r.session_open_on_item(item.id, "hello") == {"sid": sid, "started": False}
    assert len(s.created) == n and s.r.session_records.get(sid).state == "parked"
    # A typed message resumes it as send does: the lane is live again.
    s.r.session_send(sid, "carry on")
    wait(lambda: s.r.lanes.get(item.id).state == "idle")
    assert "lane resumed" in _ledger(s.store, item.id)


def test_attach_parked_session_keeps_its_card(rig):
    """Fix round 1 (review Important 1): Make it a task on a parked session holding a permission card ends
    nothing: the dead-prompt sweep keeps the card (its stop line is ``lane stopped: session parked``)."""
    s = rig()
    s.r.session_records.save(Session(sid="S-1", name="t", host="laptop", folder=s.folder, mode="ask",
                                     state="parked", claude_session_id="c-1", last_activity=OLD,
                                     pending=Prompt(id="p-1", kind="permission", created=OLD, tool="Bash",
                                                    input={"command": "rm -rf x"})))
    item = s.r.session_attach("S-1")
    assert s.r.lanes.get(item.id).state == "stopped"
    assert _ledger(s.store, item.id)[-1] == "lane stopped: session parked"
    assert s.r._deny_dead_prompts() == []
    rec = s.r.session_records.get("S-1")
    assert rec.pending is not None and rec.pending.id == "p-1"


def test_open_on_item_slow_start_still_sends_the_first_line(rig, monkeypatch):
    """Fix round 1 (review Minor 1): a start that outlives the call (LaneStartSlow) still gets the owner's
    first line once it is done, and the answer says started."""
    from dragonos.lanes.runner import LaneStartSlow
    s = rig({0: [init("l-1"), result("l-1")], 1: [result("l-1")]})
    _item(s.store)

    def slow_start(item_id):
        raise LaneStartSlow("lane start still running", s.r._submit(s.r._start(item_id)))

    monkeypatch.setattr(s.r, "start", slow_start)
    assert s.r.session_open_on_item("X-1", "first, the logs") == {"item_id": "X-1", "started": True}
    wait(lambda: len(s.created) == 1 and s.created[0].queries[1:] == ["first, the logs"])


def test_dead_prompt_sweep_on_session_lane_after_host_restart(rig):
    """G13: a host restart denies a session-backed lane's permission card (the unattended stance) through the
    lanes' own dead-prompt sweep; a free session's card stays open."""
    s = rig(start=False)
    store = s.store
    _item(store, item_id="SES-1", state="in-progress", extra={"session": "S-1", "lane_mode": "ask"})

    def card(pid):
        return Prompt(id=pid, kind="permission", created=OLD, tool="Bash", input={"command": "rm -rf x"})

    s.r.session_records.save(Session(sid="S-1", name="t", host="laptop", folder=s.folder, mode="ask",
                                     state="asks", item_id="SES-1", claude_session_id="c-1", pending=card("p-1"),
                                     last_activity=OLD))
    s.r.session_records.save(Session(sid="S-2", name="free", host="laptop", folder=s.folder, mode="ask",
                                     state="asks", claude_session_id="c-2", pending=card("p-2"),
                                     last_activity=OLD))
    s.r.lanes.save(Lane(item_id="SES-1", host="laptop", cwd=s.folder, session_id="c-1", state="idle",
                        last_activity=OLD, session="S-1"))
    s.r.start_thread()   # the host restarted: stale lanes, rested sessions, then the dead-prompt sweep
    attached, free = s.r.session_records.get("S-1"), s.r.session_records.get("S-2")
    assert attached.pending is None and attached.state == "parked"
    assert LANE_ENDED_DENY_NOTE in _notes(s.r.session_records.transcript("S-1"))
    assert s.r.lanes.get("SES-1").state == "stopped"
    assert _ledger(store, "SES-1")[-2:] == ["lane stale on start", "lane permission denied: lane ended"]
    assert free.pending is not None and free.pending.id == "p-2" and free.state == "parked"
    # The sweep itself (every tick): a session-backed lane's card stays while an owner stop decided the stop.
    s.r.session_records.save(Session(sid="S-3", name="t3", host="laptop", folder=s.folder, mode="ask",
                                     state="parked", item_id="SES-3", claude_session_id="c-3",
                                     pending=card("p-3"), last_activity=OLD))
    _item(store, item_id="SES-3", state="in-progress", extra={"session": "S-3"})
    s.r.lanes.save(Lane(item_id="SES-3", host="laptop", cwd=s.folder, session_id="c-3", state="stopped",
                        last_activity=OLD, session="S-3"))
    store.ledger("SES-3", by="dragonos", note="lane stopped: owner")
    assert "SES-3" not in s.r._deny_dead_prompts()
    assert s.r.session_records.get("S-3").pending is not None
