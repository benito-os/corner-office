"""The hit-rate record and the Monday answers (Hubs build Phase 8, spec §5.4; config ``roles``, off by default).

``hit-rate.json`` (``hubs.hit-rate/1``, the claude-home agents README; DragonOS writes it, the auditor reads it) is
rebuilt from the store on each answer and each import pass, merged with the file already there (never shrinking: role
items are row-only, so a store rebuilt from its files has none), so a failed write heals at the next one: per role, every
posted proposal the owner accepted or declined, every one that expired (on its ``expires`` date) and every one the
cap of 3 left off a card (``dropped-by-cap``, on the card's date), oldest first. The record passes the vendored
``hubs.hit-rate/1`` rules before it is written. ``monday-answers.json`` (``dragonos.monday-answers/1``, proposed) holds
the owner's approve and decline per Monday line, for the auditor's next run. Nothing else reads either answer: no
agent acts on them.

When a role reaches 10 declines in a row (``contracts.tally``: expiries and cap drops neither count nor break the
streak; an acceptance ends it), one notice per streak says so (``ROLE-STREAK-<role>-<id of the 10th decline>``, Seen
only, never pushed). DragonOS proposes nothing: the auditor's Monday card carries the role-brief line.

Both files are written atomically, mode 0644 (the auditor's account reads them), into ``roles.state_dir``, which must
exist (never made here; an owner step like the hub inbox).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path

from dragonos.roles import BY, MONDAY_SOURCE, NOTICE_SOURCE, OPPORTUNITIES_SOURCE
from dragonos.roles import contracts as c
from dragonos.roles.filing import KEY, _load, idea_key
from dragonos.store.items import Item, Option
from dragonos.store.store import Store

HIT_RATE_FILE = "hit-rate.json"
POSTED_FILE = "posted.json"            # the no-repost memory, outside the store (role items are row-only)
POSTED_SCHEMA = "dragonos.roles-posted/1"
MONDAY_FILE = "monday-answers.json"
MONDAY_SCHEMA = "dragonos.monday-answers/1"
STREAK_PREFIX = "ROLE-STREAK"
SEEN = Option("seen", "Seen", recommended=True)


def _blocks(store: Store, source: str):
    for it in store.list_items(source=source):
        block = it.extra.get(KEY) if isinstance(it.extra, dict) else None
        if isinstance(block, dict) and isinstance(block.get("card"), dict):
            yield it, block


def hit_rate(store: Store, today: dt.date) -> dict:
    """The ``hubs.hit-rate/1`` record from the store's Opportunities cards."""
    rows: dict[str, list[tuple]] = {role: [] for role in c.PROPOSING_ROLES}
    for _it, block in _blocks(store, OPPORTUNITIES_SOURCE):
        card = block["card"]
        answers = block.get("answers") or {}
        for p in card.get("proposals") or []:
            a = answers.get(p.get("id"))
            if isinstance(a, dict) and a.get("answer") in ("accepted", "declined", "expired"):
                rows[p["role"]].append((a["answered"], a.get("at", ""), p["id"],
                                        {"id": p["id"], "hub": card["hub"], "answer": a["answer"],
                                         "answered": a["answered"]}))
        for d in card.get("dropped_full") or []:
            rows[d["role"]].append((card["filed"], "", d["id"], {"id": d["id"], "hub": card["hub"],
                                                                 "answer": "dropped-by-cap",
                                                                 "answered": card["filed"]}))
    return {"schema": c.HIT_RATE, "as_of": today.isoformat(),
            "roles": {role: {"history": [r[3] for r in sorted(rows[role], key=lambda r: r[:3])]}
                      for role in c.PROPOSING_ROLES}}


RECORD_MAX = 64 << 20   # bytes of DragonOS's own record files (a role reply's cap is filing.FILE_MAX)
SCHEMAS = {HIT_RATE_FILE: c.HIT_RATE, POSTED_FILE: POSTED_SCHEMA, MONDAY_FILE: MONDAY_SCHEMA}


