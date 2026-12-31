"""The one page: "/" (two templates and boot.js) and the /static/ allowlist with its content types."""
from __future__ import annotations

import json
import struct
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from dragonos.config import Config
from dragonos.desk.server import STATIC, make_server
from dragonos.store.store import Store
from .test_api import get_status

WEB = Path(__file__).parents[2] / "dragonos" / "desk" / "web"
TYPES = {
    "client.js": "text/javascript", "boot.js": "text/javascript", "desk.js": "text/javascript",
    "tv.js": "text/javascript", "desk.css": "text/css", "tv.css": "text/css",
    "card.js": "text/javascript", "brief.js": "text/javascript", "sessions.js": "text/javascript",
    "live.js": "text/javascript",   # v0.14.0: the live-session strip
    "planner.js": "text/javascript",   # v0.18.0: the planner
    "card.css": "text/css", "tokens.css": "text/css",
    "dragon.svg": "image/svg+xml", "dragon-head.png": "image/png", "assets.json": "application/json",
    "manifest.webmanifest": "application/manifest+json", "sw.js": "text/javascript",
    "offline.html": "text/html",   # v0.14.4: the service worker's offline page
    "icon-192.png": "image/png", "icon-512.png": "image/png",
    "atkinson-hyperlegible-400.woff2": "font/woff2", "atkinson-hyperlegible-400-italic.woff2": "font/woff2",
    "atkinson-hyperlegible-700.woff2": "font/woff2",   # Hearth: self-hosted type (ledger R5)
    "brygada-1918-latin-wght-normal.woff2": "font/woff2",   # v0.12.2 T8: the site's display and mono faces (R17)
    "ibm-plex-mono-latin-400-normal.woff2": "font/woff2",
}
PWA = {"manifest.webmanifest": "application/manifest+json", "sw.js": "text/javascript; charset=utf-8",
       "icon-192.png": "image/png", "icon-512.png": "image/png"}


@pytest.fixture
def base(tmp_path: Path):
    store = Store(tmp_path / "store")
    server = make_server(store, Config(store=store.root, port=0))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_static_allowlist_is_exactly_the_page_files():
    assert set(STATIC) == set(TYPES)
    for name in STATIC:
        assert (WEB / name).is_file(), name


def test_every_static_name_is_served_with_its_type(base):
    for name, ctype in TYPES.items():
        status, body, got = get_status(f"{base}/static/{name}")
        assert status == 200, name
        assert got.startswith(ctype), (name, got)
        assert body == (WEB / name).read_bytes(), name


def test_page_and_static_files_revalidate(base):
    """A TV WebView never runs a stale tv.js after an upgrade: v0.14.4 revalidates every open (no-cache + ETag)
    instead of no-store, so an unchanged file is a 304."""
    for path in ["/", *(f"/static/{name}" for name in TYPES)]:
        with urllib.request.urlopen(base + path, timeout=5) as r:
            assert r.headers.get("Cache-Control") == "no-cache", path
            assert (r.headers.get("ETag") or "").startswith('"'), path


@pytest.mark.parametrize("path", ["/static/../x", "/static/app.js", "/static/app.css", "/static/index.html",
                                  "/static/%2e%2e%2fserver.py", "/static/", "/static/web/tv.js",
                                  "/static/artifacts/nova", "/app.js", "/dragon.svg"])
def test_anything_else_is_404(base, path):
    assert get_status(base + path)[0] == 404


def test_root_has_both_templates_and_boot(base):
    status, body, ctype = get_status(f"{base}/")
    assert status == 200 and ctype.startswith("text/html")
    page = body.decode("utf-8")
    assert '<template id="desk-view">' in page and '<template id="tv-view">' in page
    assert '<script type="module" src="/static/boot.js"></script>' in page
    assert '<meta name="viewport" id="viewport" content="width=device-width, initial-scale=1, interactive-widget=resizes-content">' in page
    tv = page[page.index('<template id="tv-view">'):]
    tv = tv[:tv.index("</template>")]
    # Hearth (T2 conversion): the drawn dragon is the hidden sprite, used inline by #dragon-art and #mark
    for needle in ('id="fit"', 'id="stage"', 'id="typebox"', 'id="dragon-art"', 'id="mark"', '<use href="#dragon"/>',
                   'id="keys"', 'id="held"', 'id="held-text"', 'id="held-bar"'):
        assert needle in tv, needle
    assert '<symbol id="dragon"' in page
    assert "app.js" not in page and "app.css" not in page


def test_boot_picks_the_view_by_mode():
    src = (WEB / "boot.js").read_text(encoding="utf-8")
    for needle in ('"(pointer: coarse) and (max-width: 700px)"', "width=1920, initial-scale=1",
                   'import("/static/tv.js")', 'import("/static/desk.js")', "dataset.mode", "dataset.embed"):
        assert needle in src, needle


# --- Plan 5b: the phone PWA (manifest, service worker, icons, page head) --------------------------------------


def test_pwa_files_served(base):
    for name, ctype in PWA.items():
        with urllib.request.urlopen(f"{base}/static/{name}", timeout=5) as r:
            assert r.status == 200, name
            assert r.headers.get("Content-Type") == ctype, name
            assert r.headers.get("Cache-Control") == "no-cache", name


