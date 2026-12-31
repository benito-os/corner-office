"""POST /api/hello over HTTP: cookie shape, refusals, and the handler's session lookups."""
from __future__ import annotations

import email.message
import json
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from dragonos.config import Config
from dragonos.desk.devices import DeviceRegistry
from dragonos.desk.server import DeskHandler, make_server
from dragonos.desk.sessions import Sessions
from dragonos.store.store import Store


@pytest.fixture
def desk(tmp_path):
    store = Store(tmp_path / "store")
    devices = DeviceRegistry(tmp_path / "devices.yml")
    server = make_server(store, Config(store=store.root, port=0), devices=devices)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", port, devices
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def _post(url: str, data: bytes, ctype: str = "application/json", cookie: str | None = None):
    headers = {"Content-Type": ctype}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8")), r.headers
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8")), e.headers


def _hello(base: str, body: dict):
    return _post(f"{base}/api/hello", json.dumps(body).encode("utf-8"))


def test_hello_sets_httponly_strict_cookie(desk):
    base, port, devices = desk
    token = devices.add("tv-living", "tv")
    status, body, headers = _hello(base, {"device": "tv", "mode": "tv", "token": token})
    assert status == 200
    assert body == {"device": "tv-living", "kind": "tv", "mode": "tv", "audio": True}
    cookie = headers.get("Set-Cookie")
    assert cookie.startswith(f"dragonos_session_{port}=")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie
    value = cookie.split(";", 1)[0].split("=", 1)[1]
    assert len(value) >= 40
    assert token not in cookie
    assert headers.get("Cache-Control") == "no-store"


def test_hello_without_token_is_401_on_loopback(desk):
    base, port, _ = desk
    for mode in ("desk", "phone"):
        status, body, headers = _hello(base, {"device": "laptop", "mode": mode})
        assert (status, body) == (401, {"error": "token required"})
        assert headers.get("Set-Cookie") is None


def test_hello_desk_token(desk):
    base, _, devices = desk
    token = devices.add("study", "desk")
    status, body, headers = _hello(base, {"device": "x", "mode": "desk", "token": token})
    assert (status, body) == (200, {"device": "study", "kind": "desk", "mode": "desk", "audio": True})
    assert headers.get("Set-Cookie")
    laptop = devices.add("laptop", "laptop")
    status, body, headers = _hello(base, {"device": "x", "mode": "desk", "token": laptop})
    assert (status, body) == (403, {"error": "laptop tokens may not hello"})
    assert headers.get("Set-Cookie") is None


def test_hello_runs_outside_the_desk_lock(tmp_path):
    store = Store(tmp_path / "store")
    devices = DeviceRegistry(None)
    server = make_server(store, Config(store=store.root, port=0), devices=devices)
    assert server.devices is devices and server.sessions.registry is devices
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    token = devices.add("study", "desk")
    try:
        with server.desk_lock:   # a held desk lock never blocks a hello
            status, body, _ = _hello(f"http://{host}:{port}",
                                     {"device": "x", "mode": "desk", "token": token})
        assert status == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def test_login_fixture(login, tmp_path):
    store = Store(tmp_path / "s2")
    server = make_server(store, Config(store=store.root, port=0))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        cookie = login(server)
        port = server.server_address[1]
        assert cookie.startswith(f"dragonos_session_{port}=")
        session = server.sessions.get(cookie.split("=", 1)[1])
        assert (session.device, session.kind, session.mode) == ("desk", "desk", "desk")
        assert login(server) != cookie   # the same device hellos again
        tv = server.sessions.get(login(server, kind="tv").split("=", 1)[1])
        assert (tv.device, tv.kind, tv.mode) == ("tv", "tv", "tv")
        phone = server.sessions.get(login(server, mode="phone", name="pad").split("=", 1)[1])
        assert (phone.device, phone.kind, phone.mode) == ("pad", "desk", "phone")
        # the installed opener carries the latest cookie on plain urlopen calls
        assert any(isinstance(h, urllib.request.HTTPCookieProcessor)
                   for h in urllib.request._opener.handlers)
        assert [c.value for c in login.jar] == [phone.id]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def test_hello_tv_without_token_401(desk):
    base, _, _ = desk
    status, body, headers = _hello(base, {"device": "tv", "mode": "tv"})
    assert (status, body) == (401, {"error": "token required"})
    assert headers.get("Set-Cookie") is None
    status, body, _ = _hello(base, {"device": "tv", "mode": "tv", "token": "x" * 32})
    assert (status, body) == (401, {"error": "bad token"})


def test_hello_body_must_be_json(desk):
    base, _, _ = desk
    status, body, _ = _post(f"{base}/api/hello", b"device=tv", ctype="text/plain")
    assert status == 415
    status, body, _ = _post(f"{base}/api/hello", b"not json")
    assert (status, body) == (400, {"error": "body is not JSON"})


def test_deeply_nested_json_is_400_not_500(desk):
    """json.loads raises RecursionError on deep nesting; an unauthenticated caller got a 500 with the
    exception text and a logged traceback per request."""
    base, _, _ = desk
    deep = b"[" * 30000 + b"]" * 30000
    status, body, _ = _post(f"{base}/api/hello", deep)
    assert (status, body) == (400, {"error": "body is not JSON"})


def _handler(sessions: Sessions, port: int, cookie: str | None) -> DeskHandler:
    handler = DeskHandler.__new__(DeskHandler)
    handler.sessions = sessions
    handler.server = SimpleNamespace(server_address=("127.0.0.1", port))
    headers = email.message.Message()
    if cookie is not None:
        headers["Cookie"] = cookie
    handler.headers = headers
    return handler


