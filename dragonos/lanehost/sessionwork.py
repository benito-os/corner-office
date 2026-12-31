"""Session work on a remote host (v0.13.0: the box session host and, Task 13, the laptop lane host).

Serve queues a ``delivery`` in a remote session's transcript; the host's work poll (``sessions=1``) hands it out
as ``{"sid", "action", "entry"[, "nonce"]}`` (``lanes.sessions.WORK_ACTIONS``). ``SessionWorkMixin`` applies each
one to the host's runner (``SessionMixin``) once per process and acknowledges it with a ``delivered`` entry in
the session's transcript here; the record mirror (``hoststore.MirroredSessionStore``) carries the record, the
entries and the acks to serve, where an ack retires the work.
The runner's thread frames go to serve's watchers through ``FrameSender`` (``POST /api/sessions/<sid>/stream``).

Hooks a host overrides: ``_session_folder`` (where a start's folder is), ``_local_folder`` (a folder of serve's
record), ``_admit`` (capacity before a process starts) and ``_admit_start`` (before a start).
"""
from __future__ import annotations

import logging
import queue
import re
import threading
from pathlib import Path

from dragonos.lanehost.client import BoxError, BoxRefused
from dragonos.lanes.dragon import DRAGON_ELSEWHERE, NOT_DRAGON
from dragonos.lanes.errors import LaneError, failtext
from dragonos.lanehost import ownercmd
from dragonos.lanes.records import OWNER_COMMAND, SESSION_MODES, Session, session_from_dict
from dragonos.lanes.sessions import GUARD_NOTE
from dragonos.store.store import _now

log = logging.getLogger("dragonos.lanehost")

FRAME_BATCH = 50          # frames per POST (serve's MAX_STREAM_FRAMES)
FRAME_IDLE_S = 0.5        # the sender's wait for more frames before it posts what it has
BYPASS_ROLE = "box"       # bypass is box only (spec G7)
WITHDRAWN_NOTE = "card withdrawn: denied by serve"   # a ``withdraw`` delivery's line (not a deny-ledger note)
CLOSING_LINE = "session closing: waiting for its record turn"   # Task 16: work held while a close runs
NEW_FOLDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")   # a new folder's name (serve checks it too)
# Hook v3 H-R1 (Task 17): the owner-command card runs on the laptop lane host only .
OWNER_COMMAND_ROLE = "laptop"
OWNER_COMMAND_LAPTOP_ONLY = "owner commands run on the laptop only"
NOT_OWNER_COMMAND = "serve holds no such owner command"
OWNER_RESTART_LINE = "the lane host restarted while the command ran: its end is unknown"


class Wait(Exception):
    """The work cannot run yet (capacity): not applied, not acknowledged; serve hands it out again."""


