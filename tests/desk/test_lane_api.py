"""Desk lane endpoints, served with a Runner on a scripted client factory."""
from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragonos.adapters.decision_queue import import_file
from dragonos.config import Config
from dragonos.desk.server import make_server
from dragonos.lanes.runner import Runner
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store
from lanes.fake import init, make_factory, result, said

from .test_api import FIXTURE, _post, get_json, post_json, post_json_status

Q = {"questions": [{"question": "Merge now?", "header": "Merge", "multiSelect": False,
                    "options": [{"label": "Yes", "description": "go"},
                                {"label": "No", "description": "wait"}]}]}
# Query 0 (the item context) just answers; query 1 (the first owner message) asks a question.
SCRIPT = {0: [init("sess-1"), said("Hello"), result("sess-1")],
          1: [("ask", Q), said("Thanks"), result("sess-1")]}


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def _serve(store: Store, cfg: Config, runner, login):
    """A running desk; ``login`` (the fixture) hellos as a desk device, so plain urlopen calls carry
    that session (every /api route needs one since Plan 5)."""
    server = make_server(store, cfg, runner=runner)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    login(server)
    return server, thread, f"http://{host}:{port}"


def _store(tmp_path: Path) -> Store:
    queue = tmp_path / "garden-ops" / "decision-queue.md"
    queue.parent.mkdir(parents=True)
    shutil.copyfile(FIXTURE, queue)
    store = Store(tmp_path / "store")
    store.save_project(Project(slug="garden-ops", path=queue.parent.as_posix(), name="garden-ops"))
    import_file(store, queue)
    for item_id in ("X-1", "X-2"):
        store.save(Item(id=item_id, kind="task", state="open", title=f"Do {item_id}",
                        project="garden-ops"))
    return store


@pytest.fixture
def served_runner(tmp_path: Path, login):
    store = _store(tmp_path)
    cfg = Config(store=store.root, port=0, host_role="laptop", lane_hosts=["laptop", "vps"],
                 max_lanes=2, daily_starts=15)
    created: list = []
    runner = Runner(store, cfg, client_factory=make_factory(SCRIPT, created))
    runner.start_thread()
    server, thread, base = _serve(store, cfg, runner, login)
    try:
        yield SimpleNamespace(base=base, server=server, store=store, runner=runner, created=created,
                              asked=next(i for i in store.list_items(state="needs-owner")))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        runner.shutdown()


def _lane(s, item_id: str) -> dict:
    return get_json(f"{s.base}/api/items/{item_id}/lane")


def _pending(s, item_id: str):
    lane = _lane(s, item_id)["lane"]
    return lane and lane["pending"]


def _ask(s, item_id: str) -> dict:
    """Start a lane and send one message so it parks a question; returns the pending prompt."""
    post_json(f"{s.base}/api/items/{item_id}/lane/start", {})
    post_json(f"{s.base}/api/items/{item_id}/lane/send", {"text": "go"})
    wait(lambda: _pending(s, item_id) is not None)
    return _pending(s, item_id)


def test_lane_view_before_start(served_runner):
    s = served_runner
    view = _lane(s, "X-1")
    assert view["lane"] is None and view["offline"] is False and view["transcript"] == []
    assert view["budget"] == s.runner.budget()
    status, body = post_json_status(f"{s.base}/api/items/NOPE-1/lane/start", {})
    assert (status, body) == (404, {"error": "not found"})
    status, body = _post(f"{s.base}/api/items/NOPE-1/lane", b"{}")
    assert status == 404


def test_lane_get_unknown_item_is_404(served_runner):
    import urllib.error
    import urllib.request
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(f"{served_runner.base}/api/items/NOPE-1/lane", timeout=5)
    assert e.value.code == 404


