"""The in-process event bus and the cross-process data_version watcher (Plan 4a Task 4)."""
import logging
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from dragonos.store.events import Bus, DataVersionWatcher, Event
from dragonos.store.items import Item
from dragonos.store.store import Store

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def store(store_root):
    s = Store(store_root)
    yield s
    s.close()


def _drain(q: queue.Queue) -> list[Event]:
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def test_bus_delivers_every_write(store, monkeypatch):
    q = store.bus.subscribe()
    store.save(Item(id="B-1", kind="ask", state="open", title="one"))
    store.transition("B-1", "needs-owner", by="owner")
    store.ledger("B-1", by="owner", note="hello")
    got = _drain(q)
    assert [e.seq for e in got] == [1, 2, 3]
    assert [(e.kind, e.key) for e in got] == [("item", "B-1"), ("item", "B-1"),
                                              ("ledger", "B-1")]
    assert got[1].payload == {"state": "needs-owner", "kind": "ask"}
    assert [(e.seq, e.kind, e.key) for e in got] == [
        (e.seq, e.kind, e.key) for e in store.events_since(0)]

    # A rolled-back write, and a savepoint rolled back inside a committed one, publish nothing
    # for what did not land; next_id writes no event.
    with pytest.raises(RuntimeError):
        with store.write():
            store.transition("B-1", "blocked", by="owner")
            raise RuntimeError("abort")
    with store.write():
        with pytest.raises(RuntimeError):
            with store.write():
                store.ledger("B-1", by="owner", note="inner")
                raise RuntimeError("inner abort")
        store.ledger("B-1", by="owner", note="outer")
    store.next_id("ORC")
    got = _drain(q)
    assert [(e.kind, e.key) for e in got] == [("ledger", "B-1")]
    assert [e.seq for e in got] == [e.seq for e in store.events_since(3)]

    # Published after the projection; a failing publish never fails the write.
    seen = []
    real = store.bus.publish
    monkeypatch.setattr(store.bus, "publish", lambda e: seen.append(
        (store.items_dir / "B-2.md").exists()) or real(e))
    store.save(Item(id="B-2", kind="ask", state="open", title="two"))
    assert seen == [True]

    def boom(e):
        raise RuntimeError("subscriber exploded")

    monkeypatch.setattr(store.bus, "publish", boom)
    store.save(Item(id="B-3", kind="ask", state="open", title="three"))
    assert store.get("B-3").title == "three"
    monkeypatch.undo()

    store.bus.unsubscribe(q)
    store.save(Item(id="B-4", kind="ask", state="open", title="four"))
    assert [e.key for e in _drain(q)] == ["B-2"]


def test_bus_skips_an_event_it_already_published():
    bus = Bus()
    q = bus.subscribe()
    e = Event(5, "2026-10-28T00:00:00Z", "item", "A-1", {})
    bus.publish(e)
    bus.publish(e)
    bus.publish(Event(0, "2026-10-28T00:00:00Z", "lane", "A-1", {"state": "idle"}))
    bus.publish(Event(0, "2026-10-28T00:00:00Z", "lane", "A-1", {"state": "idle"}))
    assert [(x.seq, x.kind) for x in _drain(q)] == [(5, "item"), (0, "lane"), (0, "lane")]


def _wait_for(q: queue.Queue, pred, timeout: float = 2.0) -> list[Event]:
    """Poll the queue up to ``timeout`` seconds in 50 ms steps; return what arrived."""
    seen: list[Event] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        seen += _drain(q)
        if pred(seen):
            return seen
        time.sleep(0.05)
    return seen


def test_watcher_publishes_subprocess_commits(tmp_path):
    root = tmp_path / "store"
    s = Store(root)
    s.save(Item(id="W-1", kind="ask", state="open", title="one"))
    watcher = DataVersionWatcher(s, interval=0.05)
    watcher.start()
    try:
        assert watcher.high_water == 1   # starts at the current max seq: no replay
        q = s.bus.subscribe()
        r = subprocess.run(
            [sys.executable, "-c",
             "from pathlib import Path; from dragonos.store.store import Store; "
             f"s = Store(Path({str(root)!r})); "
             "s.transition('W-1', 'needs-owner', by='owner'); s.close()"],
            cwd=REPO, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        seen = _wait_for(q, lambda got: any(e.kind == "item" for e in got))
        assert [(e.seq, e.kind, e.key, e.payload) for e in seen] == [
            (2, "item", "W-1", {"state": "needs-owner", "kind": "ask"})]
        # An in-process write reaches the bus once, though the watcher sees it too.
        s.ledger("W-1", by="owner", note="here")
        seen = _wait_for(q, lambda got: watcher.high_water >= 3, timeout=2.0)
        time.sleep(0.15)   # three more polls: a duplicate would show up now
        seen += _drain(q)
        assert [e.seq for e in seen] == [3]
    finally:
        watcher.stop()
        s.close()
    assert not watcher.alive


def test_lane_project_and_brief_events_are_in_memory(store):
    from dragonos.brief import write_brief
    from dragonos.config import Config
    from dragonos.lanes.records import Lane, LaneStore, Prompt
    from dragonos.lanes.runner import Runner
    from dragonos.store.projects import Project
    q = store.bus.subscribe()
    runner = Runner(store, Config(store=store.root, orchestrator=False))   # no thread
    lane = Lane(item_id="L-1", host="laptop", cwd="/p", state="running")
    runner._save_lane(lane)
    lane.turns = 2
    runner._save_lane(lane)                       # same state and prompt: no event
    lane.state, lane.pending = "idle", Prompt(id="p1", kind="question", created="t")
    runner._save_lane(lane)
    store.save_project(Project(slug="p1", path="/p", name="P1"))
    write_brief(store, LaneStore(store), "2026-10-28")
    got = [(e.seq, e.kind, e.key, e.payload) for e in _drain(q)]
    assert got == [(0, "lane", "L-1", {"state": "running", "pending": None}),
                   (0, "lane", "L-1", {"state": "idle", "pending": "p1"}),
                   (0, "project", "p1", {}), (0, "brief", "2026-10-28", {})]
    assert store.events_since(0) == []            # none of them is a row


def test_watcher_backs_off_on_poll_failures_and_logs_once(store, monkeypatch, caplog):
    watcher = DataVersionWatcher(store, interval=10)
    calls = []
    waits = []

    def poll(conn, version):
        calls.append(version)
        if len(calls) <= 3:
            raise sqlite3.OperationalError("disk I/O error")
        return version
    monkeypatch.setattr(watcher, "_poll", poll)

    def wait(timeout):
        waits.append(timeout)
        return len(waits) >= 6          # stop after six waits; never sleeps
    monkeypatch.setattr(watcher._stop, "wait", wait)

    with caplog.at_level(logging.WARNING, logger="dragonos.store"):
        watcher._run(threading.Event())

    # Doubling up to MAX_BACKOFF while polls fail, back to the interval after a success.
    assert waits == [10, 20, 30, 30, 10, 10]
    assert len(calls) == 5
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "disk I/O error" in warnings[0].getMessage()
