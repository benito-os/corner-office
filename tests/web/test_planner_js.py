"""v0.18.0: the planner view (planner.js) and its wiring in desk.js, under node (skips without it)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).parent
WEB = HERE.parents[1] / "dragonos" / "desk" / "web"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _run(script: str, *args: str) -> dict:
    out = subprocess.run([NODE, str(HERE / "js" / script), *args], capture_output=True, text=True, timeout=60,
                         encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def view() -> dict:
    return _run("planner_view.mjs", str(WEB / "planner.js"))


@pytest.fixture(scope="module")
def desk_on() -> dict:
    return _run("desk_planner.mjs", str(WEB / "desk.js"), "on")


@pytest.fixture(scope="module")
def desk_off() -> dict:
    return _run("desk_planner.mjs", str(WEB / "desk.js"), "off")


def test_hidden_while_off_or_unread(view):
    assert view["offHidden"] and view["nullHidden"] and view["emptyShown"]


def test_rows_status_reason_as_of_and_button(view):
    assert view["summary"] == "Planner"
    assert [(r["slug"], r["cls"], r["name"], r["status"], r["button"]) for r in view["rows"]] == [
        ("gamma", "waiting", "Gamma", "Waiting on you", "Pause"),
        ("delta", "stalled", "delta", "Stalled", "Pause"),        # no name: the slug
        ("alpha", "active", "Alpha", "Active", "Pause"),
        ("beta", "paused", "Beta", "Paused", "Resume"),
    ]
    assert [r["asOf"] for r in view["rows"]] == ["as of now", "", "as of 3 d ago", "as of 3 h ago"]
    assert view["rows"][1]["reason"] == "<b>no merge</b>"   # store text stays text, never markup
    assert view["rows"][3]["label"] == "Resume Beta" and all(r["links"] == 0 for r in view["rows"])
    assert view["calls"] == [["gamma", True], ["delta", True], ["alpha", True], ["beta", False]]
    assert view["asOf"] == ["as of 1 h ago", "", ""]
    assert view["error"] == [["Pause failed: no", "status"]] and view["errorEmpty"] == ["Resume failed: x"]


def test_status_filter_pills_and_rule(view):
    assert view["pills"] == [["All", "false"], ["Actionable", "true"], ["Not actionable", "false"]]
    assert view["picked"] == ["all", "actionable", "not"]
    assert view["actionable"] == ["D"] and view["notActionable"] == ["N", "Q"] and view["allIsNull"]


def test_desk_shows_planner_and_filters_items(desk_on):
    assert desk_on["plannerHidden"] is False and desk_on["filterHidden"] is False
    first, second = desk_on["rows"]
    assert first.startswith("Garden Ops1 open cardWaiting on you") and first.endswith("Pause")
    assert second == "Novapaused by youPausedResume"
    assert desk_on["pills"] == [["All", "true"], ["Actionable", "false"], ["Not actionable", "false"]]
    assert desk_on["needsAll"] == ["N-1", "OPS-1"]
    assert desk_on["needsActionable"] == ["OPS-1"] and desk_on["pressed"] == "true"   # the notice is not actionable
    assert desk_on["needsNot"] == ["N-1"] and desk_on["flowNot"] == ["OPS-2"]
    assert desk_on["needsBack"] == ["N-1", "OPS-1"]
    assert desk_on["posts"][0] == ["/api/projects/garden-ops/pause", {"paused": True}]
    assert desk_on["plannerGets"] >= 2


def test_desk_keeps_the_filter_through_a_failed_read_and_says_a_refused_pause(desk_on):
    assert desk_on["blipRead"] == 1   # the change frame's reload did read the planner, and it failed
    assert desk_on["afterBlip"] == {"pressed": "true", "needs": ["OPS-1"], "plannerHidden": False}
    assert desk_on["pauseError"] == ["Pause failed: project.yml not changed: x"]


def test_desk_hides_everything_when_off(desk_off):
    assert desk_off["plannerHidden"] is True and desk_off["filterHidden"] is True
    assert desk_off["rows"] == [] and desk_off["pills"] == []
    assert desk_off["needsAll"] == ["N-1", "OPS-1"]
    assert desk_off["plannerGets"] == 0   # /api/status says off: the page never asks


def test_page_wires_the_planner():
    page = (WEB / "index.html").read_text(encoding="utf-8")
    assert '<details class="planner" id="planner" hidden></details>' in page
    assert 'id="status-filter"' in page and page.index('id="filter"') < page.index('id="status-filter"')
    desk = (WEB / "desk.js").read_text(encoding="utf-8")
    assert 'from "./planner.js"' in desk
    assert 'if (EMBED || !status || status.planner !== true) plannerView = null;' in desk   # TV embed never reads it
