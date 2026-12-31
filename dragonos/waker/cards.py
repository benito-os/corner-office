"""The waker's cards: source ``dragon-waker``, ids ``DW-<n>``, idempotent by ``extra.waker_key`` while live."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from dragonos import alerts
from dragonos.store.items import Item, Option
from dragonos.store.store import Conflict, Store

from dragonos.waker import BY, PREFIX, SOURCE, TV_LABEL

LIVE = ("open", "needs-owner", "in-progress", "blocked")
KINDS = ("flag", "ask", "approval")
OPTION_ID_RE = re.compile(r"[a-z0-9_-]{1,32}")
TITLE_MAX = 200
BODY_MAX = 4000
SEEN = (Option("seen", "Seen", recommended=True),)

_SECRET_PATTERNS = (
    (re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)(\s*[:=]\s*)\S+"), r"\1\2***"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "***"),
    (re.compile(r"(?i)(bearer\s+)\S+"), r"\1***"),
)


_PATH_PATTERNS = (
    (re.compile(r"(?<![\w./:~-])/(?:home|root|etc|opt|var|tmp|srv|mnt|usr|run)(?:/[^\s'\"`)\]>,;]*)?"), "<path>"),
    (re.compile(r"(?<![\w])[A-Za-z]:[\\/][^\s'\"`)\]>,;]*"), "<path>"),
)


def redact(text: str) -> str:
    for pat, rep in _SECRET_PATTERNS:
        text = pat.sub(rep, text)
    return text


def redact_paths(text: str) -> str:
    """Absolute POSIX paths under the system roots and Windows drive paths become ``<path>``."""
    for pat, rep in _PATH_PATTERNS:
        text = pat.sub(rep, text)
    return text


def clip(text: object, n: int) -> str:
    text = text if isinstance(text, str) else ""
    return text if len(text) <= n else text[: n - 1] + "…"


def live_cards(store: Store, key: str) -> list[Item]:
    return [it for it in store.items_with_extra("waker_key")
            if it.source == SOURCE and it.extra.get("waker_key") == key and it.state in LIVE]


def upsert(store: Store, key: str, *, title: str, body: str = "", kind: str = "flag",
           options: list[Option] | tuple[Option, ...] | None = None, project: str | None = None,
           major: bool = False, refs: list[str] | None = None) -> Item:
    """File the card for ``key``, or rewrite the live one (no new push when nothing changed). ``refs`` (v0.14.5):
    the store item ids the card is about, kept in ``extra.refs`` for ``close_resolved_cards``."""
    title = clip(redact_paths(redact(title)), TITLE_MAX)
    body = clip(redact_paths(redact(body)), BODY_MAX)
    options = list(options or SEEN)
    if kind == "flag" and len(options) <= 1:   # v0.15.0: a status or summary flag is an alert (Investigate, Ignore)
        options = alerts.actionable(options)
    for it in live_cards(store, key):
        if alerts.keep_card(it):   # v0.15.0: an investigation owns the card's text and options now
            if (it.extra.get("alert_update") or {}).get("body") != body:
                it.extra["alert_update"] = {"title": title, "body": body}
                store.save(it, touch=False)
            return it
        changed = (it.title, it.body, [(o.id, o.label, o.recommended) for o in it.options]) != \
            (title, body, [(o.id, o.label, o.recommended) for o in options])
        if changed:
            it.title, it.body, it.options = title, body, options
        if refs and it.extra.get("refs") != list(refs):
            it.extra["refs"] = list(refs)
            changed = True
        if changed:
            store.save(it)
        return it
    if kind == "flag":
        muted = alerts.muting_item(store, f"{SOURCE}:{key}", major=bool(major))
        if muted is not None:   # v0.15.0: the owner ignored this alert key; the ignored card stands for it
            return muted
    if project:
        try:
            store.get_project(project)
        except KeyError:
            project = None
    item = Item(id=store.next_id(PREFIX), kind=kind if kind in KINDS else "flag", state="needs-owner",
                title=title, body=body, project=project or None, source=SOURCE, major=bool(major),
                options=options, extra={"waker_key": key, "tv_label": TV_LABEL,
                                        **({"refs": list(refs)} if refs else {})})
    store.save(item)
    return item


# -- PR guard: a card about a GitHub PR whose adapter item is finished is stale ---------------------------------

GH_SOURCE = "github"   # dragonos.adapters.github.SOURCE (not imported: the adapter pulls in the desk)
# A PR number only as "PR #31", "PR 31", "pull/31" or "<repo>#31": a bare "#3" is a step or an issue (review 0.14.4).
_PR_NUM_RE = re.compile(r"(?i)(?:\bPR\s*#?\s*|\bpull/|(?<=[\w.-])#)(\d{1,7})\b")
# Only a card that asks to act on the PR (merge, land, approve, review it) is stale once the PR is finished; a
# follow-up ("PR #31 merged: deploy?") is not (review 0.14.4: the guard must not drop good cards).
_ACT_RE = re.compile(r"(?i)\b(merge|land|approve|review)\b")


def _finished(it: Item) -> bool:
    """The adapter item ended on GitHub: ``done`` (merged), or ``dropped`` by the adapter (closed, superseded), not
    by an owner answer (an owner "no" leaves the PR open on GitHub)."""
    return it.state == "done" or (it.state == "dropped" and not it.answer)


def _pr_items(store: Store) -> dict[tuple[str, int], list[Item]]:
    """GitHub-adapter items by (lower-case repo name, PR number); every head sha of a PR in one list."""
    out: dict[tuple[str, int], list[Item]] = {}
    for it in store.items_with_extra("github"):
        facts = it.extra.get("github") if isinstance(it.extra, dict) else None
        if it.source != GH_SOURCE or not isinstance(facts, dict):
            continue
        repo, number = facts.get("repo"), facts.get("number")
        if not isinstance(repo, str) or "/" not in repo or not isinstance(number, int):
            continue
        out.setdefault((repo.split("/", 1)[1].lower(), number), []).append(it)
    return out


def _names(low: str, name: str) -> bool:
    return re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-])", low) is not None


def finished_pr(store: Store, title: str, body: str = "", project: str | None = None,
                prs: dict | None = None) -> Item | None:
    """The GitHub-adapter item of a finished PR that the card asks to act on, else None.

    The card's title asks to merge, land, approve or review; the text names the PR (``PR #31``, ``pull/31``,
    ``Tidepool#31``) and its repo: by name when the text names any known repo (then only that one), else by the
    card's ``project`` being the adapter item's project. The PR is finished when every item of it (every head) ended
    on GitHub (``_finished``). Unknown PRs are never refused."""
    if not _ACT_RE.search(title or ""):
        return None
    text = f"{title}\n{body}"
    numbers = {int(n) for n in _PR_NUM_RE.findall(text)}
    if not numbers:
        return None
    prs = _pr_items(store) if prs is None else prs
    low = text.lower()
    named = {name for (name, _n) in prs if _names(low, name)}
    for (name, number), items in prs.items():
        if number not in numbers:
            continue
        if named:
            if name not in named:
                continue
        elif not (project and any(it.project == project for it in items)):
            continue
        if all(_finished(it) for it in items):
            return max(items, key=lambda it: it.updated)
    return None


def close_finished_pr_cards(store: Store) -> list[str]:
    """Drop every live waker card that names a finished PR (a ledger line each); the lines for the wake."""
    prs = _pr_items(store)
    if not prs:
        return []
    out = []
    for it in store.list_items():
        if it.source != SOURCE or it.state not in LIVE or not isinstance(it.extra, dict) \
                or not it.extra.get("waker_key"):
            continue
        pr = finished_pr(store, it.title, it.body, it.project, prs)
        if pr is None:
            continue
        try:
            store.transition(it.id, "dropped", by=BY, expect_state=it.state,
                             note=f"stale: {pr.id} is already {pr.state}")
        except (Conflict, KeyError):
            continue
        out.append(f"card {it.id} dropped: {pr.id} already {pr.state}")
    return out


# -- resolved guard (v0.14.5): a card about store items that have all closed is stale ------------------------------

REF_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d{1,6}\b")
REFS_MAX = 20
FINISHED = ("done", "dropped")
MODEL_KEY = "t:"   # the triage's own cards (wake._act); status cards (fail, pause, cap, work) close only with refs


def _ref_ok(store: Store, ref: str, self_id: str | None) -> bool:
    """A card may reference ``ref``: it names a store item that is not the card itself and not a waker card."""
    if ref == self_id or ref.startswith(PREFIX + "-"):
        return False
    try:
        it = store.get(ref)
    except KeyError:
        return False
    return it.source != SOURCE


def clean_refs(store: Store, refs: list[str] | None, self_id: str | None = None) -> list[str]:
    """``refs`` kept to existing, non-waker store items (order kept, no repeats, at most ``REFS_MAX``)."""
    out: list[str] = []
    for ref in refs or []:
        if isinstance(ref, str) and ref not in out and _ref_ok(store, ref, self_id):
            out.append(ref)
    return out[:REFS_MAX]


def parse_refs(store: Store, text: str, self_id: str | None = None) -> list[str]:
    """The store item ids named in ``text`` (``RTN-9``), kept as ``clean_refs`` keeps them."""
    return clean_refs(store, REF_RE.findall(text or ""), self_id)


def card_refs(store: Store, it: Item) -> list[str]:
    """``extra.refs`` when the card has them, else the ids parsed from its title and body (cards filed before
    0.14.5)."""
    refs = it.extra.get("refs") if isinstance(it.extra, dict) else None
    if isinstance(refs, list):
        return [r for r in refs if isinstance(r, str)]
    if not summary_shaped(it.kind, it.options):
        return []
    return parse_refs(store, f"{it.title}\n{it.body}", it.id)


def summary_shaped(kind: str, options) -> bool:
    """A flag with at most one option (the waker's "Seen"): the only card whose text ids may stand for its refs
    (review 0.14.5: an ask or approval that mentions a closed item is still a live decision)."""
    if kind != "flag":
        return False
    ids = [o.get("id") if isinstance(o, dict) else getattr(o, "id", None) for o in options or []]
    # v0.15.0: the alert pair (Investigate, Ignore) a summary flag now carries is still summary-shaped
    return len(ids) <= 1 or all(i in alerts.ACTIONS or i in alerts.ACK_IDS for i in ids)


def all_finished(store: Store, refs: list[str]) -> bool:
    """True when ``refs`` is non-empty and every id names a store item that is done or dropped (unknown: False)."""
    if not refs:
        return False
    for ref in refs:
        try:
            if store.get(ref).state not in FINISHED:
                return False
        except KeyError:
            return False
    return True


def close_resolved_cards(store: Store) -> list[str]:
    """Close (``done``) every live waker card whose referenced items have all closed; the lines for the wake. A card
    without ``extra.refs`` is read for ids only when the triage filed it (key ``t:``)."""
    out = []
    for it in store.items_with_extra("waker_key"):
        extra = it.extra if isinstance(it.extra, dict) else {}
        key = extra.get("waker_key")
        if it.source != SOURCE or it.state not in LIVE or not isinstance(key, str) or not key:
            continue
        if not key.startswith(MODEL_KEY) and not isinstance(extra.get("refs"), list):
            continue
        refs = card_refs(store, it)
        if not all_finished(store, refs):
            continue
        try:
            store.transition(it.id, "done", by=BY, expect_state=it.state,
                             note=f"underlying items closed: {', '.join(refs)}")
        except (Conflict, KeyError):
            continue
        out.append(f"card {it.id} done: {', '.join(refs)} closed")
    return out


# -- desk noise: copies, rewordings and cards that never close ------------------------------------------

ASKING_SOURCES = ("decision-queue", "github")   # dragonos.adapters.decision_queue.SOURCE, GH_SOURCE
PAUSE_KEY = "paused"   # wake.PAUSE_KEY: closing it unanswered would resume the waker, so it never ages out


def asks_owner(it: Item) -> bool:
    """``it`` is itself a question waiting on the owner: needs-owner and an ask, an approval, a decision-queue line or
    a ready PR. A routine alert is not (a waker summary of alerts stays allowed)."""
    return it.state == "needs-owner" and (it.kind in ("ask", "approval") or it.source in ASKING_SOURCES)


def waiting_copy(store: Store, refs: list[str]) -> list[str]:
    """``refs`` when it is non-empty and every one names a question already waiting on the owner (``asks_owner``):
    a card about them would only ask the same question twice. Else []."""
    if not refs:
        return []
    for ref in refs:
        try:
            if not asks_owner(store.get(ref)):
                return []
        except KeyError:
            return []
    return list(refs)


def key_for_refs(store: Store, refs: list[str]) -> str | None:
    """The key of the live triage card (key ``t:``) about any of ``refs``, else None: a reworded card about the same
    items rewrites that card instead of filing a second one."""
    if not refs:
        return None
    want = set(refs)
    for it in store.items_with_extra("waker_key"):
        key = it.extra.get("waker_key") if isinstance(it.extra, dict) else None
        have = it.extra.get("refs") if isinstance(it.extra, dict) else None
        if it.source == SOURCE and it.state in LIVE and isinstance(key, str) and key.startswith(MODEL_KEY) \
                and isinstance(have, list) and want & set(have):
            return key
    return None


def _parse_ts(s: object) -> datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def age_out(store: Store, days: int, now: datetime) -> list[str]:
    """Drop every live waker card with no refs (nothing can close it) that has not changed for ``days`` (config
    ``waker.card_max_age_days``; 0 = off); a ledger note each. The pause card and a card under investigation stay.
    A producer that still has something to say rewrites (or refiles) its card, which restarts the count."""
    if days <= 0:
        return []
    out = []
    for it in store.items_with_extra("waker_key"):
        extra = it.extra if isinstance(it.extra, dict) else {}
        key = extra.get("waker_key")
        if it.source != SOURCE or it.state not in ("open", "needs-owner") or not isinstance(key, str) \
                or key == PAUSE_KEY or alerts.is_running(it) or card_refs(store, it):
            continue
        since = _parse_ts(it.updated)
        if since is None or now - since < timedelta(days=days):
            continue
        try:
            store.transition(it.id, "dropped", by=BY, expect_state=it.state,
                             note=f"aged out: no refs and no change in {days} days (waker.card_max_age_days)")
        except (Conflict, KeyError):
            continue
        out.append(f"card {it.id} dropped: no change in {days} days")
    return out


def close(store: Store, key: str, note: str) -> int:
    n = 0
    for it in live_cards(store, key):
        try:
            store.transition(it.id, "done", by=BY, note=note, expect_state=it.state)
            n += 1
        except (Conflict, KeyError):
            continue
    return n
