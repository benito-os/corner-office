"""Owner adapters: importable modules named in config.yml ``adapters:`` (Plan 4c Task 7, Plan 5a).

DragonOS ships no adapter of its own here; an owner adapter files items from some outside source into the
store (``dragonos import`` runs it, after the decision queues) and may write the owner's answer back
(``on_answer``, called by ``answer_item`` after the answer commits). The module contract:

- ``SOURCE: str``: the ``source`` of the items it files; matches ``SOURCE_RE`` and is not in
  ``RESERVED_SOURCES``.
- optional ``fetch(options) -> object | None``: the network part of an import. serve's import timer runs
  every adapter's ``fetch`` together, each on its own thread, **before** taking the desk lock, and waits at
  most ``Config.fetch_timeout`` seconds (``run_fetches``); ``dragonos import`` calls it inline. A fetch that
  raises or times out is that adapter's import error and its ``import_items`` is skipped for the pass.
- ``import_items(store, options, *, by) -> ImportCounts | dict``: file, update and close its items.
  ``options`` is the config entry's ``options`` mapping; ``by`` is ``f"adapter:{SOURCE}"``, the ledger actor
  for its own transitions. When the adapter has ``fetch`` and ``import_items`` accepts a ``fetched`` keyword
  (or ``**kwargs``), the fetch result comes as ``fetched=``. A dict result is ``ImportCounts(**result)``.
- optional ``on_answer(store, item, options) -> None``: the owner answered ``item`` (one of its items, state
  ``done``, ``item.answer`` set). It runs inside ``answer_item``, under the desk lock: it must be quick and
  must never call back into the desk (no HTTP to the desk, no ``answer_item``). An exception is logged and
  ledgered on the item; the answer stays committed.
- optional ``follow_up(store, item, options) -> None``: the slow part of acting on an answer (network
  calls). It runs after the answer commits, outside the desk lock, on a DragonOS worker thread per adapter,
  in order. A failure is ledgered by ``dragonos`` as ``adapter <source>: follow-up failed: <e>``. At serve
  start every ``done`` item of its source with ``extra.pending`` still set is queued again
  (``FollowUps.resume``).
- optional ``status_line(options) -> str | None``: one line for ``dragonos status`` (a health note, never a
  secret); None prints nothing.
"""
from __future__ import annotations

import importlib
import inspect
import logging
import re
import sys
import threading
import time
from dataclasses import dataclass, replace
from types import ModuleType
from typing import TYPE_CHECKING, Callable

from dragonos.config import AdapterSpec
from dragonos.store.items import Item
from dragonos.store.store import Store

if TYPE_CHECKING:
    from dragonos.adapters.followup import FollowUps

log = logging.getLogger("dragonos.adapters")

RESERVED_SOURCES = frozenset({"decision-queue", "laptop", "tv", "orchestrator", "lane",
                              "gmail-queue", "mail-brief",   # Hubs build Phase 7b: dragonos.maillinks.MAIL_SOURCES
                              "release",    # Hubs Phase 6: only the release builder files source release
                              # Hubs build Phase 8: dragonos.roles.ROLE_SOURCES, filed by dragonos.roles only
                              "roles-opportunities", "roles-monday", "roles-notice",
                              "hub"})   # Hubs build Phase 9: dragonos.hubcards.SOURCE, filed by a hub device only
SOURCE_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")


@dataclass
class ImportCounts:
    new: int = 0
    updated: int = 0
    closed: int = 0


class AdapterError(Exception):
    """An adapter that cannot be used: ``str(e)`` is ``"<module>: <reason>"``."""

    def __init__(self, module: str, reason: str):
        super().__init__(f"{module}: {reason}")
        self.module = module
        self.reason = reason


@dataclass
class LoadedAdapter:
    spec: AdapterSpec
    module: ModuleType
    source: str


