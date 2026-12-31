"""Plan 5 Task 3: the kind binding table on every /api route, laptop bearer tokens, via from the session."""
from __future__ import annotations

import json
import shutil
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from dragonos.adapters.decision_queue import import_file
from dragonos.config import Config
from dragonos.desk import access
from dragonos.desk.server import make_server
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store

from .test_api import FIXTURE

READS = ["/api/projects", "/api/items", "/api/items/X-1", "/api/items/X-1/lane", "/api/status",
         "/api/orchestrator", "/api/brief"]
VOICE = [f"/api/{n}" for n in ("control", "seen", "choose", "utterance", "audio")]
LANE = [f"/api/items/X-1/lane/{a}" for a in ("start", "send", "reply", "stop")]
# Plan 5e Task 7: a handoff and a needs correction follow the lane actions (desk and phone, never
# the tv) and the laptop's own `dragonos handoff` calls them too.
MOVE = [("POST", "/api/items/X-1/handoff"), ("POST", "/api/items/X-1/needs")]
LAPTOP = [("GET", "/api/host/work"), ("GET", "/api/items/X-1"), ("GET", "/api/projects"),
          ("GET", "/api/backups/latest"), ("PUT", "/api/lanes/X-1"),
          ("POST", "/api/lanes/X-1/transcript"), *MOVE]
# v0.12.2 G1: a list answer's undo (phone and desk, never the tv or the laptop).
LIST = [("POST", "/api/items/X-1/undo"),
        # v0.12.2 G2: Later per device and the bulk route (phone and desk, never the tv or the laptop).
        ("POST", "/api/items/X-1/later"), ("POST", "/api/bulk")]
# v0.13.0 Task 8: the sessions API (phone and desk, never the tv, the laptop or a host; Task 9: a host token
# reads the list, HOST_READS below).
SESSIONS = [("GET", "/api/sessions"), ("POST", "/api/sessions"),
            *(("POST", f"/api/sessions/S-1/{a}") for a in ("send", "reply", "stop", "close", "reopen", "mode",
                                                            "ring")),
            # Task 11 (G9): Make it a task and Open a session on this, the same kinds (matrix gains two routes).
            ("POST", "/api/sessions/S-1/task"), ("POST", "/api/items/X-1/session")]
# v0.13.0 Task 9 (G3, R13): the read tools' routes on a host token (laptop and host kinds), reads only.
HOST_READS = [("GET", "/api/items"), ("GET", "/api/items/X-1/ledger"), ("GET", "/api/projects/p/ledger"),
              ("GET", "/api/brief"), ("GET", "/api/sessions"), ("GET", "/api/sessions/S-1"),
              ("POST", "/api/sessions/S-1/proposals")]
# v0.13.0 Task 10 (G8): the pinned Dragon's store tools, kind host only (the route asks role box and the turn).
DRAGON = [("POST", f"/api/dragon/{n}") for n in ("file_task", "note", "start_session", "open_session_on_item",
                                                 "attach_session", "answer_card")]
# v0.14.0: the live-session strip: the page kinds read it, a hook token posts to it (and calls nothing else).
LIVE = [("GET", "/api/live-sessions"), ("POST", "/api/live-sessions")]
# v0.16.0: a card's image (every page kind) and the attach (desk, laptop, host; never tv or phone).
IMAGE_GET = ("GET", "/api/images/" + "a" * 64 + ".png")
IMAGE_POST = ("POST", "/api/items/X-1/images")
# Hubs Phase 9: a hub device's own cards (kind hub only; every cookie kind and every other token is 403)
HUB_CARDS = [("POST", "/api/hub/cards"), ("GET", "/api/hub/cards"), ("POST", "/api/hub/cards/HUB-x.k/withdraw")]
ALL_ROUTES = sorted({*LIVE, *HUB_CARDS, IMAGE_GET, IMAGE_POST, ("GET", "/api/events"), *(("GET", p) for p in READS),
                     *(("POST", p) for p in VOICE), *(("POST", p) for p in LANE),
                     ("POST", "/api/items/X-1/answer"), ("POST", "/api/orchestrator/tick"), *LAPTOP,
                     *LIST, *SESSIONS, *HOST_READS, *DRAGON})


