"""R11 base key: the usage base assumes a resume keeps the same session id, so a resume must never fork."""
import claude_agent_sdk

from dragonos.lanes import runner


def _record(monkeypatch):
    seen = {}

    class Opts:
        def __init__(self, **kw):
            seen["opts"] = kw

    class Client:
        def __init__(self, options):
            seen["client_options"] = options

    monkeypatch.setattr(claude_agent_sdk, "ClaudeAgentOptions", Opts)
    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)
    return seen


def test_resume_never_forks_the_session(monkeypatch):
    seen = _record(monkeypatch)
    runner._sdk_factory({"item_id": "X-1", "cwd": ".", "resume": "sess-1"}, lambda *a: None)
    kw = seen["opts"]
    assert kw["resume"] == "sess-1"
    assert not kw.get("fork_session")
    assert not kw.get("continue_conversation")
    assert "session_id" not in kw

    seen.clear()
    runner._sdk_factory({"item_id": "X-1", "cwd": ".", "session_id": "s"}, lambda *a: None)
    kw = seen["opts"]
    assert "resume" not in kw
    assert kw["session_id"] == "s"
    assert not kw.get("fork_session")


def test_factory_passes_the_sessions_system_prompt_and_settings(monkeypatch):
    """Task 14 fix round 1: the pinned session's preset + append reaches ClaudeAgentOptions (it was dropped), the
    preset stays the default, and a session's ``settings`` (autoMemoryDirectory) passes through."""
    seen = {}

    class Client:
        def __init__(self, options):
            seen["options"] = options

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)
    prompt = {"type": "preset", "preset": "claude_code", "append": "You are Dragon."}
    runner._sdk_factory({"cwd": ".", "system_prompt": prompt, "settings": '{"autoMemoryDirectory": "m"}'},
                        lambda *a: None)
    opts = seen["options"]
    assert isinstance(opts, claude_agent_sdk.ClaudeAgentOptions)
    assert opts.system_prompt == prompt
    assert opts.settings == '{"autoMemoryDirectory": "m"}'
    runner._sdk_factory({"cwd": "."}, lambda *a: None)
    assert seen["options"].system_prompt == {"type": "preset", "preset": "claude_code"}