def test_start_send_reply_stop_round_trip(served_runner, login):
    s = served_runner
    view = post_json(f"{s.base}/api/items/X-1/lane/start", {})
    assert view["lane"]["state"] in ("running", "idle") and view["lane"]["host"] == "laptop"
    assert s.runner.live_ids() == ["X-1"]
    wait(lambda: _lane(s, "X-1")["lane"]["state"] == "idle")
    view = post_json(f"{s.base}/api/items/X-1/lane/send", {"text": "go\n"})
    owner = [e for e in view["transcript"] if e["kind"] == "owner"]
    assert owner[-1]["text"] == "go"   # trailing newline stripped
    wait(lambda: _pending(s, "X-1") is not None)
    prompt = _pending(s, "X-1")
    assert prompt["kind"] == "question" and prompt["questions"] == Q["questions"]
    assert s.store.get("X-1").state == "in-progress"   # the start moved it; the question did not
    view = post_json(f"{s.base}/api/items/X-1/lane/reply",
                     {"prompt_id": prompt["id"], "answers": {"Merge now?": "Yes"}, "text": "ok"},
                     login(s.server))
    assert view["lane"]["pending"] is None
    answer = [e for e in view["transcript"] if e["kind"] == "answer"]
    assert answer[-1]["prompt_id"] == prompt["id"] and answer[-1]["text"] == "ok"
    wait(lambda: _lane(s, "X-1")["transcript"][-1]["kind"] == "result")
    view = post_json(f"{s.base}/api/items/X-1/lane/stop", {})
    assert view["lane"]["state"] == "stopped" and s.runner.live_ids() == []
    assert any("lane stopped" in ln for ln in s.store.ledger_tail(5))


def test_reply_lane_error_is_409(served_runner, login):
    s = served_runner
    post_json(f"{s.base}/api/items/X-1/lane/start", {})
    # Plan 4c Task 4: a lane reply needs a live session
    login.jar.clear()   # the fixture's session goes; the next request has no cookie
    status, body = post_json_status(f"{s.base}/api/items/X-1/lane/reply",
                                    {"prompt_id": "nope", "decision": "allow"})
    assert (status, body) == (401, {"error": "hello first"})
    status, body = post_json_status(f"{s.base}/api/items/X-1/lane/reply",
                                    {"prompt_id": "nope", "decision": "allow"}, login(s.server))
    assert (status, body) == (409, {"error": "no pending prompt"})


def test_offline_send_is_queued_200(served_runner):
    s = served_runner
    s.runner.cfg.lane_hosts = ["laptop"]   # project garden-ops has host "vps"
    status, body = post_json_status(f"{s.base}/api/items/X-1/lane/start", {})
    assert (status, body) == (409, {"error": "lane offline, answer queued"})
    view = post_json(f"{s.base}/api/items/X-1/lane/send", {"text": "later"})
    assert view["offline"] is True and view["lane"] is None
    assert [(e["kind"], e["text"]) for e in view["transcript"]] == [("delivery", "later")]
    assert s.created == []


def test_budget_429(served_runner):
    s = served_runner
    s.runner.cfg.max_lanes = 1
    post_json(f"{s.base}/api/items/X-1/lane/start", {})
    status, body = post_json_status(f"{s.base}/api/items/X-2/lane/start", {})
    assert status == 429 and body == {"error": "1 lanes live on laptop; stop one first"}
    assert s.runner.live_ids() == ["X-1"]


def test_items_carry_needs_you_and_projects_count_pending(served_runner):
    s = served_runner
    items = {i["id"]: i for i in get_json(f"{s.base}/api/items")}
    assert items["X-1"]["needs_you"] is False and items["X-1"]["lane_state"] is None
    assert items[s.asked.id]["needs_you"] is True and items[s.asked.id]["lane_state"] is None
    assert get_json(f"{s.base}/api/projects")[0]["needs_input"] == 1
    _ask(s, "X-1")
    items = {i["id"]: i for i in get_json(f"{s.base}/api/items")}
    assert items["X-1"]["needs_you"] is True and items["X-1"]["lane_state"] == "idle"
    assert items["X-2"]["needs_you"] is False
    assert s.store.get("X-1").state == "in-progress"   # the start moved it; a prompt never changes item state
    one = get_json(f"{s.base}/api/items/X-1")
    assert one["needs_you"] is True and one["lane_state"] == "idle"
    assert get_json(f"{s.base}/api/projects")[0]["needs_input"] == 2


def test_answer_stops_live_lane(served_runner):
    s = served_runner
    item_id = s.asked.id
    _ask(s, item_id)
    assert item_id in s.runner.live_ids()
    body = post_json(f"{s.base}/api/items/{item_id}/answer", {"option_id": "yes"})
    assert body["state"] == "done" and body["lane_stopped"] is True and "lane_error" not in body
    assert s.runner.live_ids() == []
    assert s.created[0].permission_results == []   # the pending callback was cancelled
    assert _lane(s, item_id)["lane"]["state"] == "stopped"
    assert any(item_id in ln and "lane stopped: item closed" in ln
               for ln in s.store.ledger_tail(5))


