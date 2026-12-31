"""v0.12.0 D10 (spec G2, Review Focus 1): every path that holds a Config takes the owner surface from it.

One made-up surface (``zebra``) that shares no word with the generic defaults or the owner block, so a path
that still reads a module constant fails here."""
from __future__ import annotations

import asyncio
import http.client
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragonos.config import load
from dragonos.desk.events import EventHub
from dragonos.desk.server import make_server
from dragonos.lanes.records import LaneStore
from dragonos.lanes.runner import Runner
from dragonos.store.items import Item
from dragonos.store.projects import Project, bootstrap, discover
from dragonos.store.store import Store
from dragonos.sync import find_queues, run_import
from lanes.fake import make_factory

ZEBRA = """\
store: {store}
port: 0
host_role: vps
lane_hosts: [vps]
remote_lane_hosts: [laptop]
capability_words: [zebra-cap]
needs_rules:
  zebra-cap: ['\\bzebra\\b']
card_classes:
  - {{class: zebra, words: [zebra]}}
queue_places: [q/dq.md]
pickup_names: [PICK.md]
skip_names: [skipme]
"""


@pytest.fixture
def zebra(tmp_path: Path):
    store_dir = tmp_path / "store"
    path = tmp_path / "config.yml"
    path.write_text(ZEBRA.format(store=store_dir.as_posix()), encoding="utf-8")
    cfg = load(path)
    store = Store(store_dir)
    repo = tmp_path / "repo"
    (repo / "q").mkdir(parents=True)
    (repo / "q" / "dq.md").write_text("## Open\n\nZB-1 · feed the zebra · if silent: hold\n", encoding="utf-8")
    (repo / "decision-queue.md").write_text("## Open\n\nZB-2 · feed the zebra · if silent: hold\n",
                                            encoding="utf-8")
    store.save_project(Project(slug="r", path=repo.as_posix(), name="R", host="vps", placement="auto",
                               paths={"vps": repo.as_posix()}))
    return SimpleNamespace(cfg=cfg, store=store, repo=repo, root=tmp_path)


def test_config_loads_the_zebra_surface(zebra):
    s = zebra.cfg.surface
    assert s.is_default is False and s.capability_words == ("zebra-cap",)


def test_import_uses_the_queue_places_and_card_classes(zebra):
    assert [f.relative_to(zebra.repo).as_posix() for f, _ in find_queues(zebra.store, "vps",
                                                                          surface=zebra.cfg.surface)] == ["q/dq.md"]
    report = run_import(zebra.store, zebra.cfg)
    assert report.new == 1 and not report.errors
    (item,) = zebra.store.list_items()
    assert (item.extra["queue_id"], item.klass, item.kind) == ("ZB-1", "zebra", "approval")


def test_discovery_uses_pickup_and_skip_names(zebra):
    roots = zebra.root / "roots"
    (roots / "alpha").mkdir(parents=True)
    (roots / "alpha" / "PICK.md").write_text("# pick\n", encoding="utf-8")
    (roots / "beta").mkdir()
    (roots / "beta" / "STATUS.md").write_text("# status\n", encoding="utf-8")   # a default pickup name only
    (roots / "skipme" / "gamma").mkdir(parents=True)
    (roots / "skipme" / "gamma" / "PICK.md").write_text("# pick\n", encoding="utf-8")
    found = discover([roots], surface=zebra.cfg.surface)
    assert [(p.name, Path(p.pickup).name) for p in found] == [("alpha", "PICK.md")]
    created = bootstrap(zebra.store, [roots], surface=zebra.cfg.surface)
    assert [p.name for p in created] == ["alpha"]


def test_set_needs_validates_against_the_surface(zebra):
    from dragonos.orchestrator.tools import Changes, build_handlers
    zebra.store.save(Item(id="N-1", kind="task", state="open", title="plain", project="r"))
    tools = build_handlers(zebra.store, LaneStore(zebra.store), zebra.cfg, Changes())

    def run(args):
        return asyncio.run(tools["set_needs"](args))["content"][0]["text"]

    assert json.loads(run({"id": "N-1", "needs": ["zebra-cap"], "note": "x"}))["extra"]["needs"] == ["zebra-cap"]
    assert run({"id": "N-1", "needs": ["browser"], "note": "x"}) == "error: unknown capability: browser"
    asyncio.run(tools["import_queues"]({}))
    assert {(i.extra.get("queue_id"), i.klass) for i in zebra.store.list_items() if i.source == "decision-queue"} \
        == {("ZB-1", "zebra")}


@pytest.fixture
def served(zebra, login):
    zebra.store.save(Item(id="Z-1", kind="task", state="open", title="ride the zebra", project="r"))
    runner = Runner(zebra.store, zebra.cfg, client_factory=make_factory({}, []))
    runner.start_thread()
    hub = EventHub()
    hub.bind_bus(zebra.store.bus)
    server = make_server(zebra.store, zebra.cfg, runner=runner, hub=hub)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    token = server.devices.add("laptop", "laptop")
    cookie = login(server)
    try:
        yield SimpleNamespace(server=server, token=token, cookie=cookie, store=zebra.store)
    finally:
        server.shutdown()
        hub.close()
        server.server_close()
        thread.join(timeout=5)
        runner.shutdown()


def _call(s, method: str, path: str, body=None, *, token: str | None = None, cookie: str | None = None):
    host, port = s.server.server_address[:2]
    conn = http.client.HTTPConnection(host, port, timeout=5)
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if cookie:
        headers["Cookie"] = cookie
    conn.request(method, path, None if body is None else json.dumps(body).encode("utf-8"), headers)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    return r.status, json.loads(raw.decode("utf-8")) if raw else None


def test_every_config_path_honours_the_surface(served):
    s = served
    status, item = _call(s, "GET", "/api/items/Z-1", cookie=s.cookie)
    assert status == 200 and item["placement"]["needs"] == ["zebra-cap"]
    assert _call(s, "GET", "/api/host/work?wait=0&caps=zebra-cap", token=s.token)[0] == 200
    status, body = _call(s, "GET", "/api/host/work?wait=0&caps=browser", token=s.token)
    assert status == 400 and body == {"error": "unknown capability: browser"}
    assert _call(s, "POST", "/api/items/Z-1/needs", {"needs": ["zebra-cap"]}, cookie=s.cookie)[0] == 200
    status, body = _call(s, "POST", "/api/items/Z-1/needs", {"needs": ["browser"]}, cookie=s.cookie)
    assert status == 400 and body == {"error": "unknown capability: browser"}
    status, data = _call(s, "GET", "/api/status", cookie=s.cookie)
    assert status == 200
    assert (data["capability_words"], data["surface"]) == (["zebra-cap"], "config")
