"""Spoken copy and banner helpers (from Dragon server.py)."""
from __future__ import annotations

from pathlib import Path

from dragonos.voice import say
from dragonos.voice.protocol import Artifact, Option, Question


def _q(**kw) -> Question:
    base = dict(id="ORC-1", source="routine", title="Ship the docs", body="b", options=[Option("a", "A")],
                artifact=Artifact("none"), item_class=None, voice_approvable=True)
    base.update(kw)
    return Question(**base)


def test_help_lines_have_no_send_it_and_one_new_task_line():
    text = "\n".join(say.HELP_LINES)
    assert len(say.HELP_LINES) == 8
    assert "send it" not in text and text.count("new task") == 1
    assert say.HELP_LINES[6] == "“new task …” — draft a task and start a lane"
    assert say.HELP_LINES[7].startswith("anything else")
    assert say.HELP_LINES[0].format(phrase="ship it").startswith("“ship it 2”")


def test_help_lines_mention_details():
    """Plan 5c B12: the help card lists "details" after the scroll line; the first line says the number."""
    assert say.HELP_LINES[0] == "“{phrase} 2” — choose option 2"
    assert say.HELP_LINES[0].format(phrase="ship it") == "“ship it 2” — choose option 2"
    assert say.HELP_LINES[2] == "“zoom in” · “zoom out” · “scroll down” · “scroll up”"
    assert say.HELP_LINES[3] == "“details” — the full text behind this card"
    assert say.SAY_NO_DETAILS == "Nothing on screen to show details for."
    assert say.SAY_CHOOSE == "To choose that, say: {words}."


def test_arrival_notice_store_item():
    q = _q(origin="store", label="TASK")
    assert say.arrival_notice(q) == "TASK · Ship the docs"
    assert say.arrival_line(q) == "New item: Ship the docs."


def test_arrival_line_keeps_a_question_mark():
    """R12c: a title that ends in "?" or "." gets no second "."."""
    assert say.arrival_line(_q(origin="store", title="Call it daily?")) == "New item: Call it daily?"
    assert say.arrival_line(_q(origin="store", title="Call it daily.")) == "New item: Call it daily."
    assert say.arrival_line(_q(origin="store", title="Ship it!")) == "New item: Ship it!"


def test_hint_for_each_case():
    """B13: six server-owned hints, the configured phrase substituted."""
    p = "make it so"
    assert say.hint_for(_q(origin="store"), p) == 'say "make it so" and the number · "later" puts it away · "help"'
    assert say.hint_for(_q(origin="store", voice_approvable=False), p) == 'needs your card · "later" puts it away'
    deny = _q(source="laptop", kind="permission", voice_approvable=False, options=[Option("deny", "Deny")])
    assert say.hint_for(deny, p) == 'say "deny" · allow needs the keyboard'
    assert say.hint_for(_q(source="laptop", kind="relay", voice_approvable=False), p) == \
        'say "deny" · allow needs the keyboard'
    allow = _q(source="laptop", kind="permission", options=[Option("allow", "Allow"), Option("deny", "Deny")])
    assert say.hint_for(allow, p) == 'say "make it so 1" to allow · "deny"'
    assert say.hint_for(_q(source="laptop", kind="continue"), p) == 'say "done", or say what next'
    assert say.hint_for(_q(source="laptop", kind="ask"), p) == 'say your answer · "later" · "help"'
    assert say.hint_for(_q(source="laptop", kind="ask", origin="lane", label="LANE"), p) == \
        'say your answer · "later" · "help"'
    assert say.hint_for(_q(origin="store", options=[]), p) == 'say your answer · "later" · "help"'
    assert set(say.HINTS) == {"approvable", "card_only", "deny_only", "allow", "continue", "free_text"}
    assert say.hint_for(_q(origin="store"), "ship it").startswith('say "ship it" and the number')


def test_allow_hint_number_follows_the_allow_chip():
    """R27: the number in the allow hint is the allow option's position (1-based) in q.options."""
    p = "make it so"
    second = _q(source="laptop", kind="permission", options=[Option("deny", "Deny"), Option("allow", "Allow")])
    assert say.hint_for(second, p) == 'say "make it so 2" to allow · "deny"'


