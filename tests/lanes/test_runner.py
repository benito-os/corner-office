import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import pytest

from dragonos.config import Config
from dragonos.lanes.records import Lane, LaneStore
from dragonos.lanes.runner import LaneBudget, LaneError, LaneOffline, Runner
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store
from .fake import FakeClient, init, make_factory, result, said


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def _store(store_root: Path, proj: Path, ids=("X-1",)) -> Store:
    store = Store(store_root)
    store.save_project(Project(slug="p", path=proj.as_posix(), name="P"))
    for item_id in ids:
        store.save(Item(id=item_id, kind="task", state="open", title=f"Do {item_id}",
                        project="p"))
    return store


def _cfg(store: Store) -> Config:
    # Lane worktrees beside the store: <tmp_path>/lanes/<slug>/<item-id> for the usual store_root.
    return Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"],
                  max_lanes=2, daily_starts=3, lanes_dir=store.root.parent / "lanes")


def _wt(runner, item_id="X-1", slug="p") -> Path:
    """The lane's worktree path (``<lanes_dir>/<slug>/<item-id>``)."""
    return runner.cfg.lanes_dir / slug / item_id


@pytest.fixture
def script():
    return {0: [init("sess-1"), said("Hello"), result("sess-1")]}


@pytest.fixture
def created():
    return []


@pytest.fixture
def runner(store_root, tmp_path, script, created):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj, ids=("X-1", "X-2", "X-3"))
    r = Runner(store, _cfg(store), client_factory=make_factory(script, created))
    r.start_thread()
    yield r
    r.shutdown()


def _state(runner, item_id):
    lane = runner.lanes.get(item_id)
    return lane.state if lane else None


def test_start_sends_item_context_and_records_session(runner, created):
    lane = runner.start("X-1")
    assert lane.state in ("running", "idle") and lane.host == "laptop"
    wait(lambda: _state(runner, "X-1") == "idle")
    assert created[0].options["cwd"].endswith("proj")
    assert created[0].queries[0].startswith("You are the lane for DragonOS item X-1")
    assert "resume" not in created[0].options and created[0].options["session_id"]
    transcript = runner.lanes.transcript("X-1")
    kinds = [e["kind"] for e in transcript]
    assert kinds == ["note", "owner", "system", "text", "result"]   # note: no git (plain dir)
    assert transcript[1]["role"] == "context" and transcript[1]["text"] == created[0].queries[0]
    final = runner.lanes.get("X-1")
    assert final.session_id == "sess-1" and final.turns == 1
    assert runner.live_ids() == ["X-1"]
    assert any("lane started" in ln for ln in runner.store.ledger_tail(5))
    assert runner.store.get("X-1").state == "in-progress"   # v0.12.1: a lane start moves the item


def test_cwd_from_paths_of_this_host(runner, created, tmp_path):
    here = tmp_path / "laptop-checkout"
    here.mkdir()
    runner.store.save_project(Project(slug="p", path=(tmp_path / "gone").as_posix(), name="P",
                                      paths={"laptop": here.as_posix()}))
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert created[0].options["cwd"] == here.as_posix()
    runner.store.save_project(Project(slug="p", path=here.as_posix(), name="P",
                                      paths={"vps": here.as_posix()}))
    with pytest.raises(LaneError, match="project has no path on laptop"):
        runner.start("X-2")


def test_factory_options_carry_item_id(runner, created):
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner.stop("X-1")
    runner.send("X-1", "more")
    assert [c.options["item_id"] for c in created] == ["X-1", "X-1"]


def test_sdk_factory_sets_lane_env(tmp_path):
    from dragonos.lanes.runner import _sdk_factory
    client = _sdk_factory({"item_id": "X-1", "cwd": tmp_path.as_posix(), "session_id": "s",
                           "cli_path": None}, None)
    assert client.options.env == {"DRAGONOS_LANE": "X-1"}
    assert client.options.system_prompt == {"type": "preset", "preset": "claude_code"}


def test_send_resumes_stopped_lane_by_session_id(runner, created):
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner.stop("X-1")
    assert _state(runner, "X-1") == "stopped" and runner.live_ids() == []
    entry = runner.send("X-1", "more")
    assert entry["kind"] == "owner" and entry["text"] == "more"
    assert created[1].options["resume"] == "sess-1"
    assert "session_id" not in created[1].options
    assert created[1].queries == ["more"]
    wait(lambda: _state(runner, "X-1") == "idle")
    assert runner.lanes.get("X-1").turns == 2
    assert runner.lanes.starts_today("laptop") == 2


def test_offline_project_queues_message(runner, created):
    runner.cfg.lane_hosts = ["laptop"]  # project p has host "vps"
    assert runner.is_offline("X-1") is True
    entry = runner.send("X-1", "hello")
    assert entry["kind"] == "delivery" and entry["text"] == "hello"
    assert created == []
    view = runner.view("X-1")
    assert view["offline"] is True and view["lane"] is None
    assert [e["kind"] for e in view["transcript"]] == ["delivery"]
    with pytest.raises(LaneOffline, match="^lane offline, answer queued$"):
        runner.start("X-1")


def test_lane_started_on_other_host_is_offline(runner, created, tmp_path):
    runner.lanes.save(Lane(item_id="X-1", host="vps", cwd=(tmp_path / "proj").as_posix(),
                           session_id="s-vps", state="idle"))
    assert runner.is_offline("X-1") is True
    with pytest.raises(LaneOffline):
        runner.start("X-1")
    assert created == []


def _own_checkouts(runner, tmp_path, ids):
    """Give each item its own project and checkout (one live lane per checkout)."""
    for item_id in ids:
        d = tmp_path / f"proj-{item_id}"
        d.mkdir()
        slug = f"p-{item_id.lower()}"
        runner.store.save_project(Project(slug=slug, path=d.as_posix(), name=slug))
        item = runner.store.get(item_id)
        item.project = slug
        runner.store.save(item)


def test_budget_max_lanes_and_daily_ceiling(runner, created, tmp_path):
    _own_checkouts(runner, tmp_path, ("X-2", "X-3"))
    runner.start("X-1")
    runner.start("X-2")
    with pytest.raises(LaneBudget, match="2 lanes live on laptop; stop one first"):
        runner.start("X-3")
    assert runner.budget() == {"host": "laptop", "live": 2, "max": 2, "today": 2, "ceiling": 3,
                               "orchestrator": "off", "ticks_today": 0, "tick_ceiling": 48}
    runner.stop("X-1")
    runner.stop("X-2")
    runner.start("X-3")
    assert runner.lanes.starts_today("laptop") == 3
    runner.stop("X-3")
    with pytest.raises(LaneBudget, match=r"daily start ceiling reached \(3\)"):
        runner.start("X-1")
    assert len(created) == 3


def test_start_thread_marks_stale_lanes_stopped(store_root, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj, ids=("X-1", "X-2"))
    lanes = LaneStore(store)
    lanes.save(Lane(item_id="X-1", host="laptop", cwd=proj.as_posix(), state="running"))
    lanes.save(Lane(item_id="X-2", host="vps", cwd=proj.as_posix(), state="running"))
    r = Runner(store, _cfg(store), client_factory=make_factory({}, []))
    r.start_thread()
    try:
        assert lanes.get("X-1").state == "stopped"
        assert lanes.get("X-2").state == "running"  # another host's lane is not ours to touch
        assert any("X-1" in ln and "lane stale on start" in ln for ln in store.ledger_tail(5))
    finally:
        r.shutdown()
    assert not r.thread.is_alive()


def test_start_thread_skips_corrupt_lane_and_marks_good_one_stale(store_root, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj, ids=("X-1", "X-2"))
    lanes = LaneStore(store)
    lanes.save(Lane(item_id="X-1", host="laptop", cwd=proj.as_posix(), state="running"))
    (lanes.dir("X-2")).mkdir(parents=True, exist_ok=True)
    (lanes.dir("X-2") / "lane.yml").write_text(": not yaml [", encoding="utf-8")
    r = Runner(store, _cfg(store), client_factory=make_factory({}, []))
    r.start_thread()
    try:
        assert lanes.get("X-1").state == "stopped"
    finally:
        r.shutdown()


def test_start_missing_project_dir_is_lane_error(runner, tmp_path, created):
    runner.store.save_project(Project(slug="p", path=(tmp_path / "gone").as_posix(), name="P"))
    with pytest.raises(LaneError, match="project directory not found"):
        runner.start("X-1")
    assert created == [] and runner.lanes.get("X-1") is None


def test_start_item_without_project_or_unknown_project(runner):
    item = runner.store.get("X-1")
    item.project = None
    runner.store.save(item)
    with pytest.raises(LaneError, match="^item has no project$"):
        runner.start("X-1")
    item.project = "nope"
    runner.store.save(item)
    with pytest.raises(LaneError, match="^project not found: nope$"):
        runner.start("X-1")


def test_stop_disconnects_and_ledgers(runner, created):
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    lane = runner.stop("X-1", note="owner")
    assert created[0].disconnected
    assert lane.state == "stopped" and _state(runner, "X-1") == "stopped"
    assert runner.live_ids() == []
    assert any("lane stopped: owner" in ln for ln in runner.store.ledger_tail(5))


@pytest.mark.parametrize("script", [{0: [init("sess-1"), RuntimeError("boom")]}])
def test_client_error_stops_lane_with_note(runner, created):
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "stopped")
    assert runner.live_ids() == []
    assert created[0].disconnected
    notes = [e for e in runner.lanes.transcript("X-1") if e["kind"] == "note"]
    assert notes and notes[-1]["text"] == "lane error: boom"


def test_lane_ledger_lines_do_not_rewrite_the_item(runner):
    # v0.12.1: a start moves an open item (a rewrite by design); from in-progress the start has no move,
    # so every lane line here is a ledger line only.
    runner.store.transition("X-1", "in-progress", by="owner", note="test setup")
    before = (runner.store.items_dir / "X-1.md").read_bytes()
    original = asdict(runner.store.get("X-1"))
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert (runner.store.items_dir / "X-1.md").read_bytes() == before
    runner.stop("X-1", note="owner")
    after = asdict(runner.store.get("X-1"))
    after["extra"].pop("handoff")   # the stop's handoff note (Plan 5e) is the only change
    assert after == original
    tail = runner.store.ledger_tail(5)
    assert any("X-1 · in-progress→in-progress · by: dragonos · lane started" in ln for ln in tail)


def test_ledger_failure_becomes_a_note_not_an_error(runner, monkeypatch):
    def boom(*a, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(runner.store, "ledger", boom)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert runner.live_ids() == ["X-1"]
    notes = [e["text"] for e in runner.lanes.transcript("X-1") if e["kind"] == "note"]
    assert notes == ["no git: branch discipline skipped", "ledger write failed: disk full"]


def test_connect_failure_leaves_next_start_fresh(runner, created, script):
    runner.client_factory = make_factory(script, created, fail_connects=1)
    with pytest.raises(LaneError, match="lane failed to start: connect refused"):
        runner.start("X-1")
    lane = runner.lanes.get("X-1")
    assert lane.state == "stopped" and lane.session_id is None
    assert runner.live_ids() == [] and runner.lanes.starts_today("laptop") == 1
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert "resume" not in created[1].options and created[1].options["session_id"]
    assert created[1].queries[0].startswith("You are the lane for DragonOS item X-1")


def test_stop_during_connect_does_not_leave_a_ghost(runner, created, script):
    gate = threading.Event()
    runner.client_factory = make_factory(script, created, gate=gate)
    with ThreadPoolExecutor(1) as pool:
        starting = pool.submit(runner.start, "X-1")
        wait(lambda: runner.live_ids() == ["X-1"])
        stopped = runner.stop("X-1", note="owner")
        assert stopped.state == "stopped" and runner.live_ids() == []
        gate.set()
        with pytest.raises(LaneError, match="lane stopped while starting"):
            starting.result(timeout=5)
    lane = runner.lanes.get("X-1")
    assert lane.state == "stopped" and lane.session_id is None
    assert created[0].disconnected and created[0].queries == []
    assert not any("lane started" in ln for ln in runner.store.ledger_tail(10))
    assert runner.live_ids() == []


def test_send_during_start_waits_for_connect(runner, created, script):
    gate = threading.Event()
    runner.client_factory = make_factory(script, created, gate=gate)
    with ThreadPoolExecutor(2) as pool:
        starting = pool.submit(runner.start, "X-1")
        wait(lambda: runner.live_ids() == ["X-1"])
        sending = pool.submit(runner.send, "X-1", "hi")
        time.sleep(0.05)
        assert not sending.done()
        gate.set()
        starting.result(timeout=5)
        assert sending.result(timeout=5)["text"] == "hi"
    assert len(created) == 1
    assert created[0].queries[0].startswith("You are the lane for DragonOS item X-1")
    assert created[0].queries[1:] == ["hi"]


def test_shutdown_stops_live_lanes_and_joins(store_root, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj)
    created = []
    r = Runner(store, _cfg(store), client_factory=make_factory({}, created))
    r.start_thread()
    r.start("X-1")
    r.shutdown()
    assert not r.thread.is_alive() and r.loop.is_closed()
    assert created[0].disconnected
    assert LaneStore(store).get("X-1").state == "stopped"


# --- Plan 4c Task 4: Prompt.exact -------------------------------------------------------------------------
def _long_write():
    from dragonos.lanes.transcript import MAX_TEXT
    return {"file_path": "notes.txt", "content": "x" * (MAX_TEXT + 1)}


@pytest.mark.parametrize("script,exact", [
    ({0: [init("sess-1"), ("permission", "Bash", {"command": "touch smoke.txt"}), said("ok"),
          result("sess-1")]}, True),
    ({0: [init("sess-1"), ("permission", "Write", _long_write()), said("ok"), result("sess-1")]}, False),
])
def test_permission_prompt_records_exact(runner, created, script, exact):
    """The lane shows a display copy of the tool input (strings cut at MAX_TEXT): exact only when that
    copy is the whole input, so the TV never allows a call the owner could not read in full."""
    runner.start("X-1")
    wait(lambda: runner.lanes.get("X-1") is not None and runner.lanes.get("X-1").pending is not None)
    prompt = runner.lanes.get("X-1").pending
    assert prompt.kind == "permission" and prompt.exact is exact
    runner.reply("X-1", prompt.id, decision="deny")


def test_prompt_exact_defaults_false_on_old_lane_files(store_root, tmp_path):
    from dragonos.lanes.records import Prompt
    store = _store(store_root, tmp_path)
    lanes = LaneStore(store)
    lanes.save(Lane(item_id="X-1", host="laptop", cwd=tmp_path.as_posix(),
                    pending=Prompt(id="p", kind="permission", created="t", tool="Bash",
                                   input={"command": "ls"})))
    path = lanes.dir("X-1") / "lane.yml"
    path.write_text(path.read_text(encoding="utf-8").replace("  exact: false\n", ""), encoding="utf-8")
    assert "exact:" not in path.read_text(encoding="utf-8")
    assert lanes.get("X-1").pending.exact is False


def test_laptop_item_has_no_lane(runner):
    """Plan 4c Task 4: a laptop question is answered, never worked: no runner entry starts its lane."""
    runner.store.save(Item(id="lq_1", kind="ask", state="needs-owner", title="repo: allow Bash?",
                           source="laptop", project="p"))
    with pytest.raises(LaneError, match="laptop questions have no lane"):
        runner.start("lq_1")
    assert runner.lanes.get("lq_1") is None


# --- Plan 5 Task 5: remote lane hosts (the box side) ------------------------------------------------------
def _box(runner):
    """The runner as the box: host vps, the laptop a remote lane host, project p on the laptop."""
    runner.cfg.host_role, runner.cfg.lane_hosts = "vps", ["vps"]
    runner.cfg.remote_lane_hosts = ["laptop"]
    project = runner.store.get_project("p")
    project.host = "laptop"
    runner.store.save_project(project)
    return runner


def _ago(seconds: float) -> str:
    import datetime as dt
    then = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=seconds)
    return then.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_remote_start_is_requested(runner, created):
    _box(runner)
    lane = runner.start("X-1")
    assert (lane.state, lane.host, lane.cwd) == ("requested", "laptop", "")
    assert runner.lanes.get("X-1").state == "requested" and created == []
    assert runner.start("X-1").state == "requested"   # a second start is a no-op
    assert runner.lanes.starts_today("vps") == 0 and created == [] and runner.live_ids() == []


