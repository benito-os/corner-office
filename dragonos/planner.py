"""The planner (Hubs build, hubs spec §11 "Planner derivation (first cut)"): one row per project, derived, never stored.

Pure: ``derive`` reads what it is given (projects, items, ledger rows, live-session rows, ``now``) and touches no
file, network or clock. ``from_store`` gathers those inputs from a store for the desk's ``GET /api/planner``.

Status, first rule that holds wins:

- **paused**: ``Project.paused``, set by the owner (the only status set by hand).
- **waiting on you**: an open needs-owner card of the project that is a decision (``notices.is_notice`` excludes
  notices), or a live session of the project whose status is "needs you". A card without a project (a laptop
  bridge permission card) belongs to the project whose folder holds its ``extra.cwd``.
- **active**: a commit, a merge or an answered card in the last ``active_days`` days:
  - a commit: the GitHub adapter's ``github: pushed <owner/name> <time>`` line (key: the project slug), written
    when the planner is on and the repo's ``pushed_at`` moved (``adapters.github``);
  - a merge: a row by ``adapter:github`` whose note is ``github: merged <sha>`` or
    ``github: merged outside DragonOS`` (or the bare ``github: merged`` the adapter writes when GitHub sends no
    sha);
  - an answered card: a row by ``owner`` that moved an item out of ``needs-owner`` (``to_state`` set and not
    ``needs-owner``).
- **stalled**: none of the above.

A waker item (source ``dragon-waker``) marked ``extra.not_activity`` (v0.18.0: the stale-project notice) is no
activity source: tapping Seen on "this project is stale" does not make the project active.

``as_of`` is when the deciding source last changed (None when nothing recorded it); ``sources`` holds each
source's own last time and ``unknown`` lists ``commit`` while no push time is recorded for the project.
"""
from __future__ import annotations

import datetime as _dt
import re
import threading
from typing import Iterable

from dragonos.notices import is_notice
from dragonos.store.items import Item
from dragonos.store.projects import Project, _under, pure_path

WAITING, STALLED, ACTIVE, PAUSED = "waiting on you", "stalled", "active", "paused"
ORDER = (WAITING, STALLED, ACTIVE, PAUSED)   # the rows' sort order
DEFAULT_ACTIVE_DAYS = 7
MAX_ACTIVE_DAYS = 365
GITHUB_BY = "adapter:github"      # adapters.github.BY (not imported: the adapter imports this module)
MERGE_RE = re.compile(r"github: merged(?: [0-9a-f]{7,40}| outside DragonOS)?")
COMMIT_PREFIX = "github: pushed "
COMMIT_RE = re.compile(r"github: pushed (?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+) "
                       r"(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)")
SURFACES = ("phone", "desk")      # the pause route's surfaces (desk.access: owner surfaces only)
PAUSED_NOTES = tuple(f"planner: paused on {s}" for s in SURFACES)   # the pause route's ledger notes (key: slug)
RESUMED_NOTES = tuple(f"planner: resumed on {s}" for s in SURFACES)
NEEDS_YOU = "needs you"           # desk.live_sessions.STATUS["notify"]
NOT_ACTIVITY = "not_activity"     # extra key: answers on this waker item are not project activity (v0.18.0)
WAKER_SOURCE = "dragon-waker"     # dragonos.waker.SOURCE (not imported: the waker imports this module)
_SUFFIX_SEPS = "-_.@"             # a worktree folder: <name><sep><anything>, e.g. dragonos-p4
_MIN_STEM = 3                     # a shorter name never matches by prefix
_TS = "%Y-%m-%dT%H:%M:%SZ"


def paused_note(paused: bool, surface: str) -> str:
    return f"planner: {'paused' if paused else 'resumed'} on {surface}"


def commit_note(repo: str, pushed_at: str) -> str:
    """The GitHub adapter's ledger note for a repo's last push (``COMMIT_RE`` reads it back)."""
    return f"{COMMIT_PREFIX}{repo} {pushed_at}"


def parse_ts(value: object) -> _dt.datetime | None:
    """A store timestamp (``2026-11-27T10:00:00Z``) as an aware UTC datetime; None when it is not one."""
    if not isinstance(value, str):
        return None
    try:
        return _dt.datetime.strptime(value, _TS).replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return None


def _iso(value: _dt.datetime | None) -> str | None:
    return value.astimezone(_dt.timezone.utc).strftime(_TS) if value is not None else None


def _newest(a: _dt.datetime | None, b: _dt.datetime | None) -> _dt.datetime | None:
    return b if a is None or (b is not None and b > a) else a


