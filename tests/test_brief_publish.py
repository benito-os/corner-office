"""brief_publish: the redacted brief committed and pushed to a configured branch of a dedicated clone."""
from __future__ import annotations

import logging
import os
from pathlib import Path

from dragonos.brief import render_brief, write_brief
from dragonos.brief_publish import BriefPublisher
from dragonos.config import BriefPublish
from dragonos.lanes.records import LaneStore
from dragonos.store.items import Item
from dragonos.store.store import Store

DATE = "2026-10-31"


def _store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "store")
    s.save(Item(id="N-1", kind="ask", state="needs-owner", title="Pick a thing", body="BODY-TEXT"))
    return s


def _briefs_clone(bare_clone, real_git, name: str = "pub") -> Path:
    clone = bare_clone(name)
    real_git("checkout", "-q", "-b", "briefs", cwd=clone)
    real_git("push", "-q", "-u", "origin", "briefs", cwd=clone)
    return clone


def _remote(tmp_path: Path, name: str = "pub") -> Path:
    return tmp_path / f"{name}.remote.git"


def _commits(real_git, remote: Path, branch: str) -> int:
    return int(real_git("rev-list", "--count", branch, cwd=remote).strip())


def test_publisher_commits_and_pushes(tmp_path, real_git, bare_clone):
    clone = _briefs_clone(bare_clone, real_git)
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE, note="NOTE")
    pub = BriefPublisher(s, BriefPublish(clone, "briefs", "ops/brief"))
    assert pub.status_line() is None   # nothing seen yet
    pub.tick()
    remote = _remote(tmp_path)
    shown = real_git("show", f"briefs:ops/brief/{DATE}.md", cwd=remote)
    assert shown == render_brief(s, LaneStore(s), DATE, redacted=True)
    assert "BODY-TEXT" not in shown and "NOTE" not in shown
    assert real_git("log", "-1", "--format=%s", "briefs", cwd=remote).strip() == f"brief {DATE}"
    assert pub.status_line() == f"brief: published {DATE}"
    before = _commits(real_git, remote, "briefs")
    pub.tick()
    assert _commits(real_git, remote, "briefs") == before
    assert pub.status_line() == f"brief: published {DATE}"
    s.close()


def test_publisher_without_brief_has_no_status(tmp_path):
    s = _store(tmp_path)
    pub = BriefPublisher(s, BriefPublish(tmp_path / "nope", "briefs", "ops/brief"))
    pub.tick()
    assert pub.status_line() is None
    s.close()


def test_publisher_wrong_branch_or_missing_repo_is_unpublished(tmp_path, real_git, bare_clone, caplog):
    clone = bare_clone("pub")   # stays on main
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE)
    remote = _remote(tmp_path)
    before = _commits(real_git, remote, "main")
    pub = BriefPublisher(s, BriefPublish(clone, "briefs", "ops/brief"))
    with caplog.at_level(logging.WARNING, logger="dragonos.brief_publish"):
        pub.tick()
    assert pub.status_line() == f"brief: unpublished since {DATE}"
    assert _commits(real_git, remote, "main") == before
    assert not (clone / "ops").exists()
    assert "brief: publish failed" in caplog.text

    missing = BriefPublisher(s, BriefPublish(tmp_path / "nope", "briefs", "ops/brief"))
    missing.tick()
    assert missing.status_line() == f"brief: unpublished since {DATE}"
    assert not (tmp_path / "nope").exists()
    s.close()


def test_publisher_retries_after_failure(tmp_path, real_git, bare_clone, caplog):
    clone = _briefs_clone(bare_clone, real_git)
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE)
    remote = _remote(tmp_path)
    moved = tmp_path / "moved.remote.git"
    os.replace(remote, moved)          # the origin is gone: the push fails
    now = [0.0]
    pub = BriefPublisher(s, BriefPublish(clone, "briefs", "ops/brief"), clock=lambda: now[0])
    with caplog.at_level(logging.WARNING, logger="dragonos.brief_publish"):
        pub.tick()
        now[0] = 10.0
        pub.tick()                     # not due yet: no second attempt, no second log line
    assert pub.status_line() == f"brief: unpublished since {DATE}"
    assert caplog.text.count("brief: publish failed") == 1
    os.replace(moved, remote)          # the origin is back
    now[0] = 30.0
    pub.tick()
    assert pub.status_line() == f"brief: unpublished since {DATE}"
    now[0] = 61.0
    pub.tick()
    assert pub.status_line() == f"brief: published {DATE}"
    shown = real_git("show", f"briefs:ops/brief/{DATE}.md", cwd=remote)
    assert shown == render_brief(s, LaneStore(s), DATE, redacted=True)
    s.close()


