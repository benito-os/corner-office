"""v0.14.0: deploy/hooks/dragon-live-hook.py's pure parts (imported by path: it is not a package module)."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from dragonos.desk.live_sessions import parse_event

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "deploy" / "hooks" / "dragon-live-hook.py"


@pytest.fixture(scope="module")
def hook():
    spec = importlib.util.spec_from_file_location("dragon_live_hook", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    # no __pycache__ beside the script: test_deploy_sample reads every file under deploy/ as text
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = old
    return mod


def _input(event="SessionStart", **kw):
    return {"session_id": "abc-123", "hook_event_name": event, "cwd": r"C:\Users\x\My Projects\DragonOS",
            "transcript_path": "/secret/t.jsonl", **kw}


@pytest.mark.parametrize("name,event", [("SessionStart", "start"), ("Stop", "stop"), ("Notification", "notify"),
                                        ("SessionEnd", "end"), ("UserPromptSubmit", "prompt")])
def test_payload_per_event_is_accepted_by_the_desk(hook, name, event):
    p = hook.build_payload(_input(name, message="secret prompt text", prompt="x"), "laptop", env={})
    assert p == {"host": "laptop", "session_id": "abc-123", "event": event, "project": "DragonOS"}
    assert parse_event(p)["event"] == event   # the desk's own check takes it


def test_payload_skips_other_events_and_bad_ids(hook):
    assert hook.build_payload(_input("PreToolUse"), "laptop", env={}) is None
    assert hook.build_payload(_input(session_id="a/b"), "laptop", env={}) is None
    assert hook.build_payload(_input(), "", env={}) is None
    assert hook.build_payload("nope", "laptop", env={}) is None


def test_url_only_when_stated(hook):
    env = {"DRAGON_LIVE_SESSION_URL": "https://claude.ai/code/session_X"}
    assert hook.build_payload(_input(), "box", env=env)["url"] == "https://claude.ai/code/session_X"
    assert "url" not in hook.build_payload(_input(), "box", env={"DRAGON_LIVE_SESSION_URL": "https://x.y/z"})
    assert "url" not in hook.build_payload(_input(), "box", env={"CLAUDE_CODE_REMOTE_SESSION_ID": "s1"})


def test_url_from_the_remote_control_bridge_id(hook):
    """v0.14.6: a Remote Control session's bridge id (Claude Code's own env, inherited by its hooks) is the link."""
    env = {"CLAUDE_CODE_BRIDGE_SESSION_ID": "session_01ExampleExampleExample0"}
    p = hook.build_payload(_input("Stop"), "laptop", env=env)
    assert p["url"] == "https://claude.ai/code/session_01ExampleExampleExample0"
    assert parse_event(p)["url"] == p["url"]   # the desk keeps it
    stated = {**env, "DRAGON_LIVE_SESSION_URL": "https://claude.ai/code/session_Stated1"}
    assert hook.build_payload(_input(), "laptop", env=stated)["url"] == "https://claude.ai/code/session_Stated1"
    for bad in ("", "abc-123", "session_", "session_short", "session_01../x", "session_01Exam?x=1", "x" * 90):
        assert "url" not in hook.build_payload(_input(), "laptop", env={"CLAUDE_CODE_BRIDGE_SESSION_ID": bad}), bad
    # never from the hook's own session_id (the local transcript id)
    assert "url" not in hook.build_payload(_input(session_id="session_01ExampleExample"), "laptop", env={})


def test_title_one_line(hook):
    p = hook.build_payload(_input(session_title="a\nb  c"), "box", env={})
    assert p["title"] == "a b c"


def test_read_config_env_over_file(hook, tmp_path):
    tok = tmp_path / "tok"
    tok.write_text(" T0KEN \n", encoding="utf-8")
    cfg_file = tmp_path / "live-hook.json"
    cfg_file.write_text(json.dumps({"url": "http://file:1/", "token_file": str(tok), "host": "box"}), encoding="utf-8")
    assert hook.read_config({}, cfg_file) == {"url": "http://file:1", "token": "T0KEN", "host": "box"}
    env = {"DRAGON_LIVE_URL": "https://env:2", "DRAGON_LIVE_HOST": "Laptop"}
    assert hook.read_config(env, cfg_file) == {"url": "https://env:2", "token": "T0KEN", "host": "laptop"}
    assert hook.read_config({"DRAGON_LIVE_HOST": "bad host!"}, tmp_path / "none.json") == {
        "url": "", "token": "", "host": ""}
    cfg_file.write_text("{broken", encoding="utf-8")
    assert hook.read_config({}, cfg_file)["url"] == ""


def test_run_never_raises_and_posts(hook, tmp_path):
    tok = tmp_path / "tok"
    tok.write_text("T", encoding="utf-8")
    env = {"DRAGON_LIVE_URL": "http://127.0.0.1:9", "DRAGON_LIVE_TOKEN_FILE": str(tok), "DRAGON_LIVE_HOST": "box"}
    none = tmp_path / "none.json"
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(req, timeout):
        seen.update(url=req.full_url, auth=req.get_header("Authorization"), timeout=timeout,
                    body=json.loads(req.data))
        return Resp()

    assert hook.run(json.dumps(_input("Notification")), env, none, opener) is True
    assert seen["url"] == "http://127.0.0.1:9/api/live-sessions" and seen["auth"] == "Bearer T"
    assert seen["timeout"] == 3.0 and seen["body"]["event"] == "notify"
    assert "transcript_path" not in json.dumps(seen["body"]) and "Users" not in json.dumps(seen["body"])

    assert hook.run(json.dumps(_input("UserPromptSubmit", prompt="secret")), env, none, opener) is True
    assert seen["timeout"] == 0.8 and seen["body"]["event"] == "prompt" and "secret" not in json.dumps(seen["body"])

    def boom(req, timeout):
        raise OSError("desk down")

    assert hook.run(json.dumps(_input()), env, none, boom) is False
    assert hook.run("{not json", env, none, opener) is False
    assert hook.run("", env, none, opener) is False
    assert hook.run(json.dumps(_input()), {}, none, opener) is False   # no config: nothing sent


def test_script_exits_zero_silently_with_a_dead_desk(tmp_path):
    tok = tmp_path / "tok"
    tok.write_text("T", encoding="utf-8")
    env = {"DRAGON_LIVE_URL": "http://127.0.0.1:9", "DRAGON_LIVE_TOKEN_FILE": str(tok), "DRAGON_LIVE_HOST": "box",
           "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")}
    for stdin in (json.dumps(_input()), "garbage", ""):
        r = subprocess.run([sys.executable, str(SCRIPT)], input=stdin, capture_output=True, text=True, env=env,
                           timeout=20)
        assert (r.returncode, r.stdout) == (0, "")


def test_live_settings_example_registers_user_prompt_submit(hook):
    """v0.18.0: the example wires UserPromptSubmit, and every hook event in it is one the script sends."""
    data = json.loads((ROOT / "deploy" / "hooks" / "live-hook.settings.example.json").read_text(encoding="utf-8"))
    assert set(data["hooks"]) == set(hook.EVENTS)
    entry = data["hooks"]["UserPromptSubmit"]
    assert entry == [{"hooks": [{"type": "command", "command": "python3 ~/.dragonos/hooks/dragon-live-hook.py",
                                 "timeout": 1}]}]   # not async: prompt must land before the turn's notify
