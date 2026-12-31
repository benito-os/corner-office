"""Plan 4c Task 3: the bridge's own ``DeskClient`` and ``questions`` against the real desk ``/v1``.

Ported from Dragon ``test_e2e_bridge_client_permission`` and
``test_e2e_bridge_client_continue_free_text_and_not_live`` (an earlier version); the owner's TV
utterance becomes a desk answer (the TV path is Task 4).
"""
from __future__ import annotations

import threading
import time

import pytest

from dragonos.bridge import questions as qs
from dragonos.bridge.desk_client import DeskClient, NotLive
from tests.desk.test_bridge_v1 import SESSION, desk, desk_unlive, registry  # noqa: F401 (fixtures)


def _client(desk) -> DeskClient:
    return DeskClient(desk.base, desk.bt)


def _wait_in_thread(cl: DeskClient, qid: str, seconds: float, poll: float):
    out: dict = {}
    t = threading.Thread(target=lambda: out.setdefault(
        "a", cl.wait_answer(qid, time.monotonic() + seconds, poll)))
    t.start()
    return t, out


@pytest.mark.parametrize("option,expect", [("allow", "allow"), ("deny", "deny")])
def test_e2e_bridge_client_permission(desk, tmp_path, option, expect):  # noqa: F811
    session = {**SESSION, "cwd": str(tmp_path)}
    payload = {"hook_event_name": "PermissionRequest", "cwd": str(tmp_path), "tool_name": "Bash",
               "tool_input": {"command": "git status --short", "description": "Write e2e"}}
    cl = _client(desk)
    cl.register_session(session)
    [q] = qs.questions_from_hook(payload)
    qid = cl.post_question(q, session, 30)
    assert qid == q["id"]
    item = desk.store.get(qid)
    assert item.body == "git status --short\n\n(Write e2e)"
    assert item.extra["voice_allowable"] is True and item.extra["cwd"] == str(tmp_path)
    t, out = _wait_in_thread(cl, qid, 15, 5)
    time.sleep(0.2)
    assert desk.answer(qid, option, via="tv")[0] == 200
    t.join(15)
    ans = out["a"]
    assert ans["question_id"] == qid and ans["option_id"] == expect
    hook = qs.hook_output(payload, [q], {qid: ans})
    assert hook["hookSpecificOutput"]["decision"]["behavior"] == expect


def test_e2e_bridge_client_continue_free_text_and_not_live(desk_unlive):  # noqa: F811
    desk = desk_unlive
    payload = {"hook_event_name": "Stop", "cwd": "C:/r/repo",
               "last_assistant_message": "Done: 7x6=42."}
    cl = _client(desk)
    [q] = qs.questions_from_hook(payload)
    with pytest.raises(NotLive):
        cl.post_question(q, SESSION, 30)
    desk.open_stream()
    qid = cl.post_question(q, SESSION, 30)
    assert [o.id for o in desk.store.get(qid).options] == ["done", "_text"]
    t, out = _wait_in_thread(cl, qid, 15, 5)
    time.sleep(0.2)
    assert desk.answer(qid, "_text", "now explain why")[0] == 200
    t.join(15)
    ans = out["a"]
    assert ans["option_id"] is None and ans["text"] == "now explain why"
    hook = qs.hook_output(payload, [q], {qid: ans})
    assert hook["decision"] == "block"
    assert "now explain why" in hook["hookSpecificOutput"]["additionalContext"]
    # withdraw: the client sees None, and the card is dropped
    [q2] = qs.questions_from_hook(payload)
    qid2 = cl.post_question(q2, SESSION, 30)
    cl.withdraw(qid2, "keyboard")
    assert cl.wait_answer(qid2, time.monotonic() + 5, 2) is None
    assert desk.store.get(qid2).state == "dropped"
