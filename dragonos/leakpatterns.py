"""Leak patterns shared by the leak guard test (``tests/test_leak_guard.py``) and the Claude home commit check
(``claudehome.sync``, R14).

TAILNET, MAGICDNS and USER_PATH: what a tracked file of this repo must not hold (a private tailnet address, a
real tailnet's MagicDNS name, a real user path). TOKENS and ``is_cred_path``: what no Claude home commit may stage
(a credential). Memory files hold user paths by nature, so the commit check uses the token patterns only. Owner
product words are the owner's, so they stay in the test, never in the package.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

TAILNET = re.compile(r"\b100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")
# Tailscale's generated tailnet names are ``tail`` plus six hex digits; samples use ``example-tailnet`` or ``tail1234``.
MAGICDNS = re.compile(r"(?i)\btail[0-9a-f]{6}\.ts\.net\b")
USER_PATH = re.compile(
    r"(?i)(?:\b[a-z]:[\\/]{1,2}|/[a-z]/)users[\\/]{1,2}([^\\/\s\"'`<>]+|<[a-z]+>)"
)
PLACEHOLDERS = {"me", "you", "user", "<name>", "<you>", "<user>"}

# Credentials by shape: GitHub tokens (classic and fine-grained), Anthropic keys and OAuth tokens, AWS access key
# ids, Slack tokens, PEM private keys.
TOKENS = re.compile("|".join([
    r"\bgh[pousr]_[A-Za-z0-9]{36,}\b",
    r"\bgithub_pat_[A-Za-z0-9_]{22,}\b",
    r"\bsk-ant-[A-Za-z0-9_-]{20,}",
    r"\bAKIA[0-9A-Z]{16}\b",
    r"\bxox[abprs]-[A-Za-z0-9-]{10,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
]))


def is_placeholder(name: str) -> bool:
    n = name.lower()
    if n in PLACEHOLDERS:
        return True
    stem = n.split(".")[0]
    return len(n) == 1 or len(stem) == 1


def tailnet_hits(line: str) -> list[str]:
    return [m.group(0) for m in TAILNET.finditer(line) if not m.group(0).startswith("100.64.0.")]


def magicdns_hits(line: str) -> list[str]:
    return [m.group(0) for m in MAGICDNS.finditer(line)]


def path_hits(line: str) -> list[str]:
    return [m.group(0) for m in USER_PATH.finditer(line) if not is_placeholder(m.group(1))]


def token_hits(text: str) -> list[str]:
    return [m.group(0) for m in TOKENS.finditer(text)]


def is_cred_path(rel: str) -> bool:
    """A ``.cred`` folder or file anywhere in the path (the repo's ``.cred/`` rule)."""
    parts = PurePosixPath(rel.replace("\\", "/")).parts
    return any(p == ".cred" or p.endswith(".cred") for p in parts)
