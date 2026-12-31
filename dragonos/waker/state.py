"""The waker's own files in its state dir: cursor, wake log, pause, locks, and the process runner."""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

CURSOR = "cursor.json"
WAKES = "wakes.jsonl"
WORKS = "work.jsonl"
PAUSED = "paused.json"
KEEP_DAYS = 30


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: object) -> datetime | None:
    if not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError, OSError):
        return default


def write_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def read_rows(path: Path) -> list[dict]:
    rows = []
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    except (FileNotFoundError, OSError):
        pass
    return rows


def append_row(path: Path, row: dict, now: datetime) -> None:
    """Append one row, dropping rows older than KEEP_DAYS (a row that spent a pre-approval line is kept: the
    line is single-use for good)."""
    keep_after = now - timedelta(days=KEEP_DAYS)
    rows = [r for r in read_rows(path) if r.get("preapproval") or (parse_iso(r.get("ts")) or now) >= keep_after]
    rows.append(row)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8")
    os.replace(tmp, path)


def counts(rows: list[dict], now: datetime, local_date: str) -> tuple[int, int]:
    """(rows in the rolling hour, rows on the local date ``local_date``)."""
    hour_ago = now - timedelta(hours=1)
    hour = sum(1 for r in rows if (parse_iso(r.get("ts")) or hour_ago) > hour_ago)
    day = sum(1 for r in rows if r.get("local_date") == local_date)
    return hour, day


class Busy(Exception):
    pass


class Lock:
    """A non-blocking exclusive lock on a file: flock on POSIX; elsewhere (tests on Windows) an O_EXCL file.
    ``Busy`` when another holder has it."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.fh = None
        self.made = False

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            import fcntl
        except ImportError:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                raise Busy(str(self.path)) from None
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            self.made = True
            return self
        self.fh = open(self.path, "a")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            self.fh = None
            raise Busy(str(self.path)) from None
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            self.fh.close()
        if self.made:
            try:
                self.path.unlink()
            except OSError:
                pass


# -- processes ---------------------------------------------------------------------------------------------------

@dataclass
class Proc:
    returncode: int
    stdout: str = ""
    stderr: str = ""


Runner = Callable[..., Proc]   # runner(argv, *, input, cwd, env, timeout) -> Proc


def run(argv: list[str], *, input: str | None = None, cwd: Path | None = None, env: dict | None = None,
        timeout: int | None = None) -> Proc:
    """The real runner: ``subprocess.run``; a timeout is returncode 124, a missing binary 127."""
    try:
        p = subprocess.run(argv, input=input, cwd=str(cwd) if cwd else None, env=env, timeout=timeout,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return Proc(124, "", f"timed out after {timeout} s")
    except OSError as e:
        return Proc(127, "", f"cannot run {argv[0]}: {e}")
    return Proc(p.returncode, p.stdout or "", p.stderr or "")


ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ", "CLAUDE_CODE_OAUTH_TOKEN",
            "SYSTEMROOT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")


def minimal_env(extra: dict | None = None) -> dict:
    """PATH, HOME, locale, TZ and the subscription token when set; never an API key."""
    env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
    env.update(extra or {})
    return env
