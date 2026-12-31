"""Leak guard (Hearth G8): no private tailnet address or real user path in tracked files.

Sample strings are joined at runtime so this file never matches itself.
"""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# The shared patterns (R14): the Claude home commit check uses the same module.
from dragonos.leakpatterns import (PLACEHOLDERS, TAILNET, USER_PATH, is_cred_path,  # noqa: E402,F401
                                   magicdns_hits as _magicdns_hits, path_hits as _path_hits,
                                   tailnet_hits as _tailnet_hits, token_hits)

# Nothing is exempt: the box address in the TV app is the 100.64.0.x placeholder (a fork sets its own), and the
# pickup doc uses the same placeholders.
ALLOW: dict[str, str] = {}


def _allowed(path: str) -> bool:
    return any(fnmatch.fnmatchcase(path, pat) for pat in ALLOW)


def _tracked() -> list[str]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git is missing or this is not a git repository")
    return [p for p in out.decode("utf-8", "replace").split("\0") if p]


def test_tracked_files_hold_no_tailnet_address_or_user_path():
    hits: list[str] = []
    for rel in _tracked():
        if _allowed(rel):
            continue
        p = ROOT / rel
        try:
            data = p.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue
        for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            for h in _tailnet_hits(line) + _magicdns_hits(line) + _path_hits(line):
                hits.append(f"{rel}:{n}: {h}")
    assert not hits, "leaked addresses or user paths:\n" + "\n".join(hits)


def test_guard_catches_samples():
    box = "100." + "101." + "102." + "103"
    assert _tailnet_hits(f"http://{box}:8780")
    assert not _tailnet_hits("http://100.64.0.1:8780")
    assert _magicdns_hits("https://box." + "tail" + "0a1b2c" + ".ts.net/")
    assert not _magicdns_hits("https://box.example-tailnet.ts.net/")
    assert not _magicdns_hits("http://dragon.tail1234.ts.net:8770/")
    assert _path_hits("C:\\" + "Users\\" + "someone" + "\\x")
    assert _path_hits("/c/" + "Users/" + "someone")
    assert not _path_hits("C:/Users/me/x")
    assert not _path_hits("C:\\" + "Users\\x.txt")
    assert not _path_hits("C:/Users/<you>/")


# Private product words are not listed here: a public list would publish what it protects. Put your own, one per
# line, in a file outside the repository and name it in DRAGONOS_PRIVATE_WORDS; without it the check is skipped.
def _private_words() -> list[str]:
    path = os.environ.get("DRAGONOS_PRIVATE_WORDS", "")
    if not path:
        return []
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [w.strip() for w in lines if w.strip() and not w.startswith("#")]


def _word_re(words: list[str]) -> re.Pattern:
    return re.compile("|".join(rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])" for w in words), re.IGNORECASE)


def _owner_hits(line: str, words: re.Pattern) -> list[str]:
    return [m.group(0) for m in words.finditer(line)]


def test_no_private_words_in_tracked_files():
    listed = _private_words()
    if not listed:
        pytest.skip("DRAGONOS_PRIVATE_WORDS is not set")
    words = _word_re(listed)
    hits: list[str] = []
    for rel in _tracked():
        hits += [f"{rel}: file name: {h}" for h in _owner_hits(rel, words)]
        try:
            data = (ROOT / rel).read_bytes()
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue
        for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            for h in _owner_hits(line, words):
                hits.append(f"{rel}:{n}: {h}")
    assert not hits, "private words in tracked files:\n" + "\n".join(hits)


def test_private_word_guard_catches_samples():
    words = _word_re(["zebra shop", "qqx"])
    for sample in ["the " + "Zebra Shop", "qqx" + "-12", "test_" + "qqx" + "_case"]:
        assert _owner_hits(sample, words), sample
    for clean in ["zebras", "aqqxb", "shop"]:
        assert not _owner_hits(clean, words), clean


def test_gitignore_has_the_protections():
    lines = {l.strip() for l in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()}
    wanted = [".superpowers/", "config.yml", "devices.yml", "vapid.json", "push.yml",
              "*-token", ".env", "*.db*", "passcode.json", ".cred/"]
    for w in wanted:
        assert w in lines, w
    try:
        ign = subprocess.run(["git", "check-ignore", "-q", "config.yml"], cwd=ROOT)
        keep = subprocess.run(["git", "check-ignore", "-q", "deploy/config.sample.yml"], cwd=ROOT)
    except OSError:
        pytest.skip("git is missing")
    if ign.returncode == 128 or keep.returncode == 128:
        pytest.skip("not a git checkout: git check-ignore returned 128")
    assert ign.returncode == 0
    assert keep.returncode != 0


def test_notice_records_provenance():
    text = (ROOT / "NOTICE").read_text(encoding="utf-8")
    for needle in ["dragon.svg", "dragon-head.png", "icon-192.png", "icon-512.png",
                   "Atkinson Hyperlegible", "SIL Open Font License 1.1",
                   "OFL-atkinson-hyperlegible.txt"]:
        assert needle in text, needle
    ofl = ROOT / "dragonos" / "desk" / "web" / "OFL-atkinson-hyperlegible.txt"
    if not ofl.exists() and not list((ROOT / "dragonos" / "desk" / "web").glob("*.woff2")):
        pytest.skip("Task 1 shipped without fonts")
    assert ofl.exists()


def test_token_patterns_catch_samples():
    """The Claude home commit check's patterns (dragonos/leakpatterns.py); samples joined at runtime."""
    for sample in ["gh" + "p_" + "a" * 36, "github" + "_pat_" + "B" * 30, "sk-" + "ant-" + "oat01-" + "x" * 30,
                   "AK" + "IA" + "ABCDEFGHIJKLMNOP", "-----BEGIN " + "OPENSSH PRIVATE KEY-----"]:
        assert token_hits(sample), sample
    for clean in ["a memory about tokens", "ghp is a word", "sk-ant", "BEGIN PUBLIC KEY"]:
        assert not token_hits(clean), clean
    assert is_cred_path(".cred/gh") and is_cred_path("memory/x.cred") and not is_cred_path("memory/credits.md")
