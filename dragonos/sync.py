"""The import of decision queues (``dragonos import`` and serve's timer) and the box's git sync cycle.

``run_import`` is the import itself. ``SyncCycle`` runs inside serve's store thread (R8): after each sweep
it commits the store dir and the queue write-backs in the project clones, pushes on a 10-minute cycle, and
every ``import_minutes`` pulls the clones and runs the import under the desk lock. It never raises; what
failed shows in ``errors()`` (``/api/status``).
"""
from __future__ import annotations

import datetime as _dt
import logging
import threading
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from dragonos.adapters.decision_queue import import_file, project_file_detail
from dragonos.brief_card import MorningCard
from dragonos.brief_publish import BriefPublisher
from dragonos.config import DEFAULT_SURFACE, Config, Surface, proactive_import_kw as _proactive_kw, queue_surface
from dragonos.store.gitsync import GitError, GitRepo
from dragonos.store.projects import host_dir, path_key
from dragonos.store.store import Store

if TYPE_CHECKING:
    from dragonos.adapters.plugin import AdapterError, LoadedAdapter

# v0.12.0 (spec G2): config ``queue_places`` (``cfg.surface``); this name is the generic default, kept
# importable for one release.
QUEUE_PLACES = DEFAULT_SURFACE.queue_places
COMMIT_EVERY = 60            # seconds between the cycle's commit passes
ANSWER_MARKER = "· via: dragonos"
log = logging.getLogger("dragonos.sync")


def queue_base(store: Store, slug: str, role: str) -> Path | None:
    """The ``base`` for a queue of project ``slug`` found by ``find_queues``: its
    directory on host ``role`` (None when the project is gone)."""
    try:
        return host_dir(store.get_project(slug), role)
    except KeyError:
        return None


def find_queues(store: Store, role: str, *, surface: Surface = DEFAULT_SURFACE) -> list[tuple[Path, str]]:
    """``(queue file, owning project slug)`` for each project in the store that has a
    directory on host ``role`` (``host_dir``; the others are skipped).

    Only ``<project>/<place>`` for each place of ``surface.queue_places`` (by default
    ``decision-queue.md`` and ``ops/decision-queue.md``) counts; templates and other
    copies elsewhere in a repo are never imported.
    A file that two projects both reach is owned by the deeper project.
    """
    found: dict[str, tuple[Path, str, int]] = {}
    for project in store.list_projects():
        directory = host_dir(project, role)
        if directory is None:
            continue
        for place in surface.queue_places:
            path = directory / place
            if not path.is_file():
                continue
            key = path_key(path)
            depth = len(path_key(directory))
            if key not in found or depth > found[key][2]:
                found[key] = (path, project.slug, depth)
    return [(path, slug) for path, slug, _ in sorted(found.values(), key=lambda v: v[0].as_posix())]


@dataclass
class ImportReport:
    """What one import did. ``files``: (queue file, lines projected) per file that imported; ``errors``:
    ``"<file>: <reason>"`` per file that failed; ``adapter_lines``: one line per owner adapter as
    ``dragonos import`` prints it (failures start with ``error: adapter``); ``found``: every queue file
    found (imported or not); ``lines``: the per-file lines ``dragonos import`` prints."""
    files: list[tuple[str, int]] = field(default_factory=list)
    new: int = 0
    updated: int = 0
    projected: int = 0
    errors: list[str] = field(default_factory=list)
    adapter_lines: list[str] = field(default_factory=list)
    adapters_failed: bool = False
    found: list[Path] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)


