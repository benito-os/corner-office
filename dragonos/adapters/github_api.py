"""The GitHub REST client behind ``dragonos.adapters.github`` (Plan 5a): stdlib ``urllib`` only.

The token is held by ``GitHubAPI`` and sent as ``Authorization: Bearer``; it never reaches ``repr``, an
exception message or a log line. ``read_token`` reads the token file (None when it is missing).
``snapshot`` reads the PR facts of a list of repos: ``{repo: {"open": [facts...], "closed": {...},
"truncated": bool} | GitHubError}``.
"""
from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("dragonos.adapters")

API_VERSION = "2022-11-28"
OPEN_PAGE = 100
CLOSED_PAGE = 50
REPO_FETCH_S = 45   # each repo's own budget in ``snapshot`` (R12)
MAX_PARALLEL = 8    # repos read at once

_FAILURE = frozenset({"failure", "error", "cancelled", "timed_out", "action_required"})
_PENDING = frozenset({"pending", "queued", "in_progress", "waiting", "requested"})


class GitHubError(Exception):
    """An HTTP error (or a transport failure, ``status`` 0) from GitHub. ``str`` is
    ``"<status> <first line of the API's message>"``: never the token, never a header."""

    def __init__(self, status: int, message: str):
        self.status = int(status)
        first = (message or "").strip().splitlines()
        self.message = first[0].strip() if first else ""
        super().__init__(f"{self.status} {self.message}".strip())


def read_token(path: str | Path) -> str | None:
    """The token in ``path``, whitespace stripped; None when the file is missing, unreadable or empty."""
    try:
        token = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


class GitHubAPI:
    def __init__(self, api: str, token: str, timeout: float = 20):
        self.api = api.rstrip("/")
        self._token = token
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"GitHubAPI(api={self.api!r}, token=<hidden>)"

    def _request(self, method: str, path: str, body: object = None) -> object:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.api + path, data=data, method=method)
        # never copied onto a redirect (urllib copies plain headers, even to another host)
        req.add_unredirected_header("Authorization", f"Bearer {self._token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", API_VERSION)
        req.add_header("User-Agent", "dragonos")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise GitHubError(e.code, _error_message(e)) from None
        except urllib.error.URLError as e:
            raise GitHubError(0, f"network: {e.reason}") from None
        except (OSError, ValueError) as e:   # timeouts, resets, a bad URL
            raise GitHubError(0, f"network: {type(e).__name__}: {e}") from None
        if not raw.strip():
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise GitHubError(0, "response is not JSON") from None

    def get(self, path: str) -> object:
        return self._request("GET", path)

    def put(self, path: str, body: object) -> object:
        return self._request("PUT", path, body)

    def patch(self, path: str, body: object) -> object:
        return self._request("PATCH", path, body)


def _error_message(e: urllib.error.HTTPError) -> str:
    try:
        raw = e.read()
    except Exception:  # noqa: BLE001 - the status is enough
        raw = b""
    try:
        msg = json.loads(raw.decode("utf-8")).get("message")
    except Exception:  # noqa: BLE001 - not JSON
        msg = None
    return msg if isinstance(msg, str) and msg.strip() else (e.reason if isinstance(e.reason, str) else "")


def checks_state(status: object, check_runs: object) -> str:
    """``failure`` | ``pending`` | ``success`` | ``none`` from the combined status and the check runs.
    The combined ``state`` itself is not used: with no statuses GitHub calls it ``pending``.
    ``pr_facts`` adds ``unknown`` (``UNKNOWN``) when one of the two could not be read."""
    seen: list[str] = []
    statuses = status.get("statuses") if isinstance(status, dict) else None
    runs = check_runs.get("check_runs") if isinstance(check_runs, dict) else None
    for s in statuses if isinstance(statuses, list) else []:
        if isinstance(s, dict) and isinstance(s.get("state"), str):
            seen.append(s["state"])
    for run in runs if isinstance(runs, list) else []:
        if not isinstance(run, dict):
            continue
        if run.get("status") != "completed":
            seen.append(str(run.get("status") or "pending"))
        elif isinstance(run.get("conclusion"), str):
            seen.append(run["conclusion"])
    if any(s in _FAILURE for s in seen):
        return "failure"
    if any(s in _PENDING for s in seen):
        return "pending"
    if any(s == "success" for s in seen):
        return "success"
    return "none"


def quote_repo(repo: str) -> str:
    """``owner/name`` with each part URL-quoted, for a path."""
    owner, name = repo.split("/", 1)
    return f"{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(name, safe='')}"