class FrameSender:
    """Thread frames from the runner's loop (``put``, never blocks) to serve, in batches per sid, on a daemon
    thread. Consecutive ``delta`` frames of a batch merge into one. Frames are live-only: a batch serve does not
    take is dropped (a page replays from the transcript)."""

    def __init__(self, client):
        self.client = client
        self._q: queue.Queue = queue.Queue()
        self._idle = threading.Event()
        self._idle.set()
        self._thread = threading.Thread(target=self._run, name="dragonos-frames", daemon=True)
        self._thread.start()

    def put(self, sid: str, frame: dict) -> None:
        self._idle.clear()
        self._q.put((sid, dict(frame)))

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until every frame put so far was posted (or dropped); True when it was."""
        return self._idle.wait(timeout)

    def _run(self) -> None:
        while True:
            try:
                first = self._q.get(timeout=FRAME_IDLE_S)
            except queue.Empty:
                self._idle.set()
                continue
            batch = [first]
            while len(batch) < FRAME_BATCH * 4:
                try:
                    batch.append(self._q.get_nowait())
                except queue.Empty:
                    break
            self._post(batch)
            if self._q.empty():
                self._idle.set()

    def _post(self, batch: list[tuple[str, dict]]) -> None:
        by_sid: dict[str, list[dict]] = {}
        for sid, frame in batch:
            frames = by_sid.setdefault(sid, [])
            if frame.get("type") == "delta" and frames and frames[-1].get("type") == "delta":
                frames[-1] = {**frames[-1], "text": frames[-1].get("text", "") + frame.get("text", "")}
            else:
                frames.append(frame)
        for sid, frames in by_sid.items():
            for i in range(0, len(frames), FRAME_BATCH):
                try:
                    self.client.stream(sid, frames[i:i + FRAME_BATCH])
                except Exception as e:  # noqa: BLE001 - live frames only: the transcript has the rest
                    log.info("lanehost: %d frame(s) of %s not sent: %s", len(frames[i:i + FRAME_BATCH]), sid,
                             failtext(e))


class SessionWorkMixin:
    """Needs the LaneHost's ``ROLE``, ``DRAGON``, ``client``, ``runner``, ``mirror``, ``_acked``, ``_nonces``,
    ``_dragon_sids`` and ``out``."""

    def _session_work_setup(self) -> None:
        self._session_waits: dict[str, str] = {}   # sid -> the wait line written for it (once)
        self._delivered_refs: dict[str, set] = {}  # sid -> refs acked in its transcript (``_delivered_here``)
        self.frames = FrameSender(self.client)
        self.runner.on_thread = self._on_frame

    def _on_frame(self, sid: str, frame: dict) -> None:
        """The runner's frame (loop thread): to serve's watchers."""
        self.frames.put(sid, frame)

    # -- one work item -----------------------------------------------------
    def _session_work(self, w: dict) -> int:
        """1 when the delivery was applied now (or ended for good), 0 when applied before or it waits."""
        sid, action, entry = w.get("sid"), w.get("action"), w.get("entry")
        if not isinstance(sid, str) or not sid or not isinstance(entry, dict):
            log.warning("lanehost: session work without a sid or entry: %r", w)
            return 0
        ref = entry.get("id") or entry.get("t")
        if not ref:
            log.warning("lanehost: session delivery for %s without an id; skipped", sid)
            return 0
        if ref in self._acked:
            return 0   # applied by this process; its ack travels with the record mirror
        if ref in self._delivered_here(sid):
            self._acked[ref] = {"kind": "delivered", "ref": ref}   # acked before a restart: never twice
            return 0
        nonce = w.get("nonce")
        if isinstance(nonce, str) and nonce:   # F-3: serve hands a Dragon nonce out on one poll only
            self._nonces[ref] = nonce
        elif ref in self._nonces:
            w = {**w, "nonce": self._nonces[ref]}
        if self._session_closing(sid):   # its close (the record turn) still runs: held, handed out again
            self._wait_line(sid, CLOSING_LINE)
            return 0
        handler = getattr(self, f"_work_{str(action).removeprefix('session_')}", None) \
            if isinstance(action, str) and action.startswith("session_") else None
        ack = {"kind": "delivered", "ref": ref}
        try:
            if handler is None:
                raise LaneError(f"unknown session work: {action}")
            if self.DRAGON:
                self._dragon_only(sid)   # H3: the Dragon host runs Dragon's sid alone
            handler(sid, entry, w)
        except Wait as e:
            self._wait_line(sid, str(e))
            return 0
        except LaneError as e:
            ack["error"] = str(e)
        except Exception as e:  # noqa: BLE001 - a delivery is tried once
            log.warning("lanehost: %s %s failed: %s", action, sid, failtext(e))
            ack["error"] = failtext(e)
        if "error" in ack:
            ack["send_id"] = ref   # hook v3: the page removes the bubble of this send, not the last one
        self._session_waits.pop(sid, None)
        self._nonces.pop(ref, None)
        self._acked[ref] = ack
        self._session_ack(sid, ack)
        return 1

    def _delivered_here(self, sid: str) -> set:
        """The refs acked in ``sid``'s transcript here (read once per sid per process; later acks are in
        ``_acked``): a restart never applies a delivery twice."""
        refs = self._delivered_refs.get(sid)
        if refs is None:
            refs = set()
            if self.runner.session_records.get(sid) is not None:
                refs = {e.get("ref") for e in self.runner.session_records.transcript(sid, limit=1 << 30)
                        if e.get("kind") == "delivered" and e.get("ref")}
            self._delivered_refs[sid] = refs
        return refs

    def _session_ack(self, sid: str, ack: dict) -> None:
        if self.runner.session_records.get(sid) is None:
            # Work for a session this host never had (a close after a cancelled start): the ack still goes to
            # serve, or serve would hand the same work out on every poll (Task 13).
            log.info("lanehost: %s ack for an unknown session %s: %s", self.ROLE, sid, ack)
            self.mirror.session_append(sid, dict(ack))
            return
        self.runner.session_records.append(sid, ack)

    def _wait_line(self, sid: str, line: str) -> None:
        """The row's line while a delivery waits (``box busy: ...``), written once per wait."""
        if self._session_waits.get(sid) == line:
            return
        self._session_waits[sid] = line
        if self.runner.session_records.get(sid) is not None:
            self.runner.session_records.append(sid, {"kind": "note", "text": line})

    # -- Dragon or not (harden H3: from serve's record, never this host's own) ---------------------------------
    def _dragon_only(self, sid: str) -> None:
        """The Dragon host (``DRAGON``): ``sid`` must be the session serve's record says is Dragon (read once per
        process; ``_dragon_sids``), else LaneError ``NOT_DRAGON``. Serve away: ``Wait`` (the work comes back)."""
        if sid in self._dragon_sids:
            return
        try:
            data = self.client.session(sid, limit=1)
        except BoxRefused as e:
            raise LaneError(f"{NOT_DRAGON}: serve said {e.status}") from None
        except BoxError as e:
            raise Wait(f"waiting for serve: {e}") from None
        raw = data.get("session") if isinstance(data, dict) else None
        if not (isinstance(raw, dict) and raw.get("pinned") is True and raw.get("host") == self.ROLE):
            raise LaneError(NOT_DRAGON)
        self._dragon_sids.add(sid)

    def _serve_says_dragon(self, theirs: Session) -> None:
        """An adopted record (serve's): Dragon's runs only on the Dragon host, any other only on a plain host."""
        if theirs.pinned and not self.DRAGON:
            raise LaneError(DRAGON_ELSEWHERE)
        if self.DRAGON and not theirs.pinned:
            raise LaneError(NOT_DRAGON)

    # -- records -------------------------------------------------------------
    def _save_new(self, rec: Session) -> None:
        """A record this host had not (no process for it yet): saved, and its state told to the watchers (not to
        ``_on_frame``: a host's own view of live sessions follows the runner's frames only)."""
        self.runner.session_records.save(rec)
        self.frames.put(rec.sid, {"type": "state", "state": rec.state})

    def _local(self, sid: str) -> Session:
        """This host's record of ``sid``; one it lacks (a start cancelled by a Close, then Reopen; a restart's
        lost files) is adopted from serve's record (``GET /api/sessions/<sid>``). One closed here that serve has
        reopened since (serve's Reopen sends the host no work) opens again here (Task 13)."""
        rec = self.runner.session_records.get(sid)
        if rec is not None and rec.state != "closed":
            return rec
        data = self.client.session(sid, limit=1)
        raw = data.get("session") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            raise LaneError(f"session {sid}: serve sent no record")
        theirs = session_from_dict(raw)
        if theirs.host != self.ROLE:
            raise LaneError(f"session {sid} is not on {self.ROLE}")
        self._serve_says_dragon(theirs)
        if theirs.state == "closed":
            raise LaneError("session closed; reopen it first")
        self._check_mode(theirs.mode)
        if rec is not None:   # closed here, open on serve: reopened there
            rec.state, rec.closed, rec.mode = ("parked" if rec.claude_session_id else "idle"), "", theirs.mode
            self._save_new(rec)
            return rec
        folder = self._local_folder(theirs.folder)
        if not Path(folder).is_dir():
            raise LaneError(f"folder not found: {theirs.folder}")
        theirs.folder = folder
        theirs.state = "parked" if theirs.claude_session_id else "idle"
        theirs.run = ""
        self._save_new(theirs)
        return theirs

    def _check_mode(self, mode) -> None:
        if mode not in SESSION_MODES:
            raise LaneError(f"unknown mode: {mode}")
        if mode == "bypass" and self.ROLE != BYPASS_ROLE:
            raise LaneError("bypass is box only")

    def _live(self, sid: str) -> bool:
        return sid in self.runner._owner_sessions   # read only (a dict lookup from the poll thread)

    def _admit_live(self, sid: str) -> None:
        if not self._live(sid):
            self._admit(sid)

    # -- hooks ---------------------------------------------------------------
    def _session_folder(self, sid: str, entry: dict) -> str:
        folder = entry.get("folder")
        if not isinstance(folder, str) or not folder or entry.get("new_folder"):
            raise LaneError("new folders are made by the session host")
        if not Path(folder).is_dir():
            raise LaneError(f"folder not found: {folder}")
        return folder

    def _local_folder(self, folder: str) -> str:
        return folder

    def _admit(self, sid: str) -> None:
        """Before a process starts for ``sid``: raise ``Wait`` to hold the work, LaneError to refuse it."""

    def _admit_start(self, sid: str) -> None:
        """Before a start's folder is made."""

    def _session_closing(self, sid: str) -> bool:
        """Task 16: a close of ``sid`` still runs here (its record turn); its other work waits."""
        return False

    # -- the actions (``lanes.sessions.WORK_ACTIONS``) -----------------------
    def _work_start(self, sid: str, entry: dict, w: dict) -> None:
        rec = self.runner.session_records.get(sid)
        if rec is not None and rec.state != "starting":
            return   # started (or ended) before; a ``starting`` one a crash cut off starts again
        mode = entry.get("mode")
        now = _now()
        # ``starting`` until the folder is there (a clone takes a while; its notes need the record). A refused
        # start (a forged bypass off the box, Task 13) closes it with the error line, so serve's row ends too.
        self._save_new(Session(sid=sid, name=str(entry.get("name") or sid), host=self.ROLE,
                               folder=str(entry.get("folder") or ""),
                               mode=mode if isinstance(mode, str) else "", state="starting",
                               created=now, last_activity=now))
        try:
            self._check_mode(mode)
            self._admit_start(sid)
            folder = self._session_folder(sid, entry)
        except Exception as e:  # noqa: BLE001 - any end (a refusal, a Wait out of parks, an OSError) ends it
            line = str(e) if isinstance(e, Wait) else failtext(e)   # a Wait's text is the owner's line
            self._session_start_failed(sid, line)
            raise LaneError(line) from None
        rec = self.runner.session_records.get(sid)
        rec.folder, rec.state, rec.last_activity = folder, "idle", _now()
        self._save_new(rec)

    def _session_start_failed(self, sid: str, error: str) -> None:
        """A start that ends with an error: the record closed here with the error line (serve's row reads it)."""
        rec = self.runner.session_records.get(sid)
        rec.state, rec.closed, rec.last_activity = "closed", _now(), _now()
        self._save_new(rec)
        self.runner.session_records.append(sid, {"kind": "note", "text": f"session start failed: {error}"})

    def _serve_fields(self, sid: str, entry: dict) -> str | None:
        """H2 (S-2): serve's ``mode`` and ``folder`` riding with a send or reply delivery, checked here
        (``_check_mode``; the folder through ``_local_folder``, inside this host's roots) before the turn. The folder
        goes into the local record now; the mode is returned for the runner to apply (a live client switches with
        it). LaneError refuses the delivery (its ack carries the reason). None: the delivery carries no mode."""
        mode = entry.get("mode")
        try:
            if "mode" in entry:
                self._check_mode(mode)
            local = self._local_folder(entry.get("folder")) if self._folder_given(entry) else None
        except LaneError as e:
            if self.runner.session_records.get(sid) is not None:
                self.runner.session_records.append(sid, {"kind": "note", "text": f"{GUARD_NOTE}: {e}"})
            raise
        if local is not None:
            rec = self.runner.session_records.get(sid)
            if rec is not None and rec.folder != local:
                rec.folder = local
                self.runner.session_records.save(rec)
        return mode if "mode" in entry else None

    @staticmethod
    def _folder_given(entry: dict) -> bool:
        if "folder" not in entry:
            return False
        folder = entry.get("folder")
        if not isinstance(folder, str) or not folder.strip():
            raise LaneError("folder is required")
        return True

    def _work_deliver(self, sid: str, entry: dict, w: dict) -> None:
        self._local(sid)
        mode = self._serve_fields(sid, entry)
        self._admit_live(sid)
        nonce = w.get("nonce") if isinstance(w.get("nonce"), str) else None
        self.runner.session_send(sid, str(entry.get("text") or ""), device=str(entry.get("device") or ""),
                                 mode=mode, nonce=nonce)

    def _work_reply(self, sid: str, entry: dict, w: dict) -> None:
        rec = self._local(sid)
        mode = self._serve_fields(sid, entry)
        self._admit_live(sid)
        if mode is not None and mode != rec.mode:
            self.runner.session_set_mode(sid, mode)   # before the answer: a parked one resumes in serve's mode
        self.runner.session_reply(sid, str(entry.get("prompt_id") or ""), answers=entry.get("answers"),
                                  decision=entry.get("decision"), text=str(entry.get("text") or ""))

    def _work_stop(self, sid: str, entry: dict, w: dict) -> None:
        if self.runner.session_records.get(sid) is not None:
            self.runner.session_interrupt(sid)

    def _work_park(self, sid: str, entry: dict, w: dict) -> None:
        if self.runner.session_records.get(sid) is not None:
            self.runner.session_park(sid)

    def _work_close(self, sid: str, entry: dict, w: dict) -> None:
        # Serve decided (a free session's Close, or its task's item closed): closed here as well.
        # Task 16: serve holds the proposals, so its delivery says whether the record turn is due.
        if self.runner.session_records.get(sid) is not None:
            self.runner.session_close(sid, task_ended=True, record_turn=entry.get("record_turn") is True)

    def _work_withdraw(self, sid: str, entry: dict, w: dict) -> None:
        """Serve's sweep denied this session's card (G13): cleared here too, never by starting a process. A live
        tool call waiting on it gets the deny."""
        prompt_id = str(entry.get("prompt_id") or "")
        runner = self.runner

        async def withdraw() -> None:   # on the runner's loop, as its own card writes
            rec = runner.session_records.get(sid)
            if rec is None or rec.pending is None or rec.pending.id != prompt_id:
                return
            live = runner._owner_sessions.get(sid)
            future = getattr(live, "pending_future", None)
            runner._clear_pending(sid, prompt_id, WITHDRAWN_NOTE, kind="session")
            if future is not None and not future.done():
                future.set_result((None, "deny", WITHDRAWN_NOTE))

        runner._call(withdraw())

    def _work_mode(self, sid: str, entry: dict, w: dict) -> None:
        mode = entry.get("mode")
        self._check_mode(mode)
        self._local(sid)
        self.runner.session_set_mode(sid, mode)

    # -- the owner-command card (hook v3 H-R1, Task 17) -------------------------
    OWNER_TIMEOUT_S = ownercmd.TIMEOUT_S

    def _work_owner_command(self, sid: str, entry: dict, w: dict) -> None:
        """The owner's confirmed command (``ownercmd``): laptop only. Serve's record is read first (its kind, its
        card with this very command and folder, not closed: a Close before the run means it never runs); the
        folder must realpath under ``laptop_root`` (``_local_folder``). The record goes up ``working`` with the
        card ``running``, the command runs on a thread of its own (the poll goes on), and ``_owner_end`` closes
        it. Run once: a record here already means it ran (or runs)."""
        if self.ROLE != OWNER_COMMAND_ROLE or self.DRAGON:
            raise LaneError(OWNER_COMMAND_LAPTOP_ONLY)
        command, card_id, folder = entry.get("command"), entry.get("card_id"), entry.get("folder")
        if not (isinstance(command, str) and command.strip() and isinstance(card_id, str) and card_id
                and isinstance(folder, str) and folder):
            raise LaneError("owner command: no command, folder or card")
        if self.runner.session_records.get(sid) is not None:
            return
        card = self._serve_owner_card(sid, card_id, command, folder)
        now = _now()
        rec = Session(sid=sid, name=str(card.get("title") or "owner command"), host=self.ROLE, folder=folder,
                      mode="ask", state="working", kind=OWNER_COMMAND, created=now, last_activity=now,
                      end_cards=[{**card, "state": "running", "started": now}])
        try:
            local = self._local_folder(folder)
            if not Path(local).is_dir():
                raise LaneError(f"folder not found: {folder}")
        except LaneError as e:
            self._save_new(rec)
            self._owner_end(sid, f"not run: {e}", None, "")
            raise
        self._save_new(rec)
        thread = threading.Thread(target=self._owner_run, args=(sid, command, local),
                                  name=f"dragonos-owner-{sid}", daemon=True)
        self._owner_runs()[sid] = thread
        thread.start()

    def _owner_runs(self) -> dict:
        runs = getattr(self, "_owner_threads", None)
        if runs is None:
            runs = self._owner_threads = {}
        return runs

    def _serve_owner_card(self, sid: str, card_id: str, command: str, folder: str) -> dict:
        """Serve's owner-command card ``card_id`` of ``sid`` when it holds this command and folder and the record
        is open; LaneError otherwise; ``Wait`` while serve is away."""
        try:
            data = self.client.session(sid, limit=1)
        except BoxRefused as e:
            raise LaneError(f"{NOT_OWNER_COMMAND}: serve said {e.status}") from None
        except BoxError as e:
            raise Wait(f"waiting for serve: {e}") from None
        raw = data.get("session") if isinstance(data, dict) else None
        if not (isinstance(raw, dict) and raw.get("kind") == OWNER_COMMAND and raw.get("host") == self.ROLE
                and raw.get("state") != "closed"):
            raise LaneError(NOT_OWNER_COMMAND)
        card = next((c for c in raw.get("end_cards") or [] if isinstance(c, dict) and c.get("id") == card_id
                     and c.get("kind") == OWNER_COMMAND), None)
        if card is None or card.get("command") != command or card.get("folder") != folder:
            raise LaneError(NOT_OWNER_COMMAND)
        return card

    def _owner_env(self) -> dict:
        """The lane host's own environment, the gate's shim directory off ``PATH`` (V-8: no hook, no gate)."""
        from dragonos.gate.install import shim_dir
        try:
            shims = shim_dir(self.cfg)
        except Exception:  # noqa: BLE001 - no shim directory to take off
            shims = None
        return ownercmd.owner_env(shim_dir=shims)

    def _owner_run(self, sid: str, command: str, folder: str) -> None:
        timeout = self.OWNER_TIMEOUT_S
        try:
            result = ownercmd.run_owner_command(command, folder, timeout_s=timeout, env=self._owner_env())
            line, code, tail = ownercmd.end_line(result, timeout), result.code, result.tail
        except Exception as e:  # noqa: BLE001 - the card ends either way; its line says why
            line, code, tail = f"not run: {ownercmd.clean(failtext(e))}", None, ""
        try:
            self._owner_end(sid, line, code, tail)
        except Exception as e:  # noqa: BLE001 - a thread must not raise
            log.warning("lanehost: owner command %s not closed: %s", sid, failtext(e))
        finally:
            runs = self._owner_runs()
            if runs.get(sid) is threading.current_thread():
                runs.pop(sid, None)

    def _owner_end(self, sid: str, line: str, code: int | None, tail: str) -> None:
        """The card's thread (``tail``, then ``line``) and its close with ``code``; the record closes, and the
        ``done`` frame rings as a session's turn does."""
        records = self.runner.session_records
        if tail:
            records.append(sid, {"kind": "text", "text": tail})
        records.append(sid, {"kind": "note", "text": line})
        rec = records.get(sid)
        now = _now()
        rec.end_cards = [{**c, "state": "closed", "code": code, "line": line, "ended": now}
                         if isinstance(c, dict) and c.get("kind") == OWNER_COMMAND else c for c in rec.end_cards]
        rec.state, rec.closed, rec.last_activity = "closed", now, now
        self._save_new(rec)
        self.frames.put(sid, {"type": "text", "text": line})   # fix r1: the done push reads the exit line
        self.frames.put(sid, {"type": "done"})

    def _end_owner_orphans(self) -> None:
        """Host start: an owner command left running by the last process has no process now: its card closes
        with ``OWNER_RESTART_LINE`` (never run again)."""
        records = getattr(self.runner, "session_records", None)
        for rec in records.list() if records is not None else []:
            try:
                if rec.host == self.ROLE and rec.kind == OWNER_COMMAND and rec.state != "closed":
                    self._owner_end(rec.sid, OWNER_RESTART_LINE, None, "")
            except Exception as e:  # noqa: BLE001 - one record must not stop the start
                log.warning("lanehost: owner command %s not closed on start: %s", rec.sid, failtext(e))