def run_import(store: Store, cfg: Config, *, skip: Collection[Path] = (),
               adapters: tuple[list[LoadedAdapter], list[AdapterError]] | None = None,
               fetched: dict[str, object] | None = None) -> ImportReport:
    """Import every queue file on host ``cfg.host_role`` (``find_queues``, each with ``base=`` its project's
    directory there), project the owner's answers back into them, then run the owner adapters. One bad
    file or adapter never stops the rest. Queue files under a directory in ``skip`` are left alone (a
    clone that could not fast-forward). ``adapters`` is ``load_adapters``'s result when the caller already
    loaded them (else they load here) and ``fetched`` is ``run_fetches``'s (else each ``fetch`` runs inline,
    see ``run_imports``)."""
    report = ImportReport()
    skipped = [path_key(s) for s in skip]
    queues = find_queues(store, cfg.host_role, surface=cfg.surface)
    report.found = [f for f, _ in queues]
    for f, slug in queues:
        if any(_within(path_key(f), s) for s in skipped):
            continue
        try:
            base = queue_base(store, slug, cfg.host_role)
            n, u = import_file(store, f, project=slug, base=base, surface=queue_surface(cfg),
                               **_proactive_kw(cfg))
            report.new += n
            report.updated += u
            result = project_file_detail(store, f, base=base, project=slug)
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the run
            report.errors.append(f"{f.resolve().as_posix()}: {e}")
            continue
        report.projected += result.count
        report.files.append((f.resolve().as_posix(), result.count))
        report.lines.append(f"{f.resolve().as_posix()}: projected: {result.count} "
                            f"(branch: {result.branch or 'none, not a git repo'})")
    _run_mail(store, cfg, report)
    _run_roles(store, cfg, report)
    _run_adapters(store, cfg, report, adapters=adapters, fetched=fetched)
    return report


def _run_mail(store: Store, cfg: Config, report: ImportReport) -> None:
    """Config ``mail`` (Hubs build Phase 7b; off by default: nothing is read): the gmail-nightly queue as read-only
    cards and the newest mail brief as a notice, from the mail-routine clone ``mail.repo_dir``. One line each in
    ``adapter_lines`` (``mail queue: ...``, ``mail brief: ...``); every skipped line or brief, and any failure, is an
    ``error: mail: ...`` line (an import error on ``/api/status``). Never writes the clone and never raises."""
    from dragonos import mail_brief
    from dragonos.adapters import gmail_queue
    mail = getattr(cfg, "mail", None)
    if mail is None or not mail.enabled or mail.repo_dir is None:
        try:   # switched off: open mail cards and notices close (dropped), so nothing of the mail lingers
            gmail_queue.close_all(store, "mail import is off (config mail.enabled)")
        except Exception as e:  # noqa: BLE001 - never stops the import
            log.warning("sync: closing mail items failed: %s", e)
        return
    repo = Path(mail.repo_dir)
    errors: list[str] = []
    try:
        queue = repo / mail.queue_path
        if mail_brief.inside(queue, repo):   # no symlink, nothing reached through one out of the clone
            rules = repo / mail.rules_path
            rules_text = rules.read_text(encoding="utf-8") if mail_brief.inside(rules, repo) else None
            if rules_text is None:
                errors.append(f"{mail.rules_path}: not found (or a symlink); open lines not cross-checked against "
                              "rules.md")
            q = gmail_queue.import_queue(store, queue, project=mail.project, queue_path=mail.queue_path,
                                         rules_text=rules_text)
            errors += [f"{mail.queue_path}: {p}" for p in q.problems]
            report.adapter_lines.append(f"mail queue: new {q.new} updated {q.updated} closed {q.closed}")
        else:
            errors.append(f"{mail.queue_path}: not found in {repo.as_posix()} (or a symlink)")
    except Exception as e:  # noqa: BLE001 - one bad file never stops the import
        errors.append(f"{mail.queue_path}: {type(e).__name__}: {e}")
    try:
        b = mail_brief.import_briefs(store, repo, mail.brief_glob)
        errors += b.problems
        report.adapter_lines.append(f"mail brief: new {b.new} updated {b.updated} closed {b.closed}")
    except Exception as e:  # noqa: BLE001 - one bad file never stops the import
        errors.append(f"brief: {type(e).__name__}: {e}")
    report.adapter_lines += [f"error: mail: {line}" for line in errors]


