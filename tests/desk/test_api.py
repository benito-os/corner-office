"""Desk HTTP API: started on port 0 in a thread, exercised with urllib."""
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
from dragonos.desk.server import make_server
from dragonos.store.projects import Project
from dragonos.store.store import Store

FIXTURE = Path(__file__).parent.parent / "adapters" / "fixtures" / "garden-ops-decision-queue.md"


def get_json(url: str):
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(url: str, data: bytes, cookie: str | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def post_json_status(url: str, body: dict, cookie: str | None = None) -> tuple[int, dict]:
    return _post(url, json.dumps(body).encode("utf-8"), cookie)


def post_json(url: str, body: dict, cookie: str | None = None) -> dict:
    status, data = post_json_status(url, body, cookie)
    assert status == 200, (status, data)
    return data


def get_status(url: str) -> tuple[int, bytes, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("Content-Type", "")


@pytest.fixture
def tmp_queue(tmp_path: Path) -> Path:
    path = tmp_path / "garden-ops" / "decision-queue.md"
    path.parent.mkdir(parents=True)
    shutil.copyfile(FIXTURE, path)
    return path


class _Served(tuple):
    """(base url, store), with the running ``server`` beside them."""
    server = None


@pytest.fixture
def served(tmp_path: Path, tmp_queue: Path, login):
    store = Store(tmp_path / "store")
    store.save_project(Project(slug="garden-ops", path=str(tmp_queue.parent), name="garden-ops",
                               goal="run the business", progress="stage A", next="go 1"))
    import_file(store, tmp_queue)
    server = make_server(store, Config(store=store.root, port=0))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    login(server)   # every /api route needs a session (Plan 5): plain urlopen calls carry this one
    out = _Served((f"http://{host}:{port}", store))
    out.server = server
    try:
        yield out
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_projects_and_items_endpoints(served):   # fixture: store with 1 project, 2 items, server thread, base url
    base, store = served
    projects = get_json(f"{base}/api/projects"); assert projects[0]["needs_input"] == 1
    items = get_json(f"{base}/api/items?state=needs-owner"); assert len(items) == 1


def test_status_reports_version(served):
    import dragonos
    base, store = served
    assert get_json(f"{base}/api/status")["version"] == dragonos.__version__


def test_answer_transitions_and_projects(served, tmp_queue):
    base, store = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    r = post_json(f"{base}/api/items/{item['id']}/answer", {"option_id": "yes", "text": "go"})
    assert r["state"] == "done" and "via: dragonos" in tmp_queue.read_text(encoding="utf-8")


def test_answer_wrong_state_is_409(served):
    base, store = served
    done = next(i for i in store.list_items() if i.state == "done")
    status, body = post_json_status(f"{base}/api/items/{done.id}/answer", {"option_id": "yes"})
    assert status == 409 and body["state"] == "done" and not any(done.id in l for l in store.ledger_tail(5)[-1:])


def test_409_leaves_item_and_ledger_untouched(served):
    base, store = served
    done = next(i for i in store.list_items() if i.state == "done")
    before = (store.ledger_tail(1000), store.get(done.id))
    status, body = post_json_status(f"{base}/api/items/{done.id}/answer", {"option_id": "yes"})
    assert (status, body) == (409, {"error": "not answerable", "state": "done"})
    assert (store.ledger_tail(1000), store.get(done.id)) == before


def test_projects_needs_input_counts_queue_item(served):
    base, _ = served
    projects = get_json(f"{base}/api/projects")
    assert [p["slug"] for p in projects] == ["garden-ops"]
    p = projects[0]
    assert p["needs_input"] == 1
    assert set(p) == {"slug", "name", "goal", "progress", "next", "host", "sync",
                      "private", "paths", "placement", "needs_input"}
    assert p["paths"] == {} and p["placement"] == "fixed"


def test_item_json_shape_and_404(served):
    base, _ = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    one = get_json(f"{base}/api/items/{item['id']}")
    assert one["id"] == item["id"] and "class" in one and "klass" not in one
    assert one["options"][0] == {"id": "yes", "label": "Approve proposed", "recommended": True}
    # Plan 5c: the item JSON carries its card (pinned deliberately)
    assert set(one["card"]) == {"question", "why", "options", "meta", "details", "face_details",
                                "rough", "by", "card_only", "rubric",   # Hearth S1: card_only added
                                "images"}   # v0.16.0: the card's images ([] when none)
    assert one["card"]["rubric"] is None    # v0.12.0 D3 (Task 9 conversion): 9 -> 10 keys
    assert [o["id"] for o in one["card"]["options"]] == [o["id"] for o in one["options"]]
    status, body, _ = get_status(f"{base}/api/items/NOPE-1")
    assert status == 404 and json.loads(body) == {"error": "not found"}
    status, body = post_json_status(f"{base}/api/items/NOPE-1/answer", {"option_id": "yes"})
    assert status == 404 and body == {"error": "not found"}


def test_card_rubric_block(served):
    """v0.12.0 D3: the desk and the phone read the rubric block off the item's card."""
    base, store = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    rubric = [{"id": "r1", "text": "a", "met": True, "evidence": "abc123"},
              {"id": "r2", "text": "b", "met": None, "evidence": ""}]
    store.set_extra(item["id"], {"rubric": rubric}, by="dragonos")
    one = get_json(f"{base}/api/items/{item['id']}")
    assert one["card"]["rubric"] == {"met": 1, "total": 2, "lines": rubric}
    listed = {i["id"]: i for i in get_json(f"{base}/api/items")}
    assert listed[item["id"]]["card"]["rubric"]["met"] == 1


def test_answer_writes_owner_ledger_line(served):
    base, store = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    post_json(f"{base}/api/items/{item['id']}/answer", {"option_id": "no"})
    status = get_json(f"{base}/api/status")
    last = status["ledger"][-1]
    assert item["id"] in last and "needs-owner→done" in last and "by: owner" in last
    assert "desk: no" in last
    assert store.get(item["id"]).answer == {"option_id": "no", "text": ""}
    assert status["counts"].get("done") == 3 and "needs-owner" not in status["counts"]


def test_malformed_body_is_400(served):
    base, store = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    url = f"{base}/api/items/{item['id']}/answer"
    assert _post(url, b"{not json")[0] == 400
    assert _post(url, json.dumps({"text": "no option"}).encode())[0] == 400
    assert _post(url, json.dumps(["yes"]).encode())[0] == 400
    big = json.dumps({"option_id": "yes", "text": "x" * (64 * 1024)}).encode()
    assert _post(url, big)[0] == 413
    assert store.get(item["id"]).state == "needs-owner"
    assert store.ledger_tail(1000) == []


def test_static_and_traversal(served):
    base, _ = served
    status, body, ctype = get_status(f"{base}/")
    assert status == 200 and ctype.startswith("text/html") and b"/static/boot.js" in body
    for name in ("desk.js", "client.js"):
        status, _, ctype = get_status(f"{base}/static/{name}")
        assert status == 200 and ctype.startswith("text/javascript")
    status, _, ctype = get_status(f"{base}/static/desk.css")
    assert status == 200 and ctype.startswith("text/css")
    assert get_status(f"{base}/static/app.js")[0] == 404
    assert get_status(f"{base}/static/app.css")[0] == 404
    assert get_status(f"{base}/static/../x")[0] == 404
    assert get_status(f"{base}/static/%2e%2e%2fserver.py")[0] == 404
    assert get_status(f"{base}/static/index.html")[0] == 404
    assert get_status(f"{base}/nope")[0] == 404


# -- fix round 1 ------------------------------------------------------------

def _raw(url: str, *, data: bytes | None = None, headers: dict | None = None,
         method: str | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_answer_saved_even_when_queue_file_is_gone(served, tmp_queue):
    base, store = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    tmp_queue.unlink()
    status, body = post_json_status(f"{base}/api/items/{item['id']}/answer", {"option_id": "yes"})
    assert status == 200 and body["state"] == "done"
    assert body["queue_file"].startswith("not updated: ")
    assert store.get(item["id"]).state == "done"
    assert item["id"] in store.ledger_tail(1)[0] and "by: owner" in store.ledger_tail(1)[0]


def test_answer_without_queue_problem_has_no_warning(served):
    base, _ = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    body = post_json(f"{base}/api/items/{item['id']}/answer", {"option_id": "yes"})
    assert "queue_file" not in body


def test_id_with_trailing_newline_is_404(served):
    base, _ = served
    status, body, _ = get_status(f"{base}/api/items/x%0A")
    assert status == 404 and json.loads(body) == {"error": "not found"}
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    status, body, _ = get_status(f"{base}/api/items/{item['id']}%0A")
    assert status == 404


def test_unexpected_error_is_500_json(served, monkeypatch):
    from dragonos.store.items import ItemParseError
    base, store = served

    def broken(item_id):   # the store is a database now: a hand-broken file no longer reaches get
        raise ItemParseError("BROKEN-1.md", "missing opening front matter fence")

    monkeypatch.setattr(store, "get", broken)
    status, body, _ = get_status(f"{base}/api/items/BROKEN-1")
    data = json.loads(body)
    assert status == 500 and data["error"] == "internal" and "front matter" in data["detail"]


def test_foreign_host_is_403(served):
    base, _ = served
    port = base.rsplit(":", 1)[1]
    for host in (f"evil.example:{port}", "127.0.0.1:1", "localhost"):
        status, body = _raw(f"{base}/api/items", headers={"Host": host})
        assert (status, body["error"]) == (403, "forbidden host"), host
    assert _raw(f"{base}/api/items", headers={"Host": f"localhost:{port}"})[0] == 200


@pytest.fixture
def served_allowed(tmp_path: Path, login):
    store = Store(tmp_path / "store")
    server = make_server(store, Config(store=store.root, port=0, allowed_hosts=["deploy-repo", "Desk.Tail"]))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    login(server)
    try:
        yield f"http://{host}:{port}", port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_allowed_hosts_entry_passes_guard(served_allowed):
    base, port = served_allowed
    for host in (f"deploy-repo:{port}", f"desk.tail:{port}"):
        assert _raw(f"{base}/api/items", headers={"Host": host})[0] != 403, host
    status, body = _raw(f"{base}/api/items", headers={"Host": f"deploy-repo:{port + 1}"})
    assert (status, body["error"]) == (403, "forbidden host")


def test_allowed_host_origin_on_write(served_allowed):
    base, port = served_allowed
    hello = b'{"device": "desk", "mode": "desk"}'
    status, body = _raw(f"{base}/api/hello", data=hello, method="POST",
                        headers={"Content-Type": "application/json", "Origin": f"http://deploy-repo:{port}"})
    assert (status, body) == (401, {"error": "token required"})   # past the guard: hello's own refusal
    status, body = _raw(f"{base}/api/hello", data=hello, method="POST",
                        headers={"Content-Type": "application/json", "Origin": f"http://evil:{port}"})
    assert (status, body["error"]) == (403, "forbidden origin")


@pytest.fixture
def served_https(tmp_path: Path, login):
    store = Store(tmp_path / "store")
    tailnet = "box.example-tailnet.ts.net"
    cfg = Config(store=store.root, port=0, allowed_hosts=[tailnet], public_url=f"https://{tailnet}")
    server = make_server(store, cfg)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    login(server)
    try:
        yield f"http://{host}:{port}", port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_portless_magicdns_host_is_accepted(served_https):
    base, port = served_https
    assert _get_with_host(f"{base}/", "box.example-tailnet.ts.net") == 200
    assert _get_with_host(f"{base}/", "BOX.example-tailnet.ts.net") == 200
    assert _get_with_host(f"{base}/", "evil.example") == 403
    assert _get_with_host(f"{base}/", "localhost") == 403   # R4: local names keep the port
    assert _get_with_host(f"{base}/", f"localhost:{port}") == 200


def _get_with_host(url: str, host: str) -> int:
    req = urllib.request.Request(url, headers={"Host": host})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_host_and_origin_sets_follow_r4():
    from dragonos.desk.server import _host_set, _origin_set
    cfg = Config(store=Path("."), host="0.0.0.0", allowed_hosts=["Box.Tail"],
                 public_url="https://pub.tail:8443")
    assert _host_set(8780, cfg) == frozenset({
        "127.0.0.1:8780", "localhost:8780", "0.0.0.0:8780", "box.tail:8780", "box.tail",
        "pub.tail:8443"})
    origins = _origin_set(8780, cfg)
    assert {"http://127.0.0.1:8780", "http://box.tail:8780", "https://box.tail",
            "https://pub.tail:8443"} <= origins
    assert "https://127.0.0.1:8780" not in origins and "https://localhost" not in origins
    assert "http://box.tail" not in origins
    bare = Config(store=Path("."))
    assert _host_set(8780, bare) == frozenset({"127.0.0.1:8780", "localhost:8780"})
    assert _origin_set(8780, bare) == frozenset({"http://127.0.0.1:8780", "http://localhost:8780"})


def test_post_requires_json_content_type(served):
    base, store = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    status, body = _raw(f"{base}/api/items/{item['id']}/answer",
                        data=json.dumps({"option_id": "yes"}).encode(),
                        headers={"Content-Type": "text/plain"}, method="POST")
    assert status == 415
    assert store.get(item["id"]).state == "needs-owner" and store.ledger_tail(1000) == []


def test_post_foreign_origin_is_403(served):
    base, store = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    url = f"{base}/api/items/{item['id']}/answer"
    data = json.dumps({"option_id": "yes"}).encode()
    for origin in ("https://evil.example", "null", f"{base}.evil.example"):
        status, body = _raw(url, data=data, method="POST", headers={
            "Content-Type": "application/json", "Origin": origin})
        assert (status, body["error"]) == (403, "forbidden origin"), origin
    assert store.get(item["id"]).state == "needs-owner" and store.ledger_tail(1000) == []
    status, body = _raw(url, data=data, method="POST", headers={
        "Content-Type": "application/json; charset=utf-8", "Origin": base})
    assert status == 200 and body["state"] == "done"


def test_projects_and_filters_match_slug_only(served):
    base, store = served
    store.save_project(Project(slug="juniper-2", path="/elsewhere/Juniper",
                               name="Juniper"))
    item = next(i for i in store.list_items() if i.state == "needs-owner")
    item.project = "juniper-2"
    store.save(item)
    projects = {p["slug"]: p["needs_input"] for p in get_json(f"{base}/api/projects")}
    assert projects == {"juniper-2": 1, "garden-ops": 0}
    item.project = "Juniper"  # a dir name is not a slug
    store.save(item)
    projects = {p["slug"]: p["needs_input"] for p in get_json(f"{base}/api/projects")}
    assert projects == {"juniper-2": 0, "garden-ops": 0}
    item.project = "juniper-2"
    store.save(item)
    assert [i["id"] for i in get_json(f"{base}/api/items?project=juniper-2")] == [item.id]
    assert item.id not in [i["id"] for i in get_json(f"{base}/api/items?project=garden-ops")]


def test_answer_reports_line_not_under_open(served, tmp_queue):
    base, store = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    text = tmp_queue.read_bytes().decode("utf-8")
    kept = [ln for ln in text.split("\n") if not ln.rstrip("\r").startswith("OPS-1 · Water the tomato beds before sunrise instead of at noon")]
    tmp_queue.write_bytes("\n".join(kept).encode("utf-8"))
    before = tmp_queue.read_bytes()
    body = post_json(f"{base}/api/items/{item['id']}/answer", {"option_id": "yes"})
    assert body["state"] == "done"
    assert body["queue_file"] == "not written: line not under ## Open"
    assert tmp_queue.read_bytes() == before


def test_answer_reports_queue_branch(served, tmp_queue):
    base, store = served
    git = tmp_queue.parent / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/feature/x\n", encoding="utf-8")
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    body = post_json(f"{base}/api/items/{item['id']}/answer", {"option_id": "yes"})
    assert body["queue_branch"] == "feature/x" and "queue_file" not in body


def test_page_shows_branch_and_not_written_warning(served):
    base, _ = served
    status, js, _ = get_status(f"{base}/static/desk.js")
    js = js.decode("utf-8")
    assert "queue_branch" in js and "uncommitted" in js and "body.queue_file" in js


def test_answer_option_id_newline_cannot_forge_ledger_line(served, tmp_queue):
    base, store = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    forged = "yes\n2026-10-28T00:00:00Z · X-1@y · needs-owner→done · by: owner"
    body = post_json(f"{base}/api/items/{item['id']}/answer", {"option_id": forged})
    assert body["state"] == "done"
    lines = store.ledger_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and lines[0].endswith(
        "by: owner · desk: yes 2026-10-28T00:00:00Z · X-1@y · needs-owner→done · by: owner")
    assert not any(ln.startswith("2026-10-28T00:00:00Z") for ln in
                   tmp_queue.read_text(encoding="utf-8").splitlines())


def test_ipv6_loopback_desk(tmp_path, login):
    import socket
    if not socket.has_ipv6:
        pytest.skip("no IPv6")
    store = Store(tmp_path / "store")
    try:
        server = make_server(store, Config(store=store.root, host="::1", port=0))
    except OSError:
        pytest.skip("::1 not bindable here")
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        login(server)
        assert get_json(f"http://[::1]:{port}/api/projects") == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_answer_reports_nonce_change_wording(served, tmp_queue):
    base, store = served
    item = next(i for i in store.list_items(state="needs-owner") if i.extra.get("nonce"))
    text = tmp_queue.read_text(encoding="utf-8")
    tmp_queue.write_text(text.replace(f"nonce: {item.extra['nonce']}", "nonce: ZZZZ"), encoding="utf-8")
    body = post_json(f"{base}/api/items/{item.id}/answer", {"option_id": "yes", "text": ""})
    assert body["queue_file"].startswith("not written: the line's nonce changed")


# -- Plan 4: answers say where they came from (via) ----------------------------------------

def test_answer_via_tv_is_ledgered(served, login):
    base, store = served
    item_id = next(i["id"] for i in get_json(f"{base}/api/items?state=needs-owner"))
    login(served.server, kind="tv")   # via is the session's mode (Plan 5), not the body's
    data = post_json(f"{base}/api/items/{item_id}/answer",
                     {"option_id": "yes", "text": "from the sofa"})
    assert data["state"] == "done" and data["answer"]["text"] == "from the sofa"
    tail = get_json(f"{base}/api/status")["ledger"]
    assert any(item_id in line and "tv: yes" in line for line in tail)
    assert not any(item_id in line and "desk: yes" in line for line in tail)
    # via lives in the ledger note only; the stored answer keeps its schema
    assert store.get(item_id).answer == {"option_id": "yes", "text": "from the sofa"}
    assert data["answer"] == {"option_id": "yes", "text": "from the sofa"}


@pytest.mark.parametrize("via", ["tv", "phone", "", 1, None, ["tv"]])
def test_answer_body_via_is_ignored(served, via):
    """Plan 5: the session's mode is the via; the body's, good or bad, no longer counts."""
    base, store = served
    item_id = next(i["id"] for i in get_json(f"{base}/api/items?state=needs-owner"))
    status, data = post_json_status(f"{base}/api/items/{item_id}/answer",
                                    {"option_id": "yes", "via": via})
    assert status == 200 and data["state"] == "done"
    assert store.ledger_tail(1)[0].endswith("by: owner · desk: yes")


def test_answer_without_via_ledgers_desk(served):
    base, store = served
    item_id = next(i["id"] for i in get_json(f"{base}/api/items?state=needs-owner"))
    post_json(f"{base}/api/items/{item_id}/answer", {"option_id": "no"})
    last = get_json(f"{base}/api/status")["ledger"][-1]
    assert item_id in last and "by: owner · desk: no" in last
    assert store.get(item_id).answer == {"option_id": "no", "text": ""}


def test_desk_status_lists_conflicts(served):
    base, store = served
    status = get_json(f"{base}/api/status")
    assert status["store_engine"] == "sqlite" and status["last_backup"] is None
    assert status["errors"] == []
    item = store.list_items(state="needs-owner")[0]
    path = store.items_dir / f"{item.id}.md"
    path.write_bytes(path.read_bytes() + b"owner's note\n")   # the owner edits the file...
    store.transition(item.id, "blocked", by="owner")   # ...while the row moves on
    store.sweep()
    status = get_json(f"{base}/api/status")
    conflicts = [p for p, _ in status["errors"] if f"/{item.id}.md.conflict-" in p]
    assert len(conflicts) == 1
    assert store.get(item.id).state == "blocked"


# -- Plan 4b Task 2: stale clicks and answer_item ------------------------------

def test_answer_stale_updated_409(served):
    base, store = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    before = store.ledger_tail(1000)
    status, body = post_json_status(f"{base}/api/items/{item['id']}/answer",
                                    {"option_id": "yes", "updated": "2000-01-01T00:00:00Z"})
    assert (status, body) == (409, {"error": "stale", "updated": item["updated"]})
    assert store.ledger_tail(1000) == before and store.get(item["id"]).state == "needs-owner"
    status, _ = post_json_status(f"{base}/api/items/{item['id']}/answer",
                                 {"option_id": "yes", "updated": 5})
    assert status == 400
    data = post_json(f"{base}/api/items/{item['id']}/answer",
                     {"option_id": "yes", "updated": item["updated"]})
    assert data["state"] == "done"


def test_answer_item_is_the_endpoint_body(served, tmp_path):
    from dragonos.desk.answers import AnswerError, answer_item
    base, store = served
    # A twin store and queue file, answered through answer_item directly.
    twin_queue = tmp_path / "twin" / "garden-ops" / "decision-queue.md"
    twin_queue.parent.mkdir(parents=True)
    shutil.copyfile(FIXTURE, twin_queue)
    twin = Store(tmp_path / "twin" / "store")
    import_file(twin, twin_queue)
    item_id = twin.list_items(state="needs-owner")[0].id
    direct = answer_item(twin, None, item_id, "yes", "go", "desk")
    served_id = store.list_items(state="needs-owner")[0].id   # ids carry the file's hash
    endpoint = post_json(f"{base}/api/items/{served_id}/answer", {"option_id": "yes", "text": "go"})
    assert set(direct) == set(endpoint)
    assert {"queue_branch", "lane_stopped"} <= set(direct)
    for key in ("state", "answer", "queue_branch", "lane_stopped", "title"):
        assert direct[key] == endpoint[key], key
    with pytest.raises(AnswerError) as e:
        answer_item(twin, None, item_id, "yes", "", "desk")
    assert (e.value.status, e.value.body) == (409, {"error": "not answerable", "state": "done"})
    with pytest.raises(AnswerError) as e:
        answer_item(twin, None, "NOPE-1", "yes", "", "desk")
    assert (e.value.status, e.value.body) == (404, {"error": "not found"})
    twin.close()


# -- Plan 4c Task 3: laptop items (source: laptop) in answer_item ----------------------------
def _laptop_item(store, item_id="lq_1", kind="permission", voice_allowable=True):
    from dragonos.store.items import Item, Option
    options = ([Option("allow", "Allow"), Option("deny", "Deny")] if kind == "permission"
               else [Option("done", "That's all for now"), Option("_text", "Reply")])
    store.save(Item(id=item_id, kind="ask", state="needs-owner", title="repo: allow Bash?",
                    body="git status", source="laptop", options=options,
                    extra={"laptop_kind": kind, "voice_allowable": voice_allowable,
                           "expires": "2099-01-01T00:00:00Z", "tool_name": "Bash",
                           "tool_input": {"command": "git status"}}))


def test_laptop_expired_item_is_not_answerable(tmp_path):
    """Plan 4c Task 4: an expired (or unparsable ``expires``) laptop item refuses every answer."""
    from dragonos.desk.answers import AnswerError, answer_item
    store = Store(tmp_path / "store")
    for i, stamp in enumerate(("2020-01-01T00:00:00Z", "tomorrow", None)):
        _laptop_item(store, f"lq_{i}")
        it = store.get(f"lq_{i}")
        it.extra = {**it.extra, "expires": stamp}
        store.save(it)
        for via in ("desk", "tv"):
            with pytest.raises(AnswerError) as e:
                answer_item(store, None, f"lq_{i}", "deny", "", via)
            assert (e.value.status, e.value.body) == (
                409, {"error": "not answerable", "state": "needs-owner", "detail": "expired"})
        assert store.get(f"lq_{i}").state == "needs-owner"
    _laptop_item(store, "lq_ok")
    assert answer_item(store, None, "lq_ok", "deny", "", "desk", now=4_000_000_000.0 - 1e9)["state"] == "done"
    _laptop_item(store, "lq_late")
    with pytest.raises(AnswerError):
        answer_item(store, None, "lq_late", "deny", "", "desk", now=4_200_000_000.0)


class _Runner:
    def __init__(self):
        self.notes, self.stopped = [], []

    def notify_owner_action(self, note):
        self.notes.append(note)

    def live_ids(self):
        return {"lq_1"}

    def stop(self, item_id, note=""):
        self.stopped.append(item_id)


def test_laptop_unknown_option_400(tmp_path):
    from dragonos.desk.answers import AnswerError, answer_item
    store = Store(tmp_path / "store")
    _laptop_item(store)
    with pytest.raises(AnswerError) as e:
        answer_item(store, None, "lq_1", "maybe", "", "desk")
    assert (e.value.status, e.value.body) == (400, {"error": "unknown option"})
    with pytest.raises(AnswerError) as e:
        answer_item(store, None, "lq_1", "_text", "go", "desk")   # no reply option on a permission
    assert e.value.status == 400
    assert store.get("lq_1").state == "needs-owner"


def test_laptop_text_needs_text_400(tmp_path):
    from dragonos.desk.answers import AnswerError, answer_item
    store = Store(tmp_path / "store")
    _laptop_item(store, kind="continue")
    for text in ("", "  \n"):
        with pytest.raises(AnswerError) as e:
            answer_item(store, None, "lq_1", "_text", text, "desk")
        assert (e.value.status, e.value.body) == (400, {"error": "text is required"})
    reply = answer_item(store, None, "lq_1", "_text", "run the tests", "tv")
    assert reply["answer"] == {"option_id": "_text", "text": "run the tests"}


def test_laptop_tv_allow_refused_when_not_voice_allowable(tmp_path):
    from dragonos.desk.answers import AnswerError, answer_item
    store = Store(tmp_path / "store")
    for i, value in enumerate((False, None, "yes", 1)):
        _laptop_item(store, f"lq_{i}", voice_allowable=value)
        with pytest.raises(AnswerError) as e:
            answer_item(store, None, f"lq_{i}", "allow", "", "tv")
        assert (e.value.status, e.value.body) == (403, {"error": "allow needs the keyboard"})
        assert store.get(f"lq_{i}").state == "needs-owner"
    assert answer_item(store, None, "lq_0", "deny", "", "tv")["state"] == "done"   # deny by voice
    assert answer_item(store, None, "lq_1", "allow", "", "desk")["state"] == "done"  # the keyboard
    _laptop_item(store, "lq_ok", voice_allowable=True)
    assert answer_item(store, None, "lq_ok", "allow", "", "tv")["state"] == "done"


def test_laptop_answer_does_not_notify_orchestrator(tmp_path):
    from dragonos.desk.answers import answer_item
    from dragonos.store.items import Item
    store = Store(tmp_path / "store")
    _laptop_item(store)
    runner = _Runner()
    reply = answer_item(store, runner, "lq_1", "allow", "", "desk")
    assert reply["state"] == "done" and runner.notes == [] and runner.stopped == []
    store.save(Item(id="T-1", kind="ask", state="needs-owner", title="t"))   # others still do
    answer_item(store, runner, "T-1", "anything", "", "desk")
    assert runner.notes == ["answer"]


# -- Plan 4c Task 6: TV drafts (source: tv, extra.draft) in answer_item ----------------------
class _StartRunner(_Runner):
    def __init__(self, fail=None):
        super().__init__()
        self.fail, self.started = fail, []

    def live_ids(self):
        return set()

    def start(self, item_id):
        if self.fail is not None:
            raise self.fail
        self.started.append(item_id)


@pytest.fixture
def draft_served(tmp_path: Path, login):
    from dragonos.voice import drafts
    store = Store(tmp_path / "store")
    repo = tmp_path / "repos" / "demo"
    repo.mkdir(parents=True)
    store.save_project(Project(slug="demo", path=str(repo), name="demo"))
    drafts.new_draft(store, "demo", "Add a README.")
    runner = _StartRunner()
    server = make_server(store, Config(store=store.root, port=0), runner=runner)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    login(server)
    try:
        yield f"http://{host}:{port}", store, runner
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        server.engine.close()
        store.close()


def test_desk_start_on_draft_starts_lane(draft_served):
    base, store, runner = draft_served
    reply = post_json(f"{base}/api/items/TV-1/answer", {"option_id": "start"})
    assert reply["lane_started"] is True and reply["state"] == "in-progress"
    assert reply["options"] == [] and reply["extra"]["draft"] == "started"
    assert runner.started == ["TV-1"] and runner.notes == ["lane start"]
    assert store.ledger_for("TV-1")[-1].endswith("by: owner · desk: start")


def test_desk_start_draft_incomplete_409(draft_served):
    base, store, runner = draft_served
    item = store.get("TV-1")
    item.body = "No brief yet. Say what the task is."
    store.save(item)
    status, body = post_json_status(f"{base}/api/items/TV-1/answer", {"option_id": "start"})
    assert (status, body) == (409, {"error": "draft incomplete", "missing": "brief"})
    item = store.get("TV-1")
    item.body, item.project = "Add a README.", "nope"
    store.save(item)
    status, body = post_json_status(f"{base}/api/items/TV-1/answer", {"option_id": "start"})
    assert (status, body) == (409, {"error": "draft incomplete", "missing": "project"})
    status, body = post_json_status(f"{base}/api/items/TV-1/answer", {"option_id": "approve"})
    assert (status, body) == (400, {"error": "unknown option"})
    assert runner.started == [] and store.get("TV-1").state == "needs-owner"


def test_draft_start_rollbacks_and_cancel(tmp_path):
    from dragonos.desk.answers import AnswerError, answer_item
    from dragonos.lanes.runner import LaneBudget, LaneOffline
    from dragonos.voice import drafts
    store = Store(tmp_path / "store")
    repo = tmp_path / "repo"
    repo.mkdir()
    store.save_project(Project(slug="demo", path=str(repo), name="demo"))
    drafts.new_draft(store, "demo", "Add a README.")
    with pytest.raises(AnswerError) as e:
        answer_item(store, None, "TV-1", "start", "", "tv")
    assert (e.value.status, e.value.body) == (409, {"error": "lanes are not running"})
    for fail, status in ((LaneBudget("2 lanes live on vps; stop one first"), 429), (LaneOffline("offline"), 409)):
        with pytest.raises(AnswerError) as e:
            answer_item(store, _StartRunner(fail), "TV-1", "start", "", "tv")
        assert (e.value.status, e.value.body) == (status, {"error": str(fail)})
        item = store.get("TV-1")
        assert item.state == "needs-owner" and [o.id for o in item.options] == ["start", "cancel"]
        assert item.extra["draft"] is True
    with pytest.raises(AnswerError) as e:
        answer_item(store, _StartRunner(), "TV-1", "cancel", "", "tv", expect_updated="2000-01-01T00:00:00Z")
    assert e.value.body["error"] == "stale"
    reply = answer_item(store, _StartRunner(), "TV-1", "cancel", "", "tv")
    assert reply["state"] == "dropped" and "lane_started" not in reply
    assert store.ledger_for("TV-1")[-1].endswith("by: owner · tv: cancel")
    store.close()


# --- owner adapters' answer hooks (Plan 4c Task 7) -----------------------------------------------------


def test_answer_without_hooks_has_no_adapter_key(served):
    base, store = served
    item = get_json(f"{base}/api/items?state=needs-owner")[0]
    body = post_json(f"{base}/api/items/{item['id']}/answer", {"option_id": "yes"})
    assert body["state"] == "done" and "adapter" not in body


def test_hooks_never_run_for_drafts_or_laptop_items(tmp_path):
    from dragonos.desk.answers import answer_item
    from dragonos.store.items import Item, Option
    from dragonos.voice import drafts
    store = Store(tmp_path / "store")
    calls = []
    hooks = {"tv": lambda s, it: calls.append(it.id), "laptop": lambda s, it: calls.append(it.id)}
    try:
        store.save(Item(id="TV-1", kind=drafts.KIND, state="needs-owner", title="t", source="tv",
                        options=[drafts.START, drafts.CANCEL], extra={"draft": True}))
        reply = answer_item(store, None, "TV-1", "cancel", "", "tv", hooks=hooks)
        assert reply["state"] == "dropped" and "adapter" not in reply
        store.save(Item(id="LAP-1", kind="ask", state="needs-owner", title="t", source="laptop",
                        options=[Option("ok", "OK")], extra={"expires": "2999-01-01T00:00:00Z"}))
        reply = answer_item(store, None, "LAP-1", "ok", "", "desk", hooks=hooks)
        assert reply["state"] == "done" and "adapter" not in reply
        assert calls == []
    finally:
        store.close()


# --- Plan 5c Task 2: cards on the item JSON and in /api/status ----------------------------------------


def test_items_json_carries_card(served):
    from dataclasses import replace as _replace
    base, store = served
    store.save_project(_replace(store.list_projects()[0], name="Garden Ops"))
    calls = []
    real = store.list_projects
    store.list_projects = lambda *a, **k: (calls.append(1), real(*a, **k))[1]
    try:
        rows = get_json(f"{base}/api/items")
    finally:
        del store.list_projects
    assert len(rows) >= 2 and len(calls) == 1          # one project lookup per list request
    for row in rows:
        assert row["card"]["question"]
        assert row["card"]["meta"]["project"] == "Garden Ops"
    one = get_json(f"{base}/api/items/{rows[0]['id']}")
    assert one["card"]["meta"]["project"] == "Garden Ops"


def test_status_lists_invalid_card(served):
    from dragonos.cards import stored_card_problem
    base, store = served
    item = store.list_items(state="needs-owner")[0]
    item.extra["card"] = {"question": "Pick?", "why": "", "by": "orchestrator",
                          "options": [{"id": "x", "label": "X"}]}
    store.save(item)
    reason = stored_card_problem(store.get(item.id))
    assert reason
    status = get_json(f"{base}/api/status")
    assert [f"card:{item.id}", reason] in status["errors"]
    rows = get_json(f"{base}/api/items?state=needs-owner")
    assert rows[0]["card"]["rough"] is True and rows[0]["card"]["by"] == "parser"


def test_status_lists_no_card_errors_for_valid_cards(served):
    base, store = served
    status = get_json(f"{base}/api/status")
    assert not any(str(e[0]).startswith("card:") for e in status["errors"])


def test_hoststore_drops_card():
    from dragonos.desk.answers import item_json
    from dragonos.lanehost.hoststore import item_from_json
    from dragonos.store.items import Item, Option
    item = Item(id="H-1", kind="ask", state="needs-owner", title="t", source="orchestrator",
                options=[Option("a", "A")])
    data = item_json(item)
    assert "card" in data
    back = item_from_json(data)
    assert back == item and not hasattr(back, "card")


# --- final-review fix wave: one odd item never makes /api/items 500 ----------------------------------


def test_items_odd_extra_never_500(served):
    """extra.notes = 5 on an open and a resolved decision-queue item, and a list laptop_kind: /api/items
    still answers 200 with a card on every row."""
    from dragonos.store.items import Item, Option
    base, store = served
    opts = [Option("yes", "yes", True), Option("no", "no"), Option("hold", "hold")]
    store.save(Item(id="ODD-1", kind="decision", state="needs-owner", title="Odd notes", project="garden-ops",
                    source="decision-queue", options=opts, extra={"notes": 5, "proposed": "x"}))
    store.save(Item(id="ODD-2", kind="decision", state="done", title="Odd notes · RESOLVED", project="garden-ops",
                    source="decision-queue", options=opts, extra={"notes": 5}))
    store.save(Item(id="ODD-3", kind="ask", state="needs-owner", title="Odd kind", source="github",
                    options=[Option("a", "A")], extra={"laptop_kind": ["permission"]}))
    status, body, _ = get_status(f"{base}/api/items")
    assert status == 200
    rows = json.loads(body)
    assert {"ODD-1", "ODD-2", "ODD-3"} <= {r["id"] for r in rows}
    assert all(r["card"]["question"] for r in rows)


def test_item_json_card_failure_falls_back(served, monkeypatch, caplog):
    """A card_for that raises (a bug, an odd value nobody guarded) gives a minimal rough parser card with a
    warning, and /api/items still answers 200."""
    import logging

    import dragonos.desk.answers as answers
    from dragonos.store.items import Item, Option
    base, store = served

    def boom(*a, **kw):
        raise TypeError("odd value")

    monkeypatch.setattr(answers, "card_for", boom)
    item = Item(id="B-1", kind="ask", state="needs-owner", title="x" * 300, body="the body", project="garden-ops",
                source="github", options=[Option("a", "A"), Option("b", "B", True)],
                created="2026-10-28T10:00:00Z", updated="2026-10-28T11:00:00Z")
    with caplog.at_level(logging.WARNING, logger="dragonos.desk"):
        data = answers.item_json(item, project_name="Garden Ops")
    card = data["card"]
    assert len(card["question"]) <= 90 and card["question"].endswith("…")
    assert card["why"] == "" and card["details"] == "the body"
    assert card["face_details"] is False and card["rough"] is True and card["by"] == "parser"
    assert [(o["id"], o["recommended"]) for o in card["options"]] == [("b", True), ("a", False)]
    meta = card["meta"]
    assert meta["project"] == "Garden Ops" and meta["kind"] == "ask" and meta["source_label"] == "github"
    assert meta["updated"] == "2026-10-28T11:00:00Z" and meta["created"] == "2026-10-28T10:00:00Z"
    assert isinstance(meta["age"], str) and meta["series"] is False
    assert any("B-1" in r.getMessage() for r in caplog.records)
    status, _, _ = get_status(f"{base}/api/items")
    assert status == 200


# -- Hearth Task 3 (S1): card_only on every card -------------------------------------------------------------

def test_items_carry_card_only(served):
    """GET /api/items: every row's card has the boolean card_only, the one predicate's answer."""
    from dragonos.cards import card_only
    from dragonos.store.items import Item, Option
    base, store = served
    store.save(Item(id="MONEY-1", kind="approval", state="needs-owner", title="Pay it?", klass="money",
                    source="github", options=[Option("yes", "Pay"), Option("no", "Not now")]))
    store.save(Item(id="PR-1", kind="approval", state="needs-owner", title="Merge it?", klass="pr",
                    source="github", options=[Option("yes", "Merge"), Option("no", "Not now")]))
    rows = {r["id"]: r for r in get_json(f"{base}/api/items")}
    assert rows["MONEY-1"]["card"]["card_only"] is True
    assert rows["PR-1"]["card"]["card_only"] is False
    for r in rows.values():
        assert isinstance(r["card"]["card_only"], bool), r["id"]
        assert r["card"]["card_only"] is card_only(store.get(r["id"])), r["id"]


def test_fallback_card_has_card_only(monkeypatch):
    """The minimal card (card_for raised) still carries card_only: the predicate's answer, False when that
    fails too."""
    import dragonos.desk.answers as answers
    from dragonos.store.items import Item, Option

    def boom(*a, **kw):
        raise TypeError("odd value")

    monkeypatch.setattr(answers, "card_for", boom)
    money = Item(id="F-1", kind="approval", state="needs-owner", title="Pay?", klass="money", source="github",
                 options=[Option("yes", "Pay")])
    assert answers.item_json(money)["card"]["card_only"] is True
    task = Item(id="F-2", kind="task", state="open", title="Tidy", source="github", options=[])
    assert answers.item_json(task)["card"]["card_only"] is False
    monkeypatch.setattr(answers, "card_only", boom)
    assert answers.item_json(money)["card"]["card_only"] is False


# -- Plan 5e Task 9: placement on the item rows ------------------------------------------------------------
def _placement_desk(tmp_path: Path, login, *, runner: bool = True):
    """A desk on host laptop with lane hosts laptop and vps (remote): project ``fx`` is fixed on the laptop,
    ``au`` is auto with a directory on both; X-1/X-2 are in fx/au, NP-1 has no project. Returns
    (base, store, runner, stop)."""
    from dragonos.lanes.runner import Runner
    from dragonos.store.items import Item
    from lanes.fake import make_factory
    from surfaces import OWNER

    store = Store(tmp_path / "store")
    store.save_project(Project(slug="fx", path="C:/r/fx", name="FX", host="laptop"))
    store.save_project(Project(slug="au", path="/srv/au", name="AU", host="laptop", placement="auto",
                               paths={"laptop": "C:/r/au", "vps": "/srv/au"}))
    store.save(Item(id="X-1", kind="task", state="open", title="Do X-1", project="fx"))
    store.save(Item(id="X-2", kind="task", state="open", title="Do X-2", project="au"))
    store.save(Item(id="NP-1", kind="task", state="open", title="No project"))
    cfg = Config(store=store.root, port=0, host_role="laptop", lane_hosts=["laptop"],
                 remote_lane_hosts=["vps"], capabilities=["plotter", "desktop"], max_lanes=2, daily_starts=15,
                 surface=OWNER)   # v0.12.0: the owner's words come from config
    run = Runner(store, cfg, client_factory=make_factory({}, [])) if runner else None
    if run is not None:
        run.start_thread()
    server = make_server(store, cfg, runner=run)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    login(server)

    def stop():
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        if run is not None:
            run.shutdown()
    return f"http://{host}:{port}", store, run, stop


def _rows(base: str) -> dict:
    return {r["id"]: r for r in get_json(f"{base}/api/items")}


def test_placement_fixed_laptop_project(tmp_path, login):
    base, store, _runner, stop = _placement_desk(tmp_path, login)
    try:
        p = _rows(base)["X-1"]["placement"]
        assert p == {"role": "laptop", "where": "laptop", "reason": "laptop · fixed", "needs": [],
                     "pinned": False, "fits": True, "move_to": None, "unpushed": None}
        assert get_json(f"{base}/api/items/X-1")["placement"] == p
        assert _rows(base)["NP-1"]["placement"] is None
    finally:
        stop()


def test_placement_auto_with_a_lane_record_moves_to_the_other_role(tmp_path, login):
    from dragonos.lanes.records import Lane
    base, store, runner, stop = _placement_desk(tmp_path, login)
    try:
        p = _rows(base)["X-2"]["placement"]
        # the box's capabilities are unknown until it reports: it fits an item that needs nothing
        assert (p["role"], p["where"], p["reason"], p["move_to"]) == ("vps", "box", "box · needs nothing", None)
        runner.lanes.save(Lane(item_id="X-2", host="laptop", cwd="C:/r/au", state="idle"))
        assert _rows(base)["X-2"]["placement"]["move_to"] == "vps"     # the lane runs on the laptop
        runner.lanes.save(Lane(item_id="X-2", host="vps", cwd="/srv/au", state="idle"))
        assert _rows(base)["X-2"]["placement"]["move_to"] == "laptop"
        # a handoff note alone (no lane record) also offers the move, away from the placed role
        store.set_extra("X-1", {"handoff": {"next": "go on"}}, by="owner")
        assert _rows(base)["X-1"]["placement"]["move_to"] == "vps"
        store.set_extra("X-2", {"needs": ["plotter"]}, by="owner")
        p = _rows(base)["X-2"]["placement"]
        assert (p["role"], p["needs"], p["reason"]) == ("laptop", ["plotter"], "laptop · needs plotter")
    finally:
        stop()


def test_placement_unpushed_passes_through(tmp_path, login):
    base, store, _runner, stop = _placement_desk(tmp_path, login)
    try:
        store.set_extra("X-1", {"unpushed": {"reason": "push failed: no origin", "at": "2026-10-31T01:00:00Z",
                                             "host": "laptop"}}, by="dragonos")
        assert _rows(base)["X-1"]["placement"]["unpushed"] == "push failed: no origin"
    finally:
        stop()


def test_placement_without_a_runner_uses_this_hosts_capabilities(tmp_path, login):
    base, store, _runner, stop = _placement_desk(tmp_path, login, runner=False)
    try:
        rows = _rows(base)
        assert rows["X-1"]["placement"]["reason"] == "laptop · fixed"
        assert rows["X-2"]["placement"]["reason"] == "box · needs nothing"
        store.set_extra("X-2", {"needs": ["plotter"], "handoff": {"next": "x"}}, by="owner")
        p = _rows(base)["X-2"]["placement"]
        assert (p["role"], p["reason"], p["move_to"]) == ("laptop", "laptop · needs plotter", "vps")
        assert rows["NP-1"]["placement"] is None
    finally:
        stop()


def test_status_has_brief_publish(served, tmp_path, login):
    base, store = served
    assert get_json(f"{base}/api/status")["brief_publish"] is None
    server = make_server(store, Config(store=store.root, port=0),
                         brief_status=lambda: "brief: published 2026-10-31")
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        login(server)
        host, port = server.server_address[:2]
        assert get_json(f"http://{host}:{port}/api/status")["brief_publish"] == "brief: published 2026-10-31"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# -- Plan 5a Task 6: the card-only confirmation floor ----------------------------------------

def _money(store, item_id="M-1", **kw):
    from dragonos.store.items import Item, Option
    base = dict(id=item_id, kind="approval", state="needs-owner", title="Refund the order", body="",
                klass="money", source="decision-queue",
                options=[Option("yes", "Yes", True), Option("no", "No")],
                extra={"proposed": "refund  $40 to order 1182"})
    base.update(kw)
    store.save(Item(**base))
    return store.get(item_id)


def _digest(text):
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


YES_PAYLOAD = "Yes: refund $40 to order 1182"


def _confirm_text(store, option_id, item_id="M-1"):
    """v0.10.1 item 10: what the digest covers (card question, why, payload)."""
    from datetime import datetime, timezone
    from dragonos.cards import confirm_text
    return confirm_text(store.get(item_id), option_id, now=datetime.now(timezone.utc))


def _refusal(store, error, option_id, item_id="M-1"):
    from dragonos.cards import payload_text
    return {"error": error, "payload": payload_text(store.get(item_id), option_id),
            "confirm_text": _confirm_text(store, option_id, item_id)}


def test_tv_session_refused_card_only(served, login):
    base, store = served
    _money(store)
    login(served.server, kind="tv")
    for confirm in (None, _digest(_confirm_text(store, "yes"))):
        body = {"option_id": "yes"} if confirm is None else {"option_id": "yes", "confirm": confirm}
        status, data = post_json_status(f"{base}/api/items/M-1/answer", body)
        assert (status, data) == (409, _refusal(store, "card-only", "yes"))
        assert data["payload"] == YES_PAYLOAD
    assert store.get("M-1").state == "needs-owner"


@pytest.mark.parametrize("kind", ["desk", "phone"])
def test_desk_answer_needs_confirm(served, login, kind):
    base, store = served
    item = _money(store)
    login(served.server, kind=kind)
    status, data = post_json_status(f"{base}/api/items/M-1/answer",
                                    {"option_id": "yes", "updated": item.updated})
    assert (status, data) == (409, _refusal(store, "confirm", "yes"))
    assert data["payload"] == YES_PAYLOAD
    assert store.get("M-1").state == "needs-owner"
    digest = _digest(data["confirm_text"])
    data = post_json(f"{base}/api/items/M-1/answer",
                     {"option_id": "yes", "updated": item.updated, "confirm": digest})
    assert data["state"] == "done" and store.get("M-1").answer == {"option_id": "yes", "text": ""}
    assert store.ledger_tail(1)[0].endswith(f"by: owner · {kind}: yes · confirm: {digest[:12]}")


def test_phone_same_as_desk(served, login):
    base, store = served
    _money(store)
    login(served.server, kind="phone")
    status, data = post_json_status(f"{base}/api/items/M-1/answer", {"option_id": "no"})
    assert (status, data) == (409, _refusal(store, "confirm", "no"))
    assert data["payload"] == "No: refund $40 to order 1182"
    data = post_json(f"{base}/api/items/M-1/answer", {"option_id": "no", "confirm": _digest(data["confirm_text"])})
    assert data["state"] == "done"
    assert "phone: no · confirm: " in store.ledger_tail(1)[0]


def test_confirm_for_other_option_is_refused(served):
    """Review Focus 5: a digest for option A resent with option B, or for a payload that changed since,
    is refused with ``confirm`` and the payload of what would now execute."""
    base, store = served
    _money(store)
    yes = _digest(_confirm_text(store, "yes"))
    status, data = post_json_status(f"{base}/api/items/M-1/answer", {"option_id": "no", "confirm": yes})
    assert (status, data) == (409, _refusal(store, "confirm", "no"))
    assert data["payload"] == "No: refund $40 to order 1182"
    assert store.get("M-1").state == "needs-owner"
    _money(store, extra={"proposed": "refund $400 to order 1182"})   # the payload changed under the owner
    status, data = post_json_status(f"{base}/api/items/M-1/answer", {"option_id": "yes", "confirm": yes})
    assert (status, data) == (409, _refusal(store, "confirm", "yes"))
    assert data["payload"] == "Yes: refund $400 to order 1182"
    assert store.get("M-1").state == "needs-owner"
    assert not any("M-1" in line and "confirm:" in line for line in store.ledger_tail(50))


def test_voice_ok_class_needs_no_confirm(served, login):
    base, store = served
    _money(store, "PR-1", kind="task", klass="pr")
    data = post_json(f"{base}/api/items/PR-1/answer", {"option_id": "yes"})
    assert data["state"] == "done" and store.ledger_tail(1)[0].endswith("by: owner · desk: yes")
    _money(store, "PR-2", kind="task", klass="pr")
    login(served.server, kind="tv")
    assert post_json(f"{base}/api/items/PR-2/answer", {"option_id": "yes"})["state"] == "done"


@pytest.mark.parametrize("confirm", ["", "abc", "z" * 64, 5, ["a" * 64], "a" * 63, "a" * 65])
def test_bad_confirm_shape_is_400(served, confirm):
    base, store = served
    _money(store)
    status, data = post_json_status(f"{base}/api/items/M-1/answer", {"option_id": "yes", "confirm": confirm})
    assert status == 400 and "confirm" in data["error"]
    assert store.get("M-1").state == "needs-owner"


def test_confirm_null_reads_as_absent_and_upper_hex_is_accepted(served):
    base, store = served
    _money(store)
    status, data = post_json_status(f"{base}/api/items/M-1/answer", {"option_id": "yes", "confirm": None})
    assert (status, data["error"]) == (409, "confirm")
    data = post_json(f"{base}/api/items/M-1/answer",
                     {"option_id": "yes", "confirm": _digest(_confirm_text(store, "yes")).upper()})
    assert data["state"] == "done"


def test_answer_item_card_only_direct(tmp_path):
    """answer_item itself holds the floor (every caller, not only the endpoint)."""
    from dragonos.cards import payload_digest
    from dragonos.desk.answers import AnswerError, answer_item
    store = Store(tmp_path / "store")
    try:
        _money(store)
        digest = payload_digest(_confirm_text(store, "yes"))
        with pytest.raises(AnswerError) as e:
            answer_item(store, None, "M-1", "yes", "", "tv", confirm=digest)
        assert (e.value.status, e.value.body) == (409, _refusal(store, "card-only", "yes"))
        with pytest.raises(AnswerError) as e:
            answer_item(store, None, "M-1", "yes", "", "desk")
        assert (e.value.status, e.value.body) == (409, _refusal(store, "confirm", "yes"))
        reply = answer_item(store, None, "M-1", "yes", "", "desk", confirm=digest)
        assert reply["state"] == "done"
    finally:
        store.close()


def test_answer_refuses_digest_of_payload_only(tmp_path):
    """v0.10.1 item 10: a digest of the payload alone (a 0.10.0 desk) no longer confirms; the digest of
    ``confirm_text`` does; a stored-card question changed between the 409 and the confirm refuses again."""
    from dragonos.cards import payload_digest, payload_text
    from dragonos.desk.answers import AnswerError, answer_item
    store = Store(tmp_path / "store")
    try:
        _money(store)
        with pytest.raises(AnswerError) as e:
            answer_item(store, None, "M-1", "yes", "", "desk",
                        confirm=payload_digest(payload_text(store.get("M-1"), "yes")))
        assert (e.value.status, e.value.body) == (409, _refusal(store, "confirm", "yes"))
        assert e.value.body["confirm_text"].endswith(YES_PAYLOAD)
        assert answer_item(store, None, "M-1", "yes", "", "desk",
                           confirm=payload_digest(e.value.body["confirm_text"]))["state"] == "done"

        card = {"question": "Refund the order?", "why": "", "by": "orchestrator",
                "options": [{"id": "yes", "label": "Refund it"}, {"id": "no", "label": "Keep it"}]}
        _money(store, "M-2", extra={"proposed": "refund $40 to order 1182", "card": card})
        with pytest.raises(AnswerError) as e:
            answer_item(store, None, "M-2", "yes", "", "desk")
        seen = e.value.body["confirm_text"]
        assert seen.startswith("Refund the order?\n")
        _money(store, "M-2", extra={"proposed": "refund $40 to order 1182",
                                    "card": {**card, "question": "Refund all orders?"}})
        with pytest.raises(AnswerError) as e:
            answer_item(store, None, "M-2", "yes", "", "desk", confirm=payload_digest(seen))
        assert (e.value.status, e.value.body) == (409, _refusal(store, "confirm", "yes", "M-2"))
        assert e.value.body["confirm_text"].startswith("Refund all orders?\n")
        assert store.get("M-2").state == "needs-owner"
    finally:
        store.close()


# -- v0.10.1 item 24: a client that goes away mid-reply ----------------------------------------

class _GoneWriter:
    def __init__(self, exc):
        self.exc = exc

    def write(self, data):
        raise self.exc("gone")

    def flush(self):
        pass


def _bare_handler(exc):
    from dragonos.desk.server import DeskHandler
    h = DeskHandler.__new__(DeskHandler)
    h.wfile = _GoneWriter(exc)
    h.path = "/api/items"
    h.request_version = "HTTP/1.1"
    h.requestline = "GET /api/items HTTP/1.1"
    h.command = "GET"
    h.close_connection = False
    return h


@pytest.mark.parametrize("exc", [ConnectionResetError, BrokenPipeError, ConnectionAbortedError])
def test_send_swallows_client_resets(exc, caplog):
    import logging
    h = _bare_handler(exc)
    with caplog.at_level(logging.DEBUG, logger="dragonos.desk"):
        h._send(200, b"{}", "application/json", no_store=True)
    desk = [r for r in caplog.records if r.name == "dragonos.desk"]
    assert len(desk) == 1 and desk[0].levelno == logging.DEBUG
    assert exc.__name__ in desk[0].getMessage() and desk[0].exc_info is None
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_send_raises_other_os_errors():
    h = _bare_handler(PermissionError)   # an OSError that is not a client reset
    with pytest.raises(PermissionError):
        h._send(200, b"{}", "application/json", no_store=True)


def test_placement_falls_back_to_null_when_building_it_fails(tmp_path, login, monkeypatch):
    from types import SimpleNamespace
    from dragonos.desk import server as server_mod
    base, _store, _runner, stop = _placement_desk(tmp_path, login, runner=False)
    try:
        monkeypatch.setattr(server_mod, "place", lambda *a, **k: SimpleNamespace(reason="x"))   # no .role
        assert _rows(base)["X-1"]["placement"] is None
        assert get_json(f"{base}/api/items/X-1")["placement"] is None
    finally:
        stop()


def test_desk_handoff_without_runner_is_409(tmp_path, login):
    base, _store, _runner, stop = _placement_desk(tmp_path, login, runner=False)
    try:
        status, body = post_json_status(f"{base}/api/items/X-1/handoff", {"to": "vps"})
        assert (status, body["error"]) == (409, "lanes are not running")
    finally:
        stop()


def test_status_counts_need_you_decisions_and_notices(served):
    """v0.14.5: need_you counts decisions only; notices (one recommended option flags) are counted apart."""
    from dragonos.store.items import Item, Option
    base, store = served
    before = get_json(f"{base}/api/status")
    decisions = before["need_you"]
    assert decisions == len(store.list_items(state="needs-owner")) and before["notices"] == 0
    store.save(Item(id="NT-1", kind="flag", state="needs-owner", title="FYI",
                    options=[Option("ok", "OK", recommended=True)]))
    store.save(Item(id="NT-2", kind="flag", state="needs-owner", title="Major FYI", major=True,
                    options=[Option("ok", "OK", recommended=True)]))
    status = get_json(f"{base}/api/status")
    assert status["need_you"] == decisions + 1 and status["notices"] == 1
    total = sum(p["needs_input"] for p in get_json(f"{base}/api/projects"))
    store.save(Item(id="NT-3", kind="flag", state="needs-owner", title="FYI", project="garden-ops",
                    options=[Option("ok", "OK", recommended=True)]))
    assert sum(p["needs_input"] for p in get_json(f"{base}/api/projects")) == total   # notices never count
    store.save(Item(id="NT-4", kind="ask", state="needs-owner", title="Pick", project="garden-ops"))
    assert sum(p["needs_input"] for p in get_json(f"{base}/api/projects")) == total + 1
    assert status["counts"]["needs-owner"] == before["counts"]["needs-owner"] + 2
