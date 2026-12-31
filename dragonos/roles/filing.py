"""The Opportunities and Monday cards (Hubs build Phase 8, spec §5.4, §5.5; config ``roles``, off by default).

**Opportunities** (one per hub per ISO week, id ``OPP-<hub>-<week>``). Each pass reads the hubs' saved replies,
``<roles.hubs_dir>/<hub>/roles/<growth-officer|cto>/<filed>-r<run>.json`` (the claude-home agents README, Paths), filed
in the last 14 days and not after today. Each file must pass the vendored ``hubs.role-proposals/1`` rules
(``contracts.check``) and agree with its folder and name (hub, role, filed, run); one that does not is skipped with an
error line that never echoes its text. A proposal is a candidate while it has not expired (``expires`` after today) and
was never posted or dropped before (by id, or by role, title and trigger ref: ``contracts.check_no_repost``). When the
hub has no card for this week and has candidates, they are ranked (each role's rank, then growth officer before CTO,
then the oldest reply), the first 3 are posted and the rest are ``dropped`` (``dropped-by-cap`` in the hit-rate
record). The card itself must pass ``hubs.opportunities-card/1`` and the no-repost check before it is filed. A candidate
that arrives after this week's card waits for next week's, while it lasts.

**Monday** (one per ISO week, id ``MON-<week>``). Each pass reads ``<roles.monday_dir>/<filed>-r<run>.json`` (the
auditor's saved replies; ``monday-<filed>-r<run>.json``, the claude-home fixture's name, too); each must pass
``hubs.monday-card/1`` (checked on its own: the hit-rate record moves after the auditor ran, so a difference is
reported, never a skip), with whole-number ``hit_rate`` counts and ``inputs_missing`` a list of text. Per week the latest ``(filed, run)`` is the card; only the
newest week up to today is filed. A later run the same week replaces the lines while none is answered; a newer week's
card closes an older live one.

Both cards: class ``config`` (gated: card-only, the confirm step, never voice), no option recommended, never pushed,
no project. Per line the options are ``<n>-accept``, ``<n>-decline``, ``<n>-later`` (Opportunities) or
``<n>-approve``, ``<n>-decline`` (Monday); ``dragonos.roles.answers`` takes them. Role text is shown as plain text:
control, format (bidi, zero-width) and separator characters are removed and nothing is parsed from it.

Proposals past ``expires`` on a live card are recorded ``expired`` (on their ``expires`` date) and leave the card; a
card with no line left closes. Every number here is the contract's and proposed (3, 14 days, weekly).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Collection

from dragonos.roles import BY, MONDAY_SOURCE, OPPORTUNITIES_SOURCE
from dragonos.roles import contracts as c
from dragonos.store.items import Item, Option
from dragonos.store.store import Conflict, Store

KLASS = "config"                     # gated: card-only, always held (dragonos.cards.card_only)
OPP_KIND = "proposal"
MONDAY_KIND = "approval"
OPP_PREFIX = "OPP"
MONDAY_PREFIX = "MON"
LIVE = ("open", "needs-owner", "in-progress", "blocked")
ROLE_ORDER = {"growth-officer": 0, "cto": 1}
FILE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})-r([1-9][0-9]{0,3})\.json")
MONDAY_FILE_RE = re.compile(r"(?:monday-)?(\d{4}-\d{2}-\d{2})-r([1-9][0-9]{0,3})\.json")   # claude-home's fixture name
FILE_MAX = 256 * 1024                # bytes; a bigger reply is skipped
FILES_MAX = 50                       # files read per pass in each folder (a hub's role folder, Monday): newest
DEPTH_MAX = 64                       # array/object nesting levels; a deeper file is skipped before decoding
_STRING_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"', re.S)
_BRACKET_RE = re.compile(r"[\[\]{}]")
KEY = "roles"                        # extra: {card, week, answers, later, dropped, ...}
SEEN = Option("seen", "Seen", recommended=True)
WHY_OPP = "Accept, decline or set aside each proposal. None is recommended; nothing is pushed."
WHY_MONDAY = "Approve or decline each line. Answers are recorded only: no agent acts on them."
TEXT_MAX = 400
OPP_VERBS = ("accept", "decline", "later")
MONDAY_VERBS = ("approve", "decline")
VERB_LABELS = {"accept": "Accept", "decline": "Decline", "later": "Later", "approve": "Approve"}


@dataclass
class RolesResult:
    new: int = 0
    updated: int = 0
    closed: int = 0
    expired: int = 0
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    planned: list[dict] = field(default_factory=list)    # the cards a pass would file (the dry run prints them)


# -- plain text ----------------------------------------------------------------------------------------------------
def plain(text: object, limit: int = TEXT_MAX) -> str:
    """Untrusted role text as one plain line: control, format (bidi, zero-width), private-use, surrogate and line or
    paragraph separator characters dropped, whitespace collapsed, cut at ``limit`` with an ellipsis."""
    if not isinstance(text, str):
        return ""
    kept = "".join(" " if ch.isspace() else ch for ch in text
                   if ch.isspace() or unicodedata.category(ch) not in ("Cc", "Cf", "Co", "Cs", "Zl", "Zp"))
    out = " ".join(kept.split())
    return out if len(out) <= limit else out[:limit - 1].rstrip() + "…"


def inside(path: Path, root: Path) -> bool:
    """A regular file, no symlink, that resolved still lies inside ``root``."""
    try:
        return (not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(root.resolve()))
    except OSError:
        return False


def _read_capped(path: Path, cap: int = FILE_MAX) -> bytes | None:
    """At most ``cap`` + 1 bytes of ``path``, opened without following a symlink and without blocking (a FIFO
    never hangs the import); None when it is not a regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, left = [], cap + 1
        while left > 0:
            chunk = os.read(fd, left)
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _too_deep(text: str, limit: int = DEPTH_MAX) -> bool:
    """Whether the JSON ``text`` nests arrays or objects more than ``limit`` levels (strings ignored). Checked before
    decoding so the outcome never rests on the interpreter: Python 3.13's decoder raised RecursionError at a few
    thousand levels, 3.14's decodes tens of thousands and then our own checks recurse on the result."""
    depth = 0
    for ch in _BRACKET_RE.findall(_STRING_RE.sub("", text)):
        if ch in "[{":
            depth += 1
            if depth > limit:
                return True
        else:
            depth -= 1
    return False


