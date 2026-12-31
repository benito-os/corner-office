"""Command line: init, scan, import, status, serve, lanes, tick, brief, migrate, backup, export,
import-store, projects, playbook, recipes, handoff, attach, device, push, passcode, bridge, lane-host,
session-host, claude-home."""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import errno
import ipaddress
import logging
import logging.handlers
import os
import queue
import signal
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar
from urllib.parse import urlsplit

from dragonos import __version__
from dragonos import clock as _clock
from dragonos import config as cfgmod
from dragonos import push as pushmod
from dragonos.alerts import release_stale as release_stale_alerts
from dragonos.alerts import expire as release_noise_alerts
from dragonos.alerts import upgrade_live as upgrade_alerts
from dragonos.brief import write_brief
from dragonos.config import Config
from dragonos.desk.devices import HOST_ROLES, KINDS, DeviceError, DeviceRegistry, write_private
from dragonos.desk.redact import RedactFilter
from dragonos.lanes.hosts import HostLinks
from dragonos.lanes.records import ORCHESTRATOR_ID, LaneStore, _local_today
from dragonos.lanes.runner import Runner
from dragonos.push_store import PushStore, default_path as push_default_path
from dragonos.store.backup import backup
from dragonos.store.events import DataVersionWatcher
from dragonos.store.items import STATES, dumps
from dragonos.store.projection import CONFLICT_SUFFIX, is_row_only_file, write_gitignore
from dragonos.store.projects import bootstrap
from dragonos.store.schema import fts5_available
from dragonos.store.store import ROW_ONLY_SOURCES, Store
from dragonos.sync import QUEUE_PLACES, SyncCycle, find_queues, queue_base, run_import  # noqa: F401 - re-exported

WILDCARD_HOSTS = ("", "0.0.0.0", "::", "[::]")
TAILNET_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
BIND_RETRY_S = 60      # seconds serve keeps retrying a bind address that is not up yet (tailscaled starting)
BIND_RETRY_EVERY = 2   # seconds between those tries
# errno / WinError values for "address not available": the tailnet address is not on an interface yet
ADDR_NOT_AVAIL = {errno.EADDRNOTAVAIL, 99, 10049}
API_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
# errno / WinError values for a port another socket holds (10048 WSAEADDRINUSE, 10013 WSAEACCES)
PORT_IN_USE = {errno.EADDRINUSE, 10048, 10013}
TICK_WAIT = 600    # seconds `dragonos tick` waits for the tick's result
TICK_POLL = 2.0    # seconds between its polls
PROBE_TIMEOUT = 2.0        # seconds the desk probe waits for /api/status
PROBE_CAP = 1024 * 1024    # bytes of /api/status the probe reads; a fuller body is a desk
STOP_TIMEOUT = 5.0         # seconds serve waits for each store thread on shutdown
log = logging.getLogger("dragonos.cli")
_T = TypeVar("_T")


class BindRefused(ValueError):
    """``host`` would listen on every interface: serve refuses it."""


def check_bind_host(host: str) -> str | None:
    """Vet the desk's bind address. A wildcard ("", 0.0.0.0, ::) raises BindRefused; loopback and tailnet
    addresses (100.64.0.0/10, fd7a:115c:a1e0::/48) are fine (None); anything else serves with a warning
    (the returned text): the desk speaks plain HTTP."""
    h = host.strip().lower()
    if h in WILDCARD_HOSTS:
        raise BindRefused(f"refusing to serve on {host!r}: a wildcard address listens on every interface; "
                          f"bind one address (127.0.0.1 or this machine's tailnet address)")
    if h == "localhost":
        return None
    bare = h[1:-1] if h.startswith("[") and h.endswith("]") else h
    try:
        ip = ipaddress.ip_address(bare)
    except ValueError:
        return f"{host} is not a tailnet address (a name other than localhost; no TLS)"
    if ip.is_unspecified:
        raise BindRefused(f"refusing to serve on {host!r}: a wildcard address listens on every interface; "
                          f"bind one address (127.0.0.1 or this machine's tailnet address)")
    if ip.is_loopback or any(ip.version == net.version and ip in net for net in TAILNET_NETS):
        return None
    return f"{host} is not a tailnet or loopback address (no TLS)"


def _addr_not_avail(e: OSError) -> bool:
    return e.errno in ADDR_NOT_AVAIL or getattr(e, "winerror", None) in ADDR_NOT_AVAIL


def _bind_with_retry(make: Callable[[], _T], *, sleep=time.sleep, clock=time.monotonic) -> _T:
    """``make()`` (a server bound to the config address), retried every BIND_RETRY_EVERY s for up to
    BIND_RETRY_S s while the address is not available yet (serve started before tailscaled). Any other
    OSError, or the last one, is raised."""
    deadline = clock() + BIND_RETRY_S
    while True:
        try:
            return make()
        except OSError as e:
            if not _addr_not_avail(e) or clock() >= deadline:
                raise
            log.info("bind address not available yet (%s); retrying in %s s", e, BIND_RETRY_EVERY)
        sleep(BIND_RETRY_EVERY)

# Stores this command opened; main() closes them when the command returns.
_OPENED: list[Store] = []


def _track(store: Store) -> Store:
    _OPENED.append(store)
    return store


def _open_store(root: Path) -> Store:
    """Open the store and sweep once: owner edits of items/*.md land before the command
    reads anything (storage design §4.4). main() closes it when the command ends."""
    store = _track(Store(root))
    store.sweep()
    return store


def _close_stores() -> None:
    while _OPENED:
        store = _OPENED.pop()
        try:
            store.close()
        except Exception as e:  # noqa: BLE001 - closing must not mask the exit code
            log.warning("could not close the store: %s", e)


def _print_built(store: Store) -> None:
    """The one-time line of the open that built store.db from the markdown files."""
    if store.built_from_files is not None:
        items, lines = store.built_from_files
        print(f"store: built store.db from {items} items, {lines} ledger lines", flush=True)


def expire_noise(store: Store, cfg: Config, now: _dt.datetime | None = None) -> list[str]:
    """Serve's sweep: waker cards with no refs unchanged for ``waker.card_max_age_days``
    and needs-owner alerts not re-raised for ``alert_expire_days`` are dropped, each with a ledger note (0 = off)."""
    from dragonos.waker import cards as waker_cards   # the waker's card rules (no model, no network)
    now = now or _dt.datetime.now(_dt.timezone.utc)
    lines = waker_cards.age_out(store, cfg.waker.card_max_age_days, now)
    lines += [f"alert {i} dropped: not re-raised in {cfg.alert_expire_days} days"
              for i in release_noise_alerts(store, cfg.alert_expire_days, now)]
    return lines


class _StoreThread:
    """serve's store thread: the daily backup, then a sweep every ``cfg.sweep_seconds``; after each sweep
    the sync cycle's commit pass and its import timer (``cycle``, when given). All are idempotent and none
    stops the thread."""

    def __init__(self, store: Store, cfg: Config, cycle: SyncCycle | None = None):
        self.store = store
        self.cfg = cfg
        self.cycle = cycle
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="dragonos-sweep", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = STOP_TIMEOUT) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        try:
            while True:
                try:
                    backup(self.store, self.cfg.backup_keep)
                except Exception as e:  # noqa: BLE001 - the next pass tries again
                    log.warning("backup failed: %s", e)
                if self._stop.wait(max(1, self.cfg.sweep_seconds)):
                    return
                try:
                    self.store.sweep()   # never raises; guarded so a bug cannot end the thread
                except Exception as e:  # noqa: BLE001 - the next pass tries again
                    log.warning("sweep failed: %s", e)
                try:   # v0.15.0: every live alert carries Investigate and Ignore, whoever filed it
                    upgrade_alerts(self.store)
                    release_stale_alerts(self.store)
                except Exception as e:  # noqa: BLE001 - the next pass tries again
                    log.warning("alert options not upgraded: %s", e)
                try:   # alerts and waker cards that nothing would ever close age out
                    for line in expire_noise(self.store, self.cfg):
                        log.info("desk noise: %s", line)
                except Exception as e:  # noqa: BLE001 - the next pass tries again
                    log.warning("desk noise not expired: %s", e)
                if self.cycle is not None:
                    self.cycle.store_tick()    # neither raises
                    self.cycle.import_tick()
        finally:
            self.store.close()   # this thread's connection


def _cfg_path() -> Path:
    return cfgmod.default_config_path()


def _load() -> Config | None:
    path = _cfg_path()
    try:
        cfg = cfgmod.load(path)
        _clock.configure(cfg.timezone)   # R1: one process clock (brief date and hour, counts, backup name)
        return cfg
    except FileNotFoundError:
        print(f"no config at {path}; run 'dragonos init --root <dir>' first", file=sys.stderr)
    except ValueError as e:
        print(str(e), file=sys.stderr)
    return None


def cmd_init(args: argparse.Namespace) -> int:
    path = _cfg_path()
    roots = [Path(r).absolute() for r in args.root]
    try:
        cfg = cfgmod.load(path)
    except FileNotFoundError:
        cfg = Config(store=Path(args.store).absolute() if args.store
                     else cfgmod.default_store_path())
        if cfg.host_role == "laptop":   # Plan 5e: a new laptop config lists the laptop's capabilities:
            cfg.capabilities = list(cfg.surface.capability_words)   # v0.12.0: every word of its surface
        cfg.orchestrator = False   # a new config starts with the orchestrator off; turn it on in config.yml
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 1
    else:
        if args.store:
            cfg.store = Path(args.store).absolute()
    for r in roots:
        if r not in cfg.roots:
            cfg.roots.append(r)
    cfg.store.mkdir(parents=True, exist_ok=True)
    store = _open_store(cfg.store)
    write_gitignore(cfg.store)
    cfgmod.save(cfg, path)
    _init_vapid()
    bootstrap(store, cfg.roots, surface=cfg.surface)
    print(f"config: {path}")
    print(f"store: {cfg.store.as_posix()}")
    print(f"projects: {len(store.list_projects())}")
    return 0


def _init_vapid() -> None:
    """``init`` makes the VAPID key pair when the push extra is there; it never fails init."""
    if not pushmod.have_crypto():
        print(f"push: extra not installed ({pushmod.INSTALL_HINT})")
        return
    path = pushmod.vapid_path()
    try:
        _, created = pushmod.make_keys(path)
    except (pushmod.PushUnavailable, OSError) as e:
        print(f"push: no keys ({type(e).__name__})", file=sys.stderr)
        return
    print(f"vapid: {'created' if created else 'kept'} {path}")


