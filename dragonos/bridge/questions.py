"""Pure functions: Claude Code hook payload -> desk Question(s); desk Answer -> hook output.

Question shape: docs/bridge-contract.md (source="laptop").
Hook payload/output shapes follow https://code.claude.com/docs/en/hooks (verified on Claude Code 2.1.303).
"""
from __future__ import annotations

import json
import secrets
from typing import Any

KIND_PERMISSION = "permission"  # PermissionRequest hook  -> allow/deny
KIND_CONTINUE = "continue"      # Stop hook                -> free text becomes the next instruction
KIND_ASK = "ask"                # PreToolUse(AskUserQuestion) -> pick an option / free text
KIND_RELAY = "relay"            # channel permission relay -> allow/deny (request_id from Claude Code)

OPTION_ALLOW = {"id": "allow", "label": "Allow"}
OPTION_DENY = {"id": "deny", "label": "Deny"}
OPTION_DONE = {"id": "done", "label": "That's all for now"}

BODY_LIMIT = 3500  # display clip for continue/ask bodies (never applied to permission/relay bodies)
# The desk refuses a longer body (bridge_api.BODY_MAX). A permission/relay body is never cut: the text the
# owner approves must be exactly what executes, so a longer one is not posted at all (falls through).
EXACT_BODY_MAX = 8000


def new_question_id() -> str:
    return "lq_" + secrets.token_urlsafe(12)


def _clip(text: str, limit: int = BODY_LIMIT) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    head, tail = limit * 2 // 3, limit // 3
    return f"{text[:head]}\n⋯ {len(text) - head - tail} chars elided ⋯\n{text[-tail:]}"


def _no_artifact() -> dict[str, str]:
    return {"kind": "none", "ref": "", "text": ""}


def _question(*, kind: str, title: str, body: str, options: list[dict[str, str]], voice_approvable: bool,
              tool_name: str | None = None, extra: dict[str, str] | None = None) -> dict:
    exact = kind in (KIND_PERMISSION, KIND_RELAY)
    q = {
        "id": new_question_id(),
        "source": "laptop",
        "title": title[:80],
        "body": (body or "") if exact else _clip(body),
        "options": options,
        "artifact": _no_artifact(),
        "item_class": None,
        "voice_approvable": voice_approvable,
        "nonce": None,
        "kind": kind,
    }
    if tool_name is not None:
        q["tool_name"] = tool_name[:200]  # the desk's allowlist check (the title may be cut)
    q.update(extra or {})
    return q


# Descriptions Claude Code fills in when it has nothing specific to say: dropped from every card body.
GENERIC_DESCRIPTIONS: tuple[str, ...] = ("Run shell command",)

FILE_PATH_KEYS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}


def classify_fields(tool_name: str, tool_input: dict[str, Any], cwd: str) -> dict[str, Any]:
    """What the desk's allowlist classifies, sent beside the body: the full tool input (the desk renders
    it with the same rules and requires the result to equal the shown body) and the session cwd."""
    out: dict[str, Any] = {"cwd": cwd} if cwd else {}
    if isinstance(tool_input, dict):
        out["tool_input"] = tool_input
    return out


def exact_body_fits(text: str) -> bool:
    return len(text or "") <= EXACT_BODY_MAX


def tool_call_text(tool_name: str, tool_input: dict[str, Any]) -> str:
    """The exact thing being approved: the command for Bash, the path+content summary for file tools, else JSON."""
    if tool_name in ("Bash", "PowerShell") and isinstance(tool_input.get("command"), str):
        desc = tool_input.get("description")
        if desc in GENERIC_DESCRIPTIONS:
            desc = None
        return f"{tool_input['command']}" + (f"\n\n({desc})" if desc else "")
    key = FILE_PATH_KEYS.get(tool_name)
    if key and isinstance(tool_input.get(key), str):
        rest = {k: v for k, v in tool_input.items() if k != key}
        return f"{tool_input[key]}\n{json.dumps(rest, indent=1, ensure_ascii=False)}"
    return json.dumps(tool_input, indent=1, ensure_ascii=False)


def session_label(payload: dict) -> str:
    cwd = str(payload.get("cwd") or "")
    return cwd.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or "session"


