"""The orchestrator half of the lane runner, composed into ``Runner`` as a mixin.

The orchestrator is lane ORCHESTRATOR_ID with no item: the store's one long-lived session.
The ticker starts or resumes it, then sends it a tick prompt every cfg.tick_minutes; it is
exempt from idle-stop and max_lanes, and limited by cfg.tick_ceiling ticks a local day. Its
run state lives in lane.orch. Everything here runs on the runner's loop, except tick_now,
notify_owner_action and orchestrator_view, which hand their work to it or only read.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import logging
import threading
import warnings
from dataclasses import asdict, fields

from dragonos.brief import write_brief
from dragonos.merge_cards import check_before_brief
from dragonos.cards import polish_card
from dragonos.store.backup import backup
from dragonos.lanes.records import ORCHESTRATOR_ID, Lane, _local_today
from dragonos.orchestrator.playbook import ensure_playbook, playbook_state, tick_prompt
from dragonos.store.store import _now

log = logging.getLogger("dragonos.lanes")

# The orchestrator session passes allowed_tools = its own store tools (``_orch_options``), so the SDK warns that
# can_use_tool will not be invoked for them. That is by design: they are in-process store tools that cannot start
# a lane, answer, merge or send, and they are its whole surface (borrow ledger R4). Silenced the documented way,
# scoped by message to ``mcp__dragonos__*`` names only: a project's ``Bash`` allow or a bypassPermissions mode
# still warns. Item lanes pass no allowed_tools, so they never shadow the gate.
STORE_TOOL_WARNING = r"can_use_tool will not be invoked for: mcp__dragonos__\w+(, mcp__dragonos__\w+)*\. "
try:
    from claude_agent_sdk import CanUseToolShadowedWarning
except ImportError:   # an older SDK has no such warning: nothing to filter
    pass
else:
    warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning, message=STORE_TOOL_WARNING)

FAILED_TICKS = 3   # consecutive failed ticks that pause the orchestrator


def _error_text(error: BaseException) -> str:
    """How a failed tick names its error in the ledger and the pause reason (str(e) may be "")."""
    return f"{type(error).__name__}: {error}"


class OrchestratorMixin:
    """Needs the Runner's store, cfg, lanes, clock, local_hour, loop, thread, _sessions,
    _closing, _call, _spawn, _start and _send; sets up its own state in _orch_setup()."""

    def _orch_setup(self) -> None:
        self._orch_changes = None          # Changes bound to the live session's MCP server
        self._orch_last_changes: dict | None = None   # asdict of the last finished tick's
        self._orch_last_mono: float | None = None     # clock() at the last tick start/finish
        self._orch_busy = False            # a tick is being started
        self._orch_tick_open = False       # the next result finishes a tick
        self._orch_tick_line = ""          # the last "Tick:" line of the open tick
        self._orch_stream_counted = False  # a stream error already counted the open tick
        self._orch_tick_resuming = False   # the open tick started by resuming a session
        self._orch_init_seen = False       # a system/init arrived since the open tick began
        self._orch_resumed = ""            # pause reason the next tick prompt mentions
        self._orch_run_skips = 0           # consecutive due checks skipped for a running turn
        self._orch_hung_noted: float | None = None    # clock() of the last "turn running" line
        self._orch_ceiling_noted = ""      # local day the tick ceiling was last ledgered
        self._orch_starts_noted = ""       # local day the daily-start ceiling was last ledgered
        self._orch_brief_tick = False      # the open tick's prompt said the brief is due

    def tick_now(self) -> dict:
        """Wake the orchestrator and schedule one tick on the loop; never runs it here."""
        if self.cfg.orchestrator:
            self.notify_owner_action("tick now")
            loop = self.loop
            if loop is not None and not loop.is_closed() and self.thread.is_alive():
                loop.call_soon_threadsafe(self._spawn_tick)
        return self.orchestrator_view()

    def notify_owner_action(self, note: str) -> None:
        """The owner acted (answer, start, send, reply, tick now): clear a pause."""
        from dragonos.lanes.runner import LaneError   # runner imports this module
        loop = self.loop
        if (loop is not None and not loop.is_closed() and self.thread.is_alive()
                and threading.current_thread() is not self.thread):
            with contextlib.suppress(LaneError):
                self._call(self._orch_wake_async(note))
                return
        self._orch_wake(note)   # on the loop already, or no loop to race with

    def _orch_lane_safe(self) -> Lane | None:
        """The orchestrator lane for read-only views; an unreadable lane.yml reads as none."""
        try:
            return self.lanes.get(ORCHESTRATOR_ID)
        except Exception as e:  # noqa: BLE001 - a torn file must not take /api/status down
            log.warning("orchestrator: lane unreadable: %s", e)
            return None

    def orchestrator_view(self) -> dict:
        lane = self._orch_lane_safe()
        orch = self._orch_state(lane)
        next_in = None
        if self.cfg.orchestrator and not orch["paused"]:
            last = self._orch_last_mono
            next_in = 0.0 if last is None else max(
                0.0, last + self.cfg.tick_minutes * 60 - self.clock())
        return {"enabled": self.cfg.orchestrator, "state": lane.state if lane else "off",
                "paused": orch["paused"], "last_tick": orch["last_tick"],
                "last_summary": orch["last_summary"], "next_tick_in": next_in,
                "ticks_today": orch["ticks_today"], "changes": self._orch_last_changes,
                "brief_hour": self.cfg.brief_hour, "tick_minutes": self.cfg.tick_minutes,
                "tick_ceiling": self.cfg.tick_ceiling}

    @staticmethod
    def _orch_state(lane: Lane | None) -> dict:
        """A normalised copy of lane.orch (ticks_today counts the local day only)."""
        orch = dict(lane.orch or {}) if lane is not None else {}
        today = _local_today()
        if orch.get("ticks_date") != today:
            orch["ticks_date"], orch["ticks_today"] = today, 0
        for key, default in (("last_tick", None), ("idle_ticks", 0), ("paused", ""),
                             ("last_summary", ""), ("failed_ticks", 0)):
            orch.setdefault(key, default)
        return orch

    def _orch_init(self) -> None:
        """Before the loop starts: write the playbook, carry the last tick time over a restart."""
        try:
            self._orch_wake_for_rough()
        except Exception as e:  # noqa: BLE001 - a bad item must not skip the carry-over below
            log.warning("orchestrator: rough-card wake skipped: %s", e)
        try:
            ensure_playbook(self.store, self.cfg.surface)
            lane = self.lanes.get(ORCHESTRATOR_ID)
            last = (lane.orch or {}).get("last_tick") if lane is not None else None
            if last:
                when = _dt.datetime.fromisoformat(str(last).removesuffix("Z")).replace(
                    tzinfo=_dt.timezone.utc)
                elapsed = (_dt.datetime.now(_dt.timezone.utc) - when).total_seconds()
                self._orch_last_mono = self.clock() - max(0.0, elapsed)
        except Exception as e:  # noqa: BLE001 - never block start_thread
            log.warning("orchestrator: init failed: %s", e)

    def _orch_wake_for_rough(self) -> None:
        """Once per process start (from _orch_init, never per slot): a paused orchestrator with rough
        cards waiting (what list_items(rough=true) offers) is woken so a tick can polish them. If the
        tick cannot fix a card the lane pauses again and stays paused until the next start."""
        lane = self._orch_lane_safe()
        if lane is None or not self._orch_state(lane)["paused"]:
            return
        names = {p.slug: p.name for p in self.store.list_projects()}
        now = _dt.datetime.now(_dt.timezone.utc)
        if any(polish_card(i, project_name=names.get(i.project or ""), now=now) is not None
               for i in self.store.list_items(state="needs-owner")):
            self._orch_wake("rough cards waiting")

    def _ledger_free(self, note: str, *, by: str = "dragonos") -> None:
        try:
            self.store.ledger_free(ORCHESTRATOR_ID, by=by, note=note)
        except Exception as e:  # noqa: BLE001 - like _ledger: a note, not an exception
            with contextlib.suppress(Exception):
                self.lanes.append(ORCHESTRATOR_ID,
                                  {"kind": "note", "text": f"ledger write failed: {e}"})

    def _brief_due(self) -> bool:
        if self.local_hour() < self.cfg.brief_hour:
            return False
        return not (self.store.root / "briefs" / f"{_local_today()}.md").exists()

    def _brief_override(self, orch: dict) -> bool:
        """A due brief wakes a paused orchestrator once a day."""
        return self._brief_due() and orch.get("brief_woken") != _local_today()

    async def _orch_wake_async(self, note: str) -> None:
        self._orch_wake(note)

    def _orch_wake(self, note: str) -> None:
        lane = self._orch_lane_safe()
        if lane is None:   # no lane, or unreadable: nothing to wake
            return
        orch = self._orch_state(lane)
        was = orch["paused"]
        if not was and not orch["idle_ticks"] and not orch["failed_ticks"]:
            return
        orch["paused"], orch["idle_ticks"], orch["failed_ticks"] = "", 0, 0
        lane.orch = orch
        self._save_lane(lane)
        if was:
            self._orch_resumed = was
            self._ledger_free(f"orchestrator woken: {note}")

    def _orch_options(self) -> dict:
        """Factory options for an orchestrator session: its MCP tools on a fresh Changes,
        and the confinement every orchestrator session runs under."""
        # Imported here: tools imports the desk, which imports this module.
        from dragonos.orchestrator.tools import (
            MCP_TOOL_NAMES,
            SERVER_NAME,
            Changes,
            make_mcp_server,
        )
        self._orch_changes = Changes()
        server = make_mcp_server(self.store, self.lanes, self.cfg, changes=self._orch_changes)
        return {
            "mcp_servers": {SERVER_NAME: server}, "allowed_tools": list(MCP_TOOL_NAMES),
            # Confinement: no built-in tools (the MCP tools above are the whole surface), the
            # store's own project settings only (no user plugins, hooks or MCP servers), no
            # claude.ai connectors, and no permission mode that skips can_use_tool (which
            # denies anything outside allowed_tools).
            "tools": [],
            "setting_sources": ["project"],
            "strict_mcp_config": True,
            "permission_mode": "default",
            "env": {"DRAGONOS_LANE": ORCHESTRATOR_ID, "ENABLE_CLAUDEAI_MCP_SERVERS": "false"},
        }

    def _orch_begin_tick(self) -> str:
        """Open a tick: zero the bound Changes in place, return the tick prompt."""
        changes = self._orch_changes
        if changes is not None:
            for f in fields(changes):
                setattr(changes, f.name, f.default)
        self._orch_tick_open, self._orch_tick_line = True, ""
        self._orch_stream_counted = False
        self._orch_last_mono = self.clock()
        self._orch_run_skips, self._orch_hung_noted = 0, None
        self._orch_brief_tick = self._brief_due()
        try:
            current = playbook_state(self.store, self.cfg.surface)[0] == "current"
        except Exception as e:  # noqa: BLE001 - a bad record must not stop a tick; Cards stays on
            log.warning("orchestrator: playbook state unreadable: %s", e)
            current = False
        return tick_prompt(_now(), brief_due=self._orch_brief_tick,
                           paused_reason=self._orch_resumed, current=current)

    def _orch_check(self) -> None:
        """Ticker pass: schedule a tick when one is due."""
        if not self.cfg.orchestrator or self._orch_busy or self._closing:
            return
        last = self._orch_last_mono
        if last is not None and self.clock() - last < self.cfg.tick_minutes * 60:
            return
        lane = self.lanes.get(ORCHESTRATOR_ID)
        if lane is not None and lane.state == "running":
            self._orch_note_running()   # mid-turn: the tick waits for the turn to end
            return
        self._orch_run_skips, self._orch_hung_noted = 0, None
        orch = self._orch_state(lane)
        if orch["paused"] and not self._brief_override(orch):
            return
        if orch["ticks_today"] >= self.cfg.tick_ceiling:
            if self._orch_ceiling_noted != orch["ticks_date"]:   # once a day, not every pass
                self._orch_ceiling_noted = orch["ticks_date"]
                self._ledger_free("tick skipped: tick ceiling")
            return
        self._spawn(self._run_tick())

    def _orch_note_running(self) -> None:
        """A due tick waits on a running turn: after 3 such passes say so, at most hourly."""
        self._orch_run_skips += 1
        now = self.clock()
        if self._orch_run_skips < 3 or (self._orch_hung_noted is not None
                                         and now - self._orch_hung_noted < 3600):
            return
        self._orch_hung_noted = now
        since = self._orch_last_mono if self._orch_last_mono is not None else now
        self._ledger_free(f"orchestrator turn running for {int((now - since) // 60)} min")

    def _spawn_tick(self) -> None:
        if not self._closing:
            self._spawn(self._run_tick(force=True))

    async def _run_tick(self, *, force: bool = False) -> None:
        """One tick: start (fresh) or send (live or resumable) the tick prompt. Never raises."""
        from dragonos.lanes.runner import LaneBudget   # runner imports this module
        if self._closing:
            return
        if self._orch_busy:
            if force:
                self._ledger_free("tick skipped: tick starting")
            return
        self._orch_busy = True
        try:
            self._orch_backup()
            lane = self.lanes.get(ORCHESTRATOR_ID)
            if lane is not None and lane.state == "running":
                self._ledger_free("tick skipped: turn running")
                return
            orch = self._orch_state(lane)
            if orch["ticks_today"] >= self.cfg.tick_ceiling:
                self._ledger_free("tick skipped: tick ceiling")
                return
            if orch["paused"]:
                brief = self._brief_override(orch)
                if not (force or brief):
                    return
                self._orch_resumed = orch["paused"]
                orch["paused"], orch["idle_ticks"], orch["failed_ticks"] = "", 0, 0
                if brief:
                    orch["brief_woken"] = _local_today()
                lane.orch = orch
                self._save_lane(lane)
                self._ledger_free(f"orchestrator woken: {'brief due' if brief else 'tick now'}")
            live = ORCHESTRATOR_ID in self._sessions
            resuming = not live and lane is not None and bool(lane.session_id)
            # A resume whose stream dies before any init is a dead session (_orch_stream_failed)
            self._orch_tick_resuming, self._orch_init_seen = resuming, False
            try:
                if live or resuming:
                    await self._send(ORCHESTRATOR_ID, self._orch_begin_tick())
                else:
                    await self._start(ORCHESTRATOR_ID, first_prompt=self._orch_begin_tick())
            except LaneBudget as e:
                self._orch_tick_open = False
                day = _local_today()
                if force or self._orch_starts_noted != day:   # once a day from the ticker
                    self._orch_starts_noted = day
                    self._ledger_free(f"tick skipped: {e}")
                self._orch_fallback_brief()
            except Exception as e:  # noqa: BLE001 - a LaneError or the client's own failure
                # A stream error during the start or send already counted this tick
                # (_orch_stream_failed); count it once. (_orch_tick_open is no guide here:
                # _mark_stopped clears it on every failed start.)
                counted = self._orch_stream_counted
                self._orch_tick_open = False
                if resuming:   # a session that will not resume: the next tick starts fresh
                    self._forget_session(ORCHESTRATOR_ID)
                if counted:
                    log.warning("orchestrator: tick start failed after a stream error: %s", e)
                else:
                    message = _error_text(e)
                    self._ledger_free(f"tick failed: {message}")
                    self._orch_failed(message)
                self._orch_fallback_brief()
        except Exception as e:  # noqa: BLE001 - a background task: ledger, do not raise
            self._orch_tick_open = False
            log.warning("orchestrator: tick failed: %s", e)
            message = _error_text(e)
            self._ledger_free(f"tick failed: {message}")
            self._orch_failed(message)
        finally:
            self._orch_busy = False

    def _orch_backup(self) -> None:
        """The daily store backup (storage design §4.6); idempotent per local day, and a
        failure never stops the tick."""
        try:
            backup(self.store, self.cfg.backup_keep)
        except Exception as e:  # noqa: BLE001
            log.warning("orchestrator: store backup failed: %s", e)

    @staticmethod
    def _orch_count_failure(orch: dict, error: str) -> list[tuple[str, str]]:
        """One more failed tick in orch (mutated); FAILED_TICKS in a row pause it."""
        orch["failed_ticks"] = int(orch.get("failed_ticks") or 0) + 1
        if orch["paused"] or orch["failed_ticks"] < FAILED_TICKS:
            return []
        orch["paused"] = f"{FAILED_TICKS} failed ticks: {error.strip()[:80]}"
        return [("dragonos", f"orchestrator paused: {orch['paused']}")]

    def _orch_failed(self, error: str) -> None:
        """A tick failed before any result: count it on the lane (no lane: nothing to count)."""
        try:
            lane = self.lanes.get(ORCHESTRATOR_ID)
            if lane is None:
                return
            orch = self._orch_state(lane)
            notes = self._orch_count_failure(orch, error)
            lane.orch = orch
            self._save_lane(lane)
        except Exception as e:  # noqa: BLE001 - never raise out of the tick
            log.warning("orchestrator: could not count a failed tick: %s", e)
            return
        for by, note in notes:
            self._ledger_free(note, by=by)

    def _orch_stream_failed(self, error: Exception) -> None:
        """The response stream raised while a tick was open: count it like a failed start."""
        if not self._orch_tick_open:   # between ticks: the lane note is enough
            return
        self._orch_tick_open, self._orch_stream_counted = False, True
        message = _error_text(error)
        self._ledger_free(f"tick failed: {message}")
        if self._orch_tick_resuming and not self._orch_init_seen:
            # The resumed session never said init: it is dead, and resuming it again would
            # fail the same way every tick. The next tick starts fresh.
            self._orch_tick_resuming = False
            self._forget_session(ORCHESTRATOR_ID)
            self._ledger_free("resume failed on the stream: session forgotten")
        self._orch_failed(message)
        self._orch_fallback_brief()

    def _orch_fallback_brief(self) -> None:
        """The tick was told the brief is due and none got written: dragonos writes it."""
        due, self._orch_brief_tick = self._orch_brief_tick, False
        changes = self._orch_changes
        if not due or (changes is not None and changes.brief):
            return
        try:
            if not self._brief_due():   # written meanwhile (the CLI, a desk-driven turn)
                return
            check_before_brief(self.store, self.cfg)   # the merge-card rule first; never raises
            write_brief(self.store, self.lanes, _local_today())
        except Exception as e:  # noqa: BLE001
            log.warning("orchestrator: fallback brief failed: %s", e)
            self._ledger_free(f"fallback brief failed: {e}")
            return
        self._ledger_free("brief written by dragonos (fallback)")

    def _orch_finish(self, lane: Lane, entry: dict) -> list[tuple[str, str]]:
        """A tick's result arrived: update lane.orch (the caller saves); return ledger notes."""
        orch = self._orch_state(lane)
        changes = self._orch_changes
        changed = changes is not None and changes.any()
        summary = self._orch_tick_line or str(entry.get("text") or "").strip()
        orch["last_tick"] = _now()
        orch["ticks_today"] += 1
        orch["last_summary"] = summary
        orch["idle_ticks"] = 0 if changed else orch["idle_ticks"] + 1
        tick_note = f"orchestrator tick: {summary or 'no summary'}"
        if changes is not None and changes.cards:   # Plan 5c B2: the Tick line format stays
            tick_note += f" · cards {changes.cards}"
        notes = [("orchestrator", tick_note)]
        if entry.get("is_error"):
            error = str(entry.get("text") or entry.get("subtype") or "error result")
            notes += self._orch_count_failure(orch, error)
        else:
            orch["failed_ticks"] = 0
        if not orch["paused"] and orch["idle_ticks"] >= self.cfg.idle_ticks:
            orch["paused"] = f"{self.cfg.idle_ticks} idle ticks"
            notes.append(("dragonos", f"orchestrator paused: {orch['paused']}"))
        lane.orch = orch
        self._orch_last_changes = asdict(changes) if changes is not None else None
        self._orch_tick_open, self._orch_tick_line, self._orch_resumed = False, "", ""
        self._orch_last_mono = self.clock()
        return notes
