"""Daemon <-> stub dragon round trips over loopback. The test plays the TV by answering through /stub/*."""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error

import pytest

from dragonos.bridge import HOOK_SCRIPT as HOOK
from dragonos.bridge.desk_client import DeskClient

from tests.bridge.conftest import http

PERM = {"hook_event_name": "PermissionRequest", "session_id": "sess-1", "cwd": "C:\\w\\repo",
        "tool_name": "Bash", "tool_input": {"command": "echo hi > f.txt"}}
STOP = {"hook_event_name": "Stop", "session_id": "sess-1", "cwd": "C:\\w\\repo", "stop_hook_active": False,
        "last_assistant_message": "All done."}


def wait_pending(stub, n=1, timeout=5):
    t0 = time.time()
    while time.time() - t0 < timeout:
        _, body = http("GET", stub.url + "/stub/questions")
        if len(body["questions"]) >= n:
            return body["questions"]
        time.sleep(0.05)
    raise AssertionError("question never reached the stub")


def hook_in_thread(bridge, payload):
    box = {}

    def run():
        box["resp"] = http("POST", bridge.url + "/hook", payload, timeout=60)

    t = threading.Thread(target=run)
    t.start()
    return t, box


def test_permission_allow_roundtrip(stub, bridge):
    t, box = hook_in_thread(bridge, PERM)
    (q,) = wait_pending(stub)
    assert q["kind"] == "permission" and q["body"] == "echo hi > f.txt" and q["session"]["session_id"] == "sess-1"
    http("POST", f"{stub.url}/stub/questions/{q['id']}/answer", {"option_id": "allow", "text": "yes go"})
    t.join(10)
    assert box["resp"] == (200, {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "allow"}}})


def test_permission_deny_roundtrip(stub, bridge):
    t, box = hook_in_thread(bridge, PERM)
    (q,) = wait_pending(stub)
    http("POST", f"{stub.url}/stub/questions/{q['id']}/answer", {"option_id": "deny", "text": ""})
    t.join(10)
    assert box["resp"][0] == 200 and box["resp"][1]["hookSpecificOutput"]["decision"]["behavior"] == "deny"


def test_stop_free_text_becomes_block(stub, bridge):
    t, box = hook_in_thread(bridge, STOP)
    (q,) = wait_pending(stub)
    assert q["kind"] == "continue" and q["body"] == "All done."
    http("POST", f"{stub.url}/stub/questions/{q['id']}/answer", {"option_id": None, "text": "great, now run the tests"})
    t.join(10)
    status, out = box["resp"]
    assert status == 200 and out["decision"] == "block" and out["hookSpecificOutput"]["additionalContext"].endswith("great, now run the tests")


def test_stop_done_falls_through(stub, bridge):
    t, box = hook_in_thread(bridge, STOP)
    (q,) = wait_pending(stub)
    http("POST", f"{stub.url}/stub/questions/{q['id']}/answer", {"option_id": "done", "text": ""})
    t.join(10)
    assert box["resp"] == (204, None)


def test_timeout_falls_through_and_withdraws(stub, bridge):
    bridge.cfg.permission_wait = 1
    t, box = hook_in_thread(bridge, PERM)
    (q,) = wait_pending(stub)
    t.join(15)
    assert box["resp"] == (204, None)
    assert stub.questions[q["id"]]["withdrawn"] is True
    assert bridge.pending == {}


def test_not_live_falls_through_immediately(stub, bridge):
    http("POST", stub.url + "/stub/live", {"live": False})
    t0 = time.time()
    assert http("POST", bridge.url + "/hook", PERM) == (204, None)
    assert time.time() - t0 < 2


def test_dragon_down_falls_through(bridge):
    bridge.client.base_url = "http://127.0.0.1:1"  # nothing listens
    assert http("POST", bridge.url + "/hook", PERM) == (204, None)


