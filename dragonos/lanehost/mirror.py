"""The lane host's retry queue of writes to the box: lane records (PUT) and transcript entries (POST).

Ops go out oldest first. While the box is away they wait in memory; a later PUT for the same item
replaces an unsent one in place (the box only needs the newest record, at the oldest one's place in
the order). A refused op (4xx) is logged and dropped; anything else stops the flush and keeps the rest.

With a ``path`` the queue also survives a restart (R11): the whole queue is written there as a
snapshot (one JSON object per line, ``{"kind", "item_id", "data"}``, oldest first) at most every
``SNAPSHOT_S`` seconds while ops wait, after a failed flush and at close; an empty queue deletes the
file. A new Mirror replays it before any new op. Ops queued in the last seconds before a hard kill
while the box is away can be lost. Replay is at-least-once: an op the box took just before a kill
can still be in the last snapshot, so after a restart the box can be sent a transcript entry twice
(a replayed PUT only rewrites the same record). D9: an entry the lane's runner stamped with ``run``
and ``seq`` is stored once all the same (the box's ``LaneStore.append`` drops the repeat), and each
transcript POST's reply carries ``last_seq`` (the box's last stored seq per run): the queued
entries of that item at or below it are dropped unsent (the trim, one log line per run trimmed).
Entries without ``run``/``seq`` (acks, ledger and extra lines) are not trimmed and can still
arrive twice, as before. v0.13.0 Task 13: a session's record and transcript entries ride the same queue
(``session_put`` / ``session_append``, keyed by sid: ``PUT /api/sessions/<sid>`` and ``POST
/api/sessions/<sid>/transcript``), under the same order, replace-in-place, trim and snapshot rules. A snapshot write that keeps failing (an unlink of the
emptied queue's file included) is retried at most every ``SNAPSHOT_S`` seconds, with one warning
until a write succeeds again.
"""
from __future__ import annotations

import json
import logging
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from dragonos.lanehost.client import BoxClient, BoxError, BoxRefused, lease_refused
from dragonos.lanes.errors import errtext, failtext
from dragonos.lanes.records import run_seq
from dragonos.lanes.runner import MAX_MIRROR_ENTRIES, MAX_MIRROR_ENTRY_BYTES
from dragonos.store.store import replace_with_retry

log = logging.getLogger("dragonos.lanehost")

MAX_OPS = 5000                      # queued ops; past it the oldest transcript entry goes
MAX_BATCH_BYTES = 1536 * 1024       # one transcript POST's entries (the box takes 2 MiB bodies)
MIRROR_FILE = "mirror.jsonl"        # the queue's snapshot, in the lane host's root
SNAPSHOT_S = 2.0                    # at most one snapshot write per this many seconds while ops wait
_KINDS = ("put", "append", "session_put", "session_append")
_PUTS = ("put", "session_put")


@dataclass(eq=False)
class _Op:
    kind: str            # one of _KINDS
    item_id: str         # the item id (lanes) or the sid (``session_*``)
    data: dict           # the record, or one transcript entry
    version: int = 0     # bumped when a later PUT replaces the record
    size: int = 0        # an entry's JSON bytes (appends)


def _entry_size(entry: dict) -> int:
    return len(json.dumps(entry, ensure_ascii=False, default=str).encode("utf-8"))


