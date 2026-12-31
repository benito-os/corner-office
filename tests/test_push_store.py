"""Plan 5b Task 4: push.yml, the per-device Web Push subscription store."""
from __future__ import annotations

import logging
import os

import pytest
import yaml

from dragonos import push_store
from dragonos.push_store import MAX_PER_DEVICE, PushStore, SubscriptionError, clean_subscription


def _sub(n: int = 0, host: str = "push.example.com") -> dict:
    return {"endpoint": f"https://{host}/send/{n}", "keys": {"p256dh": f"BKey{n}-_=", "auth": f"au{n}"}}


@pytest.fixture(autouse=True)
def _fresh_warning(monkeypatch):
    monkeypatch.setattr(push_store, "_warned", False)


def test_default_path(monkeypatch, tmp_path):
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    assert push_store.default_path() == tmp_path / "cfg" / "push.yml"
    assert MAX_PER_DEVICE == 5


def test_add_list_remove_round_trip(tmp_path):
    store = PushStore(tmp_path / "push.yml")
    assert store.all() == [] and store.counts() == {}
    store.add("phone1", _sub(1))
    store.add("phone1", _sub(2))
    store.add("desk1", _sub(3))
    assert store.all() == [("phone1", _sub(1)), ("phone1", _sub(2)), ("desk1", _sub(3))]
    assert store.for_device("phone1") == [_sub(1), _sub(2)]
    assert store.counts() == {"phone1": 2, "desk1": 1}
    rows = yaml.safe_load((tmp_path / "push.yml").read_text(encoding="utf-8"))["subscriptions"]
    assert set(rows[0]) == {"device", "endpoint", "keys", "added"}
    assert store.remove("desk1", _sub(1)["endpoint"]) is False   # not that device's
    assert store.remove("phone1", _sub(1)["endpoint"]) is True
    assert store.remove("phone1", _sub(1)["endpoint"]) is False
    assert store.remove_endpoint(_sub(3)["endpoint"]) is True
    assert store.remove_endpoint(_sub(3)["endpoint"]) is False
    assert store.all() == [("phone1", _sub(2))]


def test_same_endpoint_moves_device(tmp_path):
    store = PushStore(tmp_path / "push.yml")
    store.add("phone1", _sub(1))
    newer = {"endpoint": _sub(1)["endpoint"], "keys": {"p256dh": "Bnew", "auth": "anew"}}
    store.add("phone2", newer)
    assert store.all() == [("phone2", newer)]
    assert store.counts() == {"phone2": 1}


def test_cap_drops_oldest(tmp_path):
    store = PushStore(tmp_path / "push.yml")
    store.add("other", _sub(99))
    for n in range(6):
        store.add("phone1", _sub(n))
    assert store.for_device("phone1") == [_sub(n) for n in range(1, 6)]
    assert store.for_device("other") == [_sub(99)]


def test_drop_device_counts(tmp_path):
    store = PushStore(tmp_path / "push.yml")
    store.add("phone1", _sub(1))
    store.add("phone1", _sub(2))
    store.add("desk1", _sub(3))
    assert store.drop_device("phone1") == 2
    assert store.drop_device("phone1") == 0
    assert store.drop_device("nobody") == 0
    assert store.all() == [("desk1", _sub(3))]


def test_clean_keeps_only_the_shape():
    body = {**_sub(1), "expirationTime": None, "extra": {"x": 1}}
    body["keys"] = {**body["keys"], "more": "y"}
    assert clean_subscription(body) == _sub(1)


def test_clean_rejects_bad_shapes():
    long_endpoint = "https://push.example.com/" + "a" * 3000
    bad = [
        None, "x", [], {"keys": _sub()["keys"]},
        {**_sub(), "endpoint": "http://push.example.com/send/1"},
        {"endpoint": _sub()["endpoint"], "keys": {"p256dh": "BKey"}},
        {"endpoint": _sub()["endpoint"], "keys": {"p256dh": "BK/ey", "auth": "au"}},
        {"endpoint": _sub()["endpoint"], "keys": {"p256dh": "", "auth": "au"}},
        {"endpoint": _sub()["endpoint"], "keys": {"p256dh": "B" * 257, "auth": "au"}},
        {"endpoint": _sub()["endpoint"], "keys": {"p256dh": "BK", "auth": 5}},
        {"endpoint": _sub()["endpoint"], "keys": "nope"},
        {"endpoint": 7, "keys": _sub()["keys"]},
        {"endpoint": long_endpoint, "keys": _sub()["keys"]},
    ]
    for body in bad:
        with pytest.raises(SubscriptionError) as e:
            clean_subscription(body)
        message = str(e.value)
        assert message
        assert "push.example.com" not in message and "send" not in message


def test_second_instance_sees_writes(tmp_path):
    a, b = PushStore(tmp_path / "push.yml"), PushStore(tmp_path / "push.yml")
    a.add("phone1", _sub(1))
    assert b.all() == [("phone1", _sub(1))]
    assert b.drop_device("phone1") == 1
    assert a.all() == []


def test_corrupt_file_reads_empty_and_add_rewrites(tmp_path, caplog):
    path = tmp_path / "push.yml"
    path.write_text("[: not yaml", encoding="utf-8")
    store = PushStore(path)
    with caplog.at_level(logging.WARNING):
        assert store.all() == []
        assert store.counts() == {}
    warnings = [r for r in caplog.records if "push.yml unreadable" in r.getMessage()]
    assert [r.getMessage() for r in warnings] == ["push: push.yml unreadable, treated as empty"]
    store.add("phone1", _sub(1))
    assert store.all() == [("phone1", _sub(1))]
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["subscriptions"][0]["device"] == "phone1"


def test_wrong_shape_reads_empty(tmp_path):
    path = tmp_path / "push.yml"
    for text in ("- a\n- b\n", "subscriptions: 3\n",
                 "subscriptions:\n- {device: p, endpoint: https://x/1}\n"):
        path.write_text(text, encoding="utf-8")
        assert PushStore(path).all() == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_file_mode_private(tmp_path):
    path = tmp_path / "push.yml"
    PushStore(path).add("phone1", _sub(1))
    assert path.stat().st_mode & 0o777 == 0o600
