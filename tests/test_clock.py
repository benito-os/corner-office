"""dragonos.clock: one process-wide local clock (Plan 5b R1). Real-zone cases skip without tzdata (R2)."""
from __future__ import annotations

import zoneinfo
from datetime import datetime, timedelta, timezone

import pytest

from dragonos import clock

ZONE = "Europe/Berlin"
UTC_0130 = datetime(2026, 11, 1, 1, 30, tzinfo=timezone.utc)
MINUS5 = timezone(timedelta(hours=-5))


def _zone() -> str:
    if ZONE not in zoneinfo.available_timezones():
        pytest.skip("no tz database here (Windows without tzdata)")
    return ZONE


@pytest.fixture(autouse=True)
def _restore_default():
    yield
    clock.configure("")


def test_empty_zone_is_host_local():
    got, host = clock.now(""), datetime.now().astimezone()
    assert got.tzinfo is not None
    assert got.utcoffset() == host.utcoffset()
    assert clock.zone("") is None
    assert clock.now().utcoffset() == host.utcoffset()   # the default is host local until configured


def test_configure_sets_the_default():
    clock.configure(_zone())
    assert clock.now().tzinfo.key == ZONE
    assert clock.now(ZONE).tzinfo.key == ZONE
    clock.configure("")
    assert clock.now().utcoffset() == datetime.now().astimezone().utcoffset()


def test_unknown_zone_is_value_error():
    with pytest.raises(ValueError, match="timezone") as e:
        clock.zone("Mars/Base")
    assert "'Mars/Base'" in str(e.value)
    with pytest.raises(ValueError, match="timezone"):
        clock.configure("Mars/Base")


def test_malformed_zone_is_value_error():
    with pytest.raises(ValueError, match="timezone"):
        clock.zone("../etc/passwd")


def test_local_today_follows_the_zone(monkeypatch):
    monkeypatch.setattr(clock, "now", lambda name=None: UTC_0130)
    assert clock.local_today() == "2026-11-01"
    monkeypatch.setattr(clock, "now", lambda name=None: UTC_0130.astimezone(MINUS5))
    assert clock.local_today() == "2026-10-31"


def test_local_date_uses_the_default_zone(monkeypatch):
    monkeypatch.setattr(clock, "_default", timezone.utc)
    assert clock.local_date(UTC_0130) == "2026-11-01"
    monkeypatch.setattr(clock, "_default", MINUS5)
    assert clock.local_date(UTC_0130) == "2026-10-31"
    assert clock.now().utcoffset() == timedelta(hours=-5)


def test_records_and_runner_follow_the_clock(monkeypatch):
    """R1: the brief date, start counts and backup name all read the one clock."""
    from dragonos.lanes import records, runner
    from dragonos.orchestrator import tools
    from dragonos.store import backup
    monkeypatch.setattr(clock, "_default", MINUS5)
    monkeypatch.setattr(clock, "now", lambda name=None: UTC_0130.astimezone(MINUS5))
    for fn in (records._local_today, tools._local_today, backup._local_today):
        assert fn() == "2026-10-31", fn
    assert runner._local_date("2026-11-01T01:30:00Z") == "2026-10-31"


def test_utc_needs_no_tz_database(monkeypatch):
    # Phase 9 re-audit N1: "UTC" must resolve the same with or without tzdata (the laptop has none)
    def _missing(key):
        raise zoneinfo.ZoneInfoNotFoundError(key)
    monkeypatch.setattr(clock.zoneinfo, "ZoneInfo", _missing)
    assert clock.zone("UTC") is timezone.utc
    assert clock.zone("Etc/UTC") is timezone.utc
