"""v0.14.0: the live-session strip (live.js) under node (skips without it)."""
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


@pytest.fixture(scope="module")
def strip() -> dict:
    out = subprocess.run([NODE, str(HERE / "js" / "live_strip.mjs"), str(WEB / "live.js")], capture_output=True,
                         text=True, timeout=30, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_hidden_when_off_empty_or_unread(strip):
    assert strip["offHidden"] and strip["emptyHidden"] and strip["nullHidden"]


def test_rows_and_read_only(strip):
    assert strip["shown"] and strip["heading"] == "Live sessions 2"
    first, second = strip["rows"]
    assert first == {"needs": True, "idle": False, "host": "laptop", "project": "DragonOS", "status": "needs you",
                     "age": "now", "buttons": 0,
                     "links": [{"href": "https://claude.ai/code/session_1", "target": "_blank",
                                "rel": "noopener noreferrer", "text": "›"}]}   # v0.14.5: the row is the link
    assert second["idle"] and second["host"] == "box" and second["age"] == "2 h"
    assert second["links"] == [] and second["buttons"] == 0   # a non-claude.ai URL never becomes a link


def test_page_wires_the_strip():
    page = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="live-strip"' in page
    desk = (WEB / "desk.js").read_text(encoding="utf-8")
    assert 'from "./live.js"' in desk and 'startLiveStrip($("live-strip"), getJSON, { onView: onLiveView })' in desk
    # v0.14.5: the strip lives in the glance panel
    assert page.index('id="glance-panel"') < page.index('id="live-strip"')
