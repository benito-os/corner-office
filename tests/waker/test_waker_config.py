"""Config: the ``waker:`` and ``live_sessions:`` blocks (v0.14.0). Both off by default; absent = byte-for-byte round trip."""
from __future__ import annotations

from pathlib import Path

import pytest

from dragonos import config as cfgmod
from dragonos.config import LiveSessionsConfig, WakerConfig, WakerWorkConfig


def _write(tmp_path: Path, extra: str = "") -> Path:
    p = tmp_path / "config.yml"
    p.write_text(f"store: {(tmp_path / 'store').as_posix()}\n{extra}", encoding="utf-8")
    return p


def test_defaults_are_off():
    w = WakerConfig()
    assert w.enabled is False and w.work.enabled is False and w.ledger_push is False
    assert (w.max_per_hour, w.max_per_day, w.morning, w.triage_model) == (4, 24, "", "sonnet")
    assert w.work.model == "opus" and w.work.user == ""
    assert LiveSessionsConfig().enabled is False


def test_absent_blocks_load_defaults_and_save_nothing(tmp_path):
    p = _write(tmp_path)
    cfg = cfgmod.load(p)
    assert cfg.waker == WakerConfig() and cfg.live_sessions == LiveSessionsConfig()
    out = tmp_path / "out.yml"
    cfgmod.save(cfg, out)
    text = out.read_text(encoding="utf-8")
    assert "waker" not in text and "live_sessions" not in text


def test_false_shorthand(tmp_path):
    cfg = cfgmod.load(_write(tmp_path, "waker: false\nlive_sessions: false\n"))
    assert cfg.waker == WakerConfig() and cfg.live_sessions == LiveSessionsConfig()
    assert cfgmod.load(_write(tmp_path, "live_sessions: true\n")).live_sessions.enabled is True


def test_full_block_round_trip(tmp_path):
    p = _write(tmp_path, (
        "waker:\n  enabled: true\n  ledger_dir: /srv/ledger\n  ledger_push: true\n  max_per_hour: 2\n"
        "  morning: '06:30'\n  triage_model: sonnet\n  work:\n    enabled: true\n    user: dragonos-work\n"
        "    token_file: /etc/dragonos/work-pat\n    timeout_s: 3600\n"
        "live_sessions:\n  enabled: true\n  stale_minutes: 60\n"))
    cfg = cfgmod.load(p)
    w = cfg.waker
    assert w.enabled and w.ledger_push and w.max_per_hour == 2 and w.morning == "06:30"
    assert w.ledger_dir.as_posix() == "/srv/ledger"
    assert w.work == WakerWorkConfig(enabled=True, user="dragonos-work", token_file=Path("/etc/dragonos/work-pat"),
                                     timeout_s=3600)
    assert cfg.live_sessions == LiveSessionsConfig(enabled=True, stale_minutes=60)
    out = tmp_path / "out.yml"
    cfgmod.save(cfg, out)
    again = cfgmod.load(out)
    assert again.waker == cfg.waker and again.live_sessions == cfg.live_sessions


@pytest.mark.parametrize("block, msg", [
    ("waker:\n  bogus: 1\n", "waker: unknown key"),
    ("waker:\n  enabled: yes-please\n", "waker.enabled"),
    ("waker:\n  max_per_hour: 0\n", "waker.max_per_hour"),
    ("waker:\n  morning: '7am'\n", "waker.morning"),
    ("waker:\n  triage_model: '--dangerous'\n", "waker.triage_model"),
    ("waker:\n  work:\n    user: 'Root Shell'\n", "waker.work.user"),
    ("waker:\n  work:\n    nope: 1\n", "waker.work: unknown key"),
    ("live_sessions:\n  stale_minutes: -1\n", "live_sessions.stale_minutes"),
    ("waker: [1]\n", "waker must be a mapping"),
])
def test_bad_values_name_the_key(tmp_path, block, msg):
    with pytest.raises(ValueError, match=msg):
        cfgmod.load(_write(tmp_path, block))


def test_state_dir_default_is_under_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "c" / "config.yml"))
    assert cfgmod.waker_state_dir(WakerConfig()) == tmp_path / "c" / "waker"
    assert cfgmod.waker_state_dir(WakerConfig(state_dir=tmp_path / "s")) == tmp_path / "s"
