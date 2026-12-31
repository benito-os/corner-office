"""A fake ``git`` for the sync tests, run as ``(sys.executable, this file)`` (R9).

Each call appends one JSON line ``{"repo": <cwd name>, "args": [...]}`` to ``$FAKE_GIT_LOG``.
``$FAKE_GIT_SCRIPT`` (JSON, optional) says what a call answers: keys are ``"<args prefix>"`` or
``"<repo>:<args prefix>"`` (the args joined by single spaces); the longest matching key wins, a
repo-scoped key before an unscoped one of the same length, ``"*"`` matches everything. A value is
``{"rc": int, "out": str, "err": str}`` (all optional) or a list of them, used one per call in order
(the last one repeats). Without a match the call exits 0 with no output.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _pick(script: dict, repo: str, args: list[str]):
    line = " ".join(args)
    best = None
    for key in script:
        scope, sep, prefix = key.partition(":")
        if not sep or " " in scope or scope == "*":
            scope, prefix = "", key
        if scope and scope != repo:
            continue
        if prefix != "*" and not (line == prefix or line.startswith(prefix + " ")):
            continue
        rank = (0 if prefix == "*" else len(prefix) + 1, 1 if scope else 0)
        if best is None or rank > best[0]:
            best = (rank, key)
    return None if best is None else best[1]


def main() -> int:
    args = sys.argv[1:]
    repo = Path.cwd().name
    log = os.environ.get("FAKE_GIT_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"repo": repo, "args": args}) + "\n")
    raw = os.environ.get("FAKE_GIT_SCRIPT")
    script = json.loads(raw) if raw else {}
    key = _pick(script, repo, args)
    if key is None:
        return 0
    answer = script[key]
    if isinstance(answer, list):
        counts_path = Path((log or "fake-git") + ".counts.json")
        counts = json.loads(counts_path.read_text(encoding="utf-8")) if counts_path.is_file() else {}
        n = counts.get(f"{repo}|{key}", 0)
        counts[f"{repo}|{key}"] = n + 1
        counts_path.write_text(json.dumps(counts), encoding="utf-8")
        answer = answer[min(n, len(answer) - 1)]
    sys.stdout.buffer.write(answer.get("out", "").encode("utf-8"))   # as git does: UTF-8 bytes
    sys.stderr.buffer.write(answer.get("err", "").encode("utf-8"))
    return int(answer.get("rc", 0))


if __name__ == "__main__":
    sys.exit(main())
