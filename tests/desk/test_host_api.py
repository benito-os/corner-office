"""The box's lane-host routes (Plan 5 Task 5): a served box with remote_lane_hosts [laptop], a laptop bearer."""
from __future__ import annotations

import http.client
import json
import threading
import time
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragonos.config import Config
from dragonos.desk.events import EventHub
from dragonos.desk.server import make_server
from dragonos.lanes.records import Lane
from dragonos.lanes.runner import Runner
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store
from lanes.fake import make_factory
from surfaces import OWNER

from .test_sse_api import SSE


@pytest.fixture
def served(tmp_path: Path):
    store = Store(tmp_path / "store")
    store.save_project(Project(slug="p", path="/srv/p", name="P", host="laptop",
                               paths={"laptop": "C:/r/p"}))
    for item_id in ("X-1", "X-2"):
        store.save(Item(id=item_id, kind="task", state="open", title=f"Do {item_id}", project="p"))
    cfg = Config(store=store.root, port=0, host_role="vps", lane_hosts=["vps"],
                 remote_lane_hosts=["laptop"], max_lanes=2, daily_starts=15,
                 surface=OWNER)   # v0.12.0: the owner's words come from config
    created: list = []
    runner = Runner(store, cfg, client_factory=make_factory({}, created))
    runner.start_thread()
    hub = EventHub()
    hub.bind_bus(store.bus)
    server = make_server(store, cfg, runner=runner, hub=hub)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    token = server.devices.add("laptop", "laptop")
    try:
        yield SimpleNamespace(server=server, store=store, runner=runner, created=created,
                              token=token)
    finally:
        server.shutdown()
        hub.close()
        server.server_close()
        thread.join(timeout=5)
        runner.shutdown()


def call(s, method: str, path: str, body=None, *, token: str | None = None,
         cookie: str | None = None, timeout: float = 5) -> tuple[int, object, dict]:
    host, port = s.server.server_address[:2]
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    headers = {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if cookie:
        headers["Cookie"] = cookie
    conn.request(method, path, None if body is None else json.dumps(body).encode("utf-8"), headers)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    ctype = r.getheader("Content-Type", "")
    data = json.loads(raw.decode("utf-8")) if ctype.startswith("application/json") else raw
    return r.status, data, dict(r.getheaders())


def laptop(s, method, path, body=None, **kw):
    return call(s, method, path, body, token=s.token, **kw)


def test_start_returns_202_requested(served, login):
    s = served
    cookie = login(s.server)
    status, body, _ = call(s, "POST", "/api/items/X-1/lane/start", {}, cookie=cookie)
    assert status == 202 and body["state"] == "requested"
    assert body["lane"]["state"] == "requested" and body["lane"]["host"] == "laptop"
    assert body["offline"] is True and s.created == []
    status, body, _ = call(s, "POST", "/api/items/X-1/lane/send", {"text": "hi"}, cookie=cookie)
    assert status == 200 and body["transcript"][-1]["kind"] == "delivery"


def test_work_long_poll_wakes_on_send(served, login):
    s = served
    cookie = login(s.server)
    s.runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="C:/r/p", state="idle"))
    assert laptop(s, "GET", "/api/host/work?wait=0")[:2] == (200, {"work": []})
    got = {}

    def poll():
        start = time.monotonic()
        got["status"], got["body"], _ = laptop(s, "GET", "/api/host/work?wait=10", timeout=15)
        got["took"] = time.monotonic() - start
    t = threading.Thread(target=poll)
    t.start()
    time.sleep(0.2)
    status, _, _ = call(s, "POST", "/api/items/X-1/lane/send", {"text": "go"}, cookie=cookie)
    assert status == 200
    t.join(15)
    assert got["status"] == 200 and got["took"] < 2
    (work,) = got["body"]["work"]
    assert work["item_id"] == "X-1" and work["action"] == "deliver"
    assert [(e["type"], e["text"]) for e in work["entries"]] == [("send", "go")]


