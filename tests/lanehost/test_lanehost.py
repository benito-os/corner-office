import threading
from concurrent.futures import Future
import time
from dataclasses import asdict
from types import SimpleNamespace

import pytest
from claude_agent_sdk import PermissionResultAllow

from dragonos.config import Config
from dragonos.lanehost.client import BoxClient, BoxError
from dragonos.lanehost.hoststore import HostStore, MirroredLaneStore
from dragonos.lanehost.main import LaneHost
from dragonos.lanehost.mirror import Mirror
from dragonos.lanes.records import Lane, Prompt
from dragonos.lanes.runner import Runner
from lanes.fake import init, make_factory, result, said

from .fake_box import TOKEN


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


@pytest.fixture
def script():
    return {0: [init("sess-1"), said("Hello"), result("sess-1")]}


@pytest.fixture
def host(fake_box, tmp_path, script):
    proj = tmp_path / "proj"
    proj.mkdir()
    fake_box.add_project("p", {"laptop": proj.as_posix(), "vps": "/home/dragonos/repos/p"})
    fake_box.add_item("X-1")
    created: list = []
    sleeps: list = []

    def runner_factory(store, cfg, *, lanes):
        return Runner(store, cfg, lanes=lanes, client_factory=make_factory(script, created))

    cfg = Config(store=tmp_path / "unused-store", host_role="vps", lane_hosts=["vps"],
                 remote_lane_hosts=["laptop"], orchestrator=True, desk_url=fake_box.url)
    lh = LaneHost(cfg, BoxClient(fake_box.url, TOKEN, timeout=5), root=tmp_path / "cfg",
                  runner_factory=runner_factory, sleep=sleeps.append)
    lh.start()
    try:
        yield SimpleNamespace(lh=lh, box=fake_box, created=created, proj=proj, sleeps=sleeps,
                              root=tmp_path / "cfg")
    finally:
        lh.close(timeout=1)


def _local_state(h, item_id="X-1"):
    lane = h.lh.lanes.get(item_id)
    return lane.state if lane else None


def _box_state(h, item_id="X-1"):
    h.lh.mirror.flush()
    lane = h.box.lanes.get(item_id)
    return lane.get("state") if lane else None


def test_runner_config_is_forced(host):
    cfg = host.lh.runner.cfg
    assert (cfg.orchestrator, cfg.host_role, cfg.lane_hosts, cfg.remote_lane_hosts) \
        == (False, "laptop", ["laptop"], [])
    assert host.lh.lanes.root == host.root / "lanes"


def test_start_work_runs_lane_and_mirrors(host):
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    assert host.lh.poll_once(wait=0) == 1
    wait(lambda: _local_state(host) == "idle")
    wait(lambda: _box_state(host) == "idle")
    puts = [e[2] for e in host.box.events("PUT")]
    assert any(p["state"] == "running" for p in puts)
    assert all(p["host"] == "laptop" and p["cwd"] == host.proj.as_posix() for p in puts)
    assert host.created[0].options["cwd"] == host.proj.as_posix()
    kinds = [e["kind"] for e in host.box.transcripts["X-1"]]
    assert kinds[:2] == ["note", "owner"] and "result" in kinds   # note: no git (plain dir)


def test_start_failure_mirrors_stopped_record(host):
    host.box.add_item("X-2", project="q")   # no such project on the box or under roots
    host.box.work = [{"item_id": "X-2", "action": "start"}]
    assert host.lh.poll_once(wait=0) == 1
    assert _box_state(host, "X-2") == "stopped"
    notes = [e["text"] for e in host.box.transcripts["X-2"] if e["kind"] == "note"]
    assert notes and "project not found: q" in notes[0]


def test_laptop_host_uses_box_figure(host):
    """v0.12.0 D6: the box's usage figure for the project refuses the start with the box's text."""
    host.box.usage = {"p": {"today": 0.05, "ceiling": 0.05}}
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    assert host.lh.poll_once(wait=0) == 1
    assert _box_state(host) == "stopped" and host.created == []
    notes = [e["text"] for e in host.box.transcripts["X-1"] if e["kind"] == "note"]
    assert notes == ["lane start failed: usage ceiling $0.05 reached for p today"]
    host.box.usage = {"p": {"today": 0.01, "ceiling": 0.05}}   # a later figure below the ceiling
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    assert host.lh.poll_once(wait=0) == 1
    wait(lambda: _box_state(host) == "idle")
    assert len(host.created) == 1