def _expected(kind: str) -> set[tuple[str, str]]:
    page = {("GET", "/api/events"), *(("GET", p) for p in READS), ("GET", "/api/live-sessions"), IMAGE_GET}
    if kind == "tv":
        return page | {("POST", p) for p in VOICE} | {("POST", "/api/items/X-1/answer"),
                                                     ("POST", "/api/items/X-1/lane/reply")}
    phone = (page | {("POST", "/api/items/X-1/answer")} | {("POST", p) for p in LANE} | set(MOVE)
             | set(LIST) | set(SESSIONS)
             | {("GET", "/api/sessions/S-1")})   # Task 7's thread read, listed since Task 9 (HOST_READS)
    if kind == "phone":
        return phone
    if kind == "desk":
        return phone | {("POST", "/api/orchestrator/tick"), IMAGE_POST}
    if kind == "laptop":
        return set(LAPTOP) | set(HOST_READS) | {IMAGE_POST}   # Task 9 conversion: plus the read tools' routes (R13)
    if kind == "host":   # v0.13.0 Task 3: a host device starts with the laptop's routes
        return set(LAPTOP) | set(HOST_READS) | set(DRAGON) | {IMAGE_POST}   # Task 10: plus Dragon's store routes
    if kind == "hook":
        return {("POST", "/api/live-sessions")}
    if kind == "hub":   # Hubs Phase 9: exactly four routes
        return {("POST", "/api/live-sessions"), *HUB_CARDS}
    return set()


CASES = [(kind, m, p, (m, p) in _expected(kind))
         for kind in ("tv", "phone", "desk", "laptop", "host", "bridge", "hook", "hub") for m, p in ALL_ROUTES]


@pytest.mark.parametrize("kind,method,path,ok", CASES + [
    ("tv", "POST", "/api/items/X/lane/start", False),
    ("phone", "POST", "/api/orchestrator/tick", False),
    ("desk", "GET", "/api/items//lane", False),            # <id> is one non-empty segment
    ("desk", "GET", "/api/items/a/b/lane", False),
    ("desk", "POST", "/api/items/X-1", False),
    ("laptop", "GET", "/api/status", False),   # Task 9 conversion: /api/items is a laptop read now (R13)
    ("laptop", "POST", "/api/sessions/S-1/send", False),
    ("bridge", "GET", "/v1/health", False),
    ("nobody", "GET", "/api/status", False),
])
def test_binding_table(kind, method, path, ok):
    assert access.allowed(kind, method, path) is ok


def test_hub_table_is_exactly_four_routes():
    """Hubs Phase 9 (design §1.1): the hub kind's whole table; ``hook`` keeps its one route."""
    assert set(access.TABLE["hub"]) == {("POST", "/api/live-sessions"), ("POST", "/api/hub/cards"),
                                        ("GET", "/api/hub/cards"), ("POST", "/api/hub/cards/<id>/withdraw")}
    assert len(access.TABLE["hub"]) == 4
    assert access.TABLE["hook"] == (("POST", "/api/live-sessions"),)
    for kind, routes in access.TABLE.items():   # no other kind reaches a hub card route
        if kind != "hub":
            assert not any(p.startswith("/api/hub/") for _, p in routes), kind
    for method, path in (("DELETE", "/api/hub/cards/HUB-x.k"), ("GET", "/api/hub/cards/HUB-x.k"),
                         ("POST", "/api/hub/cards/HUB-x.k/answer"), ("GET", "/api/items"),
                         ("GET", "/api/live-sessions"), ("POST", "/api/items/X-1/images")):
        assert not access.allowed("hub", method, path), (method, path)


