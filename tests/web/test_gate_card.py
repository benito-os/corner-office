"""v0.13.2 hook v3 Task 11: the pages render a gate card (tool ``gate:<tool>``) with its effect as the title and the
command under a closed Details. Static: the renderers name ``gate:`` and share one helper."""
from __future__ import annotations

from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "dragonos" / "desk" / "web"


def _read(name: str) -> str:
    return (WEB / name).read_text(encoding="utf-8")


def test_sessions_renderer_names_the_gate_prefix_and_details():
    js = _read("sessions.js")
    assert "export function gateCard" in js and "gate:" in js
    assert '"Details"' in js and 'h("details"' in js


def test_thread_and_desk_lane_box_both_use_the_gate_helper():
    assert js_uses(_read("sessions.js"), "gateCard(p.tool, p.input)")   # the session thread's pending card
    desk = _read("desk.js")
    assert "gateCard, gateDetails" in desk and "gateCard(prompt.tool, prompt.input)" in desk   # the lane box


def test_details_is_never_open_by_default():
    js = _read("sessions.js")
    assert "open" not in js[js.index("export function gateDetails"):js.index("function question(")]


def js_uses(js: str, needle: str) -> bool:
    return needle in js


def test_gate_card_behaviour():
    """Final wave (Task 11 minors): the title's verb is serve's ``verb`` field only (never the command text), an
    empty Details is not drawn, and Details stays closed."""
    import json
    import shutil
    import subprocess

    import pytest
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    here = Path(__file__).resolve().parent
    run = subprocess.run([node, str(here / "js" / "gate_card.mjs"), str(WEB / "sessions.js")], capture_output=True,
                         text=True, timeout=30, encoding="utf-8")
    assert run.returncode == 0, run.stderr
    o = json.loads(run.stdout.strip().splitlines()[-1])
    assert o["served"] == "git push would force-update origin/main"
    assert o["noVerb"] == "git would delete origin/feat" and o["oddVerb"] == "git would delete origin/feat"
    assert o["notGate"] is None and o["noEffect"] is None and o["emptyDetails"] is None
    assert "git push" in o["details"] and "in /w" in o["details"] and o["detailsOpen"] is False
