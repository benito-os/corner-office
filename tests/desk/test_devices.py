"""Device tokens: scrypt hashes in devices.yml, shown once, verified with a cache."""
from __future__ import annotations

import pytest

from dragonos.desk.devices import KINDS, Device, DeviceError, DeviceRegistry, write_private


def test_add_returns_token_once_and_stores_only_a_scrypt_hash(tmp_path):
    path = tmp_path / "devices.yml"
    reg = DeviceRegistry(path)
    token = reg.add("tv-living", "tv")
    assert isinstance(token, str) and len(token) == 32
    text = path.read_text(encoding="utf-8")
    assert "scrypt$16384$8$1$" in text
    assert token not in text
    assert "tv-living" in text
    [device] = reg.list()
    assert device == Device(name="tv-living", kind="tv", added=device.added)
    assert device.added
    assert not hasattr(device, "hash")


def test_verify_accepts_token_and_rejects_others(tmp_path):
    reg = DeviceRegistry(tmp_path / "devices.yml")
    token = reg.add("tv-living", "tv")
    phone = reg.add("phone", "phone")
    assert reg.verify(token).name == "tv-living"
    assert reg.verify(token).kind == "tv"   # second call: the cache answers the same
    assert reg.verify(phone).name == "phone"
    assert reg.verify("x" * 32) is None
    assert reg.verify(token[:23]) is None
    assert reg.verify("") is None
    assert reg.verify(None) is None   # type: ignore[arg-type]


def test_short_token_never_verifies_even_if_it_matches(tmp_path, monkeypatch):
    import dragonos.desk.devices as devices
    monkeypatch.setattr(devices.secrets, "token_urlsafe", lambda n: "s" * 23)
    reg = DeviceRegistry(tmp_path / "devices.yml")
    token = reg.add("tv", "tv")
    assert len(token) == 23
    assert reg.verify(token) is None


def test_revoke_then_verify_fails(tmp_path):
    reg = DeviceRegistry(tmp_path / "devices.yml")
    token = reg.add("tv-living", "tv")
    assert reg.verify(token) is not None
    assert reg.revoke("tv-living") is True
    assert reg.verify(token) is None
    assert reg.exists("tv-living") is False
    assert reg.revoke("tv-living") is False
    assert reg.list() == []


def test_bad_name_kind_and_duplicate_raise(tmp_path):
    reg = DeviceRegistry(tmp_path / "devices.yml")
    with pytest.raises(DeviceError):
        reg.add("TV!", "tv")
    with pytest.raises(DeviceError):
        reg.add("-lead", "tv")
    with pytest.raises(DeviceError):
        reg.add("a" * 33, "tv")
    with pytest.raises(DeviceError):
        reg.add("fridge", "fridge")
    reg.add("tv", "tv")
    with pytest.raises(DeviceError, match="exists"):
        reg.add("tv", "phone")
    assert [d.name for d in reg.list()] == ["tv"]
    # v0.13.0: + host; v0.14.0: + hook; Hubs Phase 9: + hub
    assert KINDS == ("tv", "phone", "desk", "bridge", "laptop", "host", "hook", "hub")
    reg.add("study", "desk")
    reg.add("laptop", "laptop")
    assert issubclass(DeviceError, ValueError)


def test_cache_drops_when_file_changes(tmp_path):
    path = tmp_path / "devices.yml"
    first = DeviceRegistry(path)
    token = first.add("tv-living", "tv")
    first.add("phone", "phone")
    assert first.verify(token).name == "tv-living"   # now cached
    second = DeviceRegistry(path)
    assert second.exists("tv-living")
    assert second.revoke("tv-living")
    assert first.verify(token) is None
    assert first.exists("tv-living") is False


def test_in_memory_registry_never_writes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    reg = DeviceRegistry(None)
    token = reg.add("tv", "tv")
    assert reg.verify(token).name == "tv"
    assert reg.exists("tv")
    assert reg.revoke("tv")
    assert reg.verify(token) is None
    assert list(tmp_path.rglob("*")) == []


def test_bad_file_fails_closed(tmp_path):
    path = tmp_path / "devices.yml"
    path.write_text("devices: [not, a, row]\n", encoding="utf-8")
    reg = DeviceRegistry(path)
    with pytest.raises(DeviceError, match="devices.yml"):
        reg.list()
    with pytest.raises(DeviceError):
        reg.add("tv", "tv")
    assert reg.verify("t" * 32) is None   # the server answers 401, never 500
    assert reg.exists("tv") is False


