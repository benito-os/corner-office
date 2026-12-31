"""The stop path of the lane runner, composed into ``Runner`` as a mixin: the wrap-up turn's note,
WIP commit and push, the handoff to another host, and the sweep of leftover worktrees.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from pathlib import Path

from dragonos.config import lanes_root
from dragonos.lanes import branch, session_end, worktree
from dragonos.lanes.errors import (
    IDLE_DENY_NOTE,
    LAPTOP_NO_LANE,
    MAIL_NO_LANE,
    LIVE_LANE_STATES,
    USAGE_DENY_NOTE,
    LaneError,
)
from dragonos.lanes.lanestate import LaneSession, _age_s, _is_ready, _parse_utc
from dragonos.lanes.records import ORCHESTRATOR_ID, Lane
from dragonos.lanes.sessions import NO_WORKTREE_NOTE
from dragonos.maillinks import is_mail_source
from dragonos.store.items import Item
from dragonos.store.projects import host_dir
from dragonos.store.store import ROW_ONLY_SOURCES, _now

log = logging.getLogger("dragonos.lanes")

HANDOFF_STALE_S = 3600   # a handoff waiting this long for a remote host's "stopped" is dropped
WRAPUP_TEXT = ("DragonOS is stopping this lane. In this one turn: commit any uncommitted work on "
               "branch dragon/<id> (a WIP commit is fine), then call handoff_note with what is "
               "done, the next step and open questions. Do not start new work.")
NO_NOTE_NEXT = "(the lane left no note; read the branch log)"
# v0.12.0 D3 (R10): asked when the wrap-up turn runs with rubric criteria open.
WRAPUP_GRADE = " Also call grade_rubric for the open rubric criteria ({open}) with evidence."


def wrapup_text(item_id: str, open_ids: list[str]) -> str:
    """WRAPUP_TEXT for this item, asking to grade when rubric criteria are open."""
    text = WRAPUP_TEXT.replace("<id>", item_id)
    return text + WRAPUP_GRADE.format(open=", ".join(open_ids)) if open_ids else text


NOTE_SKEW_S = 30   # seconds a handoff note must be newer to count as newer (clock skew, R6)
SHUTDOWN_UNPUSHED = "shutdown before push"


class StopMixin:
    """Stop, push, handoff and worktree sweep; runs on the runner's loop."""

    def _sweep_worktrees(self) -> list[str]:
        """v0.12.1 G2 (R6, R7): remove the lane worktrees a killed lane host or serve left behind;
        the removed paths (POSIX). Only ``<lanes_root>/<slug>/<item-id>`` folders whose ``.git`` is a
        file (a git worktree) are looked at, so lane record folders sharing the root are never
        touched. Never commits or pushes: a folder with work in it is kept (note + ``unpushed``)
        for the next start, whose stop runs the full stop path. One folder's failure is logged and
        the sweep goes on."""
        root = lanes_root(self.cfg)
        removed: list[str] = []
        try:
            slugs = sorted(d for d in root.iterdir() if d.is_dir()) if root.is_dir() else []
        except OSError as e:
            log.warning("lanes: sweep: cannot list %s: %s", root.as_posix(), e)
            return removed
        for slug_dir in slugs:
            try:
                folders = sorted(slug_dir.iterdir())
            except OSError as e:
                log.warning("lanes: sweep: cannot list %s: %s", slug_dir.as_posix(), e)
                continue
            for folder in folders:
                try:
                    if not (folder / ".git").is_file():
                        continue
                    try:
                        path = worktree.lane_path(root, slug_dir.name, folder.name)
                    except ValueError:
                        continue
                    if self._sweep_one(slug_dir.name, folder.name, path):
                        removed.append(path.as_posix())
                except Exception as e:  # noqa: BLE001 - one folder never stops the start
                    log.warning("lanes: sweep: %s: %s", folder.as_posix(), e)
        return removed

    def _sweep_one(self, slug: str, item_id: str, path: Path) -> bool:
        """True when the leftover worktree at ``path`` was removed."""
        lane = self.lanes.get(item_id)
        if item_id in self._sessions or (lane is not None and lane.state in LIVE_LANE_STATES):
            return False
        try:
            self.store.get(item_id)
            project = self.store.get_project(slug)
        except KeyError as e:
            log.info("lanes: sweep: %s left in place (%s not in the store)", path.as_posix(), e)
            return False
        directory = host_dir(project, self.cfg.host_role)
        if directory is None or not directory.is_dir():
            log.info("lanes: sweep: %s left in place (project %s has no directory on %s)",
                     path.as_posix(), slug, self.cfg.host_role)
            return False
        project_dir = directory.as_posix()
        cwd = str(path)
        origin = "origin" in branch._ok(self.git_run, cwd, "remote").stdout.split()
        reason = worktree.leftover(path, item_id, origin=origin, run=self.git_run)
        if reason is None:
            # The lane ran in the project's folder below the repo top: the settings copy sits there.
            prefix = branch._git(self.git_run, project_dir, "rev-parse", "--show-prefix")
            rel = prefix.stdout.strip().strip("/") if prefix.returncode == 0 else ""
            lane_cwd = path / rel if rel and (path / rel).is_dir() else path
            reason = worktree.remove(project_dir, path, run=self.git_run, cwd=lane_cwd)
            if reason is None:
                log.info("lanes: sweep: removed %s", path.as_posix())
                self._ledger(item_id, f"worktree swept: {path.as_posix()}")
                return True
        self._stop_note(item_id, f"worktree kept: {reason}")
        self._set_unpushed(item_id, f"worktree kept: {reason}")
        return False

    def _handed_back(self, item: Item, lane: Lane) -> bool:
        """The item's handoff note says the work moved on elsewhere since this session, so the
        start is fresh (the item prompt carries the note) instead of a resume that would never see
        it (final review Issue 3): another host's note written after this record's start, or this
        host's note written after its last activity. Either by more than NOTE_SKEW_S (two hosts'
        clocks, one-second stamps). An unparseable stamp: another host's note is fresh, this
        host's resumes."""
        note = item.extra.get("handoff") if isinstance(item.extra, dict) else None
        if not isinstance(note, dict):
            return False
        foreign = note.get("host_from") != self.cfg.host_role
        written = _parse_utc(note.get("written"))
        since = _parse_utc(lane.started if foreign else lane.last_activity)
        if written is None or since is None:
            return foreign
        return (written - since).total_seconds() > NOTE_SKEW_S

    async def _write_handoff(self, item_id: str, done: str, next: str, open: str,
                             cwd: str, *, session: LaneSession | None = None,
                             git: bool | None = None) -> dict:
        """Record the lane's handoff note: ``extra.handoff`` (on the laptop it travels to the box,
        R9), a ``handoff`` transcript entry, and ``note_written`` on the live session. The one
        git call runs off the loop; the writes stay on it. The stop path passes its own
        ``session`` and ``git``; the lane's tool call uses the live session."""
        if session is None:
            session = self._sessions.get(item_id)
        if git is None:
            git = session.git if session is not None else True
        head = await asyncio.to_thread(branch.head, cwd, run=self.git_run) if git else ""
        note = {"branch": branch.branch_name(item_id) if git and head else "", "head": head,
                "host_from": self.cfg.host_role, "written": _now(),
                "done": done, "next": next, "open": open}
        self.store.set_extra(item_id, {"handoff": note}, by="dragonos")
        self.lanes.append(item_id, {"kind": "handoff", **note})
        if session is not None:
            session.note_written, session.note = True, note
        return note

    async def _handoff(self, item_id: str, *, to: str | None, unpin: bool) -> dict:
        try:
            item = self.store.get(item_id)
        except KeyError:
            raise LaneError(f"item not found: {item_id}") from None
        extra = item.extra if isinstance(item.extra, dict) else {}
        if unpin:   # back to placement: no stop, no start (a waiting move is dropped with the pin)
            fields = {"host_pin": None}
            if "handoff_request" in extra:
                fields["handoff_request"] = None
            self.store.set_extra(item_id, fields, by="dragonos")
            self._ledger(item_id, "handoff: unpinned")
            return self._handoff_result(item_id)
        if not isinstance(to, str) or not to:
            raise LaneError("handoff needs a host to move to, or unpin")
        if is_mail_source(item.source):   # Hubs build Phase 7b: a mail item is row-only too, but never a laptop's
            raise LaneError(MAIL_NO_LANE)
        if item.source in ROW_ONLY_SOURCES:
            raise LaneError(LAPTOP_NO_LANE)
        if not item.project:
            raise LaneError("item has no project")
        try:
            project = self.store.get_project(item.project)
        except KeyError:
            raise LaneError(f"project not found: {item.project}") from None
        roles = self.cfg.lane_hosts + self.cfg.remote_lane_hosts
        if to not in roles or host_dir(project, to) is None:
            raise LaneError(f"{to} has no directory for {project.slug}")
        lane = self._live_lane(item_id)
        if lane is not None:
            if lane.host == to:
                raise LaneError(f"lane already runs on {to}")
            if lane.host != self.cfg.host_role and lane.host not in self.cfg.remote_lane_hosts:
                raise LaneError(f"lane runs on {lane.host}, which this host cannot stop")
            lane = await self._stop(item_id, "handoff")
            if lane is not None and lane.state == "stop_requested":
                # The remote host stops it itself; the tick starts it on ``to`` once it has.
                old = extra.get("handoff_request")
                request = {**(old if isinstance(old, dict) else {}), "to": to}
                request.setdefault("at", _now())
                if request != old:
                    self.store.set_extra(item_id, {"handoff_request": request}, by="dragonos")
                self._ledger(item_id, f"handoff to {to}: waiting for {lane.host} to stop")
                return self._handoff_result(item_id)
        self.store.set_extra(item_id, {"host_pin": to, "handoff_request": None}, by="dragonos")
        self._ledger(item_id, f"handoff to {to}")
        await self._start(item_id)   # placement now says ``to``; a remote role gets ``requested``
        return self._handoff_result(item_id)

    def _handoff_result(self, item_id: str) -> dict:
        extra = self.store.get(item_id).extra
        placed = self.placement(item_id)
        return {"item_id": item_id,
                "pin": extra.get("host_pin") if isinstance(extra, dict) else None,
                "placed": placed.role if placed is not None else None,
                "lane_state": self._lane_state(item_id)}

    async def _handoff_requests(self) -> None:
        """Finish every ``extra.handoff_request`` (a CLI request on the box, or a move waiting for a
        remote host's ``stopped``): one store pass per tick. A lane host's HostStore lists no items:
        only the box finishes requests (the laptop moves items through the desk)."""
        with_extra = getattr(self.store, "items_with_extra", None)
        if with_extra is None:
            return
        try:
            items = with_extra("handoff_request")
        except Exception as e:  # noqa: BLE001 - the tick goes on
            log.warning("lanes: handoff requests unreadable: %s", e)
            return
        for item in items:
            extra = item.extra if isinstance(item.extra, dict) else {}
            if "handoff_request" not in extra:
                continue
            try:
                await self._handoff_request(item.id, extra["handoff_request"])
            except Exception as e:  # noqa: BLE001 - one item must not stop the tick
                log.warning("lanes: handoff request of %s: %s", item.id, e)

    async def _handoff_request(self, item_id: str, request) -> None:
        request = request if isinstance(request, dict) else {}
        to = request.get("to") if isinstance(request.get("to"), str) else None
        unpin = request.get("unpin") is True
        lane = self._live_lane(item_id)
        if not unpin and lane is not None and lane.state == "stop_requested" \
                and lane.host in self.cfg.remote_lane_hosts:
            at = request.get("at")
            age = _age_s(at) if isinstance(at, str) else None
            if age is not None and age <= HANDOFF_STALE_S:
                return   # the host has not written "stopped" yet
            self._drop_handoff_request(
                item_id, f"handoff to {to} dropped: {lane.host} did not stop within 1 h")
            return
        try:
            await self._handoff(item_id, to=to, unpin=unpin)
        except Exception as e:  # noqa: BLE001 - a failed request is cleared, never retried
            self._drop_handoff_request(item_id, f"handoff failed: {e}")

    def _drop_handoff_request(self, item_id: str, text: str) -> None:
        try:
            self.store.set_extra(item_id, {"handoff_request": None}, by="dragonos")
        except Exception as e:  # noqa: BLE001
            log.warning("lanes: could not clear the handoff request of %s: %s", item_id, e)
        with contextlib.suppress(Exception):
            self.lanes.append(item_id, {"kind": "note", "text": text})

    async def _stop(self, item_id: str, note: str) -> Lane | None:
        pointed = self._session_lane(item_id) if item_id != ORCHESTRATOR_ID else None
        if item_id == ORCHESTRATOR_ID:
            self._orch_tick_open = False
        elif pointed is not None:
            return await self._stop_session_lane(pointed, note)
        elif item_id not in self._sessions and self.remote_role(item_id) is not None:
            return await self._stop_remote(item_id, note)
        session = self._sessions.get(item_id)
        if session is not None and session.stopping is not None:
            # Already stopping: cut its wrap-up wait short and let it finish; a shutdown also
            # turns it onto the shutdown branch (no further push, R8).
            if note == "shutdown":
                session.stop_shutdown = True
            session.turn_done.set()
            await asyncio.shield(session.stopping)
            return self.lanes.get(item_id)
        if session is not None and item_id != ORCHESTRATOR_ID and _is_ready(session):
            # The session stays registered (live, ``stopping``) until its record says stopped:
            # a start, send or second stop meanwhile waits for this one (``_settled``).
            session.stopping = asyncio.get_running_loop().create_future()
            try:
                await self._stop_path(item_id, session, note)
                if not session.stop_shutdown:
                    if note == "idle":
                        self._deny_on_idle(item_id)
                    elif session.usage_stop:   # an Allow would need a start the ceiling refuses
                        self._deny_on_idle(item_id, USAGE_DENY_NOTE, "usage stop")
                return self._mark_stop(item_id, session, note)
            finally:
                if self._sessions.get(item_id) is session:
                    self._sessions.pop(item_id, None)
                session.stopping.set_result(None)
        session = self._sessions.pop(item_id, None)
        if session is not None:
            await self._close(session)
        return self._mark_stop(item_id, session, note)

    def _session_lane(self, item_id: str) -> Lane | None:
        """The item's lane record when it points at a session (Make it a task, G9), else None."""
        try:
            lane = self.lanes.get(item_id)
        except (OSError, ValueError):
            return None
        return lane if lane is not None and lane.session else None

    async def _stop_session_lane(self, lane: Lane, note: str) -> Lane:
        """Spec G9: the stop of a lane that points at a session runs the lane stop rules minus git: the
        folder is the session's, never a lane worktree, so no wrap-up turn, WIP commit, push, ``unpushed`` or
        worktree removal; the stop card (the handoff note) and a lane note read ``NO_WORKTREE_NOTE``. The
        session parks (it keeps its own mode and folder); an idle stop denies its permission card as a lane's
        (D8). When the item is closed (answered, done or dropped) the session closes instead, with the item's
        state on its last row. A session another host runs gets the work as a delivery (its host acts)."""
        item_id, sid = lane.item_id, lane.session
        try:
            item_state = self.store.get(item_id).state
        except KeyError:
            item_state = ""
        closing = note == "item closed" or item_state in ("done", "dropped")
        try:
            rec = self.session_records.get(sid)
        except ValueError:
            rec = None
        if rec is not None and rec.state != "closed":
            if rec.host == self.cfg.host_role:
                if closing:
                    await self._session_close(sid, task_ended=True)
                else:
                    await self._session_park(sid, f"lane stop: {note}")
                    if note == "idle":
                        self._deny_session_card(item_id, sid, IDLE_DENY_NOTE, "idle stop")
            else:
                self._session_lane_remote(rec, closing)
            if closing:
                self._session_note_entry(sid, f"task {item_id}: {item_state or 'gone'}")
        self._stop_note(item_id, NO_WORKTREE_NOTE)
        if item_state:
            try:
                await self._write_handoff(item_id, "", NO_WORKTREE_NOTE, "", lane.cwd, git=False)
            except Exception as e:  # noqa: BLE001 - the lane still stops
                self._stop_note(item_id, f"handoff note not written: {e}")
        lane = self.lanes.get(item_id)
        if lane is not None and lane.state != "stopped":
            lane.state, lane.last_activity = "stopped", _now()
            self._save_lane(lane)
            self._ledger(item_id, f"lane stopped: {note}")
        return lane

    def _deny_session_card(self, item_id: str, sid: str, deny_note: str, why: str) -> bool:
        """A session-backed lane's waiting permission card ends as a deny (a question stays): cleared on the
        session's record with ``deny_note``, ledgered on the item. True when one was denied."""
        rec = self.session_records.get(sid)
        if rec is None or rec.pending is None or rec.pending.kind != "permission":
            return False
        self._clear_pending(sid, rec.pending.id, deny_note, kind="session")
        self._ledger(item_id, f"lane permission denied: {why}")
        return True

    def _session_lane_remote(self, rec, closing: bool) -> None:
        """A session-backed lane whose session runs on another host: its host gets ``close`` (the item
        closed; the record is closed here at once, as the desk's Close of a remote session) or ``park`` (the
        session parks there as a local lane stop parks it; Task 12: idle or mid-turn alike)."""
        work = {"kind": "delivery", "id": uuid.uuid4().hex, "type": "close" if closing else "park"}
        if closing:   # Task 16: serve holds the proposals, so it says whether the host sends the record turn
            work["record_turn"] = session_end.needs_record_turn(rec)
        self._session_append(rec.sid, work)
        if closing:
            if rec.pending is not None:
                rec.pending = None
                self._session_note_entry(rec.sid, "session closed: card withdrawn")
            rec.state, rec.closed = "closed", _now()
            self._save_session(rec)
            self._session_note_entry(rec.sid, "session closed")
        self.hosts.notify()

    def _mark_stop(self, item_id: str, session: LaneSession | None, note: str) -> Lane | None:
        lane = self.lanes.get(item_id)
        if lane is None or (session is None and lane.state == "stopped"):
            return lane
        # Stamped after the stop's own note, so only a later note (another host's work) beats
        # this record on the next start (``_handed_back``).
        lane.state, lane.last_activity = "stopped", _now()
        self._save_lane(lane)
        self._ledger(item_id, f"lane stopped: {note}")
        return lane

    async def _stop_path(self, item_id: str, session: LaneSession, note: str) -> None:
        """The stop's work in the lane's worktree, then the worktree goes once its work is safe
        (pushed, or committed locally without origin); the project checkout is never touched."""
        if await self._stop_work(item_id, session, note) and note != "shutdown":
            await self._release(item_id, session)

    async def _release(self, item_id: str, session: LaneSession) -> None:
        """Remove the lane's worktree (R15, R16); the branch stays. Nothing without a worktree or
        on shutdown. A worktree git will not remove (untracked files, a link inside) is kept, with a
        note and ``unpushed`` (``worktree kept: <reason>``); the next start reuses it. So is one
        whose HEAD left ``dragon/<id>`` (detached or another branch): the push sent only the
        branch's tip, and commits made off it would orphan. Untracked files left in it get
        DragonOS's own reason on the card; git's refusal goes to the transcript note only."""
        if not session.worktree or session.stop_shutdown:
            return
        want = branch.branch_name(item_id)
        safe = "branch pushed" if session.origin else "branch committed locally"

        def off_branch_then_remove(path: str) -> tuple[str, str] | None:
            on = branch.current(path, run=self.git_run)
            if on != want:
                why = f"HEAD is on {on}, not {want}"
                return why, why
            err = worktree.remove(session.project_dir, Path(path), run=self.git_run,
                                  cwd=session.lane_cwd)
            if err is None:
                return None
            if worktree.find_link(Path(path)) is None \
                    and branch.has_untracked(path, run=self.git_run):
                why = f"untracked files left in {path}; {safe}"
                return why, f"{why} (git: {err})"
            return err, err

        try:
            kept = await asyncio.to_thread(off_branch_then_remove, session.worktree)
        except Exception as e:  # noqa: BLE001 - git or the file system: the lane still stops
            kept = (str(e), str(e))
        if kept is not None:
            reason, detail = kept
            self._stop_note(item_id, f"worktree kept: {detail}")
            self._set_unpushed(item_id, f"worktree kept: {reason}")

    async def _stop_work(self, item_id: str, session: LaneSession, note: str) -> bool:
        """A live, ready item lane stops (Plan 5e R7/R8): one wrap-up turn when the tree is dirty
        or no note was written, close, WIP commit, push ``dragon/<id>``, complete the note. A
        ``shutdown`` sends no turn and pushes nothing; it flags ``unpushed`` when work is left. A
        non-git lane only gets its note; a checkout without origin is never pushed or flagged. Git
        runs off the loop; no step's failure stops the stop. True when the work is safe (``_push``
        said so and no shutdown joined): the worktree may go."""
        lane = self.lanes.get(item_id)
        cwd = lane.cwd if lane is not None else ""
        git = session.git and bool(cwd)
        # Between turns only: a lane waiting on an owner prompt is mid-turn (its state reads
        # "idle"), and a query sent then would wait out the whole WRAPUP_TIMEOUT_S.
        if git and note != "shutdown" and not session.stop_shutdown and lane.state == "idle" \
                and lane.pending is None and self._sessions.get(item_id) is session:
            try:
                dirty = await asyncio.to_thread(branch.is_dirty, cwd, run=self.git_run)
            except branch.BranchError as e:
                self._stop_note(item_id, f"git status failed: {e}")
                dirty = False
            if dirty or not session.note_written:
                await self._wrapup(item_id, session)
        await self._close(session)
        if note == "shutdown" or session.stop_shutdown:
            if git and session.origin:
                await self._flag_shutdown(item_id, cwd)
            return False
        pushed = False
        if git:
            pushed = await self._push(item_id, session, cwd, note)
            if session.stop_shutdown:   # a shutdown joined while the WIP commit ran
                return False
        try:
            await self._complete_note(item_id, session, cwd, git)
        except Exception as e:  # noqa: BLE001 - the lane still stops
            self._stop_note(item_id, f"handoff note not written: {e}")
        return pushed

    async def _complete_note(self, item_id: str, session: LaneSession, cwd: str,
                             git: bool) -> None:
        """This session's note with a fresh head; else the item's earlier note with a fresh head
        and time, stamped with this host (done/next/open/branch kept: R5, this host's session saw
        it); else the minimal note."""
        if session.note_written and session.note is not None:
            n = session.note
            await self._write_handoff(item_id, n["done"], n["next"], n["open"], cwd,
                                      session=session, git=git)
            return
        try:
            old = (self.store.get(item_id).extra or {}).get("handoff")
        except KeyError:
            old = None
        if not isinstance(old, dict):
            await self._write_handoff(item_id, "", NO_NOTE_NEXT, "", cwd, session=session,
                                      git=git)
            return
        head = await asyncio.to_thread(branch.head, cwd, run=self.git_run) if git else ""
        note = {**old, "head": head or str(old.get("head") or ""),
                "host_from": self.cfg.host_role, "written": _now()}
        self.store.set_extra(item_id, {"handoff": note}, by="dragonos")
        self.lanes.append(item_id, {"kind": "handoff", **note})

    async def _push(self, item_id: str, session: LaneSession, cwd: str, note: str) -> bool:
        """WIP-commit what is still tracked-dirty, push the lane's branch, and keep ``unpushed``
        true to the outcome. Without origin the work stays local: no push, no flag. A shutdown
        that joined during the WIP commit gets the shutdown check instead of the push. True when
        the work is safe: pushed, or (no origin) the WIP commit worked (R15)."""
        failed = None
        try:
            await asyncio.to_thread(branch.wip_commit, cwd, item_id, note, run=self.git_run)
        except branch.BranchError as e:
            failed = f"WIP commit failed: {e}"
            self._stop_note(item_id, failed)
        if not session.origin:
            return failed is None
        if session.stop_shutdown:
            await self._flag_shutdown(item_id, cwd)
            return False
        try:
            err = await asyncio.to_thread(branch.push, cwd, item_id, run=self.git_run)
        except branch.BranchError as e:
            err = str(e)
        if err is not None:
            self._stop_note(item_id, f"push failed: {err}")
            failed = err
        if failed is not None:
            self._set_unpushed(item_id, failed)
            return False
        try:
            had = "unpushed" in (self.store.get(item_id).extra or {})
        except Exception:  # noqa: BLE001 - unknown: clear it anyway
            had = True
        if had:
            self._set_unpushed(item_id, None)
        return True

    async def _flag_shutdown(self, item_id: str, cwd: str) -> None:
        def left(cwd: str) -> bool:
            return branch.is_dirty(cwd, run=self.git_run) or branch.ahead(cwd, run=self.git_run)
        try:
            pending = await asyncio.to_thread(left, cwd)
        except branch.BranchError as e:
            log.warning("lanes: %s shutdown git check failed: %s", item_id, e)
            return
        if pending:
            self._set_unpushed(item_id, SHUTDOWN_UNPUSHED)

    def _set_unpushed(self, item_id: str, reason: str | None) -> None:
        flag = None if reason is None else {"reason": reason, "at": _now(),
                                            "host": self.cfg.host_role}
        try:
            self.store.set_extra(item_id, {"unpushed": flag}, by="dragonos")
        except Exception as e:  # noqa: BLE001 - the transcript note still says it
            log.warning("lanes: could not set unpushed on %s: %s", item_id, e)

    def _stop_note(self, item_id: str, text: str) -> None:
        try:
            self.lanes.append(item_id, {"kind": "note", "text": text})
        except Exception as e:  # noqa: BLE001
            log.warning("lanes: %s: %s (note not written: %s)", item_id, text, e)

    async def _ended(self, item_id: str, session: LaneSession, note: str) -> None:
        """A git lane whose stream ended without a stop (the CLI exited, the stream raised): the
        stop's git half with no wrap-up turn, in the stop's order: WIP commit, push or flag
        ``unpushed`` (no origin: neither), the note (this session's, the earlier one, or the
        minimal one), then the worktree goes (``_release``). A shutdown that joins meanwhile pushes
        nothing and keeps the worktree.
        ``lane.pending`` stays, so a reply resumes the lane."""
        try:
            self._cancel_pending(session)
            await self._disconnect(session)
            await self._git_half(item_id, session, note)
        except Exception as e:  # noqa: BLE001 - a background task: the lane still stops
            log.warning("lanes: %s ended; its git half failed: %s", item_id, e)
        finally:
            self._ended_stopped(item_id, session, note)

    async def _git_half(self, item_id: str, session: LaneSession, note: str) -> None:
        """The stop's git half for a lane that ended without a stop (``_ended``, ``_end_session``),
        its client already closed: WIP commit, push or flag, the note, then ``_release``."""
        lane = self.lanes.get(item_id)
        cwd = lane.cwd if lane is not None else ""
        pushed = False
        if session.stop_shutdown:
            if session.origin:
                await self._flag_shutdown(item_id, cwd)
        else:
            word = "lane error" if note.startswith("lane error") else "lane ended"
            pushed = await self._push(item_id, session, cwd, word)
            if not session.stop_shutdown:
                try:
                    await self._complete_note(item_id, session, cwd, True)
                except Exception as e:  # noqa: BLE001 - the lane still stops
                    self._stop_note(item_id, f"handoff note not written: {e}")
        if pushed:
            await self._release(item_id, session)

    def _ended_stopped(self, item_id: str, session: LaneSession, note: str) -> None:
        """The end of ``_ended``/``_end_session``: unregister, mark stopped, release waiters."""
        if self._sessions.get(item_id) is session:
            self._sessions.pop(item_id, None)
        try:
            self._mark_stopped(item_id, note)
        finally:
            session.stopping.set_result(None)

    async def _end_session(self, item_id: str, session: LaneSession, note: str) -> None:
        """A lane whose query failed. A stop already in flight for it (``_stop``, or ``_ended``
        after the stream went away) finishes the job: wait for it, write nothing. A ready git
        item lane runs the stop's git half (as ``_ended``), registered and ``stopping`` until
        done; anything else just closes and is marked stopped."""
        if session.stopping is not None:
            await asyncio.shield(session.stopping)
            return
        if item_id != ORCHESTRATOR_ID and session.worktree and _is_ready(session) \
                and self._sessions.get(item_id) is session:
            session.stopping = asyncio.get_running_loop().create_future()
            try:
                await self._close(session)
                await self._git_half(item_id, session, note)
            except Exception as e:  # noqa: BLE001 - the lane still stops; the caller raises
                log.warning("lanes: %s query failed; its git half failed: %s", item_id, e)
            finally:
                self._ended_stopped(item_id, session, note)
            return
        if self._sessions.get(item_id) is session:
            self._sessions.pop(item_id, None)
        await self._close(session)
        self._mark_stopped(item_id, note)

    def _mark_stopped(self, item_id: str, note: str) -> None:
        if item_id == ORCHESTRATOR_ID:
            self._orch_tick_open = False
        self.lanes.append(item_id, {"kind": "note", "text": note})
        lane = self.lanes.get(item_id)
        if lane is not None and lane.state != "stopped":
            lane.state, lane.last_activity = "stopped", _now()
            self._save_lane(lane)
