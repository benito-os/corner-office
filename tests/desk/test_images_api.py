"""v0.16.0: GET /api/images/<name> (served by name, strict headers) and POST /api/items/<id>/images (the attach)."""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from dragonos import images
from dragonos.config import Config
from dragonos.desk import image_routes
from dragonos.desk.server import make_server
from dragonos.store.items import Item, Option
from dragonos.store.store import Store

from test_images import SVG, png_bytes   # tests/ is on sys.path (rootdir conftest, prepend import mode)


@pytest.fixture
def served(tmp_path: Path, login):
    store = Store(tmp_path / "store")
    store.save(Item(id="NOVA-x", kind="approval", state="needs-owner", title="NOVA · kite", body="b",
                    source="nova", options=[Option("approve", "Approve")]))
    server = make_server(store, Config(store=store.root, port=0))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", store, server, login
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def request(url: str, *, method: str = "GET", body: bytes | None = None, headers: dict | None = None,
            opener=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with (opener or urllib.request).urlopen(req, timeout=5) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def attach_body(data: bytes, **kw) -> bytes:
    return json.dumps({"data": base64.b64encode(data).decode(), **kw}).encode()


JSON = {"Content-Type": "application/json"}


def test_get_needs_a_session(served):
    base, store, server, login = served
    meta = images.put(store.root, png_bytes())
    assert request(f"{base}/api/images/{meta['id']}")[0] == 401


@pytest.mark.parametrize("kind", ["tv", "phone", "desk"])
def test_page_kinds_get_the_file_with_strict_headers(served, kind):
    base, store, server, login = served
    login(server, kind=kind)
    meta = images.put(store.root, SVG)
    status, body, headers = request(f"{base}/api/images/{meta['id']}")
    assert status == 200 and body == (store.root / "images" / meta["id"]).read_bytes()
    assert headers["Content-Type"] == "image/svg+xml"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Content-Security-Policy"] == "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    assert headers["ETag"] == '"' + meta["id"].split(".")[0] + '"'
    assert "immutable" in headers["Cache-Control"] and "private" in headers["Cache-Control"]
    status, body, _ = request(f"{base}/api/images/{meta['id']}", headers={"If-None-Match": headers["ETag"]})
    assert status == 304 and body == b""


@pytest.mark.parametrize("name", ["..%2f..%2fstore.db", "%2e%2e/store.db", "a" * 64 + ".png/x", "x.png",
                                  "A" * 64 + ".png", "a" * 64 + ".gif", "", "a" * 64 + ".png%00"])
def test_only_stored_names_are_served(served, name):
    base, store, server, login = served
    login(server)
    (store.root / "images").mkdir(exist_ok=True)
    assert request(f"{base}/api/images/{name}")[0] == 404


def test_a_tampered_file_is_not_served(served):
    base, store, server, login = served
    login(server)
    meta = images.put(store.root, png_bytes())
    (store.root / "images" / meta["id"]).write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg" onload="x()"/>')
    assert request(f"{base}/api/images/{meta['id']}")[0] == 404


def test_desk_attaches_and_the_card_shows_it(served):
    base, store, server, login = served
    login(server, kind="desk")
    status, body, _ = request(f"{base}/api/items/NOVA-x/images", method="POST", headers=JSON,
                              body=attach_body(png_bytes(), role="source", alt="sample", caption="Sample 1"))
    assert status == 200, body
    reply = json.loads(body)
    assert reply["changed"] is True and reply["image"]["role"] == "source"
    item = json.loads(request(f"{base}/api/items/NOVA-x")[1])
    assert item["card"]["images"][0]["url"] == "/api/images/" + reply["image"]["id"]
    assert any("image attached: source" in line for line in store.ledger_for("NOVA-x"))
    status, body, _ = request(f"{base}/api/items/NOVA-x/images", method="POST", headers=JSON,
                              body=attach_body(png_bytes(), role="source", alt="sample", caption="Sample 1"))
    assert status == 200 and json.loads(body)["changed"] is False


@pytest.mark.parametrize("kind", ["tv", "phone"])
def test_tv_and_phone_cannot_attach(served, kind):
    base, store, server, login = served
    login(server, kind=kind)
    status, _, _ = request(f"{base}/api/items/NOVA-x/images", method="POST", headers=JSON,
                           body=attach_body(png_bytes()))
    assert status == 403
    assert "images" not in store.get("NOVA-x").extra


def test_laptop_bearer_attaches(served):
    base, store, server, login = served
    token = server.devices.add("laptop", "laptop")
    status, body, _ = request(f"{base}/api/items/NOVA-x/images", method="POST",
                              headers={**JSON, "Authorization": f"Bearer {token}"},
                              body=attach_body(SVG, role="draft"))
    assert status == 200, body
    assert store.get("NOVA-x").extra["images"][0]["role"] == "draft"


def test_dragon_host_token_cannot_attach(served):
    base, store, server, login = served
    token = server.devices.add("box2", "host", role="box", dragon=True)
    status, _, _ = request(f"{base}/api/items/NOVA-x/images", method="POST",
                           headers={**JSON, "Authorization": f"Bearer {token}"}, body=attach_body(png_bytes()))
    assert status == 403


@pytest.mark.parametrize("body,code", [
    (json.dumps({"data": "!!!"}).encode(), 400),
    (json.dumps({"data": base64.b64encode(b"GIF89a").decode()}).encode(), 400),
    (attach_body(png_bytes(), role="nope"), 400),
    (attach_body(png_bytes(), alt=5), 400),
    (attach_body(b'<svg xmlns="http://www.w3.org/2000/svg"><!DOCTYPE x></svg>'), 400),
])
def test_refused_attach(served, body, code):
    base, store, server, login = served
    login(server, kind="desk")
    status, reply, _ = request(f"{base}/api/items/NOVA-x/images", method="POST", headers=JSON, body=body)
    assert status == code, reply
    assert "images" not in store.get("NOVA-x").extra


def test_unknown_item_is_404_and_writes_no_file(served):
    base, store, server, login = served
    login(server, kind="desk")
    status, _, _ = request(f"{base}/api/items/NOPE-1/images", method="POST", headers=JSON,
                           body=attach_body(png_bytes()))
    assert status == 404
    assert not (store.root / "images").exists() or not any((store.root / "images").iterdir())


def test_oversized_body_is_413(served, monkeypatch):
    base, store, server, login = served
    login(server, kind="desk")
    monkeypatch.setattr(image_routes, "ATTACH_BODY_MAX", 1000)
    status, _, _ = request(f"{base}/api/items/NOVA-x/images", method="POST", headers=JSON,
                           body=attach_body(png_bytes() + b"\x00" * 2000))
    assert status == 413


def test_served_bytes_hash_to_the_name(served):
    base, store, server, login = served
    login(server)
    meta = images.put(store.root, png_bytes(5, 5))
    _, body, _ = request(f"{base}/api/images/{meta['id']}")
    assert hashlib.sha256(body).hexdigest() + ".png" == meta["id"]
