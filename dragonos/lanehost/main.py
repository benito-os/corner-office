"""``dragonos lane-host``: poll the box for this laptop's lane work, run it here, mirror it back."""
from __future__ import annotations

import datetime as _dt
import logging
import os
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Callable

from dragonos import config as cfgmod
from dragonos.claudehome import boxlinks
from dragonos.claudehome.layout import claude_config_dir, live_memory_dir, skill_names
from dragonos.claudehome.sync import OWN_FILE, AcceptedFetch, Area, ClaudeHome
from dragonos.config import Config, claude_home_path
from dragonos.lanehost.client import BoxClient, BoxError, BoxRefused, lease_refused
from dragonos.lanehost.hoststore import HOST_ROLE, HostStore, MirroredLaneStore, MirroredSessionStore
from dragonos.lanehost.mirror import MIRROR_FILE, Mirror
from dragonos.lanehost.sessionwork import NEW_FOLDER_RE, SessionWorkMixin
from dragonos.lanes import session_end
from dragonos.lanes.dragon import NOT_DRAGON
from dragonos.lanes.errors import LANE_ENDED_DENY_NOTE, LAPTOP_ROOT_UNSET, failtext
from dragonos.lanes.records import Lane, Session, _local_today
from dragonos.lanes.runner import LaneError, LaneStartSlow, Runner
from dragonos.lanes.storetools import HttpAccess
from dragonos.store.store import _now

log = logging.getLogger("dragonos.lanehost")

POLL_WAIT_S = 25          # the long-poll's wait (the box caps it at 30)
RETRY_S = 5               # sleep after a failed poll
LEASE_RETRY_S = 2         # harden H3: sleep after a poll refused 403 ``lease`` (the lease frees at 90 s of silence)
BACKOFF_AFTER = 5         # consecutive failures before the long sleep
BACKOFF_S = 60
CLOSE_FLUSH_S = 10        # shutdown: how long the mirror may keep flushing
BACKUP_DIR = "backups"
NEW_DIR = "_new"          # new session folders: ``<laptop_root>/_new/<name>`` (the box: ``projects/_new``)
HOME_IDLE_S = 5           # shutdown: how long a Claude home push in flight may finish


def laptop_areas(cfg: Config) -> list[Area]:
    """The laptop's live files in the Claude home (spec G10, both ways): the projects root's memory folder and
    map (with ``sessions.laptop_root``), and the owner's skills by ``claude_home.skills`` / ``skip_skills``. Never
    ``agents``: the role agent definitions flow from the repo only (Hubs build Phase 8, ``boxlinks.GUARDED``), so the
    laptop's ``~/.claude/agents`` is never read into the clone."""
    areas: list[Area] = []
    root = cfg.sessions.laptop_root
    if root is not None:
        areas.append(Area("memory", live_memory_dir(root)))
        areas.append(Area("map/CLAUDE.md", Path(root) / "CLAUDE.md"))
    skills = claude_config_dir() / "skills"
    for name in skill_names(skills, cfg.claude_home.skills, cfg.claude_home.skip_skills):
        areas.append(Area(f"skills/{name}", skills / name))
    return areas


