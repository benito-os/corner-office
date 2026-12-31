"""Spoken passcode: the second factor that lets the TV allow a laptop tool the voice allowlist refuses.

A laptop permission prompt that
``bridge_api.voice_allowable`` rejects (PowerShell, git push, mail send, files outside the project, ...)
can be allowed from the TV with "<phrase> allow <passcode>", but only while a passcode is set. With no
passcode file such prompts stay keyboard-only, exactly as before.

The store is ``default_path()`` (``<config dir>/passcode.json``, beside config.yml): scrypt (n=2**14,
r=8, p=1, 16-byte salt) of the normalised passcode, never the passcode itself. ``normalize_passcode``
lowercases, drops punctuation and spaces and maps number words to digits, so speech-to-text giving "4" or "four"
(or "twenty one" / "21") hashes the same. The server re-reads the file when its mtime changes, so
rotating it (``dragonos passcode set``) needs no restart.

Lockout: MAX_STRIKES wrong passcodes (over any time span; a success resets the count) lock elevation
for LOCKOUT_S. The lock lives in the server's memory and is mirrored to a small lock file next to the
store (wall-clock expiry only) so ``status`` can show it and a restart keeps it. A wrong passcode never
says how close it was.

CLI: ``dragonos passcode set|clear|status`` (dragonos/cli.py). DragonOS 4b: not wired to any endpoint yet
(laptop prompts arrive in 4c).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from dragonos.desk.devices import write_private

log = logging.getLogger("dragonos.voice.passcode")

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
SALT_BYTES = 16
HASH_BYTES = 32
MIN_CHARS = 6            # letters/digits after normalising
MAX_STRIKES = 3
LOCKOUT_S = 600.0

# Words the TV already listens for. A passcode made only of these (plus the phrase's words) is refused:
# said after "ship it allow" it would read as a command, and it is the first thing anyone would guess.
COMMAND_WORDS: frozenset[str] = frozenset({
    "ship", "it", "approve", "deny", "skip", "hold", "cancel", "help", "later", "undo", "start", "allow",
})

_UNITS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
          "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty")
NUMBER_WORDS: dict[str, int] = {w: i for i, w in enumerate(_UNITS)}
TENS_WORDS: dict[str, int] = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
                              "seventy": 70, "eighty": 80, "ninety": 90}
NUMBER_WORDS.update(TENS_WORDS)


class PasscodeError(ValueError):
    """A passcode that may not be set (too short, only command words, the two entries differ)."""


def _words(text: object) -> list[str]:
    """Lowercase words: dashes split words ("twenty-one"), other punctuation, symbols and format characters
    go, and each number word becomes its digits ("twenty one" -> "21", "four" -> "4")."""
    if not isinstance(text, str):
        return []
    out = []
    for ch in text.lower():
        cat = unicodedata.category(ch)
        if cat == "Pd" or ch.isspace():
            out.append(" ")
        elif ch.isalnum():
            out.append(ch)
    raw = "".join(out).split()
    words: list[str] = []
    i = 0
    while i < len(raw):
        w = raw[i]
        nxt = raw[i + 1] if i + 1 < len(raw) else ""
        if w in TENS_WORDS and NUMBER_WORDS.get(nxt, 0) in range(1, 10):
            words.append(str(TENS_WORDS[w] + NUMBER_WORDS[nxt]))
            i += 2
            continue
        words.append(str(NUMBER_WORDS[w]) if w in NUMBER_WORDS else w)
        i += 1
    return words


def normalize_passcode(text: object) -> str:
    """The canonical form that is hashed: the words of ``_words`` run together (spacing is up to STT)."""
    return "".join(_words(text))


def validate(text: str, phrase: str = "ship it") -> str:
    """The canonical form of an acceptable passcode, else PasscodeError (the message never repeats it)."""
    canon = normalize_passcode(text)
    if len(canon) < MIN_CHARS:
        raise PasscodeError(f"a passcode needs at least {MIN_CHARS} letters or digits")
    banned = COMMAND_WORDS | set(_words(phrase))
    if all(w in banned for w in _words(text)):
        raise PasscodeError("a passcode cannot be only command words or the confirmation phrase")
    return canon


def _derive(canon: str, salt: bytes, n: int = SCRYPT_N, r: int = SCRYPT_R, p: int = SCRYPT_P) -> bytes:
    return hashlib.scrypt(canon.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024,
                          dklen=HASH_BYTES)


def write_passcode(path: str | Path, text: str, phrase: str = "ship it") -> None:
    """Hash and store a new passcode (rotation = writing a new one)."""
    canon = validate(text, phrase)
    salt = secrets.token_bytes(SALT_BYTES)
    rec = {"v": 1, "kdf": "scrypt", "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P, "salt": salt.hex(),
           "hash": _derive(canon, salt).hex(), "set_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    write_private(Path(path), json.dumps(rec, indent=1))
    try:
        lock_path(path).unlink()  # a new passcode starts with a clean slate
    except FileNotFoundError:
        pass


def clear_passcode(path: str | Path) -> bool:
    """Remove the store (elevation off); True if there was one."""
    removed = False
    for p in (Path(path), lock_path(path)):
        try:
            p.unlink()
            removed = removed or p == Path(path)
        except FileNotFoundError:
            pass
    return removed


def lock_path(path: str | Path) -> Path:
    p = Path(path)
    return p.with_name(p.stem + "-lock.json")


def _read_record(path: Path) -> dict | None:
    """The stored record if it is well formed, else None (logged; never the contents)."""
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log.warning("passcode file %s unreadable: %s", path, type(e).__name__)
        return None
    try:
        ok = (isinstance(rec, dict) and rec.get("kdf") == "scrypt"
              and (rec.get("n"), rec.get("r"), rec.get("p")) == (SCRYPT_N, SCRYPT_R, SCRYPT_P)
              and len(bytes.fromhex(rec["salt"])) == SALT_BYTES and len(bytes.fromhex(rec["hash"])) == HASH_BYTES)
    except (KeyError, TypeError, ValueError):
        ok = False
    if not ok:
        log.warning("passcode file %s is malformed; elevation stays off", path)
        return None
    return rec


def _read_lock(path: str | Path) -> float:
    """Wall-clock end of a lockout recorded next to the store, or 0."""
    try:
        v = json.loads(lock_path(path).read_text(encoding="utf-8")).get("locked_until")
    except (OSError, ValueError, AttributeError):
        return 0.0
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


class Elevation:
    """The server's view of the passcode: loaded lazily, re-read when the file's mtime changes, plus the
    strike count and lockout. ``check`` runs scrypt: call it off the event loop."""

    def __init__(self, path: str, clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time) -> None:
        self.path = path
        self.clock = clock
        self.wall = wall
        self._stamp: tuple[int, int] | None = None
        self._rec: dict | None = None
        self.strikes = 0
        self._locked_until: float | None = None
        left = _read_lock(path) - wall() if path else 0.0
        if left > 0:  # a restarted server keeps an unexpired lock
            self._locked_until = clock() + min(left, LOCKOUT_S)

    def _load(self) -> dict | None:
        if not self.path:
            return None
        try:
            st = os.stat(self.path)
        except OSError:
            self._stamp, self._rec = None, None
            return None
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp != self._stamp:
            self._stamp = stamp
            self._rec = _read_record(Path(self.path))
            log.info("passcode %s", "loaded" if self._rec is not None else "not usable")
        return self._rec

    def is_set(self) -> bool:
        return self._load() is not None

    def locked(self) -> bool:
        if self._locked_until is None:
            return False
        if self.clock() >= self._locked_until:
            self._locked_until = None
            self._write_lock(None)
            return False
        return True

    def _write_lock(self, until_wall: float | None) -> None:
        if not self.path:
            return
        try:
            if until_wall is None:
                lock_path(self.path).unlink(missing_ok=True)
            else:
                write_private(lock_path(self.path), json.dumps({"locked_until": until_wall}))
        except OSError as e:
            log.warning("could not update the passcode lock file: %s", type(e).__name__)

    def check(self, said: str) -> str:
        """"ok" | "wrong" | "locked" (now, or the strike that just locked it) | "empty" (no words: never a
        strike) | "unset" (no usable passcode). Only "ok" elevates."""
        if self.locked():
            return "locked"
        rec = self._load()
        if rec is None:
            return "unset"
        canon = normalize_passcode(said)
        if not canon:
            return "empty"
        got = _derive(canon, bytes.fromhex(rec["salt"]))
        if hmac.compare_digest(got, bytes.fromhex(rec["hash"])):
            if self.strikes:
                log.info("passcode accepted; strikes reset")
            self.strikes = 0
            self._write_lock(None)
            return "ok"
        self.strikes += 1
        log.warning("wrong passcode (strike %d of %d)", self.strikes, MAX_STRIKES)
        if self.strikes >= MAX_STRIKES:
            self.strikes = 0
            self._locked_until = self.clock() + LOCKOUT_S
            self._write_lock(self.wall() + LOCKOUT_S)
            log.warning("passcode locked for %.0f s", LOCKOUT_S)
            return "locked"
        return "wrong"


def status(path: str | Path, wall: Callable[[], float] = time.time) -> str:
    """Two lines for the owner: set or not (and since when), locked or not. Never the hash."""
    rec = _read_record(Path(path))
    lines = [f"passcode: set (since {rec.get('set_at', '?')})" if rec else "passcode: not set",
             f"file: {path}"]
    left = _read_lock(path) - wall()
    lines.append(f"elevation: locked for {int(left // 60) + 1} more minute(s)" if left > 0
                 else "elevation: not locked")
    return "\n".join(lines)


def default_path() -> Path:
    """``<config dir>/passcode.json``: beside config.yml (``DRAGONOS_CONFIG``'s folder or ~/.dragonos)."""
    from dragonos.config import config_dir
    return config_dir() / "passcode.json"
