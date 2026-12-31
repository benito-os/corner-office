"""No HTML string APIs in the page's scripts: store text is never parsed as HTML (Plan 5c global constraint)."""
from __future__ import annotations

from pathlib import Path

WEB = Path(__file__).parents[2] / "dragonos" / "desk" / "web"
BANNED = ("innerHTML", "outerHTML", "insertAdjacentHTML")


def test_no_innerhtml_in_web_js():
    scripts = sorted(WEB.glob("*.js"))
    assert {p.name for p in scripts} >= {"boot.js", "client.js", "desk.js", "tv.js", "card.js", "brief.js"}
    hits = [(p.name, n, word) for p in scripts
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
            for word in BANNED if word in line]
    assert hits == []
