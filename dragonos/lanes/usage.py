"""Budget and the usage ceiling of the lane runner, composed into ``Runner`` as a mixin."""
from __future__ import annotations

import logging

from dragonos.lanes.errors import LaneBudget
from dragonos.lanes.lanestate import LaneSession, _local_date, _usage_delta
from dragonos.lanes.records import ORCHESTRATOR_ID, _local_today, _usd, ceiling_for, run_seq

log = logging.getLogger("dragonos.lanes")


class UsageMixin:
    """Lane budget (max_lanes) and the D6 usage ceiling, own and mirrored."""

    def budget(self) -> dict:
        lane = self._orch_lane_safe()   # try/except: a torn orchestrator lane.yml reads "off"
        out = {"host": self.cfg.host_role, "live": self._item_lanes_live(),
               "max": self.cfg.max_lanes,
               "today": self.lanes.starts_today(self.cfg.host_role),
               "ceiling": self.cfg.daily_starts,
               "orchestrator": lane.state if lane is not None else "off",
               "ticks_today": self._orch_state(lane)["ticks_today"],
               "tick_ceiling": self.cfg.tick_ceiling}
        if self.cfg.remote_lane_hosts:
            out["remote"] = self._remote_budget()
        return out

    def _remote_budget(self) -> dict:
        # A remote host keeps its own start counter; the box counts the lane records it mirrored.
        today, links = _local_today(), self.hosts_view()
        lanes = self.lanes.list()
        return {role: {**links[role],
                       "today": sum(1 for lane in lanes
                                    if lane.host == role and _local_date(lane.started) == today)}
                for role in self.cfg.remote_lane_hosts}

    def _check_budget(self, item_id: str, project=None) -> None:
        live = self._item_lanes_live()
        if item_id != ORCHESTRATOR_ID and live >= self.cfg.max_lanes:
            raise LaneBudget(f"{live} lanes live on {self.cfg.host_role}; stop one first")
        if self.lanes.starts_today(self.cfg.host_role) >= self.cfg.daily_starts:
            raise LaneBudget(f"daily start ceiling reached ({self.cfg.daily_starts})")
        if item_id == ORCHESTRATOR_ID or project is None:
            return   # D6: the orchestrator is exempt (it keeps tick_ceiling)
        today, ceiling = self._usage_figure(project)
        if ceiling > 0 and today >= ceiling:   # zero or unknown usage never trips it
            raise LaneBudget(f"usage ceiling ${ceiling:.2f} reached for {project.slug} today")

    def _usage_figure(self, project, today: float | None = None) -> tuple[float, float]:
        """D6: (usage today, ceiling) for the project, API-equivalent USD. This host's figure (or
        ``today``); with the box's figure (``usage_view``, on a laptop lane host) the larger usage and
        the box's ceiling."""
        if today is None:
            today = self.lanes.usage_today(project.slug)[0]
        ceiling = ceiling_for(project, self.cfg)
        box = self.usage_view(project.slug) if self.usage_view is not None else None
        if isinstance(box, dict):
            box_today, box_ceiling = box.get("today"), box.get("ceiling")
            if isinstance(box_today, (int, float)) and not isinstance(box_today, bool):
                today = max(today, float(box_today))
            if isinstance(box_ceiling, (int, float)) and not isinstance(box_ceiling, bool) \
                    and box_ceiling >= 0:
                ceiling = float(box_ceiling)
        return today, ceiling

    def usage(self, item_id: str) -> dict | None:
        """D6: ``{"today", "ceiling"}`` (API-equivalent USD) for the item's project; None for the
        orchestrator or an item without a (known) project."""
        if item_id == ORCHESTRATOR_ID:
            return None
        try:
            item = self.store.get(item_id)
            if not item.project:
                return None
            project = self.store.get_project(item.project)
        except KeyError:
            return None
        today, ceiling = self._usage_figure(project)
        return {"today": today, "ceiling": ceiling}

    def host_usage(self, work: list[dict]) -> dict[str, dict]:
        """D6 (``/api/host/work``): ``{slug: {"today", "ceiling"}}`` for the projects of the items in
        ``work``: this box's figure, which the lane host enforces."""
        out: dict[str, dict] = {}
        for w in work:
            try:
                item = self.store.get(w.get("item_id"))
                if not item.project or item.project in out:
                    continue
                project = self.store.get_project(item.project)
            except (KeyError, TypeError):
                continue
            out[project.slug] = {"today": self.lanes.usage_today(project.slug)[0],
                                 "ceiling": ceiling_for(project, self.cfg)}
        return out

    def _count_usage(self, item_id: str, session: LaneSession, cost: float | None) -> bool:
        """D6: add a stored result's increase ``cost`` (``_usage_delta``; None: no usable figure) to its
        project's figure; True when this result took usage to or over the ceiling and the lane is to
        stop (once per session). A result without a positive figure never trips it."""
        project = session.project
        if project is None:
            return False
        try:
            total = self.lanes.add_usage(project.slug, cost)
            if session.usage_stop or session.stopping is not None:
                return False
            if cost is None or not cost > 0:
                return False
            today, ceiling = self._usage_figure(project, total)
        except Exception as e:  # noqa: BLE001 - usage is never worth a lane's message flow
            log.warning("lanes: %s: usage not counted: %s", item_id, e)
            return False
        if ceiling > 0 and today >= ceiling:
            session.usage_stop = True
            self._spawn(self._usage_stop(item_id, session, f"usage ceiling ${ceiling:.2f} reached"))
            return True
        return False

    async def _usage_stop(self, item_id: str, session: LaneSession, note: str) -> None:
        """The normal stop path (one wrap-up turn, WIP, push, worktree rules) with the usage note."""
        if self._sessions.get(item_id) is not session or session.stopping is not None:
            return
        try:
            await self._stop(item_id, note)
        except Exception as e:  # noqa: BLE001 - a background task
            log.warning("lanes: %s: usage ceiling stop failed: %s", item_id, e)

    def _mirrored_usage(self, item_id: str, entry: dict) -> None:
        """D6: a host lane's result counts in the box's figure, once per stored entry (the lane host
        enforces the ceiling with that figure), as its increase (``_usage_increase``)."""
        try:
            slug = self.store.get(item_id).project
            if slug:
                self.lanes.add_usage(slug, self._usage_increase(item_id, entry))
        except Exception as e:  # noqa: BLE001 - the entry is stored; only the figure is missed
            log.warning("lanes: %s: mirrored usage not counted: %s", item_id, e)

    def _usage_increase(self, item_id: str, entry: dict) -> float | None:
        """D6: what a stored result adds to the usage figure (None: no usable figure, ``unknown``).

        ``cost_usd`` is the session's running total, and the CLI restores a session's total on
        ``--resume`` (SDK 0.2.174: a ``cost-state`` entry in the session file), so the base is the
        last stored result of the same ``session_id`` (else the same run), across runs. In the same
        run a lower total is a reset and counts whole (``_usage_delta``); in a later run (a resume)
        a lower total adds nothing, since the restored figure can lag the last result. An entry with
        neither key counts whole."""
        sid, key = entry.get("session_id"), run_seq(entry)
        run = key[0] if key is not None else None
        ident = ("session", sid) if isinstance(sid, str) and sid \
            else ("run", run) if run is not None else None
        if ident is None:
            return _usd(entry.get("cost_usd"))
        cached = self._usage_bases.get((item_id, ident))
        if cached is None:
            cached = self._usage_seed(item_id, ident, entry)
        base_run, base = cached
        value = _usd(entry.get("cost_usd"))
        if value is None:
            return None
        if base_run is not None and base_run != run and value < base:
            added = 0.0   # a resume whose restored total lags the last result
        else:
            added, _ = _usage_delta(base, value)
        self._usage_bases[(item_id, ident)] = (run, value)
        return added

    def _usage_seed(self, item_id: str, ident: tuple, entry: dict) -> tuple:
        """(run, running total) of the last stored result before ``entry`` with the same session
        key; (None, 0.0) when none. ``entry`` is already stored, so it is skipped."""
        field_name = "session_id" if ident[0] == "session" else "run"
        found = []
        for e in self.lanes.transcript(item_id):
            if e.get("kind") == "result" and e.get(field_name) == ident[1] \
                    and _usd(e.get("cost_usd")) is not None:
                found.append(e)
        key = run_seq(entry)
        if found and (run_seq(found[-1]) == key if key is not None else True):
            found.pop()   # the entry itself (the last stored line of its kind)
        if not found:
            return None, 0.0
        last = found[-1]
        last_key = run_seq(last)
        return (last_key[0] if last_key is not None else None), _usd(last.get("cost_usd"))