def _run_roles(store: Store, cfg: Config, report: ImportReport) -> None:
    """Config ``roles`` (Hubs build Phase 8; off by default: nothing is read, filed or written): the weekly
    Opportunities cards from the hubs' saved role replies, proposal expiry, the auditor's Monday card and the hit-rate
    record (``dragonos.roles.importer.run``). One ``roles: ...`` line and one ``roles record: ...`` line in
    ``adapter_lines``; every skipped file and a record that could not be written is an ``error: roles: ...`` line.
    Never writes the hubs' or the auditor's folders and never raises."""
    roles = getattr(cfg, "roles", None)
    if roles is None or not roles.enabled:
        return
    from dragonos.roles import answers, importer
    try:
        result, line, ok = importer.run(store, roles, today=answers.today(), hubs=frozenset(cfg.hubs.map))
    except Exception as e:  # noqa: BLE001 - one bad file never stops the import
        report.adapter_lines.append(f"error: roles: {type(e).__name__}: {e}")
        return
    report.adapter_lines.append(f"roles: new {result.new} updated {result.updated} closed {result.closed} "
                                f"expired {result.expired}")
    report.adapter_lines.append(f"roles record: {line}" if ok else f"error: roles: {line}")
    report.adapter_lines += [f"error: roles: {p}" for p in result.problems]
    report.adapter_lines += [f"roles: {n}" for n in result.notes]


def _within(key: str, root: str) -> bool:
    return key == root or key.startswith(root.rstrip("/") + "/")


def _planner_on(cfg) -> bool:
    """Config ``planner.enabled`` (v0.18.0): the GitHub adapter reads each mapped repo's last push only then."""
    return getattr(getattr(cfg, "planner", None), "enabled", False) is True


def _worker_refs(cfg) -> dict[str, str]:
    """Hubs Phase 9: {hub repo (``config.hub_repos``): the hub that owns it} while config ``hubs.worker_refs`` is on,
    else {}: the GitHub adapter reads each repo's ``worker/<its hub>/`` branches only."""
    hubs = getattr(cfg, "hubs", None)
    if getattr(hubs, "worker_refs", False) is not True:
        return {}
    from dragonos.config import hub_of, hub_repos
    return {repo: hub for repo in sorted(hub_repos(cfg)) for hub in [hub_of(cfg, None, repo)] if hub}


def _run_adapters(store: Store, cfg: Config, report: ImportReport, *,
                  adapters: tuple[list[LoadedAdapter], list[AdapterError]] | None = None,
                  fetched: dict[str, object] | None = None) -> None:
    """The owner adapters (config ``adapters:``, or the ``adapters`` already loaded), after the queues: one
    line each; ``adapters_failed`` when one did not load or its fetch or import failed (the others still
    ran)."""
    from dragonos.adapters.plugin import load_adapters, run_imports
    if adapters is None:
        adapters = load_adapters(cfg.adapters, planner=_planner_on(cfg), worker_refs=_worker_refs(cfg))
    loaded, errors = adapters
    for e in errors:
        report.adapter_lines.append(f"error: adapter {e}")
    report.adapters_failed = bool(errors)
    for adapter, result in run_imports(store, loaded, fetched=fetched):
        if isinstance(result, Exception):
            report.adapters_failed = True
            report.adapter_lines.append(f"error: adapter {adapter.spec.module}: {result}")
        else:
            report.adapter_lines.append(f"adapter {adapter.spec.module}: new {result.new} "
                                        f"updated {result.updated} closed {result.closed}")


HUB_BACKOFF_MAX = 60   # minutes: the longest wait between failed hub imports