def cmd_scan(args: argparse.Namespace) -> int:
    cfg = _load()
    if cfg is None:
        return 1
    created = bootstrap(_open_store(cfg.store), cfg.roots, surface=cfg.surface)
    print("new:")
    for p in created:
        print(p.slug)
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    cfg = _load()
    if cfg is None:
        return 1
    store = _open_store(cfg.store)
    report = None
    try:
        report = run_import(store, cfg)
    finally:
        found = report.found if report is not None else [f for f, _ in find_queues(store, cfg.host_role,
                                                                                    surface=cfg.surface)]
        cfg.queues = [f.absolute() for f in found]
        cfgmod.save(cfg, _cfg_path())
    for line in report.errors:
        print(f"error: {line}", file=sys.stderr)
    for line in report.lines:
        print(line)
    for line in report.adapter_lines:
        print(line, file=sys.stderr if line.startswith("error: ") else sys.stdout)
    failed = len(report.errors)
    print(f"files: {len(report.found)} new: {report.new} updated: {report.updated} "
          f"projected: {report.projected}" + (f" errors: {failed}" if failed else ""))
    return 1 if failed or report.adapters_failed else 0


def surface_line(surface) -> str:
    """``surface: defaults`` or ``surface: config (<n> capability words, <m> card classes)`` (spec G2)."""
    if surface.is_default:
        return "surface: defaults"
    return (f"surface: config ({len(surface.capability_words)} capability words, "
            f"{len(surface.card_classes)} card classes)")


def cmd_status(args: argparse.Namespace) -> int:
    cfg = _load()
    if cfg is None:
        return 1
    store = _open_store(cfg.store)
    _print_built(store)
    items = store.list_items()
    projects = store.list_projects()
    print(f"items: {len(items)}")
    counts: dict[str, int] = {}
    for it in items:
        counts[it.state] = counts.get(it.state, 0) + 1
    for state in sorted(STATES):
        if counts.get(state):
            print(f"  {state}: {counts[state]}")
    print(f"projects: {len(projects)}")
    print(f"fts5: {'yes' if fts5_available(store.conn) else 'no'}")
    print(pushmod.status_line(pushmod.vapid_path(), PushStore(push_default_path())))
    print(surface_line(cfg.surface))
    for line in _usage_lines(store, cfg):   # v0.12.0 D6
        print(line)
    if cfg.adapters:
        from dragonos.adapters.plugin import load_adapters, status_lines
        # `dragonos import` reports the ones that do not load; the planner flag as serve and import pass it (v0.18.0)
        adapters, _ = load_adapters(cfg.adapters, planner=cfg.planner.enabled)
        for line in status_lines(adapters):
            print(line)
    print(f"errors: {len(store.errors)}")
    for path, reason in store.errors:
        print(f"  {Path(path).as_posix()}: {reason}")
    print("ledger:")
    for line in store.ledger_tail(10):
        print(f"  {line}")
    return 1 if store.errors else 0


def _devices_path() -> Path:
    """``devices.yml`` beside config.yml: the config directory, never the store."""
    return cfgmod.config_dir() / "devices.yml"


def _install_redaction() -> None:
    """Every root handler, the dragonos logger's handlers and the no-handler fallback
    redact ``?token=`` and Bearer values; installing twice adds no second filter."""
    handlers = [*logging.getLogger().handlers, *logging.getLogger("dragonos").handlers]
    if logging.lastResort is not None:
        handlers.append(logging.lastResort)
    for handler in handlers:
        if not any(isinstance(f, RedactFilter) for f in handler.filters):
            handler.addFilter(RedactFilter())


class _StderrHandler(logging.StreamHandler):
    """Writes to whatever ``sys.stderr`` is at emit time (as ``logging.lastResort`` does)."""

    def __init__(self) -> None:
        super().__init__()

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, value) -> None:
        pass


SERVE_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
STOP_SIGNALS = ("SIGTERM", "SIGBREAK")   # Ctrl-C's path too; SIGBREAK exists on Windows only


def _serve_log() -> tuple[logging.Handler, int]:
    """serve's INFO lines (``events: ... connected``, ``voice: ...``) on stderr, redacted. Returns the
    handler and the logger's old level, for ``_unserve_log``."""
    handler = _StderrHandler()
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter(SERVE_LOG_FORMAT))
    handler.addFilter(RedactFilter())
    logger = logging.getLogger("dragonos")
    level = logger.level
    logger.addHandler(handler)
    if logger.getEffectiveLevel() > logging.INFO:
        logger.setLevel(logging.INFO)
    return handler, level


def _unserve_log(handler: logging.Handler, level: int) -> None:
    logger = logging.getLogger("dragonos")
    logger.removeHandler(handler)
    logger.setLevel(level)


def _stop_signals() -> tuple[dict, list]:
    """SIGTERM and SIGBREAK raise KeyboardInterrupt once, so they take Ctrl-C's path (engine.close()
    commits held answers). Returns the old handlers (for ``_restore_signals``) and the stop flag: once it
    is non-empty a signal does nothing (serve is already stopping). A hard kill (Stop-Process, kill -9,
    closing the console window) still skips the shutdown."""
    def stop(signum, frame):
        if not stopping:
            stopping.append(signum)
            raise KeyboardInterrupt

    stopping: list = []
    old: dict = {}
    for name in STOP_SIGNALS:
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            old[sig] = signal.signal(sig, stop)
        except (ValueError, OSError):   # not the main thread, or not settable here
            pass
    return old, stopping


def _restore_signals(old: dict) -> None:
    for sig, handler in old.items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError, TypeError):
            pass


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = _load()
    if cfg is None:
        return 1
    if args.port is not None:
        cfg.port = args.port
    try:
        warning = check_bind_host(cfg.host)
    except BindRefused as e:
        print(f"{e}; set host in {_cfg_path()}", file=sys.stderr)
        return 2
    if warning:
        print(f"warning: {warning}", file=sys.stderr, flush=True)
    handler, level = _serve_log()
    _install_redaction()
    try:
        return _serve(cfg)
    finally:
        _unserve_log(handler, level)


def _talks(cfg: Config):
    """The TV's talks: a long-lived stream process, falling back to one ``claude -p`` per turn."""
    from dragonos.voice.converse import Talks
    from dragonos.voice.talk import Conversation, StreamConversation
    binary, model = cfg.claude_cli or "claude", cfg.voice.talk_model
    return Talks(stream_factory=lambda seed: StreamConversation(seed, binary=binary, model=model),
                 conversation_factory=lambda seed: Conversation(seed=seed, binary=binary, model=model))


def _push_sender(cfg: Config, store: Store, pushes: PushStore
                 ) -> tuple[pushmod.VapidKeys | None, pushmod.PushSender | None, str]:
    """``(keys, sender, line)`` for serve: the sender (not started) and the VAPID keys when
    pywebpush and a readable vapid.json are there, else None and the status text saying why."""
    if not pushmod.have_webpush():
        return None, None, "push: extra not installed"
    keys = pushmod.load_keys(pushmod.vapid_path())
    if keys is None:
        return None, None, "push: no keys (dragonos push keys)"
    try:
        deliver = pushmod.webpush_deliver(keys, cfg.push_subject)
    except ImportError:   # a broken pywebpush install: push is off, the desk serves on
        return None, None, "push: extra not installed"
    sender = pushmod.PushSender(store, pushes, deliver=deliver, quiet_hours=cfg.quiet_hours,
                                timezone=cfg.timezone, public_url=cfg.public_url)
    return keys, sender, pushmod.on_line(pushes)


def _serve(cfg: Config) -> int:
    from dragonos.adapters.followup import FollowUps
    from dragonos.adapters.plugin import answer_hooks, load_adapters
    from dragonos.desk.bridge_v1 import BridgeV1
    from dragonos.desk.events import EventHub
    from dragonos.desk.server import make_server
    from dragonos.desk.sessions import Sessions
    from dragonos.lanes.dragon import ensure_dragon
    from dragonos.voice.engine import VoiceEngine
    from dragonos.voice.speech import make_speaker, make_transcriber, silent_reason

    _clock.configure(cfg.timezone)   # also for a caller that built cfg without _load
    store = _open_store(cfg.store)
    _print_built(store)
    # One HostLinks: the runner wakes the laptop's work long-poll with it, the desk records its polls.
    runner = Runner(store, cfg, hosts=HostLinks())
    # Bind before the runner thread starts: start_thread marks this host's live lanes stale,
    # which must never happen to a first serve's lanes when this one cannot take the port.
    hub = EventHub()
    # The TV's engine shares the hub and the desk lock; its state (set-aside lists) lives beside
    # config.yml, never in the store. Piper and whisper when configured, else silent / no transcriber.
    # Talk (4c): one warm claude process at most, under the owner's subscription login (talk.child_env()
    # strips every API key variable); closed after the engine.
    talks = _talks(cfg) if cfg.voice.talk else None
    # Owner adapters (config adapters:): their answer hooks run inside answer_item on the desk and the TV;
    # one that does not load is a warning and the desk serves on. An adapter's follow_up (Plan 5a) runs on
    # its FollowUps worker after the answering caller lets go of the desk lock (the gate).
    adapters, adapter_errors = load_adapters(cfg.adapters)
    desk_lock = threading.Lock()
    followups = FollowUps(store, gate=desk_lock)
    hooks = answer_hooks(adapters, followups)
    if cfg.waker.enabled:   # v0.14.0: an answer on a waker card touches its wake flag; off = hooks unchanged
        from dragonos.waker.hook import add_answer_hook
        hooks = add_answer_hook(cfg, hooks)
    engine = VoiceEngine(store, hub, cfg.voice, desk_lock=desk_lock, runner=runner,
                         speaker=make_speaker(cfg.voice), transcriber=make_transcriber(cfg.voice),
                         state_dir=_cfg_path().parent, talks=talks, answer_hooks=hooks,
                         quiet_hours=cfg.quiet_hours, capability_words=cfg.surface.capability_words)
    # /v1 (the laptop bridge) shares the hub, the desk lock, the device registry and the sessions.
    devices = DeviceRegistry(_devices_path())
    bridge = BridgeV1(store, hub, devices, Sessions(devices), desk_lock=engine.desk_lock,
                      mcp_tools=cfg.voice.mcp_tools)
    # The box's git sync (git_commit) and import timer (import_minutes), on the store thread; the import
    # runs under the desk lock. Off on a laptop config.
    cycle = SyncCycle(store, cfg, engine.desk_lock)
    # Web Push (Plan 5b): one PushStore for the routes and the sender; a corrupt push.yml reads as
    # empty (one warning) and serve runs on. On only with pywebpush and a readable vapid.json.
    pushes = PushStore(push_default_path())
    keys, sender, push_line = _push_sender(cfg, store, pushes)
    if sender is not None:
        hub.add_listener(on_store_event=sender.on_store_event)
    try:
        server = _bind_with_retry(lambda: make_server(store, cfg, runner=runner, devices=devices, hub=hub,
                                                      engine=engine, bridge=bridge, answer_hooks=hooks,
                                                      sync_errors=cycle.errors,
                                                      brief_status=cycle.brief_status,
                                                      pushes=pushes, push_sender=sender,
                                                      push_key=keys.public if keys else None))
    except OSError as e:
        engine.close()
        if talks is not None:
            talks.close()
        followups.close()
        if e.errno in PORT_IN_USE or getattr(e, "winerror", None) in PORT_IN_USE:
            print(f"port {cfg.port} is already in use (another dragonos serve?)",
                  file=sys.stderr)
        else:
            print(f"cannot serve on {cfg.host}:{cfg.port}: {e}", file=sys.stderr)
        return 2
    # Follow-ups a stopped serve left unfinished (done, extra.pending set) are queued again; only once
    # this serve holds the port, so a second serve that cannot bind never merges or closes anything.
    followups.resume(adapters)
    store_thread = _StoreThread(store, cfg, cycle)
    watcher = DataVersionWatcher(store)
    old_signals, stopping = _stop_signals()
    try:
        runner.enable_gate()   # v0.13.2 Task 7: the git/gh shims and listeners for box-placed lanes and sessions
        ensure_dragon(runner)   # v0.13.0 G8: the pinned Dragon session, made once (host box)
        runner.start_thread(sweep=True)
        store_thread.start()
        watcher.start()
        hub.bind_bus(store.bus)
        if sender is not None:
            sender.start()   # seeds the needs-owner set it starts with: no push for those
        engine.start()
        bridge.start()   # /v1: drops laptop questions that expired, now and every 5 s
        host, port = server.server_address[:2]
        print(f"desk: http://{host}:{port}/", flush=True)
        print(f"lanes: host {cfg.host_role}, serving {', '.join(cfg.lane_hosts)}, "
              f"cli {cfg.claude_cli or 'bundled'}", flush=True)
        if cfg.orchestrator:
            print(f"orchestrator: every {cfg.tick_minutes} min, brief at {cfg.brief_hour}:00, "
                  f"idle ticks {cfg.idle_ticks}, tick ceiling {cfg.tick_ceiling}", flush=True)
        else:
            print("orchestrator: off", flush=True)
        reason = silent_reason(cfg.voice)
        print(f"voice: piper {Path(cfg.voice.piper_voice).name}" if reason is None
              else f"voice: silent ({reason})", flush=True)
        print(f"talk: {cfg.voice.talk_model}" if talks is not None else "talk: off", flush=True)
        print(push_line, flush=True)
        if adapters:
            print(f"adapters: {', '.join(a.spec.module for a in adapters)}", flush=True)
        for e in adapter_errors:
            print(f"warning: adapter {e.module} not loaded: {e.reason}", file=sys.stderr, flush=True)
        for var in API_KEY_VARS:
            if os.environ.get(var):
                print(f"warning: {var} is set; lanes would bill the API, not your subscription",
                      file=sys.stderr, flush=True)
        server.serve_forever()
    except KeyboardInterrupt:   # Ctrl-C, SIGTERM, SIGBREAK
        pass
    finally:
        stopping.append("shutdown")   # a signal now is not a second KeyboardInterrupt
        try:
            engine.close()   # before the runner and the hub: its last answers still reach both
            if talks is not None:
                talks.close()   # after the engine: no turn is queued any more
            bridge.close()   # wakes the /v1 long-polls; before hub.close()
            runner.shutdown()
            watcher.stop(STOP_TIMEOUT)
            store_thread.stop()
            hub.close()   # ends every /api/events stream so their threads finish
            server.server_close()
            if sender is not None:
                sender.close()   # after the HTTP server stops
            followups.close()   # after the HTTP server: no answer submits any more; drains its queue
        finally:
            _restore_signals(old_signals)
    return 0


