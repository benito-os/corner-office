"""Hubs build Phase 8: the vendored role output contracts (claude-home agents/check_outputs.py) match their
snapshot, and the claude-home fixtures (copied, one model value replaced by a placeholder) pass them."""
from __future__ import annotations

import hashlib
from pathlib import Path

ROOT = Path(__file__).parents[2]


# -- the vendored contracts --------------------------------------------------------------------------------------
VENDORED = {   # sha256 of dragonos/roles/contracts.py as checked in: an edit fails here
    "contracts.py": "e0f7529a03de93e423a83dc72768946bd07c7ca370fc4b36271208e10f6d1b6d",
}


def test_vendored_contracts_match_the_snapshot():
    root = ROOT / "dragonos" / "roles"
    got = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in VENDORED}
    assert got == VENDORED


def test_the_claude_home_fixtures_pass_the_vendored_rules():
    from dragonos.roles import contracts as c

    from .test_roles_cards import BUSINESSES
    c.configure(BUSINESSES)
    folder = Path(__file__).parents[1] / "fixtures" / "roles"
    hit = c.load(folder / "hit-rate.json")
    for path in sorted(folder.rglob("*.json")):
        assert list(c.check(c.load(path), hit)) == [], path.name
    cards, probs = c.monday_cards(folder / "auditor", hit)
    assert len(cards) == 1 and list(probs) == []

