"""The work-run launcher (``waker.work``, off by default): one unattended ``claude -p`` in a worktree on
``dragon/<item-id>``, one at a time, as a separate uid (``waker.work.user``, required). The model edits, tests and
commits only; it cannot push or call ``gh``. The launcher then pushes ``HEAD:refs/heads/dragon/<item-id>`` (no
``+``, never forced), opens the PR itself, and merges only when LEDGER.md carries the owner's single-use
pre-approval line for that plan AND item, else it files a PR card.

Running the project's tests is code execution: the work uid can run anything the repo's test files say. That is
why a run needs its own uid, and why its worktrees live under the repos dir (``_waker-work/<item-id>``), outside
the waker's state dir (cursor, logs, pause, ledger pointers)."""
from __future__ import annotations

import getpass
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from dragonos.config import Config
from dragonos.store.items import Option
from dragonos.store.store import Store

from dragonos.waker import cards, ledger
from dragonos.waker.state import WORKS, Busy, Lock, Runner, append_row, counts, iso, minimal_env, read_rows
from dragonos.waker.triage import PLAN_RE, claude_argv, parse_envelope, prompt_text

WORK_ALLOW = ("Read(./**)", "Edit(./**)", "Write(./**)", "Grep(./**)", "Glob(./**)", "Bash(git status:*)",
              "Bash(git diff:*)", "Bash(git log:*)", "Bash(git add:*)", "Bash(git commit:*)", "Bash(git show:*)",
              "Bash(git branch:*)", "Bash(python -m pytest:*)", "Bash(pytest:*)", "Bash(npm test:*)",
              "Bash(npm run test:*)", "Bash(npm run e2e:*)")
WORK_DENY = ("Bash(git push:*)", "Bash(gh:*)", "Bash(gh pr merge:*)", "Bash(gh release:*)", "Bash(gh api:*)",
             "Bash(gh repo:*)", "Bash(gh secret:*)", "Bash(gh auth:*)", "Bash(git reset --hard:*)",
             "Bash(git checkout main:*)", "Bash(git checkout master:*)", "Bash(sudo:*)", "Bash(curl:*)",
             "Bash(wget:*)", "WebFetch", "WebSearch")
STATUSES = ("ready", "blocked", "done")
WORK_DIR = "_waker-work"
PR_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/\d+")
ORIGIN_RE = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                       r"([A-Za-z0-9._-]+?)/([A-Za-z0-9._-]+?)(?:\.git)?/?")
GIT_CRED = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")


@dataclass
class Outcome:
    line: str              # the ledger line's tail
    limit: str = ""        # a usage/credit stop


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=600)


def _card(store: Store, key: str, title: str, body: str = "", options=None) -> str:
    return cards.upsert(store, key, title=title, body=body, options=options).id