def _load(path: Path, cap: int = FILE_MAX) -> tuple[dict | None, str]:
    """``cap``: a role reply's ``FILE_MAX``; DragonOS's own record files pass a larger one (``record.RECORD_MAX``)."""
    try:
        data = _read_capped(path, cap)
    except OSError:
        return None, "not readable (or a symlink)"
    if data is None:
        return None, "not a regular file"
    if len(data) > cap:
        return None, f"over {cap // 1024} KB"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "not readable JSON (or a repeated key)"
    if _too_deep(text):
        return None, f"nested too deeply (over {DEPTH_MAX} levels)"
    try:
        doc = json.loads(text, object_pairs_hook=c._no_dupes)
    except ValueError:
        return None, "not readable JSON (or a repeated key)"
    return (doc, "") if isinstance(doc, dict) else (None, "not a JSON object")


def _skip(rel: str, why: str, n: int = 0) -> str:
    if n:
        why = f"fails {why} ({n} problem{'' if n == 1 else 's'}; run agents/check_outputs.py in claude-home)"
    return f"{rel}: skipped, {why}"


# -- role replies --------------------------------------------------------------------------------------------------
def _reply(path: Path, root: Path, rel: str, hub: str, role: str, m: re.Match) -> tuple[dict | None, str]:
    """(the valid reply in ``path`` or None, why it was skipped)."""
    if not inside(path, root):
        return None, _skip(rel, "a symlink or outside roles.hubs_dir")
    doc, why = _load(path)
    if doc is None:
        return None, _skip(rel, why)
    if doc.get("schema") != c.ROLE_PROPOSALS:
        return None, _skip(rel, f"not {c.ROLE_PROPOSALS}")
    business = c.business_of(hub, doc.get("business"))
    if business is not None and business not in c.BUSINESS_WORDS:
        return None, _skip(rel, "its business has no text rules (fix: add them to roles.businesses)")
    probs = c.check(doc)
    if probs:
        return None, _skip(rel, "the role-proposals contract", len(probs))
    if (doc["role"], doc["hub"], doc["filed"], doc["run"]) != (role, hub, m.group(1), int(m.group(2))):
        return None, _skip(rel, "its role, hub, filed or run differ from its folder and name")
    return doc, ""


