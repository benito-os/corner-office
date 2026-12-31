"""Collect the facts of a release (design section 2, Collect). Read only, two ways:

- ``collect_git(path, ...)``: a local clone with git plumbing; no network. PRs are read from the first-parent
  history: a merge whose subject names ``#<n>`` or a squash commit ending ``(#<n>)`` is that PR; every other
  first-parent commit is "not from a PR" (a merge of a branch counts as one line). CI is not read.
- ``collect_github(gh, ...)``: GitHub REST, GET only, through ``GitHubAPI`` (``gh.get``). At most 60 calls and 45
  seconds (N5); over either, or over 300 files, ``files_complete`` is false and the card says so.

Neither writes anything or runs a model. ``ReleaseFacts.notes`` says what could not be read."""
from __future__ import annotations

import base64
import hashlib
import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Callable

from dragonos import images as _images
from dragonos.adapters.github_api import (UNKNOWN, GitHubError, checks_state, get_commit, get_compare, get_file,
                                          quote_repo)
from dragonos.release import evidence as _evidence
from dragonos.release import flags as _flags
from dragonos.release.model import MAX_CALLS, MAX_FILES, MAX_SECONDS, SHA_RE, ReleaseFacts, latest, tag_key

PR_MERGE_RE = re.compile(r"^Merge (?:PR|pull request) #(\d+)\b[: ]*(?:from \S+)?\s*(.*)$")
PR_SQUASH_RE = re.compile(r"^(.*\S)\s+\(#(\d+)\)$")
PATCH_MAX_BYTES = 16 * 1024 * 1024
BINARY_RE = re.compile(r"\.(png|jpe?g|gif|webp|ico|pdf|zip|gz|woff2?|ttf|otf|mp4|mp3|wav|jar|apk|bin)$", re.IGNORECASE)
GIT_TIMEOUT = 60


def _version(text: str | None, pattern: str | None) -> str | None:
    if not text or not pattern:
        return None
    m = re.search(pattern, text, re.MULTILINE)
    return m.group(1).strip() if m else None


def parse_patch(text: str) -> dict[str, dict]:
    """``{path: {"added": [lines], "removed": n}}`` from a unified diff (``git diff`` with ``diff --git`` headers)."""
    out: dict[str, dict] = {}
    current = None
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            current = None
            continue
        if line.startswith("+++ "):
            target = line[4:]
            current = target[2:] if target.startswith("b/") else None
            if current is not None:
                out.setdefault(current, {"added": [], "removed": 0})
            continue
        if line.startswith("--- ") or current is None:
            continue
        if line.startswith("+"):
            out[current]["added"].append(line[1:])
        elif line.startswith("-"):
            out[current]["removed"] += 1
    return out


def _hunk(patch: str) -> dict:
    """One file's ``patch`` text from the API (hunks only, no headers)."""
    added, removed = [], 0
    for line in patch.split("\n"):
        if line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return {"added": added, "removed": removed}


def _pr_of(subject: str, merge: bool) -> tuple[int, str] | None:
    if merge:
        m = PR_MERGE_RE.match(subject)
        return (int(m.group(1)), m.group(2).strip()) if m else None
    m = PR_SQUASH_RE.match(subject)
    return (int(m.group(2)), m.group(1)) if m else None


