"""The confirmation file (design section 3): written by serve on a confirmed Publish of a release card whose app lists
``publish.commands``, read by the Phase 1 policy hook and by ``dragonos-release`` on the box.

``<confirm_dir>/<repo>/<tag>.json``, the exact Phase 1 section D fields, written atomically at 0644 (serve's unit has
umask 0077 and the hook runs as another uid). serve creates no folder: the folders are an owner set-up step, and a
missing, symlinked or foreign-owned folder refuses the write. The file is removed when the card closes, when the
publish fails or times out, and when its ``expires_at`` has passed (``sweep``)."""
from __future__ import annotations

import datetime as _dt
import os
import re
import stat
from pathlib import Path

from dragonos.release.model import (CLASS, CONFIRM_HOURS_MAX, HEX64_RE, PUBLISH, SCHEMA, SHA_RE, TAG_RE,
                                    safe_name)

FIELDS = ("schema", "class", "card_id", "repo", "tag", "tag_sha", "hub", "answer", "allow", "payload_digest",
          "confirmed_at", "expires_at", "written_by")
FILE_MODE = 0o644
STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class ConfirmRefused(Exception):
    """Why a confirmation cannot be written; the message names the fix."""


def stamp(when: _dt.datetime) -> str:
    return when.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_stamp(text: object) -> _dt.datetime | None:
    if not isinstance(text, str) or not STAMP_RE.fullmatch(text):
        return None
    return _dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)


def confirmation(block: dict, *, card_id: str, digest: str, confirmed_at: _dt.datetime, owner: str,
                 version: str) -> dict:
    """The file's content, keys in section D order."""
    hours = min(int(block["confirm_hours"]), CONFIRM_HOURS_MAX)
    at = confirmed_at.astimezone(_dt.timezone.utc).replace(microsecond=0)
    return {"schema": SCHEMA, "class": CLASS, "card_id": card_id,
            "repo": f"{owner}/{block['repo'].split('/')[-1]}", "tag": block["tag"], "tag_sha": block["tag_sha"],
            "hub": block["hub"], "answer": PUBLISH, "allow": list(block["allow"]), "payload_digest": digest,
            "confirmed_at": stamp(at), "expires_at": stamp(at + _dt.timedelta(hours=hours)),
            "written_by": f"dragonos serve {version}"}


def form_problem(data: object) -> str | None:
    """The section D form checks (the hook's): None when ``data`` would pass them."""
    if not isinstance(data, dict):
        return "not a JSON object"
    if sorted(data) != sorted(FIELDS):
        return "keys differ from section D"
    if data["schema"] != SCHEMA or isinstance(data["schema"], bool):
        return "schema is not the integer 1"
    if data["class"] != CLASS or data["answer"] != PUBLISH:
        return "class or answer is wrong"
    repo = data["repo"]
    if not isinstance(repo, str) or repo.count("/") != 1 or not all(safe_name(p) for p in repo.split("/")):
        return "repo is not owner/name"
    if not isinstance(data["tag"], str) or not TAG_RE.fullmatch(data["tag"]):
        return "tag is not vX.Y.Z"
    if not isinstance(data["tag_sha"], str) or not SHA_RE.fullmatch(data["tag_sha"]):
        return "tag_sha is not 40 lower-case hex"
    if not isinstance(data["payload_digest"], str) or not HEX64_RE.fullmatch(data["payload_digest"]):
        return "payload_digest is not 64 hex"
    if not isinstance(data["card_id"], str) or not data["card_id"]:
        return "card_id is empty"
    if not isinstance(data["hub"], str) or not data["hub"]:
        return "hub is empty"
    if not isinstance(data["allow"], list) or not all(isinstance(a, str) and a for a in data["allow"]):
        return "allow is not a list of command names"
    start, end = parse_stamp(data["confirmed_at"]), parse_stamp(data["expires_at"])
    if start is None or end is None or not start < end:
        return "confirmed_at / expires_at are not UTC seconds with Z, in order"
    if end - start > _dt.timedelta(hours=CONFIRM_HOURS_MAX):
        return f"life over {CONFIRM_HOURS_MAX} hours"
    return None


