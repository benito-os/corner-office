"""Remote lane hosts of the lane runner, composed into ``Runner`` as a mixin: hosts, placement, lane
requests and deliveries, and the mirror of a host's lane record, transcript and extras.
"""
from __future__ import annotations

import json
import logging
import uuid

from dragonos import rubric as _rubric
from dragonos.lanes.errors import (
    HOST_MISMATCH,
    LAPTOP_NO_LANE,
    NO_LANE_PLACED,
    REQUEST_CANCELLED,
    REQUEST_STALE_NOTE,
    LaneError,
    LaneForbidden,
    LaneInvalid,
    LaneNotFound,
    refuse_mail,
)
from dragonos.lanes.lanestate import _age_s, _as_delivery, _mirrored_field
from dragonos.lanes.records import (DELIVERY_KINDS, LANE_STATES, ORCHESTRATOR_ID, Lane, lane_from_dict,
                                    serve_clock)
from dragonos.placement import Placement, place
from dragonos.store.store import ROW_ONLY_SOURCES, _now

log = logging.getLogger("dragonos.lanes")

SESSION_HOST = "box"     # v0.13.0 spec G2: the box session host's role (``hosts_view`` lists it)
REQUEST_STALE_S = 86400  # a remote lane request nobody picked up for this long is stopped
MAX_MIRROR_ENTRIES = 200            # transcript entries one host POST may carry
MAX_MIRROR_ENTRY_BYTES = 64 * 1024  # one mirrored entry, as JSON
# The item ``extra`` keys a lane host's ``{"kind": "extra"}`` entry may set on the box (R9).
MIRRORED_EXTRA_KEYS = frozenset({"handoff", "unpushed", "rubric"})   # rubric: grades only (v0.12.0 D3)
HANDOFF_KEYS = ("branch", "head", "host_from", "written", "done", "next", "open")


