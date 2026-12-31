"""Hubs Phase 6: desk.js text_options (a release card's Ask for changes) under node (skips without node)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).parent
DESK = HERE.parents[1] / "dragonos" / "desk" / "web" / "desk.js"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_text_option_needs_text_and_sends_no_probe():
    out = subprocess.run([NODE, str(HERE / "js" / "release_text_option.mjs"), str(DESK)], capture_output=True,
                         text=True, timeout=60, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert r["afterTap"] == {"posts": 0, "answerDisabled": True}
    assert r["emptySubmit"] == {"posts": 0}
    assert r["afterText"] == {"answerDisabled": False}
    assert r["submitted"] == [{"option_id": "changes", "text": "split the migration", "confirm": None}]
    assert r["publishProbe"] == [{"option_id": "publish", "text": ""}]