def _basename(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    text = value.strip().rstrip("\\/")
    return pure_path(text).name if text else ""


def session_names(project: Project) -> set[str]:
    """The folder names that stand for ``project``: its slug, its name and the basename of its path and of each
    per-host path; case-folded."""
    names = {project.slug, project.name, _basename(project.path),
             *(_basename(p) for p in (project.paths or {}).values())}
    return {n.casefold() for n in names if isinstance(n, str) and n}


def slugs_for_name(projects: list[Project], name: object) -> list[str]:
    """The projects a folder basename stands for: every exact match (``session_names``); else the projects whose
    name is the longest stem of a worktree-style name (``<name>-p4``, ``<name>_wt``, ``<name>.2``; stems of at
    least 3 characters)."""
    n = _basename(name).casefold()
    if not n:
        return []
    exact = [p.slug for p in projects if n in session_names(p)]
    if exact:
        return exact
    best, out = 0, []
    for p in projects:
        stem = max((c for c in session_names(p)
                    if _MIN_STEM <= len(c) < len(n) and n.startswith(c) and n[len(c)] in _SUFFIX_SEPS),
                   key=len, default="")
        if not stem or len(stem) < best:
            continue
        if len(stem) > best:
            best, out = len(stem), []
        out.append(p.slug)
    return out


def slugs_for_path(projects: list[Project], path: object) -> list[str]:
    """The project whose folder (``path`` or a ``paths`` value; deepest wins) holds the absolute ``path``; else
    ``slugs_for_name`` of its basename (a worktree outside the project's folder)."""
    if not isinstance(path, str) or not path.strip():
        return []
    pure = pure_path(path.strip())
    if pure.is_absolute():
        best: tuple[int, str] | None = None
        for p in projects:
            for root in (p.path, *(p.paths or {}).values()):
                if not isinstance(root, str) or not root:
                    continue
                rest = _under(pure, pure_path(root))
                if rest is not None and (best is None or len(rest) < best[0]):
                    best = (len(rest), p.slug)
        if best is not None:
            return [best[1]]
    return slugs_for_name(projects, path)


def _card_slugs(item: Item, projects: list[Project], slugs: set[str]) -> list[str]:
    if isinstance(item.project, str) and item.project:
        return [item.project] if item.project in slugs else []
    cwd = item.extra.get("cwd") if isinstance(item.extra, dict) else None
    return slugs_for_path(projects, cwd)


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def not_activity(item: Item) -> bool:
    """A waker item marked ``extra.not_activity`` (v0.18.0): its answers are no project activity."""
    return item.source == WAKER_SOURCE and isinstance(item.extra, dict) and item.extra.get(NOT_ACTIVITY) is True


def is_answer(row: dict) -> bool:
    """An owner's answer: by owner, out of ``needs-owner`` into another state."""
    return (row.get("by") == "owner" and row.get("from_state") == "needs-owner"
            and isinstance(row.get("to_state"), str) and row["to_state"] not in ("", "needs-owner"))


def is_merge(row: dict) -> bool:
    return row.get("by") == GITHUB_BY and isinstance(row.get("note"), str) and bool(MERGE_RE.fullmatch(row["note"]))


def derive(projects: Iterable[Project], items: Iterable[Item], ledger: Iterable[dict],
           sessions: Iterable[dict], now: _dt.datetime, *, active_days: int = DEFAULT_ACTIVE_DAYS) -> list[dict]:
    """One row per project: ``{slug, name, status, reason, as_of, paused, sources, unknown, cards, sessions}``,
    sorted waiting on you, stalled, active, paused, then by name. ``ledger`` rows are dicts with ``ts``, ``key``,
    ``by``, ``from_state``, ``to_state`` and ``note`` (``Store.ledger_latest`` rows); ``sessions`` are
    ``LiveSessions.view()`` rows (``project``, ``status``, ``last_seen``)."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=_dt.timezone.utc)
    window = _dt.timedelta(days=min(MAX_ACTIVE_DAYS, max(1, int(active_days))))
    projects = list(projects)
    items = list(items)
    slugs = {p.slug for p in projects}
    item_project = {i.id: i.project for i in items if isinstance(i.project, str) and i.project
                    and not not_activity(i)}

    cards: dict[str, list[_dt.datetime | None]] = {}
    for item in items:
        if item.state == "needs-owner" and not is_notice(item):
            for slug in _card_slugs(item, projects, slugs):
                cards.setdefault(slug, []).append(parse_ts(item.updated))

    answer: dict[str, _dt.datetime] = {}
    merge: dict[str, _dt.datetime] = {}
    commit: dict[str, _dt.datetime] = {}
    paused_at: dict[str, _dt.datetime] = {}
    for row in ledger:
        if not isinstance(row, dict):
            continue
        ts, key, note = parse_ts(row.get("ts")), row.get("key"), row.get("note")
        if ts is None or not isinstance(key, str) or not isinstance(note, str):
            continue
        if row.get("from_state") is None:   # a line keyed by the project slug
            if row.get("by") == "owner" and note in PAUSED_NOTES:
                paused_at[key] = _newest(paused_at.get(key), ts)
            elif row.get("by") == GITHUB_BY and key in slugs:
                m = COMMIT_RE.fullmatch(note)
                pushed = parse_ts(m.group("ts")) if m else None
                if pushed is not None:
                    commit[key] = _newest(commit.get(key), pushed)
            continue
        slug = item_project.get(key)
        if slug is None:
            continue
        if is_merge(row):
            merge[slug] = _newest(merge.get(slug), ts)
        if is_answer(row):
            answer[slug] = _newest(answer.get(slug), ts)

    session_slugs = [(slugs_for_name(projects, s["project"]), parse_ts(s.get("last_seen"))) for s in sessions
                     if isinstance(s, dict) and s.get("status") == NEEDS_YOU
                     and isinstance(s.get("project"), str) and s.get("project")]

    rows = []
    for p in projects:
        waiting_sessions = [t for matched, t in session_slugs if p.slug in matched]
        open_cards = cards.get(p.slug, [])
        card_ts = max((t for t in open_cards if t is not None), default=None)
        session_ts = max((t for t in waiting_sessions if t is not None), default=None)
        kinds = (("commit pushed", commit.get(p.slug)), ("PR merged", merge.get(p.slug)),
                 ("card answered", answer.get(p.slug)))
        last_kind, last = max(((k, t) for k, t in kinds if t is not None), key=lambda kt: kt[1],
                              default=(None, None))
        known = p.slug in commit
        sources = {"card": _iso(card_ts), "session": _iso(session_ts), "merge": _iso(merge.get(p.slug)),
                   "answer": _iso(answer.get(p.slug)), "commit": _iso(commit.get(p.slug)),
                   "paused": _iso(paused_at.get(p.slug))}
        if p.paused is True:
            status, reason, as_of = PAUSED, "paused by you", paused_at.get(p.slug)
        elif open_cards or waiting_sessions:
            parts = []
            if open_cards:
                parts.append(_plural(len(open_cards), "open card", "open cards"))
            if waiting_sessions:
                parts.append("a session needs you" if len(waiting_sessions) == 1
                             else f"{len(waiting_sessions)} sessions need you")
            status, reason, as_of = WAITING, "; ".join(parts), _newest(card_ts, session_ts)
        elif last is not None and now - last <= window:
            status, reason, as_of = ACTIVE, last_kind, last
        else:
            status, as_of = STALLED, last
            what = "commit, merge or answered card" if known else "merge or answered card"
            reason = f"no {what} in {window.days} d" if last is not None else f"no {what} recorded"
            if not known:
                reason += "; commits not tracked"
        rows.append({"slug": p.slug, "name": p.name, "status": status, "reason": reason, "as_of": _iso(as_of),
                     "paused": p.paused is True, "sources": sources, "unknown": [] if known else ["commit"],
                     "cards": len(open_cards), "sessions": len(waiting_sessions)})
    rows.sort(key=lambda r: (ORDER.index(r["status"]), str(r["name"]).casefold(), r["slug"]))
    return rows


def ledger_rows(store) -> list[dict]:
    """The ledger rows ``derive`` reads (``Store.ledger_latest``): the newest owner answer, merge and pause per key,
    and the newest push line per project and repo (``derive`` takes the latest push time across a project's repos).
    These read the whole ledger table (no index on ``by`` or ``note``); ``from_store`` caches them until the next
    write."""
    return [*store.ledger_latest(by="owner", from_state="needs-owner", moved=True),
            *store.ledger_latest(by=GITHUB_BY, note_prefix="github: merged"),
            *store.ledger_latest(by=GITHUB_BY, note_prefix=COMMIT_PREFIX, per_first_word=True),   # per repo
            *store.ledger_latest(by="owner", notes=PAUSED_NOTES)]


_cache_lock = threading.Lock()
_cache: dict[str, tuple[tuple[int, int], list[Item], list[dict]]] = {}   # store root -> (marks, items, rows)


def _store_inputs(store) -> tuple[list[Item], list[dict]]:
    """The store's items and ledger rows, read again only when an item or ledger write moved
    ``Store.change_marks`` since the last read of this store."""
    marks, root = store.change_marks(), str(store.root)
    with _cache_lock:
        hit = _cache.get(root)
        if hit is not None and hit[0] == marks:
            return hit[1], hit[2]
    items, rows = store.list_items(), ledger_rows(store)
    if store.change_marks() == marks:   # nothing wrote between the two reads
        with _cache_lock:
            _cache[root] = (marks, items, rows)
    return items, rows


def from_store(store, sessions: Iterable[dict], now: _dt.datetime, *,
               active_days: int = DEFAULT_ACTIVE_DAYS) -> list[dict]:
    """``derive`` over ``store``'s projects (read each time: files), its items and ledger (cached on
    ``Store.change_marks``) and the given live-session rows."""
    items, rows = _store_inputs(store)
    return derive(store.list_projects(), items, rows, sessions, now, active_days=active_days)