# -- git mode -------------------------------------------------------------------------------------------------------
class _Git:
    def __init__(self, path: Path, git: str = "git"):
        self.path = Path(path)
        self.git = git
        # never let the caller's GIT_DIR or GIT_WORK_TREE point the plumbing elsewhere
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env["GIT_TERMINAL_PROMPT"] = "0"

    def run(self, *args: str, binary: bool = False) -> subprocess.CompletedProcess:
        return subprocess.run([self.git, "-C", str(self.path), "-c", "core.quotepath=off", *args],
                              capture_output=True, env=self.env, timeout=GIT_TIMEOUT, text=not binary,
                              **({} if binary else {"encoding": "utf-8", "errors": "replace"}))

    def out(self, *args: str) -> str | None:
        r = self.run(*args)
        return r.stdout if r.returncode == 0 else None

    def ok(self, *args: str) -> bool:
        return self.run(*args).returncode == 0

    def commit(self, ref: str) -> str | None:
        got = self.out("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        sha = got.strip() if got else ""
        return sha if SHA_RE.fullmatch(sha) else None

    def show(self, sha: str, path: str) -> str | None:
        return self.out("show", f"{sha}:{path}")

    def show_bytes(self, sha: str, path: str) -> bytes | None:
        r = self.run("show", f"{sha}:{path}", binary=True)
        return r.stdout if r.returncode == 0 else None

    def ancestor(self, a: str, b: str) -> bool:
        return self.ok("merge-base", "--is-ancestor", a, b)


def _main_sha(g: _Git, main_ref: str | None) -> tuple[str, str | None]:
    refs = [main_ref] if main_ref else ["refs/remotes/origin/main", "refs/heads/main"]
    for ref in refs:
        sha = g.commit(ref)
        if sha:
            return ref, sha
    return refs[0], None


def collect_git(path: str | Path, *, repo: str, from_tag: str, to_ref: str, tag: str | None = None,
                version_file: tuple[str, str] | None = None, evidence: str = "docs/releases/{tag}.md",
                main_ref: str | None = None, git: str = "git") -> ReleaseFacts:
    g = _Git(Path(path), git)
    f = ReleaseFacts(repo=repo, from_tag=from_tag, to_ref=to_ref, mode="git", tag=tag, tag_given=tag is not None,
                     checks="not read")
    f.notes.append("CI is not read from a local clone")
    f.from_sha, f.to_sha = g.commit(f"refs/tags/{from_tag}") or g.commit(from_tag), g.commit(to_ref)
    if f.from_sha is None:
        f.notes.append(f"from-tag {from_tag} not found in the clone")
    if f.to_sha is None:
        f.notes.append(f"to-ref {to_ref} not found in the clone")
    if f.from_sha is None or f.to_sha is None:
        f.files_complete = False
        return f
    f.compare_url = f"https://github.com/{repo}/compare/{from_tag}...{f.to_sha[:12]}"
    f.from_is_ancestor = g.ancestor(f.from_sha, f.to_sha)
    f.main_ref, main = _main_sha(g, main_ref)
    f.on_main = g.ancestor(f.to_sha, main) if main else None
    if main is None:
        f.notes.append(f"no main branch in the clone ({f.main_ref})")
    if version_file:
        f.version_path = version_file[0]
        f.version_text = _version(g.show(f.to_sha, version_file[0]), version_file[1])
    if f.tag is None and f.version_text:
        f.tag = "v" + f.version_text
    if f.tag:
        f.tag_at = g.commit(f"refs/tags/{f.tag}")
    if main is not None:
        listed = g.out("tag", "--merged", main, "--list", "v*")
        if listed is None:
            f.notes.append("the release tags on main could not be read")
        else:
            f.latest_tag = latest(t for t in listed.split() if not _own_tag(f, t))
    _git_history(g, f)
    _git_files(g, f)
    _evidence_and_images(f, lambda p: g.show(f.to_sha, p), lambda p: g.show_bytes(f.to_sha, p),
                         lambda sha: _git_review(g, sha, f.to_sha), evidence)
    return f


def _own_tag(f: ReleaseFacts, tag: str) -> bool:
    """The release's own tag, already pushed at the release commit (a deploy that failed after the tag push): it is
    not "the last release", so the latest-tag rule leaves it out and ``--from <previous tag>`` works again."""
    return bool(f.tag) and tag == f.tag and f.tag_at is not None and f.tag_at == f.to_sha


def _git_history(g: _Git, f: ReleaseFacts) -> None:
    log = g.out("log", "--first-parent", "--reverse", "--format=%H%x00%P%x00%s%x00%b%x1e",
                f"{f.from_sha}..{f.to_sha}") or ""
    for record in log.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        sha, parents, subject, body = (record.split("\x00") + ["", "", ""])[:4]
        parents = parents.split()
        merge = len(parents) > 1
        pr = _pr_of(subject, merge)
        if pr is not None:
            n, title = pr
            if merge and not title:
                title = next((x.strip() for x in body.splitlines() if x.strip()), subject)
            base = parents[0] if parents else f.from_sha
            files = (g.out("diff", "--name-only", "-M", base, sha) or "").split()
            f.prs.append({"n": n, "title": title, "labels": [], "files": files, "sha": sha})
            continue
        commits = 1
        if merge:
            count = g.out("rev-list", "--count", f"{parents[0]}..{sha}")
            commits = int(count.strip()) - 1 if count and count.strip().isdigit() else 0
        f.loose.append({"sha": sha, "subject": subject, "commits": commits})


def _git_files(g: _Git, f: ReleaseFacts) -> None:
    raw = g.out("diff", "--name-status", "-M", "-z", f.from_sha, f.to_sha) or ""
    parts = raw.split("\x00")
    files, i = [], 0
    while i < len(parts) and parts[i]:
        status = parts[i]
        if status[:1] in ("R", "C"):
            files.append({"path": parts[i + 2], "status": status[:1], "previous": parts[i + 1]})
            i += 3
        else:
            files.append({"path": parts[i + 1], "status": status[:1], "previous": None})
            i += 2
    if len(files) > MAX_FILES:
        f.files_complete = False
        f.notes.append(f"{len(files)} files changed; the first {MAX_FILES} are read")
        files = files[:MAX_FILES]
    f.files = files
    patch = g.out("diff", "-U0", "--no-color", "--no-ext-diff", "-M", f.from_sha, f.to_sha)
    if patch is None or len(patch) > PATCH_MAX_BYTES:
        f.files_complete = False
        f.notes.append("the diff was not fully read")
    else:
        keep = {x["path"] for x in files}
        f.patches = {p: v for p, v in parse_patch(patch).items() if p in keep}
    for entry in files:
        if _flags.MANIFESTS.search(entry["path"]):
            old = entry["previous"] or entry["path"]
            f.manifests[entry["path"]] = {"from": None if entry["status"] == "A" else g.show(f.from_sha, old),
                                          "to": None if entry["status"] == "D" else g.show(f.to_sha, entry["path"])}


def _git_review(g: _Git, reviewed: str, to_sha: str) -> dict:
    if g.commit(reviewed) is None:
        return {"reviewed_sha": reviewed, "ancestor": False, "changed": []}
    # --no-renames: a move from code into docs/releases/ lists the code path as deleted, so it is a code change
    changed = (g.out("diff", "--name-only", "--no-renames", reviewed, to_sha) or "").split()
    return {"reviewed_sha": reviewed, "ancestor": g.ancestor(reviewed, to_sha), "changed": changed}


def _evidence_and_images(f: ReleaseFacts, read_text: Callable[[str], str | None],
                         read_bytes: Callable[[str], bytes | None], review: Callable[[str], dict],
                         evidence: str) -> None:
    if not f.tag:
        return
    f.evidence_path = evidence.format(tag=f.tag)
    f.evidence_text = read_text(f.evidence_path)
    if f.evidence_text is None:
        return
    ev = _evidence.parse(f.evidence_text, tag=f.tag, from_tag=f.from_tag)
    reviewed = str(ev.front.get("reviewed_sha") or "")
    if SHA_RE.fullmatch(reviewed):
        f.review = review(reviewed)
    image_data: dict[str, bytes] = {}
    f._image_data = image_data   # type: ignore[attr-defined] - the bytes ``filing.file`` attaches; never printed
    for spec in ev.images:
        entry = dict(spec, id=None, error=None)
        data = read_bytes(spec["file"]) if not spec["file"].startswith("/") and ".." not in spec["file"] else None
        if data is None:
            entry["error"] = "not found at the to-commit"
        else:
            try:
                body, ext, _w, _h = _images.prepare(data)
                entry["id"] = f"{hashlib.sha256(body).hexdigest()}.{ext}"
                image_data[spec["file"]] = data
            except _images.ImageError as e:
                entry["error"] = str(e)
        f.images.append(entry)


# -- API mode -------------------------------------------------------------------------------------------------------
class BudgetSpent(Exception):
    pass


class _Budget:
    """``gh.get`` with a call and time budget (N5)."""

    def __init__(self, gh, max_calls: int, max_seconds: float, clock: Callable[[], float]):
        self.gh, self.max_calls, self.max_seconds, self.clock = gh, max_calls, max_seconds, clock
        self.calls = 0
        self.start = clock()

    def get(self, path: str):
        if self.calls >= self.max_calls or self.clock() - self.start >= self.max_seconds:
            raise BudgetSpent(f"budget spent ({self.calls} calls)")
        self.calls += 1
        return self.gh.get(path)


def _q(ref: str) -> str:
    return urllib.parse.quote(ref, safe="")


def _content(b: _Budget, repo: str, path: str, ref: str, *, binary: bool = False):
    raw = get_file(b, repo, path, ref)
    if raw is None:
        return None
    return raw if binary else raw.decode("utf-8", errors="replace")


def _commit_sha(b: _Budget, repo: str, ref: str) -> tuple[str | None, str]:
    data = get_commit(b, repo, ref)
    sha = str(data.get("sha") or "")
    date = str(((data.get("commit") or {}).get("committer") or {}).get("date") or "")
    return (sha if SHA_RE.fullmatch(sha) else None), date


def collect_github(gh, *, repo: str, from_tag: str, to_ref: str, tag: str | None = None,
                   version_file: tuple[str, str] | None = None, evidence: str = "docs/releases/{tag}.md",
                   main_ref: str = "main", clock: Callable[[], float] = time.monotonic,
                   max_calls: int = MAX_CALLS, max_seconds: float = MAX_SECONDS) -> ReleaseFacts:
    b = _Budget(gh, max_calls, max_seconds, clock)
    f = ReleaseFacts(repo=repo, from_tag=from_tag, to_ref=to_ref, mode="api", tag=tag, tag_given=tag is not None,
                     main_ref=main_ref, checks="not read")
    r = quote_repo(repo)
    try:
        f.from_sha, from_date = _commit_sha(b, repo, from_tag)
        f.to_sha, _ = _commit_sha(b, repo, to_ref)
        if f.from_sha is None or f.to_sha is None:
            f.notes.append("a ref did not resolve")
            f.files_complete = False
            return f
        f.compare_url = f"https://github.com/{repo}/compare/{from_tag}...{f.to_sha[:12]}"
        range_shas = _api_compare(b, r, f)
        main = get_compare(b, repo, f.to_sha, main_ref)
        f.on_main = isinstance(main, dict) and main.get("behind_by") == 0 \
            and main.get("status") in ("ahead", "identical")
        if version_file:
            f.version_path = version_file[0]
            f.version_text = _version(_content(b, repo, version_file[0], f.to_sha), version_file[1])
        if f.tag is None and f.version_text:
            f.tag = "v" + f.version_text
        if f.tag:
            f.tag_at = _api_tag(b, r, f.tag)
        f.latest_tag = _api_latest(b, repo, main_ref, skip=f.tag if _own_tag(f, f.tag or "") else None)
        if f.latest_tag is None:
            f.notes.append("the release tags on main could not be read")
        _api_prs(b, r, f, range_shas, from_date)
        status = _optional(b, f"/repos/{r}/commits/{f.to_sha}/status")
        runs = _optional(b, f"/repos/{r}/commits/{f.to_sha}/check-runs?per_page=100")
        f.checks = checks_state(status, runs)
        if (status is None or runs is None) and f.checks != "failure":
            f.checks = UNKNOWN
        for entry in f.files:
            if _flags.MANIFESTS.search(entry["path"]):
                old = entry["previous"] or entry["path"]
                f.manifests[entry["path"]] = {
                    "from": None if entry["status"] == "A" else _content(b, repo, old, f.from_sha),
                    "to": None if entry["status"] == "D" else _content(b, repo, entry["path"], f.to_sha)}
        _evidence_and_images(f, lambda p: _content(b, repo, p, f.to_sha),
                             lambda p: _content(b, repo, p, f.to_sha, binary=True),
                             lambda sha: _api_review(b, repo, sha, f.to_sha), evidence)
    except BudgetSpent as e:
        f.files_complete = False
        f.notes.append(str(e))
    finally:
        f.calls = b.calls
    return f


def _optional(b: _Budget, path: str):
    try:
        return b.get(path)
    except GitHubError as e:
        if e.status in (403, 404):
            return None
        raise


def _api_compare(b: _Budget, r: str, f: ReleaseFacts) -> list[str]:
    """Commits of the range (all pages) and the files of page one; the range's shas in order."""
    commits: list[dict] = []
    missing: list[str] = []
    page = 1
    while True:
        data = get_compare(b, f.repo, f.from_sha, f.to_sha, page=page)
        if page == 1:
            f.from_is_ancestor = data.get("behind_by") == 0
            files = [x for x in data.get("files") or [] if isinstance(x, dict)]
            if len(files) >= MAX_FILES:
                f.files_complete = False
                f.notes.append(f"{MAX_FILES} files or more changed; the first {MAX_FILES} are read")
            for x in files[:MAX_FILES]:
                status = {"added": "A", "removed": "D", "renamed": "R", "copied": "C"}.get(x.get("status"), "M")
                f.files.append({"path": str(x.get("filename")), "status": status,
                                "previous": x.get("previous_filename")})
                if isinstance(x.get("patch"), str):
                    f.patches[str(x.get("filename"))] = _hunk(x["patch"])
                elif not BINARY_RE.search(str(x.get("filename"))) and x.get("changes") != 0:   # a pure rename: no lines
                    missing.append(str(x.get("filename")))   # too large for the API's patch: its lines were not read
        got = [c for c in data.get("commits") or [] if isinstance(c, dict)]
        commits += got
        total = data.get("total_commits")
        if not got or len(got) < 100 or (isinstance(total, int) and len(commits) >= total):
            break
        page += 1
    if missing:   # a flag with no match then reads "unknown", never "no match"
        f.files_complete = False
        f.notes.append(f"{len(missing)} file(s) came without a patch (too large): their added lines were not read")
    f._commits = commits   # type: ignore[attr-defined] - read by _api_prs, never printed
    return [str(c.get("sha")) for c in commits]


def _api_latest(b: _Budget, repo: str, main_ref: str, skip: str | None = None) -> str | None:
    """The highest vX.Y.Z tag on the first page of tags whose commit is on main (at most 3 compares), leaving out
    ``skip`` (the release's own tag at the release commit); None when the tags cannot be read."""
    try:
        data = b.get(f"/repos/{quote_repo(repo)}/tags?per_page=100")
    except GitHubError as e:
        if e.status in (403, 404):
            return None
        raise
    tags = {str(t.get("name")): str((t.get("commit") or {}).get("sha") or "") for t in data
            if isinstance(t, dict)} if isinstance(data, list) else {}
    for name in sorted((t for t in tags if latest([t]) and t != skip), key=tag_key, reverse=True)[:3]:
        cmp = get_compare(b, repo, tags[name], main_ref)
        if cmp.get("behind_by") == 0:
            return name
    return None


def _api_tag(b: _Budget, r: str, tag: str) -> str | None:
    try:
        ref = b.get(f"/repos/{r}/git/ref/tags/{_q(tag)}")
    except GitHubError as e:
        if e.status == 404:
            return None
        raise
    obj = ref.get("object") if isinstance(ref, dict) else None
    if not isinstance(obj, dict):
        return None
    if obj.get("type") == "tag":
        tag_obj = b.get(f"/repos/{r}/git/tags/{obj.get('sha')}")
        obj = tag_obj.get("object") if isinstance(tag_obj, dict) else {}
    sha = str((obj or {}).get("sha") or "")
    return sha if SHA_RE.fullmatch(sha) else None


def _api_prs(b: _Budget, r: str, f: ReleaseFacts, range_shas: list[str], from_date: str) -> None:
    in_range = set(range_shas)
    kept: list[dict] = []
    page = 1
    while True:
        data = b.get(f"/repos/{r}/pulls?state=closed&sort=updated&direction=desc&per_page=50&page={page}")
        prs = [p for p in data if isinstance(p, dict)] if isinstance(data, list) else []
        for p in prs:
            if p.get("merge_commit_sha") in in_range and p.get("merged_at"):
                kept.append(p)
        older = bool(from_date) and any(str(p.get("updated_at") or "") < from_date for p in prs)
        if len(prs) < 50 or older:
            break
        page += 1
    covered: set[str] = set()
    for p in sorted(kept, key=lambda p: range_shas.index(p["merge_commit_sha"])):
        n = int(p.get("number"))
        files = b.get(f"/repos/{r}/pulls/{n}/files?per_page=100")
        commits = b.get(f"/repos/{r}/pulls/{n}/commits?per_page=100")
        covered.add(p["merge_commit_sha"])
        covered |= {str(c.get("sha")) for c in commits if isinstance(c, dict)} if isinstance(commits, list) else set()
        f.prs.append({"n": n, "title": str(p.get("title") or ""),
                      "labels": [str(x.get("name")) for x in p.get("labels") or [] if isinstance(x, dict)],
                      "files": [str(x.get("filename")) for x in files if isinstance(x, dict)]
                      if isinstance(files, list) else [],
                      "sha": p["merge_commit_sha"]})
    for c in getattr(f, "_commits", []):
        sha = str(c.get("sha"))
        if sha in covered:
            continue
        subject = str((c.get("commit") or {}).get("message") or "").split("\n", 1)[0]
        f.loose.append({"sha": sha, "subject": subject, "commits": 1})


def _api_review(b: _Budget, r: str, reviewed: str, to_sha: str) -> dict:
    try:
        data = get_compare(b, r, reviewed, to_sha)
    except GitHubError as e:
        if e.status == 404:
            return {"reviewed_sha": reviewed, "ancestor": False, "changed": []}
        raise
    data = data if isinstance(data, dict) else {}
    files = [x for x in data.get("files") or [] if isinstance(x, dict)]
    changed = []
    for x in files:   # a rename counts its old path too: a move out of the code is a code change
        changed += [str(x.get("filename"))] + ([str(x["previous_filename"])] if x.get("previous_filename") else [])
    return {"reviewed_sha": reviewed, "ancestor": data.get("behind_by") == 0, "changed": changed,
            "complete": len(files) < MAX_FILES}   # a capped list may hide a code change: never fresh
