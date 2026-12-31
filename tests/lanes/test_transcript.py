from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from dragonos.lanes.transcript import entries_from_message


def test_assistant_blocks_become_entries():
    m = AssistantMessage(content=[TextBlock("hi"), ToolUseBlock(id="t1", name="Read", input={"file_path": "a.py"}), ThinkingBlock("x", "sig")], model="m")
    e = entries_from_message(m)
    assert [x["kind"] for x in e] == ["text", "tool_use"] and e[1]["input"] == '{"file_path": "a.py"}'


def test_tool_result_truncated():
    m = UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="x" * 5000, is_error=False)])
    e = entries_from_message(m)[0]
    assert e["kind"] == "tool_result" and len(e["text"]) < 4100 and e["text"].endswith(" …[cut]")


def test_result_and_init_and_ignored():
    r = ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=2, session_id="s", total_cost_usd=0.01, result="ok")
    assert entries_from_message(r) == [{"kind": "result", "subtype": "success", "is_error": False, "num_turns": 2, "cost_usd": 0.01, "session_id": "s", "text": "ok"}]
    assert entries_from_message(SystemMessage("init", {"session_id": "s"})) == [{"kind": "system", "subtype": "init", "session_id": "s"}]
    assert entries_from_message(SystemMessage("other", {})) == [] and entries_from_message(UserMessage(content="typed")) == []


def test_tool_result_list_content_and_none():
    m = UserMessage(content=[
        ToolResultBlock(tool_use_id="t1", content=[{"type": "text", "text": "a"}, {"type": "image"}, {"type": "text", "text": "b"}], is_error=True),
        ToolResultBlock(tool_use_id="t2"),
    ])
    assert entries_from_message(m) == [
        {"kind": "tool_result", "tool_use_id": "t1", "text": "a\nb", "is_error": True},
        {"kind": "tool_result", "tool_use_id": "t2", "text": "", "is_error": False},
    ]


def test_unknown_message_is_ignored():
    assert entries_from_message(object()) == [] and entries_from_message({"kind": "text"}) == []


def test_init_entry_keeps_tools_and_mcp_servers():
    data = {"session_id": "s", "tools": ["Read", "mcp__dragonos__list_items"],
            "mcp_servers": [{"name": "dragonos", "status": "connected"}], "model": "m"}
    assert entries_from_message(SystemMessage("init", data)) == [{
        "kind": "system", "subtype": "init", "session_id": "s",
        "tools": ["Read", "mcp__dragonos__list_items"],
        "mcp_servers": [{"name": "dragonos", "status": "connected"}]}]
