"""The merge-card rule, run before each brief.

The rule: "Before each brief, check every PR on an open merge card. Drop PRs that are merged
or closed; close the card when none is left. If a newer card names the same PR, keep it only on the newer card."

A merge card is a live waker card (source ``dragon-waker``) with the ``merge-on-github`` option. Its PRs are its
``extra.refs`` (GitHub adapter item ids, ``GH-<name>-<number>@<sha7>``, one PR whatever the head) or, for a work
run's card, the PR URL in its ``waker_key`` (``pr:<url>``). The PR state is read live from GitHub (the GitHub
adapter's token): the store's own GitHub items cannot tell "merged" from "superseded by a new push".

Fail safe: a card is changed only when every PR it names has a known state. A card whose refs do not all name a
PR, a repo the adapter does not know, a read GitHub refused or did not answer, or no token at all: the card stays
exactly as it is. A card left with no PR is moved to ``done`` by ``dragonos`` with no answer: the ledger says it
closed because its PRs are done (never an owner answer), and no option's action runs. A card that keeps some PRs
gets its ``extra.refs`` cut to them and ``extra.merge_prs`` for the brief; ``updated`` is kept (``set_extra``), so a
desk answer under way stays valid. Every write checks the card is unchanged since it was read: an answer that
lands meanwhile wins.
"""
from __future__ import annotations

import datetime as _dt
import logging
import re
from collections.abc import Callable, Iterable

from dragonos.adapters.github_api import quote_repo, read_parallel, read_token
from dragonos.store.items import Item
from dragonos.store.store import Conflict, Store
from dragonos.waker import SOURCE as WAKER_SOURCE

log = logging.getLogger("dragonos.merge_cards")

MERGE_OPTION = "merge-on-github"
LIVE = ("open", "needs-owner", "in-progress", "blocked")   # dragonos.waker.cards.LIVE
EXTRA_KEY = "merge_prs"
CLOSED_PRS_DONE = "prs-done"
BRIEF_CLOSED = "closed by dragonos: its PRs are done (not you)"   # dragonos.brief.MERGE_DONE
BRIEF_MOVED = "closed by dragonos: its PRs are done or on a newer card (not you)"   # dragonos.brief.MERGE_MOVED
MOVED = "on newer card"
BY = "dragonos"
READ_BUDGET_S = 20.0
GITHUB_ADAPTER = "dragonos.adapters.github"   # dragonos.config.GITHUB_ADAPTER
DEFAULT_API = "https://api.github.com"

_REF_RE = re.compile(r"[A-Z][A-Z0-9]{0,7}-(.+)-([0-9]+)@[0-9a-f]{7}")
_URL_RE = re.compile(r"pr:https://github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/([0-9]+)")
_DONE = {"merged": "merged", "closed": "closed unmerged"}

PR = tuple[str, int]   # ("owner/name", number)
Reader = Callable[[list[PR]], dict]


def _label(pr: PR) -> str:
    return f"{pr[0].split('/', 1)[1]} #{pr[1]}"


def _key(pr: PR) -> tuple[str, int]:
    return pr[0].lower(), pr[1]


def is_merge_card(it: Item) -> bool:
    return it.source == WAKER_SOURCE and it.state in LIVE and any(o.id == MERGE_OPTION for o in it.options)


def _repo_of(store: Store, ref: str, name: str, repos: Iterable[str]) -> str | None:
    """The ``owner/name`` a GitHub item id names: the item's own record, else the one adapter repo of that name."""
    try:
        facts = store.get(ref).extra.get("github")
    except KeyError:
        facts = None
    repo = facts.get("repo") if isinstance(facts, dict) else None
    if isinstance(repo, str) and repo.count("/") == 1 and repo.split("/", 1)[1] == name:
        return repo
    named = {r for r in repos if isinstance(r, str) and r.count("/") == 1 and r.split("/", 1)[1].lower() == name.lower()}
    return named.pop() if len(named) == 1 else None


def card_prs(store: Store, it: Item, repos: Iterable[str] = ()) -> list[tuple[str | None, PR]] | None:
    """``[(ref or None, pr), ...]`` the card names, or None when any of it is not a PR this can read (card kept)."""
    extra = it.extra if isinstance(it.extra, dict) else {}
    refs = extra.get("refs")
    out: list[tuple[str | None, PR]] = []
    if isinstance(refs, list) and refs:
        for ref in refs:
            m = _REF_RE.fullmatch(ref) if isinstance(ref, str) else None
            repo = _repo_of(store, ref, m.group(1), repos) if m else None
            if repo is None:
                return None
            out.append((ref, (repo, int(m.group(2)))))
        return out
    m = _URL_RE.fullmatch(str(extra.get("waker_key") or ""))
    return [(None, (m.group(1), int(m.group(2))))] if m else None


def _plan(cards: list[tuple[Item, list]], states: dict) -> list[tuple[Item, list, list[str], list[str]]]:
    """``(card, kept, open labels, dropped notes)`` for each card that changes, by the rule (pure)."""
    newest: dict[tuple[str, int], tuple[str, str]] = {}
    for it, prs in cards:
        for _ref, pr in prs:
            k, mine = _key(pr), (it.created or "", it.id)
            if k not in newest or mine > newest[k]:
                newest[k] = mine
    known = {_key(pr): v for pr, v in states.items()}
    out = []
    for it, prs in cards:
        if any(known.get(_key(pr)) not in ("open", "merged", "closed") for _ref, pr in prs):
            continue   # fail safe: one unknown PR keeps the whole card as it is
        kept, dropped = [], []
        for ref, pr in prs:
            state, owner = known[_key(pr)], newest[_key(pr)][1]
            if state in _DONE:
                dropped.append(f"{_label(pr)} {_DONE[state]}")
            elif owner != it.id:
                dropped.append(f"{_label(pr)} {MOVED} {owner}")
            else:
                kept.append((ref, pr))
        if dropped:
            out.append((it, kept, [_label(pr) for _ref, pr in kept], dropped))
    return out