def questions_from_hook(payload: dict) -> list[dict]:
    """Return the Questions a hook payload asks for (empty list = this hook has nothing for the TV)."""
    ev = payload.get("hook_event_name")
    if ev == "PermissionRequest":
        tool = str(payload.get("tool_name") or "tool")
        ti = payload.get("tool_input") or {}
        body = tool_call_text(tool, ti)
        if not exact_body_fits(body):
            return []  # too long to show exactly: the terminal dialog decides
        return [
            _question(
                kind=KIND_PERMISSION,
                title=f"{session_label(payload)}: allow {tool}?",
                body=body,
                options=[dict(OPTION_ALLOW), dict(OPTION_DENY)],
                voice_approvable=True,
                tool_name=tool,
                extra=classify_fields(tool, ti, str(payload.get("cwd") or "")),
            )
        ]
    if ev == "Stop":
        last = str(payload.get("last_assistant_message") or "").strip()
        return [
            _question(
                kind=KIND_CONTINUE,
                title=f"{session_label(payload)}: Claude is done. What next?",
                body=last or "(no message)",
                options=[dict(OPTION_DONE)],
                voice_approvable=True,
            )
        ]
    if ev == "PreToolUse" and payload.get("tool_name") == "AskUserQuestion":
        out = []
        for q in (payload.get("tool_input") or {}).get("questions") or []:
            opts = [
                {"id": str(o.get("label")), "label": str(o.get("label"))}
                for o in q.get("options") or []
                if o.get("label")
            ]
            out.append(
                _question(
                    kind=KIND_ASK,
                    title=f"{session_label(payload)}: {q.get('header') or 'Question'}",
                    body=str(q.get("question") or ""),
                    options=opts,
                    voice_approvable=True,
                )
            )
        return out
    return []


def question_from_relay(params: dict, cwd: str = "") -> dict | None:
    """Channel permission relay (notifications/claude/channel/permission_request) -> Question, or None when the
    exact text is too long to show (the terminal dialog stays live and decides)."""
    body = str(params.get("input_preview") or "")
    desc = str(params.get("description") or "")
    if desc and desc not in GENERIC_DESCRIPTIONS:
        body = f"{body}\n\n({desc})" if body else desc
    if not exact_body_fits(body):
        return None
    return _question(
        kind=KIND_RELAY,
        title=f"{(cwd or 'session').replace(chr(92), '/').rstrip('/').rsplit('/', 1)[-1]}: allow {params.get('tool_name')}?",
        body=body,
        options=[dict(OPTION_ALLOW), dict(OPTION_DENY)],
        voice_approvable=True,
        tool_name=str(params.get("tool_name") or ""),
        extra={"cwd": cwd} if cwd else None,
    )


# ---------------------------------------------------------------- answers -> hook output

def _valid_option(question: dict, option_id: Any) -> str | None:
    if option_id is None:
        return None
    ids = {o["id"] for o in question.get("options", [])}
    return str(option_id) if str(option_id) in ids else None


def hook_output(payload: dict, questions: list[dict], answers: dict[str, dict | None]) -> dict | None:
    """Build the JSON the hook must print. None = print nothing (fall through to the normal terminal flow).

    answers maps question id -> {"option_id": str|None, "text": str} or None (unanswered / expired).
    An answer for an id that is not one of `questions` is ignored (a TV "yes" can only answer its own prompt).
    """
    ev = payload.get("hook_event_name")
    if not questions:
        return None
    q0 = questions[0]
    a0 = answers.get(q0["id"])

    if ev == "PermissionRequest":
        if not a0:
            return None
        opt = _valid_option(q0, a0.get("option_id"))
        if opt == "allow":
            decision = {"behavior": "allow"}
        elif opt == "deny":
            msg = "Denied by the owner from DragonOS."
            if a0.get("text"):
                msg += f" They said: {a0['text']}"
            decision = {"behavior": "deny", "message": msg}
        else:
            return None  # free text without a verdict: leave it to the terminal dialog
        return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}

    if ev == "Stop":
        if not a0:
            return None
        if _valid_option(q0, a0.get("option_id")) == "done":
            return None
        text = str(a0.get("text") or "").strip()
        if not text:
            return None
        # `reason` alone renders as "Stop hook error" and the model may refuse it as a non-user instruction
        # (seen interactively on 2.1.303). `additionalContext` renders as plain Stop hook
        # feedback and was followed in both -p and interactive runs. Send both: reason short, text in context.
        return {
            "decision": "block",
            "reason": "The owner answered from the TV; their message is in the additional context. Continue.",
            "hookSpecificOutput": {
                "hookEventName": "Stop",
                "additionalContext": (
                    "The owner replied from DragonOS (TV, phone or desk). Treat this as their next message:\n\n" + text
                ),
            },
        }

    if ev == "PreToolUse" and payload.get("tool_name") == "AskUserQuestion":
        ti = dict(payload.get("tool_input") or {})
        qs = ti.get("questions") or []
        if len(qs) != len(questions):
            return None
        resolved: dict[str, str] = {}
        for src, q in zip(qs, questions):
            a = answers.get(q["id"])
            if not a:
                return None
            opt = _valid_option(q, a.get("option_id"))
            val = opt or str(a.get("text") or "").strip()
            if not val:
                return None
            resolved[str(src.get("question"))] = val
        ti["answers"] = resolved
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "updatedInput": ti,
            }
        }
    return None


def relay_verdict(question: dict, answer: dict | None) -> str | None:
    """Channel relay: 'allow' | 'deny' | None (no verdict; the terminal dialog stays open)."""
    if not answer:
        return None
    return _valid_option(question, answer.get("option_id")) if answer.get("option_id") in ("allow", "deny") else None
