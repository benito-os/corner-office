"""Shared builders for the release tests: an app, facts, a good evidence file, a temporary git repo. No network."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from dragonos.config import ReleaseApp, ReleasesConfig
from dragonos.release.model import ReleaseFacts

FROM_SHA = "a" * 40
TO_SHA = "b" * 40
REVIEWED = "c" * 40
NOW = "2026-11-27T12:00:00Z"


def app(**kw) -> ReleaseApp:
    base = dict(name="dragonos", repo="acme-labs/dragonos", platform="box", customer_facing=False,
                version=(("kind", "self"), ("src_dir", "/opt/dragonos/src")),
                version_file=("dragonos/__init__.py", '__version__ = "(.+)"'),
                publish_commands=("git-tag-push", "box-tagged-deploy"),
                customer_paths=("dragonos/desk/web/", "tv/"))
    base.update(kw)
    return ReleaseApp(**base)


def releases(tmp: Path | None = None, **kw) -> ReleasesConfig:
    a = kw.pop("apps", None) or {"dragonos": app()}
    return ReleasesConfig(enabled=kw.pop("enabled", True), owner="acme-labs",
                          confirm_dir=(tmp / "releases") if tmp else Path("/nonexistent/releases"), apps=a, **kw)


EVIDENCE = """---
release: v0.18.0
from: v0.17.0
reviewed_sha: {reviewed}
reviewer: hub reviewer, high
verdict: publish
---
## Environment
Box test VM, store copy from Monday.
## Exercised
Planner on phone and desk.
## Results
All green.
## Not tested
Push on iOS.
## Review
### Read
The full diff from v0.17.0.
### Would hold back
nothing
"""


def evidence(reviewed: str = REVIEWED) -> str:
    return EVIDENCE.format(reviewed=reviewed)


def facts(**kw) -> ReleaseFacts:
    base = dict(repo="acme-labs/dragonos", from_tag="v0.17.0", to_ref="main", mode="api", from_sha=FROM_SHA,
                to_sha=TO_SHA, on_main=True, from_is_ancestor=True, tag="v0.18.0", tag_given=False, tag_at=None,
                latest_tag="v0.17.0",
                version_path="dragonos/__init__.py", version_text="0.18.0",
                prs=[{"n": 21, "title": "Planner view on phone and desk", "labels": [],
                      "files": ["dragonos/desk/web/planner.js"], "sha": "1" * 40},
                     {"n": 19, "title": "Hub hook set", "labels": [], "files": ["dragonos/waker/hook.py"],
                      "sha": "2" * 40},
                     {"n": 22, "title": "fix(waker): auto-answer reads the pinned line", "labels": [],
                      "files": ["dragonos/waker/proactive.py"], "sha": "3" * 40}],
                loose=[],
                files=[{"path": p, "status": "M", "previous": None} for p in
                       ("dragonos/desk/web/planner.js", "dragonos/waker/hook.py", "dragonos/waker/proactive.py",
                        "dragonos/store/schema.py", "dragonos/desk/access.py", "docs/releases/v0.18.0.md")],
                patches={"dragonos/store/schema.py": {"added": ["ALTER TABLE items ADD COLUMN x"], "removed": 2}},
                manifests={}, files_complete=True, checks="success", evidence_path="docs/releases/v0.18.0.md",
                evidence_text=evidence(), review={"reviewed_sha": REVIEWED, "ancestor": True,
                                                  "changed": ["docs/releases/v0.18.0.md"]},
                images=[], compare_url="https://github.com/acme-labs/dragonos/compare/v0.17.0...bbbbbbbbbbbb")
    base.update(kw)
    return ReleaseFacts(**base)


def git_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.invalid", GIT_CONFIG_NOSYSTEM="1", HOME=os.environ.get("HOME", "/"))
    return env


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
                         capture_output=True, text=True, env=git_env(), check=True)
    return out.stdout.strip()


def write(repo: Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
