"""One process-wide local clock (config ``timezone``).

``serve`` and the CLI call ``configure(cfg.timezone)`` once; the brief hour and date, the tick and
daily-start counts, the backup name and quiet hours then all read the same zone. ``""`` is the host's
local time. No tzdata dependency: a named zone must be one the host knows (Linux has the system
database; Windows needs ``pip install tzdata``).
"""
from __future__ import annotations

import os
import zoneinfo
from datetime import datetime, timezone, tzinfo

_default: tzinfo | None = None   # None = host local


_UTC_NAMES = frozenset({"UTC", "Etc/UTC"})


def zone(name: str) -> tzinfo | None:
    """The zone named ``name``; ``""`` is None (host local). An unknown name is a ValueError."""
    if not name:
        return None
    if name in _UTC_NAMES:   # Phase 9 re-audit N1: UTC needs no tz database (Windows without tzdata)
        return timezone.utc
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, TypeError):
        hint = " (on Windows: pip install tzdata)" if os.name == "nt" else ""
        raise ValueError(f"timezone: unknown zone '{name}'{hint}") from None


def configure(name: str) -> None:
    """Set the process default zone (validated with ``zone``)."""
    global _default
    _default = zone(name)


def now(name: str | None = None) -> datetime:
    """The current time, aware: ``None`` = the process default zone, ``""`` = host local."""
    tz = _default if name is None else zone(name)
    return datetime.now(tz) if tz is not None else datetime.now().astimezone()


def local_date(dt: datetime) -> str:
    """``YYYY-MM-DD`` of ``dt`` (aware) in the process default zone."""
    return (dt.astimezone(_default) if _default is not None else dt.astimezone()).date().isoformat()


def local_today() -> str:
    """Today (``YYYY-MM-DD``) in the process default zone."""
    return now().date().isoformat()
