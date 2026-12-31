"""The Claude home sync (spec G10): live folders <-> the clone <-> the private remote.

One cycle (``pull`` or ``push``): copy the live files into the clone (new, changed and deleted by content hash
against the last synced manifest; a copy, never a junction or a symlink), refuse a commit that stages a credential,
commit, ``git pull --rebase``, copy into the live folders what the pull changed, and (``push``) push.

- Last writer wins per file: on a rebase conflict the version being pushed (this host's) wins and the other is
  kept as ``conflicts/<path>.<host>.<YYYYmmddTHHMMSS>`` in the same commit; one line per new conflict
  (``on_line`` and ``take_notes``), and the desk line ``memory: <n> conflict(s) kept``.
- Never blocks: every git call has ``git_timeout_s``; a failed cycle logs, sets the desk line
  ``memory: sync failed (<first line>)`` and returns a failed ``SyncResult``; live files are only written after
  a good pull. A live file edited while the cycle ran is left for the next one.
- Hook v3 I-1 (option A, the laptop: ``own_file`` set): a pulled change of a laptop-authored path (``set_aside``)
  is copied into the live files only when its (path, blob sha256) is in serve's accepted list (``accepted``: serve's
  ``GET /api/claude-home/accepted?since=``) or every commit that changed it since the last check is this host's
  (V-9: ``own_file``, one SHA per line, appended on every sync commit; never the author identity). Otherwise the
  live file is kept, the clone copy is kept as ``conflicts/<path>.unaccepted.<time>`` and the clone path is put
  back as it was before the pull (committed with it, so the next push restores the laptop's file), one line each
  and the desk line ``memory: <n> unaccepted change(s) kept``. A failed accepted read fails the cycle (nothing is
  copied out; the next cycle checks again). Memory paths stay two-way (G10).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from dragonos.claudehome import boxlinks
from dragonos.claudehome.manifest import Changes, Manifest, diff, scan
from dragonos.config import Config, claude_home_path
from dragonos.leakpatterns import is_cred_path, token_hits

log = logging.getLogger("dragonos.claudehome")

CONFLICTS = "conflicts"
MANIFEST_FILE = "dragonos-manifest.json"   # inside the clone's .git: per clone, never committed
STATE_FILE = "dragonos-home.json"          # the last cycle, for ``dragonos claude-home status``
MAX_REBASE_STEPS = 50
GIT_CONFIG = ("-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "-c", "core.quotepath=false")
# Harden H5 (L7-3): git never waits on a person: no terminal prompt, no credential manager window, no askpass
# helper, ssh in batch mode (with ``gh`` on PATH its credential helper answers instead, ``git_command``).
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true",
           "GIT_MERGE_AUTOEDIT": "no", "GCM_INTERACTIVE": "never", "GIT_ASKPASS": "", "SSH_ASKPASS": "",
           "GIT_SSH_COMMAND": "ssh -oBatchMode=yes"}
ARMED_RETRY_S = 600   # harden H5: a failed ``armed()`` check is cached this long (one log line per 10 minutes)

RunGit = Callable[..., subprocess.CompletedProcess]
WAITING_LINE = "memory: sync off until the Claude home's first push"   # G17: the owner reviews, then pushes
GUARDED_ASIDE = "dragonos-guarded"   # Hubs build Phase 8: under the clone's .git (never in the tree, never committed)
GUARDED_UNDONE = ("agents: a change under the Claude home's agents/ was undone; agent definitions change only in "
                  "the Claude home repo")   # a fixed line: serve files it as a notice (desk.host_routes)
GUARDED_BRANCH = ("agents: the Claude home clone is not on its synced branch; nothing was committed or pushed and "
                  "agents/ was put back to the synced branch's version")   # a fixed line, likewise
GUARDED_KEEP_DAYS = 30   # copies under .git/dragonos-guarded older than this are pruned
SET_ASIDE_LABEL = "laptop-session"   # harden H5 (S-9): a laptop clone-side edit kept as conflicts/<path>.<this>.<t>
UNACCEPTED_LABEL = "unaccepted"      # hook v3 I-1: a pulled laptop-authored change serve never accepted
OWN_FILE = "claude-home-own.txt"     # hook v3 V-9: the laptop sync's own commit SHAs, under the lanes home
# I-1: serve's accepted list, ``(entries from line since, next)`` (``BoxClient.accepted``)
AcceptedFetch = Callable[[int], "tuple[list[dict], int]"]


def git_command(args: list[str]) -> list[str]:
    """The full git argv of ``git <args>``: the fixed config, then (with ``gh`` on PATH) ``gh``'s credential helper
    alone (``credential.helper=`` clears any other, a prompting one among them)."""
    helper: list[str] = []
    gh = shutil.which("gh")
    if gh:
        helper = ["-c", "credential.helper=", "-c", f'credential.helper=!"{Path(gh).as_posix()}" auth git-credential']
    return ["git", *GIT_CONFIG, *helper, *args]


def _owner_ssh_command() -> str:
    """The owner's GIT_SSH_COMMAND: the live env, else the value V-11 popped from it at host start."""
    from dragonos.gate.gitshim import POPPED_RUNNERS   # lazy: gate/lanes never import claudehome, keep it that way
    return os.environ.get("GIT_SSH_COMMAND") or POPPED_RUNNERS.get("GIT_SSH_COMMAND", "")


