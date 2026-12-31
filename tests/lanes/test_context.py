from dragonos.lanes.context import item_prompt, reply_prompt
from dragonos.lanes.records import Prompt
from dragonos.store.items import Item, Option
from dragonos.store.projects import Project

HOW = (
    "How to work this item: read the project's own rules first. Act inside what the project's "
    "rules and prior approvals already allow and say what you changed. When the owner must decide, "
    "ask with the AskUserQuestion tool: put the option you recommend first and end its label with "
    "\" (Recommended)\". The owner answers from the DragonOS desk and may take hours; wait, do not "
    "decide on their behalf. When the item is settled, say so in one line starting with \"Done:\"."
)
BRANCH = ("Work on branch dragon/OPS-1@ab; DragonOS pushes it when the lane stops. Before you "
          "stop, call handoff_note with what is done, the next step and open questions.")


def _item(**kw):
    base = dict(id="OPS-1@ab", kind="ask", state="needs-owner", title="T", body="B",
                options=[Option("no", "No"), Option("yes", "Yes", recommended=True)])
    base.update(kw)
    return Item(**base)


def test_item_prompt_exact():
    project = Project(slug="p", path="/p", name="P", pickup="/p/docs/status.md")
    expected = (
        "You are the lane for DragonOS item OPS-1@ab (ask, state needs-owner) in project P (/p).\n"
        "Project pickup doc: /p/docs/status.md.\n"
        "\n"
        "Item: T\n"
        "\n"
        "B\n"
        "\n"
        "Options already on the item (recommended first):\n"
        "- Yes (Recommended)\n"
        "- No\n"
        "\n"
        + BRANCH + "\n\n"
        + HOW
    )
    assert item_prompt(_item(), project) == expected


def test_item_prompt_pickup_none():
    project = Project(slug="p", path="/p", name="P")
    assert "\nProject pickup doc: none.\n" in item_prompt(_item(), project)


def test_item_prompt_without_project_or_options():
    expected = (
        "You are the lane for DragonOS item OPS-1@ab (ask, state needs-owner).\n"
        "\n"
        "Item: T\n"
        "\n"
        "B\n"
        "\n"
        + BRANCH + "\n\n"
        + HOW
    )
    assert item_prompt(_item(options=[]), None) == expected


def test_reply_prompt_question_and_permission():
    q = Prompt(id="a", kind="question", created="2026-10-28T00:00:00Z",
               questions=[{"question": "Merge now?"}, {"question": "Which?", "multiSelect": True}])
    assert reply_prompt(q, {"Merge now?": "Yes (Recommended)", "Which?": ["A", "B"]}, None, "ship it") == (
        "Owner answered your question(s) from the desk:\n"
        "- Merge now?: Yes (Recommended)\n"
        "- Which?: A, B\n"
        "Note: ship it"
    )
    assert reply_prompt(q, {"Merge now?": "Yes (Recommended)"}, None, "") == (
        "Owner answered your question(s) from the desk:\n- Merge now?: Yes (Recommended)"
    )
    p = Prompt(id="b", kind="permission", created="2026-10-28T00:00:00Z", tool="Bash", input={"command": "rm -rf x"})
    assert reply_prompt(p, None, "deny", "no") == (
        "Owner denied the Bash call you asked about while this lane was stopped.\nNote: no"
    )
    assert reply_prompt(p, None, "allow", "") == (
        "Owner allowed the Bash call you asked about while this lane was stopped."
    )


def test_item_prompt_browser_line():
    from dragonos.lanes.context import BROWSER_LINE
    assert BROWSER_LINE == (
        "A browser is available through the browser MCP tools (mcp__browser__*). If a page asks "
        "for a sign-in, stop and ask the owner to log in again with AskUserQuestion; never "
        "type a password."
    )
    item = _item()
    with_browser = item_prompt(item, None, browser=True)
    assert BROWSER_LINE in with_browser
    assert BROWSER_LINE not in item_prompt(item, None)
    # the line sits just before the how-to-work paragraph, which stays last
    assert with_browser.endswith(BROWSER_LINE + "\n\n" + BRANCH + "\n\n" + HOW)
    assert with_browser.replace(BROWSER_LINE + "\n\n", "") == item_prompt(item, None)