def cmd_lanes(args: argparse.Namespace) -> int:
    """List lane records from the store; no runner thread, so live counts come from records."""
    cfg = _load()
    if cfg is None:
        return 1
    lanes = LaneStore(_open_store(cfg.store))
    records = lanes.list()
    for lane in records:
        line = (f"{lane.item_id}  {lane.state:8}  host={lane.host}  "
                f"session={lane.session_id or '-'}  turns={lane.turns}  "
                f"last={lane.last_activity or '-'}")
        if lane.pending is not None:
            line += f"  pending: {lane.pending.kind}"
        print(line)
    # A stale record (a serve that died) counts until the next serve marks it stopped.
    live = sum(1 for lane in records
               if lane.host == cfg.host_role and lane.state in ("running", "idle"))
    print(f"live: {live} of {cfg.max_lanes} (from records) · "
          f"starts today: {lanes.starts_today(cfg.host_role)} of {cfg.daily_starts} "
          f"({cfg.host_role})")
    return 0


def _orchestrator_lines_since(store: Store, events: queue.Queue,
                              count: int) -> tuple[list[str], int]:
    """The orchestrator's ledger lines written since ``events`` (a bus subscription taken
    before the tick) began: their events are counted, and that many of the newest
    ``ledger_for(orchestrator)`` rows are read (this process is the orchestrator's only
    writer while no desk runs). Returns (lines, new count)."""
    while True:
        try:
            event = events.get_nowait()
        except queue.Empty:
            break
        if event.kind == "ledger" and event.key == ORCHESTRATOR_ID:
            count += 1
    return (store.ledger_for(ORCHESTRATOR_ID, count) if count else []), count


def _tick_refusal(lines: list[str]) -> str | None:
    """The reason of the first "tick skipped:" / "tick failed:" note among new ledger lines."""
    for line in lines:
        if f" · {ORCHESTRATOR_ID} · " not in line:
            continue
        for marker in ("tick skipped:", "tick failed:"):
            at = line.find(marker)
            if at >= 0:
                return line[at:]
    return None


def _desk_running(cfg: Config) -> bool:
    """True when a desk may be answering /api/status on cfg's address (no proxy).

    A desk answers 200 with a JSON object that has a "store" key, or (it needs a session since
    Plan 5) 401 ``{"error": "hello first"}``; any other answer is some other program on the
    port, not a desk. The probe fails closed: a timeout (a busy desk)
    or a body that fills PROBE_CAP counts as a desk, so two runners never share a store."""
    import http.client
    import json
    import urllib.error
    import urllib.request
    host = cfg.host if cfg.host not in ("", "0.0.0.0", "::") else "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{host}:{cfg.port}/api/status",
                         timeout=PROBE_TIMEOUT) as response:
            if response.status != 200:
                return False
            raw = response.read(PROBE_CAP + 1)
    except TimeoutError:   # socket.timeout: connected, then no answer in time
        return True
    except urllib.error.HTTPError as e:
        # /api/status needs a session (Plan 5): a desk answers this cookie-less probe 401 "hello first".
        if e.code != 401:
            return False
        try:
            raw = e.read(PROBE_CAP + 1)
        except TimeoutError:
            return True
        except (OSError, http.client.HTTPException):
            return False
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            return False
        return isinstance(body, dict) and body.get("error") == "hello first"
    except urllib.error.URLError:
        # Refused or unreachable, or a timeout while connecting: no listener. (Windows
        # retries a refused loopback connect for about 2 s, so a closed port can surface
        # as a connect timeout; it must not read as a desk.)
        return False
    except (OSError, ValueError, http.client.HTTPException):   # reset, not HTTP, bad URL
        return False
    if len(raw) > PROBE_CAP:
        return True
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:   # not UTF-8 or not JSON
        return False
    return isinstance(body, dict) and "store" in body


def cmd_playbook(args: argparse.Namespace) -> int:
    """``playbook status|upgrade [--replace]``: the orchestrator's CLAUDE.md against the packaged skill."""
    from dragonos.orchestrator import playbook as pb
    cfg = _load()
    if cfg is None:
        return 1
    store = _open_store(cfg.store)
    if args.action == "status":
        state, version = pb.playbook_state(store, cfg.surface)
        if state == "behind":
            print(f"behind (v{version if version is not None else '?'} -> v{pb.PLAYBOOK_VERSION})")
        else:
            print(state)
        return 0
    print(pb.upgrade(store, cfg.surface, replace=args.replace, today=_local_today()))
    return 0


def cmd_claude_home(args: argparse.Namespace) -> int:
    """``claude-home init|sync|status`` (v0.13.0, spec G10/G17): the owner's Claude home on the laptop. ``init``
    writes the layout from the live files for review and never pushes; ``sync`` runs one push cycle (copy in,
    commit, pull, copy out, push); ``status`` prints the clone, its head, the last cycles and the desk line."""
    from dragonos.claudehome import layout
    from dragonos.claudehome.sync import ClaudeHome
    from dragonos.lanehost.main import laptop_areas, laptop_home_kw
    cfg = _load()
    if cfg is None:
        return 1
    ch = cfg.claude_home
    clone = Path(args.dest) if getattr(args, "dest", None) else cfgmod.claude_home_path(ch)
    if args.action == "init":
        root = Path(args.root) if args.root else cfg.sessions.laptop_root
        if root is None:
            print("claude-home init needs the projects root: --root <dir> or sessions.laptop_root in config",
                  file=sys.stderr)
            return 1
        try:
            written = layout.init(clone, memory_dir=layout.live_memory_dir(root), map_file=Path(root) / "CLAUDE.md",
                                  skills_dir=layout.claude_config_dir() / "skills", skills=ch.skills,
                                  skip=ch.skip_skills)
        except (layout.InitError, OSError) as e:
            print(f"claude-home init: {e}", file=sys.stderr)
            return 1
        print(f"wrote {len(written)} file(s) to {clone.as_posix()}")
        for line in layout.NEXT_STEPS:
            print(line.replace("<dest>", clone.as_posix()))
        return 0
    if not (clone / ".git").exists():
        print(f"no Claude home clone at {clone.as_posix()}; run 'dragonos claude-home init' first", file=sys.stderr)
        return 1
    # harden H5 (S-9): the laptop's set-aside of clone-side edits, as the lane host's (``claude_home_for``); Hubs
    # build Phase 8: agents/ is guarded (put back to HEAD each cycle, never committed or pushed from here)
    home = ClaudeHome(cfg, host="laptop", clone=clone, areas=laptop_areas(cfg), **laptop_home_kw())
    if args.action == "sync":
        # hook v3 I-1, as the lane host's: copy out only serve-accepted laptop-authored changes (V-9 own commits);
        # with no desk to ask, a cycle that pulled such a change fails and copies nothing out until one answers
        from dragonos.claudehome.sync import OWN_FILE
        client, _ = _desk_client(cfg, "claude-home sync")
        home.own_file = cfgmod.config_dir() / OWN_FILE
        home.accepted_fetch = client.accepted if client is not None else None
        res = home.push("sync from the command line")
        if not res.ok:
            print(f"claude-home sync failed: {res.error}", file=sys.stderr)
            return 1
        print(f"synced: head {res.head[:12]}, {len(res.changed)} file(s) in, {len(res.conflicts)} new conflict(s)")
        return 0
    state = home.state()
    print(f"clone: {clone.as_posix()}")
    print(f"head: {home.head()[:12] or '-'}")
    for action in ("pull", "push"):
        t = state.get(f"last_{action}")
        when = (_dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S") if isinstance(t, (int, float))
                else "never")
        ok = "" if t is None else (" ok" if state.get(f"last_{action}_ok") else " failed")
        print(f"last {action}: {when}{ok}")
    print(f"conflicts: {len(home.conflicts())}")
    for rel in home.conflicts():
        print(f"  {rel}")
    if state.get("error"):
        print(f"memory: sync failed ({state['error']})")
    return 0


