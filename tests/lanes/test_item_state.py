"""v0.12.1 Task 1: a lane start moves its item to ``in-progress``.

Only ``open`` and ``blocked`` move (R2); the move happens when the lane runs, never on a request or a
failed start (R3); a stop never moves the item back (R4)."""
import time
from dataclasses import asdict
from pathlib import Path

import pytest

from dragonos.config import Config
from dragonos.lanes.records import Lane, LaneStore
from dragonos.lanes.runner import LaneError, Runner
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store
from .fake import FakeClient, init, make_factory, result, said

Q = {"questions": [{"question": "Merge now?", "header": "Merge", "multiSelect": False,
                    "options": [{"label": "Yes (Recommended)", "description": "go"},
                                {"label": "No", "description": "wait"}]}]}


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def _store(store_root: Path, proj: Path, ids=("X-1", "X-2")) -> Store:
    store = Store(store_root)
    store.save_project(Project(slug="p", path=proj.as_posix(), name="P"))
    for item_id in ids:
        store.save(Item(id=item_id, kind="task", state="open", title=f"Do {item_id}",
                        project="p"))
    return store


def _cfg(store) -> Config:
    return Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"],
                  max_lanes=2, daily_starts=10, lanes_dir=store.root.parent / "lanes")


@pytest.fixture
def script():
    return {0: [init("sess-1"), said("Hello"), result("sess-1")]}


@pytest.fixture
def created():
    return []


@pytest.fixture
def proj(tmp_path):
    path = tmp_path / "proj"
    path.mkdir()
    return path


@pytest.fixture
def runner(store_root, proj, script, created):
    store = _store(store_root, proj)
    r = Runner(store, _cfg(store), client_factory=make_factory(script, created))
    r.start_thread()
    yield r
    r.shutdown()


def _state(runner, item_id="X-1"):
    lane = runner.lanes.get(item_id)
    return lane.state if lane else None


def _moves(runner, item_id="X-1") -> list[str]:
    """The item's ledger lines that moved it to in-progress (plain ledger lines are state→same state)."""
    return [ln for ln in runner.store.ledger_for(item_id)
            if "→in-progress" in ln and "in-progress→in-progress" not in ln]


def _set(runner, state, item_id="X-1"):
    if runner.store.get(item_id).state != state:
        runner.store.transition(item_id, state, by="owner", note="test setup")


def test_start_moves_open_to_in_progress(runner):
    runner.start("X-1")
    wait(lambda: _state(runner) == "idle")
    assert runner.store.get("X-1").state == "in-progress"
    lines = [ln for ln in runner.store.ledger_for("X-1") if "lane start" in ln
             and "lane started" not in ln]
    assert len(lines) == 1 and "open→in-progress" in lines[0] and "by: dragonos" in lines[0]
    assert lines[0].endswith("lane start")


@pytest.mark.parametrize("before,after", [
    ("open", "in-progress"), ("blocked", "in-progress"), ("needs-owner", "needs-owner"),
    ("in-progress", "in-progress"), ("done", "done"), ("dropped", "dropped"),
])
def test_start_state_table(runner, before, after):
    _set(runner, before)
    moves_before = len(_moves(runner))
    runner.start("X-1")
    wait(lambda: _state(runner) == "idle")
    assert runner.store.get("X-1").state == after
    assert len(_moves(runner)) == moves_before + (1 if before in ("open", "blocked") else 0)


def test_failed_connect_leaves_item_open(store_root, proj, created):
    store = _store(store_root, proj)
    r = Runner(store, _cfg(store), client_factory=make_factory({}, created, fail_connects=1))
    r.start_thread()
    try:
        with pytest.raises(LaneError):
            r.start("X-1")
        assert store.get("X-1").state == "open" and _moves(r) == []
    finally:
        r.shutdown()


class _QueryFails(FakeClient):
    async def query(self, text: str):
        raise RuntimeError("query refused")


def test_failed_first_query_leaves_item_open(store_root, proj, created):
    store = _store(store_root, proj)
    r = Runner(store, _cfg(store), client_factory=make_factory({}, created, client_cls=_QueryFails))
    r.start_thread()
    try:
        with pytest.raises(LaneError):
            r.start("X-1")
        assert store.get("X-1").state == "open" and _moves(r) == []
    finally:
        r.shutdown()


def test_resume_moves(runner, created, proj):
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd=proj.as_posix(), session_id="sess-0",
                           state="stopped"))
    assert runner.store.get("X-1").state == "open"
    runner.start("X-1")
    wait(lambda: _state(runner) == "idle")
    assert created[0].options.get("resume") == "sess-0"
    assert runner.store.get("X-1").state == "in-progress"
    assert len(_moves(runner)) == 1


@pytest.mark.parametrize("script", [{0: [init("sess-1"), ("ask", Q), said("Thanks"),
                                         result("sess-1")]}])
