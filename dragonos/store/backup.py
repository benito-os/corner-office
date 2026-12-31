"""Daily store backups: ``VACUUM INTO backups/store-<local date>.db`` (storage design §4.6).

A consistent snapshot, safe under WAL, written once per local day: ``serve``'s sweep
thread and the orchestrator tick both call ``backup``; whichever comes first writes it.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from dragonos import clock

BACKUP_DIR = "backups"
_PREFIX = "store-"
_SUFFIX = ".db"
STALE_TEMP_SECONDS = 3600   # a temp file this old belongs to a process that died


def _local_today() -> str:
    return clock.local_today()   # the process clock's zone (config ``timezone``)


def _backups(directory: Path) -> list[Path]:
    """This directory's backups, oldest first (the names sort by date)."""
    if not directory.is_dir():
        return []
    return sorted((p for p in directory.iterdir()
                   if p.name.startswith(_PREFIX) and p.name.endswith(_SUFFIX) and p.is_file()),
                  key=lambda p: p.name)


def _prune_stale_temps(directory: Path) -> None:
    """Remove ``.store-*.tmp`` files older than an hour (a process killed mid-VACUUM)."""
    cutoff = time.time() - STALE_TEMP_SECONDS
    for p in directory.glob(f".{_PREFIX}*.tmp"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            continue


def backup(store, keep: int, *, force: bool = False) -> Path | None:
    """Write today's snapshot unless it exists (``force``: replace it, through the temp
    file), then keep the ``keep`` newest. Returns the path written, or None when today's
    backup was already there. Must not run inside ``store.write()`` (VACUUM refuses a
    transaction)."""
    directory = store.root / BACKUP_DIR
    directory.mkdir(parents=True, exist_ok=True)
    _prune_stale_temps(directory)
    target = directory / f"{_PREFIX}{_local_today()}{_SUFFIX}"
    written = None
    if force or not target.exists():
        tmp = directory / f".{target.name}.{os.getpid()}-{threading.get_ident()}.tmp"
        tmp.unlink(missing_ok=True)
        try:
            store.conn.execute("VACUUM INTO ?", (str(tmp),))
            # Never over a dated backup (another process may have written it meanwhile),
            # unless forced. os.replace behaves the same on every platform.
            if force or not target.exists():
                os.replace(tmp, target)
                written = target
        finally:
            tmp.unlink(missing_ok=True)
    for old in _backups(directory)[:-max(1, keep)]:
        old.unlink(missing_ok=True)
    return written


def last_backup(store) -> str | None:
    """The date (YYYY-MM-DD) of the newest backup, or None."""
    found = _backups(store.root / BACKUP_DIR)
    return found[-1].name[len(_PREFIX):-len(_SUFFIX)] if found else None