class RemoteMixin:
    """Hosts, placement, requests and the mirror."""

    def hosts_view(self) -> dict:
        """``{role: {"connected", "last_seen", "capabilities", "free", "last_pull"}}`` for each remote lane host and
        the box session host (role ``box``, v0.13.0; not on the box session host itself) (``/api/status``);
        capabilities is None until the host reports. Harden K-1: ``free`` (its capacity figure, e.g. ``"1.1 GB"``)
        and ``last_pull`` (UTC time of its last Claude home pull) as its last poll said them, else None."""
        roles = [*self.cfg.remote_lane_hosts, *([SESSION_HOST] if self.cfg.host_role != SESSION_HOST else [])]
        return {role: {"connected": self.hosts.connected(role),
                       "last_seen": self.hosts.last_seen(role),
                       "capabilities": self.hosts.capabilities(role),
                       "free": self.hosts.free(role),
                       "last_pull": self.hosts.last_pull(role)}
                for role in dict.fromkeys(roles)}

    def _caps_by_role(self) -> dict[str, list[str] | None]:
        """Capabilities per role for ``place()``: this host's from config, each remote lane host's as
        it last reported (None until it has)."""
        caps: dict[str, list[str] | None] = {self.cfg.host_role: list(self.cfg.capabilities)}
        for role in self.cfg.remote_lane_hosts:
            caps[role] = self.hosts.capabilities(role)
        return caps

    def placement(self, item_id: str) -> Placement | None:
        """Where this item's lane starts (``dragonos.placement.place``) among this runner's lane
        hosts and remote lane hosts; None for the orchestrator, a missing item or project, or an
        item without a project."""
        if item_id == ORCHESTRATOR_ID:
            return None
        try:
            item = self.store.get(item_id)
            if not item.project:
                return None
            project = self.store.get_project(item.project)
        except KeyError:
            return None
        roles = list(dict.fromkeys(self.cfg.lane_hosts + self.cfg.remote_lane_hosts))
        return place(project, item, self._caps_by_role(), roles, surface=self.cfg.surface)

    def remote_role(self, item_id: str) -> str | None:
        """The remote lane host that runs this item's lane: a live lane's host when it is in
        ``remote_lane_hosts``, else the placed role when it is, else None (hosted here, or on a
        host this box has no link to). A stopped record never decides: placement does."""
        remote = self.cfg.remote_lane_hosts
        if item_id == ORCHESTRATOR_ID or not remote:
            return None
        lane = self._live_lane(item_id)
        if lane is not None and lane.host in remote:
            return lane.host
        placed = self.placement(item_id)
        return placed.role if placed is not None and placed.role in remote else None

    # -- remote lane hosts ----------------------------------------------
    def host_work(self, role: str) -> list[dict]:
        """What host ``role`` (the caller's ``devices.role_of``: ``box`` or ``laptop``, never another
        role's records) has to do, computed from the lane files (a restart loses nothing):
        per lane of that host (by item id), ``start`` (state requested), ``deliver`` (undelivered
        entries) and ``stop`` (state stop_requested), in that order. A stop_requested lane gets the
        stop only: its undelivered entries stay undelivered until the stop lands. Reads only."""
        work: list[dict] = []
        for lane in sorted(self.lanes.list(), key=lambda lane: lane.item_id):
            if lane.host != role or lane.item_id == ORCHESTRATOR_ID:
                continue
            if lane.state == "requested":
                work.append({"item_id": lane.item_id, "action": "start"})
            if lane.state == "stop_requested":
                work.append({"item_id": lane.item_id, "action": "stop"})
                continue
            try:
                entries = self.lanes.undelivered(lane.item_id)
            except (OSError, UnicodeDecodeError) as e:
                log.warning("lanes: transcript of %s unreadable: %s", lane.item_id, e)
                entries = []
            if entries:
                work.append({"item_id": lane.item_id, "action": "deliver",
                             "entries": [_as_delivery(e) for e in entries]})
        return work

    def mirror_lane(self, role: str, record: dict) -> Lane:
        """Save host ``role``'s copy of a lane record (``PUT /api/lanes/<id>``)."""
        return self._call(self._mirror_lane(role, record))

    def mirror_transcript(self, role: str, item_id: str,
                          entries: list[dict]) -> tuple[int, dict[str, int]]:
        """Append host ``role``'s transcript entries; a ``{"kind": "ledger", "note"}`` entry becomes
        a ledger line instead (R14); ``delivery``/``queued`` entries are dropped (only the box mints
        deliveries), and so is an entry whose ``(run, seq)`` is stored already (D9). Returns (the
        number of transcript entries appended, the last stored seq per run of the item)."""
        return self._call(self._mirror_transcript(role, item_id, entries))

    def mirror_session_lane(self, role: str, before, rec) -> None:
        """Task 13 (B-28): a session-backed lane follows its remote session's mirrored record (``rec``, serve's
        merged copy; ``before`` the copy it replaced), as a local session moves its lane: the Claude session id;
        a new process (a new ``run``) resumes a stopped lane; parked from a live state stops a running one with
        ``lane stopped: idle (<role>)`` (it was idle or asking) or ``lane stopped: session ended (<role>)``, so
        serve's dead-prompt sweep decides the card (G13). Serve's own stops (owner, item closed) stopped the
        lane already."""
        self._call(self._mirror_session_lane(role, before, rec))

    async def _mirror_session_lane(self, role: str, before, rec) -> None:
        lane = self._attached_lane(rec)
        if lane is None or lane.host != role:
            return
        self._session_lane_sync(rec)
        lane = self.lanes.get(lane.item_id)
        if rec.run and rec.run != before.run and rec.state not in ("parked", "closed") \
                and lane.state == "stopped":
            lane.state, lane.last_activity = "idle", _now()
            self._save_lane(lane)
            self._ledger(lane.item_id, f"lane resumed ({role})")
            self._mark_in_progress(lane.item_id, via=f" ({role})")
        elif rec.state == "parked" and before.state not in ("parked", "closed") and lane.state != "stopped":
            why = "idle" if before.state in ("idle", "asks") else "session ended"
            lane.state, lane.last_activity = "stopped", _now()
            self._save_lane(lane)
            self._ledger(lane.item_id, f"lane stopped: {why} ({role})")

    def _request(self, item_id: str, role: str) -> Lane:
        """Ask remote host ``role`` to start the lane: a ``requested`` record (the box never runs it,
        so ``cwd`` stays empty). A lane already requested, live or stopping there is left as is."""
        try:
            item = self.store.get(item_id)
        except KeyError:
            raise LaneError(f"item not found: {item_id}") from None
        refuse_mail(self.store, item_id)   # Hubs build Phase 7b: a remote host never gets mail text either
        if item.source in ROW_ONLY_SOURCES:
            raise LaneError(LAPTOP_NO_LANE)
        lane = self.lanes.get(item_id)
        if lane is not None and lane.state != "stopped":
            return lane
        now = _now()
        if lane is not None and lane.host == role:
            lane.state, lane.last_activity = "requested", now   # keeps session_id: the host resumes
        else:
            lane = Lane(item_id=item_id, host=role, cwd="", state="requested", last_activity=now)
        self._save_lane(lane)
        self.hosts.notify()
        return lane

    async def _deliver(self, item_id: str, fields: dict, role: str | None) -> dict:
        """Store an owner send/reply for the lane's host as a ``delivery`` entry (its ``id`` is what
        the host acknowledges). A send to a remote item with no lane yet also requests a start."""
        if role is not None and fields.get("type") == "send" and self.lanes.get(item_id) is None:
            self._request(item_id, role)
        entry = {"kind": "delivery", "id": uuid.uuid4().hex, **fields}
        self.lanes.append(item_id, entry)   # filled in place; never a duplicate (no seq of a host's)
        self.hosts.notify()
        return entry

    async def _stop_remote(self, item_id: str, note: str) -> Lane | None:
        """Stop on a remote host: a request nobody took is cancelled here; a live lane becomes
        ``stop_requested`` until the host itself writes ``stopped``."""
        lane = self.lanes.get(item_id)
        if lane is None:
            return None
        # The cancel acks go first (R7): a host that reads the new record finds no waiting work.
        if lane.state == "requested":
            self._cancel_deliveries(item_id)
            lane.state = "stopped"
            self._save_lane(lane)
            self.lanes.append(item_id, {"kind": "note", "text": REQUEST_CANCELLED})
            self._ledger(item_id, REQUEST_CANCELLED)
        elif lane.state in ("running", "idle"):
            self._cancel_deliveries(item_id)
            lane.state = "stop_requested"
            self._save_lane(lane)
            self._ledger(item_id, f"lane stop requested: {note}")
            self.hosts.notify()
        return lane

    def _cancel_deliveries(self, item_id: str) -> None:
        """Acknowledge every waiting delivery as cancelled, so a stopped (or stopping) lane gets
        no ``deliver`` work: on the host a send with no live session would start the lane again."""
        for entry in self.lanes.undelivered(item_id):
            self.lanes.append(item_id, {"kind": "delivered", "ref": entry.get("id") or entry.get("t"),
                                        "error": "cancelled"})

    def _check_host(self, role: str, item_id: str) -> Lane | None:
        """The box copy of the lane, once the item exists and the copy (if any) is ``role``'s. With no copy yet
        (hook v3 R-S6, V-7) only a role in ``remote_lane_hosts`` may make one (a laptop starts its own lanes);
        any other role (the box sessions token) is ``LaneForbidden`` ``no lane placed here`` (the desk's 403). A
        serve start is a ``requested`` record, so it keeps the ``HOST_MISMATCH`` check below."""
        try:
            self.store.get(item_id)
        except (KeyError, ValueError):
            raise LaneNotFound(f"item not found: {item_id}") from None
        try:
            current = self.lanes.get(item_id)
        except ValueError:
            raise LaneNotFound(f"item not found: {item_id}") from None
        if current is None and role not in self.cfg.remote_lane_hosts:
            raise LaneForbidden(NO_LANE_PLACED)
        if current is not None and current.host != role:
            raise LaneError(HOST_MISMATCH)
        return current

    async def _mirror_lane(self, role: str, record: dict) -> Lane:
        if not isinstance(record, dict):
            raise LaneInvalid("lane must be an object")
        item_id = record.get("item_id")
        if not isinstance(item_id, str) or not item_id:
            raise LaneInvalid("item_id is required")
        current = self._check_host(role, item_id)
        if record.get("host") != role:
            raise LaneError(HOST_MISMATCH)
        with self._seq_lock:
            self._seqs.pop(item_id, None)   # D9: the host runs it now: no stamp from this process
        try:
            lane = lane_from_dict(record)
        except TypeError as e:
            raise LaneInvalid(f"bad lane record: {e}") from None
        if lane.state not in LANE_STATES:
            raise LaneInvalid(f"unknown lane state: {lane.state!r}")
        if not isinstance(lane.cwd, str) or not all(
                isinstance(v, str) for v in (lane.started, lane.last_activity)) \
                or not (lane.session_id is None or isinstance(lane.session_id, str)) \
                or isinstance(lane.turns, bool) or not isinstance(lane.turns, int) \
                or isinstance(lane.cost_usd, bool) or not isinstance(lane.cost_usd, (int, float)):
            raise LaneInvalid("bad lane record: field types")
        if current is not None and current.state == "stop_requested" \
                and lane.state in ("running", "idle"):
            # The owner pressed Stop after the host's last write: only the host's "stopped" ends it.
            lane.state = "stop_requested"
        stopped_while_starting = current is not None and current.state == "stopped" \
            and lane.state in ("running", "idle")
        if stopped_while_starting:
            # R9: the owner cancelled the request after the host took it; a legit start always
            # comes from "requested", so the host's late "running" becomes a stop on its next poll.
            lane.state = "stop_requested"
        if current is not None and current.state == "stop_requested" and lane.state == "stopped":
            # A send made while the lane was stopping must not start it again on the host; its
            # cancel ack lands before the stopped record (R7).
            self._cancel_deliveries(item_id)
        self._save_lane(lane)
        if stopped_while_starting:
            self._ledger(item_id, "lane stop requested: stopped while starting")
            self.hosts.notify()
        live = ("running", "idle")
        if lane.state in live and (current is None or current.state not in live):
            self._mark_in_progress(item_id, via=f" ({role})")   # R3: the host's lane runs now
        return lane

    async def _mirror_transcript(self, role: str, item_id: str,
                                 entries) -> tuple[int, dict[str, int]]:
        if not isinstance(entries, list):
            raise LaneInvalid("entries must be a list")
        if len(entries) > MAX_MIRROR_ENTRIES:
            raise LaneInvalid(f"at most {MAX_MIRROR_ENTRIES} entries per call")
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("kind"), str):
                raise LaneInvalid("each entry must be an object with a kind")
            if len(json.dumps(entry, ensure_ascii=False, default=str).encode("utf-8")) \
                    > MAX_MIRROR_ENTRY_BYTES:
                raise LaneInvalid(f"an entry is over {MAX_MIRROR_ENTRY_BYTES} bytes")
        self._check_host(role, item_id)
        with self._seq_lock:
            self._seqs.pop(item_id, None)   # the host runs it now: no stamp from this process
        acked = None   # refs with a ``delivered`` entry already (read once, only when needed)
        appended = 0
        for entry in entries:
            if entry["kind"] == "ledger":   # R14: a host's ledger line, never kept in the transcript
                note = entry.get("note")
                if isinstance(note, str) and note.strip():
                    self._ledger(item_id, f"{note} ({role})")
                continue
            if entry["kind"] == "extra":   # R9: a host's item extra write, never kept either
                self._mirror_extra(role, item_id, entry.get("fields"))
                continue
            if entry["kind"] in DELIVERY_KINDS:
                # Only the box mints deliveries; a host's echo (or its Plan 4 "queued" lines) would
                # come back as work and reach the lane again. The host acknowledges with "delivered".
                continue
            if entry["kind"] == "delivered":
                # One ack per delivery: a host ack that arrives after the box cancelled it (or a
                # repeat) is dropped, so the cancelled one stays the delivery's only answer.
                if acked is None:
                    acked = {e.get("ref") for e in self.lanes.transcript(item_id)
                             if e.get("kind") == "delivered"}
                ref = entry.get("ref")
                if ref is not None and ref in acked:
                    continue
                acked.add(ref)
            stored = self.lanes.append(item_id, serve_clock(entry))   # L7-4: serve's t, the host's as host_t
            if stored is not None:   # None: a D9 duplicate
                appended += 1
                if stored["kind"] == "result":
                    self._mirrored_usage(item_id, stored)
        return appended, self.lanes.last_seq(item_id)

    def _mirror_extra(self, role: str, item_id: str, fields) -> None:
        """Apply the ``MIRRORED_EXTRA_KEYS`` of host ``role``'s ``extra`` entry; other keys (a pin,
        needs) are the box's own and are dropped with a log line."""
        if not isinstance(fields, dict):
            log.warning("lanes: %s sent an extra entry for %s without fields", role, item_id)
            return
        dropped = sorted(str(k) for k in fields if k not in MIRRORED_EXTRA_KEYS)
        if dropped:
            log.warning("lanes: %s extra entry for %s: dropped %s", role, item_id,
                        ", ".join(dropped))
        kept = {}
        for key, value in fields.items():
            if key not in MIRRORED_EXTRA_KEYS:
                continue
            if key == "unpushed" and value is None:   # the host's push worked: clear the flag
                kept[key] = None
            elif key == "rubric":
                graded = self._mirrored_rubric(role, item_id, value)
                if graded is not None:
                    kept[key] = graded
            elif not isinstance(value, dict):
                log.warning("lanes: %s extra entry for %s: %s is not an object, dropped",
                            role, item_id, key)
            elif key == "handoff":
                kept[key] = {**{k: _mirrored_field(value.get(k)) for k in HANDOFF_KEYS},
                             "host_from": role}
            else:
                kept[key] = {"reason": _mirrored_field(value.get("reason")),
                             "at": _mirrored_field(value.get("at")), "host": role}
        if not kept:
            return
        try:
            self.store.set_extra(item_id, kept, by="dragonos")
        except Exception as e:  # noqa: BLE001 - one bad entry never fails the mirror POST
            log.warning("lanes: %s extra entry for %s not applied: %s", role, item_id, e)

    def _mirrored_rubric(self, role: str, item_id: str, value) -> list | None:
        """A host's graded rubric, kept only when it grades this item's rubric: the same ids and texts
        (a host never adds, drops or rewrites criteria); None (with a log line) otherwise."""
        try:
            graded = _rubric.validate(value)
            current = _rubric.of_item(self.store.get(item_id))
        except (ValueError, KeyError) as e:
            log.warning("lanes: %s rubric for %s dropped: %s", role, item_id, e)
            return None
        if not current or [(c["id"], c["text"]) for c in graded] \
                != [(c["id"], c["text"]) for c in current]:
            log.warning("lanes: %s rubric for %s dropped: not this item's criteria", role, item_id)
            return None
        return graded

    def _stale_requests(self) -> None:
        """A ``requested`` lane no host picked up within REQUEST_STALE_S stops, and says why."""
        for lane in self.lanes.list():
            age = _age_s(lane.last_activity) if lane.state == "requested" else None
            if age is None or age <= REQUEST_STALE_S:
                continue
            try:
                lane.state = "stopped"
                self._save_lane(lane)
                self._cancel_deliveries(lane.item_id)
                self.lanes.append(lane.item_id, {"kind": "note", "text": REQUEST_STALE_NOTE})
                self._ledger(lane.item_id, "lane request stale")
            except Exception as e:  # noqa: BLE001 - one lane must not stop the tick
                log.warning("lanes: could not stale %s: %s", lane.item_id, e)
