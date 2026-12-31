"""GitHub adapter (Plan 5a): open pull requests as ``task`` items an owner answer merges or closes.

Name it in ``config.yml``::

    adapters:
      - module: dragonos.adapters.github
        options:
          repos: [owner/name, ...]          # required
          token_file: /path/to/pr-token     # required; read at fetch / follow-up time, never logged or stored
          # api: https://api.github.com
          # project_map: {owner/name: project-slug}
          # item_prefix: GH                 # [A-Z][A-Z0-9]{0,7}
          # merge_method: merge             # merge | squash | rebase; merge keeps per-commit authorship

``fetch`` reads every repo's open PRs (and the 50 most recently updated closed ones) outside the desk lock;
``import_items`` reconciles the items: id ``<prefix>-<name>-<number>@<head sha7>``, so a new push is a new item
and an answered one stays as history. ``on_answer`` only marks the item pending; ``follow_up`` merges (with
``sha`` = the head the owner saw) or closes on GitHub, and on a failure puts the item back to ``needs-owner``
with the failure as the card's why.

A token GitHub refuses (401 or 403) is recorded in ``<config dir>/github-token-state.json`` (``TOKEN_STATE``:
the first refusal's time and the status, never the token) and ``dragonos status`` prints
``github: token refused since <time>`` (``status_line``); the next successful API call deletes the file.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import re
from pathlib import Path

from dragonos import config as cfgmod
from dragonos.adapters.github_api import (GitHubAPI, GitHubError, quote_repo, read_parallel, read_token, repo_pushed_at,
                                          snapshot, worker_refs, WORKER_REFS_MAX)
from dragonos.adapters.plugin import ImportCounts
from dragonos.cards import trim
from dragonos.planner import COMMIT_PREFIX, commit_note
from dragonos.desk.devices import write_private
from dragonos.store.items import Item, Option
from dragonos.store.store import Conflict

log = logging.getLogger("dragonos.adapters")

SOURCE = "github"
TV_LABEL = "GITHUB"
ITEM_CLASS = "pr"
TITLE_MAX = 90
BY = f"adapter:{SOURCE}"
TOKEN_STATE = "github-token-state.json"   # in config.config_dir()
# v0.18.0 planner: plugin.load_adapters sets options["planner"] to config planner.enabled. Only then does fetch read
# each project_map repo's pushed_at (one GET /repos/<owner>/<name> per mapped repo per import) and import_items
# write a ``github: pushed <owner/name> <time>`` ledger line (key: the project slug) when it moved.
PLANNER_AWARE = True
PUSHED_BUDGET_S = 10.0   # the push reads run together after the PR snapshot and never take longer than this
# Hubs Phase 9 (offload design §4): plugin.load_adapters sets options["worker_refs"] to {hub repo (lower case): its
# hub} (config hubs.map) while config hubs.worker_refs is on, else {}. Only then does fetch read each of those repos'
# worker branches (one GET .../git/matching-refs/heads/worker/<hub>/ per hub repo per import, beside the push reads
# and under the same budget) and import_items write a ``github: worker-ref <owner/name>:<branch> <sha40>`` ledger line (key
# ``hubworkers.<hub>``) for each branch whose sha is not its newest recorded one. A ledger line is no item event and
# no owner row: the waker's triage never wakes on it; the proactive hub events read it (``worker-pushed``).
WORKER_REFS_AWARE = True
WORKER_PREFIX = "github: worker-ref "
WORKER_KEY = "hubworkers."

_LIVE = ("open", "needs-owner")
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_PREFIX_RE = re.compile(r"[A-Z][A-Z0-9]{0,7}")
_LOCAL_HTTP_RE = re.compile(r"http://(127\.0\.0\.1|localhost)(:\d+)?(/|$)")   # a local test server
_MERGE_METHODS = ("merge", "squash", "rebase")
_OPS = ("merge", "close")
_TRANSIENT = ("pending", "failed")   # extra.github keys that are not PR facts
_PENDING_TEXT = {"merge": "merge requested, waiting on GitHub", "close": "close requested, waiting on GitHub"}


# -- options ---------------------------------------------------------------------------------------------

def _options(options: object) -> dict:
    """The checked options with defaults; ``ValueError`` names the bad one."""
    if not isinstance(options, dict):
        raise ValueError("github: options must be a mapping")
    repos = options.get("repos")
    if not isinstance(repos, list) or not repos:
        raise ValueError("github: options.repos must be a non-empty list of owner/name")
    for r in repos:
        if not isinstance(r, str) or not _REPO_RE.fullmatch(r):
            raise ValueError(f"github: options.repos entry {r!r} is not owner/name")
    token_file = options.get("token_file")
    if not isinstance(token_file, str) or not token_file.strip():
        raise ValueError("github: options.token_file is required")
    api = options.get("api", "https://api.github.com")
    if not isinstance(api, str) or not (api.startswith("https://") or _LOCAL_HTTP_RE.match(api)):
        raise ValueError("github: options.api must be an https:// URL (http only for localhost)")
    project_map = options.get("project_map", {}) or {}
    if not isinstance(project_map, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in project_map.items()):
        raise ValueError("github: options.project_map must map owner/name to a project slug")
    prefix = options.get("item_prefix", "GH")
    if not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix):
        raise ValueError(f"github: options.item_prefix must match {_PREFIX_RE.pattern}")
    method = options.get("merge_method", "merge")
    if method not in _MERGE_METHODS:
        raise ValueError(f"github: options.merge_method must be one of {' '.join(_MERGE_METHODS)}")
    refs = options.get("worker_refs") or {}
    if not isinstance(refs, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in refs.items()):
        raise ValueError("github: options.worker_refs must map owner/name to its hub (set by DragonOS)")
    return {"repos": list(repos), "token_file": token_file, "api": api, "project_map": dict(project_map),
            "item_prefix": prefix, "merge_method": method, "planner": options.get("planner") is True,
            "worker_refs": {k.lower(): v for k, v in refs.items()}}


# -- token state (R10) ---------------------------------------------------------------------------------

_REFUSED = (401, 403)


def _token_state_path() -> Path:
    return cfgmod.config_dir() / TOKEN_STATE


def _token_seen(status: int | None) -> None:
    """``status`` 401/403: record the refusal (the first refusal's time is kept); None: an API call
    succeeded, forget any refusal. Other statuses change nothing. Never raises."""
    path = _token_state_path()
    try:
        if status is None:
            path.unlink(missing_ok=True)
            return
        if status not in _REFUSED:
            return
        since = None
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
            since = old.get("refused_since") if isinstance(old, dict) else None
        except (OSError, ValueError):
            pass
        if not isinstance(since, str) or not since:
            since = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        write_private(path, json.dumps({"refused_since": since, "status": int(status)}) + "\n")
    except OSError as e:
        log.warning("github: token state not recorded: %s", e)


def status_line(options: dict) -> str | None:
    """``github: token refused since <time>`` while GitHub refuses the token, else None."""
    path = _token_state_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        since = data.get("refused_since") if isinstance(data, dict) else None
    except (OSError, ValueError):
        since = None
    return f"github: token refused since {since or 'unknown'}"


# -- items -----------------------------------------------------------------------------------------------

def item_id(prefix: str, facts: dict) -> str:
    name = facts["repo"].split("/", 1)[1]
    return f"{prefix}-{name}-{facts['number']}@{facts['head'][:7]}"


def _ready(facts: dict) -> bool:
    """Ready (``needs-owner``) only on known-green checks: ``unknown`` stays ``open`` exactly like ``pending``."""
    return not facts.get("draft") and facts.get("mergeable") is True and facts.get("checks") in ("success", "none")


def _state(facts: dict) -> str:
    return "needs-owner" if _ready(facts) else "open"


def _title(facts: dict) -> str:
    return trim(f"Merge #{facts['number']}? {facts['title']} ({facts['author']})", TITLE_MAX)[0]


CHECKS_UNKNOWN_TEXT = "CI status unknown — check GitHub"


def _checks_line(facts: dict) -> str:
    checks = CHECKS_UNKNOWN_TEXT if facts['checks'] == "unknown" else f"checks {facts['checks']}"
    return f"{checks} · {facts['files']} files · by {facts['author']}"


def _rest(facts: dict) -> str:
    """The body after its first line: the url and the labels."""
    return "\n".join([facts.get("url", ""), "labels: " + (", ".join(facts.get("labels") or []) or "none")])


def _body(facts: dict) -> str:
    return f"{_checks_line(facts)}\n{_rest(facts)}"


def _pure(facts: object) -> dict:
    return {k: v for k, v in facts.items() if k not in _TRANSIENT} if isinstance(facts, dict) else {}


def _suffix(body: str, old_facts: dict) -> str:
    """What was appended after the adapter's text (the orchestrator note): whatever the first line says
    (the checks line, or a failure), the url and labels lines of ``old_facts`` follow it."""
    _, _, remainder = (body or "").partition("\n")
    rest = _rest(old_facts)
    return remainder[len(rest):] if old_facts and remainder.startswith(rest) else ""


def _new_item(facts: dict, opts: dict) -> Item:
    return Item(id=item_id(opts["item_prefix"], facts), kind="task", state=_state(facts), title=_title(facts),
                body=_body(facts), source=SOURCE, klass=ITEM_CLASS,
                project=opts["project_map"].get(facts["repo"]),
                options=[Option("merge", "Merge", recommended=True), Option("close", "Close")],
                extra={"tv_label": TV_LABEL, "github": dict(facts)})


# -- fetch / import --------------------------------------------------------------------------------------

def fetch(options: dict):
    """The PR snapshot of every repo (``github_api.snapshot``), or None when the token file is missing."""
    opts = _options(options)
    token = read_token(opts["token_file"])
    if token is None:
        log.warning("github: token file %s missing; skipped", opts["token_file"])
        return None
    gh = GitHubAPI(opts["api"], token)
    snap = snapshot(gh, opts["repos"])
    _read_extras(opts, token, snap)
    if any(isinstance(v, dict) for v in snap.values()):
        _token_seen(None)
    else:
        refused = next((v.status for v in snap.values()
                        if isinstance(v, GitHubError) and v.status in _REFUSED), None)
        if refused is not None:
            _token_seen(refused)
    return snap


def _read_extras(opts: dict, token: str, snap: dict) -> None:
    """After the PR snapshot, in parallel, all done or dropped after ``PUSHED_BUDGET_S``: v0.18.0 planner, each mapped
    repo's ``pushed_at``; Hubs Phase 9, each hub repo's worker branches (``worker_refs``). A repo whose read failed or
    did not answer in time keeps no value (logged as a warning) and its PR snapshot is used as read."""
    read = [r for r, v in snap.items() if isinstance(v, dict)]
    calls: dict = {}
    if opts["planner"]:
        for repo in read:
            if repo in opts["project_map"]:
                calls[("pushed", repo)] = lambda gh, r=repo: repo_pushed_at(gh, r)
    for repo in read:
        hub = opts["worker_refs"].get(repo.lower())
        if hub:
            calls[("refs", repo)] = lambda gh, r=repo, h=hub: worker_refs(gh, r, h)
    if not calls:
        return
    for (what, repo), value in read_parallel(opts["api"], token, calls, budget=PUSHED_BUDGET_S).items():
        if what == "refs":
            if isinstance(value, Exception):
                log.warning("github: %s worker branches not read: %s", repo, value)
            else:
                snap[repo]["worker_refs"] = value
        elif isinstance(value, Exception):
            log.warning("github: %s last push not read: %s", repo, value)
        elif value is None:
            log.warning("github: %s last push not read: no pushed_at in the answer", repo)
        else:
            snap[repo]["pushed_at"] = value


def worker_note(repo: str, branch: str, sha: str) -> str:
    """The ledger note of a worker branch's head (``proactive`` reads it back)."""
    return f"{WORKER_PREFIX}{repo}:{branch} {sha}"


def _record_worker_refs(store, opts: dict, fetched: dict, by: str) -> None:
    """Hubs Phase 9: one ``github: worker-ref <repo>:<branch> <sha40>`` ledger line by ``by`` (key
    ``hubworkers.<hub>``, the hub named in the branch) per worker branch whose sha is not the newest recorded for that
    branch. One ledger read per import (``ledger_latest(..., per_first_word=True)``, the planner's pattern)."""
    if not opts["worker_refs"]:
        return
    per_repo: dict[str, list[tuple[str, str]]] = {}
    for repo in opts["repos"]:
        snap = fetched.get(repo)
        refs = snap.get("worker_refs") if isinstance(snap, dict) else None
        for branch, sha in refs if isinstance(refs, list) else []:
            per_repo.setdefault(repo, []).append((f"{WORKER_KEY}{branch.split('/')[1]}",
                                                  worker_note(repo, branch, sha)))
    if not per_repo:
        return
    keys = tuple(sorted({k for todo in per_repo.values() for k, _ in todo}))
    recorded = {(r["key"], r["note"]) for r in store.ledger_latest(
        by=by, note_prefix=WORKER_PREFIX, keys=keys, per_first_word=True)}
    for repo, todo in per_repo.items():
        new = [(k, n) for k, n in todo if (k, n) not in recorded]   # re-audit N4: recorded shas never take a place
        if len(new) > WORKER_REFS_MAX:
            _worker_cut(store, repo, new[0][0][len(WORKER_KEY):], len(new) - WORKER_REFS_MAX)
            new = new[:WORKER_REFS_MAX]
        _record_new_worker_refs(store, new, by)


def _worker_cut(store, repo: str, hub: str, cut: int) -> None:
    """Over the per-pass cap: logged, and one Seen-only notice per repo (the waker's ``_file_notice``, deduplicated
    on its key). The rest are recorded on the next pass, since the recorded ones are dropped before the cap."""
    from dragonos.waker.proactive import _file_notice   # the waker's notice; imported here (no cycle at load)
    log.warning("github: %s has %d more worker branches of hub %s than the %d recorded a pass; the rest wait for "
                "the next pass", repo, cut, hub, WORKER_REFS_MAX)
    _file_notice(store, f"worker-refs-cut:{repo.lower()}", f"Worker branches over the pass cap on {repo}",
                 f"{cut} new worker branch heads of hub {hub} were over the {WORKER_REFS_MAX} recorded a pass; they "
                 "are recorded on the next passes, so their wake comes late. Many open worker branches: delete the "
                 "merged ones. This notice is filed once per repo.", None, "worker-refs-cut")


def _record_new_worker_refs(store, new: list[tuple[str, str]], by: str) -> None:
    for key, note in new:
        try:
            store.ledger_free(key, by=by, note=note)
        except ValueError as e:   # a key the ledger refuses: never reached with the branch pattern
            log.warning("github: worker branch not recorded: %s", e)


def _record_pushed(store, opts: dict, fetched: dict, by: str) -> None:
    """One ``github: pushed <repo> <time>`` ledger line by ``by`` on each mapped project whose repo's push time is
    not its newest recorded one. One ledger read per import, through the key index (the mapped slugs)."""
    if not opts["planner"]:
        return
    todo = [(repo, slug, snap["pushed_at"]) for repo in opts["repos"]
            for snap in [fetched.get(repo)] for slug in [opts["project_map"].get(repo)]
            if isinstance(snap, dict) and isinstance(snap.get("pushed_at"), str) and isinstance(slug, str)]
    if not todo:
        return
    slugs = tuple(sorted({slug for _, slug, _ in todo}))
    recorded = {(r["key"], r["note"]) for r in store.ledger_latest(
        by=by, note_prefix=COMMIT_PREFIX, keys=slugs, per_first_word=True)}
    for repo, slug, pushed in todo:
        note = commit_note(repo, pushed)
        if (slug, note) in recorded:
            continue
        try:
            store.ledger_free(slug, by=by, note=note)
        except ValueError as e:   # a project_map slug the ledger refuses
            log.warning("github: %s: last push not recorded: %s", repo, e)


def import_items(store, options: dict, *, by: str, fetched=None) -> ImportCounts:
    """Reconcile the items of each repo ``fetched`` read; a repo that failed (or a None snapshot) changes
    nothing. Items in ``in-progress``, ``blocked``, ``done`` and ``dropped`` are never touched."""
    opts = _options(options)
    counts = ImportCounts()
    if not isinstance(fetched, dict):
        return counts
    live = [it for state in _LIVE for it in store.list_items(state=state) if it.source == SOURCE]
    for repo in opts["repos"]:
        snap = fetched.get(repo)
        if not isinstance(snap, dict):
            continue   # that repo's error: its items stay as they are
        _reconcile(store, opts, repo, snap, live, by, counts)
    _record_pushed(store, opts, fetched, by)
    _record_worker_refs(store, opts, fetched, by)
    _note_unreadable_checks(store, opts, fetched)
    return counts


CHECKS_NOTICE_KEY = "checks-unreadable:"


def _note_unreadable_checks(store, opts: dict, fetched: dict) -> None:
    """a repo whose commit status or check runs the token may not read (403/404) keeps its PRs ``open``
    with checks ``unknown``, so none reaches needs-owner. Said once: one Seen-only notice per repo (the waker's
    ``_file_notice``, deduplicated on its key ``checks-unreadable:<repo>`` whatever its state), never a duplicate."""
    for repo in opts["repos"]:
        snap = fetched.get(repo)
        what = snap.get("checks_unreadable") if isinstance(snap, dict) else None
        if not what:
            continue
        from dragonos.waker.proactive import _file_notice   # the waker's notice; imported here (no cycle at load)
        _file_notice(store, f"{CHECKS_NOTICE_KEY}{repo.lower()}", f"GitHub token cannot read checks for {repo}",
                     f"GitHub refused the {' and '.join(what)} of {repo}'s pull requests (403 or 404). Their CI "
                     "state is unknown, so no PR of this repo becomes ready (needs-owner) on its own. Fix: give the "
                     "token Checks: read and Commit statuses: read on this repo (a fine-grained PAT needs both). "
                     "This notice is filed once per repo.", opts["project_map"].get(repo), "checks-unreadable")


def _reconcile(store, opts: dict, repo: str, snap: dict, live: list[Item], by: str,
               counts: ImportCounts) -> None:
    open_prs = {f["number"]: f for f in snap.get("open") or []}
    seen: set[str] = set()
    for facts in open_prs.values():
        iid = item_id(opts["item_prefix"], facts)
        seen.add(iid)
        try:
            existing = store.get(iid)
        except KeyError:
            store.save(_new_item(facts, opts))
            counts.new += 1
            continue
        if existing.state not in _LIVE or existing.source != SOURCE:
            continue
        old = _pure(existing.extra.get("github"))
        if old == facts:
            continue
        suffix = _suffix(existing.body, old)
        flagged = {o.id for o in existing.options if o.recommended}
        existing.title, existing.body = _title(facts), _body(facts) + suffix
        existing.options = [Option(o.id, o.label, recommended=o.id in flagged) for o in existing.options]
        existing.extra = {**existing.extra, "github": dict(facts)}
        store.save(existing)
        counts.updated += 1
        want = _state(facts)
        if existing.state != want:
            try:
                store.transition(iid, want, by=by, expect_state=existing.state,
                                 note="github: ready" if want == "needs-owner" else "github: not ready")
            except Conflict:
                pass
    closed = snap.get("closed") or {}
    for it in live:
        facts = it.extra.get("github") if isinstance(it.extra, dict) else None
        if it.id in seen or not isinstance(facts, dict) or facts.get("repo") != repo:
            continue
        number = facts.get("number")
        if number in open_prs:
            to, note = "dropped", f"github: superseded by {open_prs[number]['head'][:7]}"
        else:
            c = closed.get(number)
            if c is None and snap.get("truncated"):
                continue   # maybe on the open list's second page: not known to be gone
            if isinstance(c, dict) and c.get("merged") and c.get("head") == facts.get("head"):
                to, note = "done", "github: merged outside DragonOS"
            else:
                to, note = "dropped", "github: closed"
        try:
            store.transition(it.id, to, by=by, note=note, expect_state=it.state)
        except Conflict:
            continue
        counts.closed += 1


# -- answers ---------------------------------------------------------------------------------------------

def on_answer(store, item, options: dict) -> None:
    """Mark the answered item pending (quick, no network); ``follow_up`` does the GitHub call."""
    op = (item.answer or {}).get("option_id")
    if op not in _OPS:
        return
    facts = _pure(item.extra.get("github"))
    store.set_extra(item.id, {"github": {**facts, "pending": op}, "pending": _PENDING_TEXT[op]}, by=BY)


def follow_up(store, item, options: dict) -> None:
    """Merge (``sha`` = the head the owner saw) or close the PR. A GitHub or network failure is ledgered and
    puts the item back to ``needs-owner`` with the failure as its why; it does not raise. A missing token
    file goes the same failure path (``<op> failed: token file missing``). An item whose repo is no longer in
    ``options.repos`` is refused: ledgered, ``pending`` cleared, left ``done``."""
    opts = _options(options)
    op = (item.answer or {}).get("option_id")
    facts = _pure(item.extra.get("github") if isinstance(item.extra, dict) else None)
    if item.state != "done" or op not in _OPS or not facts:
        return
    if facts.get("repo") not in opts["repos"]:
        log.warning("github: %s: %s refused: repo not in options.repos", item.id, op)
        store.ledger(item.id, by=BY, note=f"github: {op} refused: {facts.get('repo')} not in options.repos")
        store.set_extra(item.id, {"github": facts, "pending": None}, by=BY)
        return
    token = read_token(opts["token_file"])
    if token is None:
        _failed(store, item.id, op, facts, "token file missing")
        return
    gh = GitHubAPI(opts["api"], token)
    path = f"/repos/{quote_repo(facts['repo'])}/pulls/{int(facts['number'])}"
    try:
        if op == "merge":
            result = gh.put(f"{path}/merge", {"merge_method": opts["merge_method"], "sha": facts["head"]})
            sha = result.get("sha") if isinstance(result, dict) else None
            note = f"github: merged {str(sha or '')[:12]}".rstrip()
        else:
            gh.patch(path, {"state": "closed"})
            note = "github: closed"
    except (GitHubError, OSError) as e:
        if isinstance(e, GitHubError):
            _token_seen(e.status)
        _failed(store, item.id, op, facts, str(e))
        return
    _token_seen(None)
    store.ledger(item.id, by=BY, note=note)
    store.set_extra(item.id, {"github": facts, "pending": None, "unfinished": None}, by=BY)


def _failed(store, iid: str, op: str, facts: dict, text: str) -> None:
    note = f"github: {op} failed: {text}"
    log.warning("github: %s: %s failed: %s", iid, op, text)
    store.ledger(iid, by=BY, note=note)
    store.set_extra(iid, {"github": {**facts, "failed": text}, "pending": None, "unfinished": None}, by=BY)
    # One write transaction for the transition and the body save: no other thread or
    # process can save the item between them (the store clock has 1 s resolution, so
    # expect_updated alone misses a same-second writer). expect_updated stays as a
    # second guard.
    with store.write():
        try:
            it = store.transition(iid, "needs-owner", by=BY, note=note, expect_state="done")
        except Conflict:
            return   # it moved on since the answer: the ledger line is the record
        _, _, rest = (it.body or "").partition("\n")
        it.body = f"{op} failed: {text}" + (f"\n{rest}" if rest else "")
        try:
            store.save(it, expect_updated=it.updated)
        except Conflict:
            return   # another writer saved it after the transition: its body stands, the ledger line is the record