def path_for(confirm_dir: Path, repo_name: str, tag: str) -> Path:
    if not safe_name(repo_name) or not safe_name(tag) or not TAG_RE.fullmatch(tag):
        raise ConfirmRefused(f"repo {repo_name!r} or tag {tag!r} cannot name a confirmation file")
    return Path(confirm_dir) / repo_name / f"{tag}.json"


def _trusted_dir(path: Path, uid: int) -> str | None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return f"{path} does not exist (fix: run release-setup.sh on the box; serve creates no folder)"
    except OSError as e:
        return f"{path} is not readable: {e.strerror or e}"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return f"{path} is a symlink or not a folder (fix: make it a real folder owned by root or dragonos)"
    if st.st_uid not in (0, uid):
        return f"{path} is owned by uid {st.st_uid}, not root or this desk (fix: chown it)"
    if st.st_mode & 0o022:
        return f"{path} is writable by its group or others (fix: chmod 0755)"
    return None


def folder_problem(confirm_dir: Path, repo_name: str, *, uid: int | None = None) -> str | None:
    """None when ``<confirm_dir>`` and ``<confirm_dir>/<repo>`` are real folders owned by root or serve's own uid and
    the repo folder is writable; else why not, naming the fix."""
    uid = os.geteuid() if uid is None and hasattr(os, "geteuid") else (uid or 0)
    if not safe_name(repo_name):
        return f"repo {repo_name!r} cannot name a folder"
    for path in (Path(confirm_dir), Path(confirm_dir) / repo_name):
        problem = _trusted_dir(path, uid)
        if problem:
            return problem
    if not os.access(Path(confirm_dir) / repo_name, os.W_OK):
        return f"{Path(confirm_dir) / repo_name} is not writable by this desk (fix: chown it to dragonos)"
    return None


def write(confirm_dir: Path, repo_name: str, tag: str, data: dict, *, uid: int | None = None) -> Path:
    """Write ``data`` atomically at 0644; a newer confirm for the same tag replaces the older file. Raises
    ``ConfirmRefused`` (folder or form) or ``OSError``."""
    problem = form_problem(data) or folder_problem(confirm_dir, repo_name, uid=uid)
    if problem:
        raise ConfirmRefused(problem)
    target = path_for(confirm_dir, repo_name, tag)
    tmp = target.with_name(f".{tag}.json.{os.getpid()}.tmp")
    import json
    raw = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    try:
        tmp.unlink()   # a leftover of a crashed write by this pid
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, FILE_MODE)
    try:
        os.fchmod(fd, FILE_MODE)   # the unit's umask is 0077
        os.write(fd, raw)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.replace(tmp, target)
    try:
        dfd = os.open(target.parent, os.O_RDONLY)
    except OSError:
        return target
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)
    return target


def unlink(path: object, confirm_dir: Path) -> bool:
    """Remove a confirmation file; True when one was removed. Only ``<confirm_dir>/<repo>/<name>.json`` (a path a
    card names is never trusted beyond that), and never through a symlinked folder."""
    if not isinstance(path, str) or not path.endswith(".json"):
        return False
    target = Path(path)
    if target.parent.parent != Path(confirm_dir) or not safe_name(target.parent.name) \
            or target.parent.is_symlink() or not safe_name(target.name):
        return False
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return False


def sweep(confirm_dir: Path, repo_names, keep: set[str], now: _dt.datetime, *, expire_kept: bool = True) -> list[str]:
    """Remove every ``*.json`` in a configured repo folder that no in-progress card names (``keep``, paths as text),
    and any whose ``expires_at`` has passed (with ``expire_kept`` false, a kept file stays: its card's own close
    removes it with a ledger line). A folder that is missing or not trusted is skipped. The removed paths."""
    import json
    removed = []
    for name in sorted(set(repo_names)):
        folder = Path(confirm_dir) / name
        if not safe_name(name) or not folder.is_dir() or folder.is_symlink():
            continue
        for path in sorted(folder.glob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            expired = False
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                end = parse_stamp(data.get("expires_at")) if isinstance(data, dict) else None
                expired = end is None or end <= now
            except (OSError, ValueError):
                expired = True
            if str(path) not in keep or (expired and expire_kept):
                if unlink(str(path), confirm_dir):
                    removed.append(str(path))
    return removed
