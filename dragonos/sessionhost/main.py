"""``dragonos session-host`` (v0.13.0 spec G2, G12, G13): the box's owner sessions, run as their own uid.

The lane host's code (``LaneHost``) with role ``box``: it long-polls serve's ``GET /api/host/work?sessions=1``
over localhost with a ``host`` device token, takes only session work (box item lanes stay in serve, G2) and runs
it on its own ``Runner`` under ``<config dir>`` of the sessions uid. Folders live in that uid's home:
``projects/<repo>`` (a repo it lacks is cloned at session start) and ``projects/_new/<name>`` (``git init``).
Capacity (G12): ``Capacity`` parks the longest-idle session for a fourth, holds a message while every slot works,
and parks then refuses on the cgroup's memory line. Restart (G13): every box session rests ``parked``; a free
session's open card stays, an attached session's permission card (a lane's) is denied.

The Claude home (G10, Task 15), when its clone is there (``claude_home.path``, else ``<home>/claude-home``): links
into it (``claudehome.boxlinks``) at start and before a first turn, every session's memory in its ``memory/`` by
the ``autoMemoryDirectory`` setting (B-55), the pull before a first turn (``LaneHost._admit``), the push at a
session's end and every 10 minutes while any of its sessions is live (H-R14); a laptop-authored edit becomes the
session's home-change card (``claudehome.pending``) before any cycle, and the owner's answer comes back as
``session_home_change`` work.

Harden H3 (D2): ``session-host --dragon`` (``dragon=True``) is the Dragon host, under its own uid with a
``dragon``-flagged token: it runs Dragon's sid alone (serve's record says pinned; ``DRAGON``), one live session, a
poll lease id sent on every call, its own ``projects`` (links and the map, no clones, H-R15) and its own Claude home
clone labelled ``box-dragon``. The plain session host never runs Dragon.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

from dragonos.claudehome import boxlinks, pending
from dragonos.claudehome.sync import ClaudeHome
from dragonos.config import Config
from dragonos.lanehost.client import BoxClient
from dragonos.lanehost.main import LaneHost
from dragonos.lanes.dragon import DRAGON_LABEL, NOT_DRAGON, store_server_factory
from dragonos.lanes.errors import LaneError, errtext, failtext
from dragonos.lanes.records import _local_today
from dragonos.lanes.remote import SESSION_HOST
from dragonos.lanes.runner import Runner
from dragonos.lanehost.sessionwork import Wait
from dragonos.sessionhost.capacity import Capacity, MemReader, cgroup_reader

log = logging.getLogger("dragonos.sessionhost")

ROLE = SESSION_HOST
PROJECTS_DIR = "projects"
NEW_DIR = "_new"
CLONE_DIR = "claude-home"     # the box's Claude home clone in the sessions uid's home (G10, G17)
PENDING_DIR = "home-pending"  # home-change copies under this host's state folder (G10)
GIT_TIMEOUT_S = 300         # a clone of a big repo takes a while; the poll waits for it
MAX_PARKS = 8                # parks one admission may ask for before it gives up
DRAGON_MAX_LIVE = 1          # harden H3: the Dragon host runs one session, Dragon
_REPO_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def repo_name(url: str) -> str:
    """The folder a clone of ``url`` gets: its last path segment without ``.git`` (``owner/name.git`` ->
    ``name``); ValueError when that is not a plain folder name."""
    tail = PurePosixPath(url.replace("\\", "/").rstrip("/").split(":")[-1]).name
    name = tail[:-4] if tail.endswith(".git") else tail
    if not _REPO_NAME_RE.fullmatch(name) or name in (".", ".."):
        raise ValueError(f"not a repo name: {safe_url(url)!r}")
    return name


def safe_url(url: str) -> str:
    """``url`` without its userinfo (``https://user:token@host/x`` -> ``https://host/x``): what a note may say."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if "@" not in parts.netloc:
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]))


