"""Desk endpoints for the orchestrator and the brief, served with a Runner on a fake client."""
from __future__ import annotations

import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragonos.brief import write_brief
from dragonos.config import Config
from dragonos.lanes.records import ORCHESTRATOR_ID, Lane
from dragonos.lanes.runner import Runner
from lanes.fake import init, make_factory, result, said

from .test_api import get_json, post_json, post_json_status
from .test_lane_api import _pending, _serve, _store, served_runner, wait  # noqa: F401

TICK_LINE = "Tick: filed 0, recommended 0, closed 0, done-checks 0, notes 0, brief no."
SCRIPT = {n: [init("orch-1"), said(f"Looked.\n{TICK_LINE}"), result("orch-1")]
          for n in range(6)}
VIEW_KEYS = {"enabled", "state", "paused", "last_tick", "last_summary", "next_tick_in",
             "ticks_today", "tick_ceiling", "changes", "brief_hour", "tick_minutes"}


@pytest.fixture
def served(tmp_path: Path, login):
    store = _store(tmp_path)
    cfg = Config(store=store.root, port=0, host_role="laptop", lane_hosts=["laptop", "vps"],
                 max_lanes=2, daily_starts=15, orchestrator=True, brief_hour=7)
    created: list = []
    runner = Runner(store, cfg, client_factory=make_factory(SCRIPT, created))
    runner.start_thread()
    server, thread, base = _serve(store, cfg, runner, login)
    try:
        yield SimpleNamespace(base=base, store=store, runner=runner, created=created)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        runner.shutdown()


def _orch(s) -> dict:
    return get_json(f"{s.base}/api/orchestrator")


def _ledger(s, text: str) -> int:
    return sum(1 for ln in s.store.ledger_tail(200) if text in ln)


def _pause(s, reason: str = "3 idle ticks") -> None:
    lane = s.runner.lanes.get(ORCHESTRATOR_ID) or Lane(
        item_id=ORCHESTRATOR_ID, host="laptop",
        cwd=(s.store.root / "orchestrator").as_posix(), state="idle")
    lane.orch = {**(lane.orch or {}), "paused": reason, "idle_ticks": 3}
    s.runner.lanes.save(lane)


def test_orchestrator_view_and_tick_now(served):
    s = served
    view = _orch(s)
    assert set(view) == VIEW_KEYS
    assert view["enabled"] is True and view["state"] == "off" and view["ticks_today"] == 0
    assert view["brief_hour"] == 7
    status, body = post_json_status(f"{s.base}/api/orchestrator/tick", {})
    assert status == 202 and set(body) == VIEW_KEYS
    wait(lambda: _orch(s)["ticks_today"] == 1)
    view = _orch(s)
    assert view["state"] == "idle" and view["last_summary"] == TICK_LINE
    assert _ledger(s, f"orchestrator tick: {TICK_LINE}") == 1
    assert get_json(f"{s.base}/api/status")["orchestrator"]["ticks_today"] == 1


def test_brief_endpoint_none_then_text(served):
    s = served
    assert get_json(f"{s.base}/api/brief") == {"date": None, "text": ""}
    write_brief(s.store, s.runner.lanes, "2026-10-27")
    write_brief(s.store, s.runner.lanes, "2026-10-28", note="All quiet.")
    body = get_json(f"{s.base}/api/brief")
    assert body["date"] == "2026-10-28"
    assert body["text"].startswith("# Brief 2026-10-28") and "All quiet." in body["text"]


def test_owner_answer_notifies_runner(served):
    s = served
    _pause(s)
    assert _orch(s)["paused"] == "3 idle ticks"
    asked = next(i for i in s.store.list_items(state="needs-owner"))
    post_json(f"{s.base}/api/items/{asked.id}/answer", {"option_id": "yes"})
    assert _orch(s)["paused"] == ""
    assert _ledger(s, "orchestrator woken: answer") == 1
    _pause(s)
    post_json(f"{s.base}/api/items/X-1/lane/start", {})
    assert _orch(s)["paused"] == ""
    assert _ledger(s, "orchestrator woken: lane start") == 1


def test_lane_send_and_reply_notify_runner(served_runner, login):
    s = served_runner   # its script parks a question on the first owner message
    post_json(f"{s.base}/api/items/X-1/lane/start", {})
    _pause(s)
    post_json(f"{s.base}/api/items/X-1/lane/send", {"text": "go"})
    assert _orch(s)["paused"] == ""
    assert _ledger(s, "orchestrator woken: lane send") == 1
    wait(lambda: _pending(s, "X-1") is not None)
    prompt = _pending(s, "X-1")
    _pause(s)
    view = post_json(f"{s.base}/api/items/X-1/lane/reply",
                     {"prompt_id": prompt["id"], "answers": {"Merge now?": "Yes"}},
                     login(s.server))
    assert view["lane"]["pending"] is None
    assert _orch(s)["paused"] == ""
    assert _ledger(s, "orchestrator woken: lane reply") == 1


def test_owner_action_notify_failure_keeps_success(served, monkeypatch, caplog):
    s = served

    def boom(note):
        raise RuntimeError("orchestrator broke")

    monkeypatch.setattr(s.runner, "notify_owner_action", boom)
    asked = next(i for i in s.store.list_items(state="needs-owner"))
    body = post_json(f"{s.base}/api/items/{asked.id}/answer", {"option_id": "yes"})
    assert body["state"] == "done"
    assert "orchestrator broke" in caplog.text


def test_without_runner_orchestrator_off(tmp_path: Path, login):
    store = _store(tmp_path)
    cfg = Config(store=store.root, port=0)
    server, thread, base = _serve(store, cfg, None, login)
    try:
        assert get_json(f"{base}/api/orchestrator") == {"enabled": False, "state": "off"}
        status, body = post_json_status(f"{base}/api/orchestrator/tick", {})
        assert (status, body) == (409, {"error": "lanes are not running"})
        assert get_json(f"{base}/api/status")["orchestrator"] is None
        assert get_json(f"{base}/api/brief") == {"date": None, "text": ""}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_orchestrator_tick_keeps_the_guard(served):
    import urllib.error
    req = urllib.request.Request(f"{served.base}/api/orchestrator/tick", data=b"{}",
                                 method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Origin": "http://evil.example"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=5)
    assert e.value.code == 403
    assert served.created == []


def test_static_orchestrator_markup(served):
    html = urllib.request.urlopen(f"{served.base}/").read().decode("utf-8")
    # Plan 5c Task 8: the brief renders as nodes into #brief-body (the <pre id="brief-text"> is gone)
    for needle in ('id="brief-band"', 'id="brief-date"', 'id="brief-body"',
                   'id="orchestrator-status"', 'id="tick-now"'):
        assert needle in html
    assert html.index('id="brief-band"') < html.index('id="projects-h"')
    js = urllib.request.urlopen(f"{served.base}/static/desk.js").read().decode("utf-8")
    assert "innerHTML" not in js
    for needle in ("/api/brief", "/api/orchestrator", "/api/orchestrator/tick"):
        assert needle in js