def load_adapter(spec: AdapterSpec) -> LoadedAdapter:
    """Import ``spec.module`` (``spec.path`` first goes to ``sys.path[0]``, once) and check its contract."""
    if spec.path and spec.path not in sys.path:
        sys.path.insert(0, spec.path)
    try:
        module = importlib.import_module(spec.module)
    except Exception as e:  # noqa: BLE001 - any import failure is the adapter's, named
        raise AdapterError(spec.module, f"import failed: {type(e).__name__}: {e}") from e
    source = getattr(module, "SOURCE", None)
    if not isinstance(source, str) or not SOURCE_RE.fullmatch(source):
        raise AdapterError(spec.module, f"SOURCE must match {SOURCE_RE.pattern}, got {source!r}")
    if source in RESERVED_SOURCES:
        raise AdapterError(spec.module, f"SOURCE {source!r} is reserved")
    if not callable(getattr(module, "import_items", None)):
        raise AdapterError(spec.module, "no import_items function")
    for name in ("fetch", "on_answer", "follow_up", "status_line"):
        hook = getattr(module, name, None)
        if hook is not None and not callable(hook):
            raise AdapterError(spec.module, f"{name} is not callable")
    return LoadedAdapter(spec, module, source)


def load_adapters(specs: list[AdapterSpec], *, planner: bool = False,
                  worker_refs: dict | None = None) -> tuple[list[LoadedAdapter], list[AdapterError]]:
    """Every spec loaded, in order; the ones that fail (a SOURCE already taken too) come back as errors and
    never stop the rest. A module that sets ``PLANNER_AWARE = True`` gets ``planner`` (config
    ``planner.enabled``, v0.18.0) as its ``options["planner"]``, whatever the config entry says. A module that sets
    ``WORKER_REFS_AWARE = True`` gets ``worker_refs`` (Hubs Phase 9: {hub repo: its hub} while config
    ``hubs.worker_refs`` is on, else {}) as its ``options["worker_refs"]``, likewise."""
    loaded: list[LoadedAdapter] = []
    errors: list[AdapterError] = []
    for spec in specs:
        try:
            adapter = load_adapter(spec)
            if getattr(adapter.module, "PLANNER_AWARE", False) is True:
                adapter = LoadedAdapter(replace(spec, options={**(spec.options or {}), "planner": planner}),
                                        adapter.module, adapter.source)
            if getattr(adapter.module, "WORKER_REFS_AWARE", False) is True:
                adapter = LoadedAdapter(replace(adapter.spec, options={**(adapter.spec.options or {}),
                                                                       "worker_refs": dict(worker_refs or {})}),
                                        adapter.module, adapter.source)
        except AdapterError as e:
            errors.append(e)
            continue
        taken = next((a for a in loaded if a.source == adapter.source), None)
        if taken is not None:
            errors.append(AdapterError(spec.module, f"SOURCE {adapter.source!r} is already "
                                       f"{taken.spec.module}'s"))
            continue
        loaded.append(adapter)
    return loaded, errors


def _counts(result: object) -> ImportCounts:
    if isinstance(result, ImportCounts):
        return result
    if isinstance(result, dict):
        return ImportCounts(**result)
    raise TypeError(f"import_items returned {type(result).__name__}, not ImportCounts or dict")


def run_fetches(adapters: list[LoadedAdapter], timeout: float) -> dict[str, object]:
    """source -> its adapter's ``fetch(options)`` result, or the ``Exception`` it raised, or a ``TimeoutError``
    when it was still running after ``timeout`` seconds (it is left to finish on its daemon thread, its result
    dropped). Adapters without ``fetch`` are absent. The fetches start together, one daemon thread each
    (``dragonos-fetch-<source>``), and the call waits at most ``timeout`` seconds overall."""
    results: dict[str, object] = {}
    lock = threading.Lock()
    threads: list[tuple[str, threading.Thread]] = []

    def work(a: LoadedAdapter, fn: Callable[[dict], object]) -> None:
        try:
            value: object = fn(a.spec.options)
        except Exception as e:  # noqa: BLE001 - reported per adapter
            value = e
        with lock:
            results.setdefault(a.source, value)

    for a in adapters:
        fn = getattr(a.module, "fetch", None)
        if fn is None:
            continue
        t = threading.Thread(target=work, args=(a, fn), name=f"dragonos-fetch-{a.source}", daemon=True)
        threads.append((a.source, t))
        t.start()
    deadline = time.monotonic() + timeout
    for _, t in threads:
        t.join(max(0.0, deadline - time.monotonic()))
    with lock:
        for source, t in threads:
            if source not in results:
                results[source] = TimeoutError(f"fetch timed out after {timeout:g} s")
        return dict(results)


