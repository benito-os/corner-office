"""Answer-triggered project work runs (v0.17.0, ``waker.work.projects``).

When the owner answers an item of a listed project with one of its ``on_answers`` options (for example "fix" or
"redraw" on a sign-draft card), the waker queues one run for it, with no triage in between. ``drain`` runs at most
one queued job per wake:

1. a trusted worktree ``<repos_dir>/_waker-work/<item-id>`` (detached, at the project's ``base`` branch) is made by
   the waker's own uid; ``git archive`` of it goes to ``<sandbox_dir>/in/<item-id>.tar``;
2. the work uid (``waker.work.user``, ``sudo -n -u``) unpacks that into ``<sandbox_dir>/runs/<item-id>`` (no
   ``.git`` there at all), adds the configured ``links`` (a pinned toolkit) and runs ``claude -p`` in it with the
   project's prompt and the owner's answer. That copy is the sandbox: the model may run anything the work uid
   may (node, the project's tools); the uid has no store, no token file, no git remote and (box nftables) no
   egress but the model API;
3. every process of the work uid is killed, then the waker reads back ONLY regular files (never symlinks) whose
   repo-relative path matches the project's ``paths`` globs and that differ from the worktree, writes them into
   its worktree and commits them there itself (git never runs inside the sandbox copy);
4. optional ``verify`` commands run as the work uid on a fresh copy of that commit; any failure stops the landing;
5. the commit is merged (``--no-ff``) into the clone's ``base`` branch, which must be the clone's checked-out
   branch. Nothing is pushed here: the project's adapter pushes its branch as it does for answers (for example
   ``commit: true``), and its next import files the new draft card with its images.

Any failure files one waker card with the reason (the sandbox copy is kept for a look); a usage or credit stop
pauses the waker and keeps the job queued. Runs count against ``waker.work.max_runs_day`` with the generic work
runs. The generic, triage-requested work runs (``waker.work.enabled``) are a separate switch and stay off."""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import time
import re
import stat
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from dragonos.config import Config, ProjectWorkConfig
from dragonos.store.store import Store

from dragonos.waker import cards
from dragonos.waker.state import WORKS, Busy, Lock, Runner, append_row, counts, iso, minimal_env, read_json, \
    read_rows, write_json
from dragonos.waker.triage import claude_argv, parse_envelope
from dragonos.waker.work import WORK_DENY, WORK_DIR, Outcome, _git, _result

QUEUE = "project-work.json"
IN_DIR, RUNS_DIR = "in", "runs"
SEEN_KEEP = 500
MAX_FILE = 4 * 1024 * 1024       # bytes per file read back from the sandbox
MAX_FILES = 200                  # changed files per run (the walk stops past it)
MAX_TOTAL = 64 * 1024 * 1024     # bytes read back per run (the walk stops past it)
VERIFY_TIMEOUT = 900
KILL_PASSES = 3                  # pkill passes after a run (a forking loop can outlive one)
IDENTITY = ("-c", "user.name=Dragon waker", "-c", "user.email=dragon-waker@localhost")
PROJECT_ALLOW = ("Read(./**)", "Edit(./**)", "Write(./**)", "Grep(./**)", "Glob(./**)", "Bash(node:*)",
                 "Bash(npm run:*)", "Bash(npm test:*)", "Bash(ls:*)", "Bash(mkdir:*)")
PROJECT_DENY = (*WORK_DENY, "Bash(git:*)", "Bash(npm install:*)", "Bash(npm i:*)", "Bash(npx:*)")
SYS_PATH = "/usr/local/bin:/usr/bin:/bin"
ITEM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.'-]{0,99}")
EXTRACT = 'rm -rf -- "$1" && mkdir -m 0750 -- "$1" && tar -x --no-same-owner --no-same-permissions -f "$2" -C "$1"'
REMOVE = 'rm -rf -- "$@"'
UMASK = 'umask 027 && exec "$@"'   # group-readable for the waker (a member of the work uid's group), no one else
SH = "/bin/sh"