def _utc_stamp() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SyncCycle:
    """serve's git sync and import timer, driven by the store thread (``store_tick`` after each sweep,
    ``import_tick`` every pass). Neither raises; ``errors()`` is safe from any thread."""

    def __init__(self, store: Store, cfg: Config, desk_lock: threading.Lock, *,
                 git_cmd: Sequence[str] = ("git",), clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], str] = _utc_stamp):
        self.store = store
        self.cfg = cfg
        self.desk_lock = desk_lock
        self.git_cmd = tuple(git_cmd)
        self.clock = clock
        self.now = now
        self._repos: dict[str, GitRepo] = {}
        self._git_errors: dict[tuple[str, str], str] = {}   # (repo path key, step) -> "git: <name>: <line>"
        self._import_errors: list[str] = []
        self._last_commit: float | None = None
        self._last_import: float | None = None
        self._last_hub_import: float | None = None
        self._hub_import_errors: list[str] = []
        self._hub_import_fails = 0   # failed hub imports in a row: the interval doubles, at most HUB_BACKOFF_MAX
        self._lock = threading.Lock()
        self.publisher: BriefPublisher | None = None
        if cfg.brief_publish is not None:
            self.publisher = BriefPublisher(store, cfg.brief_publish, git_cmd=self.git_cmd, clock=clock)
        self.morning = MorningCard(store, cfg) if cfg.brief_card else None
        self.release_watch = None   # Hubs Phase 6: only while releases.enabled (dragonos.release.watch)
        if cfg.releases.enabled:
            from dragonos.release.watch import ReleaseWatch
            self.release_watch = ReleaseWatch(store, cfg, desk_lock)
        elif cfg.releases.apps:   # switched off: no confirmation outlives the switch
            from dragonos.release.watch import remove_when_off
            try:
                remove_when_off(cfg)
            except OSError as e:
                log.warning("sync: release confirmations not removed: %s", e)

    def brief_status(self) -> str | None:
        """The brief publisher's desk line (``brief: published <date>`` / ``brief: unpublished since
        <date>``); None when brief publishing is off or no brief exists yet."""
        return self.publisher.status_line() if self.publisher is not None else None

    # -- repos ------------------------------------------------------------
    def _repo(self, path: Path) -> GitRepo:
        key = path_key(path)
        if key not in self._repos:
            self._repos[key] = GitRepo(path, git_cmd=self.git_cmd, clock=self.clock, lock=self.desk_lock)
        return self._repos[key]

    def _clones(self) -> list[GitRepo]:
        """Every git work tree directly under ``cfg.repos_dir``."""
        root = self.cfg.repos_dir
        if root is None or not root.is_dir():
            return []
        repos = [self._repo(d) for d in sorted(root.iterdir(), key=lambda p: p.name) if d.is_dir()]
        return [r for r in repos if r.is_repo()]

    def _ok(self, repo: GitRepo, step: str) -> None:
        with self._lock:
            self._git_errors.pop((path_key(repo.path), step), None)

    def _failed(self, repo: GitRepo, step: str, e: Exception) -> None:
        line = str(e.args[0]) if e.args else str(e)
        # "git: <repo> diverged" (Plan 5 §5 / R8), else "git: <repo>: <git's first stderr line>"
        text = f"git: {line}" if line == f"{repo.name} diverged" else f"git: {repo.name}: {line}"
        key = (path_key(repo.path), step)
        with self._lock:
            repeated = self._git_errors.get(key) == text
            self._git_errors[key] = text
        if not repeated:   # once per new failure, not every pass
            log.warning("sync: %s", text)

    # -- the commit pass --------------------------------------------------
    def store_tick(self) -> None:
        """At most every COMMIT_EVERY s, when ``cfg.git_commit``: commit the store dir, commit the dirty
        queue files of the project clones under ``repos_dir`` (body: the added answer lines), then push
        each repo with a remote that is ahead and due. Brief publishing (``cfg.brief_publish``) runs first on
        every tick, whatever ``git_commit`` and COMMIT_EVERY say, after the Morning brief card (``brief_card``:
        from ``brief_hour`` on it writes today's brief when missing, so the publish follows on the same tick).
        Never raises."""
        if self.morning is not None:
            with self.desk_lock:
                self.morning.tick()   # never raises
        if self.release_watch is not None:
            self.release_watch.tick()   # its own thread; the store half takes the desk lock itself; never raises
        if self.publisher is not None:
            try:
                self.publisher.tick()
            except Exception as e:  # noqa: BLE001 - tick never raises; belt and braces
                log.warning("sync: brief publish failed: %s", e)
        try:
            if not self.cfg.git_commit:
                return
            t = self.clock()
            if self._last_commit is not None and t - self._last_commit < COMMIT_EVERY:
                return
            self._last_commit = t
            store_repo = self._repo(self.store.root)
            self._commit_store(store_repo)
            clones = self._clones()
            self._commit_queues(clones)
            for repo in [store_repo, *clones]:
                self._push(repo)
        except Exception as e:  # noqa: BLE001 - the store must never stop for git
            log.warning("sync: commit pass failed: %s", e)

    def _commit_store(self, repo: GitRepo) -> None:
        try:
            if not repo.is_repo():
                raise GitError("not a git repository")
            if repo.dirty():
                repo.commit_all(f"store {self.now()}")
        except GitError as e:
            self._failed(repo, "commit", e)
        else:
            self._ok(repo, "commit")

    def _commit_queues(self, clones: list[GitRepo]) -> None:
        if not clones:
            return
        by_key = {path_key(r.path): r for r in clones}
        for project in self.store.list_projects():
            directory = host_dir(project, self.cfg.host_role)
            repo = by_key.get(path_key(directory)) if directory is not None else None
            if repo is None:
                continue
            files = [place for place in self.cfg.surface.queue_places if (repo.path / place).is_file()]
            try:
                for rel in files:
                    if not repo.dirty(rel):
                        continue
                    body = "\n".join(repo.added_lines(rel, ANSWER_MARKER))
                    repo.commit_paths([rel], f"dragonos {self.now()}", body=body)
            except GitError as e:
                self._failed(repo, "commit", e)
            else:
                self._ok(repo, "commit")

    def _push(self, repo: GitRepo) -> None:
        if not repo.is_repo() or not repo.push_due():
            return   # a failed push's error stays until its next attempt
        try:
            if repo.has_remote() and repo.ahead():
                repo.push()
        except GitError as e:
            self._failed(repo, "push", e)
        else:
            self._ok(repo, "push")

    # -- the import timer -------------------------------------------------
    def import_tick(self) -> None:
        """Every ``cfg.import_minutes`` (0 = never): pull each clone under ``repos_dir`` fast-forward (when
        ``cfg.git_commit``; a clone that fails is recorded and its queues skipped), load the owner adapters
        and run their ``fetch`` (``run_fetches``, at most ``cfg.fetch_timeout`` seconds) outside the desk
        lock, then ``run_import`` with those results under it. Never raises."""
        try:
            minutes = self.cfg.import_minutes
            t = self.clock()
            if not minutes or (self._last_import is not None and t - self._last_import < minutes * 60):
                self._hub_import(t)   # v0.18.0: hub repos' PRs more often; off unless proactive is on and hubs.map has repos
                return
            self._last_import = t
            if self._hub_import_fails == 0:
                self._last_hub_import = t   # the full import read the hub repos too
            skip: list[Path] = []
            if self.cfg.git_commit:
                for repo in self._clones():
                    try:
                        repo.pull_ff()
                    except GitError as e:
                        self._failed(repo, "pull", e)
                        skip.append(repo.path)
                    else:
                        self._ok(repo, "pull")
            try:
                from dragonos.adapters.plugin import load_adapters, run_fetches
                loaded, load_errors = load_adapters(self.cfg.adapters, planner=_planner_on(self.cfg),
                                                    worker_refs=_worker_refs(self.cfg))
                fetched = run_fetches(loaded, self.cfg.fetch_timeout)   # network: never under the desk lock
                with self.desk_lock:
                    report = run_import(self.store, self.cfg, skip=skip, adapters=(loaded, load_errors),
                                        fetched=fetched)
            except Exception as e:  # noqa: BLE001 - recorded; the next import tries again
                errors = [str(e)]
            else:
                errors = report.errors + [line.removeprefix("error: ")
                                          for line in report.adapter_lines if line.startswith("error: ")]
                log.info("sync: import: %d files, new %d, updated %d, projected %d",
                         len(report.files), report.new, report.updated, report.projected)
            with self._lock:
                self._import_errors = errors
            for line in errors:
                log.warning("sync: import: %s", line)
        except Exception as e:  # noqa: BLE001 - the store thread must never stop
            log.warning("sync: import pass failed: %s", e)

    def _hub_import(self, t: float) -> None:
        """Every ``hubs.import_minutes`` (5), only while ``waker.enabled`` and ``waker.proactive.enabled``: fetch and import the PRs of the
        hub repos only (``config.hub_repos``): each GitHub adapter runs with its ``options.repos`` cut to those repos,
        so its other repos and every other adapter and queue file stay on ``import_minutes``. No git pull. A failed
        hub import (an exception, an adapter error, or any repo GitHub refused: 403, 429, ...) doubles the interval (at most ``HUB_BACKOFF_MAX`` minutes) until one succeeds. It runs on the
        store thread like the full import and is bounded the same way (``fetch_timeout`` for the fetch, outside the
        desk lock; the import under it). Never raises."""
        try:
            from dragonos.config import GITHUB_ADAPTER, AdapterSpec, hub_repos
            on = self.cfg.waker.enabled and self.cfg.waker.proactive.enabled
            minutes = self.cfg.hubs.import_minutes if on else 0
            repos = hub_repos(self.cfg) if minutes else set()
            if not repos:
                return
            interval = min(minutes * (2 ** self._hub_import_fails), max(minutes, HUB_BACKOFF_MAX))
            if self._last_hub_import is not None and t - self._last_hub_import < interval * 60:
                return
            self._last_hub_import = t
            specs = []
            for spec in self.cfg.adapters:
                if spec.module != GITHUB_ADAPTER or not isinstance(spec.options.get("repos"), list):
                    continue
                mine = [r for r in spec.options["repos"] if isinstance(r, str) and r.lower() in repos]
                if mine:
                    specs.append(AdapterSpec(spec.module, spec.path, {**spec.options, "repos": mine}))
            if not specs:
                return
            from dragonos.adapters.plugin import load_adapters, run_fetches
            loaded, load_errors = load_adapters(specs, planner=_planner_on(self.cfg),
                                                worker_refs=_worker_refs(self.cfg))
            fetched = run_fetches(loaded, self.cfg.fetch_timeout)   # network: never under the desk lock
            report = ImportReport()
            with self.desk_lock:
                _run_adapters(self.store, self.cfg, report, adapters=(loaded, load_errors), fetched=fetched)
            errors = ["hub repos: " + line.removeprefix("error: ") for line in report.adapter_lines
                      if line.startswith("error: ")]
            for value in fetched.values():   # a repo GitHub refused (403, 429, ...) is an error too: it backs off
                if isinstance(value, dict):
                    errors += [f"hub repos: {repo}: {err}" for repo, err in value.items()
                               if isinstance(err, Exception)]
        except Exception as e:  # noqa: BLE001 - recorded; the next hub import tries again
            errors = [f"hub repos: {e}"]
        self._hub_import_fails = self._hub_import_fails + 1 if errors else 0
        with self._lock:
            self._hub_import_errors = errors
        for line in errors:
            log.warning("sync: import: %s", line)

    def errors(self) -> list[list[str]]:
        """``["git", "git: <repo>: <line>"]`` per repo step (commit, push, pull) whose last run failed (a later
        success of that step clears it), then ``["import", <error>]`` per error of the last import."""
        with self._lock:
            git = list(dict.fromkeys(self._git_errors.values()))
            return [["git", text] for text in git] + [["import", text] for text in
                                                      self._import_errors + self._hub_import_errors]