def _worktree(clone: Path, path: Path, branch: str) -> str:
    """Make (or reuse) the worktree; "" when ready, else the error."""
    if path.exists():
        return ""
    _git(clone, "fetch", "-q", "origin")
    has_branch = _git(clone, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").returncode == 0
    args = ["worktree", "add", str(path), branch] if has_branch else \
        ["worktree", "add", "-b", branch, str(path), "origin/HEAD"]
    p = _git(clone, *args)
    return "" if p.returncode == 0 else (p.stderr or p.stdout).strip()[:300]


def _result(text: str) -> dict:
    """The model's last JSON: ``{"status": "ready|blocked|done", "title": ..., "summary": ...}``."""
    m = re.search(r"\{[^{}]*\"status\"[^{}]*\}", text or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        data = {}
    status = data.get("status") if data.get("status") in STATUSES else "blocked"
    summary = data.get("summary") if isinstance(data.get("summary"), str) else (text or "")[:300]
    title = data.get("title") if isinstance(data.get("title"), str) and data["title"].strip() else summary
    return {"status": status, "title": cards.clip(" ".join(title.split()), 120) or "Dragon work run",
            "summary": cards.clip(summary, 500)}


def origin_repo(repo: Path) -> str:
    """``owner/name`` of the clone's GitHub origin ("" when it is not one)."""
    p = _git(repo, "remote", "get-url", "origin")
    m = ORIGIN_RE.fullmatch(p.stdout.strip()) if p.returncode == 0 else None
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def default_branch(repo: Path) -> str:
    p = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    name = p.stdout.strip() if p.returncode == 0 else ""
    return name.split("/", 1)[1] if name.startswith("origin/") else ""


def _open_pr(runner: Runner, env: dict, path: Path, repo: str, base: str, branch: str, res: dict,
             item_id: str, plan: str) -> tuple[str, str]:
    """Push ``HEAD:refs/heads/<branch>`` (no ``+``, no force) and open the PR; (url, "") or ("", error)."""
    push = runner(["git", "-C", str(path), *GIT_CRED, "push", "origin", f"HEAD:refs/heads/{branch}"],
                  input=None, cwd=path, env=env, timeout=600)
    if push.returncode != 0:
        return "", f"push failed: {cards.clip(push.stderr.strip(), 200)}"
    body = f"{res['summary']}\n\nDragon waker work run for {item_id} (plan {plan})."
    pr = runner(["gh", "pr", "create", "--repo", repo, "--head", branch, "--base", base, "--title", res["title"],
                 "--body", body], input=None, cwd=path, env=env, timeout=300)
    m = PR_URL_RE.search(pr.stdout or "")
    if pr.returncode == 0 and m:
        return m.group(0), ""
    view = runner(["gh", "pr", "view", branch, "--repo", repo, "--json", "url"], input=None, cwd=path, env=env,
                  timeout=120)   # the branch's PR is already open: reuse it
    try:
        url = json.loads(view.stdout).get("url", "") if view.returncode == 0 else ""
    except (json.JSONDecodeError, AttributeError):
        url = ""
    if isinstance(url, str) and PR_URL_RE.fullmatch(url):
        return url, ""
    return "", f"gh pr create failed: {cards.clip(pr.stderr.strip(), 200)}"


def _merge(runner: Runner, url: str, branch: str, env: dict, cwd: Path, repo: str, base: str) -> str:
    """Merge only a same-repo PR from ``branch`` into the default branch, at the commit the launcher pushed.
    (``gh pr view`` has no ``baseRepository`` field: the base repo is the one in the PR's own URL.)"""
    m = PR_URL_RE.fullmatch(url)
    if not m or f"{m.group(1)}/{m.group(2)}".lower() != repo.lower():
        return "merge refused (PR not on the clone's origin)"
    view = runner(["gh", "pr", "view", url, "--json",
                   "baseRefName,isCrossRepository,headRefOid,headRefName,headRepository,headRepositoryOwner"],
                  input=None, cwd=cwd, env=env, timeout=120)
    try:
        facts = json.loads(view.stdout)
    except json.JSONDecodeError:
        facts = {}
    facts = facts if isinstance(facts, dict) else {}
    sha, head = facts.get("headRefOid", ""), facts.get("headRefName", "")
    local = _git(cwd, "rev-parse", "HEAD").stdout.strip()
    if view.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", str(sha)) or head != branch \
            or facts.get("baseRefName") != base or facts.get("isCrossRepository") is not False or sha != local:
        return f"merge refused (head {head or '?'}, base {facts.get('baseRefName') or '?'})"
    p = runner(["gh", "pr", "merge", url, "--merge", "--match-head-commit", sha], input=None, cwd=cwd, env=env,
               timeout=300)
    return f"merged {sha[:12]}" if p.returncode == 0 else f"merge failed: {cards.clip(p.stderr.strip(), 150)}"


def launch(cfg: Config, store: Store, runner: Runner, state_dir: Path, *, item_id: str, plan: str, note: str,
           now: datetime, local_date: str) -> Outcome:
    w = cfg.waker.work
    title = f"Work run requested for {item_id}"
    if not w.enabled:
        cid = _card(store, f"work:{item_id}", f"{title} (work runs are off)", note)
        return Outcome(f"work {item_id} plan {plan}: off, card {cid}")
    if not w.user or w.user == getpass.getuser():
        cid = _card(store, "work-user", "Dragon waker: work runs need waker.work.user set to a separate uid",
                    f"{title} was not run. A work run runs the project's tests (that is code execution), so it "
                    f"must run as its own uid, never the waker's.\n\n{note}")
        return Outcome(f"work {item_id}: no separate work.user, card {cid}")
    rows = [r for r in read_rows(state_dir / WORKS)   # v0.17.0: a project run counts once (its "started" row)
            if not str(r.get("plan", "")).startswith("project:") or r.get("status") == "started"]
    _, today = counts(rows, now, local_date)
    if today >= w.max_runs_day:
        cid = _card(store, f"work-cap:{local_date}", f"Dragon waker: {w.max_runs_day} work runs today, the cap",
                    f"{title} waits until tomorrow.\n\n{note}")
        return Outcome(f"work {item_id}: day cap, card {cid}")
    try:
        item = store.get(item_id)
    except KeyError:
        return Outcome(f"work {item_id}: unknown item, card {_card(store, f'work:{item_id}', title + ' (unknown item)', note)}")
    base = w.repos_dir or cfg.repos_dir
    project = item.project or ""
    clone = None
    if base and PLAN_RE.fullmatch(project) and project not in (".", "..", WORK_DIR):
        root = Path(base).resolve()
        cand = (root / project).resolve()
        clone = cand if cand.parent == root else None
    if clone is None or not (clone / ".git").exists():
        cid = _card(store, f"work:{item_id}", f"{title}: no project clone",
                    f"No clone for project {project or '(none)'} in the repos dir.\n\n{note}")
        return Outcome(f"work {item_id}: no clone, card {cid}")
    wt_root = Path(base).resolve() / WORK_DIR
    path = (wt_root / item_id).resolve()
    if path.parent != wt_root:
        cid = _card(store, f"work:{item_id}", f"{title} (bad item id)", note)
        return Outcome(f"work {item_id}: bad item id, card {cid}")
    gh_token = ""
    if w.token_file is not None:
        try:
            gh_token = Path(w.token_file).read_text(encoding="utf-8").strip()
        except OSError:
            gh_token = ""
        if not gh_token:
            cid = _card(store, "work-token", "Dragon waker: waker.work.token_file is unreadable or empty",
                        f"{title} was not run. Fix the token file ({Path(w.token_file).name}) or unset it.")
            return Outcome(f"work {item_id}: token file unreadable, card {cid}")
    try:
        with Lock(state_dir / "work.lock"):
            return _run(cfg, store, runner, state_dir, clone, path, item_id, plan, note, now, local_date,
                        gh_token)
    except Busy:
        return Outcome(f"work {item_id}: another work run holds the lock, skipped")


def _run(cfg: Config, store: Store, runner: Runner, state_dir: Path, clone: Path, path: Path, item_id: str,
         plan: str, note: str, now: datetime, local_date: str, gh_token: str) -> Outcome:
    w = cfg.waker.work
    branch = f"dragon/{item_id}"
    path.parent.mkdir(parents=True, exist_ok=True)
    err = _worktree(clone, path, branch)
    if err:
        cid = _card(store, f"work:{item_id}", f"Work run for {item_id}: worktree failed",
                    f"Project {clone.name}: {err}")
        return Outcome(f"work {item_id}: worktree failed, card {cid}")
    argv = claude_argv(cfg.claude_cli or "claude", w.model, tools=None, allow=WORK_ALLOW, deny=WORK_DENY)
    argv = ["sudo", "-n", "-u", w.user, "--preserve-env=CLAUDE_CODE_OAUTH_TOKEN", "--", *argv]
    prompt = (prompt_text("work.md", cfg.waker.prompt_dir).rstrip()
              + f"\n\n## Job {item_id} (plan {plan}, branch {branch})\n\n{note}\n")
    proc = runner(argv, input=prompt, cwd=path, env=minimal_env(), timeout=w.timeout_s)   # the model gets no GH_TOKEN
    env_out = parse_envelope(proc.returncode, proc.stdout, proc.stderr)
    row = {"ts": iso(now), "local_date": local_date, "item": item_id, "plan": plan, "rc": proc.returncode,
           "usage": env_out.usage, "total_cost_usd": env_out.cost}
    if env_out.limit:
        append_row(state_dir / WORKS, {**row, "status": "limit"}, now)
        return Outcome(f"work {item_id}: stopped ({env_out.limit})", limit=env_out.limit)
    res = _result(env_out.result) if env_out.ok else {"status": "blocked", "title": item_id,
                                                       "summary": env_out.error}
    gh_env = minimal_env({"GH_TOKEN": gh_token} if gh_token else None)
    pr_url, repo, base = "", "", ""
    if res["status"] == "ready":
        repo, base = origin_repo(clone), default_branch(clone)
        if not repo or not base:
            res = {**res, "status": "blocked", "summary": f"no GitHub origin or default branch for {clone.name}"}
        else:
            pr_url, perr = _open_pr(runner, gh_env, path, repo, base, branch, res, item_id, plan)
            if perr:
                res = {**res, "status": "blocked", "summary": perr}
    row = {**row, **res, "pr_url": pr_url}
    tail = f"work {item_id} plan {plan}: {res['status']} {pr_url}".rstrip() + f" | {res['summary']}"
    if pr_url:
        line = ledger.preapproved(cfg.waker.ledger_dir, plan, item_id)
        used = {r.get("preapproval") for r in read_rows(state_dir / WORKS) if r.get("preapproval")}
        if line and line not in used:
            append_row(state_dir / WORKS, {**row, "preapproval": line}, now)   # single use: spent before merging
            return Outcome(tail + " | " + _merge(runner, pr_url, branch, gh_env, path, repo, base))
        why = "its pre-approval line was already used" if line else \
            f"LEDGER.md has no pre-approval line for plan {plan} and item {item_id}"
        cid = _card(store, f"pr:{pr_url}", f"PR ready: {res['title']}",
                    f"{pr_url}\n\nBranch {branch}, plan {plan}. The waker did not merge: {why}.",
                    options=[Option("merge-on-github", "Merge on GitHub", recommended=True),
                             Option("later", "Later")])
        tail += f" | card {cid}"
    elif res["status"] == "blocked":
        cid = _card(store, f"work:{item_id}", f"Work run for {item_id} is blocked", res["summary"])
        tail += f" | card {cid}"
    append_row(state_dir / WORKS, row, now)
    return Outcome(tail)
