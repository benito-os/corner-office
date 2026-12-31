"""Plan 5b Task 4: GET /api/push/key, POST /api/push/subscribe and /api/push/unsubscribe."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest
import yaml

from dragonos.config import Config
from dragonos.desk.devices import DeviceRegistry
from dragonos.desk.server import make_server
from dragonos.push_store import PushStore
from dragonos.store.store import Store

SUB = {"endpoint": "https://push.example.com/send/abc",
       "keys": {"p256dh": "BPhoneKey_-=", "auth": "authSecret"}}


def _serve(tmp_path, quiet_hours: str = "", **kwargs):
    store = Store(tmp_path / "store")
    devices = DeviceRegistry(tmp_path / "devices.yml")
    server = make_server(store, Config(store=store.root, port=0, quiet_hours=quiet_hours), devices=devices,
                         **kwargs)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, thread, store, f"http://{host}:{port}", devices


@pytest.fixture
def desk(tmp_path):
    started = []

    def start(**kwargs):
        server, thread, store, base, devices = _serve(tmp_path, **kwargs)
        started.append((server, thread, store))
        return base, devices

    try:
        yield start
    finally:
        for server, thread, store in started:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            store.close()


def _call(url: str, body=None, cookie: str | None = None, method: str | None = None):
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    data = None if body is None else (body if isinstance(body, bytes)
                                      else json.dumps(body).encode("utf-8"))
    req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"),
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def _login(base: str, devices: DeviceRegistry, name: str, kind: str) -> str:
    token = devices.add(name, kind)
    req = urllib.request.Request(
        f"{base}/api/hello", method="POST", headers={"Content-Type": "application/json"},
        data=json.dumps({"device": name, "mode": kind, "token": token}).encode("utf-8"))
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.status == 200
        return r.headers.get("Set-Cookie").split(";", 1)[0]


def test_key_null_when_off(desk):
    base, devices = desk()
    cookie = _login(base, devices, "phone1", "phone")
    assert _call(f"{base}/api/push/key", cookie=cookie) == (200, {"key": None, "quiet_hours": ""})


def test_key_when_on(desk, tmp_path):
    base, devices = desk(pushes=PushStore(tmp_path / "push.yml"), push_key="pub")
    cookie = _login(base, devices, "tv1", "tv")
    assert _call(f"{base}/api/push/key", cookie=cookie) == (200, {"key": "pub", "quiet_hours": ""})


def test_push_key_carries_quiet_hours(desk, tmp_path):
    """Hearth G3 (R8): the reply carries the config's quiet_hours string, read-only ("" when unset)."""
    base, devices = desk(pushes=PushStore(tmp_path / "push.yml"), push_key="pub", quiet_hours="22:00-07:00")
    cookie = _login(base, devices, "phone1", "phone")
    assert _call(f"{base}/api/push/key", cookie=cookie) == (200, {"key": "pub", "quiet_hours": "22:00-07:00"})


def test_subscribe_off_is_409(desk, tmp_path):
    base, devices = desk()
    cookie = _login(base, devices, "phone1", "phone")
    assert _call(f"{base}/api/push/subscribe", SUB, cookie) == (409, {"error": "push is off"})
    # a key without a store (and the reverse) is off too
    base2, devices2 = desk(push_key="pub")
    cookie2 = _login(base2, devices2, "phone2", "phone")  # one devices.yml
    assert _call(f"{base2}/api/push/subscribe", SUB, cookie2) == (409, {"error": "push is off"})


def test_subscribe_stores_for_session_device(desk, tmp_path):
    path = tmp_path / "push.yml"
    pushes = PushStore(path)
    base, devices = desk(pushes=pushes, push_key="pub")
    cookie = _login(base, devices, "phone1", "phone")
    body = {**SUB, "expirationTime": None, "device": "someone-else"}
    assert _call(f"{base}/api/push/subscribe", body, cookie) == (200, {"ok": True})
    assert pushes.all() == [("phone1", SUB)]
    rows = yaml.safe_load(path.read_text(encoding="utf-8"))["subscriptions"]
    assert len(rows) == 1
    assert set(rows[0]) == {"device", "endpoint", "keys", "added"}
    assert rows[0]["device"] == "phone1" and rows[0]["keys"] == SUB["keys"]


def test_subscribe_bad_body_400(desk, tmp_path):
    pushes = PushStore(tmp_path / "push.yml")
    base, devices = desk(pushes=pushes, push_key="pub")
    cookie = _login(base, devices, "phone1", "phone")
    status, body = _call(f"{base}/api/push/subscribe",
                         {**SUB, "endpoint": "http://push.example.com/send/abc"}, cookie)
    assert status == 400
    assert isinstance(body["error"], str) and "push.example.com" not in body["error"]
    status, _ = _call(f"{base}/api/push/subscribe", b"not json", cookie)
    assert status == 400
    assert pushes.all() == []


def test_unsubscribe_only_own_device(desk, tmp_path):
    pushes = PushStore(tmp_path / "push.yml")
    pushes.add("phone2", SUB)
    base, devices = desk(pushes=pushes, push_key="pub")
    cookie = _login(base, devices, "phone1", "phone")
    url = f"{base}/api/push/unsubscribe"
    assert _call(url, {"endpoint": SUB["endpoint"]}, cookie) == (200, {"removed": False})
    assert pushes.all() == [("phone2", SUB)]
    own = {**SUB, "endpoint": "https://push.example.com/send/own"}
    assert _call(f"{base}/api/push/subscribe", own, cookie) == (200, {"ok": True})
    assert _call(url, {"endpoint": own["endpoint"]}, cookie) == (200, {"removed": True})
    assert pushes.all() == [("phone2", SUB)]
    status, _ = _call(url, {"endpoint": 5}, cookie)
    assert status == 400


def test_tv_session_cannot_subscribe(desk, tmp_path):
    pushes = PushStore(tmp_path / "push.yml")
    base, devices = desk(pushes=pushes, push_key="pub")
    cookie = _login(base, devices, "tv1", "tv")
    status, _ = _call(f"{base}/api/push/subscribe", SUB, cookie)
    assert status == 403
    status, _ = _call(f"{base}/api/push/unsubscribe", {"endpoint": SUB["endpoint"]}, cookie)
    assert status == 403
    assert pushes.all() == []