def test_newer_brief_publishes_and_unpublished_names_the_last_success(tmp_path, real_git, bare_clone):
    clone = _briefs_clone(bare_clone, real_git)
    s = _store(tmp_path)
    lanes = LaneStore(s)
    write_brief(s, lanes, "2026-10-30")
    pub = BriefPublisher(s, BriefPublish(clone, "briefs", "ops/brief"))
    pub.tick()
    assert pub.status_line() == "brief: published 2026-10-30"
    real_git("checkout", "-q", "main", cwd=clone)   # the next publish is refused
    write_brief(s, lanes, DATE)
    pub.tick()
    assert pub.status_line() == "brief: unpublished since 2026-10-30"
    s.close()


def test_tick_never_raises(tmp_path, monkeypatch):
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE)
    pub = BriefPublisher(s, BriefPublish(tmp_path / "nope", "briefs", "ops/brief"))
    import dragonos.brief_publish as bp

    def boom(*a, **k):
        raise RuntimeError("render broke")
    monkeypatch.setattr(bp, "render_brief", boom)
    pub.tick()
    assert pub.status_line() == f"brief: unpublished since {DATE}"
    s.close()


def test_new_branch_without_upstream_is_pushed_with_u(tmp_path, real_git, bare_clone):
    clone = bare_clone("pub")
    real_git("checkout", "-q", "-b", "briefs", cwd=clone)     # never pushed: no upstream
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE)
    pub = BriefPublisher(s, BriefPublish(clone, "briefs", "ops/brief"))
    pub.tick()
    remote = _remote(tmp_path)
    shown = real_git("show", f"briefs:ops/brief/{DATE}.md", cwd=remote)
    assert shown == render_brief(s, LaneStore(s), DATE, redacted=True)
    assert real_git("rev-parse", "--abbrev-ref", "@{u}", cwd=clone).strip() == "origin/briefs"
    assert pub.status_line() == f"brief: published {DATE}"
    s.close()


def test_new_branch_with_unreachable_remote_stays_unpublished(tmp_path, real_git, bare_clone):
    clone = bare_clone("pub")
    real_git("checkout", "-q", "-b", "briefs", cwd=clone)
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE)
    remote = _remote(tmp_path)
    moved = tmp_path / "moved.remote.git"
    os.replace(remote, moved)
    now = [0.0]
    pub = BriefPublisher(s, BriefPublish(clone, "briefs", "ops/brief"), clock=lambda: now[0])
    pub.tick()
    assert pub.status_line() == f"brief: unpublished since {DATE}"
    os.replace(moved, remote)
    now[0] = 61.0
    pub.tick()
    assert pub.status_line() == f"brief: published {DATE}"
    assert real_git("show", f"briefs:ops/brief/{DATE}.md", cwd=remote)
    s.close()


def test_clone_without_remote_is_unpublished(tmp_path, real_git, bare_clone, caplog):
    clone = _briefs_clone(bare_clone, real_git)
    real_git("remote", "remove", "origin", cwd=clone)
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE)
    pub = BriefPublisher(s, BriefPublish(clone, "briefs", "ops/brief"))
    with caplog.at_level(logging.WARNING, logger="dragonos.brief_publish"):
        pub.tick()
    assert pub.status_line() == f"brief: unpublished since {DATE}"
    assert "has no remote" in caplog.text
    s.close()


def test_mask_credentials():
    from dragonos.brief_publish import mask_credentials
    assert mask_credentials("fatal: unable to access 'https://bot:ghp_SECRET123@example.invalid/a/b.git/'") \
        == "fatal: unable to access 'https://***@example.invalid/a/b.git/'"
    assert mask_credentials("plain text, git@example.invalid:a/b.git") == "plain text, git@example.invalid:a/b.git"


def test_failure_log_never_carries_url_credentials(tmp_path, real_git, bare_clone, caplog, monkeypatch):
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    clone = bare_clone("pub")
    real_git("checkout", "-q", "-b", "briefs", cwd=clone)
    real_git("remote", "set-url", "origin", "https://bot:ghp_SECRET123@127.0.0.1:9/a/b.git", cwd=clone)
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE)
    pub = BriefPublisher(s, BriefPublish(clone, "briefs", "ops/brief"))
    with caplog.at_level(logging.WARNING, logger="dragonos.brief_publish"):
        pub.tick()
    assert pub.status_line() == f"brief: unpublished since {DATE}"
    assert "brief: publish failed" in caplog.text
    assert "ghp_SECRET123" not in caplog.text
    s.close()


# -- R15: short git timeout and backoff while a publish keeps failing ------------------------------------------

def _counting(pub, monkeypatch, *, fail=lambda: True):
    """Replace ``pub._publish`` (the git work) with a fast stand-in that records each attempt's clock and
    raises while ``fail()`` is true; ``tick`` does the success and failure bookkeeping."""
    attempts: list[float] = []

    def fake(key):
        attempts.append(pub.clock())
        if fail():
            raise RuntimeError("push hung")
    monkeypatch.setattr(pub, "_publish", fake)
    return attempts


def _run_ticks(pub, now, times):
    for t in times:
        now[0] = t
        pub.tick()