class Mirror:
    def __init__(self, client: BoxClient, *, retry_s: float = 10.0,
                 clock: Callable[[], float] = time.monotonic, max_ops: int = MAX_OPS,
                 path: Path | None = None):
        self.client = client
        self.retry_s = retry_s
        self.clock = clock
        self.max_ops = max_ops
        self.path = Path(path) if path is not None else None
        self._ops: list[_Op] = []
        self._lock = threading.Lock()          # guards _ops and _dirty
        self._snap_lock = threading.Lock()     # one snapshot write at a time (taken before _lock)
        self._dirty = False                    # the queue changed since the last snapshot
        self._last_snapshot: float | None = None   # clock() of the last snapshot write
        self._snap_failed = False              # the last snapshot write failed (warned once)
        self._flush_lock = threading.Lock()    # one flush at a time: the box sees each op once
        self._kick = threading.Event()         # an op was queued
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._failed_at: float | None = None   # clock() of the last flush the box stopped
        self.box_ok: bool | None = None        # the last flush's outcome (None: none yet)
        # R-S2: the sids whose session record PUT serve refused with a 409 whose error is one of
        # ``tracked_refusals``, by that error (the session host takes them at its next push: ``take_refused``)
        self.tracked_refusals: set[str] = set()
        self._refused: dict[str, set[str]] = {}   # guarded by _lock
        if self.path is not None:
            self._load()

    # -- queueing ---------------------------------------------------------
    def put(self, item_id: str, record: dict, *, kind: str = "put") -> None:
        with self._lock:
            for op in self._ops:
                if op.kind == kind and op.item_id == item_id:
                    op.data, op.version = dict(record), op.version + 1
                    self._dirty = True
                    break
            else:
                self._add(_Op(kind, item_id, dict(record)))
        self._kick.set()

    def take_refused(self, error: str) -> list[str]:
        """R-S2: the sids whose record PUT serve refused (409) with ``error`` since the last take, sorted; the take
        clears them (a PUT refused again notes its sid again)."""
        with self._lock:
            return sorted(self._refused.pop(error, set()))

    def session_put(self, sid: str, record: dict) -> None:
        """A session record for serve (Task 13); an unsent one of the sid is replaced in place."""
        self.put(sid, record, kind="session_put")

    def session_append(self, sid: str, entry: dict) -> None:
        """One session transcript entry for serve (Task 13)."""
        self.append(sid, entry, kind="session_append")

    def append(self, item_id: str, entry: dict, *, kind: str = "append") -> None:
        entry = dict(entry)
        size = _entry_size(entry)
        if size > MAX_MIRROR_ENTRY_BYTES:
            # The box refuses the whole POST over one such entry: send a note in its place.
            log.warning("lanehost: %s transcript entry (%s) is %d bytes; mirrored as a note",
                        item_id, entry.get("kind"), size)
            key = run_seq(entry)
            entry = {"kind": "note", "t": entry.get("t"),
                     "text": f"transcript entry too big to mirror ({entry.get('kind')}, "
                             f"{size} bytes); it is on the laptop"}
            if key is not None:   # D9: the note takes the entry's place in its run
                entry["run"], entry["seq"] = key
            size = _entry_size(entry)
        with self._lock:
            self._add(_Op(kind, item_id, entry, size=size))
        self._kick.set()

    def _add(self, op: _Op) -> None:
        self._ops.append(op)
        self._dirty = True
        while len(self._ops) > self.max_ops:
            victim = next((o for o in self._ops if o.kind not in _PUTS), self._ops[0])
            self._ops.remove(victim)
            log.warning("lanehost: mirror queue full (%d ops); dropped the oldest %s for %s",
                        self.max_ops, "record" if victim.kind in _PUTS else "transcript entry",
                        victim.item_id)

    def pending(self) -> int:
        with self._lock:
            return len(self._ops)

    def queued_entries(self, item_id: str) -> list[dict]:
        """Copies of the transcript entries still waiting to go to the box for this item."""
        with self._lock:
            return [dict(op.data) for op in self._ops
                    if op.kind == "append" and op.item_id == item_id]

    # -- sending ----------------------------------------------------------
    def _next(self) -> tuple[list[_Op], dict | list] | None:
        """The head op (a put), or the head run of one item's appends (one POST), with what to send."""
        with self._lock:
            if not self._ops:
                return None
            head = self._ops[0]
            if head.kind in _PUTS:
                return [head], dict(head.data)
            batch, total = [], 0
            for op in self._ops:
                if op.kind != head.kind or op.item_id != head.item_id \
                        or len(batch) >= MAX_MIRROR_ENTRIES \
                        or (batch and total + op.size > MAX_BATCH_BYTES):
                    break
                batch.append(op)
                total += op.size
            return batch, [dict(op.data) for op in batch]

    def _done(self, sent: list[_Op], versions: list[int]) -> None:
        with self._lock:
            for op, version in zip(sent, versions):
                # A put replaced while it was on the wire stays queued: its newer record goes next.
                if op.version == version and op in self._ops:
                    self._ops.remove(op)
                    self._dirty = True

    def flush(self) -> bool:
        """Send the queue oldest first; True once it is empty. Stops at the first BoxError."""
        with self._flush_lock:
            while True:
                nxt = self._next()
                if nxt is None:
                    self._failed_at, self.box_ok = None, True
                    self._maybe_snapshot()      # an empty queue deletes the file at once
                    return True
                ops, payload = nxt
                versions = [op.version for op in ops]
                head = ops[0]
                reply = None
                try:
                    if head.kind == "put":
                        self.client.put_lane(head.item_id, payload)
                    elif head.kind == "session_put":
                        self.client.put_session(head.item_id, payload)
                    elif head.kind == "session_append":
                        reply = self.client.session_transcript(head.item_id, payload)
                    else:
                        reply = self.client.transcript(head.item_id, payload)
                except BoxRefused as e:
                    if lease_refused(e):
                        # Harden H3 fix r1: the Dragon host does not hold the poll lease yet (a restart of serve
                        # or of this host): kept, sent again once the poll thread holds it. Never dropped.
                        if self.box_ok is not False:
                            log.warning("lanehost: no poll lease yet, %d mirror ops waiting", self.pending())
                        self._failed_at, self.box_ok = self.clock(), False
                        self._maybe_snapshot(force=True)
                        return False
                    log.warning("lanehost: box refused %s for %s (%d): %s; dropped",
                                "record" if head.kind in _PUTS else
                                f"{len(ops)} transcript entries", head.item_id, e.status, e.body)
                    if head.kind == "session_put" and e.status == 409 and isinstance(e.body, dict) \
                            and e.body.get("error") in self.tracked_refusals:
                        with self._lock:
                            self._refused.setdefault(e.body["error"], set()).add(head.item_id)
                except BoxError as e:
                    if self.box_ok is not False:
                        log.warning("lanehost: box away, %d mirror ops waiting: %s",
                                    self.pending(), failtext(e))
                    self._failed_at, self.box_ok = self.clock(), False
                    self._maybe_snapshot(force=True)
                    return False
                self._done(ops, versions)
                if isinstance(reply, dict) and reply.get("last_seq"):
                    self._trim(head.kind, head.item_id, reply["last_seq"])

    def _trim(self, kind: str, item_id: str, last_seq: dict) -> None:
        """D9: drop the queued appends of ``item_id`` whose ``(run, seq)`` the box has stored
        already (``seq <= last_seq[run]``); one log line per run trimmed."""
        trimmed: dict[str, int] = {}
        with self._lock:
            keep = []
            for op in self._ops:
                key = run_seq(op.data) if op.kind == kind and op.item_id == item_id else None
                last = last_seq.get(key[0]) if key is not None else None
                if isinstance(last, int) and key[1] <= last:
                    trimmed[key[0]] = trimmed.get(key[0], 0) + 1
                    continue
                keep.append(op)
            if trimmed:
                self._ops = keep
                self._dirty = True
        for run, n in trimmed.items():
            log.info("mirror: %s: trimmed %d entries at or below seq %d", item_id, n, last_seq[run])

    # -- persistence (R11) ------------------------------------------------
    def _load(self) -> None:
        """Replay the snapshot file into the (still empty) queue, oldest first. A torn line is
        skipped with a warning; an unreadable file is set aside as ``<name>.bad``."""
        path = self.path
        try:
            text = path.read_bytes().decode("utf-8")
        except FileNotFoundError:
            return
        except (OSError, UnicodeDecodeError) as e:
            self._set_aside(e)
            return
        lines = [line for line in text.splitlines() if line.strip()]
        ops: list[_Op] = []
        for n, line in enumerate(lines, 1):
            try:
                raw = json.loads(line)
                kind, item_id, data = raw["kind"], raw["item_id"], raw["data"]
                if kind not in _KINDS or not isinstance(item_id, str) or not isinstance(data, dict):
                    raise ValueError("not a mirror op")
            except (ValueError, TypeError, KeyError) as e:
                log.warning("lanehost: %s line %d unreadable (%s); skipped", path.name, n, errtext(e))
                continue
            ops.append(_Op(kind, item_id, data,
                           size=0 if kind in _PUTS else _entry_size(data)))
        if lines and not ops:
            self._set_aside("no readable op")
            return
        with self._lock:
            for op in ops:
                self._add(op)
            # The file matches the queue unless a line was skipped or the cap dropped ops.
            self._dirty = len(self._ops) != len(lines)
        if ops:
            log.info("lanehost: replayed %d mirror ops from %s", len(ops), path.name)

    def _set_aside(self, why) -> None:
        bad = self.path.with_name(self.path.name + ".bad")
        try:
            replace_with_retry(self.path, bad)
        except OSError as e:
            log.warning("lanehost: %s unreadable (%s) and not set aside: %s", self.path, why, failtext(e))
            return
        log.warning("lanehost: %s unreadable (%s); moved to %s, mirror queue starts empty",
                    self.path, why, bad.name)

    def snapshot(self) -> None:
        """Write the whole queue to ``path`` atomically (temp file + replace); an empty queue
        deletes the file. No-op without a path."""
        if self.path is None:
            return
        with self._snap_lock:
            with self._lock:
                text = "".join(
                    json.dumps({"kind": op.kind, "item_id": op.item_id, "data": op.data},
                               ensure_ascii=False, default=str) + "\n"
                    for op in self._ops)
                self._dirty = False
            self._last_snapshot = self.clock()
            try:
                if not text:
                    self.path.unlink(missing_ok=True)
                    self._snap_failed = False
                    return
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n",
                                                 dir=self.path.parent, prefix=self.path.name,
                                                 suffix=".tmp", delete=False)
                try:
                    with fd:
                        fd.write(text)
                    replace_with_retry(fd.name, self.path)
                except BaseException:
                    Path(fd.name).unlink(missing_ok=True)
                    raise
                self._snap_failed = False
            except OSError as e:
                with self._lock:
                    self._dirty = True
                # One warning per run of failures; the retries (every SNAPSHOT_S) log at debug.
                (log.debug if self._snap_failed else log.warning)(
                    "lanehost: mirror snapshot to %s failed: %s", self.path, failtext(e))
                self._snap_failed = True

    def _snapshot_wait(self) -> float | None:
        """Seconds until the next snapshot may be written; None when none is needed."""
        if self.path is None:
            return None
        with self._lock:
            if not self._dirty:
                return None
            empty = not self._ops
        # An emptied queue deletes the file at once, unless that just failed: then it waits
        # SNAPSHOT_S like any retry (no 0.05 s spin on a file that cannot be unlinked).
        if (empty and not self._snap_failed) or self._last_snapshot is None:
            return 0.0
        return max(0.0, SNAPSHOT_S - (self.clock() - self._last_snapshot))

    def _maybe_snapshot(self, force: bool = False) -> None:
        """Write a snapshot when the queue changed and the last one is ``SNAPSHOT_S`` old (an
        empty queue, or ``force``: at once)."""
        left = self._snapshot_wait()
        if left is not None and (force or left <= 0):
            self.snapshot()

    # -- background flushing ----------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="dragonos-mirror", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._maybe_snapshot()
            due = self._snapshot_wait()     # also wake for the next snapshot while ops wait
            if self._failed_at is not None:
                left = self.retry_s - (self.clock() - self._failed_at)
                if left > 0:
                    # The box is away: queued ops wait for the retry. A new op (kick) only wakes
                    # the loop to schedule its snapshot; the box is not tried before the retry.
                    self._kick.wait(left if due is None else min(left, max(due, 0.05)))
                    self._kick.clear()
                    continue
            else:
                wait = self.retry_s if due is None else min(self.retry_s, max(due, 0.05))
                kicked = self._kick.wait(wait)
                self._kick.clear()
                if not kicked and wait < self.retry_s:
                    continue                # woke only to write the snapshot
            if self._stop.is_set():
                break
            self._flush_quietly()

    def _flush_quietly(self) -> bool:
        try:
            return self.flush()
        except Exception as e:  # noqa: BLE001 - the flusher thread must keep running
            log.warning("lanehost: mirror flush failed: %s", failtext(e))
            self._failed_at = self.clock()
            self._maybe_snapshot(force=True)
            return False

    def close(self, timeout: float = 10.0) -> bool:
        """Stop the flusher thread, then keep flushing for up to ``timeout`` seconds; True when
        nothing is left unsent. The queue's snapshot is written last (empty: the file goes)."""
        try:
            return self._close(timeout)
        finally:
            self.snapshot()

    def _close(self, timeout: float) -> bool:
        self._stop.set()
        self._kick.set()
        thread, self._thread = self._thread, None
        deadline = time.monotonic() + timeout
        if thread is not None:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        while True:
            if self.pending() == 0:
                return True
            if time.monotonic() >= deadline:
                break
            done = threading.Event()
            result: list[bool] = []

            def drain() -> None:
                result.append(self._flush_quietly())
                done.set()

            # In its own thread so a hung request cannot hold shutdown past the deadline.
            threading.Thread(target=drain, name="dragonos-mirror-drain", daemon=True).start()
            done.wait(max(0.0, deadline - time.monotonic()))
            if result and result[0]:
                return True
            if not done.is_set():
                break
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
        left = self.pending()
        if left:
            log.warning("lanehost: %d mirror ops not sent to the box", left)
        return left == 0