def _needs_input(s) -> dict:
    return {p["slug"]: p["needs_input"] for p in get_json(f"{s.base}/api/projects")}


def test_closed_item_with_pending_prompt_does_not_need_you(served_runner, tmp_path):
    s = served_runner
    item_id = s.asked.id
    side = tmp_path / "side"   # X-1 in its own checkout: one live lane per checkout
    side.mkdir()
    s.store.save_project(Project(slug="side", path=side.as_posix(), name="side"))
    x1 = s.store.get("X-1")
    x1.project = "side"
    s.store.save(x1)
    _ask(s, "X-1")
    _ask(s, item_id)
    assert _needs_input(s) == {"garden-ops": 1, "side": 1}
    post_json(f"{s.base}/api/items/{item_id}/answer", {"option_id": "yes"})
    assert s.runner.lanes.get(item_id).pending is not None   # kept for a resume
    one = get_json(f"{s.base}/api/items/{item_id}")
    assert one["state"] == "done" and one["needs_you"] is False
    assert one["lane_state"] == "stopped"
    assert _needs_input(s) == {"garden-ops": 0, "side": 1}   # only X-1 left


def test_answer_without_live_lane_reports_not_stopped(served_runner):
    s = served_runner
    body = post_json(f"{s.base}/api/items/{s.asked.id}/answer", {"option_id": "yes"})
    assert body["state"] == "done" and body["lane_stopped"] is False


def test_answer_saved_when_lane_stop_fails(served_runner, monkeypatch, caplog):
    s = served_runner
    item_id = s.asked.id
    post_json(f"{s.base}/api/items/{item_id}/lane/start", {})

    def boom(*a, **k):
        raise RuntimeError("stop broke")
    monkeypatch.setattr(s.runner, "stop", boom)
    with caplog.at_level("WARNING", logger="dragonos.desk"):
        body = post_json(f"{s.base}/api/items/{item_id}/answer", {"option_id": "yes"})
    assert body["state"] == "done" and body["lane_stopped"] is False
    assert body["lane_error"] == "stop broke"
    assert s.store.get(item_id).state == "done"
    assert any("stop broke" in r.getMessage() for r in caplog.records)


def test_bad_bodies_400(served_runner):
    s = served_runner
    send = f"{s.base}/api/items/X-1/lane/send"
    reply = f"{s.base}/api/items/X-1/lane/reply"
    bad = [
        (send, {}), (send, {"text": ""}), (send, {"text": "\n\n"}), (send, {"text": 5}),
        (send, {"text": "x" * 9000}),
        (reply, {"answers": {"a": "b"}}), (reply, {"prompt_id": "", "decision": "allow"}),
        (reply, {"prompt_id": "p"}), (reply, {"prompt_id": "p", "decision": "maybe"}),
        (reply, {"prompt_id": "p", "answers": ["a"]}),
        (reply, {"prompt_id": "p", "answers": {"a": "b"}, "decision": "allow"}),
        (reply, {"prompt_id": "p", "decision": "allow", "text": 3}),
        (reply, {"prompt_id": "p", "answers": {"Which?": [1]}}),
        (reply, {"prompt_id": "p", "answers": {"Which?": 1}}),
        (reply, {"prompt_id": "p", "answers": {"Which?": {"a": "b"}}}),
    ]
    for url, body in bad:
        status, data = post_json_status(url, body)
        assert status == 400 and isinstance(data.get("error"), str), (url, body, status, data)
    assert _post(send, b"{not json")[0] == 400
    assert _post(f"{s.base}/api/items/X-1/lane/start", b"[]")[0] == 400
    assert post_json_status(send, {"text": "x" * 8000})[0] == 200
    assert s.runner.lanes.get("X-2") is None


