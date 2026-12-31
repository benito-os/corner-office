"""The alert investigator (v0.15.0): ``dragonos investigate``, started by ``dragon-investigate.path`` when serve
touches the flag (an owner's Investigate answer) and by ``dragon-investigate.timer`` every 5 minutes.

Off by default (config ``investigate.enabled: false``): one line, exit 0. When on, each queued alert (``extra.
investigation.state == "queued"``) gets one bounded Claude run on the box (model ``investigate.model``, a wall-clock
and a turn cap, a daily cap of its own) whose only tools are the read-only Python tools in ``tools``. Its answer is
checked (``finding.parse``) and written back to the card as plain words, with new options; a failure says so on the
card and keeps Investigate and Ignore.
"""
from __future__ import annotations

SOURCE = "dragon-investigate"
BY = f"adapter:{SOURCE}"
FLAG_NAME = "investigate.flag"
LOG_NAME = "investigations.jsonl"
SERVER = "diag"
