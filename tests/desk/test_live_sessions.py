"""v0.14.0: the read-only live-session strip: registry rules, routes, and the hook token's reach."""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from dragonos.config import Config, LiveSessionsConfig
from dragonos.desk.live_sessions import FILE_NAME, MAX_BODY, LiveError, LiveSessions, parse_event
from dragonos.desk.server import make_server
from dragonos.store.store import Store

from .test_access import _call


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def ev(sid="S1", event="start", host="laptop", **kw) -> dict:
    return {"host": host, "session_id": sid, "event": event, **kw}


# -- registry ------------------------------------------------------------------------------------------------
def test_status_per_event_and_end_removes(tmp_path):
    reg = LiveSessions(tmp_path / "l.json", clock=Clock())
    assert reg.record(ev(event="start", project="DragonOS"), "hk")["status"] == "running"
    assert reg.view()[0]["status"] == "running"
    reg.record(ev(event="notify"), "hk")
    assert reg.view()[0]["status"] == "needs you"
    reg.record(ev(event="stop"), "hk")
    row = reg.view()[0]
    assert row["status"] == "idle" and row["project"] == "DragonOS"   # later events keep the start's project
    assert reg.record(ev(event="end"), "hk") == {"ok": True, "status": None}
    assert reg.view() == []


def test_project_is_basename_only_and_title_one_line(tmp_path):
    reg = LiveSessions(None, clock=Clock())
    reg.record(ev(project=r"D:\work\Projects\DragonOS\_wt\waker", title="line one\nline two"), "hk")
    row = reg.view()[0]
    assert row["project"] == "waker" and row["title"] == "line one line two"
    reg.record(ev(sid="S2", project="/home/x/repo/", title="t" * 500), "hk")
    row = next(r for r in reg.view() if r["session_id"] == "S2")
    assert row["project"] == "repo" and len(row["title"]) == 120
    assert "Users" not in json.dumps(reg.view())


@pytest.mark.parametrize("url,kept", [
    ("https://claude.ai/code/session_01ABC", True),
    ("http://claude.ai/code/session_01ABC", False),
    ("https://claude.ai.evil.com/code/x", False),
    ("https://evil.com/?https://claude.ai/code/", False),
    ("javascript:alert(1)", False),
    ("https://claude.ai/code/x\"><script>", False),
    (None, False),
])
def test_url_filter(url, kept):
    reg = LiveSessions(None, clock=Clock())
    reg.record(ev(url=url), "hk")
    assert reg.view()[0]["url"] == (url if kept else None)


@pytest.mark.parametrize("body", [
    {}, ev(host="Box"), ev(host="a b"), ev(host=3), ev(sid=""), ev(sid="x" * 81), ev(sid="a/b"),
    ev(event="begin"), ev(project=["x"]), ev(title={"a": 1}), [],
])
def test_bad_input_refused(body):
    with pytest.raises(LiveError):
        parse_event(body)


def test_stale_and_cap(tmp_path):
    clock = Clock()
    reg = LiveSessions(None, stale_minutes=10, max_sessions=3, clock=clock)
    for i in range(5):
        clock.t += 1
        reg.record(ev(sid=f"S{i}"), "hk")
    assert [r["session_id"] for r in reg.view()] == ["S4", "S3", "S2"]   # the oldest went out, newest first
    clock.t += 9 * 60
    reg.record(ev(sid="S9"), "hk")
    clock.t += 2 * 60   # S2..S4 now past 10 min; S9 is 2 min old
    assert [r["session_id"] for r in reg.view()] == ["S9"]
    assert reg.view()[0]["age_s"] == 120


def test_needs_you_first_then_newest_and_short_sid(tmp_path):
    clock = Clock()
    reg = LiveSessions(None, clock=clock)
    reg.record(ev(sid="A" * 40), "hk")
    clock.t += 5
    reg.record(ev(sid="B"), "hk")
    clock.t += 5
    reg.record(ev(sid="C", event="notify"), "hk")
    clock.t += 5
    reg.record(ev(sid="D"), "hk")
    assert [r["session_id"] for r in reg.view()] == ["C", "D", "B", "A" * 12]


def test_persists_across_restart_and_survives_bad_file(tmp_path):
    path = tmp_path / "cfg" / FILE_NAME
    clock = Clock()
    LiveSessions(path, clock=clock).record(ev(project="p", event="notify"), "hk")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["sessions"][0]["device"] == "hk" and "cwd" not in json.dumps(raw)
    again = LiveSessions(path, clock=clock).view()
    assert again[0]["status"] == "needs you" and again[0]["project"] == "p"
    path.write_text("{not json", encoding="utf-8")
    assert LiveSessions(path, clock=clock).view() == []


