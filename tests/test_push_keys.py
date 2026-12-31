"""Plan 5b Task 5: the VAPID key pair and the push status line."""
from __future__ import annotations

import base64
import json
import logging
import os

import pytest

from dragonos import push
from dragonos.push import PushUnavailable, VapidKeys, load_keys, make_keys, status_line
from dragonos.push_store import PushStore


def _sub(n: int) -> dict:
    return {"endpoint": f"https://push.example.com/send/{n}", "keys": {"p256dh": f"BKey{n}", "auth": f"au{n}"}}


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def test_vapid_path(monkeypatch, tmp_path):
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    assert push.vapid_path() == tmp_path / "cfg" / "vapid.json"


def test_make_keys_creates_once_and_keeps(tmp_path):
    pytest.importorskip("cryptography")
    path = tmp_path / "cfg" / "vapid.json"
    keys, created = make_keys(path)
    assert created is True
    again, created2 = make_keys(path)
    assert created2 is False and again == keys
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data) == {"public", "private"}
    assert data == {"public": keys.public, "private": keys.private}
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600


def test_public_key_is_uncompressed_p256(tmp_path):
    pytest.importorskip("cryptography")
    keys, _ = make_keys(tmp_path / "vapid.json")
    assert "=" not in keys.public and "=" not in keys.private
    pub = _unb64(keys.public)
    assert len(pub) == 65 and pub[0] == 0x04
    assert len(_unb64(keys.private)) == 32


def test_private_key_matches_public(tmp_path):
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    keys, _ = make_keys(tmp_path / "vapid.json")
    key = ec.derive_private_key(int.from_bytes(_unb64(keys.private), "big"), ec.SECP256R1())
    pub = key.public_key().public_bytes(serialization.Encoding.X962,
                                        serialization.PublicFormat.UncompressedPoint)
    assert pub == _unb64(keys.public)


def test_repr_hides_private():
    keys = VapidKeys(public="PUBLICVALUE", private="PRIVATEVALUE")
    assert "PRIVATEVALUE" not in repr(keys) and "PUBLICVALUE" in repr(keys)


def test_make_keys_without_crypto_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(push, "have_crypto", lambda: False)
    with pytest.raises(PushUnavailable) as exc:
        make_keys(tmp_path / "vapid.json")
    assert str(exc.value) == 'push: cryptography not installed (pip install "dragonos[push]")'
    assert not (tmp_path / "vapid.json").exists()


def test_load_keys_absent_and_malformed(tmp_path, caplog):
    path = tmp_path / "vapid.json"
    assert load_keys(path) is None
    path.write_text('{"public": "x", "private": "SECRETBITS"}', encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="dragonos.push"):
        assert load_keys(path) is None
    assert len(caplog.records) == 1 and "SECRETBITS" not in caplog.text
    path.write_text("not json", encoding="utf-8")
    assert load_keys(path) is None


def test_load_keys_non_utf8_is_none_with_one_warning(tmp_path, caplog):
    path = tmp_path / "vapid.json"
    path.write_bytes(b"\xff\xfe\x00garbage\x80")
    with caplog.at_level(logging.WARNING, logger="dragonos.push"):
        assert load_keys(path) is None
    assert len(caplog.records) == 1


def test_load_keys_directory_is_none(tmp_path):
    (tmp_path / "vapid.json").mkdir()
    assert load_keys(tmp_path / "vapid.json") is None


def test_make_keys_replaces_malformed_file(tmp_path):
    pytest.importorskip("cryptography")
    path = tmp_path / "vapid.json"
    path.write_text("{}", encoding="utf-8")
    keys, created = make_keys(path)
    assert created is True and load_keys(path) == keys


def test_status_line_three_states(monkeypatch, tmp_path):
    pytest.importorskip("cryptography")
    keys_path = tmp_path / "vapid.json"
    subs = PushStore(tmp_path / "push.yml")
    monkeypatch.setattr(push, "have_webpush", lambda: False)
    assert status_line(keys_path, subs) == "push: extra not installed"
    monkeypatch.setattr(push, "have_webpush", lambda: True)
    assert status_line(keys_path, subs) == "push: no keys (dragonos push keys)"
    make_keys(keys_path)
    subs.add("phone1", _sub(1))
    subs.add("phone1", _sub(2))
    assert status_line(keys_path, subs) == "push: on, 2 subscriptions on 1 devices"
