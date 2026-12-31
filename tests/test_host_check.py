import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "host-check.sh"
TOOLS = [
    "claude", "node", "npm", "python3", "chromium",
    "playwright", "gradle", "piper", "tailscale",
]


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
def test_host_check_reports_every_tool():
    res = subprocess.run(
        ["bash", str(SCRIPT)], capture_output=True, text=True, timeout=300
    )
    assert res.returncode == 0
    lines = res.stdout.splitlines()
    for tool in TOOLS:
        hits = [ln for ln in lines if re.match(rf"{tool}: (OK|MISSING)\b", ln)]
        assert len(hits) == 1, (tool, res.stdout)
    assert re.fullmatch(r"summary: \d+/9", lines[-1])