def test_lane_posts_keep_the_guard(served_runner):
    import urllib.error
    import urllib.request
    url = f"{served_runner.base}/api/items/X-1/lane/start"
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                 headers={"Content-Type": "text/plain"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 415
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Origin": "http://evil.example"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 403
    assert served_runner.runner.live_ids() == []


def test_status_has_lane_budget(served_runner):
    s = served_runner
    assert get_json(f"{s.base}/api/status")["lanes"] == {
        "host": "laptop", "live": 0, "max": 2, "today": 0, "ceiling": 15,
        "orchestrator": "off", "ticks_today": 0, "tick_ceiling": 48}
    post_json(f"{s.base}/api/items/X-1/lane/start", {})
    lanes = get_json(f"{s.base}/api/status")["lanes"]
    assert lanes["live"] == 1 and lanes["today"] == 1


def test_without_runner_lanes_are_not_running(tmp_path: Path, login):
    store = _store(tmp_path)
    cfg = Config(store=store.root, port=0)
    server, thread, base = _serve(store, cfg, None, login)
    try:
        assert get_json(f"{base}/api/items/X-1/lane") == {
            "lane": None, "offline": True, "transcript": [], "budget": None}
        for action, body in (("start", {}), ("send", {"text": "hi"}),
                             ("reply", {"prompt_id": "p", "decision": "allow"}), ("stop", {})):
            status, data = post_json_status(f"{base}/api/items/X-1/lane/{action}", body,
                                            login(server))
            assert (status, data) == (409, {"error": "lanes are not running"}), action
        assert get_json(f"{base}/api/status")["lanes"] is None
        item = get_json(f"{base}/api/items/X-1")
        assert item["needs_you"] is False and item["lane_state"] is None
        asked = next(i for i in store.list_items(state="needs-owner"))
        body = post_json(f"{base}/api/items/{asked.id}/answer", {"option_id": "yes"})
        assert body["lane_stopped"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_handoff_endpoint_requests_and_the_tick_moves(served_runner):
    """Final review Issue 4: to/unpin write extra.handoff_request (202); the lane tick moves it."""
    s = served_runner
    url = f"{s.base}/api/items/X-1/handoff"
    status, body = post_json_status(url, {"to": "laptop"})
    assert status == 202 and set(body) == {"requested"}
    request = body["requested"]
    assert (request["to"], request["unpin"], request["by"]) == ("laptop", False, "desk")
    assert request["at"] and s.store.get("X-1").extra["handoff_request"] == request
    assert s.runner.lanes.get("X-1") is None   # nothing moved before the tick
    s.runner.tick()
    extra = s.store.get("X-1").extra
    assert extra["host_pin"] == "laptop" and "handoff_request" not in extra
    wait(lambda: _lane(s, "X-1")["lane"]["state"] == "idle")
    assert post_json_status(url, {"to": "laptop"})[0] == 202   # refused by the tick, with a note
    s.runner.tick()
    notes = [e["text"] for e in s.runner.lanes.transcript("X-1") if e["kind"] == "note"]
    assert notes[-1] == "handoff failed: lane already runs on laptop"
    status, data = post_json_status(url, {"to": "mars"})
    assert (status, data) == (409, {"error": "mars is not a lane host here (laptop, vps)"})
    status, body = post_json_status(url, {"unpin": True})
    assert status == 202 and body["requested"]["unpin"] is True and body["requested"]["to"] is None
    s.runner.tick()
    assert "host_pin" not in s.store.get("X-1").extra
    for bad in ({}, {"to": 3}, {"unpin": False}, {"to": "laptop", "unpin": True},
                {"note": "text"}, {"note": {"next": 5}}):
        status, data = post_json_status(url, bad)
        assert status == 400 and isinstance(data.get("error"), str), bad
    assert post_json_status(f"{s.base}/api/items/NOPE-1/handoff", {"to": "laptop"})[0] == 404


def test_lane_stop_runs_outside_the_desk_lock(served_runner):
    """Final review Issue 4: a stop (wrap-up turn and git) never holds the desk lock."""
    s = served_runner
    post_json(f"{s.base}/api/items/X-1/lane/start", {})
    wait(lambda: _lane(s, "X-1")["lane"]["state"] == "idle")
    assert s.server.desk_lock.acquire(timeout=5)
    try:   # another request holds the lock: the stop still goes through
        status, body = post_json_status(f"{s.base}/api/items/X-1/lane/stop", {})
    finally:
        s.server.desk_lock.release()
    assert status == 200 and body["lane"]["state"] == "stopped"


def test_handoff_note_from_a_desk_session(served_runner):
    s = served_runner
    body = post_json(f"{s.base}/api/items/X-2/handoff",
                     {"note": {"done": "read it", "next": "fix it", "open": "",
                               "branch": "dragon/X-2", "head": "abc123"}})
    note = s.store.get("X-2").extra["handoff"]
    assert body == {"handoff": note}
    assert (note["done"], note["next"], note["open"]) == ("read it", "fix it", "")
    assert (note["branch"], note["head"], note["host_from"]) == ("dragon/X-2", "abc123", "desk")
    assert note["written"] and s.runner.lanes.get("X-2") is None


def test_needs_endpoint_stores_the_exact_list(served_runner):
    s = served_runner
    url = f"{s.base}/api/items/X-1/needs"
    s.store.set_extra("X-1", {"needs": ["plotter"]}, by="dragonos")
    post_json(url, {"needs": ["browser", "desktop"]})
    assert s.store.get("X-1").extra["needs"] == ["browser", "desktop"]   # replaced, not merged
    post_json(url, {"needs": []})
    assert s.store.get("X-1").extra["needs"] == []
    status, data = post_json_status(url, {"needs": ["browser", "bogus"]})
    assert (status, data) == (400, {"error": "unknown capability: bogus"})
    for bad in ({}, {"needs": "browser"}, {"needs": [1]}):
        assert post_json_status(url, bad)[0] == 400, bad
    assert s.store.get("X-1").extra["needs"] == []
    # final review T7: null deletes the key, so the needs are parsed from the text again
    assert post_json(url, {"needs": None}) == {"needs": None}
    assert "needs" not in s.store.get("X-1").extra
    assert post_json(url, {"needs": None}) == {"needs": None}   # already gone: no write


def test_static_lane_markup(served_runner):
    import urllib.request
    html = urllib.request.urlopen(f"{served_runner.base}/").read().decode("utf-8")
    for needle in ('id="lane"', 'id="lane-status"', 'id="lane-pending"', 'id="lane-chat"',
                   'id="lane-compose"', 'id="lane-text"'):
        assert needle in html


# -- v0.13.0 Task 6 (G14): a task's lane mode -----------------------------------------------------------

def test_lane_mode_api_sets_the_item_mode(served_runner):
    s = served_runner
    url = f"{s.base}/api/items/X-1/mode"
    assert post_json(url, {"mode": "auto"}) == {"lane_mode": "auto"}
    assert s.store.get("X-1").extra["lane_mode"] == "auto"
    assert any("lane mode: auto" in ln for ln in s.store.ledger_tail(5))
    post_json(f"{s.base}/api/items/X-1/lane/start", {})
    wait(lambda: _lane(s, "X-1")["lane"]["state"] == "idle")
    assert _lane(s, "X-1")["lane"]["mode"] == "auto"
    assert s.created[0].options["permission_mode"] == "auto"
    assert post_json(url, {"mode": "ask"}) == {"lane_mode": "ask"}
    assert s.store.get("X-1").extra["lane_mode"] == "ask"
    assert _lane(s, "X-1")["lane"]["mode"] == "auto"     # the live lane keeps its start's mode


def test_lane_mode_api_rejects_bypass(served_runner):
    s = served_runner
    url = f"{s.base}/api/items/X-1/mode"
    for bad in ({"mode": "bypass"}, {"mode": "bypassPermissions"}, {"mode": "default"}, {"mode": ""},
                {"mode": None}, {"mode": 1}, {}, {"lane_mode": "auto"}):
        status, data = post_json_status(url, bad)
        assert (status, data) == (400, {"error": "lane mode must be ask or auto"}), bad
    assert "lane_mode" not in s.store.get("X-1").extra
    assert post_json_status(f"{s.base}/api/items/NOPE-1/mode", {"mode": "auto"})[0] == 404


def test_lane_mode_api_works_without_lanes(tmp_path: Path, login):
    store = _store(tmp_path)
    cfg = Config(store=store.root, port=0)
    server, thread, base = _serve(store, cfg, None, login)
    try:
        assert post_json(f"{base}/api/items/X-1/mode", {"mode": "auto"}) == {"lane_mode": "auto"}
        assert store.get("X-1").extra["lane_mode"] == "auto"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_lane_mode_route_access():
    """Same class as the per-item lane POSTs (reply, stop): phone and desk; never the tv or a host."""
    from dragonos.desk import access
    for kind, ok in (("phone", True), ("desk", True), ("tv", False), ("laptop", False), ("host", False),
                     ("bridge", False)):
        assert access.allowed(kind, "POST", "/api/items/X-1/mode") is ok, kind
        assert access.allowed(kind, "POST", "/api/items/X-1/lane/stop") is ok, kind
    assert not access.allowed("desk", "GET", "/api/items/X-1/mode")