def _accepts_fetched(fn: Callable) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "fetched" and p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD)
               or p.kind is p.VAR_KEYWORD for p in params)


def _import_one(store: Store, a: LoadedAdapter, fetched: dict[str, object] | None) -> ImportCounts:
    by = f"adapter:{a.source}"
    fetch = getattr(a.module, "fetch", None)
    if fetch is None:
        return _counts(a.module.import_items(store, a.spec.options, by=by))
    value = fetch(a.spec.options) if fetched is None else fetched.get(a.source)
    if isinstance(value, Exception):
        raise value
    if _accepts_fetched(a.module.import_items):
        return _counts(a.module.import_items(store, a.spec.options, by=by, fetched=value))
    return _counts(a.module.import_items(store, a.spec.options, by=by))


def run_imports(store: Store, adapters: list[LoadedAdapter], *,
                fetched: dict[str, object] | None = None) -> list[tuple[LoadedAdapter, ImportCounts | Exception]]:
    """Run each adapter's ``import_items`` in order; one adapter's exception never stops the next.

    ``fetched`` is ``run_fetches``'s result (serve's timer, fetched before the desk lock). When it is None an
    adapter's ``fetch`` runs here, inline (``dragonos import``). A fetch that failed or timed out is that
    adapter's result and its ``import_items`` is not called."""
    results: list[tuple[LoadedAdapter, ImportCounts | Exception]] = []
    for a in adapters:
        try:
            counts = _import_one(store, a, fetched)
        except Exception as e:  # noqa: BLE001 - reported per adapter
            log.warning("adapter %s: import failed: %s", a.spec.module, e)
            results.append((a, e))
        else:
            results.append((a, counts))
    return results


def status_lines(adapters: list[LoadedAdapter]) -> list[str]:
    """Each adapter's ``status_line(options)``, in order, for ``dragonos status``; None or no ``status_line``
    adds nothing, an exception becomes ``"<source>: status failed: <e>"``."""
    lines: list[str] = []
    for a in adapters:
        fn = getattr(a.module, "status_line", None)
        if fn is None:
            continue
        try:
            line = fn(a.spec.options)
        except Exception as e:  # noqa: BLE001 - one adapter's status never stops the rest
            lines.append(f"{a.source}: status failed: {e}")
            continue
        if line:
            lines.append(str(line))
    return lines


def answer_hooks(adapters: list[LoadedAdapter],
                 followups: "FollowUps | None" = None) -> dict[str, Callable[[Store, Item], None]]:
    """source -> the answer hook ``answer_item`` runs for that adapter's items, for each adapter with an
    ``on_answer`` and/or a ``follow_up`` (the others: none). The hook calls ``on_answer(store, item, options)``
    when there is one, then, when the adapter has ``follow_up`` and ``followups`` is given, queues the item on
    its follow-up worker (``FollowUps.submit``, quick). When ``on_answer`` raises, the follow-up is NOT queued
    (the exception reaches ``answer_item``, which reports it). Without ``followups`` a ``follow_up`` is never
    called."""
    hooks: dict[str, Callable[[Store, Item], None]] = {}
    for a in adapters:
        on_answer = getattr(a.module, "on_answer", None)
        follow_up = getattr(a.module, "follow_up", None)
        if on_answer is None and follow_up is None:
            continue
        hooks[a.source] = _hook(a, on_answer, followups if follow_up is not None else None)
    return hooks


def _hook(a: LoadedAdapter, on_answer: Callable | None,
          followups: "FollowUps | None") -> Callable[[Store, Item], None]:
    def hook(store: Store, item: Item) -> None:
        if on_answer is not None:
            on_answer(store, item, a.spec.options)   # raises -> no follow-up (ruling R11)
        if followups is not None:
            followups.submit(a, item.id)
    return hook