def test_box_client_work_keeps_the_usage(fake_box):
    client = BoxClient(fake_box.url, TOKEN, timeout=5)
    assert client.work(0) == [] and client.usage == {}
    fake_box.usage = {"p": {"today": 0.5, "ceiling": 1.0}, "bad": "x", "q": {"today": "1"}}
    assert client.work(0) == []
    assert client.usage == {"p": {"today": 0.5, "ceiling": 1.0}}


def test_start_waits_out_a_box_hiccup(host):
    host.box.fail("GET", "/api/items/X-1", 503)   # the item read during the start fails once
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    assert host.lh.poll_once(wait=0) == 1
    host.lh.mirror.flush()
    assert host.box.events("PUT") == [] and "X-1" not in host.box.transcripts
    assert host.box.ledger == [] and host.lh.stalled is True
    host.box.work = [{"item_id": "X-1", "action": "start"}]   # the box hands it out again
    assert host.lh.poll_once(wait=0) == 1
    wait(lambda: _box_state(host) == "idle")
    assert len(host.created) == 1


def test_lost_ack_is_sent_again(host):
    host.box.fail("POST", "/api/lanes/X-1/transcript", 409)   # the first ack is refused, dropped
    ref = "c" * 32
    work = [{"item_id": "X-1", "action": "deliver", "entries": [
        {"kind": "delivery", "id": ref, "type": "reply", "prompt_id": "gone",
         "decision": "allow", "text": ""}]}]
    host.box.work = list(work)
    host.lh.poll_once(wait=0)
    assert "X-1" not in host.box.transcripts
    host.box.work = list(work)   # still undelivered on the box
    host.lh.poll_once(wait=0)
    acks = [e for e in host.box.transcripts["X-1"] if e["kind"] == "delivered"]
    assert acks == [{"kind": "delivered", "ref": ref, "error": "no pending prompt"}]
    host.lh.poll_once(wait=0)   # an ack still queued is not queued twice
    assert len([e for e in host.box.transcripts["X-1"] if e["kind"] == "delivered"]) == 1


def test_stalled_work_sleeps_instead_of_spinning(host):
    host.box.keep_work = True
    host.box.work = [{"item_id": "X-1", "action": "deliver", "entries": [
        {"kind": "delivery", "id": "d" * 32, "type": "reply", "prompt_id": "gone",
         "decision": "allow", "text": ""}]}]
    host.box.fail("POST", "/api/lanes/X-1/transcript", 503, times=1000)   # acks cannot go out
    stop = threading.Event()
    polls = {"n": 0}
    real = host.lh.poll_once

    def poll_once(wait=25):
        polls["n"] += 1
        if polls["n"] >= 20:   # a spinning loop ends here rather than hang the test
            stop.set()
        return real(wait=0)

    def sleep(seconds):
        host.sleeps.append(seconds)
        if len(host.sleeps) == 2:
            stop.set()

    host.lh.poll_once, host.lh.sleep = poll_once, sleep
    host.lh.run(stop)
    assert host.sleeps == [5, 5] and polls["n"] == 2


def _pending(h):
    lane = h.lh.lanes.get("X-1")
    return lane.pending if lane else None


@pytest.mark.parametrize("script", [
    {0: [init("sess-1"), ("permission", "Bash", {"command": "ls"}), said("ok"), result("sess-1")]}])