def test_public_routes():
    for method, path in (("GET", "/"), ("GET", "/static/desk.js"), ("POST", "/api/hello"),
                         ("GET", "/badge")):
        assert access.public(method, path), (method, path)
    for method, path in (("GET", "/api/status"), ("GET", "/api/hello"), ("POST", "/badge"),
                         ("POST", "/")):
        assert not access.public(method, path), (method, path)
    for method, path in (("GET", "/api/status"), ("GET", "/api/hello"), ("PUT", "/api/lanes/X"),
                         ("GET", "/api")):
        assert access.guarded(method, path), (method, path)
    for method, path in (("POST", "/api/hello"), ("GET", "/"), ("GET", "/badge"), ("GET", "/nope"),
                         ("GET", "/apix"), ("GET", "/static/desk.js")):
        assert not access.guarded(method, path), (method, path)


@pytest.fixture
def served(tmp_path: Path):
    queue = tmp_path / "garden-ops" / "decision-queue.md"
    queue.parent.mkdir(parents=True)
    shutil.copyfile(FIXTURE, queue)
    store = Store(tmp_path / "store")
    store.save_project(Project(slug="garden-ops", path=queue.parent.as_posix(), name="garden-ops"))
    import_file(store, queue)
    store.save(Item(id="X-1", kind="task", state="open", title="Do X-1", project="garden-ops"))
    server = make_server(store, Config(store=store.root, port=0))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield server, f"http://{host}:{port}", store
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def _call(url: str, *, method: str = "GET", body: dict | None = None,
          headers: dict | None = None) -> tuple[int, object]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"} if data is not None else {}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    opener = urllib.request.build_opener()   # never the login fixture's cookie jar
    try:
        with opener.open(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_api_needs_a_session_on_loopback(served):
    _, base, _ = served
    assert _call(f"{base}/api/status") == (401, {"error": "hello first"})
    status, body = _call(f"{base}/api/items/X-1/answer", method="POST", body={"option_id": "yes"})
    assert (status, body) == (401, {"error": "hello first"})
    assert _call(f"{base}/api/nope") == (401, {"error": "hello first"})
    assert _call(f"{base}/nope") == (404, {"error": "not found"})   # not /api: no principal needed


def test_tv_session_reads_desk_bands(served, login):
    server, base, _ = served
    cookie = {"Cookie": login(server, kind="tv")}
    status, items = _call(f"{base}/api/items", headers=cookie)
    assert status == 200 and any(i["id"] == "X-1" for i in items)
    status, body = _call(f"{base}/api/items/X-1/lane/start", method="POST", body={}, headers=cookie)
    assert (status, body) == (403, {"error": "not allowed for tv"})
    status, body = _call(f"{base}/api/orchestrator/tick", method="POST", body={}, headers=cookie)
    assert (status, body) == (403, {"error": "not allowed for tv"})
    assert _call(f"{base}/api/nope", headers=cookie) == (404, {"error": "not found"})


def test_laptop_bearer_reads_item_not_status(served):
    # Task 9 conversion (R13): the list is a laptop read now (the read tools); the desk bands' status is not.
    server, base, _ = served
    bearer = {"Authorization": f"Bearer {server.devices.add('laptop', 'laptop')}"}
    status, item = _call(f"{base}/api/items/X-1", headers=bearer)
    assert status == 200 and item["id"] == "X-1"
    assert _call(f"{base}/api/projects", headers=bearer)[0] == 200
    assert _call(f"{base}/api/items", headers=bearer)[0] == 200
    assert _call(f"{base}/api/status", headers=bearer) == (403, {"error": "not allowed for laptop"})
    assert _call(f"{base}/api/events", headers=bearer) == (403, {"error": "not allowed for laptop"})
    status, body = _call(f"{base}/api/items/X-1/answer", method="POST", body={"option_id": "yes"},
                         headers=bearer)
    assert (status, body) == (403, {"error": "not allowed for laptop"})
    # Task 5's routes: the table lets the laptop in (this desk has no backup and no runner)
    assert _call(f"{base}/api/backups/latest", headers=bearer) == (404, {"error": "no backup"})
    status, body = _call(f"{base}/api/lanes/X-1", method="PUT", body={}, headers=bearer)
    assert (status, body) == (409, {"error": "lanes are not running"})
    assert _call(f"{base}/api/lanes/X-1", method="PUT", body={}) == (401, {"error": "hello first"})
    assert _call(f"{base}/api/items/X-1",
                 headers={"Authorization": "Bearer " + "x" * 32}) == (401, {"error": "hello first"})


def test_cookie_session_comes_before_a_bearer(served, login):
    server, base, _ = served
    headers = {"Cookie": login(server, kind="phone"),
               "Authorization": f"Bearer {server.devices.add('laptop', 'laptop')}"}
    # Task 9 conversion: /api/status (a laptop may list items now, R13; not read the status)
    assert _call(f"{base}/api/status", headers=headers)[0] == 200   # phone may; laptop may not


def test_laptop_bearer_is_checked_outside_the_desk_lock(served):
    server, base, _ = served
    bearer = {"Authorization": f"Bearer {server.devices.add('laptop', 'laptop')}"}
    result = {}

    def call():   # Task 9 conversion: /api/status (/api/items is a laptop read now, R13)
        result["r"] = _call(f"{base}/api/status", headers=bearer)

    with server.desk_lock:   # a refused bearer answers without waiting for the desk lock
        t = threading.Thread(target=call)
        t.start()
        t.join(timeout=5)
    assert result.get("r") == (403, {"error": "not allowed for laptop"})


def test_bridge_token_refused_off_v1(served):
    server, base, _ = served
    bearer = {"Authorization": f"Bearer {server.devices.add('bridge', 'bridge')}"}
    assert _call(f"{base}/api/items", headers=bearer) == (401, {"error": "hello first"})
    assert _call(f"{base}/api/items/X-1", headers=bearer) == (401, {"error": "hello first"})


def test_answer_via_is_the_session_mode(served, login):
    server, base, store = served
    item = next(i for i in store.list_items(state="needs-owner"))
    cookie = {"Cookie": login(server, kind="phone")}
    status, body = _call(f"{base}/api/items/{item.id}/answer", method="POST",
                         body={"option_id": "yes", "via": "tv"}, headers=cookie)
    assert status == 200 and body["state"] == "done"
    assert "phone: yes" in store.ledger_tail(1)[0]


def test_answer_bad_via_is_ignored(served, login):
    server, base, store = served
    item = next(i for i in store.list_items(state="needs-owner"))
    cookie = {"Cookie": login(server)}
    status, body = _call(f"{base}/api/items/{item.id}/answer", method="POST",
                         body={"option_id": "yes", "via": ["nope"]}, headers=cookie)
    assert status == 200 and "desk: yes" in store.ledger_tail(1)[0]


def test_badge_kinds(served):
    server, base, _ = served
    phone = server.devices.add("pad", "phone")
    laptop = server.devices.add("laptop", "laptop")
    status, body = _call(f"{base}/badge?token={phone}")
    assert status == 200 and isinstance(body, dict)
    assert _call(f"{base}/badge?token={laptop}") == (401, {"error": "unauthorized"})


def test_push_routes_by_kind():
    # Plan 5b Task 4: the public key is a page read; subscribe/unsubscribe follow the phone's writes
    key = ("GET", "/api/push/key")
    writes = [("POST", "/api/push/subscribe"), ("POST", "/api/push/unsubscribe")]
    for kind, ok in (("tv", True), ("phone", True), ("desk", True), ("laptop", False)):
        assert access.allowed(kind, *key) is ok, kind
    for kind, ok in (("phone", True), ("desk", True), ("tv", False), ("laptop", False)):
        for route in writes:
            assert access.allowed(kind, *route) is ok, (kind, route)