def read_replies(hubs_dir: Path, today: dt.date, hubs: Collection[str]) -> tuple[dict[str, list[tuple[str, dict]]],
                                                                               list[str]]:
    """``{hub: [(relpath, reply)]}`` of the valid replies filed from ``today`` - 14 days to ``today`` in the folders
    of ``hubs`` (config ``hubs.map``; any other folder is skipped and counted, its name never echoed), at most
    ``FILES_MAX`` files a pass in each role folder (newest first), and the problem lines (never the replies' text). One file that
    cannot be read or checked, whatever the error, is one line naming its path; the rest go on."""
    out: dict[str, list[tuple[str, dict]]] = {}
    problems: list[str] = []
    root = Path(hubs_dir)
    if not root.is_dir():
        return out, [f"{root.as_posix()}: not a folder (fix: roles.hubs_dir, the hubs' saved replies)"]
    oldest = today - dt.timedelta(days=c.EXPIRY_DAYS)
    try:
        hub_dirs = sorted(root.iterdir())
    except OSError as e:
        return out, [f"{root.as_posix()}: not readable ({e.strerror or e}; fix: make it group-readable for DragonOS)"]
    allowed = set(hubs)
    unknown = 0
    found: list[tuple[str, str, str, Path, re.Match]] = []
    for hub_dir in hub_dirs:
        if hub_dir.name not in allowed:
            unknown += 1
            continue
        if hub_dir.is_symlink() or not hub_dir.is_dir():
            problems.append(f"{hub_dir.name}: skipped, a symlink or not a folder (fix: a real folder)")
            continue
        if (hub_dir / "roles").is_symlink():
            problems.append(f"{hub_dir.name}/roles: skipped, a symlink (fix: a real folder)")
            continue
        for role in c.PROPOSING_ROLES:
            folder = hub_dir / "roles" / role
            if folder.is_symlink():
                problems.append(f"{hub_dir.name}/roles/{role}: skipped, a symlink (fix: a real folder)")
                continue
            if not folder.is_dir():
                continue
            try:
                paths = sorted(folder.glob("*.json"))
            except OSError as e:
                problems.append(f"{folder.relative_to(root).as_posix()}: not readable ({e.strerror or e})")
                continue
            here = []
            for path in paths:
                m = FILE_RE.fullmatch(path.name)
                filed = c._date(m.group(1)) if m else None
                if filed is None or filed < oldest:
                    continue
                rel = path.relative_to(root).as_posix()
                if filed > today:
                    problems.append(_skip(rel, f"dated after today ({today})"))
                    continue
                here.append((m.group(1), int(m.group(2)), rel, hub_dir.name, role, path, m))
            here.sort(key=lambda f: (f[0], f[1]), reverse=True)   # newest first: the cap keeps those
            if len(here) > FILES_MAX:
                n = len(here) - FILES_MAX
                problems.append(f"{hub_dir.name}/roles/{role}: {n} older file{'' if n == 1 else 's'} not read this "
                                f"pass (at most {FILES_MAX} a folder)")
            found += [(f[2], f[3], f[4], f[5], f[6]) for f in here[:FILES_MAX]]
    if unknown:
        problems.append(f"{unknown} folder{'' if unknown == 1 else 's'} in roles.hubs_dir not in hubs.map: skipped "
                        "(fix: add the hub to hubs.map, or remove the folder)")
    for rel, hub, role, path, m in sorted(found, key=lambda f: f[0]):
        try:
            doc, why = _reply(path, root, rel, hub, role, m)
        except Exception as e:  # noqa: BLE001 - RecursionError and the like: one file never stops the step
            doc, why = None, _skip(rel, f"not checkable ({type(e).__name__})")
        if doc is None:
            problems.append(why)
        else:
            out.setdefault(hub, []).append((rel, doc))
    return out, problems


