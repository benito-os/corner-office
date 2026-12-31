import subprocess
from pathlib import Path

import pytest

from dragonos.lanes import branch
from dragonos.lanes.branch import BranchError, BranchState, branch_name
from dragonos.lanes.worktree import ensure

B = "dragon/X-1"


@pytest.fixture(autouse=True)
def git_env(monkeypatch):
    for k, v in {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com",
                 "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com",
                 "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign",
                 "GIT_CONFIG_VALUE_0": "false"}.items():
        monkeypatch.setenv(k, v)


def git(cwd: Path, *args: str) -> str:
    p = subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=cwd,
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def commit(cwd: Path, name: str, text: str = "x") -> str:
    (cwd / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", name)
    return git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    """(seed, work): a bare origin on main; seed pushes to it, work is a plain clone."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", origin.as_posix())
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    commit(seed, "a.txt")
    git(seed, "remote", "add", "origin", origin.as_posix())
    git(seed, "push", "-q", "origin", "main")
    git(tmp_path, "clone", "-q", origin.as_posix(), "work")
    return seed, tmp_path / "work"


@pytest.fixture
def lane(tmp_path) -> Path:
    """Where the lane's worktree goes (v0.10.1: ``prepare`` became ``worktree.ensure``)."""
    return tmp_path / "lanes" / "p" / "X-1"


def current(cwd):
    return git(cwd, "symbolic-ref", "--short", "HEAD")


def start(work: Path, lane: Path, **kw) -> BranchState:
    return ensure(work.as_posix(), lane, "X-1", **kw)


def test_branch_name():
    assert branch_name("X-1") == "dragon/X-1"


def test_fresh_branch_from_origin_default(repos, lane):
    seed, work = repos
    main = git(work, "rev-parse", "origin/main")
    st = start(work, lane)
    assert st == BranchState(git=True, branch=B, head=main, note="", origin=True,
                             path=lane.as_posix(), created=True, cwd=lane.as_posix())
    assert current(lane) == B and current(work) == "main"
    # never tracks the default branch
    p = subprocess.run(["git", "rev-parse", "--abbrev-ref", f"{B}@{{upstream}}"], cwd=work,
                       capture_output=True, text=True)
    assert p.returncode != 0


def test_remote_branch_tracked(repos, lane):
    seed, work = repos
    git(seed, "checkout", "-q", "-b", B)
    tip = commit(seed, "b.txt")
    git(seed, "push", "-q", "origin", B)
    st = start(work, lane)
    assert current(lane) == B and st.head == tip and st.note == ""
    assert git(work, "rev-parse", "--abbrev-ref", f"{B}@{{upstream}}") == f"origin/{B}"


def _pushed_lane(repos, lane):
    seed, work = repos
    start(work, lane)
    commit(lane, "w1.txt")
    assert branch.push(lane.as_posix(), "X-1") is None
    git(seed, "fetch", "-q", "origin")
    git(seed, "checkout", "-q", "-b", B, f"origin/{B}")
    return seed, work


def test_local_ahead_kept(repos, lane):
    seed, work = _pushed_lane(repos, lane)
    tip = commit(lane, "w2.txt")
    st = start(work, lane)
    assert st.head == tip and "ahead" in st.note and st.created is False


def test_diverged_kept(repos, lane):
    seed, work = _pushed_lane(repos, lane)
    commit(seed, "s1.txt")
    git(seed, "push", "-q", "origin", B)
    tip = commit(lane, "w2.txt")
    st = start(work, lane)
    assert st.head == tip and "diverged" in st.note


def test_remote_ahead_fast_forwarded(repos, lane):
    seed, work = _pushed_lane(repos, lane)
    tip = commit(seed, "s1.txt")
    git(seed, "push", "-q", "origin", B)
    st = start(work, lane)
    assert st.head == tip and git(lane, "rev-parse", "HEAD") == tip and st.note == ""


def test_dirty_tracked_on_main_no_longer_refused(repos, lane):
    # R2 (supersedes 5e R6): the owner's dirty checkout starts fine and stays as it is.
    _, work = repos
    (work / "a.txt").write_text("changed")
    st = start(work, lane)
    assert st.branch == B and current(work) == "main"
    assert (work / "a.txt").read_text() == "changed" and (lane / "a.txt").read_text() == "x"


def test_untracked_only_proceeds(repos, lane):
    _, work = repos
    (work / "new.txt").write_text("u")
    assert start(work, lane).branch == B
    assert current(work) == "main" and (work / "new.txt").exists()
    assert not (lane / "new.txt").exists()


def test_dirty_on_own_branch_proceeds(repos, lane):
    _, work = repos
    start(work, lane)
    (lane / "a.txt").write_text("lane wip")
    st = start(work, lane)
    assert st.branch == B and st.created is False and (lane / "a.txt").read_text() == "lane wip"


def test_not_a_repo(tmp_path, lane):
    d = tmp_path / "plain"
    d.mkdir()
    assert ensure(d.as_posix(), lane, "X-1") == BranchState(
        git=False, branch="", head="", note="no git: branch discipline skipped")
    assert not lane.exists()


def test_no_origin_branch_from_head(tmp_path, lane):
    d = tmp_path / "local"
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    tip = commit(d, "a.txt")
    st = ensure(d.as_posix(), lane, "X-1")
    assert st.head == tip and st.note == "no origin: work stays local" and current(lane) == B
    assert st.git is True and st.origin is False and current(d) == "main"


def test_fetch_failure_uses_local_refs(repos, lane):
    _, work = repos
    calls = []

    def run(argv, cwd):
        calls.append(argv)
        if argv[:2] == ["git", "fetch"]:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: unable to access\n")
        return branch._run(argv, cwd)

    st = start(work, lane, run=run)
    assert st.note.startswith("fetch failed:") and current(lane) == B


def _fake(outs: dict, missing: set, calls: list):
    def run(argv, cwd):
        calls.append(argv)
        key = tuple(argv[1:])
        if key[:2] == ("rev-parse", "--git-path"):   # relative to /somewhere: never exists
            return subprocess.CompletedProcess(argv, 0, f".git/{key[2]}\n", "")
        return subprocess.CompletedProcess(argv, 1 if key in missing else 0,
                                           outs.get(key, ""), "")
    return run


def test_fake_run_argv_sequence(lane):
    calls = []
    outs = {("rev-parse", "--is-inside-work-tree"): "true\n", ("remote",): "origin\n",
            ("symbolic-ref", "--short", "-q", "HEAD"): "main\n",
            ("rev-parse", "HEAD"): "abc\n"}   # refs/remotes/origin/main is present (not in missing)
    missing = {("rev-parse", "--verify", "-q", f"refs/heads/{B}"),
               ("rev-parse", "--verify", "-q", f"refs/remotes/origin/{B}")}
    st = ensure("/somewhere", lane, "X-1", run=_fake(outs, missing, calls))
    assert calls[:3] == [["git", "rev-parse", "--is-inside-work-tree"], ["git", "remote"],
                         ["git", "fetch", "--all", "--prune"]]
    assert ["git", "worktree", "add", "--no-track", "-b", B, lane.as_posix(), "origin/main"] \
        in calls
    flat = [a for c in calls for a in c]
    assert "reset" not in flat and "--force" not in flat and "-f" not in flat
    assert "push" not in flat and "-B" not in flat and "checkout" not in flat
    assert st == BranchState(git=True, branch=B, head="abc", note="", origin=True,
                             path=lane.as_posix(), created=True, cwd=lane.as_posix())


def test_fake_run_local_only_branch_notes_the_start_point(lane):
    calls = []
    outs = {("rev-parse", "--is-inside-work-tree"): "true\n", ("remote",): "origin\n",
            ("symbolic-ref", "--short", "-q", "HEAD"): "style-rollout\n", ("rev-parse", "HEAD"): "abc\n"}
    missing = {("rev-parse", "--verify", "-q", f"refs/heads/{B}"),
               ("rev-parse", "--verify", "-q", f"refs/remotes/origin/{B}"),
               ("rev-parse", "--verify", "-q", "refs/remotes/origin/style-rollout")}
    st = ensure("/somewhere", lane, "X-1", run=_fake(outs, missing, calls))
    assert ["git", "worktree", "add", "--no-track", "-b", B, lane.as_posix(), "style-rollout"] \
        in calls
    assert st.note == f"style-rollout is not on origin: {B} starts from the local branch"
    assert "checkout" not in [a for c in calls for a in c]   # the owner's branch never switches


def test_start_ref_detached_without_origin_head_starts_from_head():
    """Final review: a detached checkout whose origin has no HEAD symref starts the lane from HEAD (None), noted."""
    from dragonos.lanes.worktree import _start_ref
    calls = []
    missing = {("symbolic-ref", "--short", "-q", "HEAD"),           # detached
               ("symbolic-ref", "-q", "refs/remotes/origin/HEAD")}  # no origin/HEAD
    notes: list[str] = []
    assert _start_ref(_fake({}, missing, calls), "/somewhere", B, True, notes) is None
    assert notes == [f"detached checkout: {B} starts from HEAD"]
    assert ["git", "symbolic-ref", "-q", "refs/remotes/origin/HEAD"] in calls


def test_current_names_the_branch_or_head():
    def run(argv, cwd):
        return subprocess.CompletedProcess(argv, 1, "", "")   # detached: symbolic-ref fails

    assert branch.current("/w", run=run) == "HEAD"
    assert branch.current("/w", run=lambda a, c: subprocess.CompletedProcess(a, 0, "main\n", "")) \
        == "main"


def test_push_argv_only_the_lane_branch():
    calls = []

    def run(argv, cwd):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "error: rejected\n")

    assert branch.push("/w", "X-1", run=run) == "error: rejected"
    assert calls == [["git", "push", "--set-upstream", "origin",
                      f"refs/heads/{B}:refs/heads/{B}"]]