def sweep(store: Store, read: Reader, *, repos: Iterable[str] = (), now: _dt.datetime | None = None) -> list[str]:
    """Apply the rule to every open merge card; one line per card changed. ``read`` maps PRs to "open", "merged",
    "closed" or None (unknown); it is called once, with no store lock held. Never raises for a failed read."""
    repos = list(repos)
    cards = []
    for it in store.list_items():
        if is_merge_card(it):
            prs = card_prs(store, it, repos)
            if prs:
                cards.append((it, prs))
    if not cards:
        return []
    wanted = sorted({pr for _it, prs in cards for _ref, pr in prs})
    try:
        states = read(wanted)
    except Exception as e:  # noqa: BLE001 - GitHub not read: every card stays
        log.warning("merge cards: GitHub not read: %s", e)
        return []
    states = states if isinstance(states, dict) else {}
    stamp = (now or _dt.datetime.now(_dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = []
    for it, kept, open_labels, dropped in _plan(cards, states):
        line = _apply(store, it, kept, open_labels, dropped, stamp)
        if line:
            lines.append(line)
    return lines


def _apply(store: Store, it: Item, kept: list, open_labels: list[str], dropped: list[str], stamp: str) -> str:
    seen_extra = dict(it.extra) if isinstance(it.extra, dict) else {}
    mark = {"open": open_labels, "dropped": dropped, "checked": stamp,
            **({} if kept else {"closed": CLOSED_PRS_DONE})}
    fields: dict = {EXTRA_KEY: mark}
    if isinstance(seen_extra.get("refs"), list) and seen_extra["refs"]:
        fields["refs"] = [ref for ref, _pr in kept] or None
    note = ("merge cards: dropped " + ", ".join(dropped)
            + (f"; still open: {', '.join(open_labels)}" if open_labels else ""))

    def unchanged(extra: dict):
        if extra.get("refs") != seen_extra.get("refs") or extra.get("waker_key") != seen_extra.get("waker_key"):
            return None   # rewritten since the read: leave it for the next brief
        return fields, note
    try:
        current = store.get(it.id)
        if current.state != it.state or current.updated != it.updated:
            return ""
        store.set_extra(it.id, {}, by=BY, merge=unchanged)
        if store.get(it.id).extra.get(EXTRA_KEY) != mark:
            return ""
        if kept:
            return f"card {it.id}: dropped {', '.join(dropped)}; still open: {', '.join(open_labels)}"
        why = "its PRs are done or on a newer card" if any(MOVED in d for d in dropped) else "its PRs are done"
        store.transition(it.id, "done", by=BY, expect_state=it.state, expect_updated=it.updated,
                         note=f"closed: {why} ({', '.join(dropped)}); not an owner answer")
    except (Conflict, KeyError):
        return ""
    return f"card {it.id} closed: {why} ({', '.join(dropped)})"


# -- the GitHub read and the brief's hook ---------------------------------------------------------------------------

def pr_state(gh, repo: str, number: int) -> str | None:
    """"merged", "closed", "open" or None (anything else, or a failed read)."""
    try:
        pr = gh.get(f"/repos/{quote_repo(repo)}/pulls/{int(number)}")
    except Exception:  # noqa: BLE001 - unknown
        return None
    if not isinstance(pr, dict):
        return None
    if pr.get("merged") is True or (pr.get("state") == "closed" and pr.get("merged_at")):
        return "merged"
    return pr.get("state") if pr.get("state") in ("open", "closed") else None


def _github_spec(cfg):
    return next((a for a in (getattr(cfg, "adapters", None) or []) if a.module == GITHUB_ADAPTER), None)


def reader_for(cfg) -> tuple[Reader, list[str]] | None:
    """The live PR reader and the adapter's repos, or None (no GitHub adapter, no token)."""
    spec = _github_spec(cfg)
    options = spec.options if spec is not None and isinstance(spec.options, dict) else {}
    token_file, api = options.get("token_file"), options.get("api") or DEFAULT_API
    token = read_token(token_file) if isinstance(token_file, str) and token_file else None
    if not token:
        return None
    repos = [r for r in options.get("repos") or [] if isinstance(r, str)]

    def read(prs: list[PR]) -> dict:
        got = read_parallel(api, token, {pr: (lambda gh, p=pr: pr_state(gh, *p)) for pr in prs},
                            budget=READ_BUDGET_S)
        return {pr: (v if isinstance(v, str) else None) for pr, v in got.items()}
    return read, repos


def check_before_brief(store: Store, cfg) -> list[str]:
    """The rule, run by every brief writer first; never raises, never blocks the brief past ``READ_BUDGET_S``."""
    try:
        found = reader_for(cfg)
        if found is None:
            return []
        read, repos = found
        lines = sweep(store, read, repos=repos)
    except Exception as e:  # noqa: BLE001 - the brief goes on with the cards as they are
        log.warning("merge cards: rule skipped: %s", e)
        return []
    for line in lines:
        log.info("merge cards: %s", line)
    return lines