def test_deliver_reply_answers_pending_prompt(host):
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    host.lh.poll_once(wait=0)
    wait(lambda: _pending(host) is not None)
    prompt = _pending(host)
    # the box hears the pending prompt before the idle state report: wait for the state
    wait(lambda: _box_state(host) == "idle")
    assert host.box.lanes["X-1"]["pending"]["id"] == prompt.id
    ref = "a" * 32
    host.box.work = [{"item_id": "X-1", "action": "deliver", "entries": [
        {"kind": "delivery", "id": ref, "type": "reply", "prompt_id": prompt.id,
         "decision": "allow", "text": "", "t": "2026-10-29T00:00:00Z"}]}]
    assert host.lh.poll_once(wait=0) == 1
    wait(lambda: host.created[0].permission_results)
    assert isinstance(host.created[0].permission_results[0], PermissionResultAllow)
    host.lh.mirror.flush()
    acks = [e for e in host.box.transcripts["X-1"] if e["kind"] == "delivered"]
    assert acks == [{"kind": "delivered", "ref": ref}]
    # The same delivery seen again (the ack not yet on the box) is not applied twice.
    host.box.work = [{"item_id": "X-1", "action": "deliver", "entries": [
        {"kind": "delivery", "id": ref, "type": "reply", "prompt_id": prompt.id,
         "decision": "allow", "text": ""}]}]
    host.lh.poll_once(wait=0)
    host.lh.mirror.flush()
    # Acked again (harmless on the box), never answered again.
    acks = [e for e in host.box.transcripts["X-1"] if e["kind"] == "delivered"]
    assert acks == [{"kind": "delivered", "ref": ref}] * 2
    assert len(host.created[0].permission_results) == 1
    assert len([e for e in host.box.transcripts["X-1"] if e["kind"] == "answer"]) == 1


def test_deliver_error_is_acked_with_error(host):
    ref = "b" * 32
    host.box.work = [{"item_id": "X-1", "action": "deliver", "entries": [
        {"kind": "delivery", "id": ref, "type": "reply", "prompt_id": "gone",
         "decision": "allow", "text": ""}]}]
    assert host.lh.poll_once(wait=0) == 1
    host.lh.mirror.flush()
    (ack,) = [e for e in host.box.transcripts["X-1"] if e["kind"] == "delivered"]
    assert ack["ref"] == ref and ack["error"] == "no pending prompt"


def test_deliver_send_and_old_queued_entry(host):
    host.box.work = [{"item_id": "X-1", "action": "deliver", "entries": [
        {"kind": "queued", "text": "hello", "t": "2026-10-28T10:00:00Z"}]}]
    assert host.lh.poll_once(wait=0) == 1
    wait(lambda: host.created and host.created[0].queries[-1:] == ["hello"])
    host.lh.mirror.flush()
    acks = [e for e in host.box.transcripts["X-1"] if e["kind"] == "delivered"]
    assert acks == [{"kind": "delivered", "ref": "2026-10-28T10:00:00Z"}]


def test_stop_work_stops_lane(host):
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    host.lh.poll_once(wait=0)
    wait(lambda: _local_state(host) == "idle")
    host.box.work = [{"item_id": "X-1", "action": "stop"}]
    assert host.lh.poll_once(wait=0) == 1
    wait(lambda: _local_state(host) == "stopped" and host.lh.runner.live_ids() == [])
    wait(lambda: _box_state(host) == "stopped")
    wait(lambda: ("X-1", "lane stopped: owner") in host.box.ledger)


def test_slow_stop_does_not_block_the_poll(host, monkeypatch):
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    host.lh.poll_once(wait=0)
    wait(lambda: _local_state(host) == "idle")
    release, calls = threading.Event(), []
    real_stop = host.lh.runner.stop

    def slow_stop(item_id, *, note="idle"):
        calls.append(item_id)
        assert release.wait(10)
        return real_stop(item_id, note=note)

    monkeypatch.setattr(host.lh.runner, "stop", slow_stop)
    host.box.work = [{"item_id": "X-1", "action": "stop"}]
    host.box.keep_work = True   # the box hands the stop out until the stopped record lands
    began = time.monotonic()
    assert host.lh.poll_once(wait=0) == 1
    assert host.lh.poll_once(wait=0) == 1           # the same stop again: a no-op while it runs
    assert time.monotonic() - began < 2
    wait(lambda: calls == ["X-1"])
    time.sleep(0.1)
    assert calls == ["X-1"] and host.lh.stalled     # nothing new: run() would wait, not spin
    release.set()
    host.box.keep_work = False
    wait(lambda: _local_state(host) == "stopped")
    wait(lambda: _box_state(host) == "stopped")
    wait(lambda: "X-1" not in host.lh._stops)       # the finished thread is dropped