def test_remote_send_is_a_delivery_and_notifies(runner):
    import re
    _box(runner)
    runner.start("X-1")
    woke = threading.Event()

    def poll():
        runner.hosts.wait(5)
        woke.set()
    since = time.monotonic()
    t = threading.Thread(target=poll)
    t.start()
    time.sleep(0.05)
    entry = runner.send("X-1", "hello")
    t.join(5)
    assert woke.is_set() and time.monotonic() - since < 2
    assert (entry["kind"], entry["type"], entry["text"]) == ("delivery", "send", "hello")
    assert re.fullmatch(r"[0-9a-f]{32}", entry["id"])
    assert runner.lanes.transcript("X-1")[-1] == entry


def test_remote_send_without_lane_requests_a_start(runner):
    _box(runner)
    runner.send("X-2", "first")
    assert [w["action"] for w in runner.host_work("laptop")] == ["start", "deliver"]


def test_host_work_order(runner):
    _box(runner)
    runner.start("X-1")                                       # requested
    runner.lanes.save(Lane(item_id="X-2", host="laptop", cwd="C:/p", state="idle"))
    sent = runner.send("X-2", "go on")                        # one delivery
    runner.lanes.save(Lane(item_id="X-3", host="laptop", cwd="C:/p", state="running"))
    runner.stop("X-3", note="owner")                          # stop_requested
    assert runner.lanes.get("X-3").state == "stop_requested"
    assert runner.host_work("laptop") == [
        {"item_id": "X-1", "action": "start"},
        {"item_id": "X-2", "action": "deliver", "entries": [sent]},
        {"item_id": "X-3", "action": "stop"},
    ]
    assert runner.host_work("vps") == []


def test_stop_requested_lane_gets_no_deliver(runner):
    """Deliver-before-stop (Plan 5a): while stop_requested the host gets the stop only; a
    delivery that came after the stop stays undelivered in the transcript."""
    _box(runner)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/p", state="running"))
    assert runner.stop("X-1", note="owner").state == "stop_requested"
    sent = runner.send("X-1", "one more thing")
    assert [w["action"] for w in runner.host_work("laptop")] == ["stop"]
    assert [e["id"] for e in runner.lanes.undelivered("X-1")] == [sent["id"]]


def test_delivered_ack_clears_work(runner):
    _box(runner)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/p", state="idle"))
    sent = runner.send("X-1", "hi")
    assert runner.mirror_transcript("laptop", "X-1", [{"kind": "delivered", "ref": sent["id"]}]) == (1, {})
    assert runner.host_work("laptop") == []


def test_old_queued_entry_is_delivered_work(runner):
    _box(runner)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/p", state="stopped"))
    old = runner.lanes.append("X-1", {"kind": "queued", "text": "from plan 4"})
    work = runner.host_work("laptop")
    assert work == [{"item_id": "X-1", "action": "deliver",
                     "entries": [{**old, "id": old["t"], "type": "send"}]}]
    runner.mirror_transcript("laptop", "X-1", [{"kind": "delivered", "ref": old["t"]}])
    assert runner.host_work("laptop") == []
    assert runner.lanes.undelivered("X-1") == []


def test_put_keeps_stop_requested(runner):
    """Review Focus 1: Stop while the host is mid-mirror; only the host's own "stopped" ends it."""
    _box(runner)
    record = asdict(Lane(item_id="X-1", host="laptop", cwd="C:/p", session_id="s-l", state="running"))
    runner.mirror_lane("laptop", record)
    assert runner.stop("X-1", note="owner").state == "stop_requested"
    lane = runner.mirror_lane("laptop", {**record, "turns": 2})   # an older write lands after Stop
    assert lane.state == "stop_requested" and lane.turns == 2
    assert runner.lanes.get("X-1").state == "stop_requested"
    assert runner.host_work("laptop") == [{"item_id": "X-1", "action": "stop"}]
    assert runner.mirror_lane("laptop", {**record, "state": "idle"}).state == "stop_requested"
    assert runner.mirror_lane("laptop", {**record, "state": "stopped"}).state == "stopped"
    assert runner.lanes.get("X-1").state == "stopped" and runner.host_work("laptop") == []


def test_put_refuses_other_host(runner):
    _box(runner)
    record = asdict(Lane(item_id="X-1", host="vps", cwd="/p", state="running"))
    with pytest.raises(LaneError, match="^lane host mismatch$"):
        runner.mirror_lane("laptop", record)
    runner.lanes.save(Lane(item_id="X-2", host="vps", cwd="/p", state="stopped"))
    with pytest.raises(LaneError, match="^lane host mismatch$"):
        runner.mirror_lane("laptop", {**record, "item_id": "X-2", "host": "laptop"})
    with pytest.raises(LaneError, match="^lane host mismatch$"):
        runner.mirror_transcript("laptop", "X-2", [{"kind": "text", "text": "x"}])
    assert runner.lanes.get("X-1") is None


def test_mirror_refuses_bad_records(runner):
    from dragonos.lanes.runner import LaneInvalid, LaneNotFound
    _box(runner)
    good = asdict(Lane(item_id="X-1", host="laptop", cwd="C:/p", state="running"))
    with pytest.raises(LaneNotFound):
        runner.mirror_lane("laptop", {**good, "item_id": "NOPE-1"})
    with pytest.raises(LaneNotFound):
        runner.mirror_transcript("laptop", "NOPE-1", [])
    for bad in ({**good, "state": "dancing"}, {**good, "turns": "many"}, {"item_id": "X-1", "host": "laptop"},
                {**good, "item_id": 5}):
        with pytest.raises(LaneInvalid):
            runner.mirror_lane("laptop", bad)
    for bad in ("text", [{"text": "no kind"}], [{"kind": "text"}] * 201,
                [{"kind": "text", "text": "x" * (64 * 1024)}]):
        with pytest.raises(LaneInvalid):
            runner.mirror_transcript("laptop", "X-1", bad)
    lane = runner.mirror_lane("laptop", {**good, "unknown": 1})   # unknown keys are dropped
    assert lane.state == "running" and runner.lanes.transcript("X-1") == []


def test_mirror_transcript_ledger_entry(runner):
    _box(runner)
    n = runner.mirror_transcript("laptop", "X-1", [{"kind": "ledger", "note": "lane started"},
                                                    {"kind": "text", "role": "assistant", "text": "hi",
                                                     "t": "2026-10-29T09:00:00Z"}])
    assert n == (1, {})
    assert [e["kind"] for e in runner.lanes.transcript("X-1")] == ["text"]
    assert runner.lanes.transcript("X-1")[0]["host_t"] == "2026-10-29T09:00:00Z"   # L7-4: t is serve's now
    assert any("X-1" in ln and "lane started (laptop)" in ln for ln in runner.store.ledger_tail(5))


def test_mirrored_deliveries_are_dropped(runner):
    """A host's echoed delivery or its Plan 4 queued lines never become work again."""
    _box(runner)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/p", state="idle"))
    sent = runner.send("X-1", "once")
    echo = [{**sent}, {"kind": "queued", "text": "plan 4 line", "t": "2026-10-01T09:00:00Z"},
            {"kind": "delivery", "id": "f" * 32, "type": "send", "text": "minted by the host"},
            {"kind": "delivered", "ref": sent["id"]}, {"kind": "text", "role": "assistant", "text": "ok"}]
    assert runner.mirror_transcript("laptop", "X-1", echo) == (2, {})
    assert runner.host_work("laptop") == []
    kinds = [e["kind"] for e in runner.lanes.transcript("X-1")]
    assert kinds == ["delivery", "delivered", "text"]   # the box's own delivery, the ack, the text


def test_work_survives_runner_restart(store_root, tmp_path):
    """Review Focus 2: an undelivered delivery is still work after the box restarts."""
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj)
    first = _box(Runner(store, _cfg(store), client_factory=make_factory({}, [])))
    first.start_thread()
    try:
        first.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/p", state="idle"))
        sent = first.send("X-1", "after the restart")
    finally:
        first.shutdown()
    store = Store(store_root)
    second = Runner(store, first.cfg, client_factory=make_factory({}, []))
    second.start_thread()
    try:
        assert second.lanes.get("X-1").state == "idle"   # another host's lane: not marked stale
        assert second.host_work("laptop") == [
            {"item_id": "X-1", "action": "deliver", "entries": [sent]}]
    finally:
        second.shutdown()


def test_requested_stales_after_24_h(runner):
    _box(runner)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="", state="requested",
                           last_activity=_ago(25 * 3600)))
    runner.lanes.save(Lane(item_id="X-2", host="laptop", cwd="", state="requested",
                           last_activity=_ago(23 * 3600)))
    assert runner.tick() == []
    assert runner.lanes.get("X-1").state == "stopped"
    assert runner.lanes.get("X-2").state == "requested"
    assert runner.lanes.transcript("X-1")[-1]["text"] == \
        "lane request stale: the laptop did not pick it up in 24 h"
    assert any("X-1" in ln and "lane request stale" in ln for ln in runner.store.ledger_tail(5))
    assert [w["item_id"] for w in runner.host_work("laptop")] == ["X-2"]


def test_stop_cancels_a_request(runner):
    _box(runner)
    runner.start("X-1")
    lane = runner.stop("X-1", note="owner")
    assert lane.state == "stopped" and runner.host_work("laptop") == []
    assert runner.lanes.transcript("X-1")[-1]["text"] == "lane request cancelled"


def _cancelled_acks(runner, item_id):
    return [e for e in runner.lanes.transcript(item_id)
            if e["kind"] == "delivered" and e.get("error") == "cancelled"]


def test_cancel_drops_waiting_deliveries(runner):
    """Final review F1: Stop on a requested lane with a message waiting gives the host no work."""
    _box(runner)
    runner.start("X-1")
    sent = runner.send("X-1", "do this")
    assert [w["action"] for w in runner.host_work("laptop")] == ["start", "deliver"]
    assert runner.stop("X-1", note="owner").state == "stopped"
    assert runner.host_work("laptop") == []
    assert [a["ref"] for a in _cancelled_acks(runner, "X-1")] == [sent["id"]]


def test_stale_drops_waiting_deliveries(runner):
    """Final review F1: a stale request with a message (and an old queued line) waiting."""
    _box(runner)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="", state="requested",
                           last_activity=_ago(25 * 3600)))
    old = runner.lanes.append("X-1", {"kind": "queued", "text": "from plan 4"})
    sent = runner.lanes.append("X-1", {"kind": "delivery", "id": "a" * 32, "type": "send", "text": "x"})
    runner.tick()
    assert runner.lanes.get("X-1").state == "stopped"
    assert runner.host_work("laptop") == []
    assert [a["ref"] for a in _cancelled_acks(runner, "X-1")] == [old["t"], sent["id"]]


def test_stop_requested_then_stopped_drops_waiting_deliveries(runner):
    """Final review F1: Stop on a live laptop lane cancels its waiting messages at once (the host
    gets only "stop"); a send made while it is stopping is cancelled when the host writes stopped."""
    _box(runner)
    record = asdict(Lane(item_id="X-1", host="laptop", cwd="C:/p", session_id="s-l", state="idle"))
    runner.mirror_lane("laptop", record)
    first = runner.send("X-1", "before stop")
    assert runner.stop("X-1", note="owner").state == "stop_requested"
    assert runner.host_work("laptop") == [{"item_id": "X-1", "action": "stop"}]
    during = runner.send("X-1", "while stopping")
    # Plan 5a deliver-before-stop: while stop_requested the host gets the stop only.
    assert [w["action"] for w in runner.host_work("laptop")] == ["stop"]
    assert runner.mirror_lane("laptop", {**record, "state": "stopped"}).state == "stopped"
    assert runner.host_work("laptop") == []
    assert [a["ref"] for a in _cancelled_acks(runner, "X-1")] == [first["id"], during["id"]]


def test_send_to_a_stopped_laptop_lane_is_still_work(runner):
    """A send after the lane stopped on its own (idle) is new work: the host resumes the lane."""
    _box(runner)
    record = asdict(Lane(item_id="X-1", host="laptop", cwd="C:/p", session_id="s-l", state="idle"))
    runner.mirror_lane("laptop", record)
    runner.mirror_lane("laptop", {**record, "state": "stopped"})
    sent = runner.send("X-1", "pick it up again")
    assert runner.host_work("laptop") == [{"item_id": "X-1", "action": "deliver", "entries": [sent]}]


