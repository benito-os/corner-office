"""Hello sessions: the rules that turn {token, device, mode} into a session."""
from __future__ import annotations

import pytest

from dragonos.desk.devices import DeviceRegistry
from dragonos.desk.sessions import HELLO_MODES, MODES, HelloError, Session, Sessions, cookie_name


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _refused(sessions: Sessions, body) -> tuple[int, dict]:
    with pytest.raises(HelloError) as e:
        sessions.hello(body)
    return e.value.status, e.value.body


def test_hello_rules(tmp_path):
    reg = DeviceRegistry(tmp_path / "devices.yml")
    tv = reg.add("tv-living", "tv")
    phone = reg.add("pixel", "phone")
    s = Sessions(reg)
    device_required = (400, {"error": "device is required"})
    for body in ({"mode": "desk"}, {"device": "", "mode": "desk"},
                 {"device": "x" * 65, "mode": "desk"}, {"device": 5, "mode": "desk"},
                 {"device": "tab\there", "mode": "desk"}):
        assert _refused(s, body) == device_required, body
    bad_mode = (400, {"error": "mode must be tv, phone or desk"})
    assert _refused(s, {"device": "laptop"}) == bad_mode
    assert _refused(s, {"device": "laptop", "mode": "kiosk"}) == bad_mode
    assert _refused(s, {"device": "tv", "mode": "tv", "token": "x" * 32}) == \
        (401, {"error": "bad token"})
    assert _refused(s, {"device": "tv", "mode": "tv", "token": 7}) == \
        (401, {"error": "bad token"})
    assert MODES == ("tv", "phone", "desk")
    assert HELLO_MODES == {"tv": ("tv",), "phone": ("phone", "desk"), "desk": ("desk", "phone")}

    # With a token the session takes the device's name, not the body's.
    got = s.hello({"device": "whatever", "mode": "tv", "token": tv})
    assert isinstance(got, Session)
    assert (got.device, got.kind, got.mode) == ("tv-living", "tv", "tv")
    assert got.added == reg.added_of("tv-living") and got.added
    assert len(got.id) >= 40
    got = s.hello({"device": "p", "mode": "phone", "token": phone})
    assert (got.device, got.kind, got.mode) == ("pixel", "phone", "phone")
    assert s.get(got.id) == got


def test_no_token_is_401_everywhere(tmp_path):
    s = Sessions(DeviceRegistry(None))
    for mode in ("tv", "phone", "desk"):
        assert _refused(s, {"device": "x", "mode": mode}) == (401, {"error": "token required"})
        assert _refused(s, {"device": "x", "mode": mode, "token": ""}) == \
            (401, {"error": "token required"})


def test_modes_per_kind(tmp_path):
    reg = DeviceRegistry(None)
    tv, phone, desk = reg.add("tv", "tv"), reg.add("pixel", "phone"), reg.add("study", "desk")
    s = Sessions(reg)
    assert _refused(s, {"device": "tv", "mode": "desk", "token": tv}) == \
        (403, {"error": "a tv token may not open mode desk"})
    assert _refused(s, {"device": "tv", "mode": "phone", "token": tv}) == \
        (403, {"error": "a tv token may not open mode phone"})
    got = s.hello({"device": "p", "mode": "desk", "token": phone})
    assert (got.device, got.kind, got.mode) == ("pixel", "phone", "desk")
    assert _refused(s, {"device": "p", "mode": "tv", "token": phone}) == \
        (403, {"error": "a phone token may not open mode tv"})
    assert _refused(s, {"device": "d", "mode": "tv", "token": desk}) == \
        (403, {"error": "a desk token may not open mode tv"})
    for mode in ("desk", "phone"):
        got = s.hello({"device": "d", "mode": mode, "token": desk})
        assert (got.device, got.kind, got.mode) == ("study", "desk", mode)


def test_laptop_and_bridge_tokens_may_not_hello(tmp_path):
    reg = DeviceRegistry(None)
    laptop, bridge = reg.add("laptop", "laptop"), reg.add("bridge", "bridge")
    s = Sessions(reg)
    for mode in ("tv", "phone", "desk"):
        assert _refused(s, {"device": "l", "mode": mode, "token": laptop}) == \
            (403, {"error": "laptop tokens may not hello"})
        assert _refused(s, {"device": "b", "mode": mode, "token": bridge}) == \
            (403, {"error": "bridge tokens may not hello"})


def test_readded_device_does_not_revive_session(tmp_path):
    path = tmp_path / "devices.yml"
    reg = DeviceRegistry(path)
    old_token = reg.add("tv-living", "tv")
    s = Sessions(reg)
    old = s.hello({"device": "tv", "mode": "tv", "token": old_token})
    assert s.get(old.id) is old
    other = DeviceRegistry(path)   # the CLI, in another process
    assert other.revoke("tv-living")
    new_token = other.add("tv-living", "tv")
    assert s.get(old.id) is None
    assert _refused(s, {"device": "tv", "mode": "tv", "token": old_token}) == \
        (401, {"error": "bad token"})
    new = s.hello({"device": "tv", "mode": "tv", "token": new_token})
    assert s.get(new.id) is new and new.added != old.added


def test_session_lifecycle(tmp_path):
    reg = DeviceRegistry(None)
    s = Sessions(reg)
    got = s.hello({"device": "laptop browser", "mode": "desk", "token": reg.add("desk", "desk")})
    assert (got.device, got.kind, got.mode) == ("desk", "desk", "desk")
    assert s.get(got.id) is got
    assert s.get(None) is None
    assert s.get("nope") is None
    s.drop(got.id)
    assert s.get(got.id) is None
    s.drop(got.id)   # dropping twice is fine


def test_revoked_device_kills_session(tmp_path):
    reg = DeviceRegistry(tmp_path / "devices.yml")
    token = reg.add("tv-living", "tv")
    s = Sessions(reg)
    got = s.hello({"device": "tv", "mode": "tv", "token": token})
    assert s.get(got.id) is not None
    DeviceRegistry(tmp_path / "devices.yml").revoke("tv-living")
    assert s.get(got.id) is None
    assert s.gc() == []   # get already dropped it


def test_idle_session_expires(tmp_path):
    clock = Clock()
    reg = DeviceRegistry(None)
    token = reg.add("desk", "desk")
    s = Sessions(reg, clock=clock, ttl_s=10.0)
    kept = s.hello({"device": "a", "mode": "desk", "token": token})
    idle = s.hello({"device": "b", "mode": "desk", "token": token})
    clock.now += 8
    s.touch(kept.id)          # a live stream keeps its session
    s.touch("unknown")        # no error
    clock.now += 8
    assert s.gc() == [idle.id]
    assert s.get(idle.id) is None
    assert s.get(kept.id) is kept
    clock.now += 10.5
    assert s.get(kept.id) is None
    assert kept.created == 1000.0


def test_cookie_name_is_per_port():
    assert cookie_name(8780) == "dragonos_session_8780"