def test_thread_safe_records(tmp_path):
    reg = LiveSessions(tmp_path / "l.json", max_sessions=200)
    threads = [threading.Thread(target=lambda i=i: [reg.record(ev(sid=f"T{i}-{j}"), "hk") for j in range(10)])
               for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(reg.view()) == 80


# -- routes ---------------------------------------------------------------------------------------------------
def _serve(tmp_path: Path, enabled: bool, live: LiveSessions | None = None):
    store = Store(tmp_path / "store")
    cfg = Config(store=store.root, port=0, live_sessions=LiveSessionsConfig(enabled=enabled))
    server = make_server(store, cfg, live=live)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}", store, thread


@pytest.fixture
def served_on(tmp_path):
    server, base, store, thread = _serve(tmp_path, True, LiveSessions(tmp_path / "live.json"))
    try:
        yield server, base
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5); store.close()


@pytest.fixture
def served_off(tmp_path):
    server, base, store, thread = _serve(tmp_path, False, LiveSessions(tmp_path / "live.json"))
    try:
        yield server, base
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5); store.close()


def _bearer(server, name="hk", kind="hook") -> dict:
    return {"Authorization": f"Bearer {server.devices.add(name, kind)}"}


def test_hook_posts_and_phone_reads(served_on, login):
    server, base = served_on
    hook = _bearer(server)
    status, body = _call(f"{base}/api/live-sessions", method="POST",
                         body=ev(project="/x/DragonOS", url="https://claude.ai/code/session_1"), headers=hook)
    assert (status, body) == (200, {"ok": True, "status": "running"})
    phone = {"Cookie": login(server, kind="phone")}
    status, view = _call(f"{base}/api/live-sessions", headers=phone)
    assert status == 200 and view["enabled"] is True
    row = view["sessions"][0]
    assert {k: row[k] for k in ("host", "session_id", "project", "status", "url")} == {
        "host": "laptop", "session_id": "S1", "project": "DragonOS", "status": "running",
        "url": "https://claude.ai/code/session_1"}
    assert set(row) == {"host", "session_id", "project", "title", "status", "url", "last_seen", "age_s"}


def test_hook_bad_body_400_and_too_large_413(served_on):
    server, base = served_on
    hook = _bearer(server)
    assert _call(f"{base}/api/live-sessions", method="POST", body=ev(event="nope"), headers=hook)[0] == 400
    big = ev(title="x" * (MAX_BODY + 10))
    assert _call(f"{base}/api/live-sessions", method="POST", body=big, headers=hook)[0] == 413


def test_hook_token_refused_everywhere_else(served_on):
    server, base = served_on
    hook = _bearer(server)
    assert _call(f"{base}/api/live-sessions", headers=hook) == (403, {"error": "not allowed for hook"})
    assert _call(f"{base}/api/items", headers=hook) == (403, {"error": "not allowed for hook"})
    assert _call(f"{base}/api/status", headers=hook) == (403, {"error": "not allowed for hook"})
    assert _call(f"{base}/api/host/work", headers=hook)[0] == 403
    assert _call(f"{base}/api/sessions", method="POST", body={}, headers=hook)[0] == 403
    assert _call(f"{base}/badge?token={server.devices.add('hk2', 'hook')}") == (401, {"error": "unauthorized"})
    token = server.devices.add("hk3", "hook")
    status, _ = _call(f"{base}/api/hello", method="POST", body={"token": token, "mode": "phone", "device": "x"})
    assert (status, _) == (403, {"error": "hook tokens may not hello"})   # never a page session


def test_page_kinds_cannot_post(served_on, login):
    server, base = served_on
    phone = {"Cookie": login(server, kind="phone")}
    assert _call(f"{base}/api/live-sessions", method="POST", body=ev(), headers=phone) == (
        403, {"error": "not allowed for phone"})
    laptop = _bearer(server, "lap", "laptop")
    assert _call(f"{base}/api/live-sessions", method="POST", body=ev(), headers=laptop)[0] == 403
    assert _call(f"{base}/api/live-sessions")[0] == 401


def test_off_hook_404_and_page_empty(served_off, login):
    server, base = served_off
    assert server.live is None
    hook = _bearer(server)
    assert _call(f"{base}/api/live-sessions", method="POST", body=ev(), headers=hook) == (
        404, {"error": "not found"})
    phone = {"Cookie": login(server, kind="phone")}
    assert _call(f"{base}/api/live-sessions", headers=phone) == (200, {"enabled": False, "sessions": []})


def test_on_by_config_uses_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfgdir" / "config.yml"))
    server, base, store, thread = _serve(tmp_path, True)
    try:
        assert server.live is not None
        assert server.live.path == tmp_path / "cfgdir" / FILE_NAME
        assert server.live.stale_s == 240 * 60 and server.live.max_sessions == 20
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5); store.close()