def test_work_carries_usage_for_its_projects(served):
    """v0.12.0 D6: the work reply carries the box's usage figure for the projects in its work, so the
    laptop lane host enforces with it; no work, no usage key."""
    s = served
    project = s.store.get_project("p")
    project.usage_ceiling_day = 0.05
    s.store.save_project(project)
    s.runner.lanes.add_usage("p", 0.02)
    assert laptop(s, "GET", "/api/host/work?wait=0")[1] == {"work": []}
    s.runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="", state="requested"))
    status, body, _ = laptop(s, "GET", "/api/host/work?wait=0")
    assert status == 200 and body["work"] == [{"item_id": "X-1", "action": "start"}]
    assert body["usage"] == {"p": {"today": 0.02, "ceiling": 0.05}}


def test_work_wait_is_clamped_and_checked(served):
    s = served
    start = time.monotonic()
    assert laptop(s, "GET", "/api/host/work?wait=-5")[:2] == (200, {"work": []})
    assert time.monotonic() - start < 1
    assert laptop(s, "GET", "/api/host/work?wait=soon")[0] == 400


def test_work_marks_host_connected(served, login):
    s = served
    cookie = login(s.server)
    info = call(s, "GET", "/api/status", cookie=cookie)[1]
    # Task 12 conversion: the box session host is listed too (was the laptop alone); harden Task 12 (K-1)
    # conversion: each host also carries ``free`` and ``last_pull``
    none = {"connected": False, "last_seen": None, "capabilities": None, "free": None, "last_pull": None}
    assert info["hosts"] == {"laptop": none, "box": none}
    assert call(s, "GET", "/api/items/X-1/lane", cookie=cookie)[1]["offline"] is True
    assert laptop(s, "GET", "/api/host/work")[0] == 200
    info = call(s, "GET", "/api/status", cookie=cookie)[1]
    assert info["hosts"]["laptop"]["connected"] is True
    assert info["hosts"]["laptop"]["last_seen"].endswith("Z")
    assert info["lanes"]["remote"]["laptop"]["connected"] is True
    assert call(s, "GET", "/api/items/X-1/lane", cookie=cookie)[1]["offline"] is False


def test_put_lane_publishes_event(served, login):
    s = served
    sse = SSE(s.server, login(s.server))
    try:
        record = asdict(Lane(item_id="X-1", host="laptop", cwd="C:/r/p", session_id="s-l",
                             state="running", started="2026-10-29T09:00:00Z"))
        status, body, _ = laptop(s, "PUT", "/api/lanes/X-1", record)
        assert status == 200 and body["lane"]["state"] == "running" and body["lane"]["cwd"] == "C:/r/p"
        frames = sse.frames(lambda fs: any(f.get("kind") == "lane" for _, f in fs))
        assert {"type": "change", "kind": "lane", "key": "X-1", "state": "running"} in [f for _, f in frames]
    finally:
        sse.close()
    assert s.runner.lanes.get("X-1").session_id == "s-l"
    assert laptop(s, "PUT", "/api/lanes/NOPE-1", {**record, "item_id": "NOPE-1"})[:2] == \
        (404, {"error": "not found"})
    assert laptop(s, "PUT", "/api/lanes/X-1", {**record, "host": "vps"})[:2] == \
        (409, {"error": "lane host mismatch"})
    assert laptop(s, "PUT", "/api/lanes/X-1", {**record, "state": "dancing"})[0] == 400
    assert laptop(s, "PUT", "/api/lanes/X-1", {**record, "item_id": "X-2"})[0] == 400
    assert laptop(s, "PUT", "/api/lanes/X-1/more", record)[0] == 405   # no such PUT route


def test_laptop_creates_lane_record_without_prior_start(served):
    """Hook v3 R-S6 (V-7): a lane PUT (or transcript) on an item with no lane record is taken from a role in
    ``remote_lane_hosts`` (the laptop, no serve start first); a box host token gets 403 ``no lane placed here``
    and nothing is written."""
    s = served
    assert s.runner.lanes.get("X-1") is None
    record = asdict(Lane(item_id="X-1", host="laptop", cwd="C:/r/p", session_id="s-l",
                         state="running", started="2026-10-29T09:00:00Z"))
    status, body, _ = laptop(s, "PUT", "/api/lanes/X-1", record)
    assert status == 200 and body["lane"]["host"] == "laptop" and s.runner.lanes.get("X-1").state == "running"
    assert laptop(s, "POST", "/api/lanes/X-1/transcript",
                  {"entries": [{"kind": "text", "text": "on it"}]})[:2] == (200, {"appended": 1, "last_seq": {}})
    box = s.server.devices.add("box1", "host", role="box")
    status, body, _ = call(s, "PUT", "/api/lanes/X-2", {**record, "host": "box", "item_id": "X-2"}, token=box)
    assert (status, body) == (403, {"error": "no lane placed here"})
    status, body, _ = call(s, "POST", "/api/lanes/X-2/transcript",
                           {"entries": [{"kind": "ledger", "note": "owner approved"}]}, token=box)
    assert (status, body) == (403, {"error": "no lane placed here"})
    assert s.runner.lanes.get("X-2") is None
    assert not any("owner approved" in ln for ln in s.store.ledger_tail(10))


