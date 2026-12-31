"""v0.18.0 planner routes: GET /api/planner, POST /api/projects/<slug>/pause, paused on GET /api/projects; who may call."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest
import yaml

from dragonos.config import Config, LiveSessionsConfig, PlannerConfig
from dragonos.desk.live_sessions import LiveSessions
from dragonos.desk.server import make_server
from dragonos.store.items import Item, Option
from dragonos.store.projects import Project
from dragonos.store.store import Store

from .test_access import _call


def _serve(tmp_path: Path, enabled: bool):
    store = Store(tmp_path / "store")
    store.save_project(Project(slug="alpha", path="/srv/repos/Alpha", name="Alpha"))
    store.save_project(Project(slug="beta", path="/srv/repos/beta", name="Beta"))
    store.save_project(Project(slug="gamma", path="/srv/repos/gamma", name="Gamma"))
    cfg = Config(store=store.root, port=0, planner=PlannerConfig(enabled=enabled),
                 live_sessions=LiveSessionsConfig(enabled=True))
    server = make_server(store, cfg, live=LiveSessions(tmp_path / "live.json"))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}", store, thread


@pytest.fixture
def on(tmp_path):
    server, base, store, thread = _serve(tmp_path, True)
    try:
        yield server, base, store
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5); store.close()


@pytest.fixture
def off(tmp_path):
    server, base, store, thread = _serve(tmp_path, False)
    try:
        yield server, base, store
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=5); store.close()


def _bearer(server, name, kind, role="") -> dict:
    return {"Authorization": f"Bearer {server.devices.add(name, kind, role)}"}


def test_off_reads_disabled_and_pause_404(off, login):
    server, base, store = off
    phone = {"Cookie": login(server, kind="phone")}
    assert _call(f"{base}/api/planner", headers=phone) == (200, {"enabled": False, "projects": []})
    assert _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": True}, headers=phone) == (
        404, {"error": "not found"})
    assert store.get_project("alpha").paused is False
    status, projects = _call(f"{base}/api/projects", headers=phone)
    assert status == 200 and all("paused" not in p for p in projects)   # off: the rows are as before
    assert _call(f"{base}/api/status", headers=phone)[1]["planner"] is False


def test_rows_sorted_with_card_and_session(on, login):
    server, base, store = on
    store.save(Item(id="D-1", kind="ask", state="needs-owner", title="d", project="gamma",
                    options=[Option("yes", "Yes"), Option("no", "No")]))
    store.save(Item(id="N-1", kind="flag", state="needs-owner", title="n", project="beta",
                    options=[Option("ok", "OK", recommended=True)]))   # a notice: beta stays stalled
    hook = _bearer(server, "hk", "hook")
    assert _call(f"{base}/api/live-sessions", method="POST", headers=hook,
                 body={"host": "box", "session_id": "S1", "event": "notify", "project": "/srv/repos/Alpha"})[0] == 200
    desk = {"Cookie": login(server, kind="desk")}
    status, body = _call(f"{base}/api/planner", headers=desk)
    assert status == 200 and body["enabled"] is True and body["active_days"] == 7
    got = [(r["slug"], r["status"], r["reason"]) for r in body["projects"]]
    assert got == [("alpha", "waiting on you", "a session needs you"), ("gamma", "waiting on you", "1 open card"),
                   ("beta", "stalled", "no merge or answered card recorded; commits not tracked")]
    assert body["projects"][0]["unknown"] == ["commit"]


def test_pause_and_resume_write_project_and_one_ledger_line(on, login):
    server, base, store = on
    phone = {"Cookie": login(server, kind="phone")}
    path = store.projects_dir / "alpha" / "project.yml"
    before = path.read_bytes()
    assert _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": True}, headers=phone) == (
        200, {"slug": "alpha", "paused": True, "changed": True})
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["paused"] is True
    lines = store.ledger_for("alpha")
    assert len(lines) == 1 and "by: owner" in lines[0] and lines[0].endswith("planner: paused on phone")
    # the same value again changes nothing and writes no line
    assert _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": True}, headers=phone)[1][
        "changed"] is False
    assert len(store.ledger_for("alpha")) == 1
    status, body = _call(f"{base}/api/planner", headers=phone)
    row = next(r for r in body["projects"] if r["slug"] == "alpha")
    assert (row["status"], row["paused"]) == ("paused", True) and row["as_of"] is not None
    assert body["projects"][-1]["slug"] == "alpha"   # paused rows sort last
    status, projects = _call(f"{base}/api/projects", headers=phone)
    assert next(p for p in projects if p["slug"] == "alpha")["paused"] is True
    desk = {"Cookie": login(server, kind="desk")}
    assert _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": False}, headers=desk)[0] == 200
    assert path.read_bytes() == before   # resumed: the sidecar is as it was
    lines = store.ledger_for("alpha")
    assert len(lines) == 2 and lines[1].endswith("planner: resumed on desk") and "by: owner" in lines[1]
    assert _call(f"{base}/api/status", headers=desk)[1]["planner"] is True


def test_pause_bad_body_and_unknown_project(on, login):
    server, base, store = on
    phone = {"Cookie": login(server, kind="phone")}
    for body in ({}, {"paused": "yes"}, {"paused": 1}, {"paused": None}):
        assert _call(f"{base}/api/projects/alpha/pause", method="POST", body=body, headers=phone) == (
            400, {"error": "paused must be true or false"})
    assert _call(f"{base}/api/projects/nope/pause", method="POST", body={"paused": True}, headers=phone) == (
        404, {"error": "not found"})
    assert _call(f"{base}/api/projects/..%2Fx/pause", method="POST", body={"paused": True}, headers=phone)[0] == 404
    for bad in ("%2E", "%2E%2E", ".", ".."):
        assert _call(f"{base}/api/projects/{bad}/pause", method="POST", body={"paused": True},
                     headers=phone)[0] in (400, 404), bad
    assert store.ledger_tail(10) == []


def test_only_example_surfaces_may_pause_or_read(on, login):
    server, base, store = on
    tv = {"Cookie": login(server, kind="tv")}
    assert _call(f"{base}/api/planner", headers=tv) == (403, {"error": "not allowed for tv"})
    assert _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": True}, headers=tv) == (
        403, {"error": "not allowed for tv"})
    for name, kind, role in (("hk", "hook", ""), ("lap", "laptop", ""), ("box", "host", "box")):
        token = _bearer(server, name, kind, role)
        assert _call(f"{base}/api/planner", headers=token)[0] == 403, kind
        assert _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": True},
                     headers=token)[0] == 403, kind
    bridge = _bearer(server, "br", "bridge")
    assert _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": True},
                 headers=bridge)[0] in (401, 403)
    assert _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": True})[0] == 401
    assert store.get_project("alpha").paused is False and store.ledger_for("alpha") == []


HAND_WRITTEN = """# my notes on this project: keep me
slug: alpha
path: /srv/repos/Alpha
name: Alpha
goal: ship it   # an inline comment
owner_note: a key this version does not know
"""


def test_pause_edits_only_the_paused_line_of_a_hand_written_file(on, login):
    server, base, store = on
    path = store.projects_dir / "alpha" / "project.yml"
    path.write_text(HAND_WRITTEN, encoding="utf-8")
    phone = {"Cookie": login(server, kind="phone")}
    assert _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": True}, headers=phone)[0] == 200
    assert path.read_text(encoding="utf-8") == HAND_WRITTEN + "paused: true\n"
    assert store.get_project("alpha").paused is True
    assert _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": False}, headers=phone)[0] == 200
    assert path.read_text(encoding="utf-8") == HAND_WRITTEN
    # a hand-written "paused: false" line is replaced in place, then removed on resume
    path.write_text(HAND_WRITTEN.replace("goal:", "paused: false\ngoal:"), encoding="utf-8")
    assert _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": True}, headers=phone)[0] == 200
    assert path.read_text(encoding="utf-8") == HAND_WRITTEN.replace("goal:", "paused: true\ngoal:")
    _call(f"{base}/api/projects/alpha/pause", method="POST", body={"paused": False}, headers=phone)
    assert path.read_text(encoding="utf-8") == HAND_WRITTEN


def test_pause_refuses_a_file_whose_slug_is_not_the_url(on, login):
    server, base, store = on
    path = store.projects_dir / "beta" / "project.yml"
    before = path.read_text(encoding="utf-8").replace("slug: beta", "slug: gamma")
    path.write_text(before, encoding="utf-8")
    phone = {"Cookie": login(server, kind="phone")}
    status, body = _call(f"{base}/api/projects/beta/pause", method="POST", body={"paused": True}, headers=phone)
    assert status == 409 and "fix its slug line" in body["error"]
    assert path.read_text(encoding="utf-8") == before and store.ledger_for("beta") == []


def test_pause_on_unusual_files_is_409_with_a_fix_never_500(on, login):
    server, base, store = on
    phone = {"Cookie": login(server, kind="phone")}
    path = store.projects_dir / "beta" / "project.yml"
    flow = "{slug: beta, path: /srv/repos/beta, name: Beta}\n"   # a flow mapping: an appended line breaks it
    path.write_text(flow, encoding="utf-8")
    status, body = _call(f"{base}/api/projects/beta/pause", method="POST", body={"paused": True}, headers=phone)
    assert status == 409 and "fix projects/beta/project.yml by hand" in body["error"]
    assert path.read_text(encoding="utf-8") == flow and store.ledger_for("beta") == []
    path.write_text("slug: [beta\n", encoding="utf-8")                # does not load at all
    status, body = _call(f"{base}/api/projects/beta/pause", method="POST", body={"paused": True}, headers=phone)
    assert status == 409 and body["error"].startswith("project.yml does not load: fix")


def test_pause_keeps_crlf(on, login):
    server, base, store = on
    phone = {"Cookie": login(server, kind="phone")}
    path = store.projects_dir / "gamma" / "project.yml"
    crlf = HAND_WRITTEN.replace("slug: alpha", "slug: gamma").replace("\n", "\r\n").encode("utf-8")
    path.write_bytes(crlf)
    assert _call(f"{base}/api/projects/gamma/pause", method="POST", body={"paused": True}, headers=phone)[0] == 200
    assert path.read_bytes() == crlf + b"paused: true\r\n"
    assert _call(f"{base}/api/projects/gamma/pause", method="POST", body={"paused": False}, headers=phone)[0] == 200
    assert path.read_bytes() == crlf