def test_wrong_token_is_rejected_by_dragon(stub, bridge):
    bridge.client.token = "wrong"
    assert http("POST", bridge.url + "/hook", PERM) == (204, None)
    assert stub.questions == {}


def test_answer_to_other_question_is_ignored(stub, bridge):
    t, box = hook_in_thread(bridge, PERM)
    (q,) = wait_pending(stub)
    # a stray "yes" for an id the bridge never asked
    assert http("POST", f"{stub.url}/stub/questions/lq_nope/answer", {"option_id": "allow"})[0] == 404
    http("POST", f"{stub.url}/stub/questions/{q['id']}/answer", {"option_id": "deny"})
    t.join(10)
    assert box["resp"][1]["hookSpecificOutput"]["decision"]["behavior"] == "deny"


def test_session_lifecycle_and_notifications(stub, bridge):
    assert http("POST", bridge.url + "/hook", {"hook_event_name": "SessionStart", "session_id": "s9", "cwd": "/r"}) == (204, None)
    assert stub.sessions["s9"]["mode"] == "hooks"
    http("POST", bridge.url + "/hook", {"hook_event_name": "Notification", "session_id": "s9", "cwd": "/r",
                                        "notification_type": "idle_prompt", "message": "waiting"})
    assert stub.events[-1]["notification_type"] == "idle_prompt"
    http("POST", bridge.url + "/hook", {"hook_event_name": "SessionEnd", "session_id": "s9", "cwd": "/r"})
    assert "s9" not in stub.sessions


def test_relay_roundtrip(stub, bridge):
    http("POST", bridge.url + "/hook", {"hook_event_name": "SessionStart", "session_id": "s2", "cwd": "/r2"})
    box = {}
    params = {"request_id": "abcde", "tool_name": "Write", "description": "Write a file", "input_preview": '{"file_path": "x"}'}
    t = threading.Thread(target=lambda: box.update(resp=http("POST", bridge.url + "/relay", {"params": params, "cwd": "/r2"}, timeout=60)))
    t.start()
    (q,) = wait_pending(stub)
    assert q["kind"] == "relay" and q["session"]["session_id"] == "s2"
    http("POST", f"{stub.url}/stub/questions/{q['id']}/answer", {"option_id": "allow"})
    t.join(10)
    assert box["resp"] == (200, {"behavior": "allow"})


def test_inbox_routed_to_channel_by_cwd(stub, bridge):
    http("POST", bridge.url + "/hook", {"hook_event_name": "SessionStart", "session_id": "s3", "cwd": "/r3"})
    _, reg = http("POST", bridge.url + "/channels", {"channel_id": "ch1", "cwd": "/r3"})
    assert reg["session_id"] == "s3" and stub.sessions["s3"]["mode"] == "channel"
    http("POST", f"{stub.url}/stub/sessions/s3/inbox", {"text": "hello from the couch"})
    status, body = http("GET", bridge.url + "/inbox?channel_id=ch1&wait=5", timeout=30)
    assert status == 200 and body["messages"][0]["text"] == "hello from the couch"


def test_hook_script_forwards_and_fails_open(bridge, tmp_path):
    """Run the real hook entrypoint as Claude Code would: JSON on stdin, JSON (or nothing) on stdout."""
    hook = str(HOOK)
    sf = tmp_path / "daemon-secret"
    sf.write_text(bridge.cfg.secret, encoding="utf-8")
    env = {**os.environ, "DRAGONOS_BRIDGE_PORT": str(bridge.port), "DRAGONOS_BRIDGE_HOOK_TIMEOUT": "20",
           "DRAGONOS_DAEMON_SECRET_FILE": str(sf)}
    # TV not live? Here: dragon unreachable -> prints nothing, exit 0
    bridge.client.base_url = "http://127.0.0.1:1"
    p = subprocess.run([sys.executable, hook], input=json.dumps(PERM), capture_output=True, text=True, env=env, timeout=60)
    assert p.returncode == 0 and p.stdout == ""
    # daemon down -> prints nothing, exit 0
    env["DRAGONOS_BRIDGE_PORT"] = "1"
    p = subprocess.run([sys.executable, hook], input=json.dumps(PERM), capture_output=True, text=True, env=env, timeout=60)
    assert p.returncode == 0 and p.stdout == ""