def test_remote_is_offline_until_the_host_polls(runner):
    _box(runner)
    assert runner.remote_role("X-1") == "laptop" and runner.is_offline("X-1") is True
    runner.hosts.seen("laptop")
    assert runner.is_offline("X-1") is False
    budget = runner.budget()
    assert budget["remote"]["laptop"]["connected"] is True
    assert budget["remote"]["laptop"]["last_seen"].endswith("Z")


def test_remote_budget_counts_todays_starts(runner):
    from dragonos.store.store import _now
    _box(runner)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/p", state="idle", started=_now()))
    runner.lanes.save(Lane(item_id="X-2", host="laptop", cwd="C:/p", state="stopped",
                           started="2020-01-01T09:00:00Z"))
    runner.lanes.save(Lane(item_id="X-3", host="vps", cwd="/p", state="stopped", started=_now()))
    # harden Task 12 (K-1) conversion: the host view carries ``free`` and ``last_pull``
    assert runner.budget()["remote"] == {"laptop": {"connected": False, "last_seen": None,
                                                        "capabilities": None, "free": None, "last_pull": None,
                                                        "today": 1}}


def test_orchestrator_never_remote(runner):
    _box(runner)
    runner.cfg.remote_lane_hosts = ["laptop", "vps"]
    assert runner.remote_role("orchestrator") is None
    assert runner.is_offline("orchestrator") is False


def test_legacy_config_keeps_409_start(runner, created):
    runner.cfg.lane_hosts = ["laptop"]   # project p has host "vps"; remote_lane_hosts is []
    assert runner.cfg.remote_lane_hosts == [] and runner.remote_role("X-1") is None
    with pytest.raises(LaneOffline, match="^lane offline, answer queued$"):
        runner.start("X-1")
    assert runner.lanes.get("X-1") is None and created == []
    assert "remote" not in runner.budget()


# --- Plan 5e Task 3: the Runner places item lanes by needs and pins ---------------------------------
def _auto(runner, *, host="laptop", paths=None):
    project = runner.store.get_project("p")
    project.placement, project.host = "auto", host
    if paths is not None:
        project.paths = paths
    runner.store.save_project(project)
    return project


def _needs(runner, item_id, **extra):
    item = runner.store.get(item_id)
    item.extra = {**(item.extra or {}), **extra}
    runner.store.save(item)


@pytest.mark.parametrize("state", ["requested", "running", "idle", "stop_requested"])
def test_live_remote_lane_beats_placement(runner, state):
    _box(runner)
    _auto(runner)   # placement alone would say vps (no needs, the box first)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/p", state=state))
    assert runner.placement("X-1").role == "vps"
    assert runner.remote_role("X-1") == "laptop"


def test_stopped_remote_record_loses_to_placement(runner):
    _box(runner)
    _auto(runner)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/p", session_id="s-l",
                           state="stopped"))
    assert runner.remote_role("X-1") is None
    assert runner.is_offline("X-1") is False


def test_auto_without_needs_runs_on_the_box(runner):
    _box(runner)
    _auto(runner)
    placed = runner.placement("X-1")
    assert (placed.role, placed.fits, placed.needs) == ("vps", True, [])
    assert runner.remote_role("X-1") is None and runner.is_offline("X-1") is False


def test_auto_browser_need_goes_to_the_laptop_once_it_reports(runner):
    _box(runner)
    _auto(runner, host="vps")
    _needs(runner, "X-1", needs=["browser"])
    assert runner._caps_by_role() == {"vps": [], "laptop": None}
    assert runner.remote_role("X-1") is None            # laptop unknown: default host, no fit
    assert runner.placement("X-1").fits is False
    runner.hosts.seen("laptop", ["browser"])
    assert runner._caps_by_role() == {"vps": [], "laptop": ["browser"]}
    assert runner.remote_role("X-1") == "laptop"
    assert runner.placement("X-1").fits is True


def test_placement_none_for_orchestrator_missing_item_or_no_project(runner):
    runner.store.save(Item(id="X-9", kind="task", state="open", title="loose"))
    assert runner.placement("orchestrator") is None
    assert runner.placement("nope") is None
    assert runner.placement("X-9") is None


def test_auto_placed_on_an_unknown_role_is_offline(runner, tmp_path):
    runner.cfg.lane_hosts, runner.cfg.remote_lane_hosts = ["laptop"], []
    _auto(runner, host="vps", paths={"vps": (tmp_path / "proj").as_posix()})
    assert runner.placement("X-1").role == "vps"
    assert runner.is_offline("X-1") is True


def test_laptop_runner_starts_pinned_and_auto_lanes_here(runner, created, tmp_path):
    runner.cfg.host_role, runner.cfg.lane_hosts, runner.cfg.remote_lane_hosts = \
        "laptop", ["laptop"], []
    here = tmp_path / "laptop-checkout"
    here.mkdir()
    _auto(runner, host="vps", paths={"laptop": here.as_posix(), "vps": "/srv/p"})
    _needs(runner, "X-1", host_pin="laptop")
    assert runner.is_offline("X-1") is False and runner.is_offline("X-2") is False
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner.stop("X-1")   # one live lane per checkout
    runner.start("X-2")
    wait(lambda: _state(runner, "X-2") == "idle")
    assert [c.options["cwd"] for c in created] == [here.as_posix(), here.as_posix()]


def test_box_never_resumes_a_laptop_record(runner, created, tmp_path):
    _box(runner)
    vps_dir = tmp_path / "proj"
    project = runner.store.get_project("p")
    project.host, project.paths = "vps", {"vps": vps_dir.as_posix(), "laptop": "C:/laptop/p"}
    runner.store.save_project(project)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/laptop/p",
                           session_id="s-laptop", state="stopped", orch={"paused": "x"}))
    lane = runner.start("X-1")
    assert (lane.host, lane.cwd) == ("vps", vps_dir.as_posix())
    assert lane.orch == {"paused": "x"}
    opts = created[0].options
    assert "resume" not in opts and opts["session_id"] not in ("s-laptop", None)
    assert opts["cwd"] == vps_dir.as_posix()


# -- branch discipline (Plan 5e Task 4) ---------------------------------------
def _git(cwd, *args):
    import subprocess
    env = {**__import__("os").environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e.x",
           "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e.x"}
    p = subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=cwd,
                       capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def _repo_project(runner, tmp_path, *, dirty=False):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "a")
    if dirty:
        (repo / "a.txt").write_text("changed")
    runner.store.save_project(Project(slug="p", path=repo.as_posix(), name="P"))
    return repo


def test_start_puts_the_worktree_on_the_lane_branch(runner, created, tmp_path):
    repo = _repo_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert _git(_wt(runner), "symbolic-ref", "--short", "HEAD") == "dragon/X-1"
    assert _git(repo, "symbolic-ref", "--short", "HEAD") == "main"
    notes = [e["text"] for e in runner.lanes.transcript("X-1") if e["kind"] == "note"]
    assert notes == ["no origin: work stays local"]


def test_dirty_checkout_still_starts_in_a_worktree(runner, created, tmp_path):
    # R2 (supersedes 5e R6): the owner's dirty checkout no longer refuses a start.
    repo = _repo_project(runner, tmp_path, dirty=True)
    lane = runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert lane.cwd == _wt(runner).as_posix() and runner.live_ids() == ["X-1"]
    assert _git(repo, "symbolic-ref", "--short", "HEAD") == "main"
    assert (repo / "a.txt").read_text() == "changed"            # the owner's change untouched
    assert (_wt(runner) / "a.txt").read_text() == "a"


def test_prepare_runs_off_the_loop_on_fresh_and_resumed_starts(store_root, tmp_path, script,
                                                               created):
    from dragonos.lanes import branch
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj)
    seen = []

    def git_run(argv, cwd):
        seen.append((argv, cwd, threading.current_thread()))
        return branch._run(argv, cwd)

    r = Runner(store, _cfg(store), client_factory=make_factory(script, created),
               git_run=git_run)
    assert r.git_run is git_run
    r.start_thread()
    try:
        r.start("X-1")
        wait(lambda: _state(r, "X-1") == "idle")
        r.stop("X-1")
        r.send("X-1", "more")
        wait(lambda: _state(r, "X-1") == "idle")
    finally:
        r.shutdown()
    probes = [s for s in seen if s[0][1:] == ["rev-parse", "--is-inside-work-tree"]]
    assert len(probes) == 2 and all(cwd == proj.as_posix() for _, cwd, _ in probes)
    assert all(t is not r.thread for _, _, t in seen)   # asyncio.to_thread, never the loop
    notes = [e["text"] for e in r.lanes.transcript("X-1") if e["kind"] == "note"]
    assert notes.count("no git: branch discipline skipped") == 2


def test_second_lane_in_one_checkout_is_refused(runner, created):
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    with pytest.raises(LaneError) as e:
        runner.start("X-2")
    assert str(e.value) == "another lane (X-1) is live in this checkout; stop it first"
    assert len(created) == 1 and runner.lanes.get("X-2") is None
    assert runner.lanes.starts_today("laptop") == 1
    runner.stop("X-1")
    runner.start("X-2")   # free once X-1 stopped
    wait(lambda: _state(runner, "X-2") == "idle")


def test_runner_default_git_run_is_branch_run(runner):
    from dragonos.lanes import branch
    assert runner.git_run is branch._run


# --- Plan 5e Task 5: handoff_note, extra writes ------------------------------------------------------------
HANDOFF = {"branch": "dragon/X-1", "head": "abc", "host_from": "laptop",
           "written": "2026-10-31T09:00:00Z", "done": "d", "next": "n", "open": ""}


def test_mirror_transcript_extra_entry_keeps_only_mirrored_keys(runner):
    _box(runner)
    n = runner.mirror_transcript("laptop", "X-1", [
        {"kind": "extra", "fields": {"handoff": HANDOFF, "host_pin": "vps"}},
        {"kind": "extra", "fields": "junk"},
        {"kind": "text", "role": "assistant", "text": "hi"}])
    assert n == (1, {})
    assert [e["kind"] for e in runner.lanes.transcript("X-1")] == ["text"]
    extra = runner.store.get("X-1").extra
    assert extra == {"handoff": HANDOFF}
    assert any("X-1" in ln and "extra: handoff" in ln for ln in runner.store.ledger_tail(5))


def test_mirrored_keys_constant():
    from dragonos.lanes.runner import MIRRORED_EXTRA_KEYS
    assert MIRRORED_EXTRA_KEYS == frozenset({"handoff", "unpushed", "rubric"})   # D3 (Task 9 conversion)


def _spy_lane_server(monkeypatch):
    from dragonos.lanes import runner as runner_mod
    notes = {}
    real = runner_mod.make_lane_server

    def spy(on_note, on_grade=None):   # v0.12.0 D3 (Task 9 conversion): the runner passes on_grade too
        server = real(on_note, on_grade)
        notes[len(notes)] = on_note
        return server

    monkeypatch.setattr(runner_mod, "make_lane_server", spy)
    return notes


def test_handoff_note_writes_extra_transcript_and_flags_the_session(runner, created, tmp_path,
                                                                  monkeypatch):
    from dragonos.lanes.lanetools import LANE_SERVER
    notes = _spy_lane_server(monkeypatch)
    repo = _repo_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert LANE_SERVER in created[0].options["mcp_servers"]
    session = runner._sessions["X-1"]
    assert session.git is True and session.note_written is False
    reply = runner._call(notes[0]({"done": "built", "next": "test it", "open": ""}))
    assert reply == "note saved"
    note = runner.store.get("X-1").extra["handoff"]
    assert note["branch"] == "dragon/X-1" and note["head"] == _git(repo, "rev-parse", "HEAD")
    assert note["host_from"] == "laptop" and note["written"]
    assert (note["done"], note["next"], note["open"]) == ("built", "test it", "")
    last = runner.lanes.transcript("X-1")[-1]
    assert last["kind"] == "handoff" and last["done"] == "built" and last["branch"] == "dragon/X-1"
    assert session.note_written is True
    assert any("extra: handoff" in ln for ln in runner.store.ledger_tail(5))


def test_handoff_note_without_git_has_no_branch(runner, created, monkeypatch):
    notes = _spy_lane_server(monkeypatch)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert runner._sessions["X-1"].git is False
    assert runner._call(notes[0]({"done": "d", "next": "n", "open": "o"})) == "note saved"
    note = runner.store.get("X-1").extra["handoff"]
    assert (note["branch"], note["head"], note["open"]) == ("", "", "o")


def test_resumed_lane_also_gets_the_lane_server(runner, created):
    from dragonos.lanes.lanetools import LANE_SERVER
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner.stop("X-1")
    runner.send("X-1", "more")
    assert created[1].options["resume"]
    assert LANE_SERVER in created[1].options["mcp_servers"]


def test_item_prompt_carries_the_handoff_and_branch_lines(runner, created):
    item = runner.store.get("X-1")
    item.extra = {"handoff": dict(HANDOFF, host_from="vps")}
    runner.store.save(item)
    runner.start("X-1")
    wait(lambda: len(created[0].queries) >= 1)
    first = created[0].queries[0]
    assert "Last handoff (from box, 2026-10-31T09:00:00Z): branch dragon/X-1 at abc." in first
    assert "You are a fresh session on laptop; the branch is already pulled." in first
    # not a git checkout: the note duty, no branch and no push promise (final review Minor 6)
    from dragonos.lanes.context import NO_GIT_LINE
    assert NO_GIT_LINE in first and "Work on branch" not in first and "pushes" not in first


HANDOFF_SCRIPT = {0: [init("sess-1"),
                      ("permission", "mcp__dragonos_lane__handoff_note",
                       {"done": "d", "next": "n"}),
                      said("Saved"), result("sess-1")]}


@pytest.mark.parametrize("script", [HANDOFF_SCRIPT])
def test_handoff_tool_is_allowed_without_a_card(runner, created):
    from claude_agent_sdk import PermissionResultAllow
    runner.start("X-1")
    wait(lambda: len(created[0].permission_results) == 1)
    allow = created[0].permission_results[0]
    assert isinstance(allow, PermissionResultAllow) and allow.updated_input is None
    wait(lambda: runner.lanes.transcript("X-1")[-1]["kind"] == "result")
    assert runner.lanes.get("X-1").pending is None
    assert not any("lane permission" in ln for ln in runner.store.ledger_tail(10))