NOTE = {"branch": "dragon/OPS-1@ab", "head": "abc123", "host_from": "vps",
        "written": "2026-10-31T09:00:00Z", "done": "Built the form.",
        "next": "Wire the save button.", "open": ""}


def test_item_prompt_last_handoff_section():
    item = _item(options=[], extra={"handoff": dict(NOTE, open="Which colour?")})
    section = (
        "Last handoff (from box, 2026-10-31T09:00:00Z): branch dragon/OPS-1@ab at abc123.\n"
        "Done: Built the form.\n"
        "Next: Wire the save button.\n"
        "Open: Which colour?\n"
        "You are a fresh session on laptop; the branch is already pulled."
    )
    out = item_prompt(item, None, host="laptop")
    assert out.endswith(section + "\n\n" + BRANCH + "\n\n" + HOW)
    assert out.replace(section + "\n\n", "") == item_prompt(_item(options=[]), None)


def test_item_prompt_handoff_without_branch_says_no_branch():
    out = item_prompt(_item(options=[], extra={"handoff": dict(NOTE, branch="", head="")}), None,
                      host="vps")
    assert "Last handoff (from box, 2026-10-31T09:00:00Z): no branch.\nDone: Built the form.\n" \
        in out
    assert "branch  at ." not in out


def test_item_prompt_handoff_open_empty_is_none():
    out = item_prompt(_item(options=[], extra={"handoff": NOTE}), None, host="vps")
    assert "\nOpen: none\nYou are a fresh session on box; the branch is already pulled." in out


def test_item_prompt_without_note_has_the_branch_line_only():
    for extra in ({}, {"handoff": "junk"}):
        out = item_prompt(_item(options=[], extra=extra), None, host="laptop")
        assert "Last handoff" not in out
        assert out.endswith(BRANCH + "\n\n" + HOW)


def test_item_prompt_handoff_section_uses_role_words():
    out = item_prompt(_item(options=[], extra={"handoff": dict(NOTE, host_from="laptop")}), None,
                      host="vps")
    assert "Last handoff (from laptop, " in out
    assert "You are a fresh session on box;" in out
    assert "vps" not in out


def test_item_prompt_branch_line_promises_a_push_only_with_git_and_origin():
    from dragonos.lanes.context import LOCAL_BRANCH_LINE, NO_GIT_LINE
    sep = "\n\n"
    assert item_prompt(_item(), None, git=True, origin=True).endswith(BRANCH + sep + HOW)
    local = item_prompt(_item(), None, git=True, origin=False)
    assert "pushes" not in local
    assert local.endswith(LOCAL_BRANCH_LINE.format(branch="dragon/OPS-1@ab") + sep + HOW)
    nogit = item_prompt(_item(), None, git=False, origin=False)
    assert "pushes" not in nogit and "Work on branch" not in nogit
    assert nogit.endswith(NO_GIT_LINE + sep + HOW)
    assert "call handoff_note" in NO_GIT_LINE


def test_item_prompt_names_the_lane_cwd():
    project = Project(slug="p", path="/p", name="P", pickup="/p/docs/status.md")
    lane_cwd = "/home/dragonos/repos/_lanes/p/X-1"
    head = item_prompt(_item(), project, cwd=lane_cwd).split("\n")[0]
    assert f"({lane_cwd})" in head and "(/p)" not in head
    assert item_prompt(_item(), project).split("\n")[0].endswith("in project P (/p).")


def test_item_prompt_lists_criteria():
    """v0.12.0 D3: the rubric's criteria, then the ask to grade before Done:, before the branch line."""
    from dragonos.lanes.context import RUBRIC_ASK
    rubric = [{"id": "r1", "text": "a log line in docs/log/engine.md", "met": True, "evidence": "abc123"},
              {"id": "r2", "text": "branch pushed", "met": None, "evidence": ""}]
    text = item_prompt(_item(extra={"rubric": rubric}), None)
    section = ("Done when (the item's rubric):\n"
               "- r1 (met): a log line in docs/log/engine.md\n"
               "- r2: branch pushed\n" + RUBRIC_ASK)
    assert section + "\n\n" + BRANCH in text
    assert "grade_rubric" in RUBRIC_ASK and "Done:" in RUBRIC_ASK and "evidence" in RUBRIC_ASK
    assert "Done when" not in item_prompt(_item(), None)                  # no rubric: as today
    assert "Done when" not in item_prompt(_item(extra={"rubric": "junk"}), None)