# --- reason=keyboard: the terminal moved on while the TV still showed the question (contract §2) -----------------

ASK = {"hook_event_name": "PreToolUse", "session_id": "sess-1", "cwd": "C:\\w\\repo", "tool_name": "AskUserQuestion",
       "tool_use_id": "toolu_ask1",
       "tool_input": {"questions": [{"question": "Which db?", "header": "DB",
                                     "options": [{"label": "sqlite"}, {"label": "postgres"}]}]}}


def deletes(stub, qid):
    """The withdraw reasons the stub desk got for ``qid``, in order."""
    return [line.split("?reason=", 1)[1].split()[0] for line in list(stub.log)
            if f"DELETE /v1/questions/{qid}?reason=" in line]


def event(payload, **kw):
    return {"session_id": payload["session_id"], "cwd": payload["cwd"], **kw}


KEYBOARD_EVENTS = {
    "UserPromptSubmit": event(PERM, hook_event_name="UserPromptSubmit", prompt="no, do it differently"),
    "SessionEnd": event(PERM, hook_event_name="SessionEnd", reason="prompt_input_exit"),
    "PostToolUse": event(PERM, hook_event_name="PostToolUse", tool_name="Bash", tool_input=PERM["tool_input"],
                         tool_use_id="toolu_1", tool_response={"stdout": ""}),
    "PostToolUseFailure": event(PERM, hook_event_name="PostToolUseFailure", tool_name="Bash",
                                tool_input=PERM["tool_input"], tool_use_id="toolu_1", error="exit 1"),
}


@pytest.mark.parametrize("name", sorted(KEYBOARD_EVENTS))
def test_keyboard_event_withdraws_and_releases_the_hook(stub, bridge, name):
    t, box = hook_in_thread(bridge, PERM)
    (q,) = wait_pending(stub)
    t0 = time.monotonic()
    assert http("POST", bridge.url + "/hook", KEYBOARD_EVENTS[name]) == (204, None)
    t.join(3)
    assert not t.is_alive() and time.monotonic() - t0 < 3   # the wait is 8 s: released, not timed out
    assert box["resp"] == (204, None)                        # falls through: the terminal's answer stands
    assert stub.questions[q["id"]]["withdrawn"] is True and stub.questions[q["id"]]["answer"] is None
    assert deletes(stub, q["id"]) == ["keyboard"]           # exactly one DELETE, no "timeout" after it
    assert bridge.pending == {}


def test_stop_withdraws_the_old_question_then_asks_its_own(stub, bridge):
    t, box = hook_in_thread(bridge, PERM)
    (perm,) = wait_pending(stub)
    t2, box2 = hook_in_thread(bridge, STOP)
    t.join(3)
    assert not t.is_alive() and box["resp"] == (204, None)
    assert deletes(stub, perm["id"]) == ["keyboard"]
    (cont,) = wait_pending(stub)
    # the stub holds the question before the bridge records it as pending: wait for the bridge
    t0 = time.time()
    while list(bridge.pending) != [cont["id"]] and time.time() - t0 < 5:
        time.sleep(0.05)
    assert cont["kind"] == "continue" and list(bridge.pending) == [cont["id"]]
    http("POST", f"{stub.url}/stub/questions/{cont['id']}/answer", {"option_id": "done", "text": ""})
    t2.join(10)
    assert box2["resp"] == (204, None) and deletes(stub, cont["id"]) == []