def test_start_and_deliver_wait_while_the_items_stop_runs(host, monkeypatch):
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    host.lh.poll_once(wait=0)
    wait(lambda: _local_state(host) == "idle")
    release = threading.Event()
    real_stop = host.lh.runner.stop

    def slow_stop(item_id, *, note="idle"):
        assert release.wait(10)
        return real_stop(item_id, note=note)

    monkeypatch.setattr(host.lh.runner, "stop", slow_stop)
    host.box.work = [{"item_id": "X-1", "action": "stop"}]
    host.lh.poll_once(wait=0)
    later = [{"item_id": "X-1", "action": "deliver", "entries": [
                 {"id": "d-1", "type": "send", "text": "after"}]},
             {"item_id": "X-1", "action": "start"}]
    host.box.work = list(later)
    began = time.monotonic()
    assert host.lh.poll_once(wait=0) == 2
    assert time.monotonic() - began < 2 and host.lh.stalled
    host.lh.mirror.flush()
    assert not any(e["kind"] == "delivered" for e in host.box.transcripts.get("X-1", []))
    assert len(host.created) == 1
    release.set()
    wait(lambda: "X-1" not in host.lh._stops)
    host.box.work = list(later)                     # the box hands them out again
    host.lh.poll_once(wait=0)
    wait(lambda: len(host.created) == 2 and host.created[1].queries[-1:] == ["after"])
    host.lh.mirror.flush()
    acks = [e for e in host.box.transcripts["X-1"] if e["kind"] == "delivered"]
    assert acks == [{"kind": "delivered", "ref": "d-1"}]


def test_host_acks_stop_before_deliver_in_one_batch(host):
    """Deliver-before-stop (Plan 5a): a deliver and a stop for one lane in the same batch: the stop
    is handled (its stopped record goes to the box) and the deliver is dropped, not acked."""
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    host.lh.poll_once(wait=0)
    wait(lambda: _local_state(host) == "idle")
    host.box.work = [{"item_id": "X-1", "action": "deliver", "entries": [
                         {"id": "d-9", "type": "send", "text": "too late"}]},
                     {"item_id": "X-1", "action": "stop"}]
    assert host.lh.poll_once(wait=0) == 2
    wait(lambda: _local_state(host) == "stopped" and host.lh.runner.live_ids() == [])
    wait(lambda: _box_state(host) == "stopped")
    host.lh.mirror.flush()
    assert not any(e["kind"] == "delivered" for e in host.box.transcripts.get("X-1", []))
    assert "too late" not in host.created[0].queries
    assert len(host.created) == 1


def test_stop_work_without_local_lane(host):
    host.box.lanes["X-1"] = {"item_id": "X-1", "host": "laptop", "cwd": "",
                             "state": "stop_requested"}
    host.box.work = [{"item_id": "X-1", "action": "stop"}]
    host.lh.poll_once(wait=0)
    assert _box_state(host) == "stopped"


def test_backoff_60_s_after_five_failures(host):
    host.box.down = True
    stop = threading.Event()

    def sleep(seconds):
        host.sleeps.append(seconds)
        if len(host.sleeps) == 5:
            stop.set()

    host.lh.sleep = sleep
    assert host.lh.run(stop) == 0
    assert host.sleeps == [5, 5, 5, 5, 60]


def test_success_resets_backoff_and_fetches_backup_once_a_day(host):
    days = iter(["2026-10-29", "2026-10-29", "2026-10-30"])
    host.lh.today = lambda: next(days)
    host.box.backup = ("2026-10-28", b"db")
    stop = threading.Event()
    calls = {"n": 0}
    real = host.lh.poll_once

    def poll_once(wait=25):
        calls["n"] += 1
        if calls["n"] in (2, 4):
            raise BoxError("away")
        if calls["n"] >= 5:
            stop.set()
        return real(wait=0)

    host.lh.poll_once = poll_once
    host.lh.run(stop)
    assert host.sleeps == [5, 5]
    backups = [r for r in host.box.requests if r["path"] == "/api/backups/latest"]
    assert len(backups) == 2   # 2026-10-29 once, 2026-10-30 once
    assert (host.root / "backups" / "store-2026-10-28.db").read_bytes() == b"db"


