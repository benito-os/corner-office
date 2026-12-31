"""Hubs build Phase 8 (spec §5.4, §5.5, §15): the role agents' cards in DragonOS (config ``roles``, off by default).

Constants only, so ``maillinks``, ``push`` and the store can name the sources without importing the importer.
``contracts`` is the vendored output-contract checker; ``cards`` reads the saved role replies and the auditor's
Monday cards and files them; ``record`` writes the hit-rate record; ``answers`` takes the owner's per-line answers.
"""
from __future__ import annotations

OPPORTUNITIES_SOURCE = "roles-opportunities"   # one Opportunities card per hub per ISO week
MONDAY_SOURCE = "roles-monday"                 # one Monday card per ISO week (the auditor's)
NOTICE_SOURCE = "roles-notice"                 # a role at 10 declines in a row (a notice: Seen only)
CARD_SOURCES = frozenset({OPPORTUNITIES_SOURCE, MONDAY_SOURCE})
# Role text is untrusted (the agents read ledgers, mail pointers and PR text): shown to the owner as plain text, never
# handed to an agent, never on the TV or the Morning brief, never pushed (``maillinks.UNTRUSTED_SOURCES``).
ROLE_SOURCES = frozenset({OPPORTUNITIES_SOURCE, MONDAY_SOURCE, NOTICE_SOURCE})
BY = "adapter:roles"