@dataclass
class Job:
    key: str        # "<item id>@<answer digest>": one run per answer
    item: str
    project: str    # the slug in waker.work.projects
    option: str
    text: str
    queued: str


# -- matching and the queue ------------------------------------------------------------------------------------

def _slug_for(cfg: Config, project: str | None, source: str | None) -> str:
    projects = cfg.waker.work.projects
    if project and project in projects:
        return project
    for slug, pw in projects.items():
        if source and source in pw.sources:
            return slug
    return ""


def match(cfg: Config, store: Store, change: dict, now: datetime) -> Job | None:
    """The job for one precheck change, or None: an owner answer (``why`` owner, state done) on an item of a listed
    project whose option is one of that project's ``on_answers``."""
    if change.get("why") != "owner" or not cfg.waker.work.projects:
        return None
    iid = change.get("item")
    if not isinstance(iid, str) or not ITEM_RE.fullmatch(iid):
        return None
    try:
        item = store.get(iid)
    except KeyError:
        return None
    slug = _slug_for(cfg, item.project, item.source)
    answer = item.answer if isinstance(item.answer, dict) else {}
    option = answer.get("option_id")
    if not slug or item.state != "done" or option not in cfg.waker.work.projects[slug].on_answers:
        return None
    text = answer.get("text") if isinstance(answer.get("text"), str) else ""
    digest = hashlib.sha256(json.dumps(answer, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return Job(key=f"{iid}@{digest}", item=iid, project=slug, option=option, text=text, queued=iso(now))


def _load_queue(sd: Path) -> dict:
    q = read_json(sd / QUEUE) or {}
    jobs = [j for j in q.get("queue") or [] if isinstance(j, dict)]
    seen = [k for k in q.get("seen") or [] if isinstance(k, str)]
    return {"queue": jobs, "seen": seen}


def enqueue(cfg: Config, sd: Path, store: Store, changes: list[dict], now: datetime) -> list[str]:
    """Queue a job for each matching change not queued before (by answer); mark those changes for the triage
    (``queued``) so it does not ask for the same work. Returns the item ids queued now."""
    if not cfg.waker.work.projects:
        return []
    q = _load_queue(sd)
    known = set(q["seen"]) | {j.get("key") for j in q["queue"]}
    added = []
    for c in changes:
        job = match(cfg, store, c, now)
        if job is None:
            continue
        c["queued"] = f"project work run ({job.project}); the waker runs it, do not request work for it"
        if job.key in known:
            continue
        known.add(job.key)
        q["queue"].append(asdict(job))
        q["seen"] = (q["seen"] + [job.key])[-SEEN_KEEP:]
        added.append(job.item)
    if added:
        write_json(sd / QUEUE, q)
    return added


def push(sd: Path, job: Job) -> None:
    q = _load_queue(sd)
    q["queue"].append(asdict(job))
    q["seen"] = (q["seen"] + [job.key])[-SEEN_KEEP:]
    write_json(sd / QUEUE, q)


def queued_items(sd: Path) -> set[str]:
    """Items with a project run queued now: a triage work request for them is skipped (the project run owns it)."""
    return {j.get("item") for j in _load_queue(sd)["queue"]}


def pending(sd: Path) -> int:
    return len(_load_queue(sd)["queue"])


# -- one run ---------------------------------------------------------------------------------------------------

def _glob_re(g: str) -> re.Pattern:
    out, i = [], 0
    while i < len(g):
        if g.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif g.startswith("**", i):
            out.append(".*")
            i += 2
        elif g[i] == "*":
            out.append("[^/]*")
            i += 1
        elif g[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(g[i]))
            i += 1
    return re.compile("".join(out))


def matches(rel: str, globs: tuple[str, ...]) -> bool:
    return any(_glob_re(g).fullmatch(rel) for g in globs)


def _fd_inside(fd: int, root: Path) -> bool:
    """Linux: the opened file really lies under ``root`` (a parent dir swapped for a symlink after the walk looked
    is caught here). Elsewhere (tests on Windows) True."""
    link = f"/proc/self/fd/{fd}"
    if not os.path.exists(link):
        return True
    try:
        real = Path(os.readlink(link))
    except OSError:
        return False
    return real.is_relative_to(root)


def _read_nofollow(path: Path, root: Path | None = None) -> bytes | None:
    """A regular file's bytes, or None: refuses a symlink at the last component, a FIFO or device (lstat first, then
    a non-blocking open, so a FIFO the run left can never hang the waker), and with ``root`` a file whose real path
    is not under ``root``."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE:
            return None
        if root is not None and not _fd_inside(fd, root):
            return None
        chunks, left = [], MAX_FILE + 1
        while left > 0:
            b = os.read(fd, min(65536, left))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
        data = b"".join(chunks)
        return data if len(data) <= MAX_FILE else None
    finally:
        os.close(fd)


def collect(sandbox: Path, tree: Path, globs: tuple[str, ...], skip: set[str]) -> tuple[list[tuple[str, bytes]], list[str]]:
    """(changed files [(rel, bytes)], refused [rel why]) under ``sandbox`` that match ``globs`` and differ from
    ``tree``. Symlinked dirs are not entered; a symlink, an oversize or unreadable file is refused, never read."""
    changed: list[tuple[str, bytes]] = []
    refused: list[str] = []
    regs = [_glob_re(g) for g in globs]
    real_root = Path(os.path.realpath(sandbox))
    total = 0
    for root, dirs, files in os.walk(sandbox, followlinks=False):
        rroot = Path(root).relative_to(sandbox).as_posix()
        rroot = "" if rroot == "." else rroot + "/"
        dirs[:] = sorted(d for d in dirs if d != ".git" and not os.path.islink(os.path.join(root, d))
                         and (rroot + d) not in skip)
        for f in sorted(files):
            rel = rroot + f
            if rel in skip or not any(r.fullmatch(rel) for r in regs):
                continue
            if any(part.startswith(".") for part in rel.split("/")):
                refused.append(f"{rel} (a dot path)")
                continue
            src = Path(root) / f
            if os.path.islink(src):
                refused.append(f"{rel} (symlink)")
                continue
            data = _read_nofollow(src, real_root)
            if data is None:
                refused.append(f"{rel} (not a regular file, or over {MAX_FILE // 1048576} MB)")
                continue
            dest = tree / rel
            if dest.is_symlink():
                refused.append(f"{rel} (a symlink in the repo)")
                continue
            try:
                old = dest.read_bytes() if dest.is_file() else None
            except OSError:
                old = None
            if old != data:
                changed.append((rel, data))
                total += len(data)
                if len(changed) > MAX_FILES or total > MAX_TOTAL:
                    refused.append(f"stopped at {len(changed)} files, {total // 1048576} MB (caps {MAX_FILES} files, "
                                   f"{MAX_TOTAL // 1048576} MB)")
                    return changed, refused
    return changed, refused


def _write_into(tree: Path, changed: list[tuple[str, bytes]]) -> None:
    root = tree.resolve()
    for rel, data in changed:
        dest = (tree / rel)
        parent = dest.parent.resolve()
        if parent != root and root not in parent.parents:
            raise ValueError(f"{rel} leaves the worktree")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.is_symlink():
            raise ValueError(f"{rel} is a symlink in the worktree")
        dest.write_bytes(data)


def _sudo(user: str, *argv: str, keep_token: bool = False, path: str = "") -> list[str]:
    """``sudo -n -H -u <user> -- env PATH=<path> /bin/sh -c 'umask 027 && exec "$@"' sh <argv>``: the waker unit's
    UMask 0077 would carry over and leave the sandbox files unreadable to the waker (a member of the work uid's
    group), which reads them back; other uids get nothing."""
    head = ["sudo", "-n", "-H", "-u", user]
    if keep_token:
        head.append("--preserve-env=CLAUDE_CODE_OAUTH_TOKEN")
    return head + ["--", "env", f"PATH={path or SYS_PATH}", SH, "-c", UMASK, "sh", *argv]


def _kill_all(runner: Runner, user: str, cwd: Path) -> None:
    for i in range(KILL_PASSES):
        runner(_sudo(user, "pkill", "-KILL", "-u", user), input=None, cwd=cwd, env=minimal_env(), timeout=60)
        if i + 1 < KILL_PASSES:
            time.sleep(0.2)


def _share_tar(tar: Path, user: str) -> None:
    """The tar readable by the work uid's group only (the waker is a member), not by every local uid."""
    try:
        import grp   # noqa: PLC0415 - POSIX only
        os.chown(tar, -1, grp.getgrnam(user).gr_gid)
        os.chmod(tar, 0o640)
    except (ImportError, KeyError, OSError):
        os.chmod(tar, 0o644)   # tests on Windows; a box without the group falls back to the old mode


def _run_path(pw: ProjectWorkConfig) -> str:
    return ":".join([*(p.as_posix() for p in pw.path_prepend), SYS_PATH])


def job_prompt(base: str, job: Job, item) -> str:
    card = (item.extra or {}).get("card") if item is not None else None
    lines = [base.rstrip(), "", f"## Job {job.item}", "",
             f"- Item: {job.item} ({item.title if item is not None else '?'})",
             f"- Project: {job.project}",
             f"- The owner's answer: {job.option}",
             f"- The owner's words: {job.text.strip() or '(none: read the card and the review notes)'}"]
    if isinstance(card, dict):
        for k in ("question", "why"):
            if isinstance(card.get(k), str) and card[k].strip():
                lines.append(f"- Card {k}: {card[k].strip()}")
    if item is not None and item.body:
        lines += ["", "Item text:", "", item.body.strip()]
    return "\n".join(lines) + "\n"


def _merge(clone: Path, msg: str, sha: str):
    """Merge ``sha`` into the checkout. serve's own adapter commits answers in the same clone: wait out its
    ``index.lock`` (it holds it for a moment), never merge over its half-done commit (staged changes), retry a lock
    collision. A failed merge is aborted."""
    from dragonos.waker.state import Proc   # noqa: PLC0415
    lock = clone / ".git" / "index.lock"
    p = Proc(1, "", "index.lock held")
    for _ in range(4):
        for _ in range(30):
            if not lock.exists():
                break
            time.sleep(1)
        if _git(clone, "diff", "--cached", "--quiet").returncode != 0:
            return Proc(1, "", "the clone has staged changes (an answer commit in progress or left half done)")
        p = _git(clone, *IDENTITY, "merge", "--no-ff", "--no-edit", "-m", f"Merge {msg}", sha)
        if p.returncode == 0:
            return p
        _git(clone, "merge", "--abort")
        if "index.lock" not in (p.stderr or "") + (p.stdout or ""):
            return p
        time.sleep(2)
    return p


def _fail(store: Store, job: Job, what: str, detail: str) -> str:
    cid = cards.upsert(store, f"pwork:{job.item}", title=f"Work run for {job.item}: {what}",
                       body=f"The owner answered {job.option} on {job.item}; the box work run did not land.\n\n"
                            f"{detail}\n\nThe sandbox copy is kept for a look. Answer the draft again on the "
                            "laptop, or re-queue with `dragonos waker run-project <item>`.",
                       project=None).id
    return cid


def _counts(row: dict) -> bool:
    """One count per run: a project run's "started" row (its outcome row is not counted again); every generic
    work-run row as before."""
    return not str(row.get("plan", "")).startswith("project:") or row.get("status") == "started"


def drain(cfg: Config, store: Store, runner: Runner, sd: Path, now: datetime, local_date: str) -> Outcome | None:
    """Run the oldest queued project job, if any and allowed. None when there is nothing to do."""
    q = _load_queue(sd)
    if not q["queue"]:
        return None
    w = cfg.waker.work
    raw = q["queue"][0]
    try:
        job = Job(**{k: raw.get(k, "") for k in Job.__dataclass_fields__})
    except TypeError:
        job = None
    if job is None or job.project not in w.projects:
        q["queue"].pop(0)
        write_json(sd / QUEUE, q)
        return Outcome(f"project work {raw.get('item')}: project no longer listed, dropped")
    if not w.user or w.user == getpass.getuser() or w.sandbox_dir is None:
        cid = cards.upsert(store, "pwork-setup", title="Dragon waker: project work runs need waker.work.user "
                                                       "(a separate uid) and waker.work.sandbox_dir",
                           body=f"{job.item} waits in the queue ({len(q['queue'])} queued).").id
        return Outcome(f"project work {job.item}: no work uid or sandbox, card {cid}")
    _, today = counts([r for r in read_rows(sd / WORKS) if _counts(r)], now, local_date)
    if today >= w.max_runs_day:
        cid = cards.upsert(store, f"work-cap:{local_date}", title=f"Dragon waker: {w.max_runs_day} work runs today, "
                                                                  "the cap",
                           body=f"{job.item} waits until tomorrow ({len(q['queue'])} queued).").id
        return Outcome(f"project work {job.item}: day cap, card {cid}")
    try:
        with Lock(sd / "work.lock"):
            # dequeued and counted BEFORE the run: a crash, an OOM or a unit-timeout kill never loops the job
            q = _load_queue(sd)
            q["queue"] = [j for j in q["queue"] if j.get("key") != job.key]
            write_json(sd / QUEUE, q)
            append_row(sd / WORKS, {"ts": iso(now), "local_date": local_date, "item": job.item,
                                    "plan": f"project:{job.project}", "status": "started"}, now)
            try:
                res = _run(cfg, store, runner, sd, job, now, local_date)
            except Exception as e:  # noqa: BLE001 - any error is a card, never a retry loop
                cid = _fail(store, job, "the launcher failed", f"{type(e).__name__}: {e}")
                res = Outcome(f"project work {job.item}: launcher error {type(e).__name__} | card {cid}")
    except Busy:
        return Outcome(f"project work {job.item}: another work run holds the lock, next wake")
    if res.limit:   # a usage stop: the job goes back to the head of the queue for after the resume
        q = _load_queue(sd)
        q["queue"].insert(0, asdict(job))
        write_json(sd / QUEUE, q)
    return res


def _run(cfg: Config, store: Store, runner: Runner, sd: Path, job: Job, now: datetime, local_date: str) -> Outcome:
    w = cfg.waker.work
    pw = w.projects[job.project]
    row = {"ts": iso(now), "local_date": local_date, "item": job.item, "plan": f"project:{job.project}",
           "option": job.option}

    def failed(what: str, detail: str, **extra) -> Outcome:
        cid = _fail(store, job, what, detail)
        append_row(sd / WORKS, {**row, **extra, "status": "failed", "why": what}, now)
        return Outcome(f"project work {job.item} ({job.project}): {what} | card {cid}")

    base_dir = w.repos_dir or cfg.repos_dir
    if not base_dir or not ITEM_RE.fullmatch(job.item):
        return failed("no repos dir or a bad item id", "Set repos_dir (or waker.work.repos_dir).")
    root = Path(base_dir).resolve()
    clone = (root / job.project).resolve()
    if clone.parent != root or not (clone / ".git").exists():
        return failed("no project clone", f"No clone named {job.project} in the repos dir.")
    try:
        prompt = Path(pw.prompt).read_text(encoding="utf-8")
    except OSError as e:
        return failed("prompt unreadable", f"{pw.prompt.name}: {e}")
    current = _git(clone, "symbolic-ref", "--short", "HEAD").stdout.strip()
    base = pw.base or current
    if not base or current != base:
        return failed("clone not on its base branch",
                      f"The clone is on {current or 'a detached HEAD'}, the run lands on {base or '?'}.")
    sandbox = Path(w.sandbox_dir)
    wt_root = root / WORK_DIR
    tree = wt_root / job.item
    copy = sandbox / RUNS_DIR / job.item
    tar = sandbox / IN_DIR / f"{job.item}.tar"
    item = None
    try:
        item = store.get(job.item)
    except KeyError:
        pass

    # 1. the trusted worktree, at the base branch
    if tree.exists():
        _git(clone, "worktree", "remove", "--force", str(tree))
    _git(clone, "worktree", "prune")
    wt_root.mkdir(parents=True, exist_ok=True)
    p = _git(clone, "worktree", "add", "--detach", str(tree), base)
    if p.returncode != 0:
        return failed("worktree failed", (p.stderr or p.stdout).strip()[:300])
    start = _git(tree, "rev-parse", "HEAD").stdout.strip()

    # 2. the sandbox copy, made by the work uid from an archive the waker wrote
    tar.parent.mkdir(parents=True, exist_ok=True)
    tar.unlink(missing_ok=True)
    p = _git(tree, "archive", "--format=tar", "-o", str(tar), "HEAD")
    if p.returncode != 0:
        return failed("archive failed", (p.stderr or p.stdout).strip()[:300])
    _share_tar(tar, w.user)
    p = runner(_sudo(w.user, SH, "-c", EXTRACT, "sh", str(copy), str(tar)), input=None, cwd=sandbox,
               env=minimal_env(), timeout=600)
    if p.returncode != 0:
        return failed("sandbox copy failed", (p.stderr or p.stdout).strip()[:300])
    for rel, target in pw.links:
        p = runner(_sudo(w.user, "ln", "-sfn", "--", str(target), str(copy / rel)), input=None, cwd=sandbox,
                   env=minimal_env(), timeout=60)
        if p.returncode != 0:
            return failed("sandbox link failed", f"{rel}: {(p.stderr or p.stdout).strip()[:200]}")

    # 3. the model, as the work uid, in the copy
    model = pw.model or w.model
    allow = (*PROJECT_ALLOW, *pw.allow)
    argv = claude_argv(cfg.claude_cli or "claude", model, tools=None, allow=allow, deny=PROJECT_DENY)
    proc = runner(_sudo(w.user, *argv, keep_token=True, path=_run_path(pw)), input=job_prompt(prompt, job, item),
                  cwd=copy, env=minimal_env(), timeout=pw.timeout_s or w.timeout_s)
    _kill_all(runner, w.user, sandbox)
    env_out = parse_envelope(proc.returncode, proc.stdout, proc.stderr)
    row.update(rc=proc.returncode, usage=env_out.usage, total_cost_usd=env_out.cost, model=model)
    if env_out.limit:
        append_row(sd / WORKS, {**row, "status": "limit"}, now)
        _git(clone, "worktree", "remove", "--force", str(tree))
        return Outcome(f"project work {job.item}: stopped ({env_out.limit}); queued again", limit=env_out.limit)
    res = _result(env_out.result) if env_out.ok else {"status": "blocked", "title": job.item,
                                                       "summary": env_out.error or "run failed"}
    row.update(title=res["title"], summary=res["summary"])
    if res["status"] != "ready":
        _git(clone, "worktree", "remove", "--force", str(tree))
        return failed(f"the run says {res['status']}", res["summary"])

    # 4. read back the allowed files only, commit them in the trusted worktree
    changed, refused = collect(copy, tree, pw.paths, {rel for rel, _ in pw.links})
    note = f"\n\nNot taken: {', '.join(refused[:10])}" if refused else ""
    if not changed:
        _git(clone, "worktree", "remove", "--force", str(tree))
        return failed("no allowed file changed", f"{res['summary']}{note}")
    if len(changed) > MAX_FILES or sum(len(d) for _, d in changed) > MAX_TOTAL:
        _git(clone, "worktree", "remove", "--force", str(tree))
        return failed("too many files", f"over {MAX_FILES} changed files or {MAX_TOTAL // 1048576} MB.")
    rels = [rel for rel, _ in changed]
    missing = [g for g in pw.require if not any(_glob_re(g).fullmatch(r) for r in rels)]
    if missing:
        _git(clone, "worktree", "remove", "--force", str(tree))
        return failed("a required file is missing", f"Nothing changed under {', '.join(missing)}. "
                                                    f"{res['summary']}{note}")
    try:
        _write_into(tree, changed)
    except (OSError, ValueError) as e:
        _git(clone, "worktree", "remove", "--force", str(tree))
        return failed("copy back failed", str(e))
    msg = f"dragonos work {job.item}: {res['title']}"
    for args in (("add", "--", *rels),
                 (*IDENTITY, "commit", "-q", "--no-verify", "-m", msg, "-m",
                  f"{res['summary']}\n\nOwner answer: {job.option}. Files: {len(rels)}.")):
        p = _git(tree, *args)
        if p.returncode != 0:
            _git(clone, "worktree", "remove", "--force", str(tree))
            return failed("commit failed", (p.stderr or p.stdout).strip()[:300])
    sha = _git(tree, "rev-parse", "HEAD").stdout.strip()
    if sha == start:
        _git(clone, "worktree", "remove", "--force", str(tree))
        return failed("commit failed", "nothing was committed")

    # 5. verify, as the work uid, on a fresh copy of that commit
    check = sandbox / RUNS_DIR / f"{job.item}-verify"
    if pw.verify:
        vtar = sandbox / IN_DIR / f"{job.item}-verify.tar"
        vtar.unlink(missing_ok=True)
        _git(tree, "archive", "--format=tar", "-o", str(vtar), "HEAD")
        _share_tar(vtar, w.user)
        p = runner(_sudo(w.user, SH, "-c", EXTRACT, "sh", str(check), str(vtar)), input=None, cwd=sandbox,
                   env=minimal_env(), timeout=600)
        for rel, target in pw.links:
            if p.returncode == 0:
                p = runner(_sudo(w.user, "ln", "-sfn", "--", str(target), str(check / rel)), input=None,
                           cwd=sandbox, env=minimal_env(), timeout=60)
        for v in pw.verify:
            if p.returncode != 0:
                break
            p = runner(_sudo(w.user, *v, path=_run_path(pw)), input=None, cwd=check, env=minimal_env(),
                       timeout=VERIFY_TIMEOUT)
            if p.returncode != 0:
                p = type(p)(p.returncode, p.stdout, f"{' '.join(v)}: " + (p.stderr or p.stdout)[-400:])
        _kill_all(runner, w.user, sandbox)
        vtar.unlink(missing_ok=True)
        if p.returncode != 0:
            _git(clone, "worktree", "remove", "--force", str(tree))
            return failed("verify failed", p.stderr.strip()[-500:], sha=sha)

    # 6. land: merge into the clone's checked-out base branch (the adapter pushes it)
    if _git(clone, "symbolic-ref", "--short", "HEAD").stdout.strip() != base:
        _git(clone, "worktree", "remove", "--force", str(tree))
        return failed("clone left its base branch", f"Not merged; commit {sha[:12]} is unreferenced.")
    p = _merge(clone, msg, sha)
    if p.returncode != 0:
        _git(clone, "worktree", "remove", "--force", str(tree))
        return failed("merge failed", (p.stderr or p.stdout).strip()[:300], sha=sha)
    merged = _git(clone, "rev-parse", "HEAD").stdout.strip()
    _git(clone, "worktree", "remove", "--force", str(tree))
    runner(_sudo(w.user, SH, "-c", REMOVE, "sh", str(copy), str(check)), input=None, cwd=sandbox,
           env=minimal_env(), timeout=600)
    tar.unlink(missing_ok=True)
    append_row(sd / WORKS, {**row, "status": "landed", "sha": sha, "merge": merged, "files": rels}, now)
    return Outcome(f"project work {job.item} ({job.project}): landed {sha[:12]} on {base} ({len(rels)} files) | "
                   f"{res['summary']}{note}")