def idea_key(hub: str, p: dict) -> tuple:
    """``contracts.check_no_repost``'s second key: the same idea under a new id is a re-post too."""
    trig = p.get("trigger") if isinstance(p.get("trigger"), dict) else {}
    return ("idea", hub, c._key(p.get("role")), str(p.get("title", "")).strip().lower(), c._key(trig.get("ref")))


def opp_items(store: Store | None) -> list[Item]:
    return [] if store is None else store.list_items(source=OPPORTUNITIES_SOURCE)


def filed_cards(items: list[Item]) -> list[dict]:
    """The Opportunities cards already filed (as their contract objects), for the no-repost check."""
    out = []
    for it in items:
        block = it.extra.get(KEY) if isinstance(it.extra, dict) else None
        card = block.get("card") if isinstance(block, dict) else None
        if isinstance(card, dict):
            out.append(card)
    return out


def seen_keys(cards: list[dict]) -> set:
    """Every id and idea ever posted or dropped, per hub."""
    seen: set = set()
    for card in cards:
        hub = card.get("hub")
        for p in card.get("proposals") or []:
            if isinstance(p, dict):
                seen.add(("id", hub, p.get("id")))
                seen.add(idea_key(hub, p))
        for pid in card.get("dropped") or []:
            seen.add(("id", hub, pid))
        for p in card.get("dropped_full") or []:
            if isinstance(p, dict):
                seen.add(idea_key(hub, p))
    return seen


def build_card(hub: str, replies: list[tuple[str, dict]], today: dt.date, seen: set) -> tuple[dict | None, list]:
    """(the week's card or None, the dropped proposals) from ``replies`` (``read_replies``). The card is the
    ``hubs.opportunities-card/1`` object; ``dropped_full`` (outside the contract, never posted) keeps what the
    no-repost check and the hit-rate record need of each dropped proposal."""
    cands = []
    business = None
    for rel, doc in replies:
        business = business or doc.get("business")
        for p in doc.get("proposals") or []:
            entry = {"role": doc["role"], **{k: v for k, v in p.items() if k != "draft_ids"}}
            if c._date(p["expires"]) <= today:
                continue   # expired before it was ever posted: never posted, never recorded
            if ("id", hub, p["id"]) in seen or idea_key(hub, entry) in seen:
                continue
            cands.append(((p["rank"], ROLE_ORDER[doc["role"]], doc["filed"], doc["run"]), rel, entry))
    cands.sort(key=lambda x: x[0])
    ideas: set = set()
    unique = []
    for cand in cands:   # one idea once per card (the best-ranked copy): one idea is one answer, one decline
        key = idea_key(hub, cand[2])
        if key not in ideas:
            ideas.add(key)
            unique.append(cand)
    cands = unique
    if not cands:
        return None, []
    posted = [dict(e, rank=i + 1) for i, (_k, _r, e) in enumerate(cands[:c.MAX_PROPOSALS])]
    dropped = [e for _k, _r, e in cands[c.MAX_PROPOSALS:]]
    sources = sorted({r for _k, r, _e in cands})
    card = {"schema": c.OPPORTUNITIES, "hub": hub, "business": business, "week": c.iso_week(today),
            "filed": today.isoformat(), "push": False, "sources": sources, "proposals": posted,
            "dropped": [e["id"] for e in dropped]}
    return card, dropped


def opp_id(hub: str, week: str) -> str:
    return f"{OPP_PREFIX}-{hub}-{week}"


def monday_id(week: str) -> str:
    return f"{MONDAY_PREFIX}-{week}"


def opp_options(block: dict) -> list[Option]:
    """The options a card shows now: every verb of each unanswered proposal, without Later once it was set aside."""
    done, later = set(block.get("answers") or {}), set(block.get("later") or [])
    return [Option(f"{p['rank']}-{v}", f"{VERB_LABELS[v]} {p['rank']}") for p in block["card"]["proposals"]
            if p["id"] not in done for v in OPP_VERBS if not (v == "later" and p["id"] in later)]


