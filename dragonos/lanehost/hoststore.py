"""What the lane host's Runner uses as its store: items and projects read from the box, ledger lines
and lane writes mirrored to it, lane files kept here under ``<root>/lanes``."""
from __future__ import annotations

from dataclasses import asdict, fields
from pathlib import Path

from dragonos.config import DEFAULT_SURFACE, Surface
from dragonos.lanehost.client import BoxClient, BoxRefused
from dragonos.lanehost.mirror import Mirror
from dragonos.lanes.records import _SEQ_LOCK, Lane, LaneStore, SessionStore
from dragonos.store.items import Item, Option
from dragonos.store.projects import Project, _find_pickup, discover

HOST_ROLE = "laptop"
_ITEM_FIELDS = {f.name for f in fields(Item)}


def item_from_json(data: dict) -> Item:
    """The inverse of ``desk.answers.item_json`` (``class`` -> ``klass``; desk-only keys dropped)."""
    if not isinstance(data, dict) or not isinstance(data.get("id"), str):
        raise ValueError("box item is not an object with an id")
    kw = {k: v for k, v in data.items() if k in _ITEM_FIELDS and k not in ("klass", "options")}
    kw["klass"] = data.get("class")
    kw["options"] = [Option(str(o["id"]), str(o["label"]), bool(o.get("recommended", False)))
                     for o in data.get("options") or [] if isinstance(o, dict)]
    if not isinstance(kw.get("extra"), dict):
        kw["extra"] = {}
    return Item(**kw)


class HostStore:
    """The subset of ``Store`` the lane Runner touches, backed by the box."""

    bus = None   # lane events are the box's: it publishes them when the mirrored record lands

    def __init__(self, client: BoxClient, root: Path, mirror: Mirror, *, roots=(),
                 surface: Surface = DEFAULT_SURFACE, role: str = HOST_ROLE):
        self.client = client
        self.role = role   # v0.13.0: the host role whose project paths this host uses (laptop; box)
        self.root = Path(root)
        self.mirror = mirror
        self.roots = [Path(r) for r in roots]
        self.surface = surface   # pickup and skip names for discovery (cfg.surface, v0.12.0)
        self.errors: list = []

    def get(self, item_id: str) -> Item:
        try:
            return item_from_json(self.client.item(item_id))
        except BoxRefused as e:
            if e.status == 404:
                raise KeyError(item_id) from None
            raise

    def get_project(self, slug: str) -> Project:
        """The box's project with this host's directory: ``paths[<role>]``, else the project of that
        slug discovered under the configured roots; KeyError when neither has it."""
        row = next((p for p in self.client.projects()
                    if isinstance(p, dict) and p.get("slug") == slug), None)
        if row is None:
            raise KeyError(slug)
        paths = {str(k): str(v) for k, v in (row.get("paths") or {}).items()}
        path, pickup = paths.get(self.role), None
        if path is None:
            found = next((p for p in discover(self.roots, surface=self.surface) if p.slug == slug), None) \
                if self.roots else None
            if found is None:
                raise KeyError(slug)
            path, pickup = found.path, found.pickup
            paths[self.role] = path
        elif Path(path).is_dir():
            found_pickup = _find_pickup(Path(path), self.surface)
            pickup = found_pickup.as_posix() if found_pickup else None
        return Project(slug=slug, path=path, name=str(row.get("name") or slug), pickup=pickup,
                       goal=str(row.get("goal") or ""), progress=str(row.get("progress") or ""),
                       next=str(row.get("next") or ""), host=str(row.get("host") or self.role),
                       sync=str(row.get("sync") or "vps"), private=bool(row.get("private")),
                       paths=paths, placement=str(row.get("placement") or "fixed"))

    def ledger(self, item_id: str, by: str = "dragonos", note: str = "") -> None:
        """R14: a ledger line travels as a transcript entry; the box writes it as ``<note> (laptop)``."""
        self.mirror.append(item_id, {"kind": "ledger", "note": note})

    def set_extra(self, item_id: str, fields: dict, *, by: str = "dragonos") -> None:
        """R9: an ``extra`` write travels as a transcript entry; the box applies only its mirrored
        keys (``runner.MIRRORED_EXTRA_KEYS``)."""
        self.mirror.append(item_id, {"kind": "extra", "fields": fields})

    def ledger_free(self, item_id: str, by: str = "dragonos", note: str = "") -> None:
        self.ledger(item_id, by=by, note=note)

    def close(self) -> None:
        pass   # nothing held open: the box holds the store


class MirroredLaneStore(LaneStore):
    """Lane files written here first, then queued for the box (``store.mirror``)."""

    def __init__(self, store: HostStore, root: Path | None = None):
        super().__init__(store, root=root)
        self.mirror = store.mirror

    def save(self, lane: Lane) -> None:
        super().save(lane)
        self.mirror.put(lane.item_id, asdict(lane))

    def append(self, item_id: str, entry: dict) -> dict | None:
        # D9: the local line and the queue under the store's (reentrant) lock, so two threads'
        # seq k and k+1 reach the box in that order (k+1 first would make k a "duplicate" there).
        with _SEQ_LOCK:
            kept = super().append(item_id, entry)
            if kept is not None:   # a duplicate here is one the box has (or will get) already
                self.mirror.append(item_id, kept)
        return kept


class MirroredSessionStore(SessionStore):
    """v0.13.0 Task 13 (B-27): this host's session records and transcripts, written here first, then queued
    for serve (``PUT /api/sessions/<sid>``, ``POST /api/sessions/<sid>/transcript``). Serve merges the record
    with the fields it writes itself and renumbers the entries (its own ``n``); a ``delivered`` entry there
    retires serve's delivery. Both session hosts (laptop and box) use it."""

    def __init__(self, store: HostStore, root: Path | None = None, **kw):
        super().__init__(store, root=root, **kw)
        self.mirror = store.mirror

    def save(self, session) -> None:
        super().save(session)
        self.mirror.session_put(session.sid, asdict(session))

    def append(self, sid: str, entry: dict) -> dict | None:
        with _SEQ_LOCK:   # D9 as the lanes': the local line and the queue in one order
            kept = super().append(sid, entry)
            if kept is not None:
                self.mirror.session_append(sid, kept)
        return kept