def cmd_wake(args: argparse.Namespace) -> int:
    """``wake [--force] [--dry-run]`` (v0.14.0): one Dragon waker pass; off by default (one line, exit 0)."""
    from dragonos.waker.wake import wake
    cfg = _load()
    if cfg is None:
        return 1
    return wake(cfg, force=args.force, dry_run=args.dry_run)


def cmd_waker(args: argparse.Namespace) -> int:
    """``waker status|resume`` (v0.14.0): the waker's state, or clear its pause by hand."""
    from dragonos.waker.wake import resume, run_project, status
    cfg = _load()
    if cfg is None:
        return 1
    if args.action == "run-project":
        return run_project(cfg, args.item_id, now_run=args.now)
    return resume(cfg) if args.action == "resume" else status(cfg)


def cmd_investigate(args: argparse.Namespace) -> int:
    """``investigate [--status]`` (v0.15.0): one investigator pass over the queued alerts (off unless
    investigate.enabled; dragon-investigate.path and .timer run it), or its status."""
    from dragonos.investigate.run import investigate, status
    cfg = _load()
    if cfg is None:
        return 1
    return status(cfg) if args.status else investigate(cfg)


def cmd_recipes(args: argparse.Namespace) -> int:
    """``recipes list|check`` (v0.12.0 D7): the TV new-task recipes in ``<store>/recipes/``. ``check`` exits 1
    on a problem (bad front matter, unknown slot, a say used twice, an unknown needs word)."""
    from dragonos import recipes as rc
    cfg = _load()
    if cfg is None:
        return 1
    where = rc.recipes_dir(cfg.store)
    if args.action == "check":
        problems = rc.check(cfg.store, cfg.surface.capability_words)
        for line in problems:
            print(line)
        if problems:
            return 1
        found, _ = rc.load(cfg.store)
        print(f"ok: {len(found)} recipe{'' if len(found) == 1 else 's'} in {where}")
        return 0
    found, problems = rc.load(cfg.store)
    if not found:
        print(f"no recipes in {where}")
    for r in found:
        parts = [f"{r.slug}: {r.name}", "say: " + ", ".join(r.say), f"project: {r.project or '(from the detail)'}"]
        if r.needs:
            parts.append("needs: " + ", ".join(r.needs))
        if r.done_when:
            parts.append(f"done when: {len(r.done_when)}")
        print(" · ".join(parts))
    for line in problems:
        print(f"skipped {line}", file=sys.stderr)
    return 0


def cmd_tick(args: argparse.Namespace) -> int:
    """Run one orchestrator tick in the foreground, without the desk."""
    cfg = _load()
    if cfg is None:
        return 1
    if _desk_running(cfg):
        # Two runners on one store would race on the orchestrator lane.
        print(f"desk is running on {cfg.host}:{cfg.port}; use Tick now in the desk",
              file=sys.stderr)
        return 1
    cfg.orchestrator = True   # this command exists to tick it, whatever the config says
    store = _open_store(cfg.store)
    runner = Runner(store, cfg)
    events = store.bus.subscribe()
    seen = 0
    try:
        runner.start_thread()
        before = runner.orchestrator_view().get("last_tick")
        runner.tick_now()
        deadline = time.monotonic() + TICK_WAIT
        ran = False
        while True:
            view = runner.orchestrator_view()
            if view.get("last_tick") != before:
                print(view.get("last_summary") or "tick finished (no summary)")
                return 0
            state = view.get("state")
            if state == "running":
                ran = True
            elif ran:
                tail = runner.lanes.transcript(ORCHESTRATOR_ID, limit=1)
                if state == "idle" and tail and tail[-1].get("kind") == "result":
                    print(view.get("last_summary") or "tick finished (no summary)")
                    return 0
                if state == "stopped":
                    note = tail[-1].get("text") if tail else ""
                    print(f"tick failed: lane stopped{': ' + note if note else ''}")
                    return 1
            lines, seen = _orchestrator_lines_since(store, events, seen)
            refusal = _tick_refusal(lines)
            if refusal is not None and state != "running":
                print(refusal)
                return 1
            if time.monotonic() >= deadline:
                print(f"tick did not finish within {TICK_WAIT // 60} min", file=sys.stderr)
                return 1
            time.sleep(TICK_POLL)
    except KeyboardInterrupt:
        return 1
    finally:
        runner.shutdown()
        store.bus.unsubscribe(events)


def cmd_brief(args: argparse.Namespace) -> int:
    """Render the brief from the store alone: no session, no runner."""
    cfg = _load()
    if cfg is None:
        return 1
    store = _open_store(cfg.store)
    date = args.date or _local_today()
    from dragonos.merge_cards import check_before_brief   # the merge-card rule first; never raises
    check_before_brief(store, cfg)
    try:
        path = write_brief(store, LaneStore(store), date, note=args.note or "")
    except ValueError as e:
        print(f"invalid date {date!r}: {e}", file=sys.stderr)
        return 1
    print(path.as_posix())
    return 0


def _migrate_differences(store: Store) -> tuple[list[str], int, int]:
    """(differences, items, ledger lines): every row's ``dumps`` against its file's bytes,
    item files with no row, and ``ledger.md`` against the ledger rows' ``line`` column.
    Blank ledger.md lines are not rows (the first-open build skips them); a
    ``.conflict-*`` copy is the owner's to merge, never a difference. Row-only (laptop) items
    have no file; a stray file naming one is ignored by the sweep, so it is no difference."""
    differences: list[str] = []
    rows = sorted(store.list_items(), key=lambda i: i.id)
    ids = {item.id for item in rows}
    row_only = {item.id for item in rows if item.source in ROW_ONLY_SOURCES}
    for item in rows:
        if item.id in row_only:
            continue
        path = store.items_dir / f"{item.id}.md"
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            differences.append(f"{item.id}: items/{path.name} is missing")
            continue
        except OSError as e:
            differences.append(f"{item.id}: items/{path.name} unreadable: {e}")
            continue
        if data != dumps(item).encode("utf-8"):
            differences.append(f"{item.id}: items/{path.name} differs from its row")
    for path in sorted(store.items_dir.glob("*.md")):
        if (CONFLICT_SUFFIX not in path.name and path.stem not in ids
                and not is_row_only_file(path)):
            differences.append(f"{path.stem}: items/{path.name} has no row")
    lines = store.ledger_tail(sys.maxsize)
    try:
        text = store.ledger_path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        differences.append(f"ledger.md: unreadable: {e}")
    else:
        if [ln for ln in text.splitlines() if ln.strip()] != lines:
            differences.append(f"ledger.md: differs from the {len(lines)} ledger rows")
    return differences, len(rows), len(lines)


def cmd_migrate(args: argparse.Namespace) -> int:
    """``migrate --check``: are the markdown projections exactly the database?"""
    if not args.check:
        print("the store migrates on first open; --check compares the projections "
              "with store.db", file=sys.stderr)
        return 2
    cfg = _load()
    if cfg is None:
        return 1
    store = _track(Store(cfg.store))   # no sweep: an owner edit must show as a difference
    _print_built(store)
    differences, items, lines = _migrate_differences(store)
    for line in differences:
        print(f"differs: {line}")
    if differences:
        print(f"store: {len(differences)} projection(s) differ from store.db")
        print("run dragonos status to import owner edits, then check again")
        return 1
    print(f"store: projections match {items} items, {lines} ledger lines")
    return 0


def _refuse_while_desk(cfg: Config, what: str) -> bool:
    """True (and a line on stderr) when a desk runs on cfg's address: ``what`` must wait."""
    if not _desk_running(cfg):
        return False
    print(f"desk is running on {cfg.host}:{cfg.port}; stop it before {what}", file=sys.stderr)
    return True


def cmd_backup(args: argparse.Namespace) -> int:
    """``backup``: today's snapshot now, replacing one written earlier today."""
    cfg = _load()
    if cfg is None:
        return 1
    if _refuse_while_desk(cfg, "a backup"):
        return 2
    path = backup(_open_store(cfg.store), cfg.backup_keep, force=True)
    print(f"backup: {path.as_posix()}")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """``export --out <tar>``: the store, devices and passcode in one tar for import-store."""
    from dragonos.store.transfer import TransferError, export_store
    cfg = _load()
    if cfg is None:
        return 1
    if _refuse_while_desk(cfg, "an export"):
        return 2
    out = Path(args.out).absolute()
    try:
        manifest = export_store(cfg, out)
    except TransferError as e:
        print(f"export: {e}", file=sys.stderr)
        return 1
    print(f"export: {out.as_posix()}")
    print(" ".join(f"{k} {manifest[k]}" for k in ("items", "ledger", "projects", "devices")))
    live = [lane.item_id for lane in LaneStore(_open_store(cfg.store)).list()
            if lane.state in ("running", "idle")]
    if live:
        print(f"lanes not stopped: {', '.join(live)}")
    return 0


def cmd_import_store(args: argparse.Namespace) -> int:
    """``import-store <tar>``: unpack an export into this host's empty store."""
    from dragonos.store.transfer import COUNTS, TransferError, import_store
    cfg = _load()
    if cfg is None:
        return 1
    if _refuse_while_desk(cfg, "an import"):
        return 2
    try:
        result = import_store(cfg, Path(args.tar), rekind_laptop=args.rekind_laptop,
                              replace_devices=args.replace_devices)
    except TransferError as e:
        print(f"import-store: {e}", file=sys.stderr)
        return 2
    differs = False
    for key in COUNTS:
        want, got = result["manifest"].get(key), result["store"][key]
        differs = differs or want != got
        print(f"manifest {key} {want} store {got}")
    print(f"relativized: {result['relativized']}")
    for item_id in result["imported"]:
        print(f"imported owner edit: {item_id}")
    for item_id in result["conflicts"]:
        print(f"edit conflict: {item_id} (row kept; the edited file is "
              f"items/{item_id}.md.conflict-*)")
    for name, reason in result["sweep_errors"]:
        print(f"sweep: {name}: {reason}")
    for line in result["differences"]:
        print(f"differs: {line}")
    print(f"check {result['check']}")
    return 1 if differs or result["check"] else 0


def cmd_projects(args: argparse.Namespace) -> int:
    """``projects list|set-host|set-placement|set-path|set-usage-ceiling``: which host each project lives
    on, how its lanes are placed, where, and its daily usage ceiling (API-equivalent)."""
    from dragonos.store.projects import pure_path
    cfg = _load()
    if cfg is None:
        return 1
    store = _open_store(cfg.store)
    if args.action == "list":
        for p in store.list_projects():
            paths = " ".join(f"{role}={d}" for role, d in (p.paths or {}).items()) or "-"
            print(f"{p.slug}  {p.host}  {p.placement}  {paths}")
        return 0
    if args.action in ("set-host", "set-placement"):
        if args.all == bool(args.slugs):
            print(f"projects {args.action}: give --all or project slugs (not both)", file=sys.stderr)
            return 2
        known = {p.slug: p for p in store.list_projects()}
        missing = [s for s in args.slugs if s not in known]
        if missing:
            print(f"unknown project: {', '.join(missing)}", file=sys.stderr)
            return 1
        for slug in (sorted(known) if args.all else args.slugs):
            project = known[slug]
            if args.action == "set-host":
                project.host = args.host
                print(f"{slug}: host {args.host}")
            else:
                project.placement = args.placement
                print(f"{slug}: placement {args.placement}")
            store.save_project(project)
        return 0
    try:
        project = store.get_project(args.slug)
    except KeyError:
        print(f"unknown project: {args.slug}", file=sys.stderr)
        return 1
    if args.action == "set-usage-ceiling":
        return _set_usage_ceiling(store, project, args.usd, cfg)
    directory = pure_path(args.dir).as_posix()
    project.paths = {**(project.paths or {}), args.host: directory}
    store.save_project(project)
    print(f"{project.slug}: {args.host}={directory}")
    return 0