def opp_text(card: dict) -> tuple[str, str]:
    """(title, body) of an Opportunities card: DragonOS's own question and why, then each proposal as plain text."""
    n = len(card["proposals"])
    title = (f"Opportunities for {plain(card['hub'], 40)}, {plain(card['week'], 10)}: "
             f"{n} proposal{'' if n == 1 else 's'}")
    lines = [WHY_OPP, ""]
    for p in card["proposals"]:
        trig = p["trigger"]
        lines += [f"{p['rank']}. {plain(p['title'], 120)}",
                  f"   {plain(p['role'], 20)} · effort {plain(p['effort'], 10)} · class {plain(p['class'], 20)} · "
                  f"expires {plain(p['expires'], 10)}",
                  f"   trigger: {plain(trig['kind'], 40)}: {plain(trig['ref'], 160)}. {plain(trig['evidence'])}",
                  f"   owner must approve: {'; '.join(plain(a, 160) for a in p['owner_must_approve'])}",
                  f"   {plain(p['proposal'])}", ""]
    if card["dropped"]:
        lines.append(f"Left off by the cap of {c.MAX_PROPOSALS}: {len(card['dropped'])} (recorded, never re-posted).")
    return title, "\n".join(lines).rstrip("\n")


def opp_payloads(card: dict) -> dict[str, str]:
    """What each option records (the confirm panel's payload, ``cards.payload_text``)."""
    out = {}
    for p in card["proposals"]:
        head = f"proposal {p['rank']} ({plain(p['role'], 20)}): {plain(p['title'], 120)}"
        out[f"{p['rank']}-accept"] = (f"records accepted for {head}; still to approve: "
                                      f"{'; '.join(plain(a, 160) for a in p['owner_must_approve'])}")
        out[f"{p['rank']}-decline"] = f"records declined for {head}. It is never posted again."
        out[f"{p['rank']}-later"] = (f"sets {head} aside; it stays on this card until {plain(p['expires'], 10)}, "
                                     f"then is "
                                     f"recorded expired.")
    return out


def _opp_item(card: dict, dropped: list) -> Item:
    title, body = opp_text(card)
    full = [{"id": e["id"], "role": e["role"], "title": e["title"], "trigger": {"ref": e["trigger"]["ref"]},
             "filed": e["filed"]} for e in dropped]
    block = {"kind": "opportunities", "week": card["week"], "hub": card["hub"], "card": dict(card, dropped_full=full),
             "answers": {}, "later": []}
    return Item(id=opp_id(card["hub"], card["week"]), kind=OPP_KIND, state="needs-owner", title=title, body=body,
                source=OPPORTUNITIES_SOURCE, klass=KLASS, options=opp_options(block),
                extra={KEY: block, "payloads": opp_payloads(card)})


def plan_opportunities(store: Store | None, hubs_dir: Path, today: dt.date, result: RolesResult, *,
                       hubs: Collection[str], seen: set | None = None) -> list[tuple]:
    """``[(card, dropped)]`` to file this pass (one per hub of ``hubs`` without a card this week); problems into
    ``result``. ``seen`` adds the posted and dropped keys kept outside the store (``record.posted``)."""
    replies, problems = read_replies(hubs_dir, today, hubs)
    result.problems += problems
    items = opp_items(store)
    have = {it.id for it in items}
    previous = [card for card in filed_cards(items)]
    seen = seen_keys(previous) | (seen or set())
    week = c.iso_week(today)
    out = []
    for hub in sorted(replies):
        if opp_id(hub, week) in have:
            continue
        try:
            card, dropped = build_card(hub, replies[hub], today, seen)
            if card is None:
                continue
            probs = list(c.check(card)) + list(c.check_no_repost(
                [{k: v for k, v in p.items() if k != "dropped_full"} for p in previous] + [card]))
        except Exception as e:  # noqa: BLE001 - one hub's odd reply never stops the others
            result.problems.append(failed(f"{hub} {week}", e))
            continue
        if probs:
            result.problems.append(f"{hub} {week}: card not filed, it fails the opportunities-card contract "
                                   f"({len(probs)} problem{'' if len(probs) == 1 else 's'})")
            continue
        out.append((card, dropped))
    return out