def test_mirrored_handoff_and_unpushed_are_sanitised(runner):
    from dragonos.lanes.lanetools import MAX_FIELD
    _box(runner)
    evil = {"branch": "dragon/X-1", "head": 123, "host_from": "vps", "written": "w",
            "done": "d" * (MAX_FIELD + 50), "next": None, "secret": "x"}
    runner.mirror_transcript("laptop", "X-1", [
        {"kind": "extra", "fields": {"handoff": evil,
                                     "unpushed": {"reason": 5, "at": "t", "host": "vps",
                                                  "junk": 1}}}])
    extra = runner.store.get("X-1").extra
    assert extra["handoff"] == {"branch": "dragon/X-1", "head": "123", "host_from": "laptop",
                                "written": "w", "done": "d" * MAX_FIELD, "next": "",
                                "open": ""}
    assert extra["unpushed"] == {"reason": "5", "at": "t", "host": "laptop"}
    runner.mirror_transcript("laptop", "X-1", [
        {"kind": "extra", "fields": {"handoff": "junk", "unpushed": None}}])
    extra = runner.store.get("X-1").extra
    assert "unpushed" not in extra and extra["handoff"]["written"] == "w"   # junk dropped
    runner.mirror_transcript("laptop", "X-1", [
        {"kind": "extra", "fields": {"unpushed": ["not", "a", "dict"]}}])
    assert "unpushed" not in runner.store.get("X-1").extra


# --- Plan 5e Task 6: the stop path pushes ------------------------------------------------------------------
NO_NOTE_NEXT = "(the lane left no note; read the branch log)"


@pytest.fixture
def git_env(monkeypatch):
    for k, v in {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e.x",
                 "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e.x",
                 "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign",
                 "GIT_CONFIG_VALUE_0": "false"}.items():
        monkeypatch.setenv(k, v)


