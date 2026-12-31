"""Plan 5 Task 7: GitRepo against the fake git (R9) and once against real git with a local bare remote."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from dragonos.store.gitsync import GitError, GitRepo

FAKE_GIT = Path(__file__).resolve().parents[1] / "fixtures" / "fake_git.py"
GIT_CMD = (sys.executable, str(FAKE_GIT))
REJECTED = ("To https://github.com/x/garden-ops.git\n"
            " ! [rejected]        main -> main (non-fast-forward)\n"
            "error: failed to push some refs\n")


@pytest.fixture
def fake_git(tmp_path, monkeypatch):
    """``set(script)`` sets $FAKE_GIT_SCRIPT; ``calls()`` the logged ``(repo, args)`` pairs."""
    log = tmp_path / "git.log"
    monkeypatch.setenv("FAKE_GIT_LOG", str(log))
    monkeypatch.delenv("FAKE_GIT_SCRIPT", raising=False)

    class Fake:
        @staticmethod
        def set(script: dict) -> None:
            monkeypatch.setenv("FAKE_GIT_SCRIPT", json.dumps(script))

        @staticmethod
        def calls() -> list[tuple[str, list[str]]]:
            if not log.is_file():
                return []
            rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            return [(r["repo"], r["args"]) for r in rows]

    return Fake


def _repo(tmp_path: Path, name: str = "store", **kw) -> GitRepo:
    path = tmp_path / name
    (path / ".git").mkdir(parents=True)
    return GitRepo(path, git_cmd=GIT_CMD, **kw)


def test_commit_when_dirty_only(tmp_path, fake_git):
    repo = _repo(tmp_path)
    fake_git.set({"status --porcelain": {"out": ""}})
    assert repo.dirty() == []
    assert not any(args[0] == "commit" for _, args in fake_git.calls())
    fake_git.set({"status --porcelain": {"out": " M x\n"}})
    assert repo.dirty() == [" M x"]
    assert repo.commit_all("store 2026-10-29T12:00:00Z") is True
    args = [a for _, a in fake_git.calls()]
    assert ["add", "-A"] in args
    assert ["commit", "-q", "-m", "store 2026-10-29T12:00:00Z"] in args


def test_commit_all_false_when_nothing_staged(tmp_path, fake_git):
    repo = _repo(tmp_path)
    fake_git.set({"commit": {"rc": 1, "out": "nothing to commit, working tree clean\n"},
                  "diff --cached --quiet": {"rc": 0}})
    assert repo.commit_all("store x") is False
    fake_git.set({"commit": {"rc": 128, "err": "fatal: unable to write index\n"},
                  "diff --cached --quiet": {"rc": 1}})
    with pytest.raises(GitError) as e:
        repo.commit_all("store x")
    assert e.value.args[0] == "fatal: unable to write index"


def test_push_at_most_every_ten_minutes(tmp_path, fake_git):
    t = [0.0]
    repo = _repo(tmp_path, clock=lambda: t[0])
    pushes = lambda: sum(1 for _, a in fake_git.calls() if a[0] == "push")  # noqa: E731
    assert repo.push_due()
    repo.push()
    assert pushes() == 1
    t[0] = 300.0
    assert not repo.push_due()
    t[0] = 600.0
    assert repo.push_due()
    repo.push()
    assert pushes() == 2


def test_failed_push_still_counts_as_an_attempt(tmp_path, fake_git):
    t = [0.0]
    repo = _repo(tmp_path, clock=lambda: t[0])
    fake_git.set({"push": {"rc": 128, "err": "fatal: unable to access 'https://github.com/x/store.git/'\n"}})
    with pytest.raises(GitError) as e:
        repo.push()
    assert e.value.args[0].startswith("fatal: unable to access")
    t[0] = 10.0
    assert not repo.push_due()


class LogLock:
    """A lock that writes ``lock enter`` / ``lock exit`` into the fake git log, so a test sees which git
    calls ran while it was held."""

    def __init__(self, log: Path):
        self.log = log

    def _note(self, what: str) -> None:
        with open(self.log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"repo": "lock", "args": [what]}) + "\n")

    def __enter__(self):
        self._note("enter")
        return self

    def __exit__(self, *exc):
        self._note("exit")
        return False


def test_rejected_push_rebases_once_then_reports(tmp_path, fake_git):
    repo = _repo(tmp_path, "garden-ops", lock=LogLock(tmp_path / "git.log"))
    fake_git.set({"push": [{"rc": 1, "err": REJECTED}, {"rc": 0}]})
    repo.push()   # rejected, fetched, rebased cleanly under the lock, pushed again outside it
    args = [a for _, a in fake_git.calls()]
    assert args == [["push"], ["fetch", "--quiet"], ["enter"], ["rebase", "@{u}"], ["exit"], ["push"]]

    (tmp_path / "git.log").unlink()
    (tmp_path / "git.log.counts.json").unlink()
    fake_git.set({"push": {"rc": 1, "err": REJECTED},
                  "rebase @{u}": {"rc": 1, "err": "CONFLICT (content): Merge conflict in decision-queue.md\n"}})
    with pytest.raises(GitError) as e:
        repo.push()
    assert e.value.args[0] == "garden-ops diverged"
    args = [a for _, a in fake_git.calls()]
    # one rebase, its abort under the same lock hold, no second push
    assert args == [["push"], ["fetch", "--quiet"], ["enter"], ["rebase", "@{u}"], ["rebase", "--abort"],
                    ["exit"]]


def test_pull_ff_skipped_when_ahead(tmp_path, fake_git):
    repo = _repo(tmp_path, "garden-ops", lock=LogLock(tmp_path / "git.log"))
    fake_git.set({"rev-list --count @{u}..HEAD": {"out": "2\n"}})
    repo.pull_ff()
    assert not any(a[0] in ("fetch", "merge", "pull") for _, a in fake_git.calls())
    (tmp_path / "git.log").unlink()
    fake_git.set({"rev-list --count @{u}..HEAD": {"out": "0\n"}})
    repo.pull_ff()
    # the network fetch outside the lock, only the local fast-forward inside it
    assert [a for _, a in fake_git.calls()] == [["rev-list", "--count", "@{u}..HEAD"], ["fetch", "--quiet"],
                                                ["enter"], ["merge", "--ff-only", "@{u}"], ["exit"]]


def test_pull_ff_that_cannot_fast_forward_is_diverged(tmp_path, fake_git):
    repo = _repo(tmp_path, "garden-ops")
    fake_git.set({"rev-list --count @{u}..HEAD": {"out": "0\n"},
                  "merge --ff-only": {"rc": 128, "err": "fatal: Not possible to fast-forward, aborting.\n"}})
    with pytest.raises(GitError) as e:
        repo.pull_ff()
    assert e.value.args[0] == "garden-ops diverged"


def test_failed_fetch_reports_git_line_and_takes_no_lock(tmp_path, fake_git):
    repo = _repo(tmp_path, "garden-ops", lock=LogLock(tmp_path / "git.log"))
    fake_git.set({"rev-list --count @{u}..HEAD": {"out": "0\n"},
                  "fetch": {"rc": 128, "err": "fatal: unable to access 'https://github.com/x/garden-ops.git/'\n"}})
    with pytest.raises(GitError) as e:
        repo.pull_ff()
    assert e.value.args[0].startswith("fatal: unable to access")
    assert not any(a == ["enter"] for _, a in fake_git.calls())


def test_added_lines_keeps_only_the_marked_added_lines(tmp_path, fake_git):
    repo = _repo(tmp_path, "garden-ops")
    diff = ("diff --git a/decision-queue.md b/decision-queue.md\n"
            "--- a/decision-queue.md\n+++ b/decision-queue.md\n@@ -7 +6,0 @@\n"
            "-OPS-2 · ship it · nonce: AB12\n@@ -12,0 +12 @@\n"
            "+OPS-2 · ship it · nonce: AB12 · resolved: 2026-10-29 · answer: yes · via: dragonos\n"
            "+unrelated added line\n")
    fake_git.set({"diff -U0": {"out": diff}})
    assert repo.added_lines("decision-queue.md", "· via: dragonos") == [
        "OPS-2 · ship it · nonce: AB12 · resolved: 2026-10-29 · answer: yes · via: dragonos"]


def test_missing_git_is_a_git_error(tmp_path):
    repo = GitRepo(tmp_path, git_cmd=(str(tmp_path / "no-such-git"),))
    with pytest.raises(GitError):
        repo.dirty()


# -- real git (fixtures real_git, bare_clone in tests/conftest.py) -----------------
def test_real_git_round_trip(tmp_path, real_git, bare_clone):
    work = bare_clone("work")
    repo = GitRepo(work)
    assert repo.is_repo() and repo.has_remote()
    assert repo.dirty() == [] and not repo.ahead()
    assert repo.commit_all("store nothing") is False
    (work / "a.md").write_text("a\n", encoding="utf-8")
    assert repo.dirty() == ["?? a.md"]
    assert repo.commit_all("store 2026-10-29T12:00:00Z") is True
    assert repo.ahead()
    repo.push()
    assert not repo.ahead()
    assert real_git("log", "-1", "--format=%s", "main", cwd=tmp_path / "work.remote.git").strip() \
        == "store 2026-10-29T12:00:00Z"