def _set_usage_ceiling(store: Store, project, raw: str, cfg: Config) -> int:
    """v0.12.0 D6: ``projects set-usage-ceiling <slug> <usd|unset>``: the project's usage ceiling per
    local day (API-equivalent USD); 0 = off; ``unset`` removes it (the host default applies)."""
    import math
    if raw.strip().lower() == "unset":
        project.usage_ceiling_day = None
        store.save_project(project)
        default = f"${cfg.usage_ceiling_day:.2f}" if cfg.usage_ceiling_day > 0 else "off"
        print(f"{project.slug}: usage ceiling (API-equivalent) unset (host default: {default})")
        return 0
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not math.isfinite(value) or value < 0:
        print("usage ceiling must be a number >= 0 (USD) or unset", file=sys.stderr)
        return 2
    project.usage_ceiling_day = value
    store.save_project(project)
    shown = f"${value:.2f} per day" if value > 0 else "off"
    print(f"{project.slug}: usage ceiling (API-equivalent) {shown}")
    return 0


def _usage_lines(store: Store, cfg: Config) -> list[str]:
    """v0.12.0 D6: one ``usage (API-equivalent)`` line per project with lanes today (a figure in
    today's usage file, or a lane started today), by slug."""
    from dragonos.lanes.records import ceiling_for, usage_line
    from dragonos.lanes.runner import _local_date
    lanes = LaneStore(store)
    rows = lanes.usage_all_today()
    slugs = set(rows)
    today = _local_today()
    for lane in lanes.list():
        if lane.item_id == ORCHESTRATOR_ID or _local_date(lane.started) != today:
            continue
        try:
            project = store.get(lane.item_id).project
        except KeyError:
            continue
        if project:
            slugs.add(project)
    out = []
    for slug in sorted(slugs):
        try:
            project = store.get_project(slug)
        except KeyError:
            project = None
        row = rows.get(slug) or {"usd": 0.0, "results": 0, "unknown": 0}
        out.append(usage_line(slug, row["usd"], row["results"], row["unknown"],
                              ceiling_for(project, cfg)))
    return out


NOTE_PREFIXES = (("done:", "done"), ("next:", "next"), ("open:", "open"))


def _parse_note(text: str) -> dict[str, str]:
    """``--note`` text as done/next/open: all of it is ``next``, unless lines start ``Done:``,
    ``Next:`` or ``Open:`` (any case); each such line starts its field, later lines continue it."""
    lines = text.splitlines()
    if not any(line.lstrip().lower().startswith(p) for line in lines for p, _ in NOTE_PREFIXES):
        return {"done": "", "next": text.strip(), "open": ""}
    fields: dict[str, list[str]] = {"done": [], "next": [], "open": []}
    current = "next"
    for line in lines:
        low = line.lstrip().lower()
        for prefix, key in NOTE_PREFIXES:
            if low.startswith(prefix):
                current, line = key, line.lstrip()[len(prefix):]
                break
        fields[current].append(line.strip())
    return {k: "\n".join(v).strip() for k, v in fields.items()}


def _here_branch_head() -> tuple[str, str]:
    """The current directory's branch ("" when detached or not a git checkout) and HEAD."""
    from dragonos.lanes import branch
    cwd = Path.cwd().as_posix()
    try:
        name = branch._current(branch._run, cwd)
        head = branch.head(cwd)
    except branch.BranchError:
        return "", ""
    return ("" if name == "HEAD" else name), head


def _desk_client(cfg: Config, what: str):
    """``(BoxClient, 0)`` on the laptop (desk_url set), ``(None, 0)`` on the box. A laptop without
    its token file is ``(None, 2)``, printed here; the token is never printed."""
    if not cfg.desk_url:
        return None, 0
    token_file = _laptop_token_file(cfg)
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        token = ""
    if not token:
        print(f"{what}: laptop_token_file {token_file} is missing or empty; "
              "save it with: dragonos lane-host --save-token", file=sys.stderr)
        return None, 2
    from dragonos.lanehost import client as box_client
    return box_client.BoxClient(cfg.desk_url, token), 0


def _desk_call(what: str, fn) -> tuple[object, int]:
    from dragonos.lanehost.client import BoxError, BoxRefused
    try:
        return fn(), 0
    except BoxRefused as e:
        error = e.body.get("error") if isinstance(e.body, dict) else e.body
        print(f"{what}: the desk refused ({e.status}): {error}", file=sys.stderr)
    except BoxError as e:
        print(f"{what}: {e}", file=sys.stderr)
    return None, 1


def cmd_handoff(args: argparse.Namespace) -> int:
    """``handoff <id> --to <role> | --unpin`` moves an item's lane to the other host; ``handoff --note``
    leaves the owner's own handoff note. A ``--to``/``--unpin`` is a request the serving desk finishes on
    its next lane tick: on the laptop (desk_url) the desk writes it (202), on the box the store (R11)."""
    cfg = _load()
    if cfg is None:
        return 1
    if args.note is not None:
        return _handoff_note(cfg, args)
    if not args.item_id or (args.to is None) == (not args.unpin) or args.item:
        print("handoff: give an item id and one of --to <host> or --unpin", file=sys.stderr)
        return 2
    client, code = _desk_client(cfg, "handoff")
    if code:
        return code
    if client is not None:
        kw = {"unpin": True} if args.unpin else {"to": args.to}
        result, code = _desk_call("handoff", lambda: client.handoff(args.item_id, **kw))
        if code:
            return code
        # 202 {"requested": ...}: the desk's lane tick finishes the move, as on the box.
        print(f"handoff requested: {args.item_id} -> {args.to or 'unpin'}; "
              "the desk moves it within a tick")
        return 0
    roles = list(dict.fromkeys(cfg.lane_hosts + cfg.remote_lane_hosts))
    if args.to is not None and args.to not in roles:
        print(f"handoff: {args.to} is not a lane host here ({', '.join(roles)})", file=sys.stderr)
        return 2
    from dragonos.store.store import _now
    store = _open_store(cfg.store)
    request = {"to": args.to, "unpin": bool(args.unpin), "at": _now(), "by": "cli"}
    try:
        store.set_extra(args.item_id, {"handoff_request": request}, by="owner")
    except KeyError:
        print(f"unknown item: {args.item_id}", file=sys.stderr)
        return 1
    print(f"handoff requested: {args.item_id} -> {args.to or 'unpin'}; "
          "the desk moves it within a tick")
    return 0


def _handoff_note(cfg: Config, args: argparse.Namespace) -> int:
    if args.to is not None or args.unpin or (args.item_id and args.item):
        print("handoff --note: give only the note and --item", file=sys.stderr)
        return 2
    branch_name, head = _here_branch_head()
    item_id = args.item or args.item_id
    if not item_id and branch_name.startswith("dragon/") and branch_name != "dragon/":
        item_id = branch_name[len("dragon/"):]
    if not item_id:
        print("handoff --note: not on a dragon/<item-id> branch; give --item", file=sys.stderr)
        return 2
    note = {**_parse_note(args.note), "branch": branch_name, "head": head}
    client, code = _desk_client(cfg, "handoff --note")
    if code:
        return code
    if client is not None:
        _, code = _desk_call("handoff --note", lambda: client.handoff(item_id, note=note))
        if code:
            return code
    else:
        from dragonos.store.store import _now
        store = _open_store(cfg.store)
        record = {"branch": branch_name, "head": head, "host_from": cfg.host_role,
                  "written": _now(), "done": note["done"], "next": note["next"],
                  "open": note["open"]}
        try:
            store.set_extra(item_id, {"handoff": record}, by="owner")
        except KeyError:
            print(f"unknown item: {item_id}", file=sys.stderr)
            return 1
    print(f"handoff note saved: {item_id}")
    return 0


def cmd_attach(args: argparse.Namespace) -> int:
    """v0.16.0 ``attach <item-id> <file> [--alt --caption --role]``: put an image on an item's card. On the box the
    store directly (one ledger line); on the laptop (desk_url) through ``POST /api/items/<id>/images``."""
    from dragonos import images
    cfg = _load()
    if cfg is None:
        return 1
    try:
        data = Path(args.file).read_bytes()
    except OSError as e:
        print(f"attach: cannot read {args.file}: {e.strerror or e}", file=sys.stderr)
        return 2
    try:
        images.check_role(args.role)
        images.prepare(data)   # refused here, before any call or write
    except images.ImageError as e:
        print(f"attach: {e}", file=sys.stderr)
        return 2
    client, code = _desk_client(cfg, "attach")
    if code:
        return code
    if client is not None:
        result, code = _desk_call("attach", lambda: client.attach_image(
            args.item_id, data, alt=args.alt, caption=args.caption, role=args.role))
        if code:
            return code
        entry, changed = result["image"], result["changed"]
    else:
        store = _open_store(cfg.store)
        try:
            entry, changed = images.attach(store, args.item_id, data, alt=args.alt, caption=args.caption,
                                           role=args.role, by="owner")
        except KeyError:
            print(f"unknown item: {args.item_id}", file=sys.stderr)
            return 1
        except images.ImageError as e:
            print(f"attach: {e}", file=sys.stderr)
            return 2
    what = "attached" if changed else "already there"
    print(f"image {what}: {args.item_id} {entry.get('role') or 'image'} {entry['id']} "
          f"({entry['type']}, {entry['width']}x{entry['height']})")
    return 0