def test_added_of(tmp_path):
    reg = DeviceRegistry(tmp_path / "devices.yml")
    reg.add("tv", "tv")
    [device] = reg.list()
    assert reg.added_of("tv") == device.added
    assert reg.added_of("nope") is None
    (tmp_path / "devices.yml").write_text("devices: [bad]\n", encoding="utf-8")
    assert reg.added_of("tv") is None   # an unreadable file fails closed


class FakeClock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


def _count_matches(monkeypatch) -> list[str]:
    import dragonos.desk.devices as devices
    calls: list[str] = []
    real = devices._matches

    def counting(token, stored):
        calls.append(stored)
        return real(token, stored)

    monkeypatch.setattr(devices, "_matches", counting)
    return calls


def test_verify_failure_cached_60_s(tmp_path, monkeypatch):
    import dragonos.desk.devices as devices
    assert devices.VERIFY_FAIL_TTL == 60.0
    clock = FakeClock()
    reg = DeviceRegistry(tmp_path / "devices.yml", clock=clock)
    reg.add("tv", "tv")
    reg.add("phone", "phone")
    calls = _count_matches(monkeypatch)
    bad = "b" * 32
    assert reg.verify(bad) is None
    assert reg.verify(bad) is None
    assert len(calls) == 2            # one scrypt pass per row, once
    clock.now += 59
    assert reg.verify(bad) is None
    assert len(calls) == 2
    clock.now += 2                    # 61 s after the miss
    assert reg.verify(bad) is None
    assert len(calls) == 4


def test_add_clears_failure_cache(tmp_path, monkeypatch):
    import dragonos.desk.devices as devices
    reg = DeviceRegistry(None, clock=FakeClock())
    token = "t" * 32
    assert reg.verify(token) is None   # a miss, now cached
    monkeypatch.setattr(devices.secrets, "token_urlsafe", lambda n: token)
    assert reg.add("tv", "tv") == token
    assert reg.verify(token).name == "tv"
    path = tmp_path / "devices.yml"
    on_disk = DeviceRegistry(path, clock=FakeClock())
    assert on_disk.verify(token) is None
    DeviceRegistry(path).add("tv", "tv")   # another process adds it
    assert on_disk.verify(token).name == "tv"


def test_scrypt_runs_outside_registry_lock(tmp_path, monkeypatch):
    import dragonos.desk.devices as devices
    reg = DeviceRegistry(tmp_path / "devices.yml")
    token = reg.add("tv", "tv")
    real = devices._matches
    seen: list[bool] = []

    def checked(t, stored):
        assert not reg._lock.locked()
        seen.append(True)
        return real(t, stored)

    monkeypatch.setattr(devices, "_matches", checked)
    assert reg.verify("z" * 32) is None
    assert reg.verify(token).name == "tv"
    assert seen


