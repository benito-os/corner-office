"""Plan 5e Task 5: the lane's own in-process tool server (handoff_note)."""
import asyncio

from dragonos.lanes import lanetools
from dragonos.lanes.lanetools import HANDOFF_TOOL, LANE_SERVER, make_lane_server


def _spy(monkeypatch):
    seen = {}
    real = lanetools.create_sdk_mcp_server

    def spy(name, version="1.0.0", tools=None):
        seen["name"] = name
        seen["tools"] = tools
        return real(name, version, tools)

    monkeypatch.setattr(lanetools, "create_sdk_mcp_server", spy)
    return seen


def _handler(monkeypatch, on_note):
    """The one tool's handler, as make_lane_server hands it to the SDK."""
    seen = _spy(monkeypatch)
    make_lane_server(on_note)
    # v0.12.0 D3 (Task 9 conversion): two tools now; this helper takes handoff_note by name
    only = next(t for t in seen["tools"] if t.name == "handoff_note")

    def call(args):
        out = asyncio.run(only.handler(args))
        return out["content"][0]["text"]
    return call


def test_names():
    assert LANE_SERVER == "dragonos_lane"
    assert HANDOFF_TOOL == "mcp__dragonos_lane__handoff_note"


def test_server_shape_and_one_tool(monkeypatch):
    seen = _spy(monkeypatch)

    async def on_note(note):
        return "note saved"

    server = make_lane_server(on_note)
    assert server["type"] == "sdk" and server["name"] == LANE_SERVER
    assert seen["name"] == LANE_SERVER
    # v0.12.0 D3 (Task 9 conversion): handoff_note first, then grade_rubric
    assert [t.name for t in seen["tools"]] == ["handoff_note", "grade_rubric"]
    only = seen["tools"][0]
    assert set(only.input_schema["properties"]) == {"done", "next", "open"}
    assert only.input_schema["required"] == ["done", "next"]


def test_note_is_trimmed_and_forwarded(monkeypatch):
    got = []

    async def on_note(note):
        got.append(note)
        return "note saved"

    call = _handler(monkeypatch, on_note)
    assert call({"done": "  built x  ", "next": "y" * 2500}) == "note saved"
    assert got == [{"done": "built x", "next": "y" * 2000, "open": ""}]


def test_missing_fields_are_an_error_text(monkeypatch):
    async def on_note(note):
        raise AssertionError("not reached")

    call = _handler(monkeypatch, on_note)
    assert call({"done": "x", "next": "  "}).startswith("error: ")
    assert call({"done": 3, "next": "n"}).startswith("error: ")
    assert call({}).startswith("error: ")


def test_on_note_failure_is_an_error_text(monkeypatch):
    async def on_note(note):
        raise RuntimeError("disk on fire")

    call = _handler(monkeypatch, on_note)
    assert call({"done": "d", "next": "n", "open": "o"}) == "error: RuntimeError: disk on fire"


# -- v0.12.0 D3 (spec G7): grade_rubric ------------------------------------------------------------

def _grade_handler(monkeypatch, on_grade=None):
    seen = _spy(monkeypatch)

    async def on_note(note):
        return "note saved"

    make_lane_server(on_note, on_grade=on_grade)
    tool = next(t for t in seen["tools"] if t.name == "grade_rubric")

    def call(args):
        return asyncio.run(tool.handler(args))["content"][0]["text"]
    return tool, call


def test_grade_rubric_schema_and_forwarding(monkeypatch):
    got = []

    async def on_grade(results):
        got.append(results)
        return "rubric saved"

    tool, call = _grade_handler(monkeypatch, on_grade)
    assert tool.input_schema["required"] == ["results"]
    item = tool.input_schema["properties"]["results"]["items"]
    assert set(item["properties"]) == {"id", "met", "evidence"}
    results = [{"id": "r1", "met": True, "evidence": "abc123"}]
    assert call({"results": results}) == "rubric saved" and got == [results]
    assert call({"results": "r1"}).startswith("error: ")
    assert call({}).startswith("error: ")


def test_grade_rubric_errors_are_text(monkeypatch):
    async def on_grade(results):
        raise ValueError("r1: met needs evidence")

    _tool, call = _grade_handler(monkeypatch, on_grade)
    assert call({"results": [{"id": "r1", "met": True}]}) == "error: r1: met needs evidence"
    _tool, call = _grade_handler(monkeypatch, None)
    assert call({"results": [{"id": "r1", "met": False}]}).startswith("error: ")