def _origin_project(runner, tmp_path):
    """A bare origin on main and a clone of it as project p's checkout: (origin, work)."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", origin.as_posix())
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "a.txt").write_text("a")
    _git(seed, "add", "a.txt")
    _git(seed, "commit", "-q", "-m", "a")
    _git(seed, "remote", "add", "origin", origin.as_posix())
    _git(seed, "push", "-q", "origin", "main")
    _git(tmp_path, "clone", "-q", origin.as_posix(), "work")
    work = tmp_path / "work"
    runner.store.save_project(Project(slug="p", path=work.as_posix(), name="P"))
    return origin, work


def _remote_head(origin, item_id="X-1"):
    out = _git(origin, "ls-remote", origin.as_posix(), f"refs/heads/dragon/{item_id}")
    return out.split()[0] if out else ""


def _wrapup(item_id="X-1"):
    from dragonos.lanes.runner import WRAPUP_TEXT
    return WRAPUP_TEXT.replace("<id>", item_id)


TWO_TURNS = {0: [init("sess-1"), said("Hello"), result("sess-1")],
             1: [said("Wrapping up"), result("sess-1")]}


def test_wrapup_text_and_timeout_constants():
    from dragonos.lanes.runner import WRAPUP_TEXT, WRAPUP_TIMEOUT_S
    assert WRAPUP_TIMEOUT_S == 180
    assert WRAPUP_TEXT == (
        "DragonOS is stopping this lane. In this one turn: commit any uncommitted work on branch "
        "dragon/<id> (a WIP commit is fine), then call handoff_note with what is done, the next "
        "step and open questions. Do not start new work.")


def test_clean_stop_with_note_pushes_without_an_extra_turn(runner, created, tmp_path,
                                                          monkeypatch, git_env):
    notes = _spy_lane_server(monkeypatch)
    origin, work = _origin_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner._call(notes[0]({"done": "built", "next": "test it", "open": "colour?"}))
    _git(_wt(runner), "commit", "-q", "--allow-empty", "-m", "lane work")
    lane = runner.stop("X-1", note="owner")
    assert lane.state == "stopped" and len(created[0].queries) == 1
    local = _git(work, "rev-parse", "dragon/X-1")
    assert _remote_head(origin) == local
    note = runner.store.get("X-1").extra["handoff"]
    assert (note["done"], note["next"], note["open"]) == ("built", "test it", "colour?")
    assert note["head"] == local and note["branch"] == "dragon/X-1"   # refreshed after the push
    assert "unpushed" not in runner.store.get("X-1").extra
    assert any("lane stopped: owner" in ln for ln in runner.store.ledger_tail(5))


@pytest.mark.parametrize("script", [TWO_TURNS])
def test_dirty_stop_sends_the_wrapup_then_commits_wip_and_pushes(runner, created, tmp_path,
                                                                 git_env):
    origin, work = _origin_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    wt = _wt(runner)
    (wt / "a.txt").write_text("changed")
    (wt / "u.txt").write_text("untracked")
    runner.stop("X-1", note="owner")
    assert created[0].queries[1] == _wrapup()
    assert "dragon/X-1 (a WIP commit is fine)" in created[0].queries[1]
    context = [e for e in runner.lanes.transcript("X-1")
               if e["kind"] == "owner" and e.get("role") == "context"]
    assert context[-1]["text"] == _wrapup()
    assert _git(work, "log", "-1", "--format=%s", "dragon/X-1") == "WIP dragon/X-1: lane stopped (owner)"
    assert _git(wt, "status", "--porcelain") == "?? u.txt"   # kept: git will not remove it
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")
    note = runner.store.get("X-1").extra["handoff"]
    assert (note["done"], note["next"], note["open"]) == ("", NO_NOTE_NEXT, "")
    assert note["head"] == _git(work, "rev-parse", "dragon/X-1")


@pytest.mark.parametrize("script", [TWO_TURNS])
def test_clean_stop_without_note_gets_the_wrapup_and_a_minimal_note(runner, created, tmp_path,
                                                                    git_env):
    origin, work = _origin_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner.stop("X-1", note="owner")
    assert created[0].queries[1:] == [_wrapup()]
    assert _git(work, "log", "-1", "--format=%s", "dragon/X-1") == "a"   # nothing to commit: no WIP
    note = runner.store.get("X-1").extra["handoff"]
    assert note["next"] == NO_NOTE_NEXT and note["branch"] == "dragon/X-1"
    assert note["host_from"] == "laptop"
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")


@pytest.mark.parametrize("script", [[TWO_TURNS, {0: [result("sess-1")], 1: [result("sess-1")]}]])
def test_push_failure_flags_unpushed_and_the_next_push_clears_it(runner, created, tmp_path,
                                                                git_env):
    origin, work = _origin_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    _git(work, "remote", "set-url", "origin", (tmp_path / "missing.git").as_posix())
    runner.stop("X-1", note="owner")
    notes = [e["text"] for e in runner.lanes.transcript("X-1") if e["kind"] == "note"]
    failed = [t for t in notes if t.startswith("push failed: ")]
    assert len(failed) == 1
    flag = runner.store.get("X-1").extra["unpushed"]
    assert flag["reason"] == failed[0][len("push failed: "):] and flag["reason"]
    assert flag["host"] == "laptop" and flag["at"]
    assert _remote_head(origin) == ""
    _git(work, "remote", "set-url", "origin", origin.as_posix())
    runner.send("X-1", "more")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner.stop("X-1", note="owner")
    assert "unpushed" not in runner.store.get("X-1").extra
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")


def test_shutdown_does_not_push_and_flags_a_branch_ahead(store_root, tmp_path, script, created,
                                                         git_env):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj)
    r = Runner(store, _cfg(store), client_factory=make_factory(script, created))
    origin, work = _origin_project(r, tmp_path)
    r.start_thread()
    r.start("X-1")
    wait(lambda: _state(r, "X-1") == "idle")
    _git(_wt(r), "commit", "-q", "--allow-empty", "-m", "lane work")
    r.shutdown()
    assert len(created[0].queries) == 1 and _remote_head(origin) == ""
    extra = Store(store_root).get("X-1").extra
    assert extra["unpushed"]["reason"] == "shutdown before push"
    assert extra["unpushed"]["host"] == "laptop"


def test_clean_shutdown_sets_no_flag(store_root, tmp_path, script, created, git_env):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj)
    r = Runner(store, _cfg(store), client_factory=make_factory(script, created))
    _origin_project(r, tmp_path)
    r.start_thread()
    r.start("X-1")
    wait(lambda: _state(r, "X-1") == "idle")
    r.shutdown()
    assert "unpushed" not in Store(store_root).get("X-1").extra
    assert LaneStore(store).get("X-1").state == "stopped"


def test_stop_mid_turn_skips_the_wrapup_but_commits_and_pushes(runner, created, tmp_path,
                                                               git_env):
    hold = threading.Event()
    runner.client_factory = make_factory({0: [init("sess-1"), said("working"), ("hold", hold)]},
                                         created)
    origin, work = _origin_project(runner, tmp_path)
    try:
        runner.start("X-1")
        wait(lambda: any(e["kind"] == "text" for e in runner.lanes.transcript("X-1")))
        assert _state(runner, "X-1") == "running"
        (_wt(runner) / "a.txt").write_text("mid-turn")
        runner.stop("X-1", note="owner")
    finally:
        hold.set()
    assert len(created[0].queries) == 1
    assert _git(work, "log", "-1", "--format=%s", "dragon/X-1") == "WIP dragon/X-1: lane stopped (owner)"
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")


@pytest.mark.parametrize("script", [TWO_TURNS])
def test_idle_stop_from_tick_takes_the_same_path(runner, created, tmp_path, git_env):
    origin, work = _origin_project(runner, tmp_path)
    runner.cfg.idle_minutes = 0
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    (_wt(runner) / "a.txt").write_text("changed")
    assert runner.tick() == ["X-1"]
    assert created[0].queries[1] == _wrapup()
    assert _git(work, "log", "-1", "--format=%s", "dragon/X-1") == "WIP dragon/X-1: lane stopped (idle)"
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")
    assert any("lane stopped: idle" in ln for ln in runner.store.ledger_tail(5))


def test_wrapup_wait_times_out_and_proceeds(runner, created, tmp_path, monkeypatch, git_env):
    from dragonos.lanes import runner as runner_mod
    monkeypatch.setattr(runner_mod, "WRAPUP_TIMEOUT_S", 0.3)
    origin, work = _origin_project(runner, tmp_path)   # script: the wrap-up turn never ends
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    (_wt(runner) / "a.txt").write_text("changed")
    began = time.monotonic()
    runner.stop("X-1", note="owner")
    assert time.monotonic() - began < 10
    assert created[0].queries[1] == _wrapup()
    assert _git(work, "log", "-1", "--format=%s", "dragon/X-1") == "WIP dragon/X-1: lane stopped (owner)"
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")


def test_second_stop_during_the_wrapup_waits_for_the_first(runner, created, tmp_path,
                                                           monkeypatch, git_env):
    from dragonos.lanes import runner as runner_mod
    monkeypatch.setattr(runner_mod, "WRAPUP_TIMEOUT_S", 20)
    origin, work = _origin_project(runner, tmp_path)   # the wrap-up turn never ends
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(runner.stop, "X-1", note="owner")
        wait(lambda: len(created[0].queries) == 2)
        began = time.monotonic()
        second = runner.stop("X-1", note="item closed")   # cuts the wait short
        assert time.monotonic() - began < 10
        assert first.result(timeout=10).state == "stopped"
    assert second.state == "stopped"
    stops = [ln for ln in runner.store.ledger_tail(10) if "lane stopped" in ln]
    assert len(stops) == 1 and "lane stopped: owner" in stops[0]
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")


def test_non_git_stop_writes_a_minimal_note_without_branch(runner, created):
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner.stop("X-1", note="owner")
    assert len(created[0].queries) == 1   # no wrap-up turn without git
    note = runner.store.get("X-1").extra["handoff"]
    assert (note["branch"], note["head"], note["next"]) == ("", "", NO_NOTE_NEXT)
    assert "unpushed" not in runner.store.get("X-1").extra


# --- Task 6 fix round 1 ----------------------------------------------------------------------------------
def _spy_git(runner, *, block_on: str | None = None):
    """Record every git argv the runner runs; ``block_on`` (a git verb) waits on the returned event."""
    from dragonos.lanes import branch
    calls, entered, release = [], threading.Event(), threading.Event()

    def run(argv, cwd):
        calls.append(argv)
        if block_on is not None and argv[1] == block_on:
            entered.set()
            assert release.wait(20)
        return branch._run(argv, cwd)

    runner.git_run = run
    return calls, entered, release


@pytest.mark.parametrize("script", [TWO_TURNS])
def test_no_origin_stop_commits_locally_never_pushes_or_flags(runner, created, tmp_path,
                                                              git_env):
    _, work = _origin_project(runner, tmp_path)
    _git(work, "remote", "remove", "origin")
    calls, _, _ = _spy_git(runner)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    (_wt(runner) / "a.txt").write_text("changed")
    runner.stop("X-1", note="owner")
    assert _git(work, "log", "-1", "--format=%s", "dragon/X-1") == "WIP dragon/X-1: lane stopped (owner)"
    assert not any(c[1] == "push" for c in calls)
    assert "unpushed" not in runner.store.get("X-1").extra
    assert not any(e["kind"] == "note" and e["text"].startswith("push failed")
                   for e in runner.lanes.transcript("X-1"))
    assert runner.store.get("X-1").extra["handoff"]["branch"] == "dragon/X-1"


def test_no_origin_shutdown_sets_no_flag(store_root, tmp_path, script, created, git_env):
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj)
    r = Runner(store, _cfg(store), client_factory=make_factory(script, created))
    _, work = _origin_project(r, tmp_path)
    _git(work, "remote", "remove", "origin")
    r.start_thread()
    r.start("X-1")
    wait(lambda: _state(r, "X-1") == "idle")
    _git(_wt(r), "commit", "-q", "--allow-empty", "-m", "lane work")
    (_wt(r) / "a.txt").write_text("dirty")
    r.shutdown()
    assert "unpushed" not in Store(store_root).get("X-1").extra


def test_start_during_a_slow_push_waits_then_starts_fresh(runner, created, tmp_path,
                                                          monkeypatch, git_env):
    notes = _spy_lane_server(monkeypatch)
    origin, work = _origin_project(runner, tmp_path)
    _, entered, release = _spy_git(runner, block_on="push")
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner._call(notes[0]({"done": "d", "next": "n", "open": ""}))
    with ThreadPoolExecutor(2) as pool:
        stopping = pool.submit(runner.stop, "X-1", note="owner")
        assert entered.wait(10)
        assert runner.live_ids() == ["X-1"]           # still registered while it pushes
        starting = pool.submit(runner.start, "X-1")
        time.sleep(0.2)
        assert not starting.done()                    # waits for the stop to finish
        release.set()
        assert stopping.result(timeout=10).state == "stopped"
        lane = starting.result(timeout=10)
    assert lane.state in ("running", "idle") and len(created) == 2
    session = runner._sessions["X-1"]
    assert session.note_written is False and session.stopping is None
    stops = [ln for ln in runner.store.ledger_tail(20) if "lane stopped" in ln]
    assert len(stops) == 1
    assert _git(_wt(runner), "symbolic-ref", "--short", "HEAD") == "dragon/X-1"   # made again
    assert _git(work, "symbolic-ref", "--short", "HEAD") == "main"
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")


def test_shutdown_joining_a_stop_does_not_push(store_root, tmp_path, created, monkeypatch,
                                               git_env):
    from dragonos.lanes import runner as runner_mod
    monkeypatch.setattr(runner_mod, "WRAPUP_TIMEOUT_S", 30)
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj)
    r = Runner(store, _cfg(store), client_factory=make_factory(
        {0: [init("sess-1"), said("Hello"), result("sess-1")]}, created))   # wrap-up never ends
    origin, work = _origin_project(r, tmp_path)
    r.start_thread()
    r.start("X-1")
    wait(lambda: _state(r, "X-1") == "idle")
    (_wt(r) / "a.txt").write_text("changed")
    with ThreadPoolExecutor(1) as pool:
        stopping = pool.submit(r.stop, "X-1", note="owner")
        wait(lambda: len(created[0].queries) == 2)
        began = time.monotonic()
        r.shutdown()
        assert time.monotonic() - began < 10
        assert stopping.result(timeout=10).state == "stopped"
    assert _remote_head(origin) == ""
    extra = Store(store_root).get("X-1").extra
    assert extra["unpushed"]["reason"] == "shutdown before push"
    assert LaneStore(store).get("X-1").state == "stopped"


@pytest.mark.parametrize("script", [[{0: [init("sess-1"), said("Hello"), result("sess-1")]},
                                     {0: [result("sess-1")], 1: [result("sess-1")]}]])
def test_stop_without_a_note_keeps_the_earlier_note_and_refreshes_head(runner, created, tmp_path,
                                                                     monkeypatch, git_env):
    notes = _spy_lane_server(monkeypatch)
    origin, work = _origin_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner._call(notes[0]({"done": "built", "next": "test it", "open": "colour?"}))
    runner.stop("X-1", note="owner")
    first = runner.store.get("X-1").extra["handoff"]
    runner.send("X-1", "more")
    wait(lambda: _state(runner, "X-1") == "idle")
    _git(_wt(runner), "commit", "-q", "--allow-empty", "-m", "second session")
    time.sleep(1.1)   # the note's time has a one-second grain
    runner.stop("X-1", note="owner")
    assert created[1].queries[1] == _wrapup()   # no note this session: the wrap-up turn
    note = runner.store.get("X-1").extra["handoff"]
    assert (note["done"], note["next"], note["open"], note["branch"]) == \
        ("built", "test it", "colour?", "dragon/X-1")
    assert note["head"] == _git(work, "rev-parse", "dragon/X-1") != first["head"]
    assert note["written"] != first["written"]


@pytest.mark.parametrize("script", [{0: [init("sess-1"), ("permission", "Bash", {"command": "ls"}),
                                         said("done"), result("sess-1")]}])
def test_stop_with_a_pending_prompt_sends_no_wrapup(runner, created, tmp_path, git_env):
    origin, work = _origin_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: runner.lanes.get("X-1") is not None and runner.lanes.get("X-1").pending)
    (_wt(runner) / "a.txt").write_text("changed")
    began = time.monotonic()
    runner.stop("X-1", note="owner")
    assert time.monotonic() - began < 10
    assert len(created[0].queries) == 1
    assert runner.lanes.get("X-1").pending is not None   # kept for a reply after the stop
    assert _git(work, "log", "-1", "--format=%s", "dragon/X-1") == "WIP dragon/X-1: lane stopped (owner)"
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")


def test_shutdown_joining_during_the_dirty_check_sends_no_wrapup(store_root, tmp_path, script,
                                                                 created, git_env):
    from dragonos.lanes import branch
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj)
    r = Runner(store, _cfg(store), client_factory=make_factory(script, created))
    origin, work = _origin_project(r, tmp_path)
    entered, release, seen = threading.Event(), threading.Event(), []

    def run(argv, cwd):
        if argv[1:] == ["status", "--porcelain", "--untracked-files=no"] and not seen:
            seen.append(argv)          # the stop path's first is_dirty only
            entered.set()
            assert release.wait(20)
        return branch._run(argv, cwd)

    r.start_thread()
    r.start("X-1")
    wait(lambda: _state(r, "X-1") == "idle")
    r.git_run = run
    (_wt(r) / "a.txt").write_text("changed")
    with ThreadPoolExecutor(2) as pool:
        stopping = pool.submit(r.stop, "X-1", note="owner")
        assert entered.wait(10)
        session = r._sessions["X-1"]
        closing = pool.submit(r.shutdown)
        wait(lambda: session.stop_shutdown)
        release.set()
        closing.result(timeout=15)
        assert stopping.result(timeout=10).state == "stopped"
    assert len(created[0].queries) == 1               # the wrap-up turn was never sent
    assert _remote_head(origin) == ""
    assert Store(store_root).get("X-1").extra["unpushed"]["reason"] == "shutdown before push"


# --- Plan 5e Task 7: dragonos handoff ----------------------------------------------------------------------
def _two_host_project(runner, *, vps, laptop="C:/laptop/p", host="vps"):
    project = runner.store.get_project("p")
    project.host, project.paths = host, {"vps": vps, "laptop": laptop}
    runner.store.save_project(project)


def _laptop_record(state, **kw):
    return asdict(Lane(item_id="X-1", host="laptop", cwd="C:/laptop/p", session_id="s-l",
                       state=state, **kw))


def test_handoff_local_lane_to_the_laptop_pushes_pins_and_requests(runner, created, tmp_path,
                                                                    monkeypatch, git_env):
    notes = _spy_lane_server(monkeypatch)
    _box(runner)
    origin, work = _origin_project(runner, tmp_path)
    _two_host_project(runner, vps=work.as_posix())
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner._call(notes[0]({"done": "built", "next": "check on the laptop", "open": ""}))
    _git(_wt(runner), "commit", "-q", "--allow-empty", "-m", "lane work")
    out = runner.handoff("X-1", to="laptop")
    assert out == {"item_id": "X-1", "pin": "laptop", "placed": "laptop", "lane_state": "requested"}
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")   # the Task 6 stop path pushed
    lane = runner.lanes.get("X-1")
    assert (lane.host, lane.state, lane.cwd) == ("laptop", "requested", "")
    extra = runner.store.get("X-1").extra
    assert extra["host_pin"] == "laptop" and "handoff_request" not in extra
    assert extra["handoff"]["next"] == "check on the laptop"
    assert runner.live_ids() == []
    assert any("handoff to laptop" in ln for ln in runner.store.ledger_tail(10))


def test_handoff_of_a_running_remote_lane_waits_for_the_host_then_the_tick_starts_it(
        runner, created, tmp_path):
    _box(runner)
    vps_dir = tmp_path / "proj"
    _two_host_project(runner, vps=vps_dir.as_posix(), host="laptop")
    runner.mirror_lane("laptop", _laptop_record("running"))
    out = runner.handoff("X-1", to="vps")
    assert out["lane_state"] == "stop_requested" and out["pin"] is None
    request = runner.store.get("X-1").extra["handoff_request"]
    assert request["to"] == "vps" and request["at"]
    assert runner.host_work("laptop") == [{"item_id": "X-1", "action": "stop"}]
    runner.tick()   # the host has not stopped yet: the request stays, nothing starts
    assert runner.store.get("X-1").extra["handoff_request"] == request and created == []
    runner.mirror_lane("laptop", _laptop_record("stopped"))
    runner.tick()
    wait(lambda: _state(runner, "X-1") == "idle")
    lane = runner.lanes.get("X-1")
    assert (lane.host, lane.cwd) == ("vps", vps_dir.as_posix())
    assert "resume" not in created[0].options   # R5: never the laptop's session
    extra = runner.store.get("X-1").extra
    assert extra["host_pin"] == "vps" and "handoff_request" not in extra


def test_handoff_to_the_host_already_running_it_is_refused(runner):
    _box(runner)
    _two_host_project(runner, vps="/srv/p", host="laptop")
    runner.mirror_lane("laptop", _laptop_record("running"))
    with pytest.raises(LaneError, match="^lane already runs on laptop$"):
        runner.handoff("X-1", to="laptop")
    assert runner.lanes.get("X-1").state == "running"
    assert "host_pin" not in (runner.store.get("X-1").extra or {})


def test_handoff_to_a_host_without_a_directory_is_refused(runner):
    _box(runner)
    project = runner.store.get_project("p")
    project.paths = {"laptop": "C:/laptop/p"}
    runner.store.save_project(project)
    with pytest.raises(LaneError, match="^vps has no directory for p$"):
        runner.handoff("X-1", to="vps")
    with pytest.raises(LaneError, match="^mars has no directory for p$"):
        runner.handoff("X-1", to="mars")   # not a lane host of this runner
    assert runner.lanes.get("X-1") is None


def test_handoff_unpin_clears_the_pin_only(runner, created):
    _box(runner)
    _needs(runner, "X-1", host_pin="laptop")
    runner.mirror_lane("laptop", _laptop_record("running"))
    out = runner.handoff("X-1", unpin=True)
    assert out["pin"] is None and out["lane_state"] == "running"
    assert "host_pin" not in runner.store.get("X-1").extra
    assert runner.lanes.get("X-1").state == "running" and created == []


def test_store_request_is_picked_up_by_the_tick(runner, created):
    _box(runner)
    _two_host_project(runner, vps="/srv/p", host="vps")
    _needs(runner, "X-1", handoff_request={"to": "laptop", "unpin": False, "at": _ago(5),
                                           "by": "cli"})
    _needs(runner, "X-2", host_pin="laptop", handoff_request={"to": None, "unpin": True,
                                                              "at": _ago(5), "by": "cli"})
    runner.tick()
    lane = runner.lanes.get("X-1")
    assert (lane.host, lane.state) == ("laptop", "requested")
    one, two = runner.store.get("X-1").extra, runner.store.get("X-2").extra
    assert one["host_pin"] == "laptop" and "handoff_request" not in one
    assert "host_pin" not in two and "handoff_request" not in two
    assert runner.lanes.get("X-2") is None
    lines = runner.store.ledger_tail(20)
    assert sum("handoff to laptop" in ln for ln in lines) == 1
    assert sum("handoff: unpinned" in ln for ln in lines) == 1


def test_failing_store_request_is_cleared_with_a_note(runner, created):
    _box(runner)
    _needs(runner, "X-1", handoff_request={"to": "mars", "unpin": False, "at": _ago(5),
                                           "by": "cli"})
    runner.tick()
    assert "handoff_request" not in runner.store.get("X-1").extra
    notes = [e["text"] for e in runner.lanes.transcript("X-1") if e["kind"] == "note"]
    assert notes == ["handoff failed: mars has no directory for p"]
    runner.tick()   # cleared: no second note
    assert len([e for e in runner.lanes.transcript("X-1") if e["kind"] == "note"]) == 1


def test_request_waiting_on_a_host_that_never_stops_is_dropped_after_an_hour(runner, created):
    _box(runner)
    _two_host_project(runner, vps="/srv/p", host="laptop")
    runner.mirror_lane("laptop", _laptop_record("running"))
    runner.handoff("X-1", to="vps")
    _needs(runner, "X-1", handoff_request={"to": "vps", "at": _ago(3700)})
    runner.tick()
    assert "handoff_request" not in runner.store.get("X-1").extra
    notes = [e["text"] for e in runner.lanes.transcript("X-1") if e["kind"] == "note"]
    assert notes[-1] == "handoff to vps dropped: laptop did not stop within 1 h"
    assert runner.lanes.get("X-1").state == "stop_requested" and created == []


def test_lane_host_store_without_an_item_list_skips_handoff_requests(caplog):
    import asyncio
    from types import SimpleNamespace
    with caplog.at_level("WARNING", logger="dragonos.lanes"):
        asyncio.run(Runner._handoff_requests(SimpleNamespace(store=object())))
    assert caplog.records == []


# --- v0.10.1 Task 1b: item lanes run in per-lane worktrees (supersedes 5e Task 6b) -----------------------
def _on_rollout(runner, tmp_path):
    origin, work = _origin_project(runner, tmp_path)
    _git(work, "checkout", "-q", "-b", "style-rollout")
    return origin, work


def _head_branch(work):
    return _git(work, "symbolic-ref", "--short", "HEAD")


def _lane_notes(runner, item_id="X-1"):
    return [e["text"] for e in runner.lanes.transcript(item_id) if e["kind"] == "note"]


def _worktree_adds(calls):
    return [c for c in calls if c[1:3] == ["worktree", "add"]]


def test_lane_runs_in_its_worktree_and_checkout_never_moves(runner, created, tmp_path,
                                                            monkeypatch, git_env):
    notes = _spy_lane_server(monkeypatch)
    origin, work = _on_rollout(runner, tmp_path)
    lane = runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    wt = (tmp_path / "lanes" / "p" / "X-1").as_posix()
    assert lane.cwd == wt and created[0].options["cwd"] == wt
    assert runner._sessions["X-1"].worktree == wt
    assert _head_branch(work) == "style-rollout" and _head_branch(_wt(runner)) == "dragon/X-1"
    runner._call(notes[0]({"done": "d", "next": "n", "open": ""}))
    runner.stop("X-1", note="owner")
    assert _head_branch(work) == "style-rollout"
    assert runner.lanes.get("X-1").cwd == wt


def test_owner_checkout_on_another_lane_branch_is_left_alone(runner, created, tmp_path,
                                                            monkeypatch, git_env):
    notes = _spy_lane_server(monkeypatch)
    _, work = _origin_project(runner, tmp_path)
    _git(work, "checkout", "-q", "-b", "dragon/OTHER-9")
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner._call(notes[0]({"done": "d", "next": "n", "open": ""}))
    runner.stop("X-1", note="owner")
    assert _head_branch(work) == "dragon/OTHER-9"


def test_clean_stop_pushes_then_removes_worktree(runner, created, tmp_path, monkeypatch,
                                                 git_env):
    notes = _spy_lane_server(monkeypatch)
    origin, work = _on_rollout(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner._call(notes[0]({"done": "d", "next": "n", "open": ""}))
    _git(_wt(runner), "commit", "-q", "--allow-empty", "-m", "lane work")
    runner.stop("X-1", note="owner")
    local = _git(work, "rev-parse", "dragon/X-1")      # the local branch is kept
    assert _remote_head(origin) == local
    assert not _wt(runner).exists()
    assert "dragon/X-1" not in _git(work, "worktree", "list")
    assert "unpushed" not in runner.store.get("X-1").extra
    assert runner.store.get("X-1").extra["handoff"]["head"] == local
    assert _head_branch(work) == "style-rollout"


def test_worktree_off_its_branch_is_kept_after_a_good_push(runner, created, tmp_path,
                                                          monkeypatch, git_env):
    notes = _spy_lane_server(monkeypatch)
    origin, work = _origin_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner._call(notes[0]({"done": "d", "next": "n", "open": ""}))
    wt = _wt(runner)
    _git(wt, "checkout", "-q", "--detach")
    _git(wt, "commit", "-q", "--allow-empty", "-m", "off the branch")
    orphan = _git(wt, "rev-parse", "HEAD")
    runner.stop("X-1", note="owner")
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")   # the push worked
    assert _remote_head(origin) != orphan
    assert wt.is_dir() and _git(wt, "rev-parse", "HEAD") == orphan        # the commit survives
    reason = runner.store.get("X-1").extra["unpushed"]["reason"]
    assert reason.startswith("worktree kept:") and "dragon/X-1" in reason
    assert any(t == reason for t in _lane_notes(runner))


@pytest.mark.parametrize("script", [TWO_TURNS])
def test_failed_push_keeps_worktree_and_flags_unpushed(runner, created, tmp_path, git_env):
    origin, work = _origin_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    origin.rename(tmp_path / "away.git")                  # origin unreachable
    runner.stop("X-1", note="owner")
    assert runner.lanes.get("X-1").state == "stopped"
    assert _wt(runner).is_dir()
    flag = runner.store.get("X-1").extra["unpushed"]
    assert flag["reason"] and not flag["reason"].startswith("worktree kept:")
    assert not any(t.startswith("worktree kept:") for t in _lane_notes(runner))


@pytest.mark.parametrize("script", [TWO_TURNS])
def test_untracked_files_keep_worktree_with_flag(runner, created, tmp_path, git_env):
    origin, work = _origin_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    (_wt(runner) / "new.txt").write_text("left by the lane")
    runner.stop("X-1", note="owner")
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")   # the push worked
    assert (_wt(runner) / "new.txt").read_text() == "left by the lane"
    reason = runner.store.get("X-1").extra["unpushed"]["reason"]
    # Ledger concern 4: the card gets DragonOS's own reason; git's stderr is in the note only.
    assert reason == f"worktree kept: untracked files left in {_wt(runner).as_posix()}; " \
                     "branch pushed"
    kept = [t for t in _lane_notes(runner) if t.startswith(reason)]
    assert len(kept) == 1 and "(git: " in kept[0]
    assert not (work / "new.txt").exists()


def test_shutdown_keeps_worktree_and_next_start_reuses_it(store_root, tmp_path, created, git_env):
    from dragonos.lanes import branch
    proj = tmp_path / "proj"
    proj.mkdir()
    store = _store(store_root, proj)
    first = Runner(store, _cfg(store), client_factory=make_factory(
        {0: [init("sess-1"), said("Hello"), result("sess-1")]}, created))
    _, work = _origin_project(first, tmp_path)
    first.start_thread()
    first.start("X-1")
    wait(lambda: _state(first, "X-1") == "idle")
    (_wt(first) / "a.txt").write_text("wip")
    first.shutdown()
    assert (_wt(first) / "a.txt").read_text() == "wip"   # kept: shutdown never removes it
    assert _head_branch(work) == "main"
    calls = []

    def run(argv, cwd):
        calls.append(argv)
        return branch._run(argv, cwd)

    store2 = Store(store_root)
    made = []
    second = Runner(store2, _cfg(store2), client_factory=make_factory({}, made), git_run=run)
    second.start_thread()
    try:
        lane = second.start("X-1")
        assert lane.cwd == _wt(second).as_posix()
        assert _worktree_adds(calls) == []                # ensure reused it (created=False)
        assert made[0].options["resume"] == "sess-1"      # same cwd: the session resumes
        assert (_wt(second) / "a.txt").read_text() == "wip"
    finally:
        second.shutdown()


@pytest.mark.parametrize("script", [[TWO_TURNS, {}]])
def test_resume_after_clean_stop_recreates_same_path(runner, created, tmp_path, git_env):
    item_id = "OPS-1@3f2a9c1b"
    runner.store.save(Item(id=item_id, kind="task", state="open", title="Ops", project="p"))
    _origin_project(runner, tmp_path)
    first = runner.start(item_id)
    wait(lambda: _state(runner, item_id) == "idle")
    wt = _wt(runner, item_id)
    assert first.cwd == wt.as_posix() and wt.is_dir()
    runner.stop(item_id, note="owner")
    assert not wt.exists()
    again = runner.start(item_id)
    assert again.cwd == wt.as_posix() and wt.is_dir()
    assert created[1].options["resume"] == "sess-1" and created[1].options["cwd"] == wt.as_posix()


def test_old_record_in_shared_checkout_starts_fresh(runner, created, tmp_path, git_env):
    import yaml
    _, work = _origin_project(runner, tmp_path)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd=work.as_posix(), session_id="old",
                           state="stopped"))
    path = runner.lanes.dir("X-1") / "lane.yml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["restore_branch"] = "main"                       # a 0.10.0 record
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    lane = runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    opts = created[0].options
    assert "resume" not in opts and opts["session_id"] not in ("old", None)
    assert lane.cwd == opts["cwd"] == _wt(runner).as_posix()
    assert any("lane record from before per-lane worktrees: fresh session" in t
               for t in _lane_notes(runner))
    assert _head_branch(work) == "main"


def test_owner_checkout_on_lane_branch_refuses_with_clear_error(runner, created, tmp_path,
                                                                git_env):
    _, work = _origin_project(runner, tmp_path)
    _git(work, "checkout", "-q", "-b", "dragon/X-1")
    with pytest.raises(LaneError, match="checked out"):
        runner.start("X-1")
    assert runner.lanes.get("X-1") is None and created == []
    assert runner.lanes.starts_today("laptop") == 0
    assert _head_branch(work) == "dragon/X-1"


def test_two_items_of_one_project_run_at_once(runner, created, tmp_path, git_env):
    _, work = _origin_project(runner, tmp_path)
    assert runner.cfg.max_lanes == 2
    one, two = runner.start("X-1"), runner.start("X-2")   # R8: no shared-checkout refusal
    wait(lambda: _state(runner, "X-1") == "idle" and _state(runner, "X-2") == "idle")
    assert runner.live_ids() == ["X-1", "X-2"]
    assert (one.cwd, two.cwd) == (_wt(runner, "X-1").as_posix(), _wt(runner, "X-2").as_posix())
    assert _head_branch(_wt(runner, "X-1")) == "dragon/X-1"
    assert _head_branch(_wt(runner, "X-2")) == "dragon/X-2"
    assert _head_branch(work) == "main"
    with pytest.raises(LaneBudget):
        runner.start("X-3")                               # max_lanes still caps them


def test_concurrent_starts_of_one_item_share_one_ensure(runner, created, tmp_path, git_env):
    from dragonos.lanes import branch
    _origin_project(runner, tmp_path)
    calls, entered, release = [], threading.Event(), threading.Event()

    def run(argv, cwd):
        calls.append(argv)
        if argv[1:3] == ["worktree", "add"] and not entered.is_set():
            entered.set()
            assert release.wait(20)
        return branch._run(argv, cwd)

    runner.git_run = run
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(runner.start, "X-1")
        assert entered.wait(10)
        b = pool.submit(runner.start, "X-1")
        time.sleep(0.2)
        assert not b.done()
        release.set()
        la, lb = a.result(timeout=20), b.result(timeout=20)
    assert len(_worktree_adds(calls)) == 1
    assert la.session_id == lb.session_id and la.cwd == lb.cwd == _wt(runner).as_posix()
    assert len(created) == 1 and runner.live_ids() == ["X-1"]
    assert runner.lanes.starts_today("laptop") == 1


def test_failed_start_after_fresh_ensure_removes_the_clean_worktree(runner, created, script,
                                                                    tmp_path, git_env):
    from dragonos.lanes import worktree
    _, work = _origin_project(runner, tmp_path)
    runner.client_factory = make_factory(script, created, fail_connects=1)
    with pytest.raises(LaneError, match="lane failed to start"):
        runner.start("X-1")
    assert not _wt(runner).exists() and runner.lanes.get("X-1").state == "stopped"
    reused = worktree.ensure(work.as_posix(), _wt(runner, "X-2"), "X-2")
    assert reused.created
    runner.client_factory = make_factory(script, [], fail_connects=1)
    with pytest.raises(LaneError, match="lane failed to start"):
        runner.start("X-2")
    assert _wt(runner, "X-2").is_dir()                    # a reused worktree is left alone
    assert _head_branch(work) == "main"


def test_ended_stream_runs_push_and_release(runner, created, tmp_path, git_env):
    end = threading.Event()
    runner.client_factory = make_factory({0: [init("sess-1"), said("Hello"), result("sess-1"),
                                              ("hold", end), "end"]}, created)
    origin, work = _on_rollout(runner, tmp_path)
    try:
        runner.start("X-1")
        wait(lambda: _state(runner, "X-1") == "idle")
        (_wt(runner) / "a.txt").write_text("lane work")   # tracked, uncommitted as the CLI exits
    finally:
        end.set()
    wait(lambda: _state(runner, "X-1") == "stopped" and runner.live_ids() == [], timeout=20)
    assert len(created[0].queries) == 1                   # no wrap-up turn
    assert _git(work, "log", "-1", "--format=%s", "dragon/X-1") == \
        "WIP dragon/X-1: lane stopped (lane ended)"
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")
    extra = runner.store.get("X-1").extra
    assert "unpushed" not in extra and extra["handoff"]["next"] == NO_NOTE_NEXT
    assert not _wt(runner).exists()
    assert _head_branch(work) == "style-rollout" and (work / "a.txt").read_text() == "a"
    assert _lane_notes(runner)[-1] == "lane ended"


def test_non_git_project_runs_in_project_dir(runner, created, tmp_path):
    lane = runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert lane.cwd == (tmp_path / "proj").as_posix() == created[0].options["cwd"]
    assert runner._sessions["X-1"].worktree == ""
    assert [d.name for d in (tmp_path / "lanes").iterdir() if d.name != "tmp"] == []   # no worktree; tmp/<id> is the lane's temp dir
    with pytest.raises(LaneError, match="another lane \\(X-1\\) is live in this checkout"):
        runner.start("X-2")
    assert runner.stop("X-1", note="owner").state == "stopped"


# --- v0.10.1 Task 2: lane lifecycle fixes ---------------------------------------------------

class _FailingQueryClient(FakeClient):
    """The second query raises ``query boom``; with ``query_gate`` set on the class, only once
    that threading.Event is set (the query is in flight until then)."""
    query_gate = None

    async def query(self, text: str):
        if len(self.queries) != 1:
            return await super().query(text)
        self.queries.append(text)
        gate = type(self).query_gate
        while gate is not None and not gate.is_set():
            await asyncio.sleep(0.005)
        raise RuntimeError("query boom")


def _end_notes(runner, item_id="X-1"):
    return [t for t in _lane_notes(runner, item_id)
            if t == "lane ended" or t.startswith("lane error")]


def test_end_session_waits_for_a_stop_in_flight(runner, created, tmp_path, git_env):
    """I-1: the stream ended (``_ended`` runs the git half, blocked in git) while a send's query
    was in flight; the query then raises. ``_end_session`` waits for that stop instead of popping
    the session and writing a second stopped note; a start meanwhile waits too."""
    end, gate = threading.Event(), threading.Event()
    client_cls = type("GatedClient", (_FailingQueryClient,), {"query_gate": gate})
    runner.client_factory = make_factory(
        [{0: [init("sess-1"), said("Hello"), result("sess-1"), ("hold", end), "end"]}, {}],
        created, client_cls=client_cls)
    _origin_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    _, entered, release = _spy_git(runner, block_on="status")
    try:
        with ThreadPoolExecutor(2) as pool:
            sending = pool.submit(runner.send, "X-1", "more")
            wait(lambda: len(created[0].queries) == 2)     # the send's query is in flight
            end.set()                                      # the stream ends: _ended starts
            assert entered.wait(10)                        # ... and blocks in its git half
            gate.set()                                     # the send's query raises now
            time.sleep(0.3)
            assert not sending.done()
            assert runner.live_ids() == ["X-1"] and _state(runner, "X-1") != "stopped"
            starting = pool.submit(runner.start, "X-1")
            time.sleep(0.2)
            assert not starting.done()                     # waits for the stop (_settled)
            release.set()
            with pytest.raises(LaneError, match="lane send failed"):
                sending.result(timeout=10)
            lane = starting.result(timeout=10)
    finally:
        end.set(), gate.set(), release.set()
    assert lane.state in ("running", "idle") and len(created) == 2
    assert _end_notes(runner) == ["lane ended"]           # exactly one stopped note


def test_query_failure_on_git_lane_runs_the_git_half(runner, created, tmp_path, script, git_env):
    """5e minor: a send whose query raises on a live git lane ends it like ``_ended``: WIP commit,
    push, note, worktree released; the lane is stopped."""
    from dragonos.lanes.runner import NO_NOTE_NEXT
    runner.client_factory = make_factory(script, created, client_cls=_FailingQueryClient)
    origin, work = _on_rollout(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    (_wt(runner) / "a.txt").write_text("lane work")       # tracked, uncommitted
    with pytest.raises(LaneError, match="lane send failed"):
        runner.send("X-1", "more")
    assert _state(runner, "X-1") == "stopped" and runner.live_ids() == []
    assert _git(work, "log", "-1", "--format=%s", "dragon/X-1") == \
        "WIP dragon/X-1: lane stopped (lane error)"
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")
    assert runner.store.get("X-1").extra["handoff"]["next"] == NO_NOTE_NEXT
    assert not _wt(runner).exists()
    assert _head_branch(work) == "style-rollout"
    assert _end_notes(runner) == ["lane error: query boom"]


@pytest.mark.parametrize("script", [[{0: [init("sess-1"), said("Hello"), result("sess-1")]}, {}]])
def test_refreshed_note_is_stamped_with_this_host(runner, created):
    """I-2 (R5): a stop that refreshes the box's note stamps it with this host, so the next start
    here resumes instead of reading it as another host's work."""
    runner.store.set_extra("X-1", {"handoff": {
        "branch": "", "head": "", "host_from": "box", "written": _ago(3600),
        "done": "built", "next": "test it", "open": "colour?"}}, by="dragonos")
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner.stop("X-1", note="owner")
    note = runner.store.get("X-1").extra["handoff"]
    assert note["host_from"] == "laptop"
    assert (note["done"], note["next"], note["open"]) == ("built", "test it", "colour?")
    runner.start("X-1")
    assert created[1].options.get("resume") == "sess-1"


