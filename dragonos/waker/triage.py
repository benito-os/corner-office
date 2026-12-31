"""The triage run: one fresh, read-only ``claude -p``; its JSON envelope; the strict check of its answer.

Flags (checked against ``claude --help``, Claude Code 2.1.x): ``-p``, ``--model``, ``--output-format json``,
``--tools`` (the built-in set), ``--allowedTools`` / ``--disallowedTools``, ``--permission-mode dontAsk`` (anything
not allowed is refused, never asked), ``--strict-mcp-config`` with an empty ``--mcp-config`` (no MCP servers),
``--no-session-persistence``, ``--setting-sources ""`` (no user/project settings or hooks load).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path

from dragonos.waker.cards import KINDS, OPTION_ID_RE, clip

READ_ONLY = ("Read", "Grep", "Glob")                      # the --tools set
TRIAGE_ALLOW = ("Read(./**)", "Grep(./**)", "Glob(./**)")   # cwd = the ledger clone
TRIAGE_DENY = ("Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Task")
EMPTY_MCP = '{"mcpServers":{}}'
MAX_ACTIONS = 5
ITEM_RE = re.compile(r"[A-Za-z0-9._@-]{1,80}")
PLAN_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.S)
LIMIT_RE = re.compile(r"(?i)usage limit|rate[ _-]?limit|credit balance|out of (extra )?(usage|credits?)|"
                      r"billing|quota|limit reached|insufficient[ _]credit|hit your limit")


def prompt_text(name: str, prompt_dir: Path | None) -> str:
    if prompt_dir is not None and (Path(prompt_dir) / name).is_file():
        return (Path(prompt_dir) / name).read_text(encoding="utf-8")
    return files("dragonos.waker").joinpath("prompts", name).read_text(encoding="utf-8")


def claude_argv(cli: str, model: str, *, tools: tuple[str, ...] | None, allow: tuple[str, ...],
                deny: tuple[str, ...]) -> list[str]:
    argv = [cli, "-p", "--model", model, "--output-format", "json"]
    if tools is not None:
        argv += ["--tools", ",".join(tools)]
    argv += ["--allowedTools", *allow, "--disallowedTools", *deny,
             "--permission-mode", "dontAsk", "--strict-mcp-config", "--mcp-config", EMPTY_MCP,
             "--no-session-persistence", "--setting-sources", ""]
    return argv


def triage_argv(cli: str, model: str) -> list[str]:
    return claude_argv(cli, model, tools=READ_ONLY, allow=TRIAGE_ALLOW, deny=TRIAGE_DENY)


def build_prompt(base: str, changes: list[dict], reasons: list[str], ledger_tail: list[str], now_md: str) -> str:
    clipped = [{k: clip(v, 300) if isinstance(v, str) else v for k, v in c.items()} for c in changes]
    return "\n".join([
        base.rstrip(), "", "## Why this wake", ", ".join(reasons) or "forced", "",
        "## Changes (JSON)", json.dumps(clipped, indent=1, ensure_ascii=False), "",
        "## LEDGER.md (tail)", *(ledger_tail or ["(empty)"]), "",
        "## NOW.md", now_md.strip() or "(empty)", ""])


@dataclass
class Envelope:
    ok: bool
    result: str = ""
    usage: dict = field(default_factory=dict)
    cost: float | None = None
    limit: str = ""        # non-empty: a usage, rate, credit or quota stop, with its reason
    error: str = ""


def parse_envelope(rc: int, stdout: str, stderr: str) -> Envelope:
    env: dict = {}
    try:
        val = json.loads(stdout.strip() or "{}")
        env = val if isinstance(val, dict) else {}
    except json.JSONDecodeError:
        env = {}
    usage = env.get("usage") if isinstance(env.get("usage"), dict) else {}
    cost = env.get("total_cost_usd") if isinstance(env.get("total_cost_usd"), (int, float)) else None
    result = env.get("result") if isinstance(env.get("result"), str) else ""
    failed = rc != 0 or bool(env.get("is_error")) or not env
    if not failed:
        return Envelope(True, result, usage, cost)
    text = " ".join([result, str(env.get("subtype") or ""), stderr or "", "" if env else stdout or ""])
    m = LIMIT_RE.search(text)
    reason = clip(" ".join(text.split()), 200)
    return Envelope(False, result, usage, cost, limit=reason if m else "",
                    error=reason or f"exit {rc}")


class BadTriage(ValueError):
    pass


def _str(d: dict, key: str, n: int, *, required: bool = True) -> str:
    val = d.get(key)
    if val is None and not required:
        return ""
    if not isinstance(val, str) or (required and not val.strip()) or len(val) > n:
        raise BadTriage(f"{key}: a string of at most {n} characters")
    return val


def _options(raw: object) -> list[dict]:
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or len(raw) > 6:
        raise BadTriage("options: at most 6")
    out = []
    for o in raw:
        if not isinstance(o, dict) or not isinstance(o.get("id"), str) or not OPTION_ID_RE.fullmatch(o["id"]) \
                or not isinstance(o.get("label"), str) or not 0 < len(o["label"]) <= 40:
            raise BadTriage("option: {id, label}")
        out.append({"id": o["id"], "label": o["label"], "recommended": bool(o.get("recommended"))})
    if len({o["id"] for o in out}) != len(out):
        raise BadTriage("option ids repeat")
    return out


def _refs(raw: object) -> list[str]:
    """The card's optional ``refs`` (v0.14.5): store item ids, at most 20; anything else in it is left out (a bad
    optional field never fails the wake)."""
    if not isinstance(raw, list):
        return []
    out = [r for r in raw if isinstance(r, str) and ITEM_RE.fullmatch(r)]
    return list(dict.fromkeys(out))[:20]


def parse_answer(result: str) -> dict:
    """The triage's one JSON object, checked; ``BadTriage`` when it is not exactly the shape."""
    text = (result or "").strip()
    m = FENCE_RE.search(text)
    if m:
        text = m.group(1)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise BadTriage("not JSON") from None
    if not isinstance(data, dict):
        raise BadTriage("not an object")
    out = {"summary": _str(data, "summary", 300), "now": None, "actions": []}
    if data.get("now") is not None:
        out["now"] = _str(data, "now", 600)
    actions = data.get("actions") or []
    if not isinstance(actions, list) or len(actions) > MAX_ACTIONS:
        raise BadTriage(f"actions: a list of at most {MAX_ACTIONS}")
    for a in actions:
        if not isinstance(a, dict):
            raise BadTriage("action: an object")
        t = a.get("type")
        if t == "card":
            kind = a.get("kind", "flag")
            if kind not in KINDS:
                raise BadTriage(f"card kind {kind!r}")
            project = a.get("project")
            if project is not None and (not isinstance(project, str) or not PLAN_RE.fullmatch(project)):
                raise BadTriage("card project")
            out["actions"].append({"type": "card", "title": _str(a, "title", 200),
                                   "body": _str(a, "body", 4000, required=False), "kind": kind,
                                   "options": _options(a.get("options")), "project": project,
                                   "major": a.get("major") is True, "refs": _refs(a.get("refs"))})
        elif t == "work":
            item, plan = a.get("item"), a.get("plan")
            if not isinstance(item, str) or not ITEM_RE.fullmatch(item):
                raise BadTriage("work item")
            if not isinstance(plan, str) or not PLAN_RE.fullmatch(plan):
                raise BadTriage("work plan")
            out["actions"].append({"type": "work", "item": item, "plan": plan, "note": _str(a, "note", 4000)})
        elif t == "note":
            out["actions"].append({"type": "note", "text": _str(a, "text", 500)})
        else:
            raise BadTriage(f"action type {t!r}")
    return out
