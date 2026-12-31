"""v0.12.2 G1 over HTTP: ``POST /api/items/<id>/answer {hold: true}`` holds a list answer 20 s (phone and desk
sessions), ``POST /api/items/<id>/undo`` takes it back, item JSON carries ``held``, and each step publishes a change
frame. The engine runs on a fake clock; tests tick it by hand."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from dragonos.config import Config
from dragonos.desk.events import EventHub
from dragonos.desk.server import make_server
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.voice.engine import VoiceEngine

from tests.voice.test_engine_screen import FakeClock

from .test_sse_api import SSE


class Desk:
    pass


@pytest.fixture
def desk(tmp_path):
    store = Store(tmp_path / "store")
    for iid in ("S-1", "S-2"):
        store.save(Item(id=iid, kind="ask", state="needs-owner", title=f"thing {iid}",
                        options=[Option("yes", "Yes", True), Option("no", "No")]))
    store.save(Item(id="C-1", kind="approval", state="needs-owner", title="pay it", klass="money",
                    options=[Option("approve", "Approve", True), Option("skip", "Skip")]))
    cfg = Config(store=store.root, port=0)
    hub, lock, clock = EventHub(), threading.Lock(), FakeClock()
    hub.bind_bus(store.bus)
    engine = VoiceEngine(store, hub, cfg.voice, desk_lock=lock, clock=clock)
    server = make_server(store, cfg, engine=engine)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    d = Desk()
    d.base, d.store, d.server, d.engine, d.clock = f"http://{host}:{port}", store, server, engine, clock
    try:
        yield d
    finally:
        server.shutdown()
        engine.close()
        hub.close()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def call(d, path: str, body: dict | None = None, cookie: str | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(d.base + path, data=data, method="POST" if body is not None else "GET",
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def hold(d, iid: str, cookie: str, option: str = "yes", **extra) -> tuple[int, dict]:
    updated = d.store.get(iid).updated
    return call(d, f"/api/items/{iid}/answer", {"option_id": option, "text": "", "updated": updated,
                                                "hold": True, **extra}, cookie)


def test_answer_hold_202_and_item_held(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    status, body = hold(desk, "S-1", phone)
    assert status == 202, body
    assert body == {"held": {"id": "S-1", "label": "Yes", "ms": 20000, "group": ""}}
    status, item = call(desk, "/api/items/S-1", cookie=phone)
    assert status == 200 and item["state"] == "needs-owner"
    assert item["held"]["label"] == "Yes" and item["held"]["mine"] is True and item["held"]["group"] == ""
    assert 0 <= item["held"]["ms_left"] <= 20000
    status, items = call(desk, "/api/items?state=needs-owner", cookie=phone)
    assert {i["id"]: "held" in i for i in items} == {"S-1": True, "S-2": False, "C-1": False}
    other = login(desk.server, "phone", name="phone-2")
    status, item = call(desk, "/api/items/S-1", cookie=other)
    assert item["held"]["mine"] is False
    desk.clock.now += 20
    desk.engine.tick()
    status, item = call(desk, "/api/items/S-1", cookie=phone)
    assert item["state"] == "done" and "held" not in item
    assert "phone: yes" in desk.store.ledger_for("S-1")[-1]


def test_desk_session_holds_too(desk, login):
    cookie = login(desk.server, "desk")
    status, body = hold(desk, "S-1", cookie)
    assert status == 202, body
    desk.engine.close()
    assert "desk: yes" in desk.store.ledger_for("S-1")[-1]


def test_undo_route_200_then_409(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    assert hold(desk, "S-1", phone)[0] == 202
    other = login(desk.server, "phone", name="phone-2")
    assert call(desk, "/api/items/S-1/undo", {}, other) == (403, {"error": "not yours"})
    assert call(desk, "/api/items/S-1/undo", {}, phone) == (200, {"undone": "S-1"})
    assert call(desk, "/api/items/S-1/undo", {}, phone) == (409, {"error": "too late"})
    desk.clock.now += 30
    desk.engine.tick()
    assert desk.store.get("S-1").state == "needs-owner"


def test_other_device_hold_409_first_kept(desk, login):
    phone = login(desk.server, "phone", name="phone-1")
    assert hold(desk, "S-1", phone)[0] == 202
    other = login(desk.server, "phone", name="phone-2")
    status, body = hold(desk, "S-1", other, option="no")
    assert status == 409 and body["error"] == "held"
    assert call(desk, "/api/items/S-1/undo", {}, phone) == (200, {"undone": "S-1"})


def test_tv_session_hold_400(desk, login):
    tv = login(desk.server, "tv")
    status, body = hold(desk, "S-1", tv)
    assert (status, body) == (400, {"error": "hold is for lists"})
    assert desk.engine.held_info("tv") == {}
    assert desk.store.get("S-1").state == "needs-owner"


def test_hold_must_be_a_bool(desk, login):
    phone = login(desk.server, "phone")
    status, body = hold(desk, "S-1", phone, hold="yes")
    assert (status, body) == (400, {"error": "hold must be true or false"})


def test_hold_card_only_409_nothing_held(desk, login):
    phone = login(desk.server, "phone")
    status, body = hold(desk, "C-1", phone, option="approve")
    assert status == 409 and body["error"] == "card-only"
    assert desk.engine.held_info("phone") == {}
    assert desk.store.get("C-1").state == "needs-owner"


def test_hold_stale_409(desk, login):
    phone = login(desk.server, "phone")
    status, body = call(desk, "/api/items/S-1/answer", {"option_id": "yes", "updated": "2000-01-01T00:00:00Z",
                                                        "hold": True}, phone)
    assert status == 409 and body["error"] == "stale"


def test_answer_without_hold_is_immediate(desk, login):
    phone = login(desk.server, "phone")
    status, body = hold(desk, "S-1", phone, hold=False)
    assert status == 200 and body["state"] == "done"
    status, body = call(desk, "/api/items/S-2/answer", {"option_id": "yes"}, phone)
    assert status == 200 and body["state"] == "done"


def _count(key: str, state: str, n: int):
    return lambda frames: sum(f.get("type") == "change" and f.get("key") == key and f.get("state") == state
                              for _, f in frames) >= n


def test_hold_publishes_change_frames(desk, login):
    phone = login(desk.server, "phone")
    sse = SSE(desk.server, phone)
    try:
        assert sse.r.status == 200
        assert hold(desk, "S-1", phone)[0] == 202
        assert _count("S-1", "needs-owner", 1)(sse.frames(_count("S-1", "needs-owner", 1)))
        assert call(desk, "/api/items/S-1/undo", {}, phone)[0] == 200
        assert _count("S-1", "needs-owner", 1)(sse.frames(_count("S-1", "needs-owner", 1)))
        assert hold(desk, "S-1", phone)[0] == 202
        assert _count("S-1", "needs-owner", 1)(sse.frames(_count("S-1", "needs-owner", 1)))
        desk.clock.now += 20
        desk.engine.tick()
        assert _count("S-1", "done", 1)(sse.frames(_count("S-1", "done", 1)))
    finally:
        sse.close()
