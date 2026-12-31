import threading
import time

from dragonos.config import Config
from dragonos.lanes.hosts import HostLinks, display_host
from dragonos.lanes.records import Lane, LaneStore
from dragonos.lanes.runner import Runner
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store

from .fake import make_factory


def test_display_host_maps_vps_to_box():
    """v0.13.0 Task 3: the phone shows ``box`` for serve's own lanes (vps) and the box session host (box)."""
    assert display_host("vps") == "box"
    assert display_host("box") == "box"
    assert display_host("laptop") == "laptop"


def test_serve_stale_on_start_leaves_box_records(store_root, tmp_path):
    """Serve (host_role vps) marks only its own vps records stale on start: a box record belongs to the box
    session host and a laptop record to the lane host; serve never drives either."""
    proj = tmp_path / "proj"
    proj.mkdir()
    store = Store(store_root)
    store.save_project(Project(slug="p", path=proj.as_posix(), name="P"))
    for item_id in ("X-1", "X-2", "X-3"):
        store.save(Item(id=item_id, kind="task", state="open", title=f"Do {item_id}", project="p"))
    lanes = LaneStore(store)
    lanes.save(Lane(item_id="X-1", host="box", cwd=proj.as_posix(), state="running"))
    lanes.save(Lane(item_id="X-2", host="vps", cwd=proj.as_posix(), state="running"))
    lanes.save(Lane(item_id="X-3", host="laptop", cwd=proj.as_posix(), state="idle"))
    cfg = Config(store=store.root, host_role="vps", lane_hosts=["vps"], remote_lane_hosts=["laptop"],
                 max_lanes=2, daily_starts=3, lanes_dir=store.root.parent / "lanes")
    r = Runner(store, cfg, client_factory=make_factory({}, []))
    r.start_thread()
    try:
        assert lanes.get("X-1").state == "running"
        assert lanes.get("X-2").state == "stopped"
        assert lanes.get("X-3").state == "idle"
        tail = store.ledger_tail(10)
        assert not any(("X-1" in ln or "X-3" in ln) and "stale on start" in ln for ln in tail)
    finally:
        r.shutdown()


def test_connected_window_90_s():
    now = [0.0]
    links = HostLinks(clock=lambda: now[0])
    assert links.connected("laptop") is False and links.last_seen("laptop") is None
    links.seen("laptop")
    now[0] = 89.0
    assert links.connected("laptop") is True
    assert links.last_seen("laptop").endswith("Z")
    now[0] = 91.0
    assert links.connected("laptop") is False
    assert links.last_seen("laptop") is not None   # kept for "away (last seen HH:MM)"


def test_wait_returns_on_notify():
    links = HostLinks()
    threading.Timer(0.05, links.notify).start()
    start = time.monotonic()
    links.wait(5)
    assert time.monotonic() - start < 1


def test_wait_times_out():
    start = time.monotonic()
    HostLinks().wait(0.05)
    assert 0.04 <= time.monotonic() - start < 1


def test_wait_since_sees_an_earlier_notify():
    links = HostLinks()
    gen = links.generation
    links.notify()                      # between the look for work and the wait
    start = time.monotonic()
    links.wait(5, since=gen)
    assert time.monotonic() - start < 0.5


def test_capabilities_kept_from_the_last_report():
    links = HostLinks()
    assert links.capabilities("laptop") is None
    links.seen("laptop")
    assert links.capabilities("laptop") is None          # seen without a report: still unknown
    links.seen("laptop", ["plotter", "browser"])
    assert links.capabilities("laptop") == ["plotter", "browser"]
    links.seen("laptop")                                  # None keeps the last known list
    assert links.capabilities("laptop") == ["plotter", "browser"]
    links.seen("laptop", [])                              # an empty list is a report too
    assert links.capabilities("laptop") == []