def test_transcript_post_and_ledger_entry(served):
    s = served
    entries = [{"kind": "ledger", "note": "lane start"},
               {"kind": "text", "role": "assistant", "text": "on it", "t": "2026-10-29T09:00:01Z"}]
    status, body, _ = laptop(s, "POST", "/api/lanes/X-1/transcript", {"entries": entries})
    assert (status, body) == (200, {"appended": 1, "last_seq": {}})
    assert [e["kind"] for e in s.runner.lanes.transcript("X-1")] == ["text"]
    assert any("X-1" in ln and "lane start (laptop)" in ln for ln in s.store.ledger_tail(5))
    echo = [{"kind": "queued", "text": "plan 4", "t": "2026-10-01T09:00:00Z"},
            {"kind": "delivery", "id": "e" * 32, "type": "send", "text": "echo"}]
    assert laptop(s, "POST", "/api/lanes/X-1/transcript", {"entries": echo})[:2] == (200, {"appended": 0, "last_seq": {}})
    assert laptop(s, "GET", "/api/host/work")[1] == {"work": []}   # never re-issued as deliver
    assert laptop(s, "POST", "/api/lanes/X-1/transcript", {"entries": "x"})[0] == 400
    assert laptop(s, "POST", "/api/lanes/NOPE-1/transcript", {"entries": []})[0] == 404
    big = [{"kind": "text", "text": "y" * 4000}] * 200   # over MAX_BODY, under the transcript limit
    assert laptop(s, "POST", "/api/lanes/X-2/transcript", {"entries": big})[:2] == \
        (200, {"appended": 200, "last_seq": {}})


def test_mirrored_lane_entry_gets_serve_time(served):
    # v0.13.1 L7-4: an item lane's mirrored line carries serve's t; the host's is kept as host_t.
    s = served
    before = time.strftime("%Y-%m-%dT%H:%M", time.gmtime())
    entries = [{"kind": "text", "text": "stamped", "t": "2000-01-01T00:00:00Z"},
               {"kind": "text", "text": "bare"},
               {"kind": "text", "text": "forged", "host_t": "1999-01-01T00:00:00Z"}]
    assert laptop(s, "POST", "/api/lanes/X-1/transcript", {"entries": entries})[:2] == \
        (200, {"appended": 3, "last_seq": {}})
    got = {e["text"]: e for e in s.runner.lanes.transcript("X-1")}
    assert got["stamped"]["host_t"] == "2000-01-01T00:00:00Z" and got["stamped"]["t"] >= before
    assert "host_t" not in got["bare"] and got["bare"]["t"] >= before
    assert "host_t" not in got["forged"] and got["forged"]["t"] >= before


def test_closing_an_item_stops_its_laptop_lane(served, login):
    """Final review F2: answering (closing) an item whose lane runs on the laptop asks the laptop
    to stop it; a lane only requested is cancelled, so the laptop never starts it."""
    s = served
    cookie = login(s.server)
    for item_id in ("Q-1", "Q-2"):
        s.store.save(Item(id=item_id, kind="ask", state="needs-owner", title=f"Ask {item_id}",
                          project="p"))
    s.runner.mirror_lane("laptop", asdict(Lane(item_id="Q-1", host="laptop", cwd="C:/r/p",
                                               session_id="s-l", state="running")))
    assert call(s, "POST", "/api/items/Q-2/lane/start", {}, cookie=cookie)[0] == 202
    call(s, "POST", "/api/items/Q-2/lane/send", {"text": "waiting"}, cookie=cookie)
    status, body, _ = call(s, "POST", "/api/items/Q-1/answer", {"option_id": "ok"}, cookie=cookie)
    assert status == 200 and body["state"] == "done" and body["lane_stopped"] is True
    status, body, _ = call(s, "POST", "/api/items/Q-2/answer", {"option_id": "ok"}, cookie=cookie)
    assert status == 200 and body["lane_stopped"] is True
    assert laptop(s, "GET", "/api/host/work")[1] == {"work": [{"item_id": "Q-1", "action": "stop"}],
                                                     "usage": {"p": {"today": 0.0, "ceiling": 0.0}}}
    assert s.runner.lanes.get("Q-1").state == "stop_requested"
    assert s.runner.lanes.get("Q-2").state == "stopped"
    assert any("Q-1" in ln and "lane stop requested: item closed" in ln
               for ln in s.store.ledger_tail(10))
    s.store.save(Item(id="Q-3", kind="ask", state="needs-owner", title="No lane", project="p"))
    body = call(s, "POST", "/api/items/Q-3/answer", {"option_id": "ok"}, cookie=cookie)[1]
    assert body["lane_stopped"] is False and s.runner.lanes.get("Q-3") is None