def _git(args: list[str], cwd: Path | None = None) -> None:
    """One git call; LaneError with git's first error line when it fails."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}   # never wait on a credential prompt
    try:
        done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True,
                              timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise LaneError(errtext(e)) from None
    if done.returncode != 0:
        lines = [ln.strip() for ln in (done.stderr or done.stdout or "").splitlines() if ln.strip()]
        raise LaneError(lines[-1] if lines else f"git {args[0]} exited {done.returncode}")


class SessionHost(LaneHost):
    ROLE = ROLE
    TAKES_LANES = False      # box item lanes run in serve (G2)
    TAKES_SESSIONS = True

    def __init__(self, cfg: Config, client: BoxClient, *, runner_factory=Runner,
                 clock: Callable[[], float] = time.monotonic, mem_reader: MemReader | None = None,
                 sleep: Callable[[float], object] = time.sleep, today: Callable[[], str] = _local_today,
                 root: Path | None = None, home: Path | None = None, out: Callable[[str], None] | None = None,
                 dragon: bool = False):
        # Harden H3 (D2): ``dragon`` is the Dragon host (``session-host --dragon``, its own uid and token): it runs
        # Dragon's sid alone, pinned, one live session; the plain host never runs Dragon. Set before the lane
        # host's setup: the connect guard and ``session_pinned`` read it.
        self.DRAGON = bool(dragon)
        if self.DRAGON and not getattr(client, "lease", None):
            client.lease = secrets.token_urlsafe(16)   # the poll lease id, this process's memory only (H-R5)
        super().__init__(cfg, client, runner_factory=runner_factory, clock=clock, sleep=sleep, today=today,
                         root=root, out=out)
        self.home = Path(home) if home is not None else Path.home()   # this uid's home
        self.projects_root = self.home / PROJECTS_DIR
        self.mirror.tracked_refusals.add(pending.OPEN_LINE)   # R-S2: a refused home card goes again (_home_prepare)
        sc = self.cfg.sessions
        self.capacity = Capacity(DRAGON_MAX_LIVE if self.DRAGON else sc.max_live, sc.park_minutes * 60, clock,
                                 mem_reader if mem_reader is not None else cgroup_reader())
        # Task 10 (B-13): Dragon's store tools call serve with the owner turn's nonce from the runner's memory; only
        # the Dragon host builds them (harden H3).
        self.runner.session_store_server = (store_server_factory(self.runner, client.dragon) if self.DRAGON
                                            else None)
        self._box_home_setup()

    # -- lifecycle (start: ``LaneHost.start`` denies an attached session's lane card, G13) ----
    def start(self) -> None:
        self._home_links()
        super().start()
        self._home_cards_from_disk()

    def _daily_backup(self) -> None:
        """Never: a store backup is the store, which no box session may read (serve refuses it too)."""

    # -- frames -----------------------------------------------------------
    def _on_frame(self, sid: str, frame: dict) -> None:
        if frame.get("type") == "state" and isinstance(frame.get("state"), str):
            self.capacity.observe(sid, frame["state"])
            if frame["state"] == "working":
                self._home_active = sid   # the last session with a turn: whose edit a cycle finds
                self._home_seen[sid] = self.clock()   # H-R14: the timer's owner is the latest live one
        super()._on_frame(sid, frame)

    # -- capacity (G12) -----------------------------------------------------
    def _free_figure(self) -> str | None:
        """Harden K-1: the cgroup's free memory for the sheet's "always on · <free> free"; ``""`` with no figure
        (serve clears a stale one). The Dragon host reports none (serve keeps the role's figures for this host)."""
        if self.DRAGON:
            return None
        return self.capacity.free() or ""

    def _admit(self, sid: str) -> None:
        """A message (or reply) that needs a process: it waits at the memory line as at the count (B-37); then
        the lane host's own admission (the Claude home pull before a first turn, G10)."""
        self._settle(sid, self.capacity.admit)
        super()._admit(sid)

    def _admit_start(self, sid: str) -> None:
        """A start: refused at the memory line with the figure (G12)."""
        self._settle(sid, self.capacity.admit_memory)

    def _settle(self, sid: str, rule) -> None:
        for _ in range(MAX_PARKS):
            verdict = rule(sid)
            if verdict.action == "run":
                return
            if verdict.action == "wait":
                raise Wait(verdict.detail)
            if verdict.action == "refuse":
                raise LaneError(verdict.detail)
            victim = verdict.detail
            try:
                self.runner.session_park(victim)
            except LaneError as e:
                log.warning("sessionhost: could not park %s for %s: %s", victim, sid, failtext(e))
            self.capacity.drop(victim)
        raise Wait("box busy: sessions are parking")

    # -- folders ------------------------------------------------------------
    def _session_folder(self, sid: str, entry: dict) -> str:
        """``new_folder``: ``projects/_new/<name>`` with ``git init``. ``repo`` (a clone URL): ``projects/<repo>``,
        cloned when the host lacks it. Otherwise ``folder`` is a path (relative ones under ``projects/``). The
        Dragon host starts nothing (H-R15: its ``projects`` holds the links and the map, no clones)."""
        if self.DRAGON:
            raise LaneError(NOT_DRAGON)
        folder = entry.get("folder")
        if not isinstance(folder, str) or not folder.strip():
            raise LaneError("folder is required")
        if entry.get("new_folder"):
            target = self.projects_root / NEW_DIR / folder
            if not _REPO_NAME_RE.fullmatch(folder):
                raise LaneError("a new folder is one name: letters, digits, '.', '_', '-'")
            target.mkdir(parents=True, exist_ok=True)
            if not (target / ".git").exists():
                _git(["init", "-q"], cwd=target)
            return target.as_posix()
        repo = entry.get("repo")
        if isinstance(repo, str) and repo.strip():
            return self._clone(sid, repo.strip())
        path = Path(self._local_folder(folder))
        if not path.is_dir():
            raise LaneError(f"folder not found: {folder}")
        return path.as_posix()

    def _local_folder(self, folder: str) -> str:
        """A folder of a box session: relative ones (``<repo>``, ``_new/<name>``, ``projects/...``) are under
        ``projects/``; ``projects`` itself (Dragon's, ``dragon.DRAGON_FOLDER``) is that root, made when missing."""
        root = self.projects_root.resolve()
        if Path(folder).is_absolute() or PurePosixPath(folder).is_absolute():
            # Fix round 2 ruling: an absolute folder too must resolve inside projects/ (never /etc, the claude home).
            target = Path(folder)
            if not (target.resolve() == root or target.resolve().is_relative_to(root)):
                raise LaneError(f"folder outside {PROJECTS_DIR}/: {folder}")
            return target.as_posix()
        parts = PurePosixPath(folder.replace("\\", "/")).parts
        if parts and parts[0] == PROJECTS_DIR:
            parts = parts[1:]
        target = self.projects_root.joinpath(*parts)
        if ".." in parts or not (target.resolve() == root or target.resolve().is_relative_to(root)):
            raise LaneError(f"folder outside {PROJECTS_DIR}/: {folder}")
        if not parts:
            self.projects_root.mkdir(parents=True, exist_ok=True)
        return target.as_posix()

    def _clone(self, sid: str, repo: str) -> str:
        if self.DRAGON:
            raise LaneError(NOT_DRAGON)   # H-R15: no repo clones under the Dragon uid
        try:
            target = self.projects_root / repo_name(repo)
        except ValueError as e:
            raise LaneError(str(e)) from None
        if (target / ".git").exists():
            return target.as_posix()
        shown = safe_url(repo)   # never a token in the transcript (it is mirrored to serve)
        if target.exists() and (not target.is_dir() or any(target.iterdir())):
            raise LaneError(f"{PROJECTS_DIR}/{target.name} exists and is not a clone of {shown}")
        self.runner.session_records.append(sid, {"kind": "note", "text": f"cloning {shown}…"})
        self.projects_root.mkdir(parents=True, exist_ok=True)
        created = not target.exists()
        try:
            _git(["clone", "-q", repo, target.as_posix()])
        except LaneError as e:
            if created:   # only a folder this clone made is ever removed
                shutil.rmtree(target, ignore_errors=True)
            raise LaneError(f"clone failed: {str(e).replace(repo, shown)}") from None
        return target.as_posix()

    # -- the Claude home on the box (G10, Task 15) ------------------------------
    def _box_home_setup(self) -> None:
        self._home_lock = threading.RLock()   # one cycle's owner at a time (poll thread and home thread)
        self._home_active: str | None = None
        self._home_seen: dict[str, float] = {}   # sid -> this host's clock at its last turn (H-R14)
        self._home_owner: str | None = None
        self.pending_root = self.root / PENDING_DIR
        path = self.cfg.claude_home.path
        self.claude_clone = Path(path) if path is not None else self.home / CLONE_DIR
        if not (self.claude_clone / ".git").exists():
            return
        # H-R14 (c): the Dragon clone labels its commits and conflict files ``box-dragon`` (the sessions one ``box``).
        self.claude_home = ClaudeHome(self.cfg, host=DRAGON_LABEL if self.DRAGON else self.ROLE,
                                      clone=self.claude_clone, areas=[],
                                      on_line=self.out, authored=boxlinks.BOX_HELD,
                                      guarded=boxlinks.GUARDED,
                                      prepare=self._home_prepare, after=self._home_after)
        memory = (self.claude_clone / "memory").as_posix()
        self.runner.session_memory_dir = lambda rec: memory   # P2: every box session shares the one memory

    def _home_links(self) -> None:
        if self.claude_home is None or not (self.claude_clone / ".git").exists():
            return
        try:
            lines = boxlinks.apply(self.home, self.claude_clone, self.projects_root,
                                   agents=self.cfg.roles.agents_sync)   # Hubs build Phase 8, off by default
            for line in lines or ():
                self.claude_home._line(line)   # to serve's ledger, and a notice there (desk.host_routes)
        except OSError as e:
            log.warning("sessionhost: Claude home links not made: %s", failtext(e))

    def _live_sids(self) -> list[str]:
        """The sids with a process here (read from the poll or home thread: a copy, retried once if it moved)."""
        for _ in range(2):
            try:
                return list(self.runner._owner_sessions)
            except RuntimeError:   # the loop thread changed the dict mid-copy
                continue
        return []

    def _home_latest_live(self) -> str | None:
        """H-R14 (a): the most recently active live session (its last turn), else None."""
        live = self._live_sids()
        return max(live, key=lambda s: self._home_seen.get(s, float("-inf"))) if live else None

    def _home_before_turn(self, sid: str) -> None:
        """The links, then the pull (on its own thread, waited for at most ``start_wait_s``, harden H5)."""
        if self.claude_home is None:
            return
        self._home_links()
        super()._home_before_turn(sid)

    def _home_pull(self, sid: str) -> None:
        """An edit found before the pull is the last active session's (else this one's). The cycle's owner lock
        is waited for at most ``claude_home.start_wait_s`` (harden H5): past it the pull is skipped."""
        if not self._home_lock.acquire(timeout=self.cfg.claude_home.start_wait_s):
            log.info("sessionhost: Claude home busy: no pull before %s", sid)
            return
        try:
            self._home_owner = self._home_active or sid
            super()._home_pull(sid)
        finally:
            self._home_lock.release()

    def _home_push_now(self, reason: str, sid: str | None) -> None:
        """A session's end push: its edits are its own; the timer's (H-R14 a): the most recently active live
        session's, else none (the collected edits wait out of the commit for the next session end)."""
        with self._home_lock:
            self._home_owner = sid or self._home_latest_live()
            self.claude_home.push(reason, auto=True)   # a no-op until the owner's first push (B-53)

    def _home_tick(self) -> None:
        """H-R14: every 10 minutes while any session of this host is live (the Dragon host's: Dragon). Hubs build
        Phase 8: otherwise the guarded paths (``agents/``) are still put back to HEAD and the agents link checked,
        with no session live (a hub's edit there would else stay live until the next session)."""
        if self._live_sids():
            self._home_push("timer")
        elif self.claude_home is not None:
            self._home_links()
            self.claude_home.guard_check()

    def _home_prepare(self) -> None:
        """Inside a cycle, before its commit: laptop-authored edits to the cycle owner's home-change card. R-S2:
        first, every card serve refused (409 ``pending.OPEN_LINE``: another was open there) is pushed again."""
        for sid in self.mirror.take_refused(pending.OPEN_LINE):
            change = pending.load(self.pending_root, sid)
            if change is not None:
                self._raise_home_card(sid, change, again=True)
        owner = self._home_owner
        if owner is None:
            return   # no session to ask: the edits stay out of the commit until a session's cycle takes them
        change = pending.collect(self.claude_clone, self.projects_root, owner, self.pending_root,
                                 run_git=self.claude_home.run_git, timeout=self.claude_home.timeout)
        if change is not None:
            self._raise_home_card(owner, change)

    def _home_after(self) -> None:
        """After a good cycle: the map again from what was pulled, unless a session edited it meanwhile (the next
        cycle's collect takes that edit: ``write_map`` never writes over an uncollected edit)."""
        boxlinks.write_map(self.claude_clone, self.projects_root)

    def _raise_home_card(self, sid: str, change: dict, again: bool = False) -> None:
        """The session's one home-change end card, written on the runner's loop. H-R16: the open card's change
        never changes (``pending.collect`` returns it as it was), so this replaces it only with the next card.
        ``again`` (R-S2): serve refused the record carrying it (409 ``pending.OPEN_LINE``): saved again even when
        the card is already on this host's record, so the record goes to serve at this push."""
        runner = self.runner

        async def put() -> None:
            rec = runner.session_records.get(sid)
            if rec is None:
                log.warning("sessionhost: home change of unknown session %s kept in %s", sid, PENDING_DIR)
                return
            card = pending.card(change, rec.name)
            if card in rec.end_cards and not again:
                return
            rec.end_cards = [c for c in rec.end_cards if c.get("kind") != pending.KIND] + [card]
            runner._save_session(rec)

        try:
            runner._call(put())
        except Exception as e:  # noqa: BLE001 - the copy stays on disk; the next start raises the card
            log.warning("sessionhost: home-change card of %s not raised: %s", sid, failtext(e))

    def _home_cards_from_disk(self) -> None:
        """At start: a card for every pending copy (one a shutdown cut off)."""
        if self.claude_home is None:
            return
        for sid in pending.pending_sids(self.pending_root):
            change = pending.load(self.pending_root, sid)
            if change is not None:
                self._raise_home_card(sid, change)

    def _work_home_change(self, sid: str, entry: dict, w: dict) -> None:
        """The owner's answer to the home-change card (``{accept, decline, files}``; ``files`` what the owner saw,
        H5): applied on the Claude home thread (commit the accepted files as shown, push, drop the copy), then the
        card is cleared (the next card, H-R16, takes its place)."""
        if self.claude_home is None:
            raise LaneError("no Claude home on this host")
        rec = self.runner.session_records.get(sid)
        card = next((c for c in rec.end_cards if c.get("kind") == pending.KIND), None) if rec else None
        if card is None:
            raise LaneError("no home-change card on this session")
        try:
            answer = pending.answer(card, entry.get("accept"), entry.get("decline"))
        except ValueError as e:
            raise LaneError(str(e)) from None
        files = entry.get("files") if isinstance(entry.get("files"), dict) else {}
        self._home_enqueue(lambda: self._home_answer(sid, answer, files))

    def _home_revert(self, sid: str, base: str, paths: list[str]):
        """Task 16: a record card's reverts are this session's cycle (as a home-change answer's)."""
        with self._home_lock:
            self._home_owner = self._home_active or sid
            return super()._home_revert(sid, base, paths)

    def _home_answer(self, sid: str, answer: dict, files: dict | None = None) -> None:
        with self._home_lock:
            self._home_owner = self._home_active or sid
            change = pending.load(self.pending_root, sid)
            res = None if change is None else pending.apply(change, answer["accept"], self.claude_home,
                                                            self.pending_root, files=files)
            now = pending.load(self.pending_root, sid)   # H-R16: the next card, when edits waited
        runner = self.runner
        failed = res is not None and not res.ok and now is not None and change is not None \
            and now.get("n") == change.get("n")
        if failed:
            line = f"home change not applied: {res.error}"   # the copy and the card stay: answer again
        elif res is None:
            line = "home change: nothing pending"
        else:
            line = f"home change: {len(res.applied)} accepted, {len(answer['decline'])} declined"
        notes = list(res.notes) if res is not None else []

        async def settle() -> None:
            rec = runner.session_records.get(sid)
            if rec is None:
                return
            if not failed:
                rec.end_cards = [c for c in rec.end_cards if c.get("kind") != pending.KIND] + (
                    [pending.card(now, rec.name)] if now is not None else [])
                runner._save_session(rec)
            for text in notes:   # H5: each refused or stale file, by path
                runner._session_append(sid, {"kind": "note", "text": text})
            runner._session_append(sid, {"kind": "note", "text": line})

        runner._call(settle())