def test_source_label():
    assert say.source_label(_q(label="DECISION")) == "DECISION"
    assert say.source_label(_q()) == "OPS"
    assert say.source_label(_q(id="NOVA-1")) == "OPS"  # no Nova branch
    assert say.source_label(_q(source="laptop")) == "LAPTOP"


def test_arrival_notice_drops_a_repeated_label_and_shortens():
    assert say.arrival_notice(_q(label="TASK", title="TASK · Ship it")) == "TASK · Ship it"
    long = _q(label="TASK", title="x" * 100)
    assert say.arrival_notice(long) == "TASK · " + "x" * 59 + "…"


def test_short():
    assert say.short("a  b\n c") == "a b c"
    assert say.short("y" * 61) == "y" * 59 + "…"
    assert say.short("y" * 60) == "y" * 60
    assert say.short("abcdef", 4) == "abc…"


def test_deny_only_is_a_laptop_permission_without_voice():
    assert say.deny_only(_q(source="laptop", kind="permission", voice_approvable=False))
    assert not say.deny_only(_q(source="laptop", kind="permission"))
    assert not say.deny_only(_q(voice_approvable=False))


def test_help_frame_is_valid():
    """From Dragon tests/test_ux11_help.py."""
    from dragonos.voice.protocol import encode
    assert '"help"' in encode({"type": "help", "lines": [ln.format(phrase="ship it") for ln in say.HELP_LINES]})


def _q_laptop() -> Question:
    return Question(id="lq_1", source="laptop", title="write dragon-test.txt", body="b",
                    options=[Option("allow", "Allow"), Option("deny", "Deny")], artifact=Artifact("none"),
                    item_class=None, voice_approvable=True, nonce=None, kind="permission")


def _q_keyboard() -> Question:
    return Question(id="lq_k", source="laptop", title="send the invoice email?",
                    body='Allow needs the keyboard; say "deny" to refuse.', options=[Option("deny", "Deny")],
                    artifact=Artifact("code", "", "gmail send"), item_class=None, voice_approvable=False,
                    kind="permission")


def test_deny_only_arrival_copy():
    """From Dragon tests/test_ux12_deny_only.py."""
    assert say.arrival_notice(_q_keyboard()) == "LAPTOP · needs the keyboard"
    assert say.arrival_line(_q_keyboard()) == say.SAY_NEW_KEYBOARD
    assert say.arrival_notice(_q_laptop()) == "LAPTOP · needs permission"  # allowable prompts unchanged


def test_laptop_lines_and_lane_notices():
    """Plan 4c Task 4: Dragon's exact laptop lines, the two new ones, and LANE banners."""
    assert say.SAY_WITHDRAWN == "The laptop took that one back."
    assert say.SAY_SENT == "Sent." and say.SAY_DENIED == "Denied."
    assert say.SAY_TOO_SOON == "Take a moment to read it, then say it again."
    assert say.SAY_UNDO_LAPTOP == "That went to the laptop — I can't take it back."
    assert say.NOTICE_PUT_AWAY == "LAPTOP · put away · still open at the keyboard"
    assert say.SAY_LAPTOP_HOW.format(phrase="ship it") == "Say ship it allow, or no."
    assert say.SAY_LAPTOP_KEYBOARD == "Allowing that needs the keyboard. Say deny to refuse it, or later."
    lane = Question(id="lane:T-1:p1", source="laptop", title="Write it: allow Bash?", body="",
                    options=[Option("allow", "Allow"), Option("deny", "Deny")], artifact=Artifact("code", "", "x"),
                    item_class=None, voice_approvable=True, kind="permission", origin="lane", label="LANE")
    assert say.arrival_notice(lane) == "LANE · needs permission"
    ask = Question(id="lane:T-1:q1", source="laptop", title="t", body="Which?", options=[Option("A", "A")],
                   artifact=Artifact("none"), item_class=None, voice_approvable=True, kind="ask", origin="lane",
                   label="LANE")
    assert say.arrival_notice(ask) == "LANE · has a question"
    deny = Question(id="lane:T-1:p2", source="laptop", title="t", body="k", options=[Option("deny", "Deny")],
                    artifact=Artifact("code", "", "x"), item_class=None, voice_approvable=False, kind="permission",
                    origin="lane", label="LANE")
    assert say.arrival_notice(deny) == "LANE · needs the keyboard"