def cmd_device(args: argparse.Namespace) -> int:
    """``device add|revoke|list``: named device tokens in ``<config dir>/devices.yml``."""
    registry = DeviceRegistry(_devices_path())
    try:
        if args.action == "add":
            token = registry.add(args.name, args.kind, args.role or "", dragon=bool(getattr(args, "dragon", False)),
                                 hub=getattr(args, "hub", None) or "")
            if args.kind == "bridge":
                path = cfgmod.config_dir() / "bridge-token"
                write_private(path, token)
                print(f"token saved to {path} (the bridge daemon reads it)")
                print("shown once: never")
                return 0
            print(f"token: {token}")
            if args.kind == "laptop" or args.role == "laptop":
                print("save it on the laptop with: dragonos lane-host --save-token")
            elif args.kind == "host" and getattr(args, "dragon", False):   # harden H3 (D2): the Dragon host
                print("save it as the Dragon host's host_token_file, as the Dragon uid: "
                      "dragonos session-host --save-token")
            elif args.kind == "host":   # role box: the box session host reads it from its host_token_file
                print("save it as the box session host's host_token_file (default: host-token beside "
                      "config.yml)")
            elif args.kind == "hook":   # v0.14.0: the live-session hook (deploy/hooks/dragon-live-hook.py)
                print("save it in the file DRAGON_LIVE_TOKEN_FILE names on that host (mode 600); "
                      "it may only POST /api/live-sessions")
            elif args.kind == "hub":   # Hubs Phase 9: the hub hook and dragon-hub-card (deploy/hooks)
                print(f"save it as the hub's hub-token (~/.dragonos/hubs/{args.hub}/hub-token of the sessions uid, "
                      "mode 400); it may post strip events and file, list and withdraw this hub's own cards")
            else:   # tv, phone, desk: the page to open on that device
                try:
                    cfg = cfgmod.load(_cfg_path())
                except (FileNotFoundError, ValueError):
                    cfg = Config(store=cfgmod.default_store_path())
                host = f"[{cfg.host}]" if ":" in cfg.host else cfg.host
                print(f"url: http://{host}:{cfg.port}/?mode={args.kind}&token={token}")
            print("shown once: store it now")
        elif args.action == "revoke":
            if not registry.revoke(args.name):
                print(f"no device {args.name}", file=sys.stderr)
                return 1
            print(f"revoked: {args.name}")
            dropped = PushStore(push_default_path()).drop_device(args.name)
            if dropped:
                print(f"push: dropped {dropped} subscription(s)")
        else:
            for device in registry.list():
                kind = (f"{device.kind} ({device.role}{', dragon' if device.dragon else ''})"
                        if device.kind == "host" else f"hub ({device.hub or 'no hub'})" if device.kind == "hub"
                        else device.kind)
                print(f"{device.name}  {kind}  {device.added}")
    except DeviceError as e:
        print(str(e), file=sys.stderr)
        return 1
    return 0


def _push_test(device: str) -> int:
    """``push test <device>``: one test push to each of ``device``'s subscriptions."""
    if not pushmod.have_webpush():
        print("push: extra not installed", file=sys.stderr)
        return 1
    keys = pushmod.load_keys(pushmod.vapid_path())
    if keys is None:
        print("push: no keys (dragonos push keys)", file=sys.stderr)
        return 1
    cfg = _load()
    if cfg is None:
        return 1
    subs = PushStore(push_default_path())
    targets = [(device, s) for s in subs.for_device(device)]
    if not targets:
        print(f"push: no subscription for {device}", file=sys.stderr)
        return 1
    try:
        deliver = pushmod.webpush_deliver(keys, cfg.push_subject)
    except ImportError:
        print("push: extra not installed", file=sys.stderr)
        return 1
    sender = pushmod.PushSender(None, subs, deliver=deliver, public_url=cfg.public_url)
    got = sender.send(pushmod.Notice(0, "", "Test from DragonOS",
                                     cfg.public_url.rstrip("/") + "/?mode=phone"), targets=targets)
    print(f"sent {got.sent}, removed {got.removed}, failed {got.failed}")
    return 0


def cmd_push(args: argparse.Namespace) -> int:
    """``push keys|list|test``: the VAPID key pair, the stored subscriptions (endpoint host only) and
    a test push to one device."""
    if args.action == "keys":
        path = pushmod.vapid_path()
        try:
            keys, created = pushmod.make_keys(path)
        except pushmod.PushUnavailable as e:
            print(str(e), file=sys.stderr)
            return 1
        except OSError as e:
            print(f"push: cannot write {path} ({type(e).__name__})", file=sys.stderr)
            return 1
        print(f"vapid: {'created' if created else 'kept'} {path}")
        print(f"public key: {keys.public}")
        return 0
    if args.action == "test":
        return _push_test(args.device)
    rows = PushStore(push_default_path()).listing()
    if not rows:
        print("no push subscriptions")
    for device, endpoint, added in rows:
        print(f"{device}  {urlsplit(endpoint).hostname or '?'}  {added}")
    return 0


def cmd_passcode(args: argparse.Namespace) -> int:
    """``passcode set|clear|status``: the TV's spoken passcode in ``<config dir>/passcode.json``."""
    import getpass

    from dragonos.voice import passcode
    path = passcode.default_path()
    if args.action == "status":
        print(passcode.status(path))
        return 0
    if args.action == "clear":
        print("passcode cleared; laptop prompts outside the voice list need the keyboard again"
              if passcode.clear_passcode(path) else "no passcode was set")
        return 0
    try:
        phrase = cfgmod.load(_cfg_path()).voice.phrase
    except FileNotFoundError:
        phrase = cfgmod.VoiceConfig().phrase
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    first = getpass.getpass("New passcode (spoken words; not shown): ")
    second = getpass.getpass("Say it again (type it again): ")
    if passcode.normalize_passcode(first) != passcode.normalize_passcode(second):
        print("error: the two entries differ; nothing changed", file=sys.stderr)
        return 1
    try:
        passcode.write_passcode(path, first, phrase)
    except passcode.PasscodeError as e:
        print(f"error: {e}; nothing changed", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"error: could not write {path}: {type(e).__name__}", file=sys.stderr)
        return 1
    print(f"passcode set in {path}; the server picks it up without a restart")
    return 0


def _bridge_settings(python: str | None) -> dict:
    """settings.example.json with ``<PY>`` and ``<HOOK>`` filled in as forward-slash absolute paths."""
    import json
    from importlib.resources import as_file, files

    base = files("dragonos.bridge")
    raw = base.joinpath("settings.example.json").read_text(encoding="utf-8")
    with as_file(base.joinpath("hooks", "dragonos_hook.py")) as hook:
        hook_path = Path(hook).resolve().as_posix()
    py = Path(python or sys.executable).resolve().as_posix()
    settings = json.loads(raw.replace("<PY>", py).replace("<HOOK>", hook_path))
    settings.pop("_comment", None)
    return settings


def cmd_bridge(args: argparse.Namespace) -> int:
    """``bridge settings`` prints the laptop bridge's Claude Code hooks (``bridge daemon`` is routed in main)."""
    import json
    print(json.dumps(_bridge_settings(args.python), indent=2))
    return 0


def _laptop_token_file(cfg: Config) -> Path:
    return cfg.laptop_token_file or cfgmod.config_dir() / "laptop-token"


LANE_HOST_LOG = "lane-host.log"
LANE_HOST_LOG_BYTES = 5 * 1024 * 1024
LANE_HOST_LOG_KEEP = 3


def _lane_host_log(root: Path) -> logging.handlers.RotatingFileHandler:
    """lane-host's INFO lines, appended to ``<config dir>/lane-host.log`` (redacted): the Task Scheduler
    entry runs it hidden, so this file is where its console lines (a prompt waiting while the box is
    away) can be read. Rotates at LANE_HOST_LOG_BYTES, LANE_HOST_LOG_KEEP old files kept. Attached
    to the dragonos logger; ``_unlane_host_log`` takes it off again."""
    root.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        root / LANE_HOST_LOG, maxBytes=LANE_HOST_LOG_BYTES, backupCount=LANE_HOST_LOG_KEEP,
        encoding="utf-8")
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter(SERVE_LOG_FORMAT))
    handler.addFilter(RedactFilter())
    logging.getLogger("dragonos").addHandler(handler)
    return handler


def _unlane_host_log(handler: logging.handlers.RotatingFileHandler) -> None:
    logging.getLogger("dragonos").removeHandler(handler)
    handler.close()


def _console(handler: logging.Handler) -> Callable[[str], None]:
    """A lane-host console line: printed, and written to the log file (not to stderr a second time)."""
    def out(line: str) -> None:
        print(line, flush=True)
        handler.handle(logging.makeLogRecord({"name": "dragonos.lanehost", "levelno": logging.INFO,
                                              "levelname": "INFO", "msg": line}))
    return out


def cmd_lane_host(args: argparse.Namespace) -> int:
    """``lane-host``: run this laptop's lanes for the box at ``desk_url``; ``--save-token`` stores the
    laptop token (R10: read from stdin, never echoed)."""
    from dragonos.lanehost.main import LaneHost

    return _host_command(args, "lane-host", "laptop_token_file", _laptop_token_file,
                         lambda cfg, client, root, stop, say: LaneHost(cfg, client, sleep=stop.wait, root=root,
                                                                       out=say),
                         lambda cfg, root: f"as laptop, lanes in {(root / 'lanes').as_posix()}")


def _host_token_file(cfg: Config) -> Path:
    return cfg.host_token_file or cfgmod.config_dir() / "host-token"


def cmd_session_host(args: argparse.Namespace) -> int:
    """``session-host`` (v0.13.0 G2): run the box's owner sessions for serve at ``desk_url`` as this uid, with
    the ``host`` (role box) token in ``host_token_file``; ``--save-token`` stores it (stdin, never echoed).
    ``--dragon`` (harden D2): the Dragon host, Dragon alone, with the Dragon host's token."""
    from dragonos.sessionhost.main import SessionHost

    dragon = bool(getattr(args, "dragon", False))
    return _host_command(args, "session-host", "host_token_file", _host_token_file,
                         lambda cfg, client, root, stop, say: SessionHost(cfg, client, sleep=stop.wait, root=root,
                                                                          out=say, dragon=dragon),
                         lambda cfg, root: f"as box{' (Dragon)' if dragon else ''}, sessions in "
                                           f"{(root / 'sessions').as_posix()}, "
                                           f"folders in {(Path.home() / 'projects').as_posix()}")


def _host_command(args: argparse.Namespace, name: str, token_key: str, token_path, make, where) -> int:
    """The body of ``lane-host`` and ``session-host``: config, token (``--save-token``), then the poll loop
    until Ctrl-C or a stop signal; the host's records flush on the way out."""
    try:
        cfg = cfgmod.load(_cfg_path())
    except FileNotFoundError:
        cfg = Config(store=cfgmod.default_store_path())
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    _clock.configure(cfg.timezone)   # R1: the host's daily start count follows the same zone
    token_file = token_path(cfg)
    if args.save_token:
        token = sys.stdin.readline().strip()
        if not token:
            print(f"{name}: no token on stdin", file=sys.stderr)
            return 2
        write_private(token_file, token)
        print(f"token saved to {token_file}")
        return 0
    if not cfg.desk_url:
        print(f"{name}: desk_url is not set in {_cfg_path()}", file=sys.stderr)
        return 2
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        token = ""
    if not token:
        print(f"{name}: {token_key} {token_file} is missing or empty; "
              f"save it with: dragonos {name} --save-token", file=sys.stderr)
        return 2
    from dragonos.lanehost.client import BoxClient

    root = cfgmod.config_dir()
    file_log = _lane_host_log(root)
    say = _console(file_log)
    say(f"{name}: {cfg.desk_url} {where(cfg, root)}")
    handler, level = _serve_log()
    stop = threading.Event()
    host = make(cfg, BoxClient(cfg.desk_url, token), root, stop, say)
    old, _stopping = _stop_signals()
    try:
        host.start()
        # The poll runs in its own thread: a blocked socket read never holds Ctrl-C back.
        poller = threading.Thread(target=host.run, args=(stop,), name=f"dragonos-{name}",
                                  daemon=True)
        poller.start()
        try:
            while poller.is_alive():
                poller.join(0.5)
        except KeyboardInterrupt:
            say(f"{name}: stopping")
    finally:
        stop.set()
        try:
            if not host.close(timeout=10):
                log.warning("%s: some writes did not reach the box", name)   # stderr and the file
        finally:
            _restore_signals(old)
            _unserve_log(handler, level)
            _unlane_host_log(file_log)
    return 0


