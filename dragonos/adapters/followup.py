"""Adapter follow-ups (Plan 5a): the slow part of acting on an owner's answer, off the desk lock.

``answer_item`` runs an adapter's quick ``on_answer`` under the desk lock; when the adapter also has
``follow_up(store, item, options)``, its answer hook hands the item to ``FollowUps.submit``, which queues it on
that adapter's own worker thread (``dragonos-follow-<source>``, FIFO, created on first use). The worker first
passes through ``gate`` (the desk lock), so a job starts only after the answering caller released it, then
reads the item fresh and calls ``follow_up`` without holding the lock: the adapter's store writes are single
atomic store calls (``expect_state`` where it matters).

At serve start ``resume`` re-queues what a stopped serve left behind: every ``done`` item of an adapter with
``follow_up`` whose ``extra.pending`` is still set (its follow-up never finished).

A failing follow-up is logged, ledgered by ``dragonos`` as ``adapter <source>: follow-up failed: <e>`` and
marked on the item as ``extra.unfinished`` (the card's meta shows it); the worker goes on with the next job.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from contextlib import nullcontext
from typing import ContextManager

from dragonos.adapters.plugin import LoadedAdapter
from dragonos.store.store import Store

log = logging.getLogger("dragonos.adapters")

_STOP = object()


class _Worker:
    def __init__(self, owner: "FollowUps", adapter: LoadedAdapter):
        self.owner = owner
        self.adapter = adapter
        self.jobs: queue.Queue = queue.Queue()
        self.thread = threading.Thread(target=self._run, name=f"dragonos-follow-{adapter.source}",
                                       daemon=True)

    def _run(self) -> None:
        store = self.owner.store
        try:
            while True:
                job = self.jobs.get()
                if job is _STOP:
                    return
                self._one(store, job)
        finally:
            store.close()   # this thread's connection

    def _one(self, store: Store, item_id: str) -> None:
        a = self.adapter
        try:
            with self.owner.gate:   # starts only after the answering caller let go of the desk lock
                pass
            item = store.get(item_id)
            a.module.follow_up(store, item, a.spec.options)
        except Exception as e:  # noqa: BLE001 - one job's failure never ends the worker
            log.warning("adapter %s: follow-up failed for %s: %s", a.source, item_id, e)
            try:
                store.ledger(item_id, by="dragonos", note=f"adapter {a.source}: follow-up failed: {e}")
                store.set_extra(item_id, {"unfinished": f"follow-up failed: {e}"}, by="dragonos")
            except Exception as e2:  # noqa: BLE001 - a missing item, say: the log line is all there is
                log.warning("adapter %s: follow-up failure not recorded on %s: %s", a.source, item_id, e2)


class FollowUps:
    """One FIFO worker per adapter for ``follow_up`` calls (see the module doc)."""

    def __init__(self, store: Store, *, gate: ContextManager | None = None):
        self.store = store
        self.gate = gate if gate is not None else nullcontext()
        self._lock = threading.Lock()
        self._workers: dict[str, _Worker] = {}
        self._closed = False

    def submit(self, adapter: LoadedAdapter, item_id: str) -> None:
        """Queue ``adapter.module.follow_up`` for ``item_id`` on the adapter's worker. Quick; never raises
        (after ``close`` the job is dropped with a log line)."""
        try:
            with self._lock:
                if self._closed:
                    log.warning("adapter %s: follow-up for %s dropped: shutting down", adapter.source, item_id)
                    return
                worker = self._workers.get(adapter.source)
                if worker is None:
                    worker = _Worker(self, adapter)
                    self._workers[adapter.source] = worker
                    worker.thread.start()
                worker.jobs.put(item_id)
        except Exception as e:  # noqa: BLE001 - never fails the answer
            log.warning("adapter %s: follow-up for %s not queued: %s", adapter.source, item_id, e)

    def resume(self, adapters: list[LoadedAdapter]) -> int:
        """Submit, for each adapter with ``follow_up``, every item of its ``source`` that is ``done`` with a
        truthy ``extra["pending"]`` (answered, follow-up not finished: a serve stopped in between). Returns
        how many were queued; one info line per adapter that had any."""
        with_follow_up = [a for a in adapters if getattr(a.module, "follow_up", None) is not None]
        if not with_follow_up:
            return 0
        done = self.store.list_items(state="done")
        total = 0
        for a in with_follow_up:
            ids = [it.id for it in done if it.source == a.source
                   and isinstance(it.extra, dict) and it.extra.get("pending")]
            for iid in ids:
                self.submit(a, iid)
            if ids:
                log.info("adapter %s: %d unfinished follow-up(s) resumed", a.source, len(ids))
            total += len(ids)
        return total

    def close(self, timeout: float = 5.0) -> None:
        """Stop accepting, let each worker drain what is queued, and join them, at most ``timeout`` s overall
        (a worker still busy then is left to finish on its daemon thread)."""
        with self._lock:
            self._closed = True
            workers = list(self._workers.values())
        for w in workers:
            w.jobs.put(_STOP)
        deadline = time.monotonic() + timeout
        for w in workers:
            w.thread.join(max(0.0, deadline - time.monotonic()))
            if w.thread.is_alive():
                log.warning("adapter %s: follow-ups still running at shutdown", w.adapter.source)
