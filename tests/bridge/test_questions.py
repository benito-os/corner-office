from dragonos.bridge import questions as Q

PERM = {"hook_event_name": "PermissionRequest", "session_id": "s1", "cwd": "C:\\work\\repo",
        "tool_name": "Bash", "tool_input": {"command": "echo bridge-ok > out.txt", "description": "Write a file"}}
STOP = {"hook_event_name": "Stop", "session_id": "s1", "cwd": "/home/b/repo", "stop_hook_active": False,
        "last_assistant_message": "Done. Tests pass."}
ASK = {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion", "session_id": "s1", "cwd": "/r",
       "tool_input": {"questions": [{"question": "Which framework?", "header": "Framework", "multiSelect": False,
                                     "options": [{"label": "React", "description": ""}, {"label": "Vue", "description": ""}]}]}}


def test_permission_question_shape():
    (q,) = Q.questions_from_hook(PERM)
    assert q["source"] == "laptop" and q["kind"] == "permission"
    assert q["title"] == "repo: allow Bash?"
    assert q["body"].startswith("echo bridge-ok > out.txt")
    assert [o["id"] for o in q["options"]] == ["allow", "deny"]
    assert q["artifact"] == {"kind": "none", "ref": "", "text": ""}
    assert q["item_class"] is None and q["voice_approvable"] is True and q["nonce"] is None
    assert q["id"].startswith("lq_")


def test_permission_allow_deny_fallthrough():
    (q,) = Q.questions_from_hook(PERM)
    out = Q.hook_output(PERM, [q], {q["id"]: {"option_id": "allow", "text": ""}})
    assert out == {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}}
    out = Q.hook_output(PERM, [q], {q["id"]: {"option_id": "deny", "text": "not that file"}})
    assert out["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    assert "not that file" in out["hookSpecificOutput"]["decision"]["message"]
    # free text without a verdict, unknown option, no answer, or an answer to a different question: fall through
    assert Q.hook_output(PERM, [q], {q["id"]: {"option_id": None, "text": "hmm"}}) is None
    assert Q.hook_output(PERM, [q], {q["id"]: {"option_id": "yes", "text": ""}}) is None
    assert Q.hook_output(PERM, [q], {q["id"]: None}) is None
    assert Q.hook_output(PERM, [q], {"lq_other": {"option_id": "allow", "text": ""}}) is None


def test_stop_question_and_block():
    (q,) = Q.questions_from_hook(STOP)
    assert q["kind"] == "continue" and q["body"] == "Done. Tests pass." and q["title"].startswith("repo:")
    out = Q.hook_output(STOP, [q], {q["id"]: {"option_id": None, "text": "now also update the README"}})
    assert out["decision"] == "block" and out["hookSpecificOutput"]["additionalContext"].endswith("now also update the README")
    assert Q.hook_output(STOP, [q], {q["id"]: {"option_id": "done", "text": ""}}) is None
    assert Q.hook_output(STOP, [q], {q["id"]: {"option_id": None, "text": "   "}}) is None
    assert Q.hook_output(STOP, [q], {q["id"]: None}) is None


def test_ask_user_question_roundtrip():
    (q,) = Q.questions_from_hook(ASK)
    assert q["kind"] == "ask" and [o["id"] for o in q["options"]] == ["React", "Vue"]
    out = Q.hook_output(ASK, [q], {q["id"]: {"option_id": "Vue", "text": ""}})
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert hso["updatedInput"]["answers"] == {"Which framework?": "Vue"}
    assert hso["updatedInput"]["questions"] == ASK["tool_input"]["questions"]
    out = Q.hook_output(ASK, [q], {q["id"]: {"option_id": None, "text": "Svelte"}})
    assert out["hookSpecificOutput"]["updatedInput"]["answers"] == {"Which framework?": "Svelte"}
    assert Q.hook_output(ASK, [q], {q["id"]: None}) is None


def test_other_events_ask_nothing():
    assert Q.questions_from_hook({"hook_event_name": "PostToolUse"}) == []
    assert Q.questions_from_hook({"hook_event_name": "PreToolUse", "tool_name": "Bash"}) == []


def test_continue_body_clipped():
    big = {"hook_event_name": "Stop", "cwd": "/r", "last_assistant_message": "x" * 10000}
    (q,) = Q.questions_from_hook(big)
    assert len(q["body"]) < 4000 and "elided" in q["body"]


def test_relay_question_and_verdict():
    q = Q.question_from_relay({"request_id": "abcde", "tool_name": "Bash", "description": "Run shell command",
                               "input_preview": '{"command": "rm -rf build"}'}, cwd="/x/repo")
    assert q["kind"] == "relay" and q["body"] == '{"command": "rm -rf build"}' and q["title"] == "repo: allow Bash?"
    assert Q.relay_verdict(q, {"option_id": "allow", "text": ""}) == "allow"
    assert Q.relay_verdict(q, {"option_id": "deny", "text": ""}) == "deny"
    assert Q.relay_verdict(q, {"option_id": None, "text": "yes"}) is None
    assert Q.relay_verdict(q, None) is None


def test_relay_drops_generic_description():
    p = {"request_id": "abcde", "tool_name": "Bash", "description": "Run shell command", "input_preview": "ls -la"}
    assert Q.question_from_relay(p, cwd="/x/repo")["body"] == "ls -la"


def test_relay_appends_specific_description():
    p = {"request_id": "abcde", "tool_name": "Write", "description": "Write a file", "input_preview": "a.txt"}
    assert Q.question_from_relay(p, cwd="/x/repo")["body"].endswith("\n\n(Write a file)")


def test_relay_preview_shown_as_sent():
    prev = '{"token": "***", "command": "ls"}'
    p = {"request_id": "abcde", "tool_name": "Bash", "description": "Run shell command", "input_preview": prev}
    assert Q.question_from_relay(p, cwd="/x/repo")["body"] == prev


def test_hook_bash_generic_description_dropped():
    from dragonos import bridge_api
    ti = {"command": "ls", "description": "Run shell command"}
    assert Q.tool_call_text("Bash", ti) == "ls"
    assert bridge_api.render_tool_call("Bash", ti) == "ls"


def test_hook_bash_specific_description_kept():
    from dragonos import bridge_api
    ti = {"command": "ls", "description": "List files"}
    assert Q.tool_call_text("Bash", ti) == "ls\n\n(List files)"
    assert bridge_api.render_tool_call("Bash", ti) == "ls\n\n(List files)"
