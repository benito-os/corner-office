"""The proactive waker parts (v0.18.0, hubs spec §6.2 "Stale rules" and caps, §15 Phase 5). Off by default
(``waker.proactive.enabled: false``). No model runs here: every rule is code over the store.

Once a local day, at the waker pass on or after ``check_at`` (06:30):

1. **Stale check.** A project the planner calls *stalled* over ``stale_project_days`` (7), with no PR opened or
   pushed in that time either, gets one notice: a ``flag`` with the single option Seen (no push:
   ``notices.is_notice``), key ``stale:<slug>:<last activity or never>``. One notice per quiet spell, whatever the
   owner did with it. A live notice closes only when the project's last activity (commit, merge, answered card, PR
   head) actually changed: a pause, a resume or a card filed on the project does not close it. Paused projects get
   none. The notice is ``extra.not_activity``: Seen on it is no activity for the planner.
2. **Unanswered cards.** A needs-owner decision unanswered for ``stale_card_days`` (5) is pinned for the morning
   brief (``extra.brief_top``, with the queue line's hash and nonce); ``dragonos.brief.write_brief`` puts it on top
   of that day's brief only. When the line changes (a re-import), the timer restarts and the pin is dropped. At the
   first daily check on a later local day, if still unanswered and still the same line, a card passing
   ``auto_refusal`` (an allow-list) takes the line's proposal when ``auto_answer`` is on; the answer is by
   ``dragonos`` (never the owner) and a notice says so. Everything else holds.

Every pass:

3. **Hub events.** With ``hubs.map`` set, this module reads its own page of changes (``precheck.scan`` from its own
   cursor in ``proactive.json``: a failed pass keeps the cursor, so no event is lost) and writes one event per
   change that belongs to a hub (``hub_inbox``). Each hub is rung at most ``hub_event_wakes_per_hour`` (2) an hour
   and ``hub_event_wakes_per_day`` (12) a local day; over a cap the event is still written, not rung, and the cap
   hit is recorded in ``hub-wakes.jsonl``. A hub folder that is missing or a symlink is logged and its event
   skipped (your setup script makes the folders; this module never does). The waker's 4/h and 24/day triage caps are
   apart and stay.

``plan`` reads only; ``apply`` writes; ``describe`` is what ``dragonos wake --dry-run`` prints.
"""
from __future__ import annotations

import json
import logging
import re
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from dragonos import clock, hubcards, planner
from dragonos.adapters import decision_queue as dq
from dragonos.alerts import is_alert
from dragonos.cards import TEXT_OPTION, card_only
from dragonos.config import Config, hub_of, hubs_inbox_dir, queue_surface
from dragonos.notices import is_notice
from dragonos.store.items import Item, Option
from dragonos.store.projects import host_dir
from dragonos.store.store import Conflict, Store
from dragonos.waker import BY, PREFIX, SOURCE, TV_LABEL, hub_inbox, precheck
from dragonos.waker.cards import BODY_MAX, LIVE, TITLE_MAX, clip, redact, redact_paths
from dragonos.waker.state import append_row, iso, parse_iso, read_json, read_rows, write_json

log = logging.getLogger("dragonos.waker")

STATE = "proactive.json"
HUB_WAKES = "hub-wakes.jsonl"
STALE_KEY = "stale:"
AUTO_KEY = "auto:"
TOP = "brief_top"                    # dragonos.brief reads it
NOT_ACTIVITY = planner.NOT_ACTIVITY  # the planner skips answers on these waker items
ANSWER_BY = "dragonos"
RETRY_MAX = 50                       # failed event writes kept per hub for the next pass
DELIVERED_MAX = 500
AUTO_CLASS = "other"                 # the only explicit line class auto-answer accepts
AUTO_IF_SILENT = "proposed"          # the only "if silent:" value auto-answer accepts
AUTO_OPTION = "yes"                  # the adapter's "Approve proposed": it carries the line's proposed: text

# Classes that always hold (hubs spec §6.2 and the default card_classes). Listed for the README and the tests: the
# allow-list below already holds every class but an explicit ``class: other``.
GATED_CLASSES = frozenset({"listing", "pricing", "money", "customer", "customer-text", "legal", "identity",
                           "config", "release"})
# Sources never pinned: a write on them reads as news to the pre-check (a PR or routine-failure change) or they
# are not decisions at all. Hubs build Phase 7b: a gmail-nightly question (``gmail-queue``) is read-only here and
# gmail-nightly acts on its own expiry (queue-contract R7, R8), so it is never pinned either.
# Hubs build Phase 8: the role cards expire on their own (14 days) and are never answered for the owner.
# Hubs build Phase 9: a hub's own card (source ``hub``) is never pinned or answered for the owner: the hub withdraws it
# or the owner answers it.
NO_PIN_SOURCES = frozenset({"github", "box-routine", "brief", "laptop", "gmail-queue",
                            "roles-opportunities", "roles-monday", "roles-notice", "hub"})


@dataclass
class Plan:
    daily: bool = False
    local_date: str = ""
    stale: list[dict] = field(default_factory=list)      # {slug, key, title, body}
    unstale: list[dict] = field(default_factory=list)    # {item, slug}: live stale notices to close
    pin: list[dict] = field(default_factory=list)        # {item, title, since, days, line_hash, nonce, auto}
    unpin: list[dict] = field(default_factory=list)      # {item, why}
    waiting: list[dict] = field(default_factory=list)    # {item, title}: pinned, not yet on a brief
    auto: list[dict] = field(default_factory=list)       # {item, title, option, label, proposed, days, updated, ...}
    hold: list[dict] = field(default_factory=list)       # {item, title, since, why, new}
    cursor: dict = field(default_factory=dict)           # the hub-event page's end (applied with the plan)
    events: dict[str, list[dict]] = field(default_factory=dict)    # hub -> events to write this pass
    ring: dict[str, bool] = field(default_factory=dict)            # hub -> within its caps (rings), else not
    hub_hour: dict[str, int] = field(default_factory=dict)         # hub -> rings in the rolling hour
    hub_day: dict[str, int] = field(default_factory=dict)          # hub -> rings on the local date
    unusable: dict[str, str] = field(default_factory=dict)         # hub -> why its folder cannot take events
    login: list[dict] = field(default_factory=list)       # {key, title, body}: the hubs' login notice (Phase 9)
    deferred: dict[str, list[dict]] = field(default_factory=dict)  # hub -> worker-pushed events over the pass cap