def test_reply_to_stopped_lane_moves(runner, created):
    runner.start("X-1")
    wait(lambda: runner.lanes.get("X-1") is not None and runner.lanes.get("X-1").pending is not None
         and runner.lanes.get("X-1").session_id == "sess-1")
    prompt = runner.lanes.get("X-1").pending
    runner.stop("X-1", note="owner")
    _set(runner, "open")   # the owner moved it back while the lane was stopped
    runner.reply("X-1", prompt.id, answers={"Merge now?": "Yes (Recommended)"})
    assert len(created) == 2 and created[1].options["resume"] == "sess-1"
    assert runner.store.get("X-1").state == "in-progress"


def _box(runner):
    """The runner as the box: host vps, the laptop a remote lane host."""
    runner.cfg.host_role, runner.cfg.lane_hosts = "vps", ["vps"]
    runner.cfg.remote_lane_hosts = ["laptop"]
    return runner


def test_handoff_start_moves(runner, created, proj):
    _box(runner)
    project = runner.store.get_project("p")
    project.host, project.paths = "laptop", {"vps": proj.as_posix(), "laptop": "C:/laptop/p"}
    runner.store.save_project(project)
    out = runner.handoff("X-1", to="vps")
    assert out["placed"] == "vps"
    wait(lambda: _state(runner) == "idle")
    assert runner.lanes.get("X-1").host == "vps"
    assert runner.store.get("X-1").state == "in-progress"


def test_mirror_running_moves_with_role(runner):
    _box(runner)
    project = runner.store.get_project("p")
    project.host = "laptop"
    runner.store.save_project(project)
    record = asdict(Lane(item_id="X-1", host="laptop", cwd="C:/p", session_id="s-l",
                         state="requested"))
    runner.mirror_lane("laptop", record)
    assert runner.store.get("X-1").state == "open" and _moves(runner) == []
    runner.mirror_lane("laptop", {**record, "state": "running"})
    assert runner.store.get("X-1").state == "in-progress"
    moves = _moves(runner)
    assert len(moves) == 1 and moves[0].endswith("lane start (laptop)")
    runner.mirror_lane("laptop", {**record, "state": "running", "turns": 2})
    runner.mirror_lane("laptop", {**record, "state": "idle", "turns": 2})
    assert len(_moves(runner)) == 1


class _NoTransition:
    """A store without ``transition`` (the laptop's HostStore shape): everything else delegated."""

    def __init__(self, store):
        self._store = store

    def __getattr__(self, name):
        if name == "transition":
            raise AttributeError(name)
        return getattr(self._store, name)


def test_host_store_runner_never_transitions(store_root, proj, created, script):
    store = _store(store_root, proj)
    stub = _NoTransition(store)
    assert getattr(stub, "transition", None) is None
    r = Runner(stub, _cfg(store), lanes=LaneStore(store),
               client_factory=make_factory(script, created))
    r.start_thread()
    try:
        r.start("X-1")
        wait(lambda: _state(r) == "idle")
        assert store.get("X-1").state == "open"
    finally:
        r.shutdown()


@pytest.mark.parametrize("note", ["owner", "idle", "handoff", "shutdown"])
def test_stop_keeps_in_progress(runner, note):
    runner.start("X-1")
    wait(lambda: _state(runner) == "idle")
    runner.stop("X-1", note=note)
    assert _state(runner) == "stopped"
    assert runner.store.get("X-1").state == "in-progress"


def test_draft_start_one_transition(runner):
    from dragonos.desk.answers import answer_item
    from dragonos.voice import drafts
    draft = drafts.new_draft(runner.store, "p", "Fix the thing")
    reply = answer_item(runner.store, runner, draft.id, drafts.START.id, "", "desk")
    assert reply["lane_started"] is True
    wait(lambda: _state(runner, draft.id) == "idle")
    assert runner.store.get(draft.id).state == "in-progress"
    assert len(_moves(runner, draft.id)) == 1


def test_rubric_item_closes_without_hand_move(runner):
    from dragonos.orchestrator.tools import Changes, build_handlers
    from surfaces import OWNER
    rubric = [{"id": "r1", "text": "tests pass", "met": True, "evidence": "pytest 12 passed"},
              {"id": "r2", "text": "docs updated", "met": True, "evidence": "README.md:10"}]
    runner.store.save(Item(id="X-2", kind="task", state="open", title="Do X-2", project="p",
                           extra={"rubric": rubric}))
    runner.start("X-2")
    wait(lambda: _state(runner, "X-2") == "idle")
    assert runner.store.get("X-2").state == "in-progress"
    cfg = Config(store=runner.store.root, surface=OWNER)
    tools = build_handlers(runner.store, LaneStore(runner.store), cfg, Changes())
    import asyncio
    import json
    out = asyncio.run(tools["transition"]({"id": "X-2", "to": "done", "note": "rubric met"}))
    text = out["content"][0]["text"]
    assert not text.startswith("error:"), text
    assert json.loads(text)["state"] == "done"
    assert runner.store.get("X-2").state == "done"