def test_publish_repo_uses_a_30_s_git_timeout(tmp_path, monkeypatch):
    import dragonos.brief_publish as bp
    seen: list[float] = []

    class FakeRepo:
        def __init__(self, path, **kw):
            seen.append(kw.get("timeout"))
            self.name = Path(path).name

        def is_repo(self):
            return False
    monkeypatch.setattr(bp, "GitRepo", FakeRepo)
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE)
    pub = BriefPublisher(s, BriefPublish(tmp_path / "nope", "briefs", "ops/brief"))
    pub.tick()
    assert seen == [30.0]
    assert bp.PUBLISH_GIT_TIMEOUT == 30.0
    s.close()


def test_failing_publish_backs_off_doubling_from_60_s(tmp_path, monkeypatch, caplog):
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE)
    now = [0.0]
    pub = BriefPublisher(s, BriefPublish(tmp_path / "nope", "briefs", "ops/brief"), clock=lambda: now[0])
    attempts = _counting(pub, monkeypatch)
    with caplog.at_level(logging.WARNING, logger="dragonos.brief_publish"):
        # due at 0, 60, 180 (+120), 420 (+240), 900 (+480); ticks every 5 s in between are skipped
        _run_ticks(pub, now, [t * 5.0 for t in range(0, 181)])
    assert attempts == [0.0, 60.0, 180.0, 420.0, 900.0]
    assert caplog.text.count("brief: publish failed") == 1   # one line per distinct text (R7)
    assert pub.status_line() == f"brief: unpublished since {DATE}"
    s.close()


def test_backoff_is_capped_at_30_minutes(tmp_path, monkeypatch):
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE)
    now = [0.0]
    pub = BriefPublisher(s, BriefPublish(tmp_path / "nope", "briefs", "ops/brief"), clock=lambda: now[0])
    attempts = _counting(pub, monkeypatch)
    _run_ticks(pub, now, [t * 10.0 for t in range(0, 1200)])   # 0 .. 11990 s
    gaps = [b - a for a, b in zip(attempts, attempts[1:])]
    # 60, 120, 240, 480, 960, then 1920 capped to 1800 from there on
    assert gaps[:5] == [60.0, 120.0, 240.0, 480.0, 960.0]
    assert gaps[5:] and all(g == 1800.0 for g in gaps[5:])
    s.close()


def test_backoff_survives_thousands_of_failures(tmp_path):
    s = _store(tmp_path)
    pub = BriefPublisher(s, BriefPublish(tmp_path / "nope", "briefs", "ops/brief"))
    assert pub._retry_delay(5000) == pub.retry_cap   # no OverflowError from a huge exponent
    s.close()


def test_new_brief_resets_the_backoff(tmp_path, monkeypatch):
    s = _store(tmp_path)
    lanes = LaneStore(s)
    write_brief(s, lanes, "2026-10-30")
    now = [0.0]
    pub = BriefPublisher(s, BriefPublish(tmp_path / "nope", "briefs", "ops/brief"), clock=lambda: now[0])
    attempts = _counting(pub, monkeypatch)
    _run_ticks(pub, now, [0.0, 60.0, 180.0])            # three failures: next due at 420
    assert attempts == [0.0, 60.0, 180.0]
    write_brief(s, lanes, DATE)
    _run_ticks(pub, now, [200.0])                       # a new brief goes out at once
    assert attempts[-1] == 200.0
    _run_ticks(pub, now, [259.0, 260.0])                # and its first retry is 60 s later again
    assert attempts[-2:] == [200.0, 260.0]
    s.close()


def test_success_resets_the_backoff(tmp_path, monkeypatch):
    s = _store(tmp_path)
    lanes = LaneStore(s)
    write_brief(s, lanes, "2026-10-30")
    now = [0.0]
    failing = [True]
    pub = BriefPublisher(s, BriefPublish(tmp_path / "nope", "briefs", "ops/brief"), clock=lambda: now[0])
    attempts = _counting(pub, monkeypatch, fail=lambda: failing[0])
    _run_ticks(pub, now, [0.0, 60.0, 180.0])             # next due at 420
    failing[0] = False
    _run_ticks(pub, now, [420.0])
    assert pub.status_line() == "brief: published 2026-10-30"
    failing[0] = True
    write_brief(s, lanes, DATE)
    _run_ticks(pub, now, [1000.0, 1059.0, 1060.0])
    assert attempts[-2:] == [1000.0, 1060.0]
    assert pub.status_line() == "brief: unpublished since 2026-10-30"
    s.close()


def test_publisher_newest_ignores_files_not_named_by_a_date(tmp_path):
    s = _store(tmp_path)
    write_brief(s, LaneStore(s), DATE)
    (s.root / "briefs" / "2026-W53-1.md").write_text("# stray\n", encoding="utf-8")
    pub = BriefPublisher(s, BriefPublish(tmp_path / "nope", "briefs", "ops/brief"))
    assert pub._find_newest()[0] == f"{DATE}.md"
    s.close()
