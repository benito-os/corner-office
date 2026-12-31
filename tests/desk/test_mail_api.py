"""Hubs build Phase 7b audit fix, over HTTP: mail items (gmail-queue, mail-brief) reach only the owner's phone and
desk sessions. A TV session (its regular layout embeds the desk page, which loads /api/items) and a lane host's
token never list or read them (404 by id, the ledger too). A list hold or Later on a gmail question is 409
``read-only``."""
from __future__ import annotations

import http.client
import json
import threading

import pytest

from dragonos.config import Config
from dragonos.desk.events import EventHub
from dragonos.desk.server import make_server
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.voice.engine import VoiceEngine

from tests.voice.test_engine_screen import FakeClock

G = "G-140@df983492"
M = "MAIL-2026-12-01"
OPTIONS = [Option("archive", "Archive", True), Option("keep", "Keep"), Option("always-archive", "Always archive sender"),
           Option("remind", "Remind")]


@pytest.fixture
def desk(tmp_path):
    store = Store(tmp_path / "store")
    store.save(Item(id=G, kind="ask", state="needs-owner", title="Weekly deals from Northwind", klass="other",
                    source="gmail-queue", project="mail-routine", options=OPTIONS, extra={"nonce": "K7Q2"}))
    store.save(Item(id=M, kind="flag", state="needs-owner", title="Mail brief 2026-12-01", source="mail-brief",
                    options=[Option("seen", "Seen", True)], extra={"mail_brief_date": "2026-12-01"}))
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control",
                    options=[Option("yes", "Yes", True), Option("no", "No")]))
    store.ledger(G, by="dragonos", note="re-import")
    cfg = Config(store=store.root, port=0)
    hub, lock = EventHub(), threading.Lock()
    hub.bind_bus(store.bus)
    engine = VoiceEngine(store, hub, cfg.voice, desk_lock=lock, clock=FakeClock(), state_dir=tmp_path / "state")
    server = make_server(store, cfg, engine=engine)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server, store
    finally:
        server.shutdown()
        engine.close()
        hub.close()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def call(server, method: str, path: str, body=None, *, cookie=None, token=None) -> tuple[int, object]:
    host, port = server.server_address[:2]
    conn = http.client.HTTPConnection(host, port, timeout=5)
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if cookie:
        headers["Cookie"] = cookie
    if token:
        headers["Authorization"] = f"Bearer {token}"
    conn.request(method, path, None if body is None else json.dumps(body).encode("utf-8"), headers)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    return r.status, json.loads(raw.decode("utf-8")) if raw else None


def ids(server, **auth) -> list[str]:
    status, rows = call(server, "GET", "/api/items", **auth)
    assert status == 200, rows
    return sorted(r["id"] for r in rows)


def test_phone_and_desk_see_mail(desk, login):
    server, _ = desk
    for kind in ("phone", "desk"):
        cookie = login(server, kind)
        assert ids(server, cookie=cookie) == sorted([G, M, "X-1"])
        assert call(server, "GET", f"/api/items/{G}", cookie=cookie)[0] == 200


def test_tv_session_never_sees_mail(desk, login):
    """The TV's session; the desk page its regular layout embeds rides the same cookie (a tv token opens no other
    mode), so it loads /api/items as the TV."""
    server, _ = desk
    cookie = login(server, "tv")
    assert ids(server, cookie=cookie) == ["X-1"]
    for iid in (G, M):
        assert call(server, "GET", f"/api/items/{iid}", cookie=cookie)[0] == 404
        assert call(server, "GET", f"/api/items/{iid}/ledger", cookie=cookie)[0] in (403, 404)   # 403: route
        assert call(server, "GET", f"/api/items/{iid}/lane", cookie=cookie)[0] in (403, 404)


def test_lane_host_token_never_sees_mail(desk):
    server, _ = desk
    token = server.devices.add("laptop", "laptop")
    assert ids(server, token=token) == ["X-1"]
    for iid in (G, M):
        assert call(server, "GET", f"/api/items/{iid}", token=token)[0] == 404
        status, body = call(server, "GET", f"/api/items/{iid}/ledger", token=token)
        assert status == 404 and "re-import" not in json.dumps(body)
    assert call(server, "GET", "/api/items/X-1/ledger", token=token)[0] == 200


def test_list_hold_and_later_on_a_gmail_question_are_read_only(desk, login):
    server, store = desk
    phone = login(server, "phone")
    stamp = store.get(G).updated
    status, body = call(server, "POST", f"/api/items/{G}/answer",
                        {"option_id": "archive", "text": "", "updated": stamp, "hold": True}, cookie=phone)
    assert status == 409 and body["error"] == "read-only"
    status, body = call(server, "POST", f"/api/items/{G}/later", {"later": True, "updated": stamp}, cookie=phone)
    assert status == 409 and body["error"] == "read-only"
    status, body = call(server, "POST", f"/api/items/{G}/answer",
                        {"option_id": "archive", "text": "", "updated": stamp}, cookie=phone)
    assert status == 409 and body["error"] == "read-only"
    assert store.get(G).state == "needs-owner"


def test_tv_cannot_answer_a_mail_item_and_learns_nothing(desk, login):
    """The answer route acts on an id without ``_item``: a TV session's answer to a mail item is 404 before any
    write, with no brief text and no nonce in the reply."""
    server, store = desk
    tv = login(server, "tv")
    for iid, option in ((G, "archive"), (M, "seen")):
        status, body = call(server, "POST", f"/api/items/{iid}/answer",
                            {"option_id": option, "text": "", "updated": store.get(iid).updated}, cookie=tv)
        assert status == 404 and body == {"error": "not found"}
        assert store.get(iid).state == "needs-owner"
    status, _ = call(server, "POST", "/api/items/X-1/answer",
                     {"option_id": "yes", "text": "", "updated": store.get("X-1").updated}, cookie=tv)
    assert status != 404


def test_lane_host_cannot_attach_an_image_to_a_mail_item(desk):
    server, _ = desk
    token = server.devices.add("laptop", "laptop")
    for iid in (G, M):
        assert call(server, "POST", f"/api/items/{iid}/images", {"data": "x"}, token=token)[0] == 404
    assert call(server, "POST", "/api/items/X-1/images", {"data": "x"}, token=token)[0] == 400   # a bad image


def test_mail_hidden_also_checks_the_session_mode():
    """A phone or desk device in a session whose mode is not phone or desk (the mode clause) never sees mail."""
    from types import SimpleNamespace
    from dragonos.desk.item_routes import ItemRoutesMixin
    mail = Item(id=G, kind="ask", state="needs-owner", title="t", source="gmail-queue")
    plain = Item(id="X-1", kind="ask", state="needs-owner", title="t")

    def caller(kind, mode):
        return SimpleNamespace(principal=SimpleNamespace(kind=kind, session=SimpleNamespace(mode=mode)),
                               MAIL_KINDS=ItemRoutesMixin.MAIL_KINDS)

    hidden = ItemRoutesMixin._mail_hidden
    assert hidden(caller("desk", "desk"), mail) is False and hidden(caller("phone", "phone"), mail) is False
    assert hidden(caller("desk", "tv"), mail) is True and hidden(caller("phone", "tv"), mail) is True
    assert hidden(caller("tv", "tv"), mail) is True and hidden(caller("desk", "tv"), plain) is False