def test_is_dirty_head_and_wip_commit(repos, lane):
    _, work = repos
    w = work.as_posix()
    assert not branch.is_dirty(w)
    (work / "u.txt").write_text("u")
    assert not branch.is_dirty(w)                   # v0.10.1: untracked files do not count
    assert branch.wip_commit(w, "X-1", "stop") is False   # the owner's checkout: not the lane branch
    start(work, lane)
    wt = lane.as_posix()
    before = branch.head(wt)
    (lane / "u.txt").write_text("u")
    assert branch.wip_commit(wt, "X-1", "stop") is False   # untracked only: nothing to commit
    (lane / "a.txt").write_text("changed")
    assert branch.wip_commit(wt, "X-1", "owner") is True
    assert branch.head(wt) != before
    assert git(lane, "log", "-1", "--format=%s") == "WIP dragon/X-1: lane stopped (owner)"
    assert git(lane, "status", "--porcelain") == "?? u.txt"   # untracked files stay on disk
    assert branch.wip_commit(wt, "X-1", "stop") is False   # nothing tracked to commit
    assert git(work, "log", "-1", "--format=%s") == "a.txt"   # the owner's branch is untouched


def test_wip_commit_argv_stages_tracked_only():
    calls = []
    outs = {("symbolic-ref", "--short", "-q", "HEAD"): f"{B}\n",
            ("status", "--porcelain", "--untracked-files=no"): " M a.txt\n"}

    def run(argv, cwd):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, outs.get(tuple(argv[1:]), ""), "")

    assert branch.wip_commit("/w", "X-1", "idle", run=run) is True
    assert calls[-2:] == [["git", "add", "-u"],
                          ["git", "commit", "-m", "WIP dragon/X-1: lane stopped (idle)"]]
    assert "-A" not in [a for c in calls for a in c]