def _repo_ssh_command(repo: Path | None) -> bool:
    """True when ``core.sshCommand`` is set for ``repo`` (one ``git config --get`` per call)."""
    if repo is None:
        return False
    try:
        proc = subprocess.Popen(["git", "config", "--get", "core.sshCommand"], cwd=repo, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return False
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and bool((out or "").strip())


def git_env(repo: Path | None = None) -> dict[str, str]:
    """The env of every sync git call: the fixed no-prompt set; ssh in batch mode only when the owner has no ssh
    command of their own (``GIT_SSH_COMMAND`` in the env or popped by V-11, or ``core.sshCommand`` in ``repo``): M-5."""
    env = {**os.environ, **GIT_ENV}
    owner = _owner_ssh_command()
    if owner:
        env["GIT_SSH_COMMAND"] = owner
    elif _repo_ssh_command(repo):
        env.pop("GIT_SSH_COMMAND", None)
    return env


def default_run_git(args: list[str], *, cwd: Path, timeout: float) -> subprocess.CompletedProcess:
    """``git <args>`` in ``cwd``; TimeoutExpired past ``timeout`` (the process is killed). Never prompts (H5)."""
    return subprocess.run(git_command(args), cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, env=git_env(cwd))


@dataclass
class Area:
    """One live file or folder and where it sits in the clone (``memory``, ``map/CLAUDE.md``, ``skills/x``)."""
    rel: str
    live: Path


@dataclass
class SyncResult:
    ok: bool
    action: str                                   # pull | push
    skipped: bool = False                         # a pull under ``pull_fresh_s`` after the last one
    error: str = ""
    changed: list[str] = field(default_factory=list)     # clone relpaths copied into the live folders
    conflicts: list[str] = field(default_factory=list)   # new conflicts/ files
    head: str = ""
    notes: list[str] = field(default_factory=list)       # harden H5: a home-change answer's per-file notes
    applied: list[str] = field(default_factory=list)     # harden H5: the home-change paths committed


def _write_atomic(path: Path, text: str) -> None:
    """Write ``text`` through ``<path>.tmp`` and ``os.replace`` (M-10: a torn state file read as ``{}`` would drop
    ``checked_head``)."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class SyncError(Exception):
    pass


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:200]
    return "unknown error"


class ClaudeHome:
    def __init__(self, cfg: Config, *, host: str, run_git: RunGit | None = None,
                 clock: Callable[[], float] = time.time, clone: Path | None = None,
                 areas: list[Area] | None = None, on_line: Callable[[str], None] | None = None,
                 authored: tuple[str, ...] = (), prepare: Callable[[], None] | None = None,
                 after: Callable[[], None] | None = None, set_aside: tuple[str, ...] = (),
                 accepted: AcceptedFetch | None = None, own_file: Path | None = None,
                 guarded: tuple[str, ...] | None = None):
        ch = cfg.claude_home
        self.host = host
        self.clone = Path(clone) if clone is not None else claude_home_path(ch)
        self.areas = list(areas or [])
        self.run_git = run_git or default_run_git
        self.clock = clock
        self.timeout = ch.git_timeout_s
        self.fresh_s = ch.pull_fresh_s
        self.start_wait_s = ch.start_wait_s   # harden H5: the pull before a first turn takes the lock this long
        self._armed_failed: float | None = None   # this clock at the last failed ``armed()`` check (H5)
        # harden H5 (S-9, the laptop): clone-side edits under these paths that no live copy made this cycle are
        # set aside (kept under conflicts/, restored from HEAD), never committed nor copied into the live files.
        self.set_aside = tuple(a.rstrip("/") for a in set_aside)
        self.on_line = on_line
        self.manifest = Manifest(self.clone / ".git" / MANIFEST_FILE)
        self.last_pull: float | None = None
        self.last_push: float | None = None
        self.error = ""
        self.waiting = False      # an automatic cycle found no remote branch yet (``armed``)
        self._armed = False       # the remote had the owner's first push (kept once seen)
        self._notes: list[str] = []
        self._lock = threading.RLock()
        # Task 15 (the box): paths this host never commits in a cycle (``boxlinks.LAPTOP_AUTHORED``), and hooks
        # run inside the cycle's lock: ``prepare`` first (the home-change collect), ``after`` on a good cycle.
        self.authored = tuple(a.rstrip("/") for a in authored)
        # Hubs build Phase 8 (``boxlinks.GUARDED``, ``agents/``): one way, from the repo. Every cycle (and
        # ``guard_check``) puts these paths back to HEAD, index included, whatever the difference (line ends too);
        # a copy of each changed regular file goes to ``.git/dragonos-guarded/`` (never committed). Before a push
        # they must equal upstream's, and in a rebase conflict upstream's version wins.
        # ``None`` (the default) is ``boxlinks.GUARDED``: every host guards them, however it was built.
        self.guarded = tuple(a.rstrip("/") for a in (boxlinks.GUARDED if guarded is None else guarded))
        self.prepare = prepare
        self.after = after
        # Hook v3 I-1 (the laptop): with ``own_file`` a pulled ``set_aside`` change is copied out only when serve
        # accepted its blob (``accepted``; None: no list reachable, the cycle fails on such a change) or the commit
        # that wrote it is this host's own (V-9).
        self.own_file = Path(own_file) if own_file is not None else None
        self.accepted_fetch = accepted
        self._accepted: set[tuple[str, str]] = set()   # (path, sha256) serve accepted; sha256 "": deleted
        self._accepted_next = 0

    # -- git ----------------------------------------------------------------
    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        try:
            r = self.run_git(list(args), cwd=self.clone, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise SyncError(f"git {args[0]} timed out after {self.timeout} s") from None
        except OSError as e:
            raise SyncError(f"git {args[0]}: {e}") from None
        if check and r.returncode != 0:
            raise SyncError(f"git {args[0]}: {_first_line(r.stderr or r.stdout)}")
        return r

    def head(self) -> str:
        try:
            r = self._git("rev-parse", "HEAD", check=False)
        except SyncError:
            return ""
        return r.stdout.strip() if r.returncode == 0 else ""

    def changed_memory_since(self, base: str) -> list[str]:
        """The ``memory/`` files that differ between ``base`` and HEAD (the session-end card's list)."""
        if not base:
            return []
        try:
            r = self._git("diff", "--name-only", base, "HEAD", "--", "memory/", check=False)
        except SyncError:
            return []
        return sorted(line.strip() for line in r.stdout.splitlines() if line.strip()) if r.returncode == 0 else []

    def conflicts(self) -> list[str]:
        root = self.clone / CONFLICTS
        if not root.is_dir():
            return []
        return sorted(f"{CONFLICTS}/{p.relative_to(root).as_posix()}" for p in root.rglob("*")
                      if p.is_file() and p.name != ".keep")

    def memory_line(self) -> str:
        """The desk line: a failed sync first, else the kept conflicts and (I-1) unaccepted changes, else ''."""
        if self.error:
            return f"memory: sync failed ({self.error})"
        if self.waiting:
            return WAITING_LINE
        kept = self.conflicts()
        u = sum(1 for k in kept if f".{UNACCEPTED_LABEL}." in k.rsplit("/", 1)[-1])
        n = len(kept) - u
        parts = ([f"{n} conflict{'s' if n != 1 else ''} kept"] if n else []) + \
                ([f"{u} unaccepted change{'s' if u != 1 else ''} kept"] if u else [])
        return f"memory: {', '.join(parts)}" if parts else ""

    def take_notes(self) -> list[str]:
        """The lines of new conflicts not yet handed out (once each)."""
        with self._lock:
            out, self._notes = self._notes, []
        return out

    def put_back_notes(self, notes: list[str]) -> None:
        with self._lock:
            self._notes = list(notes) + self._notes

    # -- the live copy ------------------------------------------------------
    def _live_tree(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for a in self.areas:
            out.update(scan(a.live, a.rel))
        return out

    def _clone_tree(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for a in self.areas:
            out.update(scan(self.clone / a.rel, a.rel))
        return out

    def _area(self, rel: str) -> Area | None:
        return next((a for a in self.areas if rel == a.rel or rel.startswith(a.rel + "/")), None)

    def _live_path(self, rel: str) -> Path | None:
        a = self._area(rel)
        if a is None:
            return None
        return a.live if rel == a.rel else a.live / rel[len(a.rel) + 1:]

    def copy_live_to_clone(self) -> Changes:
        """New, changed and deleted live files into the clone (an area whose live root is missing moves nothing:
        a vanished folder never deletes the remote's copy)."""
        with self._lock:
            present = [a for a in self.areas if a.live.exists() and not a.live.is_symlink()]
            live, clone = {}, {}
            for a in present:
                live.update(scan(a.live, a.rel))
                clone.update(scan(self.clone / a.rel, a.rel))
            last = {k: v for k, v in self.manifest.load().items()
                    if any(k == a.rel or k.startswith(a.rel + "/") for a in present)}
            ch = diff(live, clone, last)
            for rel in ch.changed + ch.deleted:
                # harden H5 (S-9): the live file wins, but a session's clone-side edit of a set-aside path made in
                # the same cycle is kept (conflicts/<path>.laptop-session.<t>) with its line, never lost silently
                if self._is_set_aside(rel) and clone.get(rel) is not None and clone.get(rel) != last.get(rel):
                    self._keep_aside(rel)
            for rel in ch.new + ch.changed:
                _copy_file(self._live_path(rel), self.clone / rel)
            for rel in ch.deleted:
                _remove_file(self.clone / rel, stop=self.clone / self._area(rel).rel)
            self._snapshot = live
            return ch

    def copy_clone_to_live(self, changed: list[str]) -> list[str]:
        """Clone files into the live folders (a deleted one removed), skipping a live file edited since the copy
        in (``_snapshot``): the next cycle carries it. The relpaths written."""
        with self._lock:
            snap = getattr(self, "_snapshot", None) or {}
            live_now = self._live_tree()
            done = []
            for rel in changed:
                dst = self._live_path(rel)
                if dst is None or live_now.get(rel) != snap.get(rel):
                    continue
                src = self.clone / rel
                if src.is_file():
                    _copy_file(src, dst)
                else:
                    _remove_file(dst, stop=self._area(rel).live)
                done.append(rel)
            return done

    # -- one cycle -------------------------------------------------------------
    def armed(self, wait: float | None = None) -> bool:
        """True once ``origin`` has the branch (the owner's first push, spec G17). Until then an automatic cycle
        is a no-op: ``init``'s layout is never committed or pushed before the owner reviewed it. Never raises.
        A failed check (a hung or refused remote) is not tried again for ``ARMED_RETRY_S`` (harden H5). ``wait``:
        how long to wait for a cycle in flight (None: as long as it takes); past it, False for now."""
        if self._armed:
            return True
        if self._armed_failed is not None and self.clock() - self._armed_failed < ARMED_RETRY_S:
            return False
        if not self._lock.acquire(timeout=-1 if wait is None else wait):
            return False   # a cycle holds the clone: the next call checks
        try:
            try:
                branch = self._remote_branch()
                # Hubs build Phase 8: armed on the synced branch, whatever branch a session switched the clone to
                self._armed = branch is not None and self._remote_has(self._sync_branch())
            except SyncError as e:
                self.error = str(e)   # the desk line says why (a hung or refused remote)
                self._armed_failed = self.clock()
                log.info("claudehome: remote not checked (again in %d min): %s", ARMED_RETRY_S // 60, e)
                return False
            self._armed_failed = None
            self.waiting = not self._armed
            return self._armed
        finally:
            self._lock.release()

    def pull(self, force: bool = False, *, auto: bool = False) -> SyncResult:
        """``auto`` (the lane host's pull before a first turn): nothing until ``armed``; the cycle's lock is waited
        for at most ``start_wait_s`` (harden H5: a start never waits on another cycle)."""
        if auto and not self.armed(wait=self.start_wait_s):
            return SyncResult(ok=True, action="pull", skipped=True)
        if not force and self.last_pull is not None and self.clock() - self.last_pull < self.fresh_s:
            return SyncResult(ok=True, action="pull", skipped=True, head=self.head())
        return self._cycle("pull", "pull", wait=self.start_wait_s if auto else None)

    def push(self, reason: str, *, auto: bool = False) -> SyncResult:
        """``auto`` (the timer, a session's end, a lane stop): nothing until ``armed``."""
        if auto and not self.armed():
            return SyncResult(ok=True, action="push", skipped=True)
        return self._cycle("push", reason)

    def _cycle(self, action: str, reason: str, *, wait: float | None = None) -> SyncResult:
        """One cycle under the lock; ``wait`` (the pull before a first turn, harden H5): how long to wait for a
        cycle in flight before skipping this one."""
        if not self._lock.acquire(timeout=-1 if wait is None else wait):
            log.info("claudehome: %s %s skipped: another cycle holds the clone", self.host, action)
            return SyncResult(ok=True, action=action, skipped=True)
        try:
            return self._cycle_locked(action, reason)
        finally:
            self._lock.release()

    def _cycle_locked(self, action: str, reason: str) -> SyncResult:
        with self._lock:
            res = SyncResult(ok=False, action=action)
            try:
                self._on_sync_branch()   # Hubs build Phase 8: a cycle runs only on the branch this clone syncs
                if self.prepare is not None:
                    self._run_hook(self.prepare)
                self._guard()
                written = self.copy_live_to_clone()
                self._set_aside_clone_edits(written)
                self._commit(f"{self.host}: {reason}")
                self.manifest.save(self._clone_tree())
                branch = self._remote_branch()
                if branch is not None:
                    pre = self.head() if self.own_file is not None else ""   # I-1: the clone before the pull
                    if self.own_file is not None and not self._checked_head():
                        self._set_checked(pre, strict=True)   # a failed cycle's retry still checks this pull
                    pulled = self._remote_has(branch)
                    if pulled:
                        res.conflicts = self._pull(branch)
                        if self.own_file is not None:   # this host's commits, replayed: still its own (V-9)
                            self._record_own(self._rev_list("FETCH_HEAD..HEAD"))
                    after = self._clone_tree()
                    moved = sorted(k for k in set(after) | set(self._snapshot)
                                   if after.get(k) != self._snapshot.get(k))
                    if self.own_file is not None:   # I-1 (the laptop)
                        base = self._checked_head() or pre
                        if self._gated(moved, base):
                            moved = self._keep_unaccepted(moved, after, base)
                            after = self._clone_tree()
                        self._set_checked(self.head())
                    res.changed = self.copy_clone_to_live(moved)
                    self.manifest.save(after)
                    self.last_pull = self.clock()
                    if action == "push":
                        if self._guard_upstream(fetched=pulled) and self.own_file is not None:
                            self._set_checked(self.head())
                        self._git("push", "-q", "origin", f"HEAD:refs/heads/{branch}")
                        self.last_push = self.clock()
                res.ok, self.error = True, ""
                if self.after is not None:
                    try:
                        self.after()
                    except Exception:  # noqa: BLE001 - the cycle is done; the hook's own failure is logged
                        log.exception("claudehome: after-cycle hook failed")
            except SyncError as e:
                res.error = self.error = str(e)
                log.warning("claudehome: %s %s failed: %s", self.host, action, e)
            except OSError as e:
                res.error = self.error = _first_line(str(e))
                log.warning("claudehome: %s %s failed: %s", self.host, action, e)
            res.head = self.head()
            self._save_state(action, res)
            return res

    def _set_aside_clone_edits(self, written: Changes) -> None:
        """Harden H5 (S-9, the laptop): a clone path under ``set_aside`` (map, skills, ``plugins.txt``, ``box/``)
        that differs from HEAD and that this cycle's live copy did not write is a session's edit of the clone:
        kept as ``conflicts/<path>.laptop-session.<time>`` and restored from HEAD (a new file removed), so it is
        never committed nor copied into the live files. One line each (``on_line`` and ``take_notes``)."""
        if not self.set_aside:
            return
        st = self._git("status", "--porcelain", "-z", "-uall", "--", *self.set_aside)
        paths, deleted = _porcelain(st.stdout)
        mine = set(written.new) | set(written.changed) | set(written.deleted)
        for rel in sorted(set(paths) | set(deleted)):
            if rel in mine or not self._is_set_aside(rel) or self._same_as_head(rel):
                continue
            kept = self._keep_aside(rel, line=False)
            self._restore([rel])
            self._line(f"memory: clone edit set aside as {kept}" if kept else f"memory: clone edit undone {rel}")

    def _same_as_head(self, rel: str) -> bool:
        """``rel`` differs from HEAD only in its line ends (a clone committed with ``core.autocrlf=true``): not a
        session's edit."""
        # fix r2: bytes on both sides (never decoded text: an invalid byte or a lone CR must not look the same)
        try:
            data = (self.clone / rel).read_bytes()
            r = subprocess.run(git_command(["cat-file", "blob", f"HEAD:{rel}"]), cwd=self.clone,
                               capture_output=True, timeout=self.timeout, env=git_env(self.clone))
        except (OSError, subprocess.TimeoutExpired):
            return False
        if r.returncode != 0:
            return False
        return data.replace(b"\r\n", b"\n") == r.stdout.replace(b"\r\n", b"\n")

    def _is_set_aside(self, rel: str) -> bool:
        return any(rel == a or rel.startswith(a + "/") for a in self.set_aside)

    def _keep_aside(self, rel: str, *, line: bool = True) -> str | None:
        """The clone's ``rel`` copied to ``conflicts/<rel>.laptop-session.<time>``; that path, or None (no file)."""
        if not (self.clone / rel).is_file():
            return None
        target = f"{CONFLICTS}/{rel}.{SET_ASIDE_LABEL}.{time.strftime('%Y%m%dT%H%M%S', time.gmtime(self.clock()))}"
        _copy_file(self.clone / rel, self.clone / target)
        if line:
            self._line(f"memory: clone edit set aside as {target}")
        return target

    def _line(self, line: str) -> None:
        self._notes.append(line)
        log.warning("claudehome: %s", line)
        if self.on_line is not None:
            try:
                self.on_line(line)
            except Exception:  # noqa: BLE001 - a line never fails the sync
                log.exception("claudehome: line hook failed")

    def _commit(self, message: str) -> None:
        """Commit the clone's changes, never an ``authored`` path (they stay in the working tree: the box's
        ``prepare`` takes them out first; one left there makes the rebase pull refuse, so it is never pushed)."""
        held = tuple(dict.fromkeys(self.authored + self.guarded))
        if held:   # a staged held path never rides along: ``git commit`` takes the whole index
            self._git("reset", "-q", "--", *held, check=False)
        st = self._git("status", "--porcelain", "-z", "-uall")
        paths, deleted = _porcelain(st.stdout)
        paths = [p for p in paths if not self.is_authored(p)]
        deleted = [p for p in deleted if not self.is_authored(p)]
        if not paths and not deleted:
            return
        bad = [p for p in paths if self._secret(p)]
        if bad:
            self._restore(bad)
            raise SyncError(f"commit refused: {bad[0]} holds a credential")
        self._git("add", "-A", "--", ".", *(f":(exclude){a}" for a in held))
        if self._git("diff", "--cached", "--quiet", check=False).returncode == 0:
            return
        self._git(*self._ident(), "commit", "-q", "--no-verify", "-m", message)
        if self.own_file is not None:
            self._record_own([self.head()])

    @staticmethod
    def _run_hook(hook: Callable[[], None]) -> None:
        try:
            hook()
        except SyncError:
            raise
        except Exception as e:  # noqa: BLE001 - a hook's failure fails the cycle (never a commit past it)
            raise SyncError(f"prepare: {_first_line(str(e)) if str(e) else type(e).__name__}") from None

    def is_authored(self, rel: str) -> bool:
        return any(rel == a or rel.startswith(a + "/") for a in self.authored + self.guarded)

    def is_guarded(self, rel: str) -> bool:
        return any(rel == a or rel.startswith(a + "/") for a in self.guarded)

    # -- Hubs build Phase 8: guarded paths (agents/) flow from the repo only ----------------------------------
    def guard_check(self) -> int:
        """``_guard`` on its own (the box's timer while no session is live): the number of paths put back."""
        with self._lock:
            try:
                return self._guard()
            except (SyncError, OSError) as e:
                log.warning("claudehome: guarded paths not checked: %s", e)
                return 0

    def _guard(self) -> int:
        """Put every guarded path back to HEAD: non-regular entries (a symlink, a FIFO, the folder replaced by a
        link) removed, the index reset, tracked files checked out from HEAD (a line-end-only difference too),
        untracked and ignored files removed. A changed regular file is copied to ``.git/dragonos-guarded/<time>/``
        first. One ``GUARDED_UNDONE`` line when anything changed; the number of paths put back."""
        if not self.guarded:
            return 0
        self._prune_guarded()
        n = scrub_guarded(self.clone, self.guarded)
        self._clear_index_bits()
        st = self._git("status", "--porcelain", "-z", "-uall", "--ignored", "--", *self.guarded)
        paths, deleted = _porcelain(st.stdout)
        changed = [p for p in paths + deleted if self.is_guarded(p)]
        if not changed and not n:
            return 0
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(self.clock()))
        aside = self.clone / ".git" / GUARDED_ASIDE / stamp
        for rel in changed:
            src = self.clone / rel
            if src.is_file() and not src.is_symlink():
                _copy_file(src, aside / rel)
        self._git("reset", "-q", "--", *self.guarded, check=False)
        in_head = [g for g in self.guarded if self._git("ls-tree", "-r", "--name-only", "HEAD", "--", g,
                                                         check=False).stdout.strip()]
        if in_head:
            self._git("checkout", "HEAD", "--", *in_head)
        st = self._git("status", "--porcelain", "-z", "-uall", "--ignored", "--", *self.guarded)
        left, _gone = _porcelain(st.stdout)
        for rel in left:
            if self.is_guarded(rel):
                _remove_file(self.clone / rel, stop=self.clone)
        self._line(GUARDED_UNDONE)
        return len(changed) + n

    def _clear_index_bits(self) -> None:
        """``skip-worktree`` and ``assume-unchanged`` off every guarded path in the index, so git sees an edit."""
        files = [f for f in self._git("ls-files", "-z", "--", *self.guarded, check=False).stdout.split("\0") if f]
        for i in range(0, len(files), 200):   # one flag a call: git applies only one of the two when both are given
            for flag in ("--no-skip-worktree", "--no-assume-unchanged"):
                self._git("update-index", flag, "--", *files[i:i + 200], check=False)

    def _prune_guarded(self) -> None:
        """Remove the ``.git/dragonos-guarded/<time>`` copies older than ``GUARDED_KEEP_DAYS`` (by their name)."""
        root = self.clone / ".git" / GUARDED_ASIDE
        if not root.is_dir():
            return
        cutoff = time.strftime("%Y%m%dT%H%M%S", time.gmtime(self.clock() - GUARDED_KEEP_DAYS * 86400))
        for d in root.iterdir():
            if d.is_dir() and not d.is_symlink() and len(d.name) == 15 and d.name < cutoff:
                shutil.rmtree(d, ignore_errors=True)

    def _sync_branch(self) -> str:
        """The branch this clone syncs: the one recorded at its last good cycle; else origin's default branch
        (``ls-remote --symref``); else, with an empty remote, the current one (the owner's first push)."""
        recorded = self.state().get("branch")
        if isinstance(recorded, str) and recorded:
            return recorded
        r = self._git("ls-remote", "--symref", "origin", "HEAD", check=False)
        for line in r.stdout.splitlines():
            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
                return line[len("ref: refs/heads/"):-len("\tHEAD")]
        current = self._git("symbolic-ref", "--short", "HEAD", check=False).stdout.strip()
        heads = self._git("ls-remote", "--heads", "origin", check=False).stdout.strip()
        return current if not heads and current else "main"

    def _on_sync_branch(self) -> None:
        """Hubs build Phase 8: with a remote, a cycle runs only on the synced branch. On any other branch (a
        session's ``git checkout -b``) nothing is committed or pushed: agents/ is put back to the synced branch's
        version (``origin/<branch>``, else the local one), a ``GUARDED_BRANCH`` line goes to serve, and the cycle
        fails naming the fix."""
        current = self._remote_branch()
        if current is None:
            return
        want = self._sync_branch()
        if current == want:
            return
        for ref in (f"refs/remotes/origin/{want}", f"refs/heads/{want}"):
            if self._git("rev-parse", "--verify", "-q", ref, check=False).returncode == 0:
                self._restore_guarded_from(ref)
                break
        self._line(GUARDED_BRANCH)
        raise SyncError(f"cycle refused: the Claude home clone is not on {want} (fix: git -C {self.clone.as_posix()} "
                        f"checkout {want})")

    def _restore_guarded_from(self, ref: str) -> None:
        """The working tree's and index's guarded paths as ``ref`` has them (a copy of each changed file kept
        aside first); files under them that ``ref`` lacks are removed."""
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(self.clock()))
        aside = self.clone / ".git" / GUARDED_ASIDE / stamp
        scrub_guarded(self.clone, self.guarded)
        theirs = {f for f in self._git("ls-tree", "-r", "-z", "--name-only", ref, "--", *self.guarded,
                                       check=False).stdout.split("\0") if f}
        for g in self.guarded:
            top = self.clone / g
            for path in sorted(top.rglob("*")) if top.is_dir() else []:
                rel = path.relative_to(self.clone).as_posix()
                if path.is_file() and not path.is_symlink():
                    _copy_file(path, aside / rel)
                    if rel not in theirs:
                        _remove_file(path, stop=self.clone)
        if theirs:
            self._git("checkout", ref, "--", *self.guarded)

    def _guard_upstream(self, *, fetched: bool) -> bool:
        """Before a push (Hubs build Phase 8): when a local commit since this cycle's pull (``FETCH_HEAD``) touched
        a guarded path, even one undone again, the local commits are folded into one whose guarded paths are
        upstream's, so neither the change nor its text is pushed; memory and the rest still go. The working tree
        gets upstream's agents/ (a copy of each changed file kept aside). True when it folded."""
        if not self.guarded or not fetched:
            return False
        touched = self._git("log", "--format=", "--name-only", "FETCH_HEAD..HEAD", "--", *self.guarded,
                            check=False).stdout.strip()
        if not touched:
            return False
        self._restore_guarded_from("FETCH_HEAD")
        self._git("reset", "-q", "--soft", "FETCH_HEAD")
        self._git("reset", "-q", "FETCH_HEAD", "--", *self.guarded, check=False)
        if self._git("diff", "--cached", "--quiet", check=False).returncode != 0:
            self._git(*self._ident(), "commit", "-q", "--no-verify", "-m",
                      f"{self.host}: local changes since the last pull (agents/ as upstream has it)")
            if self.own_file is not None:
                self._record_own([self.head()])
        self._line(GUARDED_UNDONE)
        return True

    def _ident(self) -> list[str]:
        return [] if self._git("config", "user.email", check=False).stdout.strip() else \
            ["-c", f"user.name=dragonos {self.host}", "-c", "user.email=dragonos@localhost"]

    def commit_files(self, files: dict[str, Path | None], message: str) -> None:
        """The owner's accepted home change (Task 15): each relpath's new content from its source file (None:
        deleted), committed from this host, ``authored`` or not. SyncError on a failed git call or a credential."""
        with self._lock:
            for rel, src in files.items():
                if src is None:
                    _remove_file(self.clone / rel, stop=self.clone)
                else:
                    _copy_file(Path(src), self.clone / rel)
            bad = [rel for rel, src in files.items() if src is not None and self._secret(rel)]
            if bad:
                self._restore(bad)
                raise SyncError(f"commit refused: {bad[0]} holds a credential")
            self._git("add", "-A", "--", *files)
            if self._git("diff", "--cached", "--quiet", check=False).returncode == 0:
                return
            self._git(*self._ident(), "commit", "-q", "--no-verify", "-m", message)
            if self.own_file is not None:
                self._record_own([self.head()])

    # -- hook v3 I-1: only serve-accepted laptop-authored changes are copied out -------------------------------
    def _gated(self, moved: list[str], base: str) -> bool:
        """Some moved path is laptop-authored and changed in the clone since ``base``."""
        return any(self._pulled(rel, base) for rel in moved)

    def _pulled(self, rel: str, base: str) -> bool:
        """``rel`` is laptop-authored and its committed content changed between ``base`` and HEAD (no ``base``:
        True). A path already in the clone at ``base`` (an earlier copy-out that did not happen) is not."""
        if not self._is_set_aside(rel):
            return False
        if not base:
            return True
        r = self._git("diff", "--quiet", base, "HEAD", "--", rel, check=False)
        return r.returncode != 0

    def _checked_head(self) -> str:
        """The head the last copy-out check passed (I-1); kept in the state file across restarts. A failed cycle
        leaves it, so the next one checks everything the failed pull brought."""
        sha = self.state().get("checked_head")
        if not isinstance(sha, str) or not sha:
            return ""
        return sha if self._git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0 else ""

    def _set_checked(self, sha: str, strict: bool = False) -> None:
        """Record ``sha`` as ``checked_head``. ``strict``: a failed write fails the cycle (``SyncError``) instead of
        being logged; the pre-pull record is strict, or a failed cycle's retry would copy its pull unchecked."""
        if not sha:
            return
        try:
            path = self.clone / ".git" / STATE_FILE
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            data["checked_head"] = sha
            _write_atomic(path, json.dumps(data, indent=1))
        except (OSError, ValueError) as e:
            if strict:
                raise SyncError(f"checked head not recorded: {_first_line(str(e))}") from e
            log.warning("claudehome: checked head not recorded (the next cycle checks from the older one): %s", e)

    def _rev_list(self, spec: str, *paths: str) -> list[str]:
        r = self._git("rev-list", spec, *(("--", *paths) if paths else ()), check=False)
        return [line.strip() for line in r.stdout.splitlines() if line.strip()] if r.returncode == 0 else []

    def _record_own(self, shas: list[str]) -> None:
        """V-9: append this host's sync commits to ``own_file`` (no file: nothing)."""
        shas = [s for s in shas if s]
        if self.own_file is None or not shas:
            return
        try:
            self.own_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.own_file, "a", encoding="utf-8") as f:
                f.write("".join(f"{s}\n" for s in shas))
        except OSError as e:
            log.warning("claudehome: own commits not recorded: %s", e)

    def _own_shas(self) -> set[str]:
        try:
            return {line.strip() for line in self.own_file.read_text(encoding="utf-8").splitlines() if line.strip()}
        except (OSError, UnicodeDecodeError, AttributeError):
            return set()

    def _own_change(self, rel: str, base: str, own: set[str]) -> bool:
        """V-9 (fix r1): ``rel``'s change since ``base`` is this host's own only when EVERY commit in
        ``base..HEAD`` touching it is in the own record. A replayed own commit on top of another's change (a clean
        rebase merge of an owner edit and a session's) is not: its merged blob goes to the accepted check."""
        commits = self._rev_list(f"{base}..HEAD" if base else "HEAD", rel)
        return bool(commits) and all(c in own for c in commits)

    def _refresh_accepted(self) -> None:
        """Serve's new accepted entries since the last read (a shorter list than seen: read it all again).
        SyncError when it cannot be read (the cycle copies nothing out)."""
        if self.accepted_fetch is None:
            raise SyncError("accepted list: no desk to ask (a laptop-authored change waits)")
        try:
            entries, nxt = self.accepted_fetch(self._accepted_next)
            if not isinstance(nxt, int) or nxt < self._accepted_next:
                self._accepted, self._accepted_next = set(), 0
                entries, nxt = self.accepted_fetch(0)
        except SyncError:
            raise
        except Exception as e:  # noqa: BLE001 - the box away, a refusal: the next cycle asks again
            raise SyncError(f"accepted list: {_first_line(str(e)) if str(e) else type(e).__name__}") from None
        for e in entries if isinstance(entries, list) else []:
            if not isinstance(e, dict) or not isinstance(e.get("path"), str):
                continue
            sha = e.get("sha256")
            if isinstance(sha, str) or sha is None:   # "" (or none): the path accepted as deleted
                self._accepted.add((e["path"], sha or ""))
        self._accepted_next = nxt if isinstance(nxt, int) else self._accepted_next

    def _keep_unaccepted(self, moved: list[str], after: dict[str, str], pre: str) -> list[str]:
        """``moved`` without the laptop-authored changes pulled since ``pre`` (the last checked head) that serve
        never accepted and this host never committed; each of those is kept as ``conflicts/<path>.unaccepted.
        <time>`` (a deletion keeps nothing) and put back in the clone as it was at ``pre``, in one commit."""
        own, fetched, out, kept = self._own_shas(), False, [], []
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(self.clock()))
        for rel in moved:
            if not self._pulled(rel, pre) or self._own_change(rel, pre, own):
                out.append(rel)
                continue
            if not fetched:
                self._refresh_accepted()
                fetched = True
            if (rel, after.get(rel) or "") in self._accepted:   # fix r1: the path and its blob, together
                out.append(rel)
                continue
            target = None
            if (self.clone / rel).is_file():
                target = f"{CONFLICTS}/{rel}.{UNACCEPTED_LABEL}.{stamp}"
                _copy_file(self.clone / rel, self.clone / target)
            if pre and self._git("cat-file", "-e", f"{pre}:{rel}", check=False).returncode == 0:
                self._git("checkout", pre, "--", rel)
            else:
                _remove_file(self.clone / rel, stop=self.clone)
            kept.append(target or rel)
        if kept:
            self._git("add", "-A", "--", *dict.fromkeys(
                [k for k in kept if k.startswith(CONFLICTS + "/")] + [r for r in moved if r not in out]))
            if self._git("diff", "--cached", "--quiet", check=False).returncode != 0:
                self._git(*self._ident(), "commit", "-q", "--no-verify", "-m",
                          f"{self.host}: unaccepted change{'s' if len(kept) != 1 else ''} kept")
                self._record_own([self.head()])
            for k in kept:
                self._line(f"memory: unaccepted change kept as {k}" if k.startswith(CONFLICTS + "/")
                           else f"memory: unaccepted deletion undone {k}")
        return out

    def _secret(self, rel: str) -> bool:
        if is_cred_path(rel):
            return True
        p = self.clone / rel
        try:
            if not p.is_file() or p.stat().st_size > (8 << 20):
                return False
            return bool(token_hits(p.read_bytes().decode("utf-8", "replace")))
        except OSError:
            return False

    def _restore(self, rels: list[str]) -> None:
        """Take refused files back out of the clone (a tracked one to HEAD, a new one removed)."""
        for rel in rels:
            tracked = self._git("ls-files", "--error-unmatch", "--", rel, check=False).returncode == 0
            if tracked:
                self._git("checkout", "HEAD", "--", rel, check=False)
            else:
                _remove_file(self.clone / rel, stop=self.clone)

    def _remote_branch(self) -> str | None:
        """The branch to sync with ``origin``; None with no remote (commits stay local)."""
        if "origin" not in self._git("remote").stdout.split():
            return None
        r = self._git("symbolic-ref", "--short", "HEAD", check=False)
        return r.stdout.strip() or "main"

    def _remote_has(self, branch: str) -> bool:
        return bool(self._git("ls-remote", "--heads", "origin", branch).stdout.strip())

    def _pull(self, branch: str) -> list[str]:
        r = self._git("pull", "-q", "--rebase", "--no-autostash", "origin", branch, check=False)
        if r.returncode == 0:
            return []
        if not self._rebasing():
            raise SyncError(f"git pull: {_first_line(r.stderr or r.stdout)}")
        try:
            return self._resolve()
        except SyncError:
            self._git("rebase", "--abort", check=False)
            raise

    def _rebasing(self) -> bool:
        git_dir = self.clone / ".git"
        return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()

    def _resolve(self) -> list[str]:
        """Each conflicted path: this host's version (the commit being replayed, stage 3) wins, upstream's (stage
        2) is kept under conflicts/ and staged with it; then ``rebase --continue``."""
        kept: list[str] = []
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(self.clock()))
        for _ in range(MAX_REBASE_STEPS):
            if not self._rebasing():
                break
            out = self._git("diff", "--name-only", "--diff-filter=U", "-z").stdout
            for rel in [p for p in out.split("\0") if p]:
                kept += self._settle(rel, stamp)
            r = self._git("rebase", "--continue", check=False)
            if r.returncode != 0 and self._rebasing():
                if self._git("diff", "--name-only", "--diff-filter=U").stdout.strip():
                    continue
                self._git("rebase", "--skip")   # nothing left of this commit
        if self._rebasing():
            raise SyncError("git rebase: could not settle the conflicts")
        for rel in kept:
            line = f"memory: conflict kept {rel}"
            self._notes.append(line)
            log.warning("claudehome: %s", line)
            if self.on_line is not None:
                try:
                    self.on_line(line)
                except Exception:  # noqa: BLE001 - a line never fails the sync
                    log.exception("claudehome: line hook failed")
        return kept

    def _settle(self, rel: str, stamp: str) -> list[str]:
        stages = {line.split()[2] for line in self._git("ls-files", "-u", "--", rel).stdout.splitlines()
                  if len(line.split()) >= 3}
        kept = []
        if self.is_guarded(rel):   # Hubs build Phase 8: upstream's version (stage 2) always wins; nothing kept
            if "2" in stages:
                self._git("checkout", "--ours", "--", rel)
                self._git("add", "--", rel)
            else:
                self._git("rm", "-q", "--", rel)
            return kept
        if "2" in stages:   # upstream's version: kept
            self._git("checkout", "--ours", "--", rel)
            target = f"{CONFLICTS}/{rel}.{self.host}.{stamp}"
            _copy_file(self.clone / rel, self.clone / target)
            self._git("add", "--", target)
            kept.append(target)
        if "3" in stages:   # this host's version: wins
            self._git("checkout", "--theirs", "--", rel)
            self._git("add", "--", rel)
        else:               # this host deleted it
            self._git("rm", "-q", "--", rel)
        return kept

    def _save_state(self, action: str, res: SyncResult) -> None:
        try:
            path = self.clone / ".git" / STATE_FILE
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            data.update({f"last_{action}": self.clock(), f"last_{action}_ok": res.ok, "error": self.error,
                         "head": res.head})
            if res.ok and not res.skipped and "branch" not in data:
                try:
                    if self._remote_branch() is not None:   # Hubs build Phase 8: the synced branch (``_sync_branch``)
                        data["branch"] = self._sync_branch()
                except SyncError:
                    pass
            _write_atomic(path, json.dumps(data, indent=1))
        except (OSError, ValueError):
            pass

    def state(self) -> dict:
        try:
            return json.loads((self.clone / ".git" / STATE_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}


def _porcelain(out: str) -> tuple[list[str], list[str]]:
    """``git status --porcelain -z``: (paths present in the tree, deleted paths)."""
    paths, deleted = [], []
    parts = out.split("\0")
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            i += 1   # the source path follows
        (deleted if "D" in code else paths).append(path)
    return paths, deleted


def scrub_guarded(clone: Path, guarded: tuple[str, ...]) -> int:
    """Remove every non-regular entry under the clone's guarded folders without following a link: the folder
    itself replaced by a symlink (or a file), a symlink, a FIFO, a socket or a device inside it. Nothing is read.
    The number removed (git then restores the tracked files from HEAD)."""
    n = 0
    for g in guarded:
        top = Path(clone) / g
        if top.is_symlink() or (top.exists() and not top.is_dir()):
            top.unlink()
            n += 1
            continue
        if not top.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
            for name in list(dirnames):
                if os.path.islink(os.path.join(dirpath, name)):
                    os.unlink(os.path.join(dirpath, name))
                    dirnames.remove(name)
                    n += 1
            for name in filenames:
                path = os.path.join(dirpath, name)
                if not stat.S_ISREG(os.lstat(path).st_mode):
                    os.unlink(path)
                    n += 1
    return n


def _copy_file(src: Path, dst: Path) -> None:
    """A plain copy through a temp file and ``os.replace`` (never a link)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".dragonos-tmp")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dst)


def _remove_file(path: Path, *, stop: Path) -> None:
    """Remove one file, then its emptied folders up to (not including) ``stop``."""
    try:
        if path.is_file() or path.is_symlink():
            path.unlink()
    except FileNotFoundError:
        return
    parent, stop = path.parent, Path(stop)
    try:
        while parent != stop and stop in parent.parents and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
    except OSError:
        pass
