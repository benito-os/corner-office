"""One opt-in test against the real Claude CLI: start, resume, answer a question, allow a Write.

Runs only with DRAGONOS_LIVE=1. It uses the default SDK client factory, the logged-in Claude
subscription and one or two lane starts. DRAGONOS_LIVE_CLI optionally names the CLI to use
(cfg.claude_cli); unset means the SDK's bundled CLI.
"""
import json
import os
import time

import pytest

from dragonos.config import Config
from dragonos.lanes.runner import Runner
from dragonos.store.items import Item
from dragonos.store.projects import Project
from dragonos.store.store import Store

STEP_TIMEOUT = 120.0
READ_ONLY = ("Read", "Glob", "Grep", "LS")

PROJECT_RULES = """# Live test project

These are the only rules of this project. Do not use any tool except AskUserQuestion and,
for the "write it" rule only, Write.

- When the item says ping, reply with exactly one word: pong
- When a message says choose, call the AskUserQuestion tool with exactly one question.
  The question text is "Which?", the header is "Pick", multiSelect is false, and the two
  options are "A (Recommended)" (description "first") and "B" (description "second").
  After the answer comes back, reply with exactly the chosen label and nothing else.
- When a message says "write it", create the file note.txt in the project directory
  containing exactly "hello" with the Write tool, then reply "written".
"""


def _wait(runner, item_id, cond, what):
    """Poll cond(lane, transcript) until true; auto-allow read-only permission prompts."""
    deadline = time.monotonic() + STEP_TIMEOUT
    while time.monotonic() < deadline:
        lane = runner.lanes.get(item_id)
        transcript = runner.lanes.transcript(item_id)
        if lane is not None and cond(lane, transcript):
            return lane, transcript
        if lane is not None and lane.pending is not None and lane.pending.kind == "permission":
            assert lane.pending.tool in READ_ONLY, f"unexpected permission prompt: {lane.pending}"
            runner.reply(item_id, lane.pending.id, decision="allow")
        time.sleep(0.5)
    raise AssertionError(f"timed out after {STEP_TIMEOUT:.0f}s waiting for {what}")


def _results_after(transcript, index):
    return [e for e in transcript[index:] if e.get("kind") == "result"]


def _texts(transcript):
    return [e["text"] for e in transcript if e.get("kind") == "text"]


@pytest.mark.live
@pytest.mark.skipif(os.environ.get("DRAGONOS_LIVE") != "1",
                    reason="set DRAGONOS_LIVE=1 to run against the real Claude CLI")
def test_live_lane_resume_and_question(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "CLAUDE.md").write_text(PROJECT_RULES, encoding="utf-8")
    store_root = tmp_path / "store"
    store_root.mkdir()
    store = Store(store_root)
    store.save_project(Project(slug="live", path=proj.as_posix(), name="Live", host="laptop"))
    store.save(Item(id="LV-1", kind="task", state="open", title="ping", project="live"))
    cfg = Config(store=store_root, host_role="laptop", lane_hosts=["laptop"], max_lanes=1,
                 daily_starts=5, claude_cli=os.environ.get("DRAGONOS_LIVE_CLI") or None,
                 orchestrator=False)
    runner = Runner(store, cfg)
    runner.start_thread()
    print(f"\nlive: cli {cfg.claude_cli or 'bundled'}")
    try:
        # 1. fresh start: the item context goes in, the lane answers pong and goes idle
        runner.start("LV-1")
        lane, transcript = _wait(runner, "LV-1",
                                 lambda l, t: l.state == "idle" and _results_after(t, 0),
                                 "the first turn to finish")
        assert any("pong" in text.lower() for text in _texts(transcript)), transcript
        assert lane.session_id
        first_session = lane.session_id

        # 2. stop, then send: the lane resumes by session id and sends only the new message
        runner.stop("LV-1", note="live test")
        assert runner.lanes.get("LV-1").state == "stopped"
        mark = len(runner.lanes.transcript("LV-1"))
        runner.send("LV-1", "choose")
        assert any("lane resumed" in line for line in store.ledger_tail(20))
        contexts = [e for e in runner.lanes.transcript("LV-1")
                    if e.get("kind") == "owner" and e.get("role") == "context"]
        assert len(contexts) == 1
        lane, transcript = _wait(
            runner, "LV-1",
            lambda l, t: l.pending is not None and l.pending.kind == "question",
            "the AskUserQuestion prompt")
        assert runner.lanes.get("LV-1").session_id == first_session
        question = lane.pending.questions[0]
        labels = [o.get("label", "") for o in question.get("options", [])]
        choice = next(label for label in labels if label.startswith("A"))

        # 3. answer from the "desk": the live callback resumes and the lane replies with A
        runner.reply("LV-1", lane.pending.id, answers={question["question"]: choice})
        lane, transcript = _wait(
            runner, "LV-1",
            lambda l, t: l.state == "idle" and l.pending is None and _results_after(t, mark),
            "the answered turn to finish")
        texts = _texts(transcript[mark:])
        assert texts, "the answered turn produced no text entry"
        assert texts[-1].strip().startswith("A"), texts[-1]

        # 4. a permission round trip: the lane asks to Write, the "desk" allows it
        mark = len(transcript)
        note_file = proj / "note.txt"
        runner.send("LV-1", "write it")
        prompted = False
        deadline = time.monotonic() + STEP_TIMEOUT
        while True:
            assert time.monotonic() < deadline, "timed out waiting for the Write prompt"
            lane = runner.lanes.get("LV-1")
            transcript = runner.lanes.transcript("LV-1")
            if lane.pending is not None and lane.pending.kind == "permission":
                if lane.pending.tool == "Write":
                    runner.reply("LV-1", lane.pending.id, decision="allow")
                    prompted = True
                    break
                assert lane.pending.tool in READ_ONLY, f"unexpected prompt: {lane.pending}"
                runner.reply("LV-1", lane.pending.id, decision="allow")
            elif lane.state == "idle" and _results_after(transcript, mark):
                break   # the turn ended without a Write prompt
            time.sleep(0.5)
        lane, transcript = _wait(
            runner, "LV-1",
            lambda l, t: l.state == "idle" and l.pending is None and _results_after(t, mark),
            "the write turn to finish")
        if not prompted:
            assert note_file.exists(), "no Write prompt and no note.txt: " + repr(transcript[mark:])
            print("live: Write was auto-allowed by the project's permission mode (no prompt)")
        else:
            print("live: Write prompt shown and allowed from the desk")
        assert note_file.exists(), "note.txt not written"
        assert "hello" in note_file.read_text(encoding="utf-8")
        texts = _texts(transcript[mark:])
        assert texts and "written" in texts[-1].lower(), texts
    finally:
        try:
            tail = runner.lanes.transcript("LV-1")[-15:]
            print("live transcript tail:")
            for entry in tail:
                print("  " + json.dumps(entry, ensure_ascii=False)[:400])
        except Exception as e:  # noqa: BLE001 - the tail is diagnostics only
            print(f"live transcript tail unavailable: {e}")
        finally:
            runner.shutdown()
