"""Brief publishing: the redacted copy of the newest morning brief, committed and pushed to a configured branch.

serve's store thread calls ``BriefPublisher.tick`` on every store tick (``SyncCycle.store_tick``). It is
file-driven: the newest ``<store>/briefs/*.md`` (by name, its change by mtime) is published once, so a
brief from ``dragonos brief`` or from the orchestrator's ``write_brief`` goes out on the next tick. The copy
is ``render_brief(..., redacted=True)`` (never the file itself: that one carries hosts and the note),
written to ``<repo_path>/<path>/<date>.md`` in a dedicated clone checked out on ``branch``, committed and
pushed at once on its own ``GitRepo``, whose git calls each get ``git_timeout`` seconds (R15: a hanging push
must not hold the store thread for long). A failure is logged once per distinct text and retried with a
backoff: ``retry_every`` seconds after the first failure, doubling per consecutive failure, capped at
``retry_cap``; a success or a new brief (another name or mtime) resets it. ``status_line`` is the desk's
line about it.

A brief counts as published only once the branch is on its upstream (``@{u}..HEAD`` empty): a clone with no
remote is refused, and a branch with no upstream yet is pushed with ``-u``. A restart forgets what was
published, so the first tick re-renders the newest brief from the store as it is then (the public copy
for that date can move to restart time).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from dragonos.brief import _briefs_dir, brief_paths, render_brief
from dragonos.config import BriefPublish
from dragonos.lanes.records import LaneStore, _atomic_write
from dragonos.store.gitsync import GitRepo
from dragonos.store.store import Store

RETRY_EVERY = 60.0           # seconds before the first retry of a failed publish (R7)
RETRY_CAP = 1800.0           # the backoff doubles per consecutive failure up to this (R15)
PUBLISH_GIT_TIMEOUT = 30.0   # seconds per git call of the publish clone (R15)
log = logging.getLogger("dragonos.brief_publish")


_URL_USERINFO = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")


def mask_credentials(text: str) -> str:
    """``text`` with the user-info of any URL (``https://user:token@host``) replaced by ``***``: git can echo
    a remote URL in its errors, and the log line must never carry a credential."""
    return _URL_USERINFO.sub(r"\1***@", text)


class PublishError(RuntimeError):
    """A publish refused before git ran (no clone, wrong branch)."""


class BriefPublisher:
    """Publishes the newest brief's redacted copy. ``tick`` never raises; ``status_line`` is safe from any
    thread."""

    def __init__(self, store: Store, pub: BriefPublish, *, git_cmd: Sequence[str] = ("git",),
                 clock: Callable[[], float] = time.monotonic, retry_every: float = RETRY_EVERY,
                 retry_cap: float = RETRY_CAP, git_timeout: float = PUBLISH_GIT_TIMEOUT):
        self.store = store
        self.pub = pub
        self.git_cmd = tuple(git_cmd)
        self.clock = clock
        self.retry_every = retry_every
        self.retry_cap = retry_cap
        self.git_timeout = git_timeout
        self._lock = threading.Lock()
        self._newest: tuple[str, int] | None = None      # (name, mtime_ns) of the newest brief seen
        self._published: tuple[str, int] | None = None   # the last one this process published
        self._failed: tuple[tuple[str, int], float] | None = None   # (brief, clock) of the last failure
        self._failures = 0   # consecutive failures of the brief in ``_failed``
        self._last_error: str | None = None

    def _find_newest(self) -> tuple[str, int] | None:
        directory = _briefs_dir(self.store)
        if not directory.is_dir():
            return None
        paths = brief_paths(directory)   # only files named by a date
        if not paths:
            return None
        newest = paths[-1]
        return newest.name, newest.stat().st_mtime_ns

    def tick(self) -> None:
        """Publish the newest brief when this process has not published it yet (a brief that failed is
        tried again once its backoff, ``_retry_delay``, has passed). Never raises."""
        newest: tuple[str, int] | None = None
        try:
            newest = self._find_newest()
            with self._lock:
                self._newest = newest
                if newest is None or newest == self._published:
                    return
                failed, failures = self._failed, self._failures
            if failed is not None and failed[0] == newest and (
                    self.clock() - failed[1] < self._retry_delay(failures)):
                return
            self._publish(newest)
            with self._lock:
                self._published = newest
                self._failed = None
                self._failures = 0
                self._last_error = None
        except Exception as e:  # noqa: BLE001 - the store thread must never stop for the brief
            self._fail(newest or ("", 0), e)

    def _retry_delay(self, failures: int) -> float:
        """Seconds after the last failure before the next try: ``retry_every`` after one failure, doubled
        per further consecutive failure, at most ``retry_cap``."""
        return min(self.retry_every * 2 ** min(max(failures - 1, 0), 32), self.retry_cap)   # clamp: no float overflow

    def _publish(self, key: tuple[str, int]) -> None:
        stem = Path(key[0]).stem
        repo = GitRepo(self.pub.repo_path, git_cmd=self.git_cmd, push_every=0,   # no lock: only we write it
                       timeout=self.git_timeout)
        if not repo.is_repo():
            raise PublishError(f"{self.pub.repo_path.as_posix()} is not a git clone")
        current = repo.current_branch()
        if current != self.pub.branch:
            raise PublishError(f"{repo.name} is on {current or 'a detached HEAD'}, not {self.pub.branch}")
        rel = f"{self.pub.path}/{stem}.md"
        target = self.pub.repo_path / self.pub.path / f"{stem}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(target, render_brief(self.store, LaneStore(self.store), stem, redacted=True))
        remotes = repo._run("remote").stdout.split()
        if not remotes:
            raise PublishError(f"{repo.name} has no remote")
        if repo.dirty(rel):
            repo.commit_paths([rel], f"brief {stem}")
        upstream = repo._run("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False)
        if upstream.returncode != 0:   # a new branch never pushed: push it and set its upstream
            remote = "origin" if "origin" in remotes else remotes[0]
            repo._run("push", "-u", remote, self.pub.branch)
        elif repo.ahead():
            repo.push()
        left = repo._run("rev-list", "--count", "@{u}..HEAD", check=False)
        if left.returncode != 0 or left.stdout.strip() != "0":
            raise PublishError(f"{repo.name}: {self.pub.branch} is not on its upstream after the push")

    def _fail(self, key: tuple[str, int], e: Exception) -> None:
        text = mask_credentials((str(e.args[0]) if e.args else "") or type(e).__name__)
        with self._lock:
            same = self._failed is not None and self._failed[0] == key
            self._failures = self._failures + 1 if same else 1   # a new brief starts the backoff over
            self._failed = (key, self.clock())
            repeated = self._last_error == text
            self._last_error = text
        if not repeated:
            log.warning("brief: publish failed: %s", text)

    def status_line(self) -> str | None:
        """``brief: published <date>`` when the newest brief seen is published, ``brief: unpublished since
        <date>`` when it is not (the last successful publish's date, else the newest brief's), None before
        any brief."""
        with self._lock:
            newest, published = self._newest, self._published
        if newest is None:
            return None
        if newest == published:
            return f"brief: published {Path(newest[0]).stem}"
        since = published or newest
        return f"brief: unpublished since {Path(since[0]).stem}"