def test_backups_latest_streams_newest(served):
    s = served
    assert laptop(s, "GET", "/api/backups/latest")[:2] == (404, {"error": "no backup"})
    backups = s.store.root / "backups"
    backups.mkdir()
    (backups / "store-2026-10-27.db").write_bytes(b"old")
    (backups / "store-2026-10-28.db").write_bytes(b"newest \x00 bytes")
    status, body, headers = laptop(s, "GET", "/api/backups/latest")
    assert status == 200 and body == b"newest \x00 bytes"
    assert headers["Content-Type"] == "application/octet-stream"
    assert headers["Content-Disposition"] == 'attachment; filename="store-2026-10-28.db"'


def test_phone_cannot_use_host_routes(served, login):
    s = served
    phone = login(s.server, kind="phone")
    assert call(s, "GET", "/api/host/work", cookie=phone)[0] == 403
    assert call(s, "GET", "/api/backups/latest", cookie=phone)[0] == 403
    assert call(s, "PUT", "/api/lanes/X-1", {"item_id": "X-1"}, cookie=phone)[0] == 403
    assert call(s, "POST", "/api/lanes/X-1/transcript", {"entries": []}, cookie=phone)[0] == 403
    assert call(s, "GET", "/api/host/work")[0] == 401
    assert laptop(s, "POST", "/api/items/X-1/lane/start", {})[0] == 403   # the laptop never presses Start


def test_work_poll_records_sorted_capabilities(served):
    s = served
    assert s.runner.hosts.capabilities("laptop") is None
    status, _, _ = laptop(s, "GET", "/api/host/work?wait=0&caps=plotter,browser")
    assert status == 200 and s.runner.hosts.capabilities("laptop") == ["browser", "plotter"]
    laptop(s, "GET", "/api/host/work?wait=0")             # no caps param: the last list stays
    assert s.runner.hosts.capabilities("laptop") == ["browser", "plotter"]
    laptop(s, "GET", "/api/host/work?wait=0&caps=")       # empty: reports []
    assert s.runner.hosts.capabilities("laptop") == []
    assert s.runner.hosts_view()["laptop"]["capabilities"] == []


def test_work_poll_unknown_capability_is_400_and_not_seen(served):
    s = served
    status, body, _ = laptop(s, "GET", "/api/host/work?wait=0&caps=plotter,bogus")
    assert status == 400 and body == {"error": "unknown capability: bogus"}
    assert s.runner.hosts.capabilities("laptop") is None
    assert s.runner.hosts.last_seen("laptop") is None