def test_wip_commit_failure_raises():
    def run(argv, cwd):
        if argv[1] == "commit":
            return subprocess.CompletedProcess(argv, 1, "", "error: no identity\n")
        out = {"symbolic-ref": f"{B}\n", "status": " M a.txt\n"}.get(argv[1], "")
        return subprocess.CompletedProcess(argv, 0, out, "")

    with pytest.raises(BranchError, match="error: no identity"):
        branch.wip_commit("/w", "X-1", "idle", run=run)


def test_ahead_with_upstream(repos, lane):
    _, work = repos
    start(work, lane)
    w = lane.as_posix()
    assert branch.ahead(w) is False            # no upstream, every commit is on origin/main
    commit(lane, "b.txt")
    assert branch.ahead(w) is True             # no upstream, a commit on no remote ref
    assert branch.push(w, "X-1") is None
    assert branch.ahead(w) is False            # upstream set by the push, level
    commit(lane, "c.txt")
    assert branch.ahead(w) is True


def test_ahead_argv_without_and_with_upstream():
    def fake(upstream: bool, count: str):
        calls = []

        def run(argv, cwd):
            calls.append(argv)
            if argv[1:3] == ["rev-parse", "--abbrev-ref"]:
                return subprocess.CompletedProcess(argv, 0 if upstream else 128,
                                                   "origin/x\n" if upstream else "",
                                                   "" if upstream else "fatal: no upstream\n")
            return subprocess.CompletedProcess(argv, 0, count, "")
        return calls, run

    calls, run = fake(False, "2\n")
    assert branch.ahead("/w", run=run) is True
    assert calls[-1] == ["git", "rev-list", "--count", "HEAD", "--not", "--remotes"]
    calls, run = fake(True, "0\n")
    assert branch.ahead("/w", run=run) is False
    assert calls[0] == ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]
    assert calls[-1] == ["git", "rev-list", "--count", "@{u}..HEAD"]


