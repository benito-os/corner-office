"""Notices (v0.14.5): only decisions are counted and pushed.

A notice is a needs-owner flag the owner can only acknowledge: one option, and that option recommended (a
"Seen"/"OK"). It is listed but never counted in the "need you" number and never pushes. Everything else that needs
the owner is a decision. The phone page applies the same rule (dragonos/desk/web); keep the two in step.

Not notices: a ``major`` item, a card-only item (``cards.card_only``: it needs the confirm step) and the Morning
brief card (source ``brief``).

v0.15.0 (actionable alerts): an alert whose options are only its alert pair (Investigate, Ignore; ``dragonos.alerts``)
is still a notice, so a non-major alert stays in the notices fold. An alert carrying a finding (Apply fix, Hand to
laptop) is a decision.
"""
from __future__ import annotations

from dragonos.alerts import ACK_IDS, IGNORE, INVESTIGATE, is_alert
from dragonos.cards import TEXT_OPTION, card_only
from dragonos.store.items import Item

ALERT_PAIR = frozenset({INVESTIGATE, IGNORE}) | ACK_IDS

BRIEF_SOURCE = "brief"   # dragonos.brief.CARD_SOURCE (not imported: brief imports this module)


def is_notice(item: Item) -> bool:
    """True when ``item`` is a needs-owner flag with exactly one option, recommended (or an alert with only its
    alert pair), not major, not card-only and not the Morning brief card."""
    if item.kind != "flag" or item.state != "needs-owner":
        return False
    options = item.options or []
    ack = len(options) == 1 and getattr(options[0], "recommended", False) and options[0].id != TEXT_OPTION
    pair = (bool(options) and is_alert(item) and all(o.id in ALERT_PAIR for o in options)
            and any(getattr(o, "recommended", False) for o in options))
    if not (ack or pair):
        return False
    if item.major is True or item.source == BRIEF_SOURCE:
        return False
    return not card_only(item)


def decisions(items: list[Item]) -> list[Item]:
    """``items`` without the notices (order kept)."""
    return [i for i in items if not is_notice(i)]