# -- release cards (Hubs Phase 6) -------------------------------------------------------------------------------------
RELEASE_REFUSED = 3   # the dry run exits 3 when a real card would be refused


def _release_cfg(dry_run: bool):
    """(config or None, exit code): a dry run works without a config file (releases then read as off)."""
    try:
        cfg = cfgmod.load(_cfg_path())
        _clock.configure(cfg.timezone)
        return cfg, 0
    except FileNotFoundError:
        if dry_run:
            return None, 0
        print(f"no config at {_cfg_path()}; run 'dragonos init --root <dir>' first", file=sys.stderr)
    except ValueError as e:
        print(str(e), file=sys.stderr)
    return None, 1


def _release_app(cfg, args):
    """(app, configured) for ``--repo``: an app under releases.apps, or ``owner/name`` with ``--platform``."""
    releases = cfg.releases if cfg is not None else cfgmod.ReleasesConfig()
    if args.repo in releases.apps:
        return releases.apps[args.repo], True
    if "/" in args.repo and args.platform:
        name = args.repo.split("/")[-1].lower()
        configured = next((a for a in releases.apps.values() if a.repo.lower() == args.repo.lower()), None)
        if configured is not None:
            return configured, True
        vf = (args.version_file, args.version_pattern) if args.version_file else None
        return cfgmod.ReleaseApp(name=name, repo=args.repo, platform=args.platform, version_file=vf), False
    return None, False


def cmd_release(args: argparse.Namespace) -> int:
    """``release card`` (the builder; ``--dry-run`` writes nothing) and ``release status``."""
    from dragonos import __version__
    from dragonos.release import build as rbuild
    from dragonos.release import collect as rcollect
    from dragonos.release import dryrun, filing
    dry = getattr(args, "dry_run", False)
    cfg, code = _release_cfg(dry or args.action == "status")
    if code:
        return code
    releases = cfg.releases if cfg is not None else cfgmod.ReleasesConfig()
    if args.action == "status":
        return _release_status(cfg, releases)
    app, configured = _release_app(cfg, args)
    if app is None:
        print(f"release: {args.repo} is not under releases.apps; give owner/name with --platform for a dry run",
              file=sys.stderr)
        return 2
    if not dry and (not releases.enabled or not configured):
        print("release: releases are off or the app is not configured; nothing filed (try --dry-run)",
              file=sys.stderr)
        return RELEASE_REFUSED
    if args.checkout:
        facts = rcollect.collect_git(args.checkout, repo=app.repo, from_tag=args.from_tag, to_ref=args.to,
                                     tag=args.tag, version_file=app.version_file, evidence=app.evidence,
                                     main_ref=args.main)
    else:
        facts = _release_github(cfg, app, args)
        if facts is None:
            return 1
    if args.evidence:
        if not dry:
            print("release: --evidence is for the dry run only", file=sys.stderr)
            return 2
        try:
            facts.evidence_text = Path(args.evidence).read_text(encoding="utf-8")
        except OSError as e:
            print(f"release: cannot read {args.evidence}: {e.strerror or e}", file=sys.stderr)
            return 2
        facts.notes.append(f"evidence read from {args.evidence} (--evidence), not from the repo")
    hub = cfgmod.hub_of(cfg, app.project, app.repo) if cfg is not None else None
    store = None if dry else _open_store(cfg.store)
    now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    draft = rbuild.build(facts, app, enabled=releases.enabled, configured=configured, hub=hub,
                         confirm_hours=releases.confirm_hours, now=now, owner=releases.owner,
                         open_items=None if store is None else filing.release_items(store),
                         max_open=releases.max_open)
    if dry:
        rep = dryrun.report(draft, owner=releases.owner or app.repo.split("/")[0], version=__version__,
                            writes_file=bool(app.publish_commands))
        print(json.dumps(rep, indent=2, ensure_ascii=False) if args.json else dryrun.render(rep))
        return RELEASE_REFUSED if rep["refusals"] else 0
    try:
        item_id = filing.file(store, draft, getattr(facts, "_image_data", {}), max_open=releases.max_open)
    except filing.FileRefused as e:
        print(f"release: refused: {e}", file=sys.stderr)
        return RELEASE_REFUSED
    print(f"release card filed: {item_id}")
    return 0


def _release_github(cfg, app, args):
    """The API collector with the GitHub adapter's token file (GET only)."""
    from dragonos.adapters.github_api import GitHubAPI, read_token
    from dragonos.release import collect as rcollect
    spec = next((a for a in (cfg.adapters if cfg is not None else []) if a.module == cfgmod.GITHUB_ADAPTER), None)
    token_file = spec.options.get("token_file") if spec is not None else None
    token = read_token(token_file) if isinstance(token_file, str) else None
    if token is None:
        print("release: no GitHub token (the github adapter's token_file); use --checkout PATH for a local clone",
              file=sys.stderr)
        return None
    gh = GitHubAPI(spec.options.get("api", "https://api.github.com"), token)
    return rcollect.collect_github(gh, repo=app.repo, from_tag=args.from_tag, to_ref=args.to, tag=args.tag,
                                   version_file=app.version_file, evidence=app.evidence, main_ref=args.main or "main")


def _release_status(cfg, releases) -> int:
    print(f"releases: {'on' if releases.enabled else 'off'}; apps: {', '.join(releases.apps) or 'none'}; "
          f"confirmations in {releases.confirm_dir.as_posix()}")
    if cfg is None:
        return 0
    from dragonos.release import filing
    store = _open_store(cfg.store)
    for item in filing.release_items(store):
        confirm = item.extra["release"].get("confirm") or {}
        tail = f" confirmed {confirm.get('at')} until {confirm.get('expires')}" if confirm else ""
        print(f"  {item.id} {item.state}{tail}")
    for app in releases.apps.values():
        folder = releases.confirm_dir / app.repo.split("/")[-1]
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            print(f"  file {path.as_posix()}")
    return 0


# -- role cards (Hubs build Phase 8) ---------------------------------------------------------------------------------
def cmd_roles(args: argparse.Namespace) -> int:
    """``roles`` (status: the block, the folders, the hit-rate record) and ``roles --dry-run`` (the cards a pass
    would file from the folders; opens no store, writes nothing, works with roles off). Exit 0; 3 when the dry run
    found problem lines; 2 on a bad argument."""
    from dragonos.roles import answers, importer, record
    cfg, code = _release_cfg(True)
    if code:
        return code
    roles = cfg.roles if cfg is not None else cfgmod.RolesConfig()
    if args.today:
        try:
            today = _dt.date.fromisoformat(args.today)
        except ValueError:
            print("roles: --today must be YYYY-MM-DD", file=sys.stderr)
            return 2
    else:
        today = answers.today()
    if not args.dry_run:
        print(f"roles: {'on' if roles.enabled else 'off'}; agents sync {'on' if roles.agents_sync else 'off'}; "
              f"hubs_dir {roles.hubs_dir.as_posix() if roles.hubs_dir else 'none'}; monday_dir "
              f"{roles.monday_dir.as_posix() if roles.monday_dir else 'none'}; state_dir {roles.state_dir.as_posix()}")
        path = roles.state_dir / record.HIT_RATE_FILE
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            from dragonos.roles import contracts
            for role, t in contracts.hit_rate_tallies(data).items():
                print(f"  {role}: accepted {t['accepted']} declined {t['declined']} expired {t['expired']} "
                      f"dropped {t['dropped-by-cap']} declines in a row {t['decline_streak']}")
        except (OSError, ValueError):
            print(f"  no hit-rate record at {path.as_posix()}")
        return 0
    hubs = Path(args.hubs_dir) if args.hubs_dir else roles.hubs_dir
    monday = Path(args.monday_dir) if args.monday_dir else roles.monday_dir
    if hubs is None and monday is None:
        print("roles: give --hubs-dir or --monday-dir (or set roles.hubs_dir / roles.monday_dir)", file=sys.stderr)
        return 2
    rep = importer.dry_run(hubs, monday, today, roles.businesses,
                           hubs=frozenset(cfg.hubs.map) if cfg is not None else frozenset())
    print(json.dumps(rep, indent=2, ensure_ascii=False) if args.json else importer.render(rep))
    return RELEASE_REFUSED if rep["problems"] else 0