def test_sw_allows_root_scope(base):
    for name in TYPES:
        with urllib.request.urlopen(f"{base}/static/{name}", timeout=5) as r:
            want = "/" if name == "sw.js" else None
            assert r.headers.get("Service-Worker-Allowed") == want, name


def test_manifest_fields():
    text = (WEB / "manifest.webmanifest").read_text(encoding="utf-8")
    m = json.loads(text)
    assert m["name"] == m["short_name"] == "DragonOS"
    assert m["start_url"] == "/?mode=phone" and m["scope"] == "/"
    assert m["display"] == "standalone"
    assert m["background_color"] == m["theme_color"] == "#140f0c"
    assert {i["sizes"] for i in m["icons"]} == {"192x192", "512x512"}
    assert all(i["type"] == "image/png" and i["purpose"] == "any" for i in m["icons"])
    assert {i["src"] for i in m["icons"]} == {"/static/icon-192.png", "/static/icon-512.png"}
    assert "token" not in text and "http" not in text


@pytest.mark.parametrize("name,size", [("icon-192.png", 192), ("icon-512.png", 512)])
def test_icons_are_pngs_of_their_size(name, size):
    data = (WEB / name).read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert data[12:16] == b"IHDR"
    assert struct.unpack(">II", data[16:24]) == (size, size)
    assert len(data) < 100_000


def test_index_head_links_manifest():
    page = (WEB / "index.html").read_text(encoding="utf-8")
    head = page[:page.index("</head>")]
    for needle in ('<link rel="manifest" href="/static/manifest.webmanifest">',
                   '<meta name="theme-color" content="#140f0c">',
                   '<link rel="apple-touch-icon" href="/static/icon-192.png">',
                   '<link rel="icon" href="/static/icon-192.png">'):
        assert needle in head, needle
    assert 'href="data:,"' not in head


# --- v0.14.4: ETag, 304, gzip; the API stays no-store ----------------------------------------------------------


def _raw(url: str, headers: dict[str, str]):
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_if_none_match_is_304_and_a_changed_file_is_200(base, monkeypatch):
    status, headers, _ = _raw(f"{base}/static/desk.js", {})
    etag = headers["ETag"]
    status, headers, body = _raw(f"{base}/static/desk.js", {"If-None-Match": etag})
    assert status == 304 and body == b"" and headers["ETag"] == etag
    assert headers["Cache-Control"] == "no-cache"
    status, _, _ = _raw(f"{base}/static/desk.js", {"If-None-Match": '"stale"'})
    assert status == 200
    status, _, _ = _raw(f"{base}/", {"If-None-Match": "W/" + _raw(f"{base}/", {})[1]["ETag"]})
    assert status == 304   # a weak validator from a proxy still matches
    from dragonos.desk import plumbing
    real = plumbing._web_bytes
    monkeypatch.setattr(plumbing, "_web_bytes", lambda name: real(name) + b"// upgraded")
    status, headers, body = _raw(f"{base}/static/desk.js", {"If-None-Match": etag})
    assert status == 200 and headers["ETag"] != etag and body.endswith(b"// upgraded")


def test_text_files_are_gzipped_when_asked(base):
    import gzip
    status, headers, body = _raw(f"{base}/static/desk.js", {"Accept-Encoding": "gzip, deflate, br"})
    assert status == 200 and headers.get("Content-Encoding") == "gzip"
    assert headers.get("Vary") == "Accept-Encoding"
    assert gzip.decompress(body) == (WEB / "desk.js").read_bytes()
    assert int(headers["Content-Length"]) == len(body) < len((WEB / "desk.js").read_bytes()) // 2
    etag = headers["ETag"]
    assert etag.endswith('-gz"')
    assert _raw(f"{base}/static/desk.js", {"Accept-Encoding": "gzip", "If-None-Match": etag})[0] == 304
    # the plain body's validator is not the gzipped one's
    assert _raw(f"{base}/static/desk.js", {"If-None-Match": etag})[0] == 200
    # binary files and refusals stay plain
    for url, enc in ((f"{base}/static/icon-192.png", "gzip"),
                     (f"{base}/static/atkinson-hyperlegible-400.woff2", "gzip"),
                     (f"{base}/static/desk.js", "gzip;q=0"), (f"{base}/static/desk.js", "identity")):
        status, headers, _ = _raw(url, {"Accept-Encoding": enc})
        assert status == 200 and "Content-Encoding" not in headers, (url, enc)


def test_api_stays_no_store(base):
    status, headers, _ = _raw(f"{base}/api/items", {})
    assert status == 401 and headers.get("Cache-Control") == "no-store" and "ETag" not in headers


def test_static_files_do_not_wait_on_the_desk_lock(tmp_path):
    """v0.14.4: a store import holding the desk lock no longer delays the page's style sheets."""
    store = Store(tmp_path / "store")
    server = make_server(store, Config(store=store.root, port=0))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        with server.desk_lock:
            assert get_status(f"http://{host}:{port}/static/desk.css")[0] == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