def failed(where: str, e: Exception) -> str:
    """A problem line for one card that could not be built or filed (the rest of the pass goes on)."""
    return f"{where}: not filed ({type(e).__name__}; fix: check the file against agents/check_outputs.py)"


def file_opportunities(store: Store, planned: list[tuple], result: RolesResult) -> None:
    for card, dropped in planned:
        try:
            item = _opp_item(card, dropped)
            with store.write():   # one key per hub and week: a second importer waits, then sees it
                try:
                    store.get(item.id)
                    continue
                except KeyError:
                    pass
                store.save(item)
                store.ledger(item.id, by=BY, note=f"filed: {len(card['proposals'])} proposals, "
                                                  f"{len(card['dropped'])} dropped by the cap")
            result.new += 1
        except Exception as e:  # noqa: BLE001 - one bad card never stops the pass or the record
            result.problems.append(failed(f"{card.get('hub')} {card.get('week')}", e))


def expire(store: Store, today: dt.date, result: RolesResult) -> None:
    """Record ``expired`` for every unanswered proposal past ``expires`` on a live card; close a card with no line
    left."""
    for it in opp_items(store):
        if it.state not in LIVE:
            continue
        block = it.extra.get(KEY) if isinstance(it.extra, dict) else None
        if not isinstance(block, dict) or not isinstance(block.get("card"), dict):
            continue
        late = [p for p in block["card"]["proposals"]
                if p["id"] not in block.get("answers", {}) and c._date(p["expires"]) <= today]
        if not late:
            continue
        with store.write():
            cur = store.get(it.id)
            if cur.state not in LIVE:
                continue
            blk = cur.extra[KEY]
            n = 0
            for p in blk["card"]["proposals"]:
                if p["id"] not in blk["answers"] and c._date(p["expires"]) <= today:
                    blk["answers"][p["id"]] = {"answer": "expired", "answered": p["expires"],
                                               "at": f"{p['expires']}T00:00:00Z", "via": "expiry"}
                    n += 1
            cur.options = opp_options(blk)
            store.save(cur)
            store.ledger(cur.id, by=BY, note=f"{n} proposal{'' if n == 1 else 's'} expired")
            result.expired += n
        if not cur.options:
            try:
                store.transition(cur.id, "done", by=BY, note="every proposal answered or expired",
                                 expect_state=cur.state)
                result.closed += 1
            except Conflict:
                pass


# -- the Monday card -----------------------------------------------------------------------------------------------
def _monday_file(path: Path, root: Path, rel: str, m: re.Match) -> tuple[dict | None, str]:
    """(the valid Monday card in ``path`` or None, why it was skipped; "" for a file of another schema)."""
    if not inside(path, root):
        return None, _skip(rel, "a symlink or outside roles.monday_dir")
    doc, why = _load(path)
    if doc is None:
        return None, _skip(rel, why)
    if doc.get("schema") != c.MONDAY:
        return None, ""
    probs = c.check(doc)
    if probs:
        return None, _skip(rel, "the monday-card contract", len(probs))
    shape = monday_shape(doc)
    if shape:
        return None, _skip(rel, shape)
    if (doc["filed"], doc["run"]) != (m.group(1), int(m.group(2))):
        return None, _skip(rel, "its filed or run differ from its name")
    return doc, ""