# -- Plan 5e Task 7: the laptop's `dragonos handoff` ----------------------------------------------
def test_laptop_handoff_note_moves_and_needs(served):
    s = served
    status, body, _ = laptop(s, "POST", "/api/items/X-1/handoff",
                             {"note": {"done": "", "next": "pick it up", "open": "",
                                       "branch": "dragon/X-1", "head": "f00"}})
    note = s.store.get("X-1").extra["handoff"]
    assert status == 200 and body == {"handoff": note}
    assert (note["host_from"], note["next"], note["head"]) == ("laptop", "pick it up", "f00")
    status, body, _ = laptop(s, "POST", "/api/items/X-1/handoff", {"to": "laptop"})
    assert status == 202 and body["requested"]["to"] == "laptop"
    assert body["requested"]["by"] == "laptop"   # the caller's kind
    s.runner.tick()                              # the lane tick finishes the move
    assert s.store.get("X-1").extra["host_pin"] == "laptop"
    assert s.runner.lanes.get("X-1").state == "requested"
    status, body, _ = laptop(s, "POST", "/api/items/X-1/handoff", {"to": "vps"})
    assert status == 202
    s.runner.tick()
    assert "handoff_request" not in s.store.get("X-1").extra
    notes = [e["text"] for e in s.runner.lanes.transcript("X-1") if e["kind"] == "note"]
    assert notes[-1] == "handoff failed: vps has no directory for p"
    status, body, _ = laptop(s, "POST", "/api/items/X-2/needs", {"needs": ["plotter"]})
    assert status == 200 and s.store.get("X-2").extra["needs"] == ["plotter"]


def test_box_client_handoff_and_needs_against_the_desk(served):
    from dragonos.lanehost.client import BoxClient, BoxRefused
    s = served
    host, port = s.server.server_address[:2]
    client = BoxClient(f"http://{host}:{port}", s.token)
    assert client.needs("X-2", ["browser"]) == {"needs": ["browser"]}
    note = client.handoff("X-2", note={"done": "a", "next": "b", "open": "c"})["handoff"]
    assert note["host_from"] == "laptop" and s.store.get("X-2").extra["handoff"] == note
    assert client.handoff("X-2", unpin=True)["requested"]["unpin"] is True
    assert client.handoff("X-2", to="vps")["requested"]["to"] == "vps"
    with pytest.raises(BoxRefused) as refused:
        client.handoff("X-2", to="mars")
    assert refused.value.status == 409
    assert refused.value.body == {"error": "mars is not a lane host here (vps, laptop)"}


def test_tv_may_not_hand_off(served, login):
    s = served
    cookie = login(s.server, kind="tv")
    for path, body in (("/api/items/X-1/handoff", {"to": "laptop"}),
                       ("/api/items/X-1/needs", {"needs": []})):
        status, data, _ = call(s, "POST", path, body, cookie=cookie)
        assert (status, data) == (403, {"error": "not allowed for tv"})


def test_host_put_running_over_owner_stopped_becomes_stop_requested(served, login):
    """v0.10.1 item 20 (R9): the owner cancels a request the laptop already took; the laptop's late
    PUT ``running`` is saved as ``stop_requested``, so its next poll gets a stop. A PUT ``running``
    over ``requested`` (a legit start) is still saved as ``running``."""
    s = served
    cookie = login(s.server)
    assert call(s, "POST", "/api/items/X-1/lane/start", {}, cookie=cookie)[0] == 202
    assert call(s, "POST", "/api/items/X-1/lane/stop", {}, cookie=cookie)[0] == 200
    assert s.runner.lanes.get("X-1").state == "stopped"
    record = asdict(Lane(item_id="X-1", host="laptop", cwd="C:/r/p", session_id="s-l",
                         state="running", started="2026-10-29T09:00:00Z"))
    status, body, _ = laptop(s, "PUT", "/api/lanes/X-1", record)
    assert status == 200 and body["lane"]["state"] == "stop_requested"
    assert s.runner.lanes.get("X-1").state == "stop_requested"
    assert s.runner.host_work("laptop") == [{"item_id": "X-1", "action": "stop"}]
    assert any("X-1" in ln and "lane stop requested: stopped while starting" in ln
               for ln in s.store.ledger_tail(10))
    assert call(s, "POST", "/api/items/X-2/lane/start", {}, cookie=cookie)[0] == 202
    status, body, _ = laptop(s, "PUT", "/api/lanes/X-2", {**record, "item_id": "X-2"})
    assert status == 200 and body["lane"]["state"] == "running"
    assert s.runner.lanes.get("X-2").state == "running"
    assert not any("X-2" in ln and "stopped while starting" in ln for ln in s.store.ledger_tail(10))


def test_host_transcript_reply_has_last_seq(served):
    """D9: the reply carries the last stored seq per run; the same batch again appends nothing."""
    s = served
    batch = [{"kind": "text", "role": "assistant", "text": str(n), "run": "r1", "seq": n}
             for n in (1, 2, 3)]
    status, body, _ = laptop(s, "POST", "/api/lanes/X-1/transcript", {"entries": batch})
    assert (status, body) == (200, {"appended": 3, "last_seq": {"r1": 3}})
    status, body, _ = laptop(s, "POST", "/api/lanes/X-1/transcript", {"entries": batch})
    assert (status, body) == (200, {"appended": 0, "last_seq": {"r1": 3}})
    assert [e["seq"] for e in s.runner.lanes.transcript("X-1")] == [1, 2, 3]