def test_ledger_goes_to_box(host):
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    host.lh.poll_once(wait=0)
    wait(lambda: _local_state(host) == "idle")
    host.lh.mirror.flush()
    assert ("X-1", "lane started") in host.box.ledger
    assert all(e["kind"] != "ledger" for e in host.box.transcripts["X-1"])


def test_prompt_printed_when_box_away(host, capsys):
    lanes = host.lh.lanes
    lanes.save(Lane(item_id="X-1", host="laptop", cwd=host.proj.as_posix(), state="idle",
                    pending=Prompt(id="p1", kind="permission", created="t", tool="Bash")))
    host.box.add_item("X-2")
    lanes.save(Lane(item_id="X-2", host="laptop", cwd=host.proj.as_posix(), state="idle",
                    pending=Prompt(id="p2", kind="question", created="t",
                                   questions=[{"question": "Ship it?"}])))
    host.box.down = True
    stop = threading.Event()

    def sleep(seconds):
        host.sleeps.append(seconds)
        if len(host.sleeps) == 3:
            stop.set()

    host.lh.sleep = sleep
    host.lh.run(stop)
    out = capsys.readouterr().out
    assert out.count("prompt waiting on the laptop console: X-1 Bash") == 1
    assert out.count("prompt waiting on the laptop console: X-2 Ship it?") == 1


def test_prompt_line_lands_in_lane_host_log(host, capsys):
    """Final review F7: the Task Scheduler entry runs lane-host hidden, so the console prompt line
    also goes to <config dir>/lane-host.log (appended), with the normal log lines."""
    import logging

    from dragonos.cli import _console, _lane_host_log, _unlane_host_log
    path = host.root / "lane-host.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("an earlier run\n", encoding="utf-8")
    handler = _lane_host_log(host.root)
    try:
        host.lh.out = _console(handler)
        host.lh.lanes.save(Lane(item_id="X-1", host="laptop", cwd=host.proj.as_posix(), state="idle",
                                pending=Prompt(id="p1", kind="permission", created="t", tool="Bash")))
        host.box.down = True
        stop = threading.Event()

        def sleep(seconds):
            host.sleeps.append(seconds)
            stop.set()

        host.lh.sleep = sleep
        host.lh.run(stop)
        logging.getLogger("dragonos.lanehost").warning("box away: token=abcdefghijklmnopqrstuvwxyz")
    finally:
        _unlane_host_log(handler)
    text = path.read_text(encoding="utf-8")
    assert text.startswith("an earlier run\n")
    assert text.count("INFO dragonos.lanehost: prompt waiting on the laptop console: X-1 Bash") == 1
    assert "WARNING dragonos.lanehost: box away" in text
    assert "abcdefghijklmnopqrstuvwxyz" not in text   # redacted like serve's log
    assert capsys.readouterr().out.count("prompt waiting on the laptop console: X-1 Bash") == 1
    assert handler not in logging.getLogger("dragonos").handlers


def test_hoststore_reads_item_and_project(fake_box, tmp_path):
    fake_box.add_item("X-1", options=[{"id": "a", "label": "A", "recommended": True}],
                      **{"class": "ops"})
    root = tmp_path / "roots"
    (root / "legacy" / ".git").mkdir(parents=True)
    fake_box.add_project("legacy", {})
    fake_box.add_project("boxonly", {"vps": "/home/dragonos/repos/boxonly"})
    client = BoxClient(fake_box.url, TOKEN, timeout=5)
    store = HostStore(client, tmp_path / "cfg", Mirror(client), roots=[root])
    item = store.get("X-1")
    assert item.klass == "ops" and item.options[0].recommended and item.project == "p"
    with pytest.raises(KeyError):
        store.get("nope")
    legacy = store.get_project("legacy")
    assert legacy.path == (root / "legacy").absolute().as_posix()
    assert legacy.paths["laptop"] == legacy.path and legacy.host == "laptop"
    with pytest.raises(KeyError):
        store.get_project("boxonly")
    with pytest.raises(KeyError):
        store.get_project("missing")
    assert store.bus is None and store.errors == []
    lanes = MirroredLaneStore(store)
    assert lanes.root == tmp_path / "cfg" / "lanes"
    lanes.save(Lane(item_id="X-1", host="laptop", cwd="c", state="idle"))
    lanes.append("X-1", {"kind": "text", "text": "hi"})
    store.ledger("X-1", by="dragonos", note="n")
    assert store.mirror.flush() is True
    assert [e[0] for e in fake_box.events()] == ["PUT", "entry", "ledger"]
    assert asdict(lanes.get("X-1"))["state"] == "idle"


