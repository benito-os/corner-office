"""Actionable alerts (v0.15.0): every alert can at least be ignored or investigated.

An alert is a ``flag`` from a box routine (source ``box-routine``: failures, silent routines, health checks, what an
``ITEMS=yes`` routine files) or a status/summary flag of the Dragon waker (``dragon-waker``), or any flag whose
``extra.alert`` is true. ``extra.alert: false`` opts a flag out. Every live alert carries at least:

- **Investigate** (recommended): a bounded, read-only Claude run on the box (``dragonos.investigate``) writes a plain
  finding back to the card, with new options (``Apply fix: ...`` when a concrete fix exists, ``Hand to laptop
  session``, ``Ignore``);
- **Ignore 24 h**: closes the card and mutes the same alert key for ``MUTE_HOURS``: a producer that would file a new
  card for that key inside the window does not (``is_muted``).

An acknowledge-only option ("Seen", "OK") becomes Ignore; any other option a routine gave its item stays, after these
two. Producers call ``actionable`` when they file; serve's sweep calls ``upgrade_live`` for older live items, so
every alert gets the options whoever filed it. Pure helpers plus small store reads/writes; no network, no model.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from dragonos.store.items import Item, Option

INVESTIGATE = "investigate"
IGNORE = "ignore"
APPLY = "apply-fix"
HAND = "hand-laptop"
ACTIONS = frozenset({INVESTIGATE, IGNORE, APPLY, HAND})
ACK_IDS = frozenset({"seen", "ok"})
MUTE_HOURS = 24
OPTIONS_MAX = 6

ROUTINE_SOURCE = "box-routine"   # dragonos_routines.report.SOURCE (an earlier version)
WAKER_SOURCE = "dragon-waker"    # dragonos.waker.SOURCE (not imported: the waker imports this module)
ALERT_SOURCES = (ROUTINE_SOURCE, WAKER_SOURCE)
NEVER_SOURCES = ("laptop", "brief", "tv")   # laptop questions, the Morning brief card, TV drafts
LIVE = ("open", "needs-owner", "in-progress", "blocked")

INVESTIGATION = "investigation"   # extra key: {state: queued|running|done|failed, ...}
MUTE = "alert_mute"               # extra key on an ignored alert: {key, until}
HANDED = "handed_to"              # extra key: the task item a hand-off or fix started


def investigate_option() -> Option:
    return Option(INVESTIGATE, "Investigate", recommended=True)


def ignore_option(recommended: bool = False) -> Option:
    return Option(IGNORE, f"Ignore {MUTE_HOURS} h", recommended=recommended)


def _extra(item: Item) -> dict:
    return item.extra if isinstance(item.extra, dict) else {}


def is_alert(item: Item) -> bool:
    """True for a flag a box routine or the waker filed (a waker flag only while it is summary-shaped: at most one
    option, or options that are all alert actions), or any flag with ``extra.alert`` true; never a laptop question,
    the brief card or a TV draft, and never a flag with ``extra.alert`` false."""
    if item.kind != "flag" or item.source in NEVER_SOURCES:
        return False
    flag = _extra(item).get("alert")
    if flag is False:
        return False
    if flag is True or item.source == ROUTINE_SOURCE:
        return True
    if item.source == WAKER_SOURCE:
        ids = [o.id for o in item.options or []]
        return len(ids) <= 1 or all(i in ACTIONS or i in ACK_IDS for i in ids) or INVESTIGATION in _extra(item)
    return False


def actionable(options: list[Option] | tuple[Option, ...] | None) -> list[Option]:
    """``[Investigate (recommended), Ignore 24 h]`` followed by the item's own options that are not acknowledge-only
    and not alert actions (their ``recommended`` cleared: Investigate is the one recommended option), at most
    ``OPTIONS_MAX``."""
    rest = [Option(o.id, o.label, False) for o in options or []
            if o.id not in ACTIONS and o.id not in ACK_IDS]
    return [investigate_option(), ignore_option(), *rest][:OPTIONS_MAX]


def _sig(options) -> list[tuple]:
    return [(o.id, o.label, bool(o.recommended)) for o in options or []]


def needs_upgrade(item: Item) -> bool:
    """A live ``needs-owner`` alert without its alert options (and no investigation on it: a finding sets its own)."""
    if item.state != "needs-owner" or not is_alert(item) or INVESTIGATION in _extra(item):
        return False
    return _sig(item.options) != _sig(actionable(item.options))


def upgrade_live(store) -> list[str]:
    """Give every live alert its options (``needs_upgrade``), without touching ``updated`` (a card rewrite, not a
    decision change: an answer in flight stays valid). The ids changed."""
    out = []
    for it in store.list_items(state="needs-owner"):
        if not needs_upgrade(it):
            continue
        it.options = actionable(it.options)
        try:
            store.save(it, touch=False)
        except Exception:  # noqa: BLE001 - the next sweep tries again
            continue
        out.append(it.id)
    return out


# -- keys and mutes ------------------------------------------------------------------------------------------------

def alert_key(item: Item) -> str:
    """The key a mute covers: ``box-routine:<routine>:<key>``, ``dragon-waker:<waker_key>``, else
    ``<source>:t:<title hash>``."""
    extra = _extra(item)
    for name in ("routine_key", "waker_key", "alert_key"):
        val = extra.get(name)
        if isinstance(val, str) and val:
            return f"{item.source or ''}:{val}"
    digest = hashlib.sha256((item.title or "").encode("utf-8")).hexdigest()[:16]
    return f"{item.source or ''}:t:{digest}"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: object) -> datetime | None:
    if not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def mute_fields(item: Item, now: datetime | None = None) -> dict:
    """The ``extra`` fields an Ignore answer writes on the item: ``{alert_mute: {key, until}}``."""
    now = now or datetime.now(timezone.utc)
    return {MUTE: {"key": alert_key(item), "until": _iso(now + timedelta(hours=MUTE_HOURS))}}


def muting_item(store, key: str, now: datetime | None = None, *, major: bool = False) -> Item | None:
    """The ignored item whose mute on ``key`` runs longest past ``now``, or None when ``key`` is not muted. Read from
    the ignored items' ``extra.alert_mute`` (the store holds the mute, so every producer process sees it). A ``major``
    filing is muted only by an ignored major card: ignoring a minor card never hides a worse one (review 0.15.0)."""
    now = now or datetime.now(timezone.utc)
    best, best_until = None, None
    for it in store.items_with_extra(MUTE):
        m = _extra(it).get(MUTE)
        if not isinstance(m, dict) or m.get("key") != key or (major and not it.major):
            continue
        until = _parse(m.get("until"))
        if until is not None and until > now and (best_until is None or until > best_until):
            best, best_until = it, until
    return best


def muted_until(store, key: str, now: datetime | None = None, *, major: bool = False) -> datetime | None:
    """When the mute on ``key`` ends, or None when it is not muted."""
    it = muting_item(store, key, now, major=major)
    return _parse(_extra(it)[MUTE].get("until")) if it is not None else None


def is_muted(store, key: str, now: datetime | None = None, *, major: bool = False) -> bool:
    return muted_until(store, key, now, major=major) is not None


def is_running(item: Item) -> bool:
    inv = _extra(item).get(INVESTIGATION)
    return isinstance(inv, dict) and inv.get("state") in ("queued", "running")


def keep_card(item: Item) -> bool:
    """A producer's update must not rewrite this item's title, body or options: an investigation is queued, running
    or wrote its finding (the producer keeps its newer text in ``extra.alert_update`` instead)."""
    return isinstance(_extra(item).get(INVESTIGATION), dict)


QUEUED_STALE_MIN = 15    # a queued investigation no pass picked up (units off, no token, broken venv)
RUNNING_STALE_MIN = 30   # a running one whose pass died (the unit's TimeoutStartSec is 20 min)


def release_stale(store, now: datetime | None = None) -> list[str]:
    """Serve's sweep (review 0.15.0 I-3): an alert stuck "Investigating…" goes back to the owner with Investigate and
    Ignore and says why, so a dead or missing investigator never hides an alert. The ids released."""
    now = now or datetime.now(timezone.utc)
    out = []
    for it in store.items_with_extra(INVESTIGATION):
        inv = _extra(it).get(INVESTIGATION)
        if it.state != "in-progress" or not isinstance(inv, dict):
            continue
        state = inv.get("state")
        since = _parse(inv.get("started") if state == "running" else inv.get("requested"))
        limit = RUNNING_STALE_MIN if state == "running" else QUEUED_STALE_MIN
        if state not in ("queued", "running") or since is None or now - since < timedelta(minutes=limit):
            continue
        why = ("the investigation did not finish" if state == "running"
               else "no investigator picked it up (is dragon-investigate on?)")
        inv = {**inv, "state": "failed", "error": why, "finished": _iso(now)}
        inv.pop("finding", None)
        it.extra = {**_extra(it), INVESTIGATION: inv}
        it.options = [investigate_option(), ignore_option()]
        it.body = f"Investigation failed: {why}\n\n{inv.get('alert_body') or ''}".rstrip()
        try:
            store.save(it)
            store.transition(it.id, "needs-owner", by="dragonos", note=f"investigate: {why}",
                             expect_state="in-progress")
        except Exception:  # noqa: BLE001 - the investigator or the owner moved it; the next sweep looks again
            continue
        out.append(it.id)
    return out


def expire(store, days: int, now: datetime | None = None) -> list[str]:
    """Serve's sweep: a needs-owner alert not re-raised (its ``updated`` unchanged) for ``days`` (config
    ``alert_expire_days``; 0 = off) is dropped with a ledger note; nothing is deleted. A producer that still sees the
    problem rewrites its card (the count restarts) or files a new one. An alert under investigation (``in-progress``)
    or any other state stays. The ids dropped."""
    if days <= 0:
        return []
    now = now or datetime.now(timezone.utc)
    out = []
    for it in store.list_items(state="needs-owner"):
        if not is_alert(it):
            continue
        since = _parse(it.updated)
        if since is None or now - since < timedelta(days=days):
            continue
        try:
            store.transition(it.id, "dropped", by="dragonos", expect_state="needs-owner",
                             note=f"alert expired: not re-raised in {days} days (alert_expire_days)")
        except Exception:  # noqa: BLE001 - the owner or a producer moved it; the next sweep looks again
            continue
        out.append(it.id)
    return out
