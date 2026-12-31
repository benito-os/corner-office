"""The ledger clone (``waker.ledger_dir``): LEDGER.md (append-only), NOW.md (fixed fields), jobs/<item>.md.

Model text is sanitised before it lands here: one line, clipped, and never the ``PREAPPROVE`` token, so only the
owner can write a pre-approval line (``- <YYYY-MM-DD> OWNER PREAPPROVE merge <plan-id> <item-id>``; it covers that
one item, once). Job notes never carry a ``wake after:`` line from model text; only the launcher writes those.
"""
from __future__ import annotations

import logging
import re
import subprocess
from pathlib import Path

from dragonos.waker.cards import clip, redact

log = logging.getLogger("dragonos.waker")

AUTHOR = ("Dragon waker", "dragon-waker@localhost")
PREAPPROVE_TOKEN_RE = re.compile(r"(?i)pre[\s_-]*approve")
PREAPPROVE_LINE_RE = re.compile(r"- \d{4}-\d{2}-\d{2} OWNER PREAPPROVE merge ([A-Za-z0-9._-]{1,64}) "
                                r"([A-Za-z0-9._@-]{1,80})")
WAKE_AFTER_LINE_RE = re.compile(r"(?i)^\s*[-*]?\s*wake\s*after\s*:")
TAIL = 40


def sanitize(text: object, n: int = 400) -> str:
    text = " ".join(str(text or "").split())
    text = PREAPPROVE_TOKEN_RE.sub("pre-ok", text)
    return clip(redact(text), n)


def _git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), "-c", f"user.name={AUTHOR[0]}", "-c", f"user.email={AUTHOR[1]}",
                           *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout)


def usable(ledger_dir: Path | None) -> bool:
    return ledger_dir is not None and (Path(ledger_dir) / ".git").exists()


def tail(ledger_dir: Path | None, n: int = TAIL) -> list[str]:
    if not usable(ledger_dir):
        return []
    try:
        lines = (Path(ledger_dir) / "LEDGER.md").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [ln for ln in lines if ln.strip()][-n:]


def now_md(ledger_dir: Path | None) -> str:
    if not usable(ledger_dir):
        return ""
    try:
        return (Path(ledger_dir) / "NOW.md").read_text(encoding="utf-8")
    except OSError:
        return ""


def preapproved(ledger_dir: Path | None, plan: str, item: str) -> str:
    """The owner's line ``- <date> OWNER PREAPPROVE merge <plan> <item>`` (exactly), or "". The caller spends it
    once: the same line never approves a second merge."""
    if not usable(ledger_dir):
        return ""
    try:
        lines = (Path(ledger_dir) / "LEDGER.md").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for ln in lines:
        m = PREAPPROVE_LINE_RE.fullmatch(ln.rstrip())
        if m and m.group(1) == plan and m.group(2) == item:
            return ln.rstrip()
    return ""


def pull(ledger_dir: Path | None) -> None:
    if usable(ledger_dir):
        try:
            p = _git(Path(ledger_dir), "pull", "--ff-only", "-q")
            if p.returncode != 0:
                log.warning("waker: ledger pull failed: %s", p.stderr.strip()[:200])
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("waker: ledger pull failed: %s", e)


def append(ledger_dir: Path, line: str) -> None:
    path = Path(ledger_dir) / "LEDGER.md"
    old = path.read_text(encoding="utf-8") if path.exists() else "# LEDGER\n\n"
    if old and not old.endswith("\n"):
        old += "\n"
    path.write_text(old + line + "\n", encoding="utf-8", newline="\n")


def write_now(ledger_dir: Path, fields: dict[str, str], why: list[str]) -> None:
    lines = ["# NOW", ""]
    for k in ("Doing", "Waiting on you", "Last woke", "Next check", "Health", "Now"):
        lines.append(f"- {k}: {sanitize(fields.get(k, ''), 600) or '-'}")
    lines += ["", "## Why (last 5 ledger lines)", "", *(why[-5:] or ["- (none yet)"]), ""]
    (Path(ledger_dir) / "NOW.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")


def write_job(ledger_dir: Path, item: str, plan: str, note: str, when: str) -> Path:
    jobs = Path(ledger_dir) / "jobs"
    jobs.mkdir(exist_ok=True)
    path = jobs / f"{item}.md"
    body = "\n".join(PREAPPROVE_TOKEN_RE.sub("pre-ok", redact(ln)) for ln in clip(note, 4000).splitlines()
                     if not WAKE_AFTER_LINE_RE.match(ln))
    path.write_text(f"# Job {item}\n\n- plan: {plan}\n- requested: {when}\n- branch: dragon/{item}\n\n{body}\n",
                    encoding="utf-8", newline="\n")
    return path


def commit(ledger_dir: Path, paths: list[Path], message: str, *, push: bool) -> str:
    """git add ``paths`` only, commit, push when asked; the new HEAD ("" on failure)."""
    repo = Path(ledger_dir)
    rel = [str(Path(p).resolve().relative_to(repo.resolve())).replace("\\", "/") for p in paths]
    try:
        _git(repo, "add", "--", *rel)
        c = _git(repo, "commit", "-q", "-m", sanitize(message, 200), "--", *rel)
        if c.returncode != 0 and "nothing" not in (c.stdout + c.stderr):
            log.warning("waker: ledger commit failed: %s", (c.stderr or c.stdout).strip()[:200])
        if push:
            p = _git(repo, "push", "-q", "origin", "HEAD")
            if p.returncode != 0:
                log.warning("waker: ledger push failed: %s", p.stderr.strip()[:200])
        h = _git(repo, "rev-parse", "HEAD")
        return h.stdout.strip() if h.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("waker: ledger commit failed: %s", e)
        return ""