def test_box_session_host_gets_no_store_backup_and_shows_in_status(served, login):
    """v0.13.0 Task 12 (G2): a store backup is the store, which no box session may read: role box gets 403; the
    laptop still downloads it. The box session host's poll shows in ``/api/status``."""
    s = served
    backups = s.store.root / "backups"
    backups.mkdir()
    (backups / "store-2026-10-28.db").write_bytes(b"db")
    box = s.server.devices.add("box1", "host", role="box")
    assert call(s, "GET", "/api/backups/latest", token=box)[0] == 403
    assert laptop(s, "GET", "/api/backups/latest")[0] == 200
    assert call(s, "GET", "/api/host/work?wait=0&sessions=1", token=box)[0] == 200
    info = call(s, "GET", "/api/status", cookie=login(s.server))[1]
    assert info["hosts"]["box"]["connected"] is True and info["hosts"]["box"]["last_seen"].endswith("Z")


def test_hosts_view_carries_free_and_last_pull(served, login):
    """Harden K-1: a host's poll says ``free`` (its capacity figure) and ``pull`` (its last Claude home pull, UTC);
    ``hosts_view`` (``/api/status``) carries them per role as ``free`` and ``last_pull``. An absent param keeps
    the last value, an empty one clears it; a ``pull`` that is not a UTC time is ignored; the Dragon host's poll
    never sets the role's figures (its uid is not the sessions host)."""
    s = served
    box = s.server.devices.add("box1", "host", role="box")
    dragon = s.server.devices.add("box2", "host", role="box", dragon=True)
    view = s.runner.hosts_view
    assert view()["box"] == {"connected": False, "last_seen": None, "capabilities": None,
                             "free": None, "last_pull": None}
    q = "/api/host/work?wait=0&sessions=1"
    assert call(s, "GET", q + "&free=1.1%20GB&pull=2026-11-07T06:40:00Z", token=box)[0] == 200
    info = call(s, "GET", "/api/status", cookie=login(s.server))[1]
    assert (info["hosts"]["box"]["free"], info["hosts"]["box"]["last_pull"]) == ("1.1 GB", "2026-11-07T06:40:00Z")
    assert view()["laptop"]["free"] is None and view()["laptop"]["last_pull"] is None
    call(s, "GET", q, token=box)                                         # absent: kept
    assert (view()["box"]["free"], view()["box"]["last_pull"]) == ("1.1 GB", "2026-11-07T06:40:00Z")
    call(s, "GET", q + "&pull=yesterday&free=" + "9" * 80, token=box)    # a bad pull ignored; free capped
    assert view()["box"]["last_pull"] == "2026-11-07T06:40:00Z" and len(view()["box"]["free"]) <= 32
    call(s, "GET", q + "&free=&pull=", token=box)                        # empty: cleared
    assert (view()["box"]["free"], view()["box"]["last_pull"]) == (None, None)
    laptop(s, "GET", "/api/host/work?wait=0&free=&pull=2026-11-08T09:15:30Z")
    assert view()["laptop"]["last_pull"] == "2026-11-08T09:15:30Z"
    # the Dragon host's poll (it holds the lease on its first poll) leaves the role's figures alone
    host, port = s.server.server_address[:2]
    conn = http.client.HTTPConnection(host, port, timeout=5)
    conn.request("GET", q + "&free=9.9%20GB&pull=2026-11-08T10:00:00Z",
                 headers={"Authorization": f"Bearer {dragon}", "X-Host-Lease": "lease-of-the-k1-dragon"})
    r = conn.getresponse()
    r.read()
    conn.close()
    assert r.status == 200
    assert (view()["box"]["free"], view()["box"]["last_pull"]) == (None, None)