def test_laptop_ids_never_count_as_nova():
    """From Dragon tests/test_clear_relay.py (the source_label half; relay.group_of is not ported)."""
    lq = Question(id="NOVA-a.std", source="laptop", title="t", body="b", options=[Option("allow", "Allow")],
                  artifact=Artifact("none"), item_class=None, voice_approvable=True, kind="permission")
    assert say.source_label(lq) == "LAPTOP"


def test_no_phone_in_copy():
    """From Dragon tests/test_ux2_card_only.py (say half; SAY_CARD_NOTED is relay copy, not ported)."""
    assert "phone" not in say.SAY_CARD_KEPT and "phone" not in say.SAY_CARD_UNSAVED


def test_copy_is_distinct_and_gives_a_next_step():
    """From Dragon tests/test_ux3_refusal_copy.py (SAY_WITHDRAWN is laptop copy, not ported)."""
    assert say.SAY_CHANGED != say.SAY_GONE
    assert "say it again" in say.SAY_CHANGED.lower()
    assert "answered" not in say.SAY_CHANGED


def test_press_star_copy_is_gone():
    """From Dragon tests/test_ux9_session_open.py (module half; the app.js half goes with the page)."""
    assert not hasattr(say, "SAY_PRESS_STAR")
    assert "Press star first" not in Path(say.__file__).read_text(encoding="utf-8")


def test_copy_and_timings():
    assert say.SAY_DONE == "Done."
    assert say.SAY_NOTED == "Noted."
    assert say.SAY_CHANGED == "The screen changed while you were talking. Have a look and say it again."
    assert say.SAY_UNREAD == "Read to the end first — it's still scrolling."
    assert say.SAY_UNDONE.format(title="X") == "Undone. X is back."
    assert say.CARD_NOTE.format(option="approve") == "owner would choose approve (needs card)"
    assert (say.UNDO_S, say.RECAP_S, say.ARRIVAL_CUE_S, say.WAKE_CUE_S, say.BUSY_SAY_S) == (20.0, 60.0, 20.0,
                                                                                          30.0, 5.0)
    assert (say.SCROLL_ALIVE_MIN_S, say.SCROLL_ALIVE_MAX) == (5.0, 30)
    assert (say.MAX_UTTERANCE_CHARS, say.MAX_NOTE_CHARS, say.MAX_REMARKS) == (2000, 2000, 20)
    assert (say.NOTICE_TITLE_CHARS, say.BADGE_TITLE_CHARS) == (60, 60)
    for name in ("SAY_RELAYED", "SAY_LAUNCH_OFF", "SAY_UNDO_RELAYED", "SAY_RELAY_OFF"):
        assert not hasattr(say, name), name


def test_task_lines_are_dragons():
    """4c Task 6: Dragon's task lines verbatim, plus SAY_BUDGET."""
    assert say.SAY_STARTED.format(project="demo") == "Started in demo. Its questions will show up here."
    assert say.SAY_START_FAILED == "Sorry, the task didn't start."
    assert say.SAY_WHICH_PROJECT.format(names="a or b") == "Which project? a or b."
    assert say.SAY_NO_BRIEF == "There's no brief yet. Tell me what the task is."
    assert say.SAY_NO_PROJECTS == "No projects are set up for new tasks."
    assert (say.SAY_CANCELLED, say.SAY_BRIEF_UPDATED) == ("Cancelled.", "Here's the brief.")
    assert say.SAY_BUDGET.format(reason="2 lanes live") == "Can't start it: 2 lanes live."