def test_session_reads_the_port_cookie():
    registry = DeviceRegistry(None)
    sessions = Sessions(registry)
    desk_s = sessions.hello({"device": "laptop", "mode": "desk",
                             "token": registry.add("desk", "desk")})
    other = f"dragonos_session_9999={desk_s.id}"
    assert _handler(sessions, 8781, None)._session() is None
    assert _handler(sessions, 8781, other)._session() is None
    assert _handler(sessions, 8781, 'bad"cookie;;=')._session() is None
    h = _handler(sessions, 8781, f"x=1; dragonos_session_8781={desk_s.id}")
    assert h._session() is desk_s


# -- Plan 5b: the https origin, the portless tailnet host, the Secure cookie ----

TAILNET = "box.example-tailnet.ts.net"


@pytest.fixture
def https_desk(tmp_path):
    store = Store(tmp_path / "store")
    devices = DeviceRegistry(tmp_path / "devices.yml")
    cfg = Config(store=store.root, port=0, allowed_hosts=[TAILNET], public_url=f"https://{TAILNET}")
    server = make_server(store, cfg, devices=devices)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", port, devices
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def _hello_with(base: str, token: str, headers: dict, mode: str = "desk"):
    body = json.dumps({"device": "x", "mode": mode, "token": token}).encode("utf-8")
    req = urllib.request.Request(f"{base}/api/hello", data=body, method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8")), r.headers
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8")), e.headers


def test_https_origin_write_accepted(https_desk):
    base, _, devices = https_desk
    token = devices.add("phone", "desk")
    status, _, _ = _hello_with(base, token, {"Origin": f"https://{TAILNET}"})
    assert status == 200
    status, body, _ = _hello_with(base, token, {"Origin": "https://evil.example"})
    assert (status, body) == (403, {"error": "forbidden origin"})


def test_forwarded_https_hello_sets_secure(https_desk):
    base, _, devices = https_desk
    token = devices.add("phone", "desk")
    status, _, headers = _hello_with(base, token, {"X-Forwarded-Proto": "HTTPS, http"})
    assert status == 200
    cookie = headers.get("Set-Cookie")
    assert cookie.endswith("; Secure")
    assert "HttpOnly; SameSite=Strict; Path=/" in cookie


def test_public_url_host_hello_sets_secure(https_desk):
    base, _, devices = https_desk
    token = devices.add("phone", "desk")
    status, _, headers = _hello_with(base, token, {"Host": TAILNET})
    assert status == 200
    assert headers.get("Set-Cookie").endswith("; HttpOnly; SameSite=Strict; Path=/; Secure")


def test_http_hello_has_no_secure_flag(https_desk):
    base, port, devices = https_desk
    token = devices.add("tv-living", "tv")
    status, _, headers = _hello_with(base, token, {"Host": f"127.0.0.1:{port}"}, mode="tv")
    assert status == 200
    cookie = headers.get("Set-Cookie")
    assert "Secure" not in cookie
    assert cookie.endswith("; HttpOnly; SameSite=Strict; Path=/")
    status, _, headers = _hello_with(base, token, {"X-Forwarded-Proto": "http"}, mode="tv")
    assert status == 200 and "Secure" not in headers.get("Set-Cookie")


def test_http_origin_still_accepted(https_desk):
    base, port, devices = https_desk
    token = devices.add("tv-living", "tv")
    status, _, _ = _hello_with(base, token, {"Origin": f"http://127.0.0.1:{port}"}, mode="tv")
    assert status == 200
    status, _, _ = _hello_with(base, token, {"Origin": f"http://{TAILNET}:{port}"}, mode="tv")
    assert status == 200


# --- v0.14.4: a non-2xx /api answer is logged, never with its query, cookie or token ----------------------------


def test_non_2xx_api_answers_are_logged_without_secrets(desk, caplog):
    import logging
    base, port, devices = desk
    token = devices.add("phone-2", "phone")
    caplog.set_level(logging.INFO, logger="dragonos.desk")
    # a wrong token on hello: 401, logged with the path only
    status, _, _ = _hello(base, {"device": "phone", "mode": "phone", "token": "wrong-" + token})
    assert status == 401
    status, _, headers = _hello(base, {"device": "phone", "mode": "phone", "token": token})
    assert status == 200
    cookie = headers.get("Set-Cookie").split(";", 1)[0]
    req = urllib.request.Request(f"{base}/api/items/NOPE-1?token=s3cret&x=1", headers={"Cookie": cookie})
    try:
        urllib.request.urlopen(req, timeout=5)
    except urllib.error.HTTPError as e:
        assert e.code == 404
    lines = [r.getMessage() for r in caplog.records if r.name == "dragonos.desk"]
    assert any(line.startswith("desk: POST /api/hello -> 401 (-, ") and line.endswith(" ms)") for line in lines), lines
    assert any(line.startswith("desk: GET /api/items/NOPE-1 -> 404 (phone-2, ") for line in lines), lines
    text = "\n".join(lines)
    assert token not in text and "s3cret" not in text and cookie.split("=", 1)[1] not in text and "?" not in text
    # a 2xx answer and the page's files are not logged
    assert not any("-> 200" in line for line in lines)
    assert all(r.levelno == logging.INFO for r in caplog.records if "->" in r.getMessage())
