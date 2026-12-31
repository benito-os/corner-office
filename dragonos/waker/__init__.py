"""The Dragon waker (v0.14.0): ``dragonos wake``, run by ``dragon-wake.timer`` every 5 minutes.

Off by default (config ``waker.enabled: false``): ``dragonos wake`` prints one line and exits 0. When on, a
pass with no model reads ``store.db`` read-only against a cursor (``precheck``); only when something changed
does it start one fresh, read-only ``claude -p`` triage (``triage``), bounded by caps kept in code. The
triage's cards land in the store (source ``dragon-waker``, ids ``DW-<n>``), its line in the ledger clone
(``ledger``), and an optional work run (``work``, off by default) opens a PR on ``dragon/<item-id>``.
"""
from __future__ import annotations

SOURCE = "dragon-waker"
BY = f"adapter:{SOURCE}"
PREFIX = "DW"
TV_LABEL = "DRAGON"
FLAG_NAME = "wake.flag"