def test_ask_is_matched_by_tool_use_id(stub, bridge):
    t, box = hook_in_thread(bridge, ASK)
    (q,) = wait_pending(stub)
    other = event(ASK, hook_event_name="PostToolUse", tool_name="AskUserQuestion", tool_use_id="toolu_other",
                  tool_input=ASK["tool_input"], tool_response={})
    assert http("POST", bridge.url + "/hook", other) == (204, None)
    assert list(bridge.pending) == [q["id"]] and deletes(stub, q["id"]) == []
    done = event(ASK, hook_event_name="PostToolUse", tool_name="AskUserQuestion", tool_use_id="toolu_ask1",
                 tool_input={**ASK["tool_input"], "answers": {"Which db?": "sqlite"}}, tool_response={})
    assert http("POST", bridge.url + "/hook", done) == (204, None)
    t.join(3)
    assert not t.is_alive() and box["resp"] == (204, None)
    assert deletes(stub, q["id"]) == ["keyboard"]


def test_unrelated_events_do_not_withdraw(stub, bridge):
    t, box = hook_in_thread(bridge, PERM)
    (q,) = wait_pending(stub)
    for payload in (
        {**KEYBOARD_EVENTS["UserPromptSubmit"], "session_id": "sess-2"},   # another session
        {**KEYBOARD_EVENTS["SessionEnd"], "session_id": "sess-2"},
        {**KEYBOARD_EVENTS["PostToolUse"], "tool_input": {"command": "ls"}},   # a parallel call of the same tool
        {**KEYBOARD_EVENTS["PostToolUse"], "tool_name": "Read"},
        event(PERM, hook_event_name="Notification", notification_type="permission_prompt", message="needs you"),
        event(PERM, hook_event_name="SessionStart", source="resume"),
    ):
        assert http("POST", bridge.url + "/hook", payload) == (204, None)
    assert list(bridge.pending) == [q["id"]] and deletes(stub, q["id"]) == []
    http("POST", f"{stub.url}/stub/questions/{q['id']}/answer", {"option_id": "allow"})
    t.join(10)
    assert box["resp"][1]["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    assert deletes(stub, q["id"]) == []


def test_no_keyboard_withdraw_after_an_answer(stub, bridge):
    t, box = hook_in_thread(bridge, PERM)
    (q,) = wait_pending(stub)
    http("POST", f"{stub.url}/stub/questions/{q['id']}/answer", {"option_id": "allow"})
    t.join(10)
    assert box["resp"][0] == 200
    for name in sorted(KEYBOARD_EVENTS):
        assert http("POST", bridge.url + "/hook", KEYBOARD_EVENTS[name]) == (204, None)
    assert deletes(stub, q["id"]) == [] and stub.questions[q["id"]]["withdrawn"] is False


def test_keyboard_wins_over_an_answer_still_in_flight(stub, bridge, monkeypatch):
    """The desk answered, but the terminal's event takes the question before the waiter does: the hook still
    falls through (the terminal moved on) and only the keyboard DELETE is sent."""
    real_wait = bridge.client.wait_answer

    def wait_then_lose(qid, **kw):
        answer = real_wait(qid, **kw)
        assert answer is not None
        assert bridge.withdraw_answered_elsewhere(KEYBOARD_EVENTS["UserPromptSubmit"]) == [qid]
        return answer

    monkeypatch.setattr(bridge.client, "wait_answer", wait_then_lose)
    t, box = hook_in_thread(bridge, PERM)
    (q,) = wait_pending(stub)
    http("POST", f"{stub.url}/stub/questions/{q['id']}/answer", {"option_id": "allow"})
    t.join(10)
    assert box["resp"] == (204, None)
    assert deletes(stub, q["id"]) == ["keyboard"] and bridge.pending == {}


def test_timeout_still_sends_exactly_one_timeout_withdraw(stub, bridge):
    bridge.cfg.permission_wait = 1
    t, box = hook_in_thread(bridge, PERM)
    (q,) = wait_pending(stub)
    t.join(15)
    assert box["resp"] == (204, None) and deletes(stub, q["id"]) == ["timeout"]
    assert http("POST", bridge.url + "/hook", KEYBOARD_EVENTS["UserPromptSubmit"]) == (204, None)
    assert deletes(stub, q["id"]) == ["timeout"]


def test_wait_answer_cancel_releases_a_retrying_waiter():
    """Desk unreachable after the question was filed: setting ``cancel`` ends the wait without the deadline."""
    c = DeskClient("http://127.0.0.1:1", "t")
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))

    c._call = boom
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    t0 = time.monotonic()
    assert c.wait_answer("lq_x", deadline=time.monotonic() + 60, cancel=cancel) is None
    assert time.monotonic() - t0 < 3 and len(calls) == 1
    cancel_first = threading.Event()
    cancel_first.set()
    assert c.wait_answer("lq_x", deadline=time.monotonic() + 60, cancel=cancel_first) is None and len(calls) == 1