class RecordUnreadable(Exception):
    """A record file exists but cannot be read as its own kind: it is never overwritten."""

    def __init__(self, name: str, why: str):
        super().__init__(f"{name}: {why}")
        self.name = name
        self.why = why


def _existing(state_dir: Path, name: str) -> dict | None:
    """The record already in ``state_dir/name`` (read without following a link, up to ``RECORD_MAX``), or None when
    there is none. ``RecordUnreadable`` when it exists but is not readable JSON of its own schema (and, for the
    hit rate, its contract): DragonOS never writes over it."""
    path = Path(state_dir) / name
    if not path.exists() and not path.is_symlink():
        return None
    doc, why = _load(path, cap=RECORD_MAX)
    if doc is None:
        raise RecordUnreadable(name, why)
    if doc.get("schema") != SCHEMAS.get(name):
        raise RecordUnreadable(name, f"its schema is not {SCHEMAS.get(name)}")
    if name == HIT_RATE_FILE and c.check(doc):
        raise RecordUnreadable(name, "it fails the hit-rate contract")
    return doc


def merged_hit_rate(store: Store, state_dir: Path, today: dt.date) -> dict:
    """``hit_rate`` from the store merged with the ``hit-rate.json`` already written: an entry is never lost (a
    store rebuilt from its files has no role items: they are row-only), the store's answer wins for an id in both."""
    new = hit_rate(store, today)
    old = _existing(state_dir, HIT_RATE_FILE)
    if old is None:
        return new
    for role in c.PROPOSING_ROLES:
        mine = {h["id"]: h for h in new["roles"][role]["history"]}
        kept = [h for h in ((old.get("roles") or {}).get(role) or {}).get("history", []) if h["id"] not in mine]
        order = {h["id"]: i for i, h in enumerate(new["roles"][role]["history"])}
        both = kept + new["roles"][role]["history"]
        new["roles"][role]["history"] = sorted(both, key=lambda h: (h["answered"], order.get(h["id"], -1), h["id"]))
    return new


def posted(store: Store, state_dir: Path) -> dict:
    """``dragonos.roles-posted/1``: per hub, every proposal id and idea ever posted or dropped (the store's cards
    plus ``posted.json``; it never shrinks)."""
    hubs: dict[str, dict[str, set]] = {}

    def add(hub, pid=None, idea=None):
        h = hubs.setdefault(hub, {"ids": set(), "ideas": set()})
        if isinstance(pid, str):
            h["ids"].add(pid)
        if idea is not None:
            h["ideas"].add(tuple(str(x) for x in idea[2:]))
    old = _existing(state_dir, POSTED_FILE)
    if old is not None and isinstance(old.get("hubs"), dict):
        for hub, rec in old["hubs"].items():
            if isinstance(rec, dict):
                for pid in rec.get("ids") or []:
                    add(hub, pid)
                for idea in rec.get("ideas") or []:
                    if isinstance(idea, list) and len(idea) == 3:
                        add(hub, idea=("idea", hub, *idea))
    for _it, block in _blocks(store, OPPORTUNITIES_SOURCE):
        card = block["card"]
        for p in card.get("proposals") or []:
            add(card["hub"], p.get("id"), idea_key(card["hub"], p))
        for pid in card.get("dropped") or []:
            add(card["hub"], pid)
        for p in card.get("dropped_full") or []:
            add(card["hub"], p.get("id"), idea_key(card["hub"], p))
    return {"schema": POSTED_SCHEMA,
            "hubs": {hub: {"ids": sorted(h["ids"]), "ideas": sorted(list(i) for i in h["ideas"])}
                     for hub, h in sorted(hubs.items())}}


