"""The lane lifecycle of the lane runner, composed into ``Runner`` as a mixin: start, the SDK client,
turns and their messages, the transcript seq, the rubric check.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from pathlib import Path

from dragonos import rubric as _rubric
from dragonos.config import lanes_root
from dragonos.gate.install import gate_env as install_gate_env, session_tmp
from dragonos.lanes import branch, worktree
from dragonos.lanes.context import item_prompt
from dragonos.lanes.errors import LAPTOP_NO_LANE, OFFLINE_MESSAGE, LaneError, LaneOffline
from dragonos.lanes.lanestate import LaneSession
from dragonos.lanes.errors import refuse_mail
from dragonos.lanes.modes import SDK_MODE, make_hook, money_config_words
from dragonos.lanes.records import LANE_MODES, ORCHESTRATOR_ID, Lane
from dragonos.lanes.sdkopts import item_lane_options
from dragonos.lanes.sessions import TurnGate, strip_git_runner_env
from dragonos.lanes.transcript import entries_from_message
from dragonos.orchestrator.playbook import ensure_playbook
from dragonos.store.projects import host_dir, path_key
from dragonos.store.store import ROW_ONLY_SOURCES, _now

log = logging.getLogger("dragonos.lanes")

DISCONNECT_TIMEOUT = 8  # seconds one client gets to disconnect
# v0.12.1: a lane that runs moves its item from these states to
# ``in-progress``; needs-owner keeps its card, a closed item is not reopened. A stop never moves it back (R4).
START_MOVES = frozenset({"open", "blocked"})
START_NOTE = "lane start"
# v0.12.0 D3 (R10): the retry turn after a "Done:" line with criteria still open (cfg.rubric_retries).
RUBRIC_RETRY_TEXT = ("DragonOS: you said Done:, but these rubric criteria are not met yet:\n{open}\n"
                     "For each one, finish the work or call grade_rubric with met and evidence (a commit "
                     "sha, file:line or a command output line); then say Done: again, or say what blocks it.")


def lane_mode_of(item) -> str:
    """The task's lane mode (G14): ``extra.lane_mode`` when it is ``ask`` or ``auto``, else ``ask``. Any
    other value (bypass included) reads ``ask``: nothing unattended runs in bypass."""
    extra = item.extra if item is not None and isinstance(item.extra, dict) else {}
    mode = extra.get("lane_mode")
    return mode if isinstance(mode, str) and mode in LANE_MODES else "ask"


class LifecycleMixin:
    """Start, SDK client, turns, transcript seq, rubric."""

    async def _lane_turn(self, session: LaneSession, kind: str, send) -> None:
        """One turn of a lane (``kind`` "owner" or "system", G14) through its TurnGate, in the lane's mode
        (the task's mode copied at start); ``send`` queries the client. A lane that points at a session
        (Task 11) never runs here: its owner turns are the session's own, in the session's mode
        (``SessionMixin``). A session without a gate sends as is."""
        gate = session.gate
        if gate is None:
            await send()
            return
        await gate.turn(kind, gate.session_mode, send)

    def _lane_held(self, session: LaneSession, kind: str) -> bool:
        gate = session.gate
        return gate is not None and gate.holds(kind, gate.session_mode)

    def _stamp(self, item_id: str, entry: dict) -> None:
        """D9 (``LaneStore.stamp``): give an entry of a lane this process runs its run and next
        seq. An entry that has a run or seq already (a host's mirrored one) is left as is, and so
        is every entry of a lane with no counter here (a remote lane: box-minted deliveries, desk
        notes; a lane of a run from before this process started)."""
        if "run" in entry or "seq" in entry:
            return
        with self._seq_lock:
            counter = self._seqs.get(item_id)
            if counter is None:
                return
            counter[1] += 1
            entry["run"], entry["seq"] = counter[0], counter[1]

    def _refuse_shared_checkout(self, item_id: str, cwd: str) -> None:
        """One checkout, one branch: two item lanes of a project never share a working tree."""
        key = path_key(cwd)
        for other in list(self._sessions):
            if other in (item_id, ORCHESTRATOR_ID):
                continue
            lane = self.lanes.get(other)
            if lane is not None and lane.cwd and path_key(lane.cwd) == key:
                raise LaneError(f"another lane ({other}) is live in this checkout; stop it first")

    async def _wait_ready(self, item_id: str, session: LaneSession) -> None:
        ok = await asyncio.shield(session.ready)
        if not ok or self._sessions.get(item_id) is not session:
            raise LaneError("lane stopped while starting")

    async def _settled(self, item_id: str) -> LaneSession | None:
        """The item's live session once any stop in flight for it has finished (None then)."""
        while True:
            session = self._sessions.get(item_id)
            if session is None or session.stopping is None:
                return session
            await asyncio.shield(session.stopping)

    async def _start(self, item_id: str, *, first_prompt: str | None = None) -> Lane:
        """Start or resume a lane; a fresh start sends first_prompt (default: the item's).
        A remote host's item gets a ``requested`` record instead (the host starts it). One start
        per item at a time: a second start while one is in flight gets that start's lane."""
        existing = await self._settled(item_id)
        if existing is not None:
            await self._wait_ready(item_id, existing)
            return self.lanes.get(item_id)
        starting = self._starting.get(item_id)
        if starting is not None:
            return await asyncio.shield(starting)
        future = asyncio.get_running_loop().create_future()
        self._starting[item_id] = future
        try:
            lane = await self._start_once(item_id, first_prompt)
        except asyncio.CancelledError:
            self._gate_drop_unowned("lane", item_id)   # no gate listener outlives a failed start
            future.cancel()
            raise
        except BaseException as e:
            self._gate_drop_unowned("lane", item_id)
            future.set_exception(e)
            future.exception()   # retrieved: a start nobody else waited on logs nothing
            raise
        else:
            future.set_result(lane)
            return lane
        finally:
            if self._starting.get(item_id) is future:
                self._starting.pop(item_id, None)

    async def _start_once(self, item_id: str, first_prompt: str | None) -> Lane:
        orch = item_id == ORCHESTRATOR_ID   # item-less: its cwd is <store>/orchestrator
        item = project = None
        if not orch:
            pointed = self._session_lane(item_id)
            if pointed is not None:   # Task 11: its process is the session's (no worktree, no item prompt)
                raise LaneError(f"this task runs in session {pointed.session}: open its thread")
            refuse_mail(self.store, item_id)   # Hubs build Phase 7b: before the remote branch too
            role = self.remote_role(item_id)
            if role is not None:
                return self._request(item_id, role)
            if self.is_offline(item_id):
                raise LaneOffline(OFFLINE_MESSAGE)
            try:
                item = self.store.get(item_id)
            except KeyError:
                raise LaneError(f"item not found: {item_id}") from None
            if item.source in ROW_ONLY_SOURCES:   # a laptop question is answered, never worked
                raise LaneError(LAPTOP_NO_LANE)
        lane = self.lanes.get(item_id)
        if orch:
            resume = lane is not None and bool(lane.session_id) \
                and lane.host == self.cfg.host_role
            cwd = lane.cwd if resume else ensure_playbook(self.store, self.cfg.surface).parent.as_posix()
        else:
            if not item.project:
                raise LaneError("item has no project")
            try:
                project = self.store.get_project(item.project)
            except KeyError:
                raise LaneError(f"project not found: {item.project}") from None
            directory = host_dir(project, self.cfg.host_role)
            if directory is None:
                raise LaneError(f"project has no path on {self.cfg.host_role}")
            cwd = directory.as_posix()
        if not Path(cwd).is_dir():
            raise LaneError(f"project directory not found: {cwd}")
        self._check_budget(item_id, project)
        note, git, origin, project_dir, created, wt = "", False, False, "", False, ""
        if not orch:
            project_dir = cwd
            try:
                path = worktree.lane_path(lanes_root(self.cfg), project.slug, item_id)
            except ValueError as e:
                raise LaneError(str(e)) from None
            # Off the loop, before any budget is spent: a refused start leaves no record.
            try:
                state = await asyncio.to_thread(worktree.ensure, project_dir, path, item_id,
                                                run=self.git_run)
            except branch.BranchError as e:
                raise LaneError(str(e)) from None
            note, git, origin, created = state.note, state.git, state.origin, state.created
            if git:
                # The lane's own worktree (the project checkout is never switched); a project that
                # is a subfolder of its repo runs in that subfolder of the worktree.
                wt, cwd = state.path, state.cwd or state.path
            try:
                existing = await self._settled(item_id)   # a lane that came live during the git work
                if existing is not None:
                    await self._wait_ready(item_id, existing)
                    return self.lanes.get(item_id)
                self._check_budget(item_id, project)   # again: other lanes may have started meanwhile
                self._refuse_shared_checkout(item_id, cwd)   # non-git folders: one lane each
            except LaneError:
                if created:
                    await self._drop_fresh_worktree(item_id, project_dir, wt, cwd)
                raise
            lane = self.lanes.get(item_id)   # re-read: the record may have changed during the git work
            # R5: only this host's own record resumes; another host's record gets a fresh session.
            own = lane is not None and bool(lane.session_id) and lane.host == self.cfg.host_role \
                and not self._handed_back(item, lane)
            # R4: a Claude session belongs to its cwd; a record from the shared checkout starts fresh.
            resume = own and path_key(lane.cwd or "") == path_key(cwd)
            if own and not resume:
                note = "; ".join(n for n in (note, "lane record from before per-lane worktrees: "
                                                   "fresh session") if n)

        self.lanes.count_start(self.cfg.host_role)
        mode = "ask" if orch else lane_mode_of(item)   # G14: the task's mode, copied at every start
        now = _now()
        run = uuid.uuid4().hex[:12]   # D9: every start is a new run, its entries seq 1, 2, ...
        if resume:
            options = {"item_id": item_id, "cwd": cwd, "resume": lane.session_id,
                       "cli_path": self.cfg.claude_cli}
            lane.state, lane.started, lane.last_activity = "running", now, now
            lane.run = run
            if not orch:
                lane.mode = mode
        else:
            lane = Lane(item_id=item_id, host=self.cfg.host_role, cwd=cwd,
                        session_id=str(uuid.uuid4()), state="running", started=now,
                        last_activity=now, orch=lane.orch if lane is not None else None,
                        run=run, mode=mode)
            options = {"item_id": item_id, "cwd": cwd, "session_id": lane.session_id,
                       "cli_path": self.cfg.claude_cli}
        with self._seq_lock:
            self._seqs[item_id] = [run, 0]
        session: LaneSession | None = None

        async def set_mode(m: str) -> None:
            await session.client.set_permission_mode(SDK_MODE[m])

        # Every turn of the lane goes through its gate in the lane's mode (G14); the orchestrator's is
        # "ask" (its options keep their own permission_mode).
        gate = TurnGate(set_mode, mode, same_mode=True)
        gate_env: dict[str, str] = {}
        if orch:
            options.update(self._orch_options())
        else:
            roots = [str(session_tmp(self.cfg, item_id))]   # the lane's own temp dir, not the host's shared one
            if wt and path_key(wt) != path_key(cwd):
                roots.append(wt)   # a project in a subfolder of its repo: the whole worktree is the lane's
            # v0.13.2 Tasks 6-7: the lane's git/gh gate listener, before the options; its env goes into them.
            gate_env = self._gate_open("lane", item_id, folder=cwd, roots=roots)
            strip_git_runner_env()   # V-11: the SDK merges options.env over os.environ; none of the six may reach a lane
            lane_env = install_gate_env(self.cfg, item_id, gate_env, gate_on=getattr(self, "gated", False))
            hook = make_hook(lambda: gate.mode, folder=cwd, roots=roots,
                             money_config_words=money_config_words(self.cfg),
                             gated=getattr(self, "gated", False))
            options.update(item_lane_options(self.cfg.browser_mcp,
                                             lane_server=self._lane_server(item_id, cwd),
                                             mode=mode, hook=hook,
                                             read_server=self._read_server(item_id, session=False),
                                             env=lane_env))
        if not resume and first_prompt is None:
            first_prompt = (self._orch_begin_tick() if orch else
                            item_prompt(item, project, browser=bool(self.cfg.browser_mcp),
                                        host=self.cfg.host_role, git=git, origin=origin,
                                        cwd=cwd))
        self._save_lane(lane)
        if note:
            self.lanes.append(item_id, {"kind": "note", "text": note})
        loop = asyncio.get_running_loop()
        session = LaneSession(client=self.client_factory(options, self._can_use_tool(item_id)),
                              ready=loop.create_future(), last_mono=self.clock(), git=git,
                              origin=origin, worktree=wt if git else "",
                              lane_cwd=cwd if git else "",
                              project_dir=project_dir if git else "",
                              rubric=_rubric.of_item(item) if item is not None else [],
                              project=project, gate=gate)
        if gate_env:
            session.gate_kind, session.gate_rid, session.gate_env = "lane", item_id, gate_env
        self._sessions[item_id] = session   # reserved before the first await: counts as live
        try:
            opened = await self._open(item_id, session, resume,
                                      None if resume else first_prompt)
        except LaneError:
            if created:   # a worktree made for a lane that never ran: clean, nothing to lose (R16)
                await self._drop_fresh_worktree(item_id, project_dir, wt, cwd)
            raise
        finally:
            if not session.ready.done():
                session.ready.set_result(False)
        if not orch:
            self._mark_in_progress(item_id)   # R3: the lane runs (a raise above skipped this)
        return opened

    def _mark_in_progress(self, item_id: str, via: str = "") -> None:
        """Move a started lane's item to ``in-progress`` (v0.12.1, R2/R3): only from ``open`` or
        ``blocked``, by ``dragonos`` with the note ``lane start<via>``, expecting the state just read.
        No-op for the orchestrator, a store without ``transition`` (the laptop's HostStore: the box
        moves the item when the mirrored record arrives) or a missing item. Never raises: a lane that
        runs is not failed by its item's state."""
        if item_id == ORCHESTRATOR_ID:
            return
        transition = getattr(self.store, "transition", None)
        if transition is None:
            return
        try:
            state = self.store.get(item_id).state
            if state not in START_MOVES:
                return
            transition(item_id, "in-progress", by="dragonos", note=START_NOTE + via,
                       expect_state=state)
        except Exception as e:  # noqa: BLE001 - a missing item or a Conflict leaves the item as it is
            log.warning("lanes: %s: item not moved to in-progress: %s", item_id, e)

    async def _drop_fresh_worktree(self, item_id: str, project_dir: str, path: str,
                                   cwd: str = "") -> None:
        """Remove the worktree a failed start just made (best effort: a failure is a note).
        ``cwd`` is the lane's cwd inside it (where the settings copy sits)."""
        try:
            err = await asyncio.to_thread(worktree.remove, project_dir, Path(path),
                                          run=self.git_run, cwd=cwd)
        except Exception as e:  # noqa: BLE001 - best effort: the start's own error is raised
            err = str(e)
        if err is not None:
            self._stop_note(item_id, f"worktree kept: {err}")

    def _grade(self, item_id: str, results: list) -> str:
        """grade_rubric (v0.12.0 D3): apply the lane's grades to its own item's rubric only; ValueError
        (the tool's refusal) on an unknown id or ``met`` without evidence. One write, one ledger line."""
        session = self._sessions.get(item_id)
        current = session.rubric if session is not None and session.rubric \
            else _rubric.of_item(self.store.get(item_id))
        graded = _rubric.grade(current, results)
        self.store.set_extra(item_id, {"rubric": graded}, by="dragonos")
        if session is not None:
            session.rubric = graded
        left = _rubric.open_ids(graded)
        return f"rubric saved; open: {', '.join(left)}" if left else "rubric saved; every criterion met"

    async def _open(self, item_id: str, session: LaneSession, resume: bool,
                    prompt: str | None) -> Lane:
        try:
            await session.client.connect()
        except Exception as e:
            if self._sessions.get(item_id) is session:
                self._sessions.pop(item_id, None)
            await self._disconnect(session)
            self._mark_stopped(item_id, f"lane error: {e}")
            if not resume:
                self._forget_session(item_id)
            raise LaneError(f"lane failed to start: {e}") from e
        if self._sessions.get(item_id) is not session:
            # stop() ran while connecting: it already marked the lane stopped.
            await self._disconnect(session)
            if not resume:
                self._forget_session(item_id)
            raise LaneError("lane stopped while starting")
        session.consumer = asyncio.get_running_loop().create_task(self._consume(item_id, session))
        if resume:
            lane = self.lanes.get(item_id)
            lane.state = "idle"
            self._save_lane(lane)
            self._ledger(item_id, "lane resumed")
            session.ready.set_result(True)
            return lane
        self.lanes.append(item_id, {"kind": "owner", "role": "context", "text": prompt})
        self._ledger(item_id, "lane started")
        try:   # a system turn (the playbook first prompt, a handoff start, a reply's start)
            await self._lane_turn(session, "system", lambda: session.client.query(prompt))
        except Exception as e:
            await self._end_session(item_id, session, f"lane error: {e}")
            self._forget_session(item_id)
            raise LaneError(f"lane failed to start: {e}") from e
        session.ready.set_result(True)
        return self.lanes.get(item_id)

    def _forget_session(self, item_id: str) -> None:
        # A fresh start that never reached the CLI must not be resumed later.
        lane = self.lanes.get(item_id)
        if lane is not None and lane.session_id is not None:
            lane.session_id = None
            self._save_lane(lane)

    async def _send(self, item_id: str, text: str) -> dict:
        session = await self._settled(item_id)
        if session is None:
            await self._start(item_id)
            session = self._sessions.get(item_id)
            if session is None:
                raise LaneError("lane stopped while starting")
        else:
            await self._wait_ready(item_id, session)
        entry = {"kind": "owner", "text": text}
        self.lanes.append(item_id, entry)   # stamped in place by this process's own counter

        async def send() -> None:
            lane = self.lanes.get(item_id)
            lane.state, lane.last_activity = "running", _now()
            self._save_lane(lane)
            session.last_mono = self.clock()
            await session.client.query(text)

        if self._lane_held(session, "owner"):
            # A turn of another mode is in flight (Task 11): sent after its result, in the background.
            self._spawn(self._held_turn(item_id, session, "owner", send))
            return entry
        try:
            await self._lane_turn(session, "owner", send)
        except Exception as e:
            await self._end_session(item_id, session, f"lane error: {e}")
            raise LaneError(f"lane send failed: {e}") from e
        return entry

    async def _held_turn(self, item_id: str, session: LaneSession, kind: str, send) -> None:
        """A held lane turn, sent once the gate lets it (a background task: an error ends the lane)."""
        try:
            await self._lane_turn(session, kind, send)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a background task: end the lane, do not raise
            await self._end_session(item_id, session, f"lane error: {e}")

    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _note(self, item_id: str, session: LaneSession, text: str) -> None:
        """Send an owner note to a live lane as a user message (like _send, never starts one)."""
        if self._sessions.get(item_id) is not session or session.stopping is not None:
            return

        async def send() -> None:
            lane = self.lanes.get(item_id)
            if lane is not None:
                lane.state, lane.last_activity = "running", _now()
                self._save_lane(lane)
            session.last_mono = self.clock()
            await session.client.query(text)

        try:
            self.lanes.append(item_id, {"kind": "owner", "text": text})
            await self._lane_turn(session, "owner", send)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a background task: end the lane, do not raise
            await self._end_session(item_id, session, f"lane error: {e}")

    def _on_message(self, item_id: str, session: LaneSession, message: object) -> None:
        lane = self.lanes.get(item_id)
        if lane is None:
            return
        orch = item_id == ORCHESTRATOR_ID
        finished = None
        for entry in entries_from_message(message):
            stored = self.lanes.append(item_id, entry)
            if orch and entry["kind"] == "system" and entry.get("subtype") == "init":
                self._orch_init_seen = True   # the session is alive (see _orch_stream_failed)
            if entry["kind"] == "system" and entry.get("session_id") \
                    and entry["session_id"] != lane.session_id:
                lane.session_id = entry["session_id"]
            elif entry["kind"] == "result":
                lane.state = "idle"
                session.turn_done.set()
                if session.gate is not None:
                    session.gate.on_result()   # first: a rubric retry spawned below finds the gate free
                # D6: ``cost_usd`` is the session's running total; a result adds its increase.
                added = None
                if stored is not None:
                    try:
                        added = self._usage_increase(item_id, entry)
                    except Exception as e:  # noqa: BLE001 - usage never stops the message flow
                        log.warning("lanes: %s: usage increase not read: %s", item_id, e)
                if not orch:
                    if stored is not None and self._count_usage(item_id, session, added):
                        session.turn_text = []   # D6: stopping; no rubric retry turn
                    else:
                        self._rubric_check(item_id, session)
                lane.turns += int(entry.get("num_turns") or 0)
                lane.cost_usd += added or 0.0
                if orch and self._orch_tick_open:
                    finished = entry
            elif not orch and entry["kind"] == "text":
                session.turn_text.append(str(entry.get("text") or ""))
            elif orch and entry["kind"] == "text":
                for line in str(entry.get("text") or "").splitlines():
                    if line.strip().startswith("Tick:"):
                        self._orch_tick_line = line.strip()
        lane.last_activity = _now()
        session.last_mono = self.clock()
        notes = self._orch_finish(lane, finished) if finished is not None else []
        # notes first: a reader that sees the saved tick count also finds the tick's ledger note
        for by, note in notes:
            self._ledger_free(note, by=by)
        self._save_lane(lane)
        if finished is not None:
            self._orch_fallback_brief()

    def _rubric_check(self, item_id: str, session: LaneSession) -> None:
        """R10: a turn that said "Done:" with rubric criteria open gets one retry turn, at most
        ``cfg.rubric_retries`` per run; never during a stop."""
        texts, session.turn_text = session.turn_text, []
        if session.stopping is not None or session.usage_stop \
                or self._sessions.get(item_id) is not session:
            return
        if not any(line.strip().startswith("Done:") for t in texts for line in t.splitlines()):
            return
        left = _rubric.open_ids(session.rubric)
        if not left or session.rubric_retries >= self.cfg.rubric_retries:
            return
        session.rubric_retries += 1
        lines = "\n".join(f"- {c['id']}: {c['text']}" for c in session.rubric if c["id"] in left)
        self._spawn(self._rubric_retry(item_id, session, RUBRIC_RETRY_TEXT.format(open=lines)))

    async def _rubric_retry(self, item_id: str, session: LaneSession, text: str) -> None:
        """Send the retry turn as a context message (like the wrap-up); never starts a lane."""
        if self._sessions.get(item_id) is not session or session.stopping is not None \
                or session.usage_stop:
            return

        async def send() -> None:
            if self._sessions.get(item_id) is not session or session.stopping is not None \
                    or session.usage_stop:
                return   # a stop came while the gate held it: no turn
            self.lanes.append(item_id, {"kind": "owner", "role": "context", "text": text})
            lane = self.lanes.get(item_id)
            if lane is not None:
                lane.state, lane.last_activity = "running", _now()
                self._save_lane(lane)
            session.last_mono = self.clock()
            await session.client.query(text)

        try:   # a system turn, in the lane's mode (G14)
            await self._lane_turn(session, "system", send)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - a background task: end the lane, do not raise
            await self._end_session(item_id, session, f"lane error: {e}")

    async def _consume(self, item_id: str, session: LaneSession, kind: str = "lane") -> None:
        """Read the client's messages until the stream ends. ``kind`` ``"session"`` (v0.13.0, R3) hands
        each message and the stream's end to SessionMixin; ``"lane"`` is the item lane path."""
        lane_kind = kind == "lane"
        on_message = self._on_message if lane_kind else self._on_session_message
        note = "lane ended" if lane_kind else "session ended"
        error: Exception | None = None
        try:
            async for message in session.client.receive_messages():
                on_message(item_id, session, message)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            note, error = f"{'lane' if lane_kind else 'session'} error: {e}", e
        session.turn_done.set()   # no more turns: a stop waiting on its wrap-up goes on
        if not lane_kind:
            await self._session_stream_ended(item_id, session, note)
            return
        if item_id == ORCHESTRATOR_ID and self._sessions.get(item_id) is session:
            # Mid-tick (it acts only while a tick is open): a stream that raised, or ended
            # before the tick's result, is a failed tick, like a failed start.
            try:
                self._orch_stream_failed(error if error is not None
                                         else RuntimeError("stream ended before the result"))
            except Exception as count_error:  # noqa: BLE001 - the cleanup below must run
                log.warning("orchestrator: could not count a stream error: %s", count_error)
        # Ended without stop(): the client went away under us. A prompt must not wait on a
        # dead session; lane.pending stays so a reply resumes the lane. A stopping session is
        # left to its stop, which ends it.
        if self._sessions.get(item_id) is session and session.stopping is None:
            lane = self.lanes.get(item_id)
            if item_id != ORCHESTRATOR_ID and session.git and lane is not None and lane.cwd:
                # Its git half still runs (final review Issue 2), as a stop would: registered and
                # ``stopping`` until done, so a start, send or stop meanwhile waits for it.
                session.stopping = asyncio.get_running_loop().create_future()
                self._spawn(self._ended(item_id, session, note))
                return
            self._sessions.pop(item_id, None)
            self._cancel_pending(session)
            await self._disconnect(session)
            self._mark_stopped(item_id, note)

    async def _disconnect(self, session: LaneSession) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(session.client.disconnect(), DISCONNECT_TIMEOUT)
        self._gate_close(session)   # v0.13.2 Task 6: the gate listener ends with the client

    async def _close(self, session: LaneSession) -> None:
        """Disconnect the client and wait for its consumer to finish (cancel it if it will not). Turns
        its gate still holds are dropped."""
        if session.gate is not None:
            session.gate.cancel_waiters()
        self._cancel_pending(session)
        await self._disconnect(session)
        consumer = session.consumer
        if consumer is not None and consumer is not asyncio.current_task() and not consumer.done():
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                await asyncio.wait_for(consumer, 2)