def test_hoststore_reads_placement(fake_box, tmp_path):
    fake_box.add_project("auto", {"laptop": str(tmp_path)}, placement="auto")
    fake_box.add_project("old", {"laptop": str(tmp_path)})       # a pre-5e row: no key
    client = BoxClient(fake_box.url, TOKEN, timeout=5)
    store = HostStore(client, tmp_path / "cfg", Mirror(client))
    assert store.get_project("auto").placement == "auto"
    assert store.get_project("old").placement == "fixed"


def test_poll_passes_configured_capabilities(host):
    host.lh.cfg.capabilities[:] = ["plotter", "browser"]
    host.lh.poll_once(wait=0)
    query = [r for r in host.box.requests if r["path"] == "/api/host/work"][-1]["query"]
    assert query == "wait=0&caps=plotter,browser&sessions=1"   # Task 13: the laptop takes session work too


def test_hoststore_set_extra_queues_an_extra_entry_and_reads_extra(fake_box, tmp_path):
    note = {"branch": "dragon/X-1", "head": "abc", "done": "d", "next": "n", "open": ""}
    fake_box.add_item("X-1", extra={"handoff": note, "needs": ["browser"]})
    client = BoxClient(fake_box.url, TOKEN, timeout=5)
    store = HostStore(client, tmp_path / "cfg", Mirror(client))
    assert store.get("X-1").extra == {"handoff": note, "needs": ["browser"]}
    assert store.set_extra("X-1", {"handoff": note}) is None
    assert store.mirror.flush() is True
    assert fake_box.events() == [("entry", "X-1", {"kind": "extra", "fields": {"handoff": note}})]


# --- Plan 5e final review Issue 5: a start whose git outlives the sync wait --------------------------------
def _slow_git(host, monkeypatch, *, fail_after=False):
    """The runner's first git call waits for the returned event; START_CALL_TIMEOUT is 0.2 s."""
    import subprocess as sp
    from dragonos.lanes import branch
    from dragonos.lanes import runner as runner_mod
    release = threading.Event()

    def run(argv, cwd):
        assert release.wait(20)
        if fail_after:
            raise OSError("git vanished")
        return branch._run(argv, cwd)

    host.lh.runner.git_run = run
    monkeypatch.setattr(runner_mod, "START_CALL_TIMEOUT", 0.2)
    return release


def test_slow_start_mirrors_no_stub_and_its_record_follows(host, monkeypatch):
    release = _slow_git(host, monkeypatch)
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    assert host.lh.poll_once(wait=0) == 1
    host.lh.mirror.flush()
    assert host.box.events("PUT") == []                    # no stub "stopped" for a live start
    assert not any(e.get("kind") == "note" and "lane start failed" in e.get("text", "")
                   for e in host.box.transcripts.get("X-1", []))
    release.set()
    wait(lambda: _box_state(host) == "idle")
    assert len(host.created) == 1


def test_slow_start_that_fails_late_is_reported_then(host, monkeypatch):
    release = _slow_git(host, monkeypatch, fail_after=True)
    host.box.work = [{"item_id": "X-1", "action": "start"}]
    assert host.lh.poll_once(wait=0) == 1
    release.set()
    wait(lambda: _box_state(host) == "stopped")
    notes = [e["text"] for e in host.box.transcripts["X-1"] if e["kind"] == "note"]
    assert notes and "lane start failed: git not runnable: git vanished" in notes[0]
    assert host.created == []