def read_monday(monday_dir: Path, today: dt.date, hit_rate: dict | None) -> tuple[dict | None, list[str], list[str]]:
    """(the newest week's card up to today or None, problem lines, note lines). Per week the latest ``(filed,
    run)`` wins; a card is checked on its own and, when given, against the current hit-rate record (a note)."""
    root = Path(monday_dir)
    if not root.is_dir():
        return None, [f"{root.as_posix()}: not a folder (fix: roles.monday_dir, the auditor's saved replies)"], []
    problems: list[str] = []
    best: dict[str, tuple] = {}
    oldest = today - dt.timedelta(days=c.EXPIRY_DAYS)
    found = []
    for path in sorted(root.glob("*.json")):
        m = MONDAY_FILE_RE.fullmatch(path.name)
        filed = c._date(m.group(1)) if m else None
        if filed is None or filed < oldest:
            continue   # older than 14 days: never read
        if filed > today:
            problems.append(_skip(path.name, f"dated after today ({today})"))
            continue
        found.append((m.group(1), int(m.group(2)), path.name, path, m))
    found.sort(reverse=True, key=lambda f: (f[0], f[1]))   # newest first: the cap keeps those
    if len(found) > FILES_MAX:
        n = len(found) - FILES_MAX
        problems.append(f"roles.monday_dir: {n} older file{'' if n == 1 else 's'} not read this pass (at most "
                        f"{FILES_MAX} a folder)")
    for _f, _run, rel, path, m in sorted(found[:FILES_MAX], key=lambda f: f[2]):
        try:
            doc, why = _monday_file(path, root, rel, m)
        except Exception as e:  # noqa: BLE001 - RecursionError and the like: one file never stops the step
            doc, why = None, _skip(rel, f"not checkable ({type(e).__name__})")
        if doc is None:
            if why:
                problems.append(why)
            continue
        key = (doc["filed"], doc["run"])
        prev = best.get(doc["week"])
        if prev is None or key > prev[0]:
            best[doc["week"]] = (key, doc)
    if not best:
        return None, problems, []
    doc = best[max(best)][1]
    notes = []
    if hit_rate is not None:
        diff = [x for x in c.check_monday_card(doc, hit_rate) if x.startswith(("hit_rate.", "lines:"))]
        if diff:
            notes.append(f"Monday card {doc['week']}: its hit rate differs from the record now "
                         f"({len(diff)} difference{'' if len(diff) == 1 else 's'}; the owner answered since the "
                         "auditor ran)")
    return doc, problems, notes


HIT_RATE_COUNTS = ("accepted", "declined", "expired", "dropped-by-cap", "decline_streak")


def monday_shape(doc: dict) -> str:
    """What the contract leaves open that the card shows: whole-number counts in ``hit_rate`` and
    ``inputs_missing`` as a list of text. "" when both hold, else the skip reason naming the fix."""
    for role, t in (doc.get("hit_rate") or {}).items():
        if not isinstance(t, dict) or not all(isinstance(t.get(k), int) and not isinstance(t.get(k), bool)
                                              and t.get(k) >= 0 for k in HIT_RATE_COUNTS):
            return "its hit_rate counts are not whole numbers (fix: copy them from the hit-rate record)"
    if not c._str_list(doc.get("inputs_missing", []), nonempty=False):
        return "its inputs_missing is not a list of text (fix: list the missing inputs, or [])"
    return ""


def monday_options(block: dict) -> list[Option]:
    """The options a Monday card shows now: approve and decline of each unanswered line (Seen when it has none)."""
    doc, done = block["card"], set(block.get("answers") or {})
    if not doc["lines"]:
        return [SEEN]
    return [Option(f"{i}-{v}", f"{VERB_LABELS[v]} {i}") for i, ln in enumerate(doc["lines"], 1)
            if ln["id"] not in done for v in MONDAY_VERBS]


