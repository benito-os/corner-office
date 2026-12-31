"""The owner's answers on the role cards (Hubs build Phase 8, spec §5.4, §5.5; config ``roles``, off by default).

``desk.answers.answer_item`` calls ``handle`` for an Opportunities or Monday card after its card-only confirm step (the
desk and the phone only; the TV is refused before). Each answer is one line of the card:

- Opportunities ``<n>-accept`` / ``<n>-decline``: the proposal's answer is recorded (``accepted`` / ``declined``,
  today) and its options leave the card. ``<n>-later``: it is set aside (its Later option goes; Accept and Decline
  stay) and, unanswered, it is recorded ``expired`` on its ``expires`` date. A proposal past ``expires`` is refused.
- Monday ``<n>-approve`` / ``<n>-decline``: the line's answer is recorded. Nothing else happens: no agent acts on it
  and rule changes stay with the owner.

The card stays waiting while any line is open (one ledger line ``<via>: <option>`` per answer, by the owner) and closes
``done`` with the last one. Then the hit-rate record and the Monday answers are rewritten (``record.write_all``; a
failed write is reported in the reply and heals at the next import). No adapter hook, no lane, no orchestrator note
and no push follow a role answer. With ``roles.enabled`` false every answer is refused (409, naming the fix).
"""
from __future__ import annotations

import datetime as dt
import re

from dragonos import clock
from dragonos.roles import CARD_SOURCES, MONDAY_SOURCE, OPPORTUNITIES_SOURCE
from dragonos.roles import contracts as c
from dragonos.roles import record
from dragonos.roles.filing import KEY, monday_options, opp_options
from dragonos.store.items import Item
from dragonos.store.store import Conflict, Store

OPP_RE = re.compile(r"([1-9][0-9]?)-(accept|decline|later)")
MONDAY_RE = re.compile(r"([1-9][0-9]{0,2})-(approve|decline)")
RECORDED = {"accept": "accepted", "decline": "declined", "approve": "approved"}


class RolesRefused(Exception):
    def __init__(self, status: int, body: dict):
        super().__init__(body)
        self.status = status
        self.body = body


def _refuse(status: int, error: str, fix: str = "") -> RolesRefused:
    return RolesRefused(status, {"error": error, **({"fix": fix} if fix else {})})


def today() -> dt.date:
    return dt.date.fromisoformat(clock.local_today())


def _stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _line(block: dict, source: str, option_id: str) -> tuple[dict, str]:
    """(the proposal or Monday line the option names, the verb); RolesRefused 400 when it names none."""
    m = (OPP_RE if source == OPPORTUNITIES_SOURCE else MONDAY_RE).fullmatch(option_id)
    if m is None:
        raise _refuse(400, "unknown option")
    n = int(m.group(1))
    if source == OPPORTUNITIES_SOURCE:
        found = next((p for p in block["card"]["proposals"] if p.get("rank") == n), None)
    else:
        lines = block["card"]["lines"]
        found = lines[n - 1] if n <= len(lines) else None
    if found is None:
        raise _refuse(400, "unknown option")
    return found, m.group(2)


def handle(store: Store, item: Item, option_id: str, via: str, *, roles, note: str,
           expect_updated: str | None, on: dt.date | None = None) -> tuple[Item, dict] | None:
    """(the item after the answer, ``{recorded, line, remaining, record}``) for a role card (a Monday card with no
    line closes on its Seen); None for any other item. Raises ``RolesRefused``."""
    if item.source not in CARD_SOURCES:
        return None
    block = item.extra.get(KEY) if isinstance(item.extra, dict) else None
    if not isinstance(block, dict) or not isinstance(block.get("card"), dict):
        raise _refuse(409, "role card not well formed", "the next import with roles on files the week's card again")
    if roles is None or not roles.enabled:
        raise _refuse(409, "roles are off", "set roles.enabled: true in the config")
    day = on or today()
    with store.write():   # read, check and write under one lock: a second answer waits and sees this one
        try:
            cur = store.get(item.id)
        except KeyError:
            raise _refuse(404, "not found") from None
        if cur.state != "needs-owner":
            raise RolesRefused(409, {"error": "not answerable", "state": cur.state})
        if expect_updated is not None and cur.updated != expect_updated:
            raise RolesRefused(409, {"error": "stale", "updated": cur.updated})
        blk = cur.extra.get(KEY) if isinstance(cur.extra, dict) else None
        if not isinstance(blk, dict) or not isinstance(blk.get("card"), dict) or cur.source != item.source:
            raise _refuse(409, "role card not well formed", "the next import with roles on files the week's card "
                                                            "again")
        if option_id not in {o.id for o in cur.options or []}:
            raise _refuse(400, "unknown option")
        if cur.source == MONDAY_SOURCE and not blk["card"].get("lines"):   # nothing to approve: Seen closes it
            cur = store.transition(cur.id, "done", by="owner", note=note, answer={"option_id": option_id, "text": ""},
                                   expect_state="needs-owner")
            return cur, {"recorded": "seen", "line": None, "remaining": 0, "record": "not changed"}
        line, verb = _line(blk, cur.source, option_id)
        if cur.source == OPPORTUNITIES_SOURCE and c._date(line.get("expires")) <= day:
            raise _refuse(409, "expired", f"the proposal expired on {line.get('expires')}; the next import records "
                                          "it expired and takes it off the card")
        if verb == "later":
            blk.setdefault("later", []).append(line["id"])
            recorded = "set aside"
        else:
            recorded = RECORDED[verb]
            blk.setdefault("answers", {})[line["id"]] = {"answer": recorded, "answered": day.isoformat(),
                                                        "at": _stamp(), "via": via}
        cur.options = opp_options(blk) if item.source == OPPORTUNITIES_SOURCE else monday_options(blk)
        store.save(cur)
        if cur.options:
            store.ledger(cur.id, by="owner", note=note)
        else:
            try:
                cur = store.transition(cur.id, "done", by="owner", note=note,
                                       answer={"option_id": option_id, "text": ""}, expect_state="needs-owner")
            except Conflict as e:
                raise RolesRefused(409, {"error": "not answerable", "state": e.actual}) from None
    ok, line_text = record.write_all(store, roles.state_dir, day)
    return cur, {"recorded": recorded, "line": line["id"], "remaining": len(cur.options),
                 "record": line_text if ok else f"failed: {line_text}"}