def test_lanehost_defaults_lanes_dir_to_its_root(fake_box, tmp_path):
    """Lane worktrees default to <root>/lanes, beside the lane records (R18); a set one wins."""
    def runner_factory(store, cfg, *, lanes):
        return SimpleNamespace(cfg=cfg)

    def make(cfg):
        return LaneHost(cfg, BoxClient(fake_box.url, TOKEN, timeout=5), root=tmp_path / "cfg",
                        runner_factory=runner_factory)

    base = Config(store=tmp_path / "unused-store", host_role="laptop", desk_url=fake_box.url)
    lh = make(base)
    assert lh.cfg.lanes_dir == tmp_path / "cfg" / "lanes"
    assert lh.runner.cfg.lanes_dir == tmp_path / "cfg" / "lanes"
    assert base.lanes_dir is None                     # the caller's config is not changed
    own = make(Config(store=tmp_path / "unused-store", host_role="laptop", desk_url=fake_box.url,
                      lanes_dir=tmp_path / "elsewhere"))
    assert own.cfg.lanes_dir == tmp_path / "elsewhere"


def test_lane_host_start_sweeps(fake_box, tmp_path):
    """v0.12.1 G2 (R6): the lane host's start sweeps its leftover lane worktrees."""
    seen: list = []

    class Recording(SimpleNamespace):
        def start_thread(self, sweep=False):
            seen.append(sweep)

        def shutdown(self):
            pass

    cfg = Config(store=tmp_path / "unused-store", host_role="laptop", desk_url=fake_box.url)
    lh = LaneHost(cfg, BoxClient(fake_box.url, TOKEN, timeout=5), root=tmp_path / "cfg",
                  runner_factory=lambda store, cfg, *, lanes: Recording(cfg=cfg))
    lh.start()
    try:
        assert seen == [True]
    finally:
        lh.close(timeout=1)


def test_lane_host_log_rotates(tmp_path):
    """lane-host.log rotates at 5 MB, three kept (Plan 5a)."""
    from logging.handlers import RotatingFileHandler

    from dragonos.cli import LANE_HOST_LOG, _lane_host_log, _unlane_host_log
    handler = _lane_host_log(tmp_path)
    try:
        assert isinstance(handler, RotatingFileHandler)
        assert handler.maxBytes == 5 * 1024 * 1024 and handler.backupCount == 3
        assert handler.baseFilename == str((tmp_path / LANE_HOST_LOG).resolve())
    finally:
        _unlane_host_log(handler)


def test_lanehost_replays_mirror_file_on_start(fake_box, tmp_path):
    import json

    from dragonos.lanehost.mirror import MIRROR_FILE

    root = tmp_path / "cfg"
    root.mkdir()
    ops = [{"kind": "put", "item_id": "X-1", "data": {"item_id": "X-1", "state": "idle"}},
           {"kind": "append", "item_id": "X-1", "data": {"kind": "text", "text": "hi"}}]
    (root / MIRROR_FILE).write_text("".join(json.dumps(o) + "\n" for o in ops), encoding="utf-8")
    cfg = Config(store=tmp_path / "unused-store", host_role="laptop", desk_url=fake_box.url)
    lh = LaneHost(cfg, BoxClient(fake_box.url, TOKEN, timeout=5), root=root,
                  runner_factory=lambda store, cfg, *, lanes: SimpleNamespace(cfg=cfg))
    assert lh.mirror.path == root / MIRROR_FILE
    assert lh.mirror.pending() == len(ops)