def monday_text(doc: dict) -> tuple[str, str]:
    n = len(doc["lines"])
    title = f"Monday card {plain(doc['week'], 10)}: {n} line{'' if n == 1 else 's'} to approve or decline"
    lines = [WHY_MONDAY if n else "Nothing to approve this week.", ""]
    hr = doc.get("hit_rate") or {}
    for role in c.PROPOSING_ROLES:
        t = hr.get(role)
        if isinstance(t, dict):
            n_ = {k: int(t.get(k)) if isinstance(t.get(k), int) else 0 for k in HIT_RATE_COUNTS}
            lines.append(f"{role}: accepted {n_['accepted']}, declined {n_['declined']}, expired {n_['expired']}, "
                         f"dropped by the cap {n_['dropped-by-cap']}, declines in a row {n_['decline_streak']}")
    if doc.get("escalations"):
        verdicts = [plain(e.get("verdict"), 20) for e in doc["escalations"] if isinstance(e, dict)]
        lines.append(f"escalations: {len(doc['escalations'])} ({', '.join(verdicts)})")
    if doc.get("inputs_missing"):
        lines.append(f"inputs missing: {'; '.join(plain(x, 120) for x in doc['inputs_missing'])}")
    lines.append("")
    for i, ln in enumerate(doc["lines"], 1):
        where = ln.get("hub") or (f"{ln.get('from_hub')} to {ln.get('to_hub')}" if ln["kind"] == "carry-over" else "")
        lines += [f"{i}. [{plain(ln['kind'], 30)} · class {plain(ln['class'], 20)}"
                  f"{' · ' + plain(where, 80) if where else ''}] "
                  f"{plain(ln['text'], 200)}",
                  f"   evidence: {'; '.join(plain(e, 160) for e in ln['evidence'])}",
                  f"   if approved: {plain(ln['action_if_approved'], 200)}", ""]
    return title, "\n".join(lines).rstrip("\n")


def monday_payloads(doc: dict) -> dict[str, str]:
    out = {}
    for i, ln in enumerate(doc["lines"], 1):
        head = f"line {i} ({plain(ln['kind'], 30)}, class {plain(ln['class'], 20)}): {plain(ln['text'], 200)}"
        out[f"{i}-approve"] = (f"records approved for {head}. Recorded only: no agent acts on it; "
                               f"{plain(ln['action_if_approved'], 160)}")
        out[f"{i}-decline"] = f"records declined for {head}. Recorded only."
    return out


def _monday_fill(item: Item, doc: dict) -> None:
    item.title, item.body = monday_text(doc)
    item.extra[KEY] = {"kind": "monday", "week": doc["week"], "card": doc, "answers": {}}
    item.options = monday_options(item.extra[KEY])
    item.klass = KLASS if doc["lines"] else None
    item.kind = MONDAY_KIND if doc["lines"] else "flag"
    item.extra["payloads"] = monday_payloads(doc)


def file_monday(store: Store, doc: dict, result: RolesResult) -> None:
    week = doc["week"]
    items = store.list_items(source=MONDAY_SOURCE)
    if any(str((it.extra.get(KEY) or {}).get("week", "")) > week for it in items):
        return   # a newer week is filed: an older card never comes back
    with store.write():
        try:
            cur = store.get(monday_id(week))
        except KeyError:
            cur = None
        if cur is not None:
            old = cur.extra.get(KEY) or {}
            card = old.get("card") or {}
            if (doc["filed"], doc["run"]) <= (card.get("filed"), card.get("run")):
                return
            if cur.state not in LIVE or old.get("answers"):
                result.notes.append(f"Monday card {week}: run {doc['run']} of {doc['filed']} not filed, the card "
                                    "already has answers")
                return
            _monday_fill(cur, doc)
            store.save(cur)
            store.ledger(cur.id, by=BY, note=f"replaced by run {doc['run']} of {doc['filed']}")
            result.updated += 1
            return
        item = Item(id=monday_id(week), kind=MONDAY_KIND, state="needs-owner", title="", source=MONDAY_SOURCE,
                    extra={})
        _monday_fill(item, doc)
        store.save(item)
        store.ledger(item.id, by=BY, note=f"filed: {len(doc['lines'])} lines")
        result.new += 1
    for it in items:
        if it.id != monday_id(week) and it.state in LIVE:
            try:
                store.transition(it.id, "done", by=BY, note=f"replaced by the {week} Monday card",
                                 expect_state=it.state)
                result.closed += 1
            except (Conflict, KeyError):
                pass


def describe(card: dict) -> list[str]:
    """Plain lines of a planned card for the dry run (DragonOS's own words, role text as plain text)."""
    if card.get("schema") == c.OPPORTUNITIES:
        title, body = opp_text(card)
    else:
        title, body = monday_text(card)
    return [title, *("  " + ln if ln else "" for ln in body.splitlines())]


def as_json(card: dict) -> str:
    return json.dumps(card, indent=2, ensure_ascii=False)