UNKNOWN = "unknown"   # checks the token may not read (v0.14.2): never treated as green
_UNREADABLE = (403, 404)   # a fine-grained PAT has no "Checks" permission: check-runs answers 403


def _optional_get(gh: GitHubAPI, path: str, repo: str, what: str, noted: set | None) -> object | None:
    """``gh.get(path)``, or None when GitHub refuses it (403 or 404): the PR is still read, its checks
    become ``unknown``. Logged once per repo and ``what`` per run (``noted``) at INFO. Other errors raise."""
    try:
        return gh.get(path)
    except GitHubError as e:
        if e.status not in _UNREADABLE:
            raise
        key = (repo, what)
        if noted is None or key not in noted:
            if noted is not None:
                noted.add(key)
            log.info("github: %s %s not readable (%s); checks unknown", repo, what, e)
        return None


def pr_facts(gh: GitHubAPI, repo: str, pr: dict, noted: set | None = None) -> dict:
    """The facts kept in ``extra.github`` for one PR of the open list. ``checks`` is ``unknown`` when the
    commit status or the check runs answer 403/404 (unless what was read already shows a failure)."""
    r, n = quote_repo(repo), int(pr["number"])
    head = str(pr["head"]["sha"])
    detail = gh.get(f"/repos/{r}/pulls/{n}")
    detail = detail if isinstance(detail, dict) else {}
    status = _optional_get(gh, f"/repos/{r}/commits/{head}/status", repo, "commit status", noted)
    runs = _optional_get(gh, f"/repos/{r}/commits/{head}/check-runs?per_page=100", repo, "check runs", noted)
    checks = checks_state(status, runs)
    if (status is None or runs is None) and checks != "failure":
        checks = UNKNOWN
    mergeable = detail.get("mergeable")
    files = detail.get("changed_files")
    return {
        "repo": repo, "number": n, "title": str(pr.get("title") or ""),
        "author": str((pr.get("user") or {}).get("login") or ""),
        "url": str(pr.get("html_url") or ""), "head": head,
        "draft": bool(detail.get("draft", pr.get("draft", False))),
        "mergeable": mergeable if isinstance(mergeable, bool) else None,
        "checks": checks,
        "labels": [str(lb.get("name")) for lb in pr.get("labels") or [] if isinstance(lb, dict)],
        "files": files if isinstance(files, int) else 0,
    }


def repo_snapshot(gh: GitHubAPI, repo: str) -> dict:
    r = quote_repo(repo)
    open_prs = gh.get(f"/repos/{r}/pulls?state=open&per_page={OPEN_PAGE}")
    if not isinstance(open_prs, list):
        raise GitHubError(0, "open pull list is not a list")
    truncated = len(open_prs) >= OPEN_PAGE
    if truncated:
        log.info("github: %s has %d or more open PRs; only the first page is read", repo, OPEN_PAGE)
    noted: set = set()   # one INFO line per repo per run for an unreadable status / check runs
    facts = [pr_facts(gh, repo, pr, noted) for pr in open_prs if isinstance(pr, dict)]
    closed_prs = gh.get(f"/repos/{r}/pulls?state=closed&sort=updated&direction=desc&per_page={CLOSED_PAGE}")
    closed: dict[int, dict] = {}
    for pr in closed_prs if isinstance(closed_prs, list) else []:
        if isinstance(pr, dict) and isinstance(pr.get("number"), int):
            closed[pr["number"]] = {"merged": bool(pr.get("merged_at")),
                                    "head": str((pr.get("head") or {}).get("sha") or "")}
    out = {"open": facts, "closed": closed, "truncated": truncated}
    if noted:   # what the token could not read (the adapter files one notice per repo for it)
        out["checks_unreadable"] = sorted(what for _repo, what in noted)
    return out


def repo_pushed_at(gh: GitHubAPI, repo: str) -> str | None:
    """The repo's ``pushed_at`` (``GET /repos/<owner>/<name>``: the time of its last push to any branch) as
    ``YYYY-MM-DDTHH:MM:SSZ``, or None when the answer carries no such time (v0.18.0 planner)."""
    data = gh.get(f"/repos/{quote_repo(repo)}")
    value = data.get("pushed_at") if isinstance(data, dict) else None
    if not isinstance(value, str):
        return None
    try:
        time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return value