def posted_seen(state_dir: Path) -> set:
    """``posted.json`` as ``filing.seen_keys`` keys (the store's own cards add theirs in ``plan_opportunities``)."""
    seen: set = set()
    old = _existing(state_dir, POSTED_FILE)   # RecordUnreadable: nothing is planned (never a re-post)
    if old is None or not isinstance(old.get("hubs"), dict):
        return seen
    for hub, rec in old["hubs"].items():
        if not isinstance(rec, dict):
            continue
        seen |= {("id", hub, pid) for pid in rec.get("ids") or [] if isinstance(pid, str)}
        seen |= {("idea", hub, *idea) for idea in rec.get("ideas") or [] if isinstance(idea, list) and len(idea) == 3}
    return seen


def monday_answers(store: Store, today: dt.date) -> dict:
    weeks = {}
    for _it, block in _blocks(store, MONDAY_SOURCE):
        card = block["card"]
        weeks[card["week"]] = {"filed": card["filed"], "run": card["run"],
                               "answers": {k: {"answer": v["answer"], "answered": v["answered"]}
                                           for k, v in sorted((block.get("answers") or {}).items())}}
    return {"schema": MONDAY_SCHEMA, "as_of": today.isoformat(), "weeks": dict(sorted(weeks.items()))}


def folder_problem(state_dir: Path) -> str | None:
    d = Path(state_dir)
    if d.is_symlink() or not d.is_dir():
        return f"{d.as_posix()} is not a folder (fix: create it for DragonOS's uid, mode 0755, or set roles.state_dir)"
    return None