def test_late_start_failure_report_does_not_block_the_runner_loop(host, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def slow_ledger(item_id, by="dragonos", note=""):
        entered.set()
        assert release.wait(20)

    monkeypatch.setattr(host.lh.store, "ledger", slow_ledger)
    done = Future()
    done.set_exception(OSError("boom"))
    caller = threading.Thread(target=host.lh._late_start, args=("X-1", done), daemon=True)
    caller.start()
    caller.join(2)
    try:
        assert not caller.is_alive()                  # returned while the ledger write is still blocked
        assert entered.wait(5)
    finally:
        release.set()


def test_mirrored_appends_queue_in_seq_order_across_threads(fake_box, tmp_path):
    """D9 fix 1: the local line and the mirror queue go under one lock, so two threads appending
    to one item never queue seq k+1 before k (the box would keep k+1, drop k, the trim lose it)."""
    fake_box.add_item("X-1")
    client = BoxClient(fake_box.url, TOKEN, timeout=5)
    store = HostStore(client, tmp_path / "cfg", Mirror(client))
    lanes = MirroredLaneStore(store)
    counter = [0]

    def stamp(item_id, entry):
        counter[0] += 1
        entry["run"], entry["seq"] = "runA", counter[0]

    lanes.stamp = stamp
    real_append = store.mirror.append

    def slow_append(item_id, entry):
        if entry.get("seq", 0) % 2:   # odd seqs dawdle between the local line and the queue
            time.sleep(0.01)
        real_append(item_id, entry)

    store.mirror.append = slow_append
    errors = []

    def worker():
        try:
            for _ in range(30):
                lanes.append("X-1", {"kind": "text", "text": "x"})
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert [e["seq"] for e in store.mirror.queued_entries("X-1")] == list(range(1, 121))
    assert store.mirror.flush() is True
    assert [e["seq"] for e in fake_box.transcripts["X-1"]] == list(range(1, 121))


# -- v0.13.1 Task 2 (L7-2): a failed delivery names its type --------------------------------------
def test_deliver_timeout_ack_names_type(host, monkeypatch, caplog):
    def send(sid, text, *, device="", mode=None, nonce=None):   # Task 5: serve's mode rides along (H2)
        raise TimeoutError()

    monkeypatch.setattr(host.lh, "_local", lambda sid: None)
    monkeypatch.setattr(host.lh, "_admit_live", lambda sid: None)
    monkeypatch.setattr(host.lh.runner, "session_send", send)
    ref = "c" * 32
    with caplog.at_level("WARNING", logger="dragonos.lanehost"):
        assert host.lh._session_work({"sid": "S-9", "action": "session_deliver",
                                      "entry": {"id": ref, "text": "hi"}}) == 1
    assert host.lh._acked[ref] == {"kind": "delivered", "ref": ref, "error": "TimeoutError", "send_id": ref}
    lines = [r.getMessage() for r in caplog.records if "S-9" in r.getMessage()]
    assert lines and lines[-1].endswith("failed: TimeoutError")


# -- harden Task 9 (H5, L7-3): a session's start never waits on a hung Claude home pull ---------------------
def test_start_waits_at_most_start_wait_s(host):
    from dataclasses import replace
    from dragonos.config import ClaudeHomeConfig
    gate = threading.Event()
    pulls = []

    class Hung:
        def pull(self, force=False, *, auto=False):
            pulls.append(auto)
            gate.wait(10)

        def head(self):
            return "h1"

    lh = host.lh
    lh.claude_home = Hung()
    lh.cfg = replace(lh.cfg, claude_home=ClaudeHomeConfig(start_wait_s=0.1))
    try:
        t0 = time.monotonic()
        lh._home_before_turn("S-1")
        took = time.monotonic() - t0
    finally:
        gate.set()
    assert pulls == [True]
    assert 0.09 <= took < 2, took
    assert ClaudeHomeConfig().start_wait_s == 10


# -- harden Task 12 (K-1): the work poll carries the host's free figure and its last Claude home pull ----------
def test_poll_reports_free_and_pull(host, monkeypatch):
    from datetime import datetime, timezone
    from urllib.parse import parse_qs

    class Home:
        last_pull = datetime(2026, 11, 7, 14, 40, 5, tzinfo=timezone.utc).timestamp()

        def memory_line(self):
            return ""

        def take_notes(self):
            return []

    def polled():
        q = [r for r in host.box.requests if r["path"] == "/api/host/work"][-1]["query"]
        return parse_qs(q, keep_blank_values=True)

    lh = host.lh
    assert lh._free_figure() is None   # the laptop has no capacity figure: none sent
    lh.poll_once(wait=0)
    assert "free" not in polled() and "pull" not in polled()   # no Claude home: no pull either
    lh.claude_home = Home()
    monkeypatch.setattr(lh, "_free_figure", lambda: "2.5 GB")
    lh.poll_once(wait=0)
    q = polled()
    assert q["free"] == ["2.5 GB"] and q["pull"] == ["2026-11-07T14:40:05Z"]
    Home.last_pull = None   # never pulled yet: no pull figure
    lh.poll_once(wait=0)
    assert "pull" not in polled() and polled()["free"] == ["2.5 GB"]
