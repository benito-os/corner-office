"""Shared test surfaces (v0.12.0 D10, spec G2): ``OWNER`` is the owner block of ``fixtures/example_surface.yml``,
the surface that reproduces the owner's behaviour before the words moved to config."""
from __future__ import annotations

from pathlib import Path

from dragonos.config import load

OWNER_FIXTURE = Path(__file__).parent / "fixtures" / "example_surface.yml"
OWNER = load(OWNER_FIXTURE).surface
