"""The first message a lane receives, and the text that delivers a reply on resume (pure)."""
from __future__ import annotations

from dragonos import rubric as _rubric
from dragonos.lanes.branch import branch_name
from dragonos.lanes.records import Prompt
from dragonos.placement import role_word
from dragonos.store.items import Item
from dragonos.store.projects import Project

_HOW = (
    "How to work this item: read the project's own rules first. Act inside what the project's "
    "rules and prior approvals already allow and say what you changed. When the owner must decide, "
    "ask with the AskUserQuestion tool: put the option you recommend first and end its label with "
    "\" (Recommended)\". The owner answers from the DragonOS desk and may take hours; wait, do not "
    "decide on their behalf. When the item is settled, say so in one line starting with \"Done:\"."
)

# Added to an item lane's first message when the config names a browser MCP server (Plan 5d).
BROWSER_LINE = (
    "A browser is available through the browser MCP tools (mcp__browser__*). If a page asks "
    "for a sign-in, stop and ask the owner to log in again with AskUserQuestion; never type a "
    "password."
)


# Every item lane's first message (Plan 5e): the lane's branch and the handoff_note duty.
NOTE_DUTY = ("Before you stop, call handoff_note with what is done, the next step and open "
             "questions.")
# DragonOS pushes only a git checkout with an origin remote; the other lines make no such promise.
BRANCH_LINE = "Work on branch {branch}; DragonOS pushes it when the lane stops. " + NOTE_DUTY
LOCAL_BRANCH_LINE = "Work on branch {branch}; it stays local (no origin to push to). " + NOTE_DUTY
NO_GIT_LINE = NOTE_DUTY

# v0.12.0 D3: an item with a rubric lists its criteria and asks for grades before the Done: line.
RUBRIC_HEAD = "Done when (the item's rubric):"
RUBRIC_ASK = ("Before your Done: line, call grade_rubric with each criterion's id, met (true or false) and "
              "evidence: a commit sha, file:line or a command output line (met needs evidence).")


def _rubric_section(criteria: list[dict]) -> str:
    lines = [f"- {c['id']} (met): {c['text']}" if c["met"] is True else f"- {c['id']}: {c['text']}"
             for c in criteria]
    return "\n".join([RUBRIC_HEAD, *lines, RUBRIC_ASK])


def _handoff_section(note: dict, host: str | None) -> str:
    where = (f"branch {note.get('branch')} at {note.get('head')}" if note.get("branch")
             else "no branch")
    source = note.get("host_from")
    source = role_word(source) if isinstance(source, str) and source else source
    return (f"Last handoff (from {source}, {note.get('written')}): {where}.\n"
            f"Done: {note.get('done')}\n"
            f"Next: {note.get('next')}\n"
            f"Open: {note.get('open') or 'none'}\n"
            f"You are a fresh session on {role_word(host) if host else 'this host'}; "
            "the branch is already pulled.")


def item_prompt(item: Item, project: Project | None, *, browser: bool = False,
                host: str | None = None, git: bool = True, origin: bool = True,
                cwd: str | None = None) -> str:
    """``cwd`` is where the lane runs (its worktree, or this host's checkout); the head names it
    instead of ``project.path``, which may be another host's."""
    head = f"You are the lane for DragonOS item {item.id} ({item.kind}, state {item.state})"
    if project is None:
        head += "."
    else:
        where = cwd or project.path
        head += (f" in project {project.name} ({where}).\n"
                 f"Project pickup doc: {project.pickup or 'none'}.")
    parts = [head, f"Item: {item.title}"]
    body = item.body.strip()
    if body:
        parts.append(body)
    if item.options:
        ordered = sorted(item.options, key=lambda o: not o.recommended)
        lines = [f"- {o.label} (Recommended)" if o.recommended else f"- {o.label}" for o in ordered]
        parts.append("Options already on the item (recommended first):\n" + "\n".join(lines))
    if browser:
        parts.append(BROWSER_LINE)
    extra = item.extra if isinstance(item.extra, dict) else {}
    if isinstance(extra.get("handoff"), dict):
        parts.append(_handoff_section(extra["handoff"], host))
    criteria = _rubric.of_item(item)
    if criteria:
        parts.append(_rubric_section(criteria))
    line = BRANCH_LINE if git and origin else LOCAL_BRANCH_LINE if git else NO_GIT_LINE
    parts.append(line.format(branch=branch_name(item.id)))
    parts.append(_HOW)
    return "\n\n".join(parts)


def reply_prompt(prompt: Prompt, answers: dict[str, str | list[str]] | None,
                 decision: str | None, text: str) -> str:
    if prompt.kind == "permission":
        verb = "allowed" if decision == "allow" else "denied"
        out = f"Owner {verb} the {prompt.tool} call you asked about while this lane was stopped."
    else:
        lines = ["Owner answered your question(s) from the desk:"]
        for question, choice in (answers or {}).items():
            label = ", ".join(choice) if isinstance(choice, list) else choice
            lines.append(f"- {question}: {label}")
        out = "\n".join(lines)
    if text:
        out += f"\nNote: {text}"
    return out