def _utc_stamp(epoch: float | None) -> str | None:
    """``ClaudeHome.last_pull`` (epoch seconds, its ``time.time`` clock) as ``YYYY-MM-DDTHH:MM:SSZ``; None when
    there is none or it is not a time."""
    if not isinstance(epoch, (int, float)) or isinstance(epoch, bool):
        return None
    try:
        return _dt.datetime.fromtimestamp(epoch, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def claude_home_for(cfg: Config, role: str, *, on_line: Callable[[str], None] | None = None,
                    accepted: AcceptedFetch | None = None, own_file: Path | None = None) -> ClaudeHome | None:
    """The laptop's Claude home sync when its clone exists (``dragonos claude-home init`` made it); None on any
    other role (the box's: ``SessionHost``, Task 15) or without a clone. Hook v3 I-1: ``own_file`` (the lanes
    home's ``claude-home-own.txt``, V-9) turns on the copy-out check, against serve's ``accepted`` list."""
    if role != HOST_ROLE:
        return None
    clone = claude_home_path(cfg.claude_home)
    if not (clone / ".git").exists():
        return None
    if cfg.sessions.laptop_root is None:
        log.warning("lanehost: sessions.laptop_root is not set: the Claude home syncs no memory and no map")
    return ClaudeHome(cfg, host=role, clone=clone, areas=laptop_areas(cfg), on_line=on_line,
                      accepted=accepted, own_file=own_file, **laptop_home_kw())


def laptop_home_kw() -> dict:
    """The laptop ClaudeHome's path rules (the lane host and ``dragonos claude-home``): harden H5 (S-9), a laptop
    session's edit of a laptop-authored path inside the clone is set aside; Hubs build Phase 8, ``agents/`` is
    guarded (put back to HEAD every cycle, never committed, never pushed: it flows from the repo only)."""
    return {"set_aside": boxlinks.LAPTOP_AUTHORED, "authored": boxlinks.GUARDED, "guarded": boxlinks.GUARDED}


def _inside_real(path: Path, root: Path) -> bool:
    """``path`` is ``root`` or under it once both are realpath'd (a junction or symlink out counts as outside)."""
    real, real_root = Path(os.path.realpath(path)), Path(os.path.realpath(root))
    return real == real_root or real.is_relative_to(real_root)


def _prompt_subject(lane: Lane) -> str:
    prompt = lane.pending
    if prompt.kind == "permission":
        return prompt.tool or "a tool call"
    for question in prompt.questions or []:
        if isinstance(question, dict) and question.get("question"):
            return str(question["question"])
    return "a question"


class LaneHost(SessionWorkMixin):
    """The laptop lane host; the box session host (``sessionhost.main.SessionHost``) is one with role ``box``
    that takes session work and no item lanes."""

    ROLE = HOST_ROLE          # this host's role: its records, project paths and work
    TAKES_LANES = True        # item lane work (start / deliver / stop)
    TAKES_SESSIONS = True     # session work (``sessions=1``; the laptop's since Task 13)
    DRAGON = False            # harden H3: only the Dragon host runs a pinned session; a record's own pinned is never read

    def __init__(self, cfg: Config, client: BoxClient, *, runner_factory=Runner,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], object] = time.sleep,
                 today: Callable[[], str] = _local_today, root: Path | None = None,
                 out: Callable[[str], None] | None = None):
        self.root = Path(root) if root is not None else cfgmod.config_dir()
        # Lane worktrees default to <root>/lanes beside the lane records (R18).
        self.cfg = replace(cfg, orchestrator=False, host_role=self.ROLE, lane_hosts=[self.ROLE],
                           remote_lane_hosts=[], lanes_dir=cfg.lanes_dir or self.root / "lanes")
        self.client = client
        self.clock = clock
        self.sleep = sleep
        self.today = today
        self.out = out or (lambda line: print(line, flush=True))
        self.mirror = Mirror(client, clock=clock, path=self.root / MIRROR_FILE)
        self.store = HostStore(client, self.root, self.mirror, roots=cfg.roots, surface=cfg.surface,
                               role=self.ROLE)
        self.lanes = MirroredLaneStore(self.store, root=self.root / "lanes")
        self.runner = runner_factory(self.store, self.cfg, lanes=self.lanes)
        # Task 13 (B-27): session records and transcripts mirror to serve, as the lanes' do.
        if getattr(self.runner, "session_records", None) is not None:
            sc = self.cfg.sessions
            records = MirroredSessionStore(self.store, root=self.root / "sessions", rotate_mb=sc.rotate_mb,
                                           rotate_keep=sc.rotate_keep)
            records.stamp = self.runner.session_records.stamp
            self.runner.session_records = records
        # v0.12.0 D6: the box's usage figure per project, from the work polls (the last one per slug);
        # the runner refuses a start and stops a lane with it (Runner._usage_figure).
        self.box_usage: dict[str, dict] = {}
        self.runner.usage_view = self.box_usage.get
        # v0.13.0 Task 9 (R13): the lanes' read tools read the box over this host's token.
        self.runner.store_access = HttpAccess(client, store=self.store, lanes=self.lanes, host_role=self.ROLE)
        self._acked: dict[str, dict] = {}   # delivery id applied by this process -> its ack
        self._nonces: dict[str, str] = {}   # F-3: a waiting Dragon delivery's nonce (serve hands it out once)
        self._dragon_sids: set[str] = set()   # H3: the sids serve said are Dragon's (the Dragon host runs only them)
        self._announced: set[str] = set()   # prompt ids already printed while the box was away
        self._backup_day: str | None = None
        self._stops: dict[str, threading.Thread] = {}   # item id -> its stop in flight
        self.box_away = False
        self.stalled = False   # the last poll's work could not move forward (see poll_once)
        self._fresh = 0
        self._skipped_lane_work = False
        if self.TAKES_SESSIONS:
            self._session_work_setup()
            self.runner.session_guard = self._session_guard   # H2 (S-2): every connect checks the record
            # H2/H3: Dragon or not is this host's (``DRAGON``) for the store tools, the nonce and the record turn
            self.runner.session_pinned = lambda rec: self.DRAGON
        # v0.13.0 Task 14 (G10): the Claude home sync (laptop) and the memory folder of laptop sessions (P2).
        # Hook v3 I-1: a pulled laptop-authored change is copied out only when serve accepted it (its accepted
        # list, read with this host's token) or this host's sync committed it (V-9, ``<root>/claude-home-own.txt``);
        # the desk line (``_home_report``'s ``memory``) counts the ones kept.
        self.claude_home: ClaudeHome | None = claude_home_for(self.cfg, self.ROLE, on_line=self.out,
                                                              accepted=getattr(client, "accepted", None),
                                                              own_file=self.root / OWN_FILE)
        self._home_mutex = threading.Lock()
        self._home_thread: threading.Thread | None = None
        self._home_queue: list[Callable[[], object]] = []
        self._home_due: float | None = None
        root = self.cfg.sessions.laptop_root
        if self.ROLE == HOST_ROLE and root is not None:
            memory = live_memory_dir(root).as_posix()
            self.runner.session_memory_dir = lambda rec: memory
        # Task 16 (G10): the record card follows this host's end push (``_record_end``), not the close itself.
        self._closes: dict[str, threading.Thread] = {}   # sid -> its close in flight (a record turn)
        if self.TAKES_SESSIONS:
            self.runner.record_card_at_close = False

    # -- lifecycle --------------------------------------------------------
    def start(self) -> None:
        """G13: an attached session's permission card is a lane's: denied; then the runner's own start rests
        every session of this host ``parked`` (a free session's card stays open)."""
        if self.TAKES_SESSIONS:
            self._deny_lane_cards()
            self._end_owner_orphans()   # hook v3 H-R1: before the runner rests this host's sessions
        enable = getattr(self.runner, "enable_gate", None)   # v0.13.2 Task 7: the git/gh shims, before any client
        if enable is not None:
            enable()
        self.runner.start_thread(sweep=True)
        self.mirror.start()

    def _deny_lane_cards(self) -> None:
        """Before the loop exists, as the runner's own start-time passes (``_mark_stale``). The note mirrors to
        serve, which writes the item's ``lane permission denied`` ledger line (a host has no item ledger)."""
        records = getattr(self.runner, "session_records", None)
        for rec in records.list() if records is not None else []:
            try:
                if rec.host != self.ROLE or not rec.item_id or rec.state == "closed" \
                        or rec.pending is None or rec.pending.kind != "permission":
                    continue
                self.runner._clear_pending(rec.sid, rec.pending.id, LANE_ENDED_DENY_NOTE, kind="session")
            except Exception as e:  # noqa: BLE001 - one record must not stop the start
                log.warning("lanehost: could not deny the lane card of %s: %s", rec.sid, failtext(e))

    def close(self, timeout: float = CLOSE_FLUSH_S) -> bool:
        """Stop the runner (live lanes stop with note ``shutdown``), then flush the mirror for up to
        ``timeout`` seconds. True when the box got everything."""
        try:
            self.runner.shutdown()
        except Exception as e:  # noqa: BLE001 - the flush below must still run
            log.warning("lanehost: runner shutdown failed: %s", failtext(e))
        self.home_idle(min(timeout, HOME_IDLE_S))
        return self.mirror.close(timeout=timeout)

    # -- the Claude home (G10) ----------------------------------------------
    def _home_before_turn(self, sid: str) -> None:
        """Before a session's process starts: pull (skipped when fresh; never raises), and the record's
        ``home_base`` (the commit before its first turn) when it has none. Harden H5 (L7-3): the pull runs on a
        thread of its own and the turn waits for it at most ``claude_home.start_wait_s``; a pull still running
        then finishes on its own (its lock keeps the cycles in order)."""
        if self.claude_home is None:
            return
        done = threading.Event()

        def pull() -> None:
            try:
                self._home_pull(sid)
            except Exception as e:  # noqa: BLE001 - a thread must not raise; the start goes on
                log.warning("lanehost: Claude home pull before %s failed: %s", sid, failtext(e))
            finally:
                done.set()

        threading.Thread(target=pull, name=f"dragonos-home-pull-{sid}", daemon=True).start()
        if not done.wait(self.cfg.claude_home.start_wait_s):
            log.warning("lanehost: Claude home pull before %s still running after %s s: the turn starts", sid,
                        self.cfg.claude_home.start_wait_s)
        records = getattr(self.runner, "session_records", None)
        rec = records.get(sid) if records is not None else None
        if rec is not None and not rec.home_base:
            rec.home_base = self.claude_home.head()
            if rec.home_base:
                records.save(rec)

    def _home_pull(self, sid: str) -> None:
        """The pull before ``sid``'s first turn (the box host's sets the cycle's owner first)."""
        self.claude_home.pull(auto=True)   # a no-op until the owner's first push (G17)

    def _home_push(self, reason: str, sid: str | None = None) -> None:
        """Commit and push on a thread of its own (the poll loop never waits on git); one at a time, in order.
        ``sid``: the session whose end this push is (the box host's home-change card goes on it, Task 15)."""
        self._home_enqueue(lambda: self._home_push_now(reason, sid))

    def _home_push_now(self, reason: str, sid: str | None) -> None:
        self.claude_home.push(reason, auto=True)   # a no-op until the owner's first push (G17)

    def _home_enqueue(self, job: Callable[[], object]) -> None:
        """Run ``job`` on the Claude home thread, after the jobs queued before it."""
        if self.claude_home is None:
            return
        with self._home_mutex:
            self._home_queue.append(job)
            if self._home_thread is not None:
                return
            self._home_thread = threading.Thread(target=self._home_worker, name="dragonos-claude-home",
                                                 daemon=True)
            self._home_thread.start()

    def _home_worker(self) -> None:
        while True:
            with self._home_mutex:
                if not self._home_queue:
                    self._home_thread = None
                    return
                job = self._home_queue.pop(0)
            try:
                job()
            except Exception as e:  # noqa: BLE001 - a daemon thread must not raise
                log.warning("lanehost: Claude home push failed: %s", failtext(e))

    def home_idle(self, timeout: float) -> bool:
        """Wait until no Claude home push runs or waits; True when none does."""
        deadline = time.monotonic() + timeout
        while True:
            with self._home_mutex:
                thread = self._home_thread
            if thread is None:
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            thread.join(min(left, 0.1))

    def _home_timer(self) -> None:
        """Every ``claude_home.timer_minutes`` (default 10) on this host's clock: a push (it carries the memory
        the owner's ordinary laptop sessions wrote)."""
        if self.claude_home is None:
            return
        now, period = self.clock(), self.cfg.claude_home.timer_minutes * 60
        if self._home_due is None:
            self._home_due = now + period
        elif now >= self._home_due:
            self._home_due = now + period
            self._home_tick()

    def _home_tick(self) -> None:
        """The timer's push (the box host's runs only while Dragon is live)."""
        self._home_push("timer")

    def _home_report(self) -> dict:
        """The work poll's ``memory`` line and new conflict ``notes`` (serve's desk line and ledger), and (harden
        K-1, the new-session sheet) this host's ``free`` figure and ``pull`` (its last Claude home pull, UTC)."""
        report: dict = {}
        free = self._free_figure()
        if free is not None:
            report["free"] = free
        if self.claude_home is None:
            return report
        report.update(memory=self.claude_home.memory_line(), notes=self.claude_home.take_notes())
        pull = _utc_stamp(getattr(self.claude_home, "last_pull", None))
        if pull is not None:
            report["pull"] = pull
        return report

    def _free_figure(self) -> str | None:
        """This host's capacity figure for the sheet (K-1); the laptop has none (the box session host's is its
        cgroup's free memory)."""
        return None

    # -- one poll ---------------------------------------------------------
    def poll_once(self, wait: int = POLL_WAIT_S) -> int:
        """Fetch the box's work and apply it in the order received; the number of work items handled.
        BoxError / BoxRefused when the poll itself fails."""
        report = self._home_report()
        try:
            work = self.client.work(wait, list(self.cfg.capabilities), sessions=self.TAKES_SESSIONS, **report)
        except Exception:
            if report.get("notes"):
                self.claude_home.put_back_notes(report["notes"])   # sent with a later poll
            raise
        self.box_usage.update(getattr(self.client, "usage", None) or {})
        self.box_away = False
        self._fresh = 0   # work items that did something new (not a delivery applied already)
        stops = {w.get("item_id") for w in work if w.get("action") == "stop"}
        for w in work:
            if "sid" in w:   # v0.13.0: a session's delivery (``SessionWorkMixin``)
                if self.TAKES_SESSIONS:
                    self._fresh += self._session_work(w)
                continue
            if not self.TAKES_LANES:
                if not self._skipped_lane_work:
                    self._skipped_lane_work = True
                    log.warning("lanehost: %s takes no item lane work; skipped: %r", self.ROLE, w)
                continue
            item_id, action = w.get("item_id"), w.get("action")
            if not isinstance(item_id, str) or not item_id:
                log.warning("lanehost: work without an item id: %r", w)
                continue
            if action in ("start", "deliver") and (item_id in stops or self._stopping(item_id)):
                # Its stop runs (or comes later in this batch): the stop goes first, and the
                # runner would hold this poll until it ends. Not applied, not acked: once the lane is
                # stopped the box acks a waiting deliver as cancelled.
                continue
            try:
                if action == "start":
                    self._fresh += self._start(item_id)
                elif action == "deliver":
                    self._fresh += self._deliver(item_id, w.get("entries") or [])
                elif action == "stop":
                    self._fresh += self._stop(item_id)
                else:
                    log.warning("lanehost: unknown work %r for %s", action, item_id)
            except Exception as e:  # noqa: BLE001 - one item's work never stops the others
                log.warning("lanehost: %s %s failed: %s", action, item_id, failtext(e))
        # Acks and records out before the next poll asks again. When they cannot go out, or the
        # work was all old, the box will answer the next poll at once with the same work:
        # run() then waits before polling again instead of spinning.
        flushed = self.mirror.flush() if work else True
        self.stalled = bool(work) and (not flushed or self._fresh == 0)
        return len(work)

    # -- session folders (``SessionWorkMixin`` hooks; the box host has its own) -------------
    def _session_folder(self, sid: str, entry: dict) -> str:
        """A laptop start's folder: ``new_folder`` makes ``<laptop_root>/_new/<name>`` (R16: refused without
        ``sessions.laptop_root``); otherwise ``folder`` is a laptop path (relative ones under ``laptop_root``).
        Every laptop session gets the owner's memory (the root's folder) through the CLI's
        ``autoMemoryDirectory`` setting (``runner.session_memory_dir``; P2 write verified, ruling B-46), so a
        folder that is not ``laptop_root`` itself needs no copy in or out."""
        folder = entry.get("folder")
        if not entry.get("new_folder"):
            return super()._session_folder(sid, {**entry, "folder": self._local_folder(str(folder or ""))})
        root = self.cfg.sessions.laptop_root
        if root is None:
            raise LaneError(LAPTOP_ROOT_UNSET)
        if not isinstance(folder, str) or not NEW_FOLDER_RE.fullmatch(folder):
            raise LaneError("a new folder is one name: letters, digits, '.', '_', '-'")
        target = Path(root) / NEW_DIR / folder
        target.mkdir(parents=True, exist_ok=True)
        return target.as_posix()

    def _admit(self, sid: str) -> None:
        """Before a session's process starts here: the Claude home pull (G10)."""
        self._home_before_turn(sid)

    def _work_close(self, sid: str, entry: dict, w: dict) -> None:
        """The close, then the end push, then the record card (G10). A close with a record turn (up to
        ``sessions.record_turn_s``) runs on a thread of its own, so the poll loop keeps answering serve."""
        if entry.get("record_turn") is True and self.runner.session_records.get(sid) is not None:
            thread = threading.Thread(target=self._close_on_thread, args=(sid, entry, w),
                                      name=f"dragonos-close-{sid}", daemon=True)
            self._closes[sid] = thread
            thread.start()
            return
        self._close_now(sid, entry, w)

    def _close_on_thread(self, sid: str, entry: dict, w: dict) -> None:
        try:
            self._close_now(sid, entry, w)
        except Exception as e:  # noqa: BLE001 - a thread must not raise; the record says how the close went
            log.warning("lanehost: close of %s failed: %s", sid, failtext(e))
        finally:
            if self._closes.get(sid) is threading.current_thread():
                self._closes.pop(sid, None)

    def _close_now(self, sid: str, entry: dict, w: dict) -> None:
        super()._work_close(sid, entry, w)
        self._home_push(f"session {sid} closed", sid)
        if self.claude_home is None:
            self._record_end(sid)
        else:   # after the push, on the Claude home thread: the card lists what that push carried
            self._home_enqueue(lambda: self._record_end(sid))

    def _session_closing(self, sid: str) -> bool:
        thread = self._closes.get(sid)
        return thread is not None and thread.is_alive()

    def _record_end(self, sid: str) -> None:
        """Task 16 (G10): the closed session's record card, from serve's proposals (this host's record has none)
        and the memory files changed between its ``home_base`` and HEAD (the end push is in)."""
        rec = self.runner.session_records.get(sid)
        if rec is None or self.DRAGON or rec.state != "closed":   # H2: this host's DRAGON, never the record's pinned
            return
        changed = self.claude_home.changed_memory_since(rec.home_base) if self.claude_home is not None else []
        try:
            self.runner.session_record_card(sid, changed, self._serve_proposals(sid))
        except Exception as e:  # noqa: BLE001 - a home-thread job: logged
            log.warning("lanehost: record card of %s not raised: %s", sid, failtext(e))

    def _serve_proposals(self, sid: str) -> dict | None:
        """Serve's copy of the session's proposals (``propose_record`` writes there); None when serve is away."""
        try:
            raw = self.client.session(sid, limit=1).get("session") or {}
        except Exception as e:  # noqa: BLE001 - the card goes up with what this host has
            log.warning("lanehost: proposals of %s not read from serve: %s", sid, failtext(e))
            return None
        proposals = raw.get("proposals") if isinstance(raw, dict) else None
        return proposals if isinstance(proposals, dict) else None

    def _work_record(self, sid: str, entry: dict, w: dict) -> None:
        """The owner's answer to the record card (Task 16): serve wrote the store; here each path of ``revert`` is
        restored from ``home_base`` and pushed (on the Claude home thread), then the card leaves the record."""
        card_id, revert = str(entry.get("card_id") or ""), entry.get("revert") or []
        if not isinstance(revert, list) or not all(isinstance(p, str) for p in revert):
            raise LaneError("revert must be a list of paths")
        rec = self.runner.session_records.get(sid)
        if rec is None:
            return
        base = rec.home_base

        def done() -> None:
            line = "record card answered"
            if revert and self.claude_home is None:
                line = "memory not reverted: no Claude home on this host"
            elif revert:
                try:
                    res = self._home_revert(sid, base, revert)
                    ok = res is None or res.ok
                    line = f"memory reverted: {', '.join(revert)}" if ok else f"memory not reverted: {res.error}"
                except Exception as e:  # noqa: BLE001 - the card ends either way; the line says why
                    line = f"memory not reverted: {failtext(e)}"
            self.runner.session_record_done(sid, card_id, line)

        if self.claude_home is None:
            done()
        else:
            self._home_enqueue(done)

    def _home_revert(self, sid: str, base: str, paths: list[str]):
        return session_end.revert_memory(self.claude_home, base, paths, sid)

    def _work_park(self, sid: str, entry: dict, w: dict) -> None:
        super()._work_park(sid, entry, w)
        self._home_push(f"session {sid} parked", sid)

    def _local_folder(self, folder: str) -> str:
        """A relative folder of serve's record (``_new/<name>`` before this host's record reached serve) is
        under ``laptop_root``; any other is the laptop path as given. Either must realpath inside ``laptop_root``
        (harden G3: a junction pointing out counts as outside); unset ``laptop_root`` refuses every laptop
        session folder."""
        root = self.cfg.sessions.laptop_root
        if root is None:   # never against the host's working directory, never anywhere on the disk
            raise LaneError(f"{LAPTOP_ROOT_UNSET}: {folder}")
        if not folder:
            raise LaneError("folder is required")
        target = Path(folder) if Path(folder).is_absolute() else Path(root) / folder
        if ".." in Path(folder).parts or not _inside_real(target, Path(root)):
            raise LaneError(f"folder outside laptop_root: {folder}")
        return folder if Path(folder).is_absolute() else target.as_posix()

    # -- the connect guard (harden H2, S-2) -----------------------------------------
    def _session_guard(self, rec: Session) -> None:
        """``Runner.session_guard``: before any connect, the record's mode passes ``_check_mode`` (no bypass off
        the box), its folder is this host's (``_local_folder``: inside the roots once realpath'd) and
        ``pinned`` is this host's (``DRAGON``), never the record's. LaneError refuses the connect. A relative folder
        (an old record) is settled to the host's path. ``rec`` is the runner's copy for the connect's options (the
        stored record keeps its fields)."""
        if self.DRAGON and rec.sid not in self._dragon_sids:
            raise LaneError(NOT_DRAGON)   # H3: the Dragon host connects only the sid serve says is Dragon
        self._check_mode(rec.mode)
        # ``_local_folder`` realpaths the folder (relative ones under the root) and refuses one outside the roots,
        # a link pointing out included; an absolute one comes back as given, a relative one as the host's path.
        rec.folder = self._local_folder(rec.folder)
        rec.pinned = self.DRAGON

    def _mirror_current(self, item_id: str, *, stopped: bool = False) -> None:
        """Send the lane record as it is here (stopped when asked and not live), so the box's
        requested/stop_requested copy ends; a lane this host never had goes back as a stopped stub."""
        lane = self.lanes.get(item_id)
        if lane is None:
            lane = Lane(item_id=item_id, host=self.ROLE, cwd="", state="stopped",
                        last_activity=_now())
        elif stopped and lane.state != "stopped" and item_id not in self.runner.live_ids():
            lane.state = "stopped"
        self.mirror.put(item_id, asdict(lane))

    def _start(self, item_id: str) -> int:
        """1 when the start was settled (started, or failed for good), 0 when it waits for a retry."""
        try:
            self.runner.start(item_id)
        except BoxError as e:
            # The box hiccupped mid-start (the item or project read): the box still says
            # ``requested`` and hands the start out again on a later poll.
            log.warning("lanehost: start %s waits for the box: %s", item_id, failtext(e))
            return 0
        except LaneStartSlow as e:
            # Still running (git can be slow): its own saves mirror the record. A stub "stopped"
            # now would end the box's copy of a lane that is about to run (final review Issue 5).
            log.warning("lanehost: start %s still running; its record follows: %s", item_id, e)
            e.future.add_done_callback(lambda done: self._late_start(item_id, done))
            return 1
        except Exception as e:  # noqa: BLE001 - LaneError and other persistent errors
            self._start_failed(item_id, e)
            return 1
        self._mirror_current(item_id)
        return 1

    def _start_failed(self, item_id: str, e: BaseException) -> None:
        if not isinstance(e, LaneError):
            log.warning("lanehost: start %s failed: %s", item_id, failtext(e))
        self.lanes.append(item_id, {"kind": "note", "text": f"lane start failed: {failtext(e)}"})
        self.store.ledger(item_id, note=f"lane start failed: {failtext(e)}")
        self._mirror_current(item_id, stopped=True)

    def _late_start(self, item_id: str, done) -> None:
        """A start that outlived its sync wait has finished (on the runner's loop thread): a failure
        is reported as an in-time one would be; a success already mirrored its record."""
        if done.cancelled():
            return
        error = done.exception()
        if error is None:
            return
        threading.Thread(target=self._report_late_failure, args=(item_id, error), daemon=True).start()

    def _report_late_failure(self, item_id: str, error: BaseException) -> None:
        """Off the runner loop: the report does HostStore IO."""
        try:
            self._start_failed(item_id, error)
        except Exception as e:  # noqa: BLE001 - a daemon thread must not raise
            log.warning("lanehost: late start failure of %s not reported: %s", item_id, failtext(e))

    def _deliver(self, item_id: str, entries: list) -> int:
        """1 when at least one delivery was applied now, else 0 (all applied before)."""
        fresh = 0
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ref = entry.get("id") or entry.get("t")   # an old ``queued`` entry is named by its t
            if not ref:
                log.warning("lanehost: delivery for %s without an id; skipped", item_id)
                continue
            if ref in self._acked:
                # Applied already. Its ack is either still queued, or was lost (refused, or
                # evicted by the queue cap): then send it again (a second ack is harmless).
                if not any(e.get("kind") == "delivered" and e.get("ref") == ref
                           for e in self.mirror.queued_entries(item_id)):
                    self.mirror.append(item_id, self._acked[ref])
                continue
            fresh = 1
            kind = entry.get("type") or ("reply" if "prompt_id" in entry else "send")
            ack = {"kind": "delivered", "ref": ref}
            try:
                if kind == "reply":
                    self.runner.reply(item_id, str(entry.get("prompt_id") or ""),
                                      answers=entry.get("answers"),
                                      decision=entry.get("decision"),
                                      text=str(entry.get("text") or ""))
                else:
                    self.runner.send(item_id, str(entry.get("text") or ""))
            except LaneError as e:
                ack["error"] = str(e)   # acknowledged, so the box does not hand it out again
            except Exception as e:  # noqa: BLE001 - same: a delivery is tried once
                log.warning("lanehost: delivery %s for %s failed: %s", ref, item_id, failtext(e))
                ack["error"] = failtext(e)
            self._acked[ref] = ack
            self.mirror.append(item_id, ack)
        return fresh

    def _stop(self, item_id: str) -> int:
        """1 when the stop was handled or set going, 0 when one is already running for the item.
        A live lane's stop (its wrap-up turn, WIP commit and push, Plan 5e) runs on its own
        thread so the poll loop keeps answering the box; the stopped record follows when done."""
        if self._stopping(item_id):
            return 0
        if item_id not in self.runner.live_ids():
            self._stop_now(item_id)
            return 1
        thread = threading.Thread(target=self._stop_now, args=(item_id,),
                                  name=f"lanehost-stop-{item_id}", daemon=True)
        self._stops[item_id] = thread
        thread.start()
        return 1

    def _stopping(self, item_id: str) -> bool:
        """True while a stop thread runs for the item; a finished one is dropped."""
        thread = self._stops.get(item_id)
        if thread is None:
            return False
        if thread.is_alive():
            return True
        self._stops.pop(item_id, None)
        return False

    def _stop_now(self, item_id: str) -> None:
        try:
            self.runner.stop(item_id, note="owner")
        except Exception as e:  # noqa: BLE001 - the box still hears where the lane stands
            log.warning("lanehost: stop %s failed: %s", item_id, failtext(e))
        self._mirror_current(item_id, stopped=True)
        self._home_push(f"lane {item_id} stopped")
        if self._stops.get(item_id) is threading.current_thread():
            self._stops.pop(item_id, None)   # finished: the item takes work again

    # -- the loop ---------------------------------------------------------
    def run(self, stop: threading.Event) -> int:
        failures = 0
        while not stop.is_set():
            try:
                self.poll_once()
            except (BoxError, BoxRefused) as e:
                lease = lease_refused(e)
                failures += 1
                if failures == 1:
                    log.warning("lanehost: box poll failed: %s", failtext(e))
                if not lease:   # H3 fix r1: serve answered; only the lease waits (the box is not away)
                    self.box_away = True
                    self._announce_prompts()
                self._home_timer()   # the memory sync does not need the box
                if stop.is_set():
                    break
                # Harden H3: a Dragon host refused the poll lease keeps polling every LEASE_RETRY_S (never the long
                # backoff), so it takes the lease as soon as the old holder has been silent LEASE_SILENCE_S.
                self.sleep(LEASE_RETRY_S if lease else RETRY_S if failures < BACKOFF_AFTER else BACKOFF_S)
                continue
            if failures:
                log.info("lanehost: box back after %d failed polls", failures)
            failures = 0
            self._daily_backup()
            self._home_timer()
            if self.stalled and not stop.is_set():
                self.sleep(RETRY_S)   # the box would hand the same work back at once
        return 0

    def _announce_prompts(self) -> None:
        """While the box is away, each prompt a lane here waits on is printed once."""
        try:
            lanes = self.lanes.list()
        except Exception as e:  # noqa: BLE001
            log.warning("lanehost: lanes unreadable: %s", failtext(e))
            return
        for lane in sorted(lanes, key=lambda lane: lane.item_id):
            if lane.host != self.ROLE or lane.pending is None or lane.pending.id in self._announced:
                continue
            self._announced.add(lane.pending.id)
            self.out(f"prompt waiting on the laptop console: {lane.item_id} {_prompt_subject(lane)}")

    def _daily_backup(self) -> None:
        today = self.today()
        if today == self._backup_day:
            return
        self._backup_day = today   # one try a day: a failed download waits for tomorrow
        try:
            path = self.client.fetch_backup(self.root / BACKUP_DIR)
        except (BoxError, BoxRefused, OSError) as e:
            log.warning("lanehost: box backup not fetched: %s", failtext(e))
            return
        if path is not None:
            log.info("lanehost: box backup saved to %s", path.as_posix())