def pushed_times(api: str, token: str, repos: list[str], *, budget: float) -> dict[str, str | None | Exception]:
    """Each repo's ``repo_pushed_at`` (v0.18.0 planner), read in parallel on daemon threads with a client timeout of
    ``budget`` seconds, all of them done or dropped ``budget`` seconds after the call: a repo not answered by then is
    a ``TimeoutError``, a failed one its exception. Never raises."""
    gh = GitHubAPI(api, token, timeout=budget)
    out: dict[str, str | None | Exception] = {}
    lock = threading.Lock()

    def work(repo: str) -> None:
        try:
            value: str | None | Exception = repo_pushed_at(gh, repo)
        except Exception as e:  # noqa: BLE001 - the repo's result
            value = e
        with lock:
            out.setdefault(repo, value)

    threads = [threading.Thread(target=work, args=(r,), name=f"dragonos-github-pushed-{n}", daemon=True)
               for n, r in enumerate(dict.fromkeys(repos), 1)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + budget
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    with lock:
        for repo in repos:
            out.setdefault(repo, TimeoutError(f"no answer in {budget:g} s"))
        return dict(out)


# -- Hubs Phase 9 (offload design §4): a hub repo's worker branches ---------------------------------------------
WORKER_PREFIX = "worker/"
WORKER_REFS_MAX = 50   # new refs recorded per repo per pass (design §7 N6); applied after the recorded shas are dropped
WORKER_REFS_SCAN = 1000   # refs read per repo per pass, a memory bound only (Phase 9 re-audit N4)
WORKER_BRANCH_RE = re.compile(r"worker/([a-z0-9][a-z0-9-]{0,23})/([a-z0-9][a-z0-9-]{0,31})")
SHA_RE = re.compile(r"[0-9a-f]{40}")


def worker_refs(gh, repo: str, hub: str) -> list[tuple[str, str]]:
    """``GET /repos/<repo>/git/matching-refs/heads/worker/<hub>/``: ``[(branch, sha40)]`` of the first
    ``WORKER_REFS_SCAN`` refs named exactly ``refs/heads/worker/<hub>/<slug>`` (``hub`` is the repo's mapped hub, slug
    ``[a-z0-9][a-z0-9-]{0,31}``) pointing at a commit. The prefix is the mapped hub's, so another hub's (or a
    stranger's) branches never take the cap's places; every other name is ignored, and a cut is logged. The
    ``WORKER_REFS_MAX`` cap is the import's, after it drops the shas already recorded (Phase 9 re-audit N4)."""
    if not WORKER_BRANCH_RE.fullmatch(f"{WORKER_PREFIX}{hub}/x"):
        raise GitHubError(0, f"hub {hub!r} cannot have worker branches (a slug of at most 24)")
    data = gh.get(f"/repos/{quote_repo(repo)}/git/matching-refs/heads/{WORKER_PREFIX}{hub}/")
    if not isinstance(data, list):
        raise GitHubError(0, "matching refs is not a list")
    out: list[tuple[str, str]] = []
    cut = 0
    for ref in data:
        name = ref.get("ref") if isinstance(ref, dict) else None
        obj = ref.get("object") if isinstance(ref, dict) else None
        sha = obj.get("sha") if isinstance(obj, dict) else None
        if not isinstance(name, str) or not name.startswith("refs/heads/") or not isinstance(sha, str):
            continue
        branch = name[len("refs/heads/"):]
        m = WORKER_BRANCH_RE.fullmatch(branch)
        if m and m.group(1) == hub and SHA_RE.fullmatch(sha) and (obj.get("type") in (None, "commit")):
            if len(out) >= WORKER_REFS_SCAN:
                cut += 1
            else:
                out.append((branch, sha))
    if cut:
        log.warning("github: %s has %d more worker branches of hub %s than the %d read a pass; the rest are not read",
                    repo, cut, hub, WORKER_REFS_SCAN)
    return out


def read_parallel(api: str, token: str, calls: dict, *, budget: float) -> dict:
    """``{key: fn(gh)}`` run in parallel on daemon threads with a client timeout of ``budget`` seconds, all of them done
    or dropped ``budget`` seconds after the call: a key not answered by then is a ``TimeoutError``, a failed one its
    exception. Never raises."""
    gh = GitHubAPI(api, token, timeout=budget)
    out: dict = {}
    lock = threading.Lock()

    def work(key, fn) -> None:
        try:
            value = fn(gh)
        except Exception as e:  # noqa: BLE001 - the key's result
            value = e
        with lock:
            out.setdefault(key, value)

    threads = [threading.Thread(target=work, args=(k, fn), name=f"dragonos-github-read-{n}", daemon=True)
               for n, (k, fn) in enumerate(calls.items(), 1)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + budget
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    with lock:
        for key in calls:
            out.setdefault(key, TimeoutError(f"no answer in {budget:g} s"))
        return dict(out)


def _repo_result(gh: GitHubAPI, repo: str) -> dict | GitHubError:
    try:
        return repo_snapshot(gh, repo)
    except GitHubError as e:
        log.warning("github: %s not read: %s", repo, e)
        return e
    except (KeyError, TypeError, ValueError) as e:   # a response without the fields we read
        log.warning("github: %s not read: unexpected response: %s", repo, type(e).__name__)
        return GitHubError(0, f"unexpected response: {type(e).__name__}")
    except Exception as e:  # noqa: BLE001 - never lost on its thread
        log.warning("github: %s not read: %s", repo, type(e).__name__)
        return GitHubError(0, f"unexpected error: {type(e).__name__}")


def snapshot(gh: GitHubAPI, repos: list[str], *,
             repo_timeout: float = REPO_FETCH_S) -> dict[str, dict | GitHubError]:
    """Each repo's snapshot, or the ``GitHubError`` that stopped it (the other repos go on).

    One daemon thread per repo (``dragonos-github-<n>``), at most ``MAX_PARALLEL`` running at once; each repo
    has ``repo_timeout`` seconds from its own start. A repo still running then is
    ``GitHubError(0, "timed out after <s> s")`` (its thread is left to finish, its result dropped) and frees
    its slot for the next repo, so the call takes at most about ``ceil(len(repos) / MAX_PARALLEL)`` budgets."""
    order = list(dict.fromkeys(repos))
    waiting = list(order)
    running: dict[str, float] = {}   # repo -> its deadline
    out: dict[str, dict | GitHubError] = {}
    finished: queue.Queue = queue.Queue()

    def work(repo: str) -> None:
        finished.put((repo, _repo_result(gh, repo)))

    n = 0
    while waiting or running:
        while waiting and len(running) < MAX_PARALLEL:
            repo = waiting.pop(0)
            running[repo] = time.monotonic() + repo_timeout
            n += 1
            threading.Thread(target=work, args=(repo,), name=f"dragonos-github-{n}", daemon=True).start()
        try:
            repo, value = finished.get(timeout=max(0.0, min(running.values()) - time.monotonic()))
        except queue.Empty:
            now = time.monotonic()
            for repo, deadline in list(running.items()):
                if deadline <= now:
                    del running[repo]
                    log.warning("github: %s not read: timed out after %g s", repo, repo_timeout)
                    out[repo] = GitHubError(0, f"timed out after {repo_timeout:g} s")
            continue
        if running.pop(repo, None) is not None:   # a late result of a timed-out repo is dropped
            out[repo] = value
    return {repo: out[repo] for repo in order}


# -- Hubs Phase 6: three GET helpers for the release card builder (dragonos.release.collect) ---------------------------
def get_commit(gh, repo: str, ref: str) -> dict:
    """``GET /repos/<repo>/commits/<ref>``: the commit a ref names."""
    data = gh.get(f"/repos/{quote_repo(repo)}/commits/{urllib.parse.quote(ref, safe='')}")
    return data if isinstance(data, dict) else {}


def get_compare(gh, repo: str, base: str, head: str, *, page: int | None = None) -> dict:
    """``GET /repos/<repo>/compare/<base>...<head>`` (one page of commits; files on page one)."""
    query = f"?per_page=100&page={page}" if page else ""
    data = gh.get(f"/repos/{quote_repo(repo)}/compare/{urllib.parse.quote(base, safe='')}..."
                  f"{urllib.parse.quote(head, safe='')}{query}")
    return data if isinstance(data, dict) else {}


def get_file(gh, repo: str, path: str, ref: str) -> bytes | None:
    """``GET /repos/<repo>/contents/<path>?ref=<ref>``: the file's bytes, None when it does not exist (404)."""
    import base64
    try:
        data = gh.get(f"/repos/{quote_repo(repo)}/contents/{urllib.parse.quote(path)}?ref="
                      f"{urllib.parse.quote(ref, safe='')}")
    except GitHubError as e:
        if e.status == 404:
            return None
        raise
    if not isinstance(data, dict) or data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
        return None
    return base64.b64decode(data["content"])