def build_parser(surface=None) -> argparse.ArgumentParser:
    surface = surface or cfgmod.DEFAULT_SURFACE
    parser = argparse.ArgumentParser(prog="dragonos")
    parser.add_argument("--version", action="version", version=f"dragonos {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init", help="write config, create the store, discover projects")
    p.add_argument("--root", action="append", required=True, help="project root (repeatable)")
    p.add_argument("--store", help="store directory")
    p.set_defaults(func=cmd_init)
    sub.add_parser("scan", help="discover new projects").set_defaults(func=cmd_scan)
    sub.add_parser("import", help="import decision-queue.md files").set_defaults(func=cmd_import)
    p = sub.add_parser("serve", help="run the desk on the one address in config host (a tailnet "
                                     "address, or 127.0.0.1 for a local desk)")
    p.add_argument("--port", type=int, help="override the config port")
    p.set_defaults(func=cmd_serve)
    sub.add_parser("status", help="store summary").set_defaults(func=cmd_status)
    sub.add_parser("lanes", help="list lane records and the lane budget").set_defaults(
        func=cmd_lanes)
    sub.add_parser("tick", help="run one orchestrator tick in the foreground").set_defaults(
        func=cmd_tick)
    p = sub.add_parser("brief", help="write the brief from the store, without a session")
    p.add_argument("--date", help="YYYY-MM-DD (default: today, local time)")
    p.add_argument("--note", help="a paragraph for the 'From the orchestrator' section")
    p.set_defaults(func=cmd_brief)
    p = sub.add_parser("migrate", help="check that the markdown projections match store.db")
    p.add_argument("--check", action="store_true",
                   help="compare every item file and ledger.md with the database")
    p.set_defaults(func=cmd_migrate)
    sub.add_parser("backup", help="write today's store backup now (replaces today's)").set_defaults(
        func=cmd_backup)
    p = sub.add_parser("export", help="the store, devices and passcode in one tar (the move)")
    p.add_argument("--out", required=True, help="tar file to write")
    p.set_defaults(func=cmd_export)
    p = sub.add_parser("import-store", help="unpack an export tar into this host's empty store")
    p.add_argument("tar")
    p.add_argument("--rekind-laptop", choices=("desk", "phone"),
                   help="import laptop-kind devices as this kind")
    p.add_argument("--replace-devices", action="store_true",
                   help="imported devices replace same-named ones here")
    p.set_defaults(func=cmd_import_store)
    p = sub.add_parser("projects", help="list projects, set their host, placement or per-host directory",
                       epilog="capability words for placement: " + ", ".join(surface.capability_words)
                       + " (from the config's surface)")
    actions = p.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="slug, host, placement and per-host paths per project")
    a = actions.add_parser("set-host", help="set the host of projects")
    a.add_argument("host")
    a.add_argument("slugs", nargs="*")
    a.add_argument("--all", action="store_true", help="every project")
    a = actions.add_parser("set-placement",
                           help="fixed: lanes start on the project's host; auto: on a host that has "
                                "what the item needs")
    a.add_argument("placement", choices=("fixed", "auto"))
    a.add_argument("slugs", nargs="*")
    a.add_argument("--all", action="store_true", help="every project")
    a = actions.add_parser("set-usage-ceiling",
                           help="a project's usage ceiling per local day, usage (API-equivalent) in "
                                "USD; 0 = off; unset = the host default (config usage_ceiling_day)")
    a.add_argument("slug")
    a.add_argument("usd", help="a number >= 0, or unset")
    a = actions.add_parser("set-path", help="set a project's directory on one host role")
    a.add_argument("slug")
    a.add_argument("--host", required=True, help="host role (laptop, vps, ...)")
    a.add_argument("dir")
    p.set_defaults(func=cmd_projects)
    p = sub.add_parser("playbook", help="the orchestrator's playbook: status, or upgrade to the packaged version")
    actions = p.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="current, behind (v<a> -> v<b>) or edited")
    a = actions.add_parser("upgrade", help="replace the file when behind; when edited by hand write "
                                           "CLAUDE.md.new beside it")
    a.add_argument("--replace", action="store_true",
                   help="replace an edited file too, keeping CLAUDE.md.bak-<date>")
    p.set_defaults(func=cmd_playbook)
    p = sub.add_parser("claude-home", help="the Claude home (memory, map, skills, box settings): init, sync, status")
    actions = p.add_subparsers(dest="action", required=True)
    a = actions.add_parser("init", help="write the layout from the live files for review (never pushes)")
    a.add_argument("--root", help="the projects root (default: sessions.laptop_root)")
    a.add_argument("--dest", help="the folder to write (default: claude_home.path)")
    actions.add_parser("sync", help="one sync now: copy in, commit, pull, copy out, push")
    actions.add_parser("status", help="the clone, its head, the last pull and push, conflicts")
    p.set_defaults(func=cmd_claude_home)
    p = sub.add_parser("recipes", help="the TV new-task recipes in <store>/recipes/: list, or check them")
    actions = p.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="slug, name, say, project, needs and rubric size per recipe")
    actions.add_parser("check", help="front matter, slots ({project}, {detail}), say unique, needs words known")
    p.set_defaults(func=cmd_recipes)
    p = sub.add_parser("wake", help="one Dragon waker pass (off unless waker.enabled; the timer runs it)")
    p.add_argument("--force", action="store_true", help="run the triage even when nothing changed (caps apply)")
    p.add_argument("--dry-run", action="store_true", help="show what would happen; no model, no writes")
    p.set_defaults(func=cmd_wake)
    p = sub.add_parser("investigate", help="investigate the queued alerts (off unless investigate.enabled; "
                                           "the path unit and timer run it)")
    p.add_argument("--status", action="store_true", help="enabled, today's count, the last run; no model")
    p.set_defaults(func=cmd_investigate)
    p = sub.add_parser("waker", help="the Dragon waker: status, or resume after a usage pause")
    actions = p.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="enabled, paused, cursor, wakes this hour and day, last wake")
    actions.add_parser("resume", help="clear a usage/credit pause by hand")
    rp = actions.add_parser("run-project", help="queue the project work run for an answered item and run it now "
                                                "(waker.work.projects)")
    rp.add_argument("item_id")
    rp.add_argument("--now", action="store_true", help="run it in this process (needs CLAUDE_CODE_OAUTH_TOKEN set) "
                                                      "instead of touching the wake flag")
    p.set_defaults(func=cmd_waker)
    p = sub.add_parser("handoff", help="move an item's lane to the other host, unpin it, or leave "
                                       "a handoff note from your own session")
    p.add_argument("item_id", nargs="?", help="the item to move (with --note: same as --item)")
    p.add_argument("--to", help="host role to move the lane to (laptop, vps)")
    p.add_argument("--unpin", action="store_true", help="back to automatic placement")
    p.add_argument("--note", help="the note: next step, or Done:/Next:/Open: lines")
    p.add_argument("--item", help="with --note: the item (default: from the dragon/<id> branch)")
    p.set_defaults(func=cmd_handoff)
    p = sub.add_parser("attach", help="put an image (PNG, JPEG, WebP or SVG) on an item's card")
    p.add_argument("item_id")
    p.add_argument("file")
    p.add_argument("--alt", default="", help="what the image shows, for screen readers")
    p.add_argument("--caption", default="", help="a short line under the image")
    p.add_argument("--role", default="", help="draft, source, before, after or option-<letter>; one image per role")
    p.set_defaults(func=cmd_attach)
    p = sub.add_parser("device", help="add, revoke or list device tokens")
    actions = p.add_subparsers(dest="action", required=True)
    a = actions.add_parser("add", help="register a device and print its token once")
    a.add_argument("name")
    a.add_argument("--kind", required=True, choices=KINDS,
                   help="tv, phone or desk print a page url; laptop prints a token for "
                        "'dragonos lane-host --save-token'; bridge saves its token to a file; "
                        "host needs --role")
    a.add_argument("--role", choices=HOST_ROLES,
                   help="a host's role: box (the box session host) or laptop (the lane host)")
    a.add_argument("--dragon", action="store_true",
                   help="the Dragon host's token (with --kind host --role box): only it gets Dragon's work")
    a.add_argument("--hub", default="",
                   help="a hub device's hub slug (with --kind hub, required): its cards are that hub's own")
    a = actions.add_parser("revoke", help="remove a device; its sessions end")
    a.add_argument("name")
    actions.add_parser("list", help="name, kind and date added per device")
    p.set_defaults(func=cmd_device)
    p = sub.add_parser("push", help="Web Push: make the VAPID keys, list subscriptions or send a test push")
    actions = p.add_subparsers(dest="action", required=True)
    actions.add_parser("keys", help="make the VAPID key pair (kept if present); prints the public key")
    actions.add_parser("list", help="device, push service host and date added per subscription")
    a = actions.add_parser("test", help="send a test push to every subscription of one device")
    a.add_argument("device")
    p.set_defaults(func=cmd_push)
    p = sub.add_parser("passcode", help="set, clear or check the TV's spoken passcode")
    p.add_argument("action", choices=("set", "clear", "status"))
    p.set_defaults(func=cmd_passcode)
    p = sub.add_parser("bridge", help="the laptop bridge: run its daemon or print its hook settings")
    actions = p.add_subparsers(dest="action", required=True)
    actions.add_parser("daemon", help="run the bridge daemon; its flags: dragonos bridge daemon --help")
    a = actions.add_parser("settings", help="print the Claude Code hooks block for this install")
    a.add_argument("--python", help="interpreter the hook runs under (default: this one)")
    p.set_defaults(func=cmd_bridge)
    p = sub.add_parser("lane-host", help="run this laptop's lanes for the desk at desk_url (needs a laptop token; "
                                       "see --save-token)")
    p.add_argument("--save-token", action="store_true",
                   help="read the laptop token from stdin into laptop_token_file and exit")
    p.set_defaults(func=cmd_lane_host)
    p = sub.add_parser("session-host", help="run the box's owner sessions for serve at desk_url as this uid "
                                          "(needs a host token of role box; see --save-token)")
    p.add_argument("--save-token", action="store_true",
                   help="read the host token from stdin into host_token_file and exit")
    p.add_argument("--dragon", action="store_true",
                   help="run Dragon alone, as the Dragon uid with its dragon host token (harden D2)")
    p.set_defaults(func=cmd_session_host)
    p = sub.add_parser("release", help="release cards (off unless releases.enabled; --dry-run works with it off)")
    actions = p.add_subparsers(dest="action", required=True)
    a = actions.add_parser("card", help="build a release card from GitHub facts or a local clone")
    a.add_argument("--repo", required=True, help="an app under releases.apps, or owner/name with --platform")
    a.add_argument("--from", dest="from_tag", required=True, help="the last release tag")
    a.add_argument("--to", required=True, help="the commit or ref to release")
    a.add_argument("--tag", help="the new tag (default: v + the version in the app's version_file)")
    a.add_argument("--checkout", help="read this local clone with git plumbing (no network)")
    a.add_argument("--main", help="the main ref to check against (default main; a clone tries origin/main, main)")
    a.add_argument("--platform", choices=cfgmod.RELEASE_PLATFORMS, help="with --repo owner/name")
    a.add_argument("--version-file", help="with --repo owner/name: the file holding the version")
    a.add_argument("--version-pattern", default=r'version\W+"?([0-9][^"\s]*)', help="its regex, one group")
    a.add_argument("--evidence", help="dry run only: read the evidence file from here")
    a.add_argument("--dry-run", action="store_true", help="print the card; open no store, write nothing")
    a.add_argument("--json", action="store_true", help="with --dry-run: print JSON")
    actions.add_parser("status", help="release cards waiting or in progress, and confirmation files")
    p.set_defaults(func=cmd_release)
    p = sub.add_parser("roles", help="role cards (Hubs Phase 8; off unless roles.enabled; --dry-run works with it off)")
    p.add_argument("--dry-run", action="store_true", help="print the cards a pass would file; open no store, write "
                                                         "nothing")
    p.add_argument("--hubs-dir", help="with --dry-run: the hubs' saved role replies (default roles.hubs_dir)")
    p.add_argument("--monday-dir", help="with --dry-run: the auditor's saved replies (default roles.monday_dir)")
    p.add_argument("--today", help="with --dry-run: the date to plan for, YYYY-MM-DD (default the local today)")
    p.add_argument("--json", action="store_true", help="with --dry-run: print JSON")
    p.set_defaults(func=cmd_roles)
    return parser


def _utf8_streams() -> None:
    """Print ledger arrows and middots even when a pipe would default to cp1252."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _help_surface(argv: list[str]):
    """The config's surface for the help text (capability words), only when help is asked for; else None."""
    if not any(a in ("-h", "--help") for a in argv):
        return None
    import yaml   # config.load raises its parse errors as is

    try:
        return cfgmod.load(_cfg_path()).surface
    except (OSError, ValueError, TypeError, AttributeError,
            yaml.YAMLError):   # help never fails over a broken config (bad YAML or a wrong shape)
        return None


def main(argv: list[str] | None = None) -> int:
    _utf8_streams()
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:2] == ["bridge", "daemon"]:
        # argparse cannot pass leading options through a subparser: the daemon parses its own flags
        from dragonos.bridge import daemon
        return daemon.main(argv[2:])
    args = build_parser(_help_surface(argv)).parse_args(argv)
    try:
        return args.func(args)
    finally:
        _close_stores()


if __name__ == "__main__":
    sys.exit(main())