# -- v0.18.0: prompt and answered ------------------------------------------------------------------------------
def test_prompt_is_running_from_idle_and_needs_you_and_keeps_the_start_fields():
    reg = LiveSessions(None, clock=Clock())
    reg.record(ev(event="start", project="hub", title="T", url="https://claude.ai/code/session_1"), "hk")
    reg.record(ev(event="stop"), "hk")
    assert reg.record(ev(event="prompt"), "hk") == {"ok": True, "status": "running"}
    reg.record(ev(event="notify"), "hk")
    assert reg.record(ev(event="prompt"), "hk")["status"] == "running"
    row = reg.view()[0]
    assert (row["status"], row["project"], row["title"], row["url"]) == (
        "running", "hub", "T", "https://claude.ai/code/session_1")


STATUS_OF = {"stop": "idle", "start": "running"}


def test_answered_clears_needs_you_only():
    clock = Clock()
    reg = LiveSessions(None, clock=clock)
    reg.record(ev(event="notify", project="hub"), "hk")
    clock.t += 30
    assert reg.record(ev(event="answered"), "hk") == {"ok": True, "status": "running"}
    row = reg.view()[0]
    assert row["status"] == "running" and row["age_s"] == 0 and row["project"] == "hub"
    for start in ("stop", "start"):
        reg.record(ev(event=start), "hk")
        seen = reg.view()[0]["age_s"]
        clock.t += 10
        assert reg.record(ev(event="answered"), "hk")["status"] == STATUS_OF[start]
        assert reg.view()[0]["age_s"] == seen + 10   # last_seen not refreshed



def test_answered_creates_no_row():
    reg = LiveSessions(None, clock=Clock())
    assert reg.record(ev(sid="NEW", event="answered"), "hk") == {"ok": True, "status": None}
    assert reg.view() == []


def test_answered_from_another_device_changes_nothing():
    reg = LiveSessions(None, clock=Clock())
    reg.record(ev(event="notify"), "laptop-hook")
    assert reg.record(ev(event="answered"), "hub-hook")["status"] == "needs you"
    assert reg.view()[0]["status"] == "needs you"


def test_a_file_saved_before_the_new_events_loads(tmp_path):
    path = tmp_path / FILE_NAME
    rows = [{"host": "laptop", "session_id": "S1", "project": "p", "title": "", "url": "", "status": "needs you",
             "last_seen": 1_800_000_000.0, "device": "hk"},
            {"host": "box", "session_id": "S2", "project": "q", "title": "", "url": "", "status": "idle",
             "last_seen": 1_800_000_000.0, "device": "hk"}]
    path.write_text(json.dumps({"sessions": rows}), encoding="utf-8")
    reg = LiveSessions(path, clock=Clock())
    assert [(r["session_id"], r["status"]) for r in reg.view()] == [("S1", "needs you"), ("S2", "idle")]
    assert reg.record(ev(event="answered"), "hk")["status"] == "running"


@pytest.mark.parametrize("event", ["prompt", "answered"])
def test_new_events_over_the_route_for_hook_tokens_only(served_on, login, event):
    server, base = served_on
    hook = _bearer(server)
    assert _call(f"{base}/api/live-sessions", method="POST", body=ev(event="notify"), headers=hook)[0] == 200
    status, body = _call(f"{base}/api/live-sessions", method="POST", body=ev(event=event), headers=hook)
    assert (status, body) == (200, {"ok": True, "status": "running"})
    phone = {"Cookie": login(server, kind="phone")}
    assert _call(f"{base}/api/live-sessions", method="POST", body=ev(event=event), headers=phone)[0] == 403
    laptop = _bearer(server, "lap", "laptop")
    assert _call(f"{base}/api/live-sessions", method="POST", body=ev(event=event), headers=laptop)[0] == 403


@pytest.mark.parametrize("event", ["start", "notify", "prompt", "stop", "end", "answered"])
def test_only_the_rows_device_changes_it(event):
    reg = LiveSessions(None, clock=Clock())
    reg.record(ev(event="notify", project="p", title="T"), "laptop-hook")
    reg.record(ev(event="stop"), "laptop-hook")
    assert reg.record(ev(event=event, project="other", title="X"), "hub-hook") == {"ok": True, "status": "idle"}
    row = reg.view()[0]
    assert (row["status"], row["project"], row["title"]) == ("idle", "p", "T")
    assert reg.record(ev(event=event), "laptop-hook")["status"] == {
        "start": "running", "notify": "needs you", "prompt": "running", "stop": "idle", "end": None,
        "answered": "idle"}[event]


def test_a_first_event_creates_the_row_for_its_device_and_renamed_devices_age_out():
    clock = Clock()
    reg = LiveSessions(None, stale_minutes=10, clock=clock)
    assert reg.record(ev(event="stop"), "hub-hook")["status"] == "idle"   # a first event creates the row
    assert reg.record(ev(event="notify"), "hub-hook-2")["status"] == "idle"   # renamed: refused ...
    clock.t += 11 * 60
    assert reg.view() == []                                                  # ... until the old row ages out
    assert reg.record(ev(event="notify"), "hub-hook-2")["status"] == "needs you"