def test_a_late_user_prompt_submit_withdraws_nothing_filed_after_it(stub, bridge):
    """The async UserPromptSubmit fired before the question was filed (the hook stamps when it fired): no withdraw."""
    from dragonos.bridge.daemon import FIRED_AT

    t, box = hook_in_thread(bridge, PERM)
    (q,) = wait_pending(stub)
    late = {**KEYBOARD_EVENTS["UserPromptSubmit"], FIRED_AT: time.time() - 60}
    assert http("POST", bridge.url + "/hook", late) == (204, None)
    assert list(bridge.pending) == [q["id"]] and deletes(stub, q["id"]) == []
    fresh = {**KEYBOARD_EVENTS["UserPromptSubmit"], FIRED_AT: time.time() + 1}
    assert http("POST", bridge.url + "/hook", fresh) == (204, None)
    t.join(3)
    assert not t.is_alive() and deletes(stub, q["id"]) == ["keyboard"]


def test_hook_stamps_only_user_prompt_submit():
    from dragonos.bridge import hook as H

    prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "s"}
    out = json.loads(H.stamp(json.dumps(prompt), prompt))
    assert abs(out[H.FIRED_AT] - time.time()) < 5 and out["session_id"] == "s"
    raw = json.dumps(PERM)
    assert H.stamp(raw, PERM) is raw


def test_one_failing_withdraw_does_not_cost_the_others_theirs(stub, bridge, monkeypatch):
    t1, _ = hook_in_thread(bridge, PERM)
    wait_pending(stub)
    t2, _ = hook_in_thread(bridge, {**PERM, "tool_use_id": "toolu_2", "tool_input": {"command": "ls"}})
    deadline = time.monotonic() + 5
    while len(bridge.pending) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(bridge.pending) == 2
    sent = []
    real = bridge.client.withdraw

    def flaky(qid, reason="timeout"):
        sent.append(qid)
        real(qid, reason)
        if len(sent) == 1:
            raise RuntimeError("unexpected")   # after its DELETE went out: the next one must still go

    monkeypatch.setattr(bridge.client, "withdraw", flaky)
    gone = bridge.withdraw_answered_elsewhere(KEYBOARD_EVENTS["SessionEnd"])
    assert len(gone) == 2 and sorted(sent) == sorted(gone)
    assert [deletes(stub, qid) for qid in gone] == [["keyboard"], ["keyboard"]]
    t1.join(5)
    t2.join(5)
    assert not t1.is_alive() and not t2.is_alive() and bridge.pending == {}


def test_hook_stamp_overrides_a_fired_at_already_in_the_payload():
    """The hook's own stamp wins: a payload cannot carry an old time that would shield a newer question, nor a
    future one that would withdraw it."""
    from dragonos.bridge import hook as H

    for forged in (0, time.time() + 3600, "soon"):
        prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "s", H.FIRED_AT: forged}
        out = json.loads(H.stamp(json.dumps(prompt), prompt))
        assert abs(out[H.FIRED_AT] - time.time()) < 5, forged