def write_json(path: Path, data: dict) -> None:
    """Atomic: a new temp file in the same folder (exclusive, never through a symlink), mode 0644, then
    ``os.replace``."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def streak_notices(store: Store, record: dict) -> int:
    """File the notice of each role at 10 or more declines in a row, once per streak; the number filed."""
    n = 0
    for role, rec in record["roles"].items():
        hist = rec["history"]
        t = c.tally(hist)
        if t["decline_streak"] < c.PAUSE_STREAK:
            continue
        declines = []
        for h in reversed(hist):
            if h["answer"] == "accepted":
                break
            if h["answer"] == "declined":
                declines.append(h)
        tenth = list(reversed(declines))[c.PAUSE_STREAK - 1]
        item_id = f"{STREAK_PREFIX}-{role}-{tenth['id']}"
        with store.write():
            try:
                store.get(item_id)
                continue
            except KeyError:
                pass
            store.save(Item(id=item_id, kind="flag", state="needs-owner", source=NOTICE_SOURCE, options=[SEEN],
                            title=f"{role}: {c.PAUSE_STREAK} declines in a row",
                            body=(f"The owner declined {t['decline_streak']} {role} proposals in a row. The auditor's "
                                  "next Monday card should carry a role-brief line: change the role's brief or pause "
                                  "it. DragonOS changes nothing."),
                            extra={"roles_streak": {"role": role, "streak": t["decline_streak"],
                                                    "tenth": tenth["id"]}}))
            store.ledger(item_id, by=BY, note=f"{role} at {t['decline_streak']} declines in a row")
        n += 1
    return n


def write_all(store: Store, state_dir: Path, today: dt.date) -> tuple[bool, str]:
    """Rebuild the record, file the streak notices, write both files; (written, one line of what happened). Never
    raises on a file problem."""
    try:
        problem = folder_problem(state_dir)
        record = hit_rate(store, today) if problem else merged_hit_rate(store, state_dir, today)
        probs = c.check(record)
        if probs:
            return False, f"hit-rate not written: it fails its own contract ({len(probs)} problems)"
        notices = streak_notices(store, record)
        if problem:
            return False, f"hit-rate not written: {problem}"
        # every file read (and refused when unreadable) before any is written: all three or none
        done = posted(store, state_dir)
        mon = monday_answers(store, today)
        old = _existing(state_dir, MONDAY_FILE)
        if old is not None and isinstance(old.get("weeks"), dict):
            mon["weeks"] = dict(sorted({**old["weeks"], **mon["weeks"]}.items()))   # never shrinks either
        write_json(Path(state_dir) / HIT_RATE_FILE, record)
        write_json(Path(state_dir) / POSTED_FILE, done)
        write_json(Path(state_dir) / MONDAY_FILE, mon)
    except RecordUnreadable as e:
        record_notice(store, e.name, today)
        return False, (f"hit-rate not written: {Path(state_dir).as_posix()}/{e.name} cannot be read ({e.why}); "
                       "nothing was overwritten (fix: repair or move the file aside)")
    except OSError as e:
        return False, f"hit-rate not written: {e.strerror or e}"
    tallies = {role: c.tally(rec["history"]) for role, rec in record["roles"].items()}
    parts = [f"{role} {t['accepted']}/{t['declined']}/{t['expired']}/{t['dropped-by-cap']} streak {t['decline_streak']}"
             for role, t in tallies.items()]
    return True, "hit-rate written (accepted/declined/expired/dropped): " + "; ".join(parts) + \
        (f"; {notices} streak notice{'' if notices == 1 else 's'} filed" if notices else "")


# -- Hubs build Phase 8: the agents/ notices a host's fixed lines turn into (desk.host_routes) ------------------------
AGENTS_NOTICES = {   # the host's fixed line -> (id word, title, body); nothing of the host's own text is filed
    "undone": ("a change to the agent definitions was undone",
               "A session or tool changed the Claude home's agents/ folder on {host}. DragonOS put it back to the "
               "Claude home repo's version (a copy is in the clone's .git/dragonos-guarded). Agent definitions "
               "change only through the repo."),
    "branch": ("the Claude home clone left its synced branch",
               "On {host}, the Claude home clone was on another branch than the one it syncs. DragonOS committed and "
               "pushed nothing and put agents/ back to the synced branch's version (a copy is in the clone's "
               ".git/dragonos-guarded). Switch the clone back to its branch to sync again."),
    "relinked": ("the agents link was replaced by a folder",
                 "On {host}, ~/.claude/agents was a real folder instead of the link to the Claude home. DragonOS "
                 "moved it aside (agents.pre-dragonos) and linked it again."),
}
HOST_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")


def agents_notice(store: Store, kind: str, host: str, day: dt.date) -> bool:
    """File the ``kind`` notice for ``host`` once per local day (``AGENTS-<kind>-<host>-<YYYYMMDD>``, Seen only,
    never pushed); True when filed."""
    if kind not in AGENTS_NOTICES or not isinstance(host, str) or not HOST_RE.fullmatch(host):
        return False
    title, body = AGENTS_NOTICES[kind]
    item_id = f"AGENTS-{kind}-{host}-{day.strftime('%Y%m%d')}"
    with store.write():
        try:
            store.get(item_id)
            return False
        except KeyError:
            pass
        store.save(Item(id=item_id, kind="flag", state="needs-owner", source=NOTICE_SOURCE, options=[SEEN],
                        title=f"{host}: {title}", body=body.format(host=host),
                        extra={"agents_notice": {"kind": kind, "host": host}}))
    return True


def record_notice(store: Store, name: str, day: dt.date) -> bool:
    """One notice per record file and day: it exists but cannot be read, so nothing was written over it."""
    if name not in SCHEMAS:
        return False
    item_id = f"ROLE-RECORD-{name.split('.')[0]}-{day.strftime('%Y%m%d')}"
    with store.write():
        try:
            store.get(item_id)
            return False
        except KeyError:
            pass
        store.save(Item(id=item_id, kind="flag", state="needs-owner", source=NOTICE_SOURCE, options=[SEEN],
                        title=f"the roles record {name} cannot be read",
                        body=(f"DragonOS did not write over {name} in roles.state_dir. Repair the file or move it "
                              "aside; the next import writes it again."),
                        extra={"record_notice": {"file": name}}))
    return True