def _at(seconds: float) -> str:
    import datetime as dt
    base = dt.datetime(2026, 10, 31, 12, 0, 0, tzinfo=dt.timezone.utc)
    return (base + dt.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _noted(host_from: str, written: str) -> Item:
    return Item(id="X-1", kind="task", state="open", title="Do X-1", project="p",
                extra={"handoff": {"host_from": host_from, "written": written}})


def _record(started: float, last: float) -> Lane:
    return Lane(item_id="X-1", host="laptop", cwd="", session_id="s", state="stopped",
                started=_at(started), last_activity=_at(last))


def test_foreign_note_older_than_lane_start_does_not_force_fresh(runner):
    lane = _record(0, 600)
    assert runner._handed_back(_noted("box", _at(-60)), lane) is False     # resume
    assert runner._handed_back(_noted("box", _at(120)), lane) is True      # fresh


def test_note_stamps_within_30s_count_as_not_newer(runner):
    from dragonos.lanes.runner import NOTE_SKEW_S
    assert NOTE_SKEW_S == 30
    lane = _record(0, 600)
    assert runner._handed_back(_noted("laptop", _at(620)), lane) is False  # own, +20 s
    assert runner._handed_back(_noted("laptop", _at(640)), lane) is True   # own, +40 s
    assert runner._handed_back(_noted("box", _at(20)), lane) is False      # foreign, start +20 s
    # Unparseable stamps keep the old answers: foreign fresh, own resume.
    assert runner._handed_back(_noted("box", "garbage"), lane) is True
    assert runner._handed_back(_noted("laptop", "garbage"), lane) is False


def test_stop_with_only_untracked_files_sends_no_wrapup(runner, created, tmp_path, monkeypatch,
                                                         git_env):
    from dragonos.lanes import runner as runner_mod
    monkeypatch.setattr(runner_mod, "WRAPUP_TIMEOUT_S", 1)
    notes = _spy_lane_server(monkeypatch)
    origin, work = _origin_project(runner, tmp_path)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    runner._call(notes[0]({"done": "d", "next": "n", "open": ""}))
    (_wt(runner) / "new.txt").write_text("left by the lane")
    runner.stop("X-1", note="owner")
    assert len(created[0].queries) == 1                   # no wrap-up turn
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")
    assert (_wt(runner) / "new.txt").read_text() == "left by the lane"


def test_item_prompt_names_the_lane_worktree(runner, created, tmp_path, git_env):
    """Item 4: the first prompt names the lane's cwd (its worktree), not ``project.path``."""
    _, work = _origin_project(runner, tmp_path)
    runner.store.save_project(Project(slug="p", path="/home/dragonos/repos/p", name="P",
                                      paths={"laptop": work.as_posix()}))
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    head = created[0].queries[0].split("\n")[0]
    assert f"({_wt(runner).as_posix()})" in head and "/home/dragonos/repos/p" not in head


def test_subfolder_project_lane_runs_in_its_subfolder(runner, created, tmp_path, monkeypatch,
                                                      git_env):
    """Final review Important 1: project p is ``work/apps/web`` (a repo subfolder). The lane runs
    in ``<worktree>/apps/web``, the settings copy lands there, the prompt names it, and after a
    good push the whole worktree goes (the copy there does not block the remove)."""
    notes = _spy_lane_server(monkeypatch)
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", origin.as_posix())
    seed = tmp_path / "seed"
    (seed / "apps" / "web").mkdir(parents=True)
    _git(seed, "init", "-q", "-b", "main")
    (seed / "apps" / "web" / "a.txt").write_text("a")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "a")
    _git(seed, "remote", "add", "origin", origin.as_posix())
    _git(seed, "push", "-q", "origin", "main")
    _git(tmp_path, "clone", "-q", origin.as_posix(), "work")
    project = tmp_path / "work" / "apps" / "web"
    (project / ".claude").mkdir()
    (project / ".claude" / "settings.local.json").write_text("{}\n")
    runner.store.save_project(Project(slug="p", path=project.as_posix(), name="P"))
    lane = runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    sub = (_wt(runner) / "apps" / "web").as_posix()
    assert lane.cwd == sub and created[0].options["cwd"] == sub
    assert runner._sessions["X-1"].worktree == _wt(runner).as_posix()
    assert (_wt(runner) / "apps" / "web" / ".claude" / "settings.local.json").is_file()
    assert not (_wt(runner) / ".claude").exists()
    assert f"({sub})" in created[0].queries[0].split("\n")[0]
    runner._call(notes[0]({"done": "d", "next": "n", "open": ""}))
    _git(Path(sub), "commit", "-q", "--allow-empty", "-m", "lane work")
    runner.stop("X-1", note="owner")
    assert _remote_head(origin) == _git(tmp_path / "work", "rev-parse", "dragon/X-1")
    assert not _wt(runner).exists()
    assert "unpushed" not in runner.store.get("X-1").extra