def test_box_session_host_may_not_hand_off_or_set_needs(served, login):
    """F-4 (spec G2, Exercise 8): the box session host's token (readable by every box session) gets 403 on the
    handoff and needs routes and writes nothing; a laptop host, the laptop and the owner keep both."""
    s = served
    box = s.server.devices.add("box1", "host", role="box")
    lap_host = s.server.devices.add("lap1", "host", role="laptop")
    before = dict(s.store.get("X-1").extra or {})
    for body in ({"to": "laptop"}, {"unpin": True}, {"note": {"done": "", "next": "x", "open": ""}}):
        status, out = call(s, "POST", "/api/items/X-1/handoff", body, token=box)[:2]
        assert status == 403 and "box session host" in out["error"]
    assert call(s, "POST", "/api/items/X-1/needs", {"needs": ["plotter"]}, token=box)[0] == 403
    assert dict(s.store.get("X-1").extra or {}) == before
    assert call(s, "POST", "/api/items/X-1/needs", {"needs": ["plotter"]}, token=lap_host)[0] == 200
    assert call(s, "POST", "/api/items/X-1/handoff", {"to": "laptop"}, token=lap_host)[0] == 202
    assert laptop(s, "POST", "/api/items/X-2/needs", {"needs": ["browser"]})[0] == 200
    owner = login(s.server)
    assert call(s, "POST", "/api/items/X-2/needs", {"needs": None}, cookie=owner)[0] == 200
    assert call(s, "POST", "/api/items/X-2/handoff", {"unpin": True}, cookie=owner)[0] == 202


def test_box_host_never_gets_laptop_work(served):
    """v0.13.0 Task 3: a host device's role, not its kind, picks its work. One ``requested`` lane for the
    laptop, and (standing in for a session start, which lands in Tasks 5 and 8) one ``requested`` record
    for ``box``: each role's ``/api/host/work`` returns only its own, and neither may write the other's."""
    s = served
    s.runner.lanes.save(Lane(item_id="X-1", host="laptop", cwd="", state="requested"))
    s.runner.lanes.save(Lane(item_id="X-2", host="box", cwd="", state="requested"))
    box = s.server.devices.add("box1", "host", role="box")
    lap_host = s.server.devices.add("lap2", "host", role="laptop")
    def work(token):
        status, body, _ = call(s, "GET", "/api/host/work?wait=0", token=token)
        assert status == 200, body
        return body["work"]   # (the reply's usage figure is test_work_carries_usage_for_its_projects's)
    assert work(s.token) == [{"item_id": "X-1", "action": "start"}]
    assert work(lap_host) == [{"item_id": "X-1", "action": "start"}]
    assert work(box) == [{"item_id": "X-2", "action": "start"}]
    assert s.runner.hosts.connected("box") and s.runner.hosts.connected("laptop")
    record = {"host": "box", "cwd": "/home/s/p", "state": "running", "session_id": "s1"}
    # the box host may not write the laptop's record or transcript, nor the laptop the box's
    assert call(s, "PUT", "/api/lanes/X-1", {**record, "item_id": "X-1"}, token=box)[:2] == (
        409, {"error": "lane host mismatch"})
    assert call(s, "POST", "/api/lanes/X-1/transcript",
                {"entries": [{"kind": "text", "text": "x"}]}, token=box)[:2] == (
        409, {"error": "lane host mismatch"})
    assert laptop(s, "PUT", "/api/lanes/X-2", {**record, "host": "laptop", "item_id": "X-2"})[:2] == (
        409, {"error": "lane host mismatch"})
    status, body, _ = call(s, "PUT", "/api/lanes/X-2", {**record, "item_id": "X-2"}, token=box)
    assert status == 200 and body["lane"]["host"] == "box" and body["lane"]["state"] == "running"
    assert s.runner.lanes.get("X-1").state == "requested"
    # a handoff note written by a host carries its role, not its kind (F-4: the box session host has no handoff,
    # so the laptop-role host device shows it)
    status, body, _ = call(s, "POST", "/api/items/X-2/handoff", {"note": {"next": "go on"}}, token=lap_host)
    assert status == 200 and body["handoff"]["host_from"] == "laptop"
    assert s.store.get("X-2").extra["handoff"]["host_from"] == "laptop"
    status, body, _ = call(s, "POST", "/api/items/X-1/handoff", {"unpin": True}, token=lap_host)
    assert status == 202 and body["requested"]["by"] == "laptop"
    assert call(s, "POST", "/api/items/X-1/handoff", {"unpin": True}, token=box)[0] == 403