def _local(now: datetime, tz: str) -> datetime:
    zone = clock.zone(tz)
    return now.astimezone(zone) if zone is not None else now.astimezone()


def daily_due(cfg: Config, now: datetime, state: dict) -> bool:
    loc = _local(now, cfg.timezone)
    hh, mm = (int(x) for x in cfg.waker.proactive.check_at.split(":"))
    return loc.replace(hour=hh, minute=mm, second=0, microsecond=0) <= loc \
        and state.get("daily_date") != loc.date().isoformat()


def _days(delta: timedelta) -> int:
    return max(0, int(delta.total_seconds() // 86400))


def load_state(sd: Path) -> dict:
    st = read_json(Path(sd) / STATE, {})
    return st if isinstance(st, dict) else {}


def _keyed(store: Store, key: str) -> list[Item]:
    return [it for it in store.items_with_extra("waker_key")
            if it.source == SOURCE and it.extra.get("waker_key") == key]


def _file_notice(store: Store, key: str, title: str, body: str, project: str | None, why: str) -> Item:
    """One Seen-only flag (a notice: listed, never counted, never pushed); never a second one for ``key``."""
    existing = _keyed(store, key)
    if existing:
        return existing[0]
    if project:
        try:
            store.get_project(project)
        except KeyError:
            project = None
    item = Item(id=store.next_id(PREFIX), kind="flag", state="needs-owner",
                title=clip(redact_paths(redact(title)), TITLE_MAX), body=clip(redact_paths(redact(body)), BODY_MAX),
                project=project or None, source=SOURCE, options=[Option("seen", "Seen", recommended=True)],
                extra={"waker_key": key, "tv_label": TV_LABEL, "alert": False, NOT_ACTIVITY: True,
                       "proactive": why})
    store.save(item)
    return item


# -- 1. stale projects ----------------------------------------------------------------------------------------------

def _pr_heads(store: Store) -> dict[str, datetime]:
    """project slug -> the newest GitHub PR head DragonOS imported (a PR opened or pushed)."""
    out: dict[str, datetime] = {}
    for it in store.items_with_extra("github"):
        when = parse_iso(it.created)
        if it.source == "github" and isinstance(it.project, str) and it.project and when is not None:
            out[it.project] = max(out.get(it.project, when), when)
    return out


def _last_activity(row: dict, pr: datetime | None) -> datetime | None:
    times = [parse_iso(row["sources"].get(k)) for k in ("commit", "merge", "answer")] + [pr]
    times = [t for t in times if t is not None]
    return max(times) if times else None


def _plan_stale(cfg: Config, store: Store, now: datetime, p: Plan) -> None:
    days = cfg.waker.proactive.stale_project_days
    rows = planner.from_store(store, [], now, active_days=days)
    heads = _pr_heads(store)
    activity = {r["slug"]: _last_activity(r, heads.get(r["slug"])) for r in rows}
    for r in rows:
        last = activity[r["slug"]]
        if r["status"] != planner.STALLED or (last is not None and now - last <= timedelta(days=days)):
            continue
        key = f"{STALE_KEY}{r['slug']}:{iso(last) if last else 'never'}"
        if _keyed(store, key):
            continue
        since = f"since {iso(last)[:10]}" if last else "on record"
        p.stale.append({
            "slug": r["slug"], "key": key,
            "title": f"{r['name']}: no commit, PR or answered card {since}",
            "body": (f"The planner calls {r['name']} stalled: {r['reason']}.\n\n"
                     f"No commit, PR or answered card in {days} days. If the project is on hold on purpose, pause "
                     "it in the planner and this notice will not come back. One notice per quiet spell; nothing "
                     "was pushed."),
        })
    for it in store.items_with_extra("waker_key"):
        key = str(it.extra.get("waker_key", ""))
        if it.source != SOURCE or it.state not in LIVE or not key.startswith(STALE_KEY):
            continue
        slug, _, was = key[len(STALE_KEY):].partition(":")
        if slug not in activity:
            continue   # a project gone from the store: leave the notice to the owner
        last = activity[slug]
        if (iso(last) if last else "never") != was:   # the project moved since the notice
            p.unstale.append({"item": it.id, "slug": slug})


# -- 1b. the hubs' login (Hubs Phase 9, offload design §3.4) ---------------------------------------------------------
LOGIN_KEY = "login:"
LOGIN_DAYS = 5          # a notice at this many days left or fewer (design §7 N7)
LOGIN_MAX = 4096        # bytes of login.json read
LOGIN_STALE_DAYS = 2    # a check older than this is stale: the daily timer stopped (proposed)


def _plan_login(cfg: Config, now: datetime, p: Plan) -> None:
    """One Seen-only notice per login when the sessions uid's claude.ai login (your ``hub-login-check`` script writes
    ``hubs.login_file``: ``{expires_at, checked, method}``) ends within ``LOGIN_DAYS`` days, or has ended; "login age
    unknown" once when the check could not read an end time; "check is stale" once per check time when ``checked`` is
    older than ``LOGIN_STALE_DAYS`` or not a time (what the file says may no longer hold). "Has ended" has its own key,
    so it is filed after an "ends in N days" notice. A missing or unreadable file files nothing."""
    path = cfg.hubs.login_file
    try:
        with open(path, "rb") as f:
            raw = f.read(LOGIN_MAX + 1)
        data = json.loads(raw.decode("utf-8")) if len(raw) <= LOGIN_MAX else None
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or not isinstance(data.get("checked"), str):
        return
    fix = ("Renew it: as the sessions uid, `claude auth login` (see your own setup notes), then run "
           "hub-login-check again. Hubs and cloud workers both stop when it ends.")
    checked = parse_iso(data["checked"])
    if checked is None or now - checked > timedelta(days=LOGIN_STALE_DAYS):
        p.login.append({"key": f"{LOGIN_KEY}stale:{iso(checked) if checked else 'unreadable'}",
                        "title": "Hub login: the login check is stale",
                        "body": f"hub-login-check last ran {iso(checked) if checked else 'at an unreadable time'}, "
                                f"more than {LOGIN_STALE_DAYS} days ago: the login's end time below may be out of date. "
                                "Check that hub-login-check.timer runs. " + fix})
    expires = data.get("expires_at")
    if expires is None:
        p.login.append({"key": f"{LOGIN_KEY}unknown", "title": "Hub login: login age unknown",
                        "body": "hub-login-check could not read when the sessions uid's claude.ai login ends (the "
                                "CLI may be older than 2.1.318). It ends 30 days after the last login. " + fix})
        return
    when = parse_iso(expires) if isinstance(expires, str) else None
    if when is None:
        return
    left = when - now
    if left > timedelta(days=LOGIN_DAYS):
        return
    days = max(0, int(left.total_seconds() // 86400))
    title = ("Hub login has ended" if left.total_seconds() <= 0 else
             f"Hub login ends in {days} day{'' if days == 1 else 's'}")
    ended = left.total_seconds() <= 0
    p.login.append({"key": f"{LOGIN_KEY}{'ended:' if ended else ''}{iso(when)}", "title": title,
                    "body": f"The sessions uid's claude.ai login ends {iso(when)}. " + fix})


# -- 2. unanswered cards ---------------------------------------------------------------------------------------------

def _waiting_since(db: Path) -> dict[str, str]:
    """item id -> when it last entered ``needs-owner``, or its queue line last changed (a re-import), read-only."""
    with closing(precheck.connect_ro(db)) as conn:
        rows = conn.execute(
            "SELECT key, MAX(ts) AS ts FROM ledger WHERE to_state = 'needs-owner' AND ("
            "(from_state IS NULL OR from_state != 'needs-owner') OR (by = ? AND note = 're-import')) GROUP BY key",
            (dq.LEDGER_BY,)).fetchall()
    return {r["key"]: r["ts"] for r in rows}


def queue_line(cfg: Config, store: Store, item: Item) -> tuple[str, str, dict] | str:
    """(line, title, fields) of a queue card's line as it is in the QUEUE FILE now (never the item's body, which a
    note can append to), or why there is none. The file is the item's ``source_path`` (relative to its project's
    folder on this host, or absolute); the line is the one ``## Open`` line with the item's queue id, carrying the
    nonce recorded at import. Fields are read with ``class:`` as a field."""
    extra = item.extra if isinstance(item.extra, dict) else {}
    qid = extra.get("queue_id")
    if item.source != dq.SOURCE or not isinstance(qid, str) or not qid or not item.source_path:
        return f"source {item.source or 'none'}: only a decision-queue line is ever auto-answered"
    path = Path(item.source_path)
    if not path.is_absolute():
        try:
            base = host_dir(store.get_project(item.project), cfg.host_role) if item.project else None
        except KeyError:
            base = None
        if base is None:
            return "the queue file's folder on this host is not known"
        path = Path(base) / item.source_path
    try:
        text = dq._read_raw(path)
    except (OSError, UnicodeDecodeError) as e:
        return f"the queue file is not readable ({type(e).__name__})"
    lines = [ln for _, section, ln in dq._sections(text.split("\n"))
             if section == "Open" and (m := dq.LINE_RE.match(ln)) and m.group("id") == qid]
    if not lines:
        return f"{qid} is not under ## Open in the queue file"
    if len(lines) > 1:
        return f"{qid} is under ## Open twice in the queue file"
    line = lines[0]
    rest = dq.LINE_RE.match(line).group("rest")
    title, fields = dq._fields(rest, own_class=True)
    if fields.get("nonce") != extra.get("nonce"):
        return "the line's nonce changed since the import"
    repeated = dq.repeated_fields(rest)
    if repeated:
        return f"the line repeats {', '.join(repeated)}: held"
    return line, title, fields


def line_key(cfg: Config, store: Store, item: Item) -> tuple[str | None, str | None]:
    """(hash, nonce) of a queue card's line in the queue file; (None, None) for any other card or no usable line."""
    got = queue_line(cfg, store, item)
    if isinstance(got, str):
        return None, None
    return dq.line_hash(got[0]), got[2].get("nonce")


def auto_refusal(item: Item, cfg: Config, store: Store) -> str | None:
    """None when ``item`` may take its line's proposal on the owner's behalf; else why it holds. An allow-list, run
    on the line in the queue file (``queue_line``): its own ``class:`` is ``other`` and its words match no gated
    class (``config.queue_surface``), its ``if silent:`` is exactly ``proposed``, its ``proposed:`` is not empty, no
    field repeats; the card is not an approval, not major, not card-only, not an alert, and has exactly one
    recommended option, the adapter's ``yes`` (Approve proposed). Every doubt holds. A self-declared
    ``class: other`` is trusted: the keyword table is the only backstop."""
    got = queue_line(cfg, store, item)
    if isinstance(got, str):
        return got
    _line_text, title, fields = got
    own = fields.get("line_class")
    if own != AUTO_CLASS:
        return f"class {own}: only class: {AUTO_CLASS} is auto-answered" if own else \
            f"no class: field on the line (only class: {AUTO_CLASS} is auto-answered)"
    words = dq.card_class(title, fields.get("proposed", ""), surface=queue_surface(cfg))
    if words:
        return f"class {words} (from its words): always held"
    if item.klass is not None:
        return f"class {item.klass}: always held"
    silent = fields.get("if_silent")
    if silent != AUTO_IF_SILENT:
        return f"if silent: {silent or 'missing'} (only if silent: {AUTO_IF_SILENT} is auto-answered)"
    if not (fields.get("proposed") or "").strip():
        return "no proposed: on the line"
    if item.kind == "approval":
        return "kind approval: always held"
    if item.major:
        return "major: always held"
    if card_only(item):
        return "card-only: always held"
    if is_alert(item):
        return "an alert: held"
    recommended = [o for o in item.options or [] if getattr(o, "recommended", False)]
    if len(recommended) != 1:
        return f"{len(recommended)} recommended options: held"
    if recommended[0].id != AUTO_OPTION or recommended[0].id == TEXT_OPTION:
        return f"the recommended option {recommended[0].id} is not the line's proposal: held"
    return None


def _plan_cards(cfg: Config, store: Store, db: Path, now: datetime, state: dict, p: Plan) -> None:
    pc = cfg.waker.proactive
    since_of = _waiting_since(db)
    held = state.get("held") if isinstance(state.get("held"), dict) else {}
    restarted = state.get("restarted") if isinstance(state.get("restarted"), dict) else {}
    for it in store.list_items(state="needs-owner"):
        if it.source in NO_PIN_SOURCES or is_notice(it):
            continue
        since_iso = max(since_of.get(it.id) or it.created, restarted.get(it.id) or "")
        since = parse_iso(since_iso)
        top = it.extra.get(TOP) if isinstance(it.extra, dict) else None
        top = top if isinstance(top, dict) else None
        h, nonce = line_key(cfg, store, it)
        title = clip(it.title, 80)
        if top is not None and (top.get("line_hash") != h or top.get("nonce") != nonce):
            # the queue file's line is not the pinned one (a store not yet re-imported included): a new card, its
            # timer starts now
            p.unpin.append({"item": it.id, "why": "its line changed", "restart": iso(now)})
            continue
        if top is not None and top.get("since") != since_iso:
            p.unpin.append({"item": it.id, "why": "it waits again since " + since_iso})
            top = None
        if since is None or now - since < timedelta(days=pc.stale_card_days):
            continue
        if top is None:
            p.pin.append({"item": it.id, "title": title, "since": since_iso, "days": _days(now - since),
                          "line_hash": h, "nonce": nonce,
                          "auto": bool(pc.auto_answer) and auto_refusal(it, cfg, store) is None})
            continue
        shown = top.get("shown")
        if not isinstance(shown, str) or not shown:
            p.waiting.append({"item": it.id, "title": title})
            continue
        if shown >= p.local_date:
            continue   # shown on today's brief: the owner has the day
        why = auto_refusal(it, cfg, store)
        if why is None and not pc.auto_answer:
            why = "auto_answer is off"
        if why is None:
            fields = queue_line(cfg, store, it)[2]
            p.auto.append({"item": it.id, "title": title, "option": AUTO_OPTION,
                           "label": next(o.label for o in it.options if o.id == AUTO_OPTION),
                           "proposed": fields.get("proposed", ""), "days": _days(now - since),
                           "updated": it.updated, "line_hash": h, "nonce": nonce, "project": it.project})
        else:
            p.hold.append({"item": it.id, "title": title, "since": since_iso, "why": why,
                           "new": held.get(it.id) != since_iso})


# -- 3. hub events ---------------------------------------------------------------------------------------------------

def _facts(it: Item) -> dict:
    facts = it.extra.get("github") if isinstance(it.extra, dict) else None
    return facts if isinstance(facts, dict) else {}


def _event(kind: str, key: str, it: Item, title: object, url: object, now: datetime) -> dict:
    return {**hub_inbox.make_event(kind, it.id, title, url, iso(now)), "key": key}


def _answer_seq(conn, item_id: str, after: int) -> int | None:
    """The newest owner ledger row after ``after`` that answered ``item_id`` (out of needs-owner, closed)."""
    v = conn.execute("SELECT MAX(seq) FROM ledger WHERE key = ? AND by = 'owner' AND from_state = 'needs-owner' "
                     "AND to_state IN ('done', 'dropped') AND seq > ?", (item_id, after)).fetchone()[0]
    return int(v) if v is not None else None


def _confirm_seq(conn, item_id: str, after: int) -> int | None:
    """Hubs Phase 6: the newest owner ledger row after ``after`` that confirmed a release card's Publish."""
    v = conn.execute("SELECT MAX(seq) FROM ledger WHERE key = ? AND by = 'owner' AND from_state = 'needs-owner' "
                     "AND to_state = 'in-progress' AND seq > ?", (item_id, after)).fetchone()[0]
    return int(v) if v is not None else None


def _release_repo(it: Item) -> str | None:
    block = it.extra.get("release") if it.source == "release" and isinstance(it.extra, dict) else None
    repo = block.get("repo") if isinstance(block, dict) else None
    return repo if isinstance(repo, str) else None


def _events_for(cfg: Config, store: Store, conn, change: dict, cursor: dict, now: datetime) -> list[tuple]:
    """(hub, event with its key) for one change of the page; [] when it is no hub's event."""
    why = change.get("why")
    if why not in ("pr", "owner"):
        return []
    try:
        it = store.get(change["item"])
    except (KeyError, TypeError):
        return []
    facts = _facts(it)
    repo, number = facts.get("repo") or _release_repo(it), facts.get("number")
    hub = hub_of(cfg, it.project, repo if isinstance(repo, str) else None)
    filer = hubcards.hub_of_item(it)   # Hubs build Phase 9: a hub card wakes the hub that filed it, while it is mapped
    if filer is not None:
        hub = filer if filer in cfg.hubs.map else None
    if hub is None:
        return []
    if why == "owner":   # spec §6.2: a card answer wakes that hub; a note on a card does not
        if planner.not_activity(it):
            return []
        seq = _answer_seq(conn, it.id, int(cursor.get("ledger_seq", 0)))
        if seq is None and _release_repo(it) is not None:   # Hubs Phase 6: a confirmed Publish
            confirmed = it.state == "in-progress" and isinstance(it.extra["release"].get("confirm"), dict)
            seq = _confirm_seq(conn, it.id, int(cursor.get("ledger_seq", 0))) if confirmed else None
            if seq is None:   # a confirm whose file was not written went back to the owner: no event
                return []
            return [(hub, _event("release-confirmed", f"release-confirmed:{it.id}#{seq}", it, it.title, "", now))]
        if seq is None:
            return []
        return [(hub, _event("card-answered", f"card-answered:{it.id}#{seq}", it, it.title, facts.get("url"),
                             now))]
    if not isinstance(repo, str) or not isinstance(number, int):
        return []
    out = []
    title, url = facts.get("title"), facts.get("url")
    first = conn.execute("SELECT MIN(seq) FROM events WHERE key = ? AND kind = 'item'", (it.id,)).fetchone()[0]
    if int(first or 0) > int(cursor.get("event_seq", 0)):   # a head DragonOS had not seen
        heads = [o for o in store.items_with_extra("github") if o.id != it.id and o.source == "github"
                 and _facts(o).get("repo") == repo and _facts(o).get("number") == number]
        if heads:   # a new head on a known PR, pushed by someone DragonOS cannot name
            out.append((hub, _event("pr-updated", f"pr-updated:{it.id}", it, title, url, now)))
        else:
            out.append((hub, _event("pr-opened", f"pr-opened:{repo}#{number}", it, title, url, now)))
    if facts.get("checks") == "failure":
        out.append((hub, _event("ci-failed", f"ci-failed:{it.id}", it, title, url, now)))
    return out


WORKER_NOTE_RE = re.compile(r"github: worker-ref (?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+):"
                            r"(?P<branch>worker/(?P<hub>[a-z0-9][a-z0-9-]{0,23})/(?P<slug>[a-z0-9][a-z0-9-]{0,31})) "
                            r"(?P<sha>[0-9a-f]{40})")
WORKER_NOTE_PREFIX = "github: worker-ref "   # dragonos.adapters.github.WORKER_PREFIX
WORKER_BY = "adapter:github"
WORKER_KEY = "hubworkers."                   # dragonos.adapters.github.WORKER_KEY
WORKER_EVENTS_MAX = 5   # worker-pushed events per hub per pass (proposed); the rest wait for the next pass, in order


def _retry_tail(hub: str, evs: list) -> list:
    """The newest ``RETRY_MAX`` held events of ``hub``; the oldest past it are dropped, and that is logged (Phase 9
    re-audit: never silently)."""
    if len(evs) > RETRY_MAX:
        log.warning("waker: hub %s: %d held event(s) dropped, oldest first, over the %d kept for the next pass",
                    hub, len(evs) - RETRY_MAX, RETRY_MAX)
        return evs[-RETRY_MAX:]
    return evs


def _worker_events(cfg: Config, conn, after: int, upto: int, now: datetime) -> list[tuple]:
    """Hubs Phase 9 (offload design §4): (hub, ``worker-pushed`` event) per worker-branch ledger line the GitHub
    adapter wrote between the cursor's ``ledger_seq`` and the page's (so paging and retry stay as they are). The hub
    named in the branch must be in ``hubs.map`` and own the repo; any other line is dropped and logged. Item, title
    and url are built by code from the regex-checked parts; nothing else of the push is read."""
    out = []
    rows = conn.execute("SELECT seq, key, note FROM ledger WHERE seq > ? AND seq <= ? AND by = ? "
                        "AND substr(note, 1, ?) = ? ORDER BY seq",
                        (after, upto, WORKER_BY, len(WORKER_NOTE_PREFIX), WORKER_NOTE_PREFIX)).fetchall()
    for r in rows:
        m = WORKER_NOTE_RE.fullmatch(r["note"] or "")
        if m is None or r["key"] != f"{WORKER_KEY}{m.group('hub')}":
            log.warning("waker: worker branch line %s dropped: not the adapter's form", r["seq"])
            continue
        hub, repo, branch, sha7 = m.group("hub"), m.group("repo"), m.group("branch"), m.group("sha")[:7]
        if hub not in cfg.hubs.map or hub_of(cfg, None, repo) != hub:
            log.warning("waker: worker branch %s on %s dropped: hub %s is not in hubs.map or does not own the repo",
                        branch, repo, hub)
            continue
        owner, name = repo.split("/", 1)
        ev = {**hub_inbox.make_event("worker-pushed", f"{branch}@{sha7}",
                                     f"worker {m.group('slug')} pushed {sha7} to {repo}",
                                     f"https://github.com/{owner}/{name}/tree/{branch}", iso(now)),
              "key": f"worker-pushed:{repo.lower()}:{branch}@{sha7}"}
        out.append((hub, ev))
    return out


def ring_counts(sd: Path, now: datetime, local_date: str) -> tuple[dict[str, int], dict[str, int]]:
    """(hub -> rings in the rolling hour, hub -> rings on ``local_date``); a capped write is no ring."""
    hour_ago = now - timedelta(hours=1)
    hour: dict[str, int] = {}
    day: dict[str, int] = {}
    for r in read_rows(Path(sd) / HUB_WAKES):
        hub = r.get("hub")
        if r.get("ring") is not True or not isinstance(hub, str):
            continue
        when = parse_iso(r.get("ts"))
        if when is not None and when > hour_ago:
            hour[hub] = hour.get(hub, 0) + 1
        if r.get("local_date") == local_date:
            day[hub] = day.get(hub, 0) + 1
    return hour, day


def _start_cursor(state: dict, waker_cursor: dict) -> dict:
    cur = state.get("cursor")
    if isinstance(cur, dict) and "event_seq" in cur:
        return cur
    return {"ledger_seq": int(waker_cursor.get("ledger_seq", 0)), "event_seq": int(waker_cursor.get("event_seq", 0))}


def _plan_hubs(cfg: Config, sd: Path, store: Store, db: Path, waker_cursor: dict, now: datetime, state: dict,
               p: Plan) -> None:
    cursor = _start_cursor(state, waker_cursor)
    page = precheck.scan(db, cursor, ledger_dir=None, now=now, hub_cards=True)   # read-only; pages at MAX_CHANGES
    p.cursor = {"ledger_seq": page.ledger_seq, "event_seq": page.event_seq}
    delivered = set(state.get("delivered") or [])
    retry = state.get("retry") if isinstance(state.get("retry"), dict) else {}
    for hub, evs in retry.items():
        if hub in cfg.hubs.map and isinstance(evs, list):
            p.events.setdefault(hub, []).extend(e for e in evs if isinstance(e, dict) and e.get("key"))
    seen = {e["key"] for evs in p.events.values() for e in evs}
    with closing(precheck.connect_ro(db)) as conn:
        found = [x for c in page.changes for x in _events_for(cfg, store, conn, c, cursor, now)]
        found += _worker_events(cfg, conn, int(cursor.get("ledger_seq", 0)), page.ledger_seq, now)
        for hub, ev in found:
            if ev["key"] in delivered or ev["key"] in seen:
                continue
            seen.add(ev["key"])
            p.events.setdefault(hub, []).append(ev)
    for hub in list(p.events):   # audit fix 9: a burst of worker pushes never floods one hub's inbox in one pass
        kept, n = [], 0
        for ev in p.events[hub]:
            if ev.get("kind") == "worker-pushed":
                n += 1
                if n > WORKER_EVENTS_MAX:
                    p.deferred.setdefault(hub, []).append(ev)
                    continue
            kept.append(ev)
        p.events[hub] = kept
    _caps(cfg, sd, now, p)


def _caps(cfg: Config, sd: Path, now: datetime, p: Plan) -> None:
    pc = cfg.waker.proactive
    p.hub_hour, p.hub_day = ring_counts(sd, now, p.local_date)
    inbox = hubs_inbox_dir(cfg)
    for hub in p.events:
        p.ring[hub] = p.hub_hour.get(hub, 0) < pc.hub_event_wakes_per_hour \
            and p.hub_day.get(hub, 0) < pc.hub_event_wakes_per_day
        try:
            hub_inbox.hub_dir(inbox, hub)
        except (hub_inbox.HubFolderUnusable, ValueError, OSError) as e:   # never fails the pass or a dry run
            p.unusable[hub] = str(e)


def _write_hub_events(cfg: Config, sd: Path, p: Plan, now: datetime, state: dict, inbox) -> list[str]:
    """Write every planned event into its hub's inbox; ring each hub that got one, within its caps; over a cap the
    files are written, not rung, and the cap hit is recorded. An unusable hub folder: logged, the events skipped. A
    write that failed otherwise is retried next pass."""
    pc = cfg.waker.proactive
    delivered = list(state.get("delivered") or [])
    retry: dict[str, list] = {}
    lines: list[str] = []
    for hub, evs in p.events.items():
        written = []
        unusable = None
        for ev in evs:
            if unusable is not None:   # the folder failed once this pass: the rest of its events are skipped too
                delivered.append(ev["key"])
                continue
            try:
                inbox.deliver_hub_event(hub, {k: ev[k] for k in hub_inbox.FIELDS}, now)
            except (hub_inbox.HubFolderUnusable, ValueError) as e:
                unusable = e
                delivered.append(ev["key"])   # skipped for good: the folder is the owner's set-up step
                continue
            except Exception as e:  # noqa: BLE001 - one bad write never stops the pass; it is retried
                retry.setdefault(hub, []).append(ev)
                lines.append(f"hub {hub}: event {ev['kind']} {ev['item']} not written ({clip(str(e), 120)})")
                continue
            written.append(ev)
            delivered.append(ev["key"])
        if unusable is not None:
            skipped = [ev for ev in evs if ev not in written and ev not in retry.get(hub, [])]
            log.warning("waker: hub %s: %d event(s) skipped: %s", hub, len(skipped), unusable)
            lines.append(f"hub {hub}: {len(skipped)} event(s) skipped ("
                         + ", ".join(f"{e['kind']} {e['item']}" for e in skipped) + f"): {clip(str(unusable), 160)}")
        if not written:
            continue
        what = ", ".join(f"{e['kind']} {e['item']}" for e in written)
        hour, day = ring_counts(sd, now, p.local_date)
        ring = hour.get(hub, 0) < pc.hub_event_wakes_per_hour and day.get(hub, 0) < pc.hub_event_wakes_per_day
        capped = not ring
        if ring:
            try:
                inbox.ring(hub, now)
            except Exception as e:  # noqa: BLE001 - the events are written; the hub reads them at its next prompt
                ring = False
                lines.append(f"hub {hub}: ring failed ({clip(str(e), 120)})")
        append_row(Path(sd) / HUB_WAKES, {"ts": iso(now), "local_date": p.local_date, "hub": hub,
                                          "events": len(written), "ring": ring, "capped": capped,
                                          "kinds": sorted({e["kind"] for e in written})}, now)
        if ring:
            lines.append(f"hub {hub}: {len(written)} event(s) written, rang ({what})")
        elif capped:
            lines.append(f"hub {hub}: {len(written)} event(s) written, not rung: cap reached "
                         f"({pc.hub_event_wakes_per_hour}/h, {pc.hub_event_wakes_per_day}/day) ({what})")
    state["retry"] = {h: _retry_tail(h, evs) for h, evs in retry.items()}
    state["delivered"] = delivered[-DELIVERED_MAX:]
    return lines


# -- plan / apply / describe -----------------------------------------------------------------------------------------

def pc_events(cfg: Config) -> bool:
    """Hub events are on: hubs mapped and both caps above 0."""
    pc = cfg.waker.proactive
    return bool(cfg.hubs.map) and pc.hub_event_wakes_per_hour > 0 and pc.hub_event_wakes_per_day > 0


def plan(cfg: Config, sd: Path, db: Path, store: Store, cursor: dict, now: datetime) -> Plan:
    """What this pass would do; reads only. ``cursor`` is the waker's, used only to start the hub-event cursor."""
    state = load_state(sd)
    pc = cfg.waker.proactive
    p = Plan(daily=daily_due(cfg, now, state), local_date=_local(now, cfg.timezone).date().isoformat())
    if p.daily:
        if pc.stale_project_days:
            _plan_stale(cfg, store, now, p)
        if pc.stale_card_days:
            _plan_cards(cfg, store, db, now, state, p)
        if cfg.hubs.login_file is not None:
            _plan_login(cfg, now, p)
            p.login = [x for x in p.login if not _keyed(store, x["key"])]
    if pc_events(cfg):
        _plan_hubs(cfg, sd, store, db, cursor, now, state, p)
    return p


def _auto_answer(cfg: Config, store: Store, a: dict, now: datetime, p: Plan) -> str | None:
    """Answer one card at expiry, or None when it changed meanwhile (the owner's version, or a new line, stands)."""
    try:
        it = store.get(a["item"])
    except KeyError:
        return None
    if line_key(cfg, store, it) != (a["line_hash"], a["nonce"]) or auto_refusal(it, cfg, store) is not None:
        return None   # a different line than the one pinned and shown: never answered (the write checks the rest)
    text = (f"answered by dragonos at expiry (not you): {a['days']} d unanswered after one morning brief on top; "
            f"proposed: {a['proposed']}")
    try:
        done = store.transition(a["item"], "done", by=ANSWER_BY, expect_state="needs-owner",
                                expect_updated=a["updated"],
                                answer={"option_id": a["option"], "text": text, "by": ANSWER_BY},
                                note=f"proactive: answered at expiry with {a['option']} (the line's proposal), "
                                     f"{a['days']} d unanswered; not the owner")
    except (Conflict, KeyError):
        return None
    _file_notice(store, f"{AUTO_KEY}{done.id}:{a['line_hash']}",
                 f"Answered by dragonos at expiry (not you): {done.title}",
                 f"{done.id} waited {a['days']} days and was on top of one morning brief. Dragonos took the line's "
                 f"proposal ({a['label']}): {a['proposed']}", done.project, "auto-answer")
    hub = hub_of(cfg, done.project, None) if pc_events(cfg) else None
    if hub is not None:   # the hub learns its card was answered, and that dragonos did it
        p.events.setdefault(hub, []).append(_event("card-auto-answered", f"card-auto-answered:{done.id}@{done.updated}",
                                                   done, done.title, "", now))
    return f"answered {done.id} at expiry: {a['option']} ({a['label']}), the line's proposal, by dragonos (not you)"


def apply(cfg: Config, sd: Path, store: Store, p: Plan, now: datetime, inbox=None) -> list[str]:
    """Carry out ``p``; the ledger lines (one per action) it did. ``inbox`` (default: ``hub_inbox.FileDrop`` on
    ``hubs_inbox_dir``) has ``deliver_hub_event(hub, event)``, ``ring(hub, now)`` and ``prune(hubs, days, now)``."""
    state = load_state(sd)
    lines: list[str] = []
    inbox = inbox or hub_inbox.FileDrop(hubs_inbox_dir(cfg))
    for s in p.stale:
        it = _file_notice(store, s["key"], s["title"], s["body"], s["slug"], "stale")
        lines.append(f"stale notice {it.id} for {s['slug']}")
    for x in p.login:
        it = _file_notice(store, x["key"], x["title"], x["body"], None, "login")
        lines.append(f"login notice {it.id}: {x['title']}")
    for u in p.unstale:
        try:
            store.transition(u["item"], "done", by=BY, expect_state="needs-owner",
                             note=f"proactive: {u['slug']} moved again")
            lines.append(f"stale notice {u['item']} closed ({u['slug']} moved)")
        except (Conflict, KeyError):
            pass
    restarted = state.get("restarted") if isinstance(state.get("restarted"), dict) else {}
    for u in p.unpin:
        if u.get("restart"):
            restarted[u["item"]] = u["restart"]
        try:
            store.set_extra(u["item"], {TOP: None}, by=ANSWER_BY, note=f"proactive: unpinned, {u['why']}")
            lines.append(f"unpinned {u['item']}: {u['why']}")
        except KeyError:
            pass
    for pin in p.pin:
        top = {"since": pin["since"], "pinned": iso(now), "days": pin["days"], "line_hash": pin["line_hash"],
               "nonce": pin["nonce"], "auto": pin["auto"]}
        try:
            store.set_extra(pin["item"], {TOP: top}, by=ANSWER_BY,
                            note=f"proactive: unanswered {pin['days']} d, on top of the next brief")
            lines.append(f"pinned {pin['item']} on top of the next brief ({pin['days']} d unanswered)")
        except KeyError:
            pass
    held = state.get("held") if isinstance(state.get("held"), dict) else {}
    for a in p.auto:
        line = _auto_answer(cfg, store, a, now, p)
        if line:
            lines.append(line)
    for h in p.hold:
        if h["new"]:
            held[h["item"]] = h["since"]
            lines.append(f"held {h['item']}: {h['why']}")
    live = {it.id for it in store.list_items(state="needs-owner")}
    state["held"] = {k: v for k, v in held.items() if k in live}
    state["restarted"] = {k: v for k, v in restarted.items() if k in live}
    if p.events:
        lines += _write_hub_events(cfg, sd, p, now, state, inbox)
    if p.deferred:   # over the per-pass worker cap: written by the next pass (retry keeps them, not delivered yet)
        retry = state.get("retry") if isinstance(state.get("retry"), dict) else {}
        for hub, evs in p.deferred.items():
            retry[hub] = _retry_tail(hub, list(retry.get(hub) or []) + evs)
            lines.append(f"hub {hub}: {len(evs)} worker-pushed event(s) held for the next pass "
                         f"(at most {WORKER_EVENTS_MAX} a pass)")
        state["retry"] = retry
    if p.cursor:
        state["cursor"] = p.cursor
    if p.daily:
        state["daily_date"] = p.local_date
        if cfg.hubs.map and cfg.hubs.retention_days:
            try:
                n = inbox.prune(sorted(cfg.hubs.map), cfg.hubs.retention_days, now)
            except Exception as e:  # noqa: BLE001 - retention never stops the pass
                n = 0
                lines.append(f"hub inbox prune failed ({clip(str(e), 120)})")
            if n:
                lines.append(f"hub inbox: {n} event file(s) older than {cfg.hubs.retention_days} d pruned")
    write_json(Path(sd) / STATE, state)
    return lines


def describe(p: Plan, cfg: Config) -> list[str]:
    """``dragonos wake --dry-run``'s proactive lines."""
    pc = cfg.waker.proactive
    out = [f"waker (dry run): proactive: daily check {'due' if p.daily else 'not due'} "
           f"(at {pc.check_at}, local {p.local_date}); auto_answer {'on' if pc.auto_answer else 'off'}"]
    for s in p.stale:
        out.append(f"  would file stale notice for {s['slug']} ({s['key']}): {s['title']}")
    for x in p.login:
        out.append(f"  would file login notice ({x['key']}): {x['title']}")
    for u in p.unstale:
        out.append(f"  would close stale notice {u['item']} ({u['slug']} moved)")
    for u in p.unpin:
        out.append(f"  would unpin {u['item']}: {u['why']}")
    for pin in p.pin:
        out.append(f"  would pin {pin['item']} on top of the next brief ({pin['days']} d unanswered): {pin['title']}")
    for w in p.waiting:
        out.append(f"  {w['item']} pinned, waiting for the morning brief")
    for a in p.auto:
        out.append(f"  would answer {a['item']} at expiry with {a['option']} ({a['label']}), {a['days']} d "
                   f"unanswered, by dragonos (not you)")
    for h in p.hold:
        out.append(f"  would hold {h['item']}: {h['why']}")
    for hub, evs in p.events.items():
        what = ", ".join(f"{e['kind']} {e['item']}" for e in evs)
        if hub in p.unusable:
            out.append(f"  would skip {len(evs)} event(s) for hub {hub}: {p.unusable[hub]} ({what})")
            continue
        how = "and ring" if p.ring.get(hub) else "without a ring (cap reached)"
        out.append(f"  would write to hub {hub} {how} ({p.hub_hour.get(hub, 0)}/{pc.hub_event_wakes_per_hour} "
                   f"rings this hour, {p.hub_day.get(hub, 0)}/{pc.hub_event_wakes_per_day} today): {what}")
    for hub, evs in p.deferred.items():
        out.append(f"  would hold {len(evs)} worker-pushed event(s) for hub {hub} for the next pass "
                   f"(at most {WORKER_EVENTS_MAX} a pass)")
    if p.unusable:
        out.append(f"  hub folders unusable: {len(p.unusable)} ({', '.join(sorted(p.unusable))})")
    if len(out) == 1:
        out.append("  nothing to do")
    return out


def status_lines(cfg: Config, sd: Path, now: datetime) -> list[str]:
    """``dragonos waker status``'s proactive lines."""
    pc = cfg.waker.proactive
    state = load_state(sd)
    out = [f"proactive: {'on' if pc.enabled else 'off'} (daily check {pc.check_at}, last "
           f"{state.get('daily_date') or 'never'}; auto_answer {'on' if pc.auto_answer else 'off'})"]
    if cfg.hubs.map:
        hour, day = ring_counts(sd, now, _local(now, cfg.timezone).date().isoformat())
        retry = state.get("retry") or {}
        out.append(f"hub events ({hubs_inbox_dir(cfg)}): " + "; ".join(
            f"{h} {hour.get(h, 0)}/{pc.hub_event_wakes_per_hour} rings this hour, {day.get(h, 0)}/"
            f"{pc.hub_event_wakes_per_day} today, {len(retry.get(h) or [])} to retry" for h in sorted(cfg.hubs.map)))
    return out


def run(cfg: Config, sd: Path, db: Path, store: Store, cursor: dict, now: datetime, inbox=None) -> list[str]:
    """``plan`` then ``apply``: one waker pass's proactive part. An exception leaves ``proactive.json`` (and so the
    hub-event cursor) as it was."""
    return apply(cfg, sd, store, plan(cfg, sd, db, store, cursor, now), now, inbox)
