"""One roles pass (Hubs build Phase 8; config ``roles``, off by default) and its dry run.

``run`` is what serve's import cycle and ``dragonos import`` call while ``roles.enabled``: the week's Opportunities
cards from ``roles.hubs_dir`` (``filing.plan_opportunities``), the expiry of posted proposals, the newest Monday card
from ``roles.monday_dir``, then the hit-rate record and the Monday answers (``record.write_all``). With roles off
nothing is read, filed or written, and live role cards stay as they are (an answer to one is refused until roles is
on again; the expiry then catches up).

``dry_run`` reads the same folders and opens no store: it prints the cards a first pass would file and the problem
lines, and writes nothing (``dragonos roles --dry-run``). Without a store it cannot see cards already filed, so the
one-card-per-week and never-re-posted checks against earlier cards are not applied there.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Collection

from dragonos.roles import contracts as c
from dragonos.roles import record
from dragonos.roles.filing import (RolesResult, describe, expire, failed, file_monday, file_opportunities,
                                   plan_opportunities, read_monday)
from dragonos.store.store import Store


def run(store: Store, roles, *, today: dt.date, hubs: Collection[str]) -> tuple[RolesResult, str, bool]:
    """(what the pass did, the record line, whether the record was written). Never raises on a file problem.
    ``hubs`` is config ``hubs.map``'s hubs: only their folders under ``roles.hubs_dir`` are read."""
    result = RolesResult()
    if roles.businesses is None:   # fail closed: business text rules are required while roles are on
        result.problems.append("roles.businesses is not set: nothing read (fix: copy the business text rules from "
                               "claude-home agents/check_outputs.py, or write {} for none)")
    else:
        c.configure(roles.businesses)
        steps = []
        if roles.hubs_dir is not None:
            steps.append(("opportunities", lambda: file_opportunities(
                store, plan_opportunities(store, Path(roles.hubs_dir), today, result, hubs=hubs,
                                          seen=record.posted_seen(roles.state_dir)), result)))
        steps.append(("expiry", lambda: expire(store, today, result)))
        if roles.monday_dir is not None:
            steps.append(("monday", lambda: _monday(store, roles, today, result)))
        for name, step in steps:   # one step's failure never stops the others or the record below
            try:
                step()
            except Exception as e:  # noqa: BLE001
                result.problems.append(f"{name}: {type(e).__name__} (the other steps and the record still ran)")
    ok, line = record.write_all(store, roles.state_dir, today)
    return result, line, ok


def _monday(store: Store, roles, today: dt.date, result: RolesResult) -> None:
    doc, problems, notes = read_monday(Path(roles.monday_dir), today, record.hit_rate(store, today))
    result.problems += problems
    result.notes += notes
    if doc is not None:
        try:
            file_monday(store, doc, result)
        except Exception as e:  # noqa: BLE001 - the record is still written
            result.problems.append(failed(f"Monday card {doc.get('week')}", e))


def dry_run(hubs_dir: Path | None, monday_dir: Path | None, today: dt.date, businesses: dict | None = None, *,
            hubs: Collection[str] = ()) -> dict:
    """``{today, opportunities: [card], dropped: {hub: [ids]}, monday: card | None, problems, notes}``; no store,
    no writes. ``businesses`` is config ``roles.businesses``."""
    result = RolesResult()
    c.configure(businesses or {})
    planned = plan_opportunities(None, Path(hubs_dir), today, result, hubs=hubs) if hubs_dir is not None else []
    monday = None
    if monday_dir is not None:
        monday, problems, notes = read_monday(Path(monday_dir), today, None)
        result.problems += problems
        result.notes += notes
    return {"today": today.isoformat(), "week": c.iso_week(today), "opportunities": [card for card, _ in planned],
            "dropped": {card["hub"]: card["dropped"] for card, _ in planned if card["dropped"]}, "monday": monday,
            "problems": result.problems,
            "notes": result.notes + ["dry run: no store read, so cards already filed are not checked"]}


def render(rep: dict) -> str:
    out = [f"roles dry run for {rep['today']} ({rep['week']}); nothing written"]
    for card in rep["opportunities"]:
        out += ["", *describe(card)]
    if rep["monday"] is not None:
        out += ["", *describe(rep["monday"])]
    out += ["", f"opportunities cards: {len(rep['opportunities'])}",
            f"monday cards: {0 if rep['monday'] is None else 1}"]
    out += [f"error: {p}" for p in rep["problems"]] + [f"note: {n}" for n in rep["notes"]]
    return "\n".join(out)