def _spy_order(runner, monkeypatch):
    """Record, in order, every ``delivered`` append ("ack") and every lane save ("save", state)."""
    order = []
    real_append, real_save = runner.lanes.append, runner.lanes.save

    def append(item_id, entry, *a, **kw):
        out = real_append(item_id, entry, *a, **kw)
        if entry.get("kind") == "delivered":
            order.append("ack")
        return out

    def save(lane, *a, **kw):
        real_save(lane, *a, **kw)
        order.append(("save", lane.state))

    monkeypatch.setattr(runner.lanes, "append", append)
    monkeypatch.setattr(runner.lanes, "save", save)
    return order


def test_cancel_acks_are_written_before_the_stopped_record(runner, monkeypatch):
    """Item 19 (R7): a host reading the record never sees stopped/stop_requested while the
    cancelled deliveries are still waiting."""
    _box(runner)
    runner.start("X-1")                                   # requested
    runner.send("X-1", "do this")
    order = _spy_order(runner, monkeypatch)
    assert runner.stop("X-1", note="owner").state == "stopped"
    assert order.index("ack") < order.index(("save", "stopped"))

    runner.lanes.save(Lane(item_id="X-2", host="laptop", cwd="C:/p", state="running"))
    runner.send("X-2", "do that")
    order.clear()
    assert runner.stop("X-2", note="owner").state == "stop_requested"
    assert order.index("ack") < order.index(("save", "stop_requested"))

    record = asdict(Lane(item_id="X-3", host="laptop", cwd="C:/p", session_id="s", state="idle"))
    runner.mirror_lane("laptop", record)
    runner.stop("X-3", note="owner")
    runner.send("X-3", "while stopping")
    order.clear()
    assert runner.mirror_lane("laptop", {**record, "state": "stopped"}).state == "stopped"
    assert order.index("ack") < order.index(("save", "stopped"))


def test_late_host_ack_after_cancel_is_not_kept(runner):
    """Item 21: a host ack for a delivery the box already cancelled is dropped; one for a
    delivery nobody acked yet is kept."""
    _box(runner)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/p", state="running"))
    d1 = runner.send("X-1", "one")
    runner.stop("X-1", note="owner")                      # stop_requested: d1 cancelled
    assert runner.mirror_transcript("laptop", "X-1", [{"kind": "delivered", "ref": d1["id"]}]) == (0, {})
    acks = [e for e in runner.lanes.transcript("X-1")
            if e["kind"] == "delivered" and e.get("ref") == d1["id"]]
    assert len(acks) == 1 and acks[0]["error"] == "cancelled"
    d2 = runner.send("X-1", "two")
    assert runner.mirror_transcript("laptop", "X-1", [{"kind": "delivered", "ref": d2["id"]}]) == (1, {})


def test_stopped_record_of_an_unlinked_host_does_not_block(runner, created, tmp_path):
    runner.lanes.save(Lane(item_id="X-1", host="old-role", cwd=(tmp_path / "proj").as_posix(),
                           session_id="s-old", state="stopped"))
    assert runner.is_offline("X-1") is False
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    lane = runner.lanes.get("X-1")
    assert lane.host == runner.cfg.host_role and lane.session_id != "s-old"
    assert len(created) == 1


def test_handoff_item_without_project_is_refused(runner):
    runner.store.save(Item(id="X-9", kind="task", state="open", title="loose"))
    with pytest.raises(LaneError, match="^item has no project$"):
        runner.handoff("X-9", to="vps")


def test_runner_stamps_run_and_seq(runner, created):
    """D9: the runner mints ``Lane.run`` at every start and stamps its own lane's entries with
    ``run`` and ``seq`` 1..n; a restart mints a new run whose counter starts again at 1."""
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    run1 = runner.lanes.get("X-1").run
    assert isinstance(run1, str) and len(run1) == 12
    runner.stop("X-1")
    runner.send("X-1", "more")
    wait(lambda: _state(runner, "X-1") == "idle")
    run2 = runner.lanes.get("X-1").run
    assert run2 and run2 != run1
    transcript = runner.lanes.transcript("X-1")
    assert all(e.get("run") in (run1, run2) for e in transcript)
    for run in (run1, run2):
        seqs = [e["seq"] for e in transcript if e.get("run") == run]
        assert seqs and seqs == list(range(1, len(seqs) + 1))
    assert runner.lanes.last_seq("X-1") == {
        run: max(e["seq"] for e in transcript if e["run"] == run) for run in (run1, run2)}


def test_box_minted_entries_of_a_remote_lane_carry_no_seq(runner):
    _box(runner)
    runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/p", state="idle", run="r" * 12))
    sent = runner.send("X-1", "hi")
    assert "seq" not in sent and "run" not in sent
    appended, last = runner.mirror_transcript("laptop", "X-1", [
        {"kind": "text", "text": "a", "run": "r" * 12, "seq": 1},
        {"kind": "text", "text": "b", "run": "r" * 12, "seq": 2}])
    assert (appended, last) == (2, {"r" * 12: 2})
    assert runner.mirror_transcript("laptop", "X-1", [
        {"kind": "text", "text": "a", "run": "r" * 12, "seq": 1}]) == (0, {"r" * 12: 2})


# -- v0.12.0 D3 (spec G7, R10): grade_rubric, the one retry turn, the wrap-up ask, the mirror ----------

def _open_rubric():
    return [{"id": "r1", "text": "a log line in docs/log/engine.md", "met": True, "evidence": "abc123"},
            {"id": "r2", "text": "branch pushed", "met": None, "evidence": ""}]


def _results(runner, item_id="X-1"):
    return [e for e in runner.lanes.transcript(item_id) if e["kind"] == "result"]


RETRY_SCRIPT = {0: [init("sess-1"), said("Wrote the log.\nDone: x"), result("sess-1")],
                1: [said("Done: x"), result("sess-1")]}


@pytest.mark.parametrize("script", [RETRY_SCRIPT])
def test_retry_turn_sent_once(runner, created):
    runner.store.set_extra("X-1", {"rubric": _open_rubric()}, by="dragonos")
    runner.start("X-1")
    wait(lambda: len(_results(runner)) == 2 and _state(runner, "X-1") == "idle")
    time.sleep(0.3)   # a second retry, if any, would be sent by now
    client = created[0]
    assert len(client.queries) == 2                 # the start prompt and exactly one retry
    retry = client.queries[1]
    assert "r2: branch pushed" in retry and "r1:" not in retry and "grade_rubric" in retry
    owner = [e for e in runner.lanes.transcript("X-1") if e["kind"] == "owner"]
    assert owner[-1]["role"] == "context" and owner[-1]["text"] == retry


@pytest.mark.parametrize("script", [RETRY_SCRIPT])
def test_retry_turn_off_and_without_rubric(runner, created):
    runner.cfg.rubric_retries = 0
    runner.store.set_extra("X-1", {"rubric": _open_rubric()}, by="dragonos")
    runner.start("X-1")
    wait(lambda: _results(runner, "X-1") and _state(runner, "X-1") == "idle")
    time.sleep(0.3)
    runner.stop("X-1")                               # one plain folder: one lane at a time
    runner.cfg.rubric_retries = 1
    runner.start("X-2")                              # no rubric: as today
    wait(lambda: _results(runner, "X-2") and _state(runner, "X-2") == "idle")
    time.sleep(0.3)
    assert [len(c.queries) for c in created] == [1, 1]


def test_grade_rubric_requires_evidence(runner, monkeypatch):
    from dragonos.lanes import lanetools
    seen = {}
    real = lanetools.create_sdk_mcp_server

    def spy(name, version="1.0.0", tools=None):
        seen["tools"] = tools
        return real(name, version, tools)

    monkeypatch.setattr(lanetools, "create_sdk_mcp_server", spy)
    graded = [dict(c, met=None, evidence="") for c in _open_rubric()]
    runner.store.set_extra("X-1", {"rubric": graded}, by="dragonos")
    runner._lane_server("X-1", "/x")
    tool = next(t for t in seen["tools"] if t.name == "grade_rubric")

    def call(args):
        return asyncio.run(tool.handler(args))["content"][0]["text"]

    lines = len(runner.store.ledger_tail(1000))
    assert call({"results": [{"id": "r1", "met": True, "evidence": " "}]}).startswith("error: r1: met needs")
    assert call({"results": [{"id": "r7", "met": False}]}).startswith("error: unknown criterion")
    assert runner.store.get("X-1").extra["rubric"] == graded and len(runner.store.ledger_tail(1000)) == lines
    out = call({"results": [{"id": "r1", "met": True, "evidence": "abc123 docs/log/engine.md:4"},
                            {"id": "r2", "met": False, "evidence": ""}]})
    assert out == "rubric saved; open: r2"
    rub = runner.store.get("X-1").extra["rubric"]
    assert rub[0]["met"] is True and rub[0]["evidence"] == "abc123 docs/log/engine.md:4"
    assert rub[1]["met"] is False
    new = runner.store.ledger_tail(1000)[lines:]
    assert len(new) == 1 and "X-1" in new[0] and "rubric" in new[0]     # one ledger line
    assert call({"results": [{"id": "r2", "met": True, "evidence": "pushed 0f0f0f"}]}) \
        == "rubric saved; every criterion met"