def test_at_most_two_scrypt_passes_at_once(tmp_path, monkeypatch):
    """Final review F3: many distinct bad tokens at once never run more than two scrypt passes."""
    import threading
    import time
    import dragonos.desk.devices as devices
    assert devices.MAX_SCRYPT == 2
    reg = DeviceRegistry(None)
    reg.add("tv", "tv")
    lock, running, peak = threading.Lock(), [0], [0]

    def slow(t, stored):
        assert not reg._lock.locked()
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.05)
        with lock:
            running[0] -= 1
        return False

    monkeypatch.setattr(devices, "_matches", slow)
    threads = [threading.Thread(target=reg.verify, args=(f"{i:02d}" + "x" * 30,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert peak[0] == 2


def test_write_private_replaces_atomically(tmp_path):
    path = tmp_path / "sub" / "secret.txt"
    write_private(path, "one")
    write_private(path, "two")
    assert path.read_text(encoding="utf-8") == "two"
    assert [p.name for p in path.parent.iterdir()] == ["secret.txt"]


# -- v0.13.0 Task 3: a host device carries a role --------------------------------------------
def test_host_kind_needs_role(tmp_path):
    from dragonos.desk.devices import HOST_ROLES, role_of
    assert HOST_ROLES == ("box", "laptop")
    reg = DeviceRegistry(tmp_path / "devices.yml")
    with pytest.raises(DeviceError, match="role"):
        reg.add("box1", "host")
    with pytest.raises(DeviceError, match="role"):
        reg.add("box1", "host", role="vps")   # vps is serve's own lanes, never a host device
    assert reg.list() == []
    token = reg.add("box1", "host", role="box")
    device = reg.verify(token)
    assert device == Device(name="box1", kind="host", added=device.added, role="box")
    assert role_of(device) == "box"
    reg.add("lap2", "host", role="laptop")
    assert [role_of(d) for d in reg.list()] == ["box", "laptop"]


def test_role_refused_for_other_kinds(tmp_path):
    from dragonos.desk.devices import role_of
    reg = DeviceRegistry(tmp_path / "devices.yml")
    for kind in ("tv", "phone", "desk", "bridge", "laptop"):
        with pytest.raises(DeviceError, match="role"):
            reg.add(f"x-{kind}", kind, role="box")
    assert reg.list() == []
    reg.add("tv", "tv")
    [tv] = reg.list()
    assert tv.role == "" and role_of(tv) is None


def test_existing_laptop_device_still_role_laptop(tmp_path):
    """A devices.yml written before 0.13.0 (rows without a role) still reads; its laptop is role laptop."""
    import yaml

    from dragonos.desk import devices
    from dragonos.desk.devices import role_of
    path = tmp_path / "devices.yml"
    token = "t" * 32
    path.write_text(yaml.safe_dump({"devices": [
        {"name": "laptop", "kind": "laptop", "added": "2026-10-30T00:00:00.000000Z",
         "hash": devices._hash(token)},
        {"name": "pixel", "kind": "phone", "added": "2026-10-30T00:00:00.000000Z",
         "hash": devices._hash("p" * 32)}]}, sort_keys=False), encoding="utf-8")
    reg = DeviceRegistry(path)
    device = reg.verify(token)
    assert device is not None and device.kind == "laptop" and device.role == ""
    assert role_of(device) == "laptop"
    assert [role_of(d) for d in reg.list()] == ["laptop", None]
    reg.add("box1", "host", role="box")   # the old rows stay as they were; the new row has its role
    rows = yaml.safe_load(path.read_text(encoding="utf-8"))["devices"]
    assert ["role" in row for row in rows] == [False, False, True]
    assert rows[2]["role"] == "box"


def test_host_row_with_bad_role_has_no_role(tmp_path):
    """A hand-edited host row with an unknown role reads, but role_of gives None (fails closed)."""
    import yaml

    from dragonos.desk import devices
    from dragonos.desk.devices import role_of
    path = tmp_path / "devices.yml"
    path.write_text(yaml.safe_dump({"devices": [
        {"name": "h", "kind": "host", "added": "2026-11-07T00:00:00.000000Z", "role": "vps",
         "hash": devices._hash("h" * 32)}]}, sort_keys=False), encoding="utf-8")
    [device] = DeviceRegistry(path).list()
    assert device.role == "vps" and role_of(device) is None


# -- v0.13.1 Task 6 (harden H3, D2): the Dragon host's token carries a dragon flag ------------------------
def test_device_dragon_flag_roundtrip(tmp_path):
    """``add(..., dragon=True)`` writes ``dragon: true`` on that row only; verify and list carry it; a re-read
    registry (a new process) sees the same."""
    import yaml
    path = tmp_path / "devices.yml"
    reg = DeviceRegistry(path)
    plain = reg.add("box1", "host", role="box")
    drg = reg.add("dragon1", "host", role="box", dragon=True)
    rows = yaml.safe_load(path.read_text(encoding="utf-8"))["devices"]
    assert ["dragon" in row for row in rows] == [False, True] and rows[1]["dragon"] is True
    assert reg.verify(plain).dragon is False
    device = reg.verify(drg)
    assert device == Device(name="dragon1", kind="host", added=device.added, role="box", dragon=True)
    again = DeviceRegistry(path)
    assert [(d.name, d.dragon) for d in again.list()] == [("box1", False), ("dragon1", True)]
    assert again.verify(drg).dragon is True


def test_dragon_flag_needs_host_box(tmp_path):
    """Only a host of role box can be the Dragon host; a hand-edited flag elsewhere never counts."""
    import yaml

    from dragonos.desk import devices
    reg = DeviceRegistry(tmp_path / "devices.yml")
    for name, kind, role in (("lap1", "host", "laptop"), ("tv1", "tv", ""), ("laptop1", "laptop", "")):
        with pytest.raises(DeviceError, match="dragon"):
            reg.add(name, kind, role=role, dragon=True)
    assert reg.list() == []
    path = tmp_path / "edited.yml"
    path.write_text(yaml.safe_dump({"devices": [
        {"name": "h", "kind": "host", "added": "2026-11-08T00:00:00.000000Z", "role": "laptop", "dragon": True,
         "hash": devices._hash("h" * 32)}]}, sort_keys=False), encoding="utf-8")
    assert DeviceRegistry(path).verify("h" * 32).dragon is False
    path.write_text(yaml.safe_dump({"devices": [
        {"name": "h", "kind": "host", "added": "2026-11-08T00:00:00.000000Z", "role": "box", "dragon": "yes",
         "hash": devices._hash("h" * 32)}]}, sort_keys=False), encoding="utf-8")
    with pytest.raises(DeviceError):
        DeviceRegistry(path).list()   # a non-bool flag: the file is refused (fails closed)


# -- Hubs Phase 9 (offload design §1.4): the hub kind is bound to one hub slug at mint ---------------------------
def test_hub_kind_needs_a_hub_slug(tmp_path):
    import yaml
    path = tmp_path / "devices.yml"
    reg = DeviceRegistry(path)
    for bad in ("", "Nova", "-nova", "nova_hub", "m" * 42, None):
        with pytest.raises(DeviceError, match="needs --hub"):
            reg.add("nova-hub", "hub", hub=bad)
    assert reg.list() == []
    token = reg.add("nova-hub", "hub", hub="nova")
    rows = yaml.safe_load(path.read_text(encoding="utf-8"))["devices"]
    assert rows[0]["hub"] == "nova" and "role" not in rows[0]
    device = reg.verify(token)
    assert device == Device(name="nova-hub", kind="hub", added=device.added, hub="nova")
    assert DeviceRegistry(path).verify(token).hub == "nova"   # a new process reads it back


def test_hub_refused_for_other_kinds(tmp_path):
    reg = DeviceRegistry(tmp_path / "devices.yml")
    for kind, role in (("hook", ""), ("tv", ""), ("host", "box"), ("laptop", ""), ("desk", "")):
        with pytest.raises(DeviceError, match="takes no hub"):
            reg.add("x1", kind, role=role, hub="nova")
    with pytest.raises(DeviceError, match="takes no role"):
        reg.add("x1", "hub", role="box", hub="nova")
    assert reg.list() == []
    reg.add("h1", "hook")
    assert reg.list()[0].hub == ""


def test_hand_edited_hub_on_another_kind_is_ignored(tmp_path):
    """A ``hub:`` key on a hook (or any non-hub) row never binds it; a hub row with a bad slug is bound to nothing."""
    import yaml

    from dragonos.desk import devices
    path = tmp_path / "devices.yml"
    path.write_text(yaml.safe_dump({"devices": [
        {"name": "k", "kind": "hook", "added": "2026-11-28T00:00:00.000000Z", "hub": "nova",
         "hash": devices._hash("k" * 32)},
        {"name": "b", "kind": "hub", "added": "2026-11-28T00:00:00.000000Z", "hub": "../nova",
         "hash": devices._hash("b" * 32)}]}, sort_keys=False), encoding="utf-8")
    reg = DeviceRegistry(path)
    assert (reg.verify("k" * 32).kind, reg.verify("k" * 32).hub) == ("hook", "")
    assert (reg.verify("b" * 32).kind, reg.verify("b" * 32).hub) == ("hub", "")
    path.write_text(yaml.safe_dump({"devices": [
        {"name": "b", "kind": "hub", "added": "2026-11-28T00:00:00.000000Z", "hub": ["nova"],
         "hash": devices._hash("b" * 32)}]}, sort_keys=False), encoding="utf-8")
    with pytest.raises(DeviceError, match="hub"):
        DeviceRegistry(path).list()   # a non-text hub is a malformed file (fails closed)


def test_old_devices_file_loads_with_a_hub_row_added(tmp_path):
    """A devices.yml written before Phase 9 (no hub keys) still reads; adding a hub row leaves the old rows as
    they were."""
    import yaml

    from dragonos.desk import devices
    path = tmp_path / "devices.yml"
    old = [{"name": "nova-hook", "kind": "hook", "added": "2026-11-20T00:00:00.000000Z",
            "hash": devices._hash("o" * 32)}]
    path.write_text(yaml.safe_dump({"devices": old}, sort_keys=False), encoding="utf-8")
    reg = DeviceRegistry(path)
    assert reg.verify("o" * 32).kind == "hook"
    reg.add("nova-hub", "hub", hub="nova")
    rows = yaml.safe_load(path.read_text(encoding="utf-8"))["devices"]
    assert rows[0] == old[0] and rows[1]["hub"] == "nova"