def test_fetch_timeout_proceeds_from_local_refs(repos, lane):
    _, work = repos

    def run(argv, cwd):
        if argv[:2] == ["git", "fetch"]:
            raise subprocess.TimeoutExpired(argv, branch.GIT_TIMEOUT_S)
        return branch._run(argv, cwd)

    st = start(work, lane, run=run)
    assert st.note.startswith("fetch failed:") and "timed out" in st.note
    assert current(lane) == B


def test_run_never_prompts(monkeypatch):
    seen = {}

    def fake(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(branch.subprocess, "run", fake)
    branch._run(["git", "status"], ".")
    assert seen["stdin"] is subprocess.DEVNULL and seen["timeout"] == branch.GIT_TIMEOUT_S
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0" and seen["env"]["GCM_INTERACTIVE"] == "never"
    assert seen["encoding"] == "utf-8" and seen["errors"] == "replace"


def test_detached_owner_head_no_longer_refused(repos, lane):
    # R2 (supersedes the 5e Task 4 detached-HEAD refusal): the worktree has its own HEAD.
    _, work = repos
    git(work, "checkout", "-q", "--detach")
    st = start(work, lane)
    assert st.branch == B and current(lane) == B
    assert git(work, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"   # still detached


def _lane_conflict(work: Path, lane: Path):
    """The lane branch and the owner's main both change a.txt (main's commit stays local)."""
    start(work, lane)
    commit(lane, "a.txt", "lane")
    commit(work, "a.txt", "main")


def test_stopped_merge_in_the_worktree_refused(repos, lane):
    # The worktree itself still refuses an operation in progress (ledger: superseded rulings).
    _, work = repos
    _lane_conflict(work, lane)
    p = subprocess.run(["git", "merge", "main"], cwd=lane, capture_output=True, text=True)
    assert p.returncode != 0
    with pytest.raises(BranchError) as e:
        start(work, lane)
    assert str(e.value) == (f"lane worktree {lane.as_posix()} has a merge in progress; "
                            "finish or abort it there first")


def test_stopped_rebase_in_the_worktree_refused(repos, lane):
    _, work = repos
    _lane_conflict(work, lane)
    p = subprocess.run(["git", "rebase", "main"], cwd=lane, capture_output=True, text=True)
    assert p.returncode != 0
    with pytest.raises(BranchError) as e:
        start(work, lane)
    assert str(e.value) == (f"lane worktree {lane.as_posix()} has a rebase in progress; "
                            "finish or abort it there first")


def test_owner_merge_in_progress_does_not_refuse(repos, lane):
    # R2: a merge stopped half way in the owner's checkout is the owner's business.
    _, work = repos
    git(work, "checkout", "-q", "-b", "side")
    commit(work, "a.txt", "side")
    git(work, "checkout", "-q", "main")
    commit(work, "a.txt", "main")
    p = subprocess.run(["git", "merge", "side"], cwd=work, capture_output=True, text=True)
    assert p.returncode != 0
    assert start(work, lane).branch == B


# -- v0.10.1: the owner's checkout is never switched (supersedes 5e Task 6b) --------------------
# The restore tests (restore_checks_out_the_previous_branch, restore_refuses_tracked_changes,
# restore_argv_and_failure_line) went with ``branch.restore``; their worktree forms are
# test_worktree.py's remove tests (see the ledger's "Test conversions" line).
def test_ensure_leaves_the_owner_branch_alone(repos, lane):
    _, work = repos
    git(work, "checkout", "-q", "-b", "style-rollout")
    st = start(work, lane)
    assert st.created is True and current(work) == "style-rollout" and current(lane) == B
    again = start(work, lane)                        # the worktree exists: reused, nothing switched
    assert again.created is False and current(work) == "style-rollout" and current(lane) == B


def test_ensure_without_git_makes_no_worktree(tmp_path, lane):
    st = ensure(tmp_path.as_posix(), lane, "X-1")
    assert st.git is False and st.path == "" and st.created is False and not lane.exists()


def test_is_dirty_ignores_untracked_files(repos):
    _, work = repos
    w = work.as_posix()
    (work / "u.txt").write_text("u")
    assert branch.is_dirty(w) is False             # untracked only: not dirty
    (work / "a.txt").write_text("changed")
    assert branch.is_dirty(w) is True              # a tracked change
    calls = []

    def run(argv, cwd):
        calls.append(argv)
        return branch._run(argv, cwd)

    branch.is_dirty(w, run=run)
    assert "--untracked-files=no" in calls[0]