def test_wrapup_asks_to_grade_when_open():
    from dragonos.lanes.runner import WRAPUP_TEXT, wrapup_text
    assert wrapup_text("X-1", []) == WRAPUP_TEXT.replace("<id>", "X-1")
    text = wrapup_text("X-1", ["r2"])
    assert text.startswith(WRAPUP_TEXT.replace("<id>", "X-1")) and "grade_rubric" in text and "r2" in text


def test_mirror_extra_rubric_grades_only(runner):
    runner.store.set_extra("X-1", {"rubric": [dict(c, met=None, evidence="") for c in _open_rubric()]},
                           by="dragonos")
    runner._mirror_extra("laptop", "X-1", {"rubric": _open_rubric()})
    assert runner.store.get("X-1").extra["rubric"] == _open_rubric()   # a host's grades land
    changed = [dict(c, text="something else") for c in _open_rubric()]
    runner._mirror_extra("laptop", "X-1", {"rubric": changed})
    assert runner.store.get("X-1").extra["rubric"] == _open_rubric()   # never new criteria
    runner._mirror_extra("laptop", "X-2", {"rubric": _open_rubric()})
    assert "rubric" not in runner.store.get("X-2").extra                # nor a rubric where none was


# -- v0.12.0 D6: per-project usage ceiling (API-equivalent), off by default ------------------------
def _ceiling(runner, value, slug="p"):
    project = runner.store.get_project(slug)
    project.usage_ceiling_day = value
    runner.store.save_project(project)


def _test_clock(monkeypatch, stamp="2026-11-05T10:00:00"):
    """The process clock (cfg.timezone) at ``stamp``, local wall time in a fixed UTC-5 zone."""
    import datetime as dt

    from dragonos import clock
    now = [dt.datetime.fromisoformat(stamp).replace(tzinfo=dt.timezone(dt.timedelta(hours=-5)))]
    monkeypatch.setattr(clock, "now", lambda name=None: now[0])
    return now


def test_start_refused_at_ceiling(runner, created, monkeypatch):
    _test_clock(monkeypatch)
    _ceiling(runner, 0.05)
    runner.lanes.add_usage("p", 0.05)
    with pytest.raises(LaneBudget) as e:
        runner.start("X-1")
    assert str(e.value) == "usage ceiling $0.05 reached for p today"
    assert created == [] and runner.lanes.starts_today("laptop") == 0
    assert runner.view("X-1")["usage"] == {"today": 0.05, "ceiling": 0.05}


USAGE_TURNS = {0: [init("sess-1"), said("Hello"), result("sess-1", cost=0.06)],
               1: [said("Wrapping up"), result("sess-1", cost=0.01)]}


@pytest.mark.parametrize("script", [USAGE_TURNS])
def test_crossing_mid_lane_stops_after_one_wrapup(runner, created, tmp_path, git_env, monkeypatch):
    _test_clock(monkeypatch)
    origin, work = _origin_project(runner, tmp_path)
    _ceiling(runner, 0.05)
    calls = []
    real_stop = runner._stop

    async def spy(item_id, note):
        calls.append((item_id, note))
        return await real_stop(item_id, note)
    monkeypatch.setattr(runner, "_stop", spy)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "stopped")
    wait(lambda: runner.live_ids() == [])
    assert calls == [("X-1", "usage ceiling $0.05 reached")]
    assert created[0].queries[1:] == [_wrapup()]   # one wrap-up turn, then the stop goes on
    assert runner.lanes.usage_today("p")[0] == pytest.approx(0.07)
    stops = [ln for ln in runner.store.ledger_tail(20) if "lane stopped" in ln]
    assert len(stops) == 1 and "lane stopped: usage ceiling $0.05 reached" in stops[0]
    assert _remote_head(origin) == _git(work, "rev-parse", "dragon/X-1")   # the normal stop path
    with pytest.raises(LaneBudget, match=r"^usage ceiling \$0\.05 reached for p today$"):
        runner.start("X-2")


def test_day_rolls_at_local_midnight(runner, created, monkeypatch):
    import datetime as dt
    now = _test_clock(monkeypatch, "2026-11-05T23:59:00")
    _ceiling(runner, 0.05)
    runner.lanes.add_usage("p", 0.05)
    with pytest.raises(LaneBudget):
        runner.start("X-1")
    now[0] = now[0] + dt.timedelta(minutes=2)   # local midnight passed (still 2026-11-06 04:01 UTC)
    assert runner.lanes.usage_today("p") == (0.0, 0, 0)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert len(created) == 1


def test_yesterdays_usage_file_is_zero_today(runner, created, monkeypatch):
    _test_clock(monkeypatch)
    _ceiling(runner, 0.05)
    runner.lanes.root.mkdir(parents=True, exist_ok=True)
    (runner.lanes.root / "usage.yml").write_text(
        "date: '2026-11-04'\nprojects:\n  p: {usd: 9.0, results: 3, unknown: 0}\n", encoding="utf-8")
    assert runner.lanes.usage_today("p") == (0.0, 0, 0)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")


@pytest.mark.parametrize("script", [{0: [init("sess-1"), result("sess-1", cost=5.0)]}])
def test_zero_is_off(runner, created, monkeypatch):
    _test_clock(monkeypatch)
    runner.lanes.add_usage("p", 100.0)
    runner.start("X-1")   # no ceiling anywhere: the default is 0 = off
    wait(lambda: _state(runner, "X-1") == "idle")
    runner.stop("X-1", note="owner")
    runner.cfg.usage_ceiling_day = 0.05   # a host default ...
    _ceiling(runner, 0.0)                 # ... the project turns off
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert runner.live_ids() == ["X-1"]
    assert runner.view("X-1")["usage"]["ceiling"] == 0.0


@pytest.mark.parametrize("script", [{0: [init("sess-1"), result("sess-1", cost=None)],
                                     1: [result("sess-1", cost=0.0)]}])
def test_missing_cost_never_trips(runner, created, monkeypatch):
    """Review Focus 4: a result without a figure (None) or with 0 never refuses or stops a lane."""
    _test_clock(monkeypatch)
    _ceiling(runner, 0.05)
    calls = []
    real_stop = runner._stop

    async def spy(item_id, note):
        calls.append(note)
        return await real_stop(item_id, note)
    monkeypatch.setattr(runner, "_stop", spy)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert runner.lanes.usage_today("p") == (0.0, 0, 1)
    runner.send("X-1", "more")
    # the usage file is written before lane.yml says idle (same message): wait for both
    wait(lambda: runner.lanes.usage_today("p")[1] == 1 and _state(runner, "X-1") == "idle")
    assert calls == []
    assert runner.lanes.usage_today("p") == (0.0, 1, 1)


def test_mirrored_results_count_once(runner):
    _box(runner)
    entry = {"kind": "result", "num_turns": 1, "cost_usd": 0.02, "run": "r1", "seq": 1,
             "t": "2026-11-05T15:00:00Z"}
    assert runner.mirror_transcript("laptop", "X-1", [dict(entry)])[0] == 1
    assert runner.mirror_transcript("laptop", "X-1", [dict(entry)])[0] == 0   # the D9 duplicate
    usd, results, unknown = runner.lanes.usage_today("p")
    assert (usd, results, unknown) == (pytest.approx(0.02), 1, 0)
    runner.mirror_transcript("laptop", "X-1", [{**entry, "seq": 2, "cost_usd": None}])
    assert runner.lanes.usage_today("p")[1:] == (1, 1)


RUNNING_TOTALS = {0: [init("sess-1"), result("sess-1", cost=0.02)],
                  1: [result("sess-1", cost=0.05)],
                  2: [result("sess-1", cost=0.09)]}


@pytest.mark.parametrize("script", [RUNNING_TOTALS])
def test_running_totals_count_their_increase(runner, created, monkeypatch):
    """Final review Important 1: ``total_cost_usd`` is the connection's running total, so each
    result adds only its increase over the last one of the session (0.02, 0.05, 0.09 -> 0.09)."""
    _test_clock(monkeypatch)
    runner.start("X-1")
    wait(lambda: runner.lanes.usage_today("p")[1] == 1)
    runner.send("X-1", "more")
    wait(lambda: runner.lanes.usage_today("p")[1] == 2)
    runner.send("X-1", "more")
    wait(lambda: runner.lanes.usage_today("p")[1] == 3)
    assert runner.lanes.usage_today("p")[0] == pytest.approx(0.09)
    wait(lambda: runner.lanes.get("X-1").cost_usd == pytest.approx(0.09))


@pytest.mark.parametrize("script", [[{0: [init("sess-1"), result("sess-1", cost=0.05)]},
                                     {0: [result("sess-1", cost=0.08)]}]])
def test_resumed_session_counts_only_its_increase(runner, created, monkeypatch):
    """Re-review I1: the CLI restores a session's cost on ``--resume``, so the first result after a
    resume reports the earlier total plus the new turn (0.05 then 0.08 -> 0.08, not 0.13)."""
    _test_clock(monkeypatch)
    runner.start("X-1")
    wait(lambda: runner.lanes.usage_today("p")[1] == 1)
    runner.stop("X-1", note="owner")
    runner.send("X-1", "more")
    assert created[1].options["resume"] == "sess-1"
    wait(lambda: runner.lanes.usage_today("p")[1] == 2)
    assert runner.lanes.usage_today("p")[0] == pytest.approx(0.08)
    wait(lambda: runner.lanes.get("X-1").cost_usd == pytest.approx(0.08))


def test_mirrored_resumed_session_counts_only_its_increase(runner):
    """Re-review I1 on the box: a host's resumed session is a new run with the same session_id; its first
    total carries the restored cost, and the rebuild after a box restart follows the same rule."""
    _box(runner)
    base = {"kind": "result", "num_turns": 1, "session_id": "s-1", "t": "2026-11-05T15:00:00Z"}
    runner.mirror_transcript("laptop", "X-1", [{**base, "run": "r1", "seq": 1, "cost_usd": 0.05}])
    runner.mirror_transcript("laptop", "X-1", [{**base, "run": "r2", "seq": 1, "cost_usd": 0.08}])
    assert runner.lanes.usage_today("p")[0] == pytest.approx(0.08)
    runner._usage_bases.clear()   # a box restart
    runner.mirror_transcript("laptop", "X-1", [{**base, "run": "r3", "seq": 1, "cost_usd": 0.10}])
    assert runner.lanes.usage_today("p")[0] == pytest.approx(0.10)
    # a restored figure that lags the last result never subtracts: the first total after the resume
    # below the base adds nothing
    runner.mirror_transcript("laptop", "X-1", [{**base, "run": "r4", "seq": 1, "cost_usd": 0.09}])
    assert runner.lanes.usage_today("p")[0] == pytest.approx(0.10)
    # a different session starts from zero
    runner.mirror_transcript("laptop", "X-1", [{**base, "session_id": "s-2", "run": "r5", "seq": 1,
                                                "cost_usd": 0.01}])
    assert runner.lanes.usage_today("p")[0] == pytest.approx(0.11)


def test_running_total_drop_is_a_reset(runner):
    """A total below the last one is a reset (a fresh connection or a cleared conversation): the
    new value counts whole."""
    from dragonos.lanes.runner import _usage_delta
    assert _usage_delta(0.0, 0.02) == (pytest.approx(0.02), 0.02)
    assert _usage_delta(0.02, 0.05) == (pytest.approx(0.03), 0.05)
    assert _usage_delta(0.09, 0.01) == (0.01, 0.01)
    assert _usage_delta(0.09, None) == (None, 0.09)
    assert _usage_delta(0.09, True) == (None, 0.09)


def test_mirrored_running_totals_count_their_increase(runner):
    _box(runner)
    base = {"kind": "result", "num_turns": 1, "run": "r1", "t": "2026-11-05T15:00:00Z"}
    for seq, total in ((1, 0.02), (2, 0.05), (3, 0.09)):
        runner.mirror_transcript("laptop", "X-1", [{**base, "seq": seq, "cost_usd": total}])
    assert runner.lanes.usage_today("p")[:2] == (pytest.approx(0.09), 3)
    runner.mirror_transcript("laptop", "X-1", [{**base, "seq": 3, "cost_usd": 0.09}])   # duplicate
    assert runner.lanes.usage_today("p")[:2] == (pytest.approx(0.09), 3)
    runner.mirror_transcript("laptop", "X-1", [{**base, "run": "r2", "seq": 1, "cost_usd": 0.03}])
    assert runner.lanes.usage_today("p")[0] == pytest.approx(0.12)   # a new run starts at zero
    runner._usage_bases.clear()   # a box restart: the base comes back from the transcript
    runner.mirror_transcript("laptop", "X-1", [{**base, "seq": 4, "cost_usd": 0.10}])
    assert runner.lanes.usage_today("p")[0] == pytest.approx(0.13)


def test_host_usage_for_the_slugs_in_work(runner):
    _box(runner)
    _ceiling(runner, 0.05)
    runner.lanes.add_usage("p", 0.02)
    assert runner.host_usage([]) == {}
    work = [{"item_id": "X-1", "action": "start"}, {"item_id": "X-2", "action": "stop"}]
    assert runner.host_usage(work) == {"p": {"today": 0.02, "ceiling": 0.05}}


def test_box_figure_refuses_and_takes_the_box_ceiling(runner, created):
    """The laptop lane host hands the runner the box's figure: the larger today, the box's ceiling."""
    runner.usage_view = lambda slug: {"today": 0.05, "ceiling": 0.05} if slug == "p" else None
    with pytest.raises(LaneBudget, match=r"^usage ceiling \$0\.05 reached for p today$"):
        runner.start("X-1")
    runner.usage_view = lambda slug: {"today": 0.01, "ceiling": 0.0}   # the box says off
    _ceiling(runner, 0.01)
    runner.lanes.add_usage("p", 0.02)
    runner.start("X-1")
    wait(lambda: _state(runner, "X-1") == "idle")
    assert created


def test_orchestrator_exempt(runner):
    from dragonos.lanes.records import ORCHESTRATOR_ID
    runner.cfg.usage_ceiling_day = 0.05
    runner.lanes.add_usage("p", 1.0)
    runner._check_budget(ORCHESTRATOR_ID, None)   # no project: no usage ceiling (tick_ceiling stays)
    assert runner.view(ORCHESTRATOR_ID)["usage"] is None
    with pytest.raises(LaneBudget, match="usage ceiling"):
        runner.start("X-1")
