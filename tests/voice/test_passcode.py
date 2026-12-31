"""Spoken passcode (ported from Dragon tests/test_passcode.py): normalise, hash, verify, lockout,
reload on rotation, CLI."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from dragonos.voice import passcode
from dragonos.voice.passcode import Elevation, PasscodeError, normalize_passcode


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# --- normalise -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("spoken,canon", [
    ("Correct Horse", "correcthorse"),
    ("correct, horse!", "correcthorse"),
    ("  correct   horse ", "correcthorse"),
    ("blue four seven", "blue47"),
    ("blue 4 7", "blue47"),
    ("blue 47", "blue47"),
    ("twenty one pilots", "21pilots"),
    ("21 pilots", "21pilots"),
    ("twenty-one pilots", "21pilots"),
    ("ninety nine", "99"),
    ("zero zero seven", "007"),
    ("twelve monkeys", "12monkeys"),
    ("eighty", "80"),
])
def test_normalize_maps_number_words_and_drops_punctuation(spoken, canon):
    assert normalize_passcode(spoken) == canon


def test_normalize_non_string_is_empty():
    assert normalize_passcode(None) == ""  # type: ignore[arg-type]


# --- validation ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["", "abc", "a b c d e", "12345", "ship it", "cancel", "ship it approve",
                                 "undo later", "help start", "skip hold deny"])
def test_validate_rejects_short_or_command_only(bad):
    with pytest.raises(PasscodeError):
        passcode.validate(bad, phrase="ship it")


def test_validate_rejects_custom_phrase_words():
    with pytest.raises(PasscodeError):
        passcode.validate("make so", phrase="make so")
    passcode.validate("make so blue", phrase="make so")  # one non-command word: fine


@pytest.mark.parametrize("ok", ["correct horse", "blue four seven", "cancel the moon", "ship it 4747"])
def test_validate_accepts(ok):
    passcode.validate(ok, phrase="ship it")


# --- store ------------------------------------------------------------------------------------------------

def test_set_writes_scrypt_record_never_the_passcode(tmp_path):
    p = tmp_path / "passcode.json"
    passcode.write_passcode(p, "Correct Horse", phrase="ship it")
    raw = p.read_text(encoding="utf-8")
    assert "correct" not in raw.lower() and "horse" not in raw.lower()
    rec = json.loads(raw)
    assert rec["kdf"] == "scrypt" and (rec["n"], rec["r"], rec["p"]) == (2 ** 14, 8, 1)
    assert len(bytes.fromhex(rec["salt"])) == 16 and len(bytes.fromhex(rec["hash"])) == 32
    if os.name != "nt":
        assert (p.stat().st_mode & 0o777) == 0o600


def test_two_sets_use_different_salts(tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    passcode.write_passcode(a, "correct horse")
    passcode.write_passcode(b, "correct horse")
    assert json.loads(a.read_text())["salt"] != json.loads(b.read_text())["salt"]


def test_verify_accepts_spoken_variants(tmp_path):
    p = tmp_path / "passcode.json"
    passcode.write_passcode(p, "blue four seven")
    e = Elevation(str(p), clock=Clock())
    assert e.is_set()
    for said in ("blue four seven", "Blue 47.", "blue 4 7"):
        assert e.check(said) == "ok", said


def test_unset_when_no_file(tmp_path):
    e = Elevation(str(tmp_path / "none.json"), clock=Clock())
    assert not e.is_set()
    assert e.check("anything at all") == "unset"
    assert not Elevation("", clock=Clock()).is_set()


def test_malformed_file_is_unset(tmp_path):
    p = tmp_path / "passcode.json"
    for junk in ("not json", "[]", '{"kdf": "md5"}', '{"kdf":"scrypt","salt":"zz","hash":"00","n":16384,"r":8,"p":1}'):
        p.write_text(junk, encoding="utf-8")
        assert not Elevation(str(p), clock=Clock()).is_set(), junk


def test_compare_uses_hmac_compare_digest(tmp_path, monkeypatch):
    p = tmp_path / "passcode.json"
    passcode.write_passcode(p, "correct horse")
    calls = []
    real = passcode.hmac.compare_digest

    def spy(a, b):
        calls.append(1)
        return real(a, b)
    monkeypatch.setattr(passcode.hmac, "compare_digest", spy)
    Elevation(str(p), clock=Clock()).check("correct horse")
    assert calls


# --- reload on rotation -------------------------------------------------------------------------------------

def test_rotation_reloads_on_mtime_change(tmp_path):
    p = tmp_path / "passcode.json"
    passcode.write_passcode(p, "correct horse")
    e = Elevation(str(p), clock=Clock())
    assert e.check("correct horse") == "ok"
    passcode.write_passcode(p, "battery staple")
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))  # a coarse filesystem clock
    assert e.check("battery staple") == "ok"
    assert e.check("correct horse") == "wrong"
    passcode.clear_passcode(p)
    assert not e.is_set() and e.check("battery staple") == "unset"


# --- lockout ------------------------------------------------------------------------------------------------

def test_three_strikes_lock_for_ten_minutes(tmp_path):
    p = tmp_path / "passcode.json"
    passcode.write_passcode(p, "correct horse")
    clock = Clock()
    e = Elevation(str(p), clock=clock)
    assert [e.check("wrong one"), e.check("wrong two")] == ["wrong", "wrong"]
    assert not e.locked()
    assert e.check("wrong three") == "locked"   # the third strike locks
    assert e.locked()
    assert e.check("correct horse") == "locked"  # even the right one, while locked
    clock.now += passcode.LOCKOUT_S - 1
    assert e.check("correct horse") == "locked"
    clock.now += 2
    assert not e.locked()
    assert e.check("correct horse") == "ok"
    assert passcode.LOCKOUT_S == 600 and passcode.MAX_STRIKES == 3


def test_strikes_reset_on_success(tmp_path):
    p = tmp_path / "passcode.json"
    passcode.write_passcode(p, "correct horse")
    e = Elevation(str(p), clock=Clock())
    assert e.check("nope nope") == "wrong"
    assert e.check("nope again") == "wrong"
    assert e.check("correct horse") == "ok"
    assert e.check("nope nope") == "wrong" and e.check("nope again") == "wrong"
    assert not e.locked()


def test_strikes_count_across_any_window(tmp_path):
    p = tmp_path / "passcode.json"
    passcode.write_passcode(p, "correct horse")
    clock = Clock()
    e = Elevation(str(p), clock=clock)
    e.check("one wrong")
    clock.now += 3600
    e.check("two wrong")
    clock.now += 3600
    assert e.check("three wrong") == "locked"


def test_lock_file_written_for_status_and_honoured_after_restart(tmp_path, monkeypatch):
    p = tmp_path / "passcode.json"
    passcode.write_passcode(p, "correct horse")
    e = Elevation(str(p), clock=Clock())
    for w in ("a wrong", "b wrong", "c wrong"):
        e.check(w)
    lock = passcode.lock_path(p)
    assert lock.is_file()
    assert "wrong" not in lock.read_text()
    e2 = Elevation(str(p), clock=Clock())  # a restarted server keeps the lock
    assert e2.locked()
    st = passcode.status(p)
    assert "set" in st and "locked" in st and "hash" not in st and json.loads(p.read_text())["hash"] not in st


def test_success_clears_lock_file(tmp_path):
    p = tmp_path / "passcode.json"
    passcode.write_passcode(p, "correct horse")
    clock = Clock()
    e = Elevation(str(p), clock=clock)
    for w in ("a wrong", "b wrong", "c wrong"):
        e.check(w)
    clock.now += passcode.LOCKOUT_S + 1
    assert e.check("correct horse") == "ok"
    assert not passcode.lock_path(p).exists()


def test_empty_secret_is_not_a_strike(tmp_path):
    p = tmp_path / "passcode.json"
    passcode.write_passcode(p, "correct horse")
    e = Elevation(str(p), clock=Clock())
    for _ in range(5):
        assert e.check("") == "empty"
    assert not e.locked()


# --- CLI ------------------------------------------------------------------------------------------------------

@pytest.fixture
def cfg_dir(tmp_path, monkeypatch):
    """DRAGONOS_CONFIG in tmp_path: the passcode file is <config dir>/passcode.json, never ~/.dragonos."""
    d = tmp_path / "cfg"
    monkeypatch.setenv("DRAGONOS_CONFIG", str(d / "config.yml"))
    return d


def _answers(monkeypatch, *said):
    it = iter(said)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(it))


def test_default_path_is_beside_the_config(cfg_dir):
    assert passcode.default_path() == cfg_dir / "passcode.json"


def test_cli_set_status_clear(cfg_dir, monkeypatch, capsys):
    from dragonos.cli import main
    p = cfg_dir / "passcode.json"
    _answers(monkeypatch, "correct horse", "correct horse")
    assert main(["passcode", "set"]) == 0
    assert p.is_file()
    assert main(["passcode", "status"]) == 0
    out = capsys.readouterr().out
    assert "passcode: set" in out and "correct" not in out and json.loads(p.read_text())["hash"] not in out
    assert main(["passcode", "clear"]) == 0
    assert not p.exists()
    assert main(["passcode", "status"]) == 0
    assert "passcode: not set" in capsys.readouterr().out
    assert main(["passcode", "clear"]) == 0
    assert "no passcode was set" in capsys.readouterr().out


def test_cli_set_refuses_mismatch_and_weak(cfg_dir, monkeypatch, capsys):
    from dragonos.cli import main
    p = cfg_dir / "passcode.json"
    _answers(monkeypatch, "correct horse", "correct hose")
    assert main(["passcode", "set"]) != 0
    assert not p.exists()
    assert "error: the two entries differ; nothing changed" in capsys.readouterr().err
    _answers(monkeypatch, "ship it", "ship it")
    assert main(["passcode", "set"]) != 0
    err = capsys.readouterr()
    assert "nothing changed" in err.err and "only command words" in err.err
    assert "ship it" not in err.out and "correct hose" not in err.out + err.err
    assert not p.exists()


def test_cli_reads_phrase_from_config(cfg_dir, monkeypatch, capsys):
    from dragonos.cli import main
    cfg_dir.mkdir()
    (cfg_dir / "config.yml").write_text(
        f"store: {(cfg_dir / 'store').as_posix()}\nvoice:\n  phrase: make so\n", encoding="utf-8")
    _answers(monkeypatch, "make so", "make so")
    assert main(["passcode", "set"]) != 0  # the configured phrase is a command word
    _answers(monkeypatch, "purple rain", "purple rain")
    assert main(["passcode", "set"]) == 0
    assert (cfg_dir / "passcode.json").is_file()


def test_scrypt_cost_is_reasonable(tmp_path):
    p = tmp_path / "passcode.json"
    passcode.write_passcode(p, "correct horse")
    e = Elevation(str(p), clock=Clock())
    t = time.perf_counter()
    e.check("correct horse")
    assert time.perf_counter() - t < 2.0
    assert Path(p).is_file()
