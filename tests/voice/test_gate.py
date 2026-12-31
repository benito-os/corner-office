"""Voice gate (ported from Dragon tests/test_gate.py; scroll phrases from tests/test_scroll.py)."""
from dragonos.voice.gate import CARD_ONLY, is_approval, normalize, voice_approvable
from dragonos.voice.protocol import Artifact, Option, Question

SLUGS = ("money", "customer-text", "listing", "pricing", "config")


def _q(options, voice_ok=True, item_class="code"):
    return Question(
        id="q1",
        source="laptop",
        title="t",
        body="b",
        options=options,
        artifact=Artifact(kind="none"),
        item_class=item_class,
        voice_approvable=voice_ok,
    )


ONE = [Option(id="go", label="Go")]
TWO = [Option(id="grid", label="Grid"), Option(id="list", label="List")]


def test_card_only_classes():
    assert CARD_ONLY == frozenset(SLUGS)
    for slug in SLUGS:
        assert voice_approvable(slug) is False
    assert voice_approvable("code") is True


def test_missing_class_is_card_only():
    assert voice_approvable(None) is False
    assert voice_approvable("") is False


def test_phrase_alone_approves_single_option():
    q = _q(ONE)
    assert is_approval("Ship it.", q, "ship it") == ONE[0]


def test_phrase_plus_label_picks_option():
    q = _q(TWO)
    assert is_approval("ship it list", q, "ship it").id == "list"


def test_phrase_inside_sentence_rejected():
    assert is_approval("don't ship it yet", _q(ONE), "ship it") is None
    assert is_approval("don't ship it yet", _q(TWO), "ship it") is None


def test_card_only_never_approves():
    q = _q(ONE, voice_ok=False)
    assert is_approval("ship it", q, "ship it") is None


def test_phrase_alone_ambiguous_with_two_options():
    assert is_approval("ship it", _q(TWO), "ship it") is None


def test_normalize():
    assert normalize("  Ship   it. ") == "ship it"
    assert normalize("don't") == "dont"


def test_phrase_is_normalized():
    assert is_approval("ship it", _q(ONE), "Ship It!") == ONE[0]


def test_card_only_class_blocks_even_if_flag_true():
    assert is_approval("ship it", _q(ONE, item_class="money"), "ship it") is None
    assert is_approval("ship it", _q(ONE, item_class=None), "ship it") is None


def test_empty_phrase_never_approves():
    assert is_approval("", _q(ONE), "") is None
    assert is_approval("go", _q(ONE), "...") is None


# --- fix round 1: fail closed on class variants and odd input ---

import pytest


@pytest.mark.parametrize(
    "cls", ["Money", " money ", "MONEY", "customer_text", "customer text", "Customer_Text", "customer - text", "customer--text", "  ", 5, ["money"], 0, True]
)
def test_class_variants_fail_closed(cls):
    assert voice_approvable(cls) is False


def test_class_variant_on_question_blocks():
    assert is_approval("ship it", _q(ONE, item_class=" Pricing "), "ship it") is None
    assert is_approval("ship it", _q(ONE, item_class=5), "ship it") is None


def test_code_class_still_approvable_with_spacing():
    assert voice_approvable(" Code ") is True


@pytest.mark.parametrize("said", ["Ship it…", "¡ship it!", "¿ship it?", "«ship it»"])
def test_unicode_punctuation_stripped(said):
    assert is_approval(said, _q(ONE), "ship it") == ONE[0]


def test_hyphenated_phrase_rejected():
    assert is_approval("ship-it", _q(ONE), "ship it") is None
    assert is_approval("ship—it", _q(ONE), "ship it") is None


def test_none_utterance_returns_none():
    assert is_approval(None, _q(ONE), "ship it") is None


def test_duplicate_labels_after_normalize_rejected():
    q = _q([Option(id="a", label="Grid"), Option(id="b", label="grid!")])
    assert is_approval("ship it grid", q, "ship it") is None


def test_nbsp_is_whitespace():
    assert is_approval("ship it", _q(ONE), "ship it") == ONE[0]


def test_zero_width_chars_removed():
    assert is_approval("​ship it​", _q(ONE), "ship it") == ONE[0]
    assert is_approval("﻿ship it", _q(ONE), "ship it") == ONE[0]
    # removing a zero-width char must not join words into a match
    assert is_approval("ship​it", _q(ONE), "ship it") is None


def test_label_normalizing_to_empty():
    q = _q([Option(id="a", label="..."), Option(id="b", label="List")])
    assert is_approval("ship it", q, "ship it") is None
    assert is_approval("ship it ", q, "ship it") is None
    assert is_approval("ship it list", q, "ship it").id == "b"


# --- fix round 2: allowlist ---

from dragonos.voice.gate import VOICE_OK  # noqa: E402


def test_voice_ok_allowlist():
    assert VOICE_OK == frozenset({"code", "pr", "design", "mockup", "docs", "discussion"})


@pytest.mark.parametrize("cls", ["mo​ney", "pri­cing", "money.", "customer—text", "unknown-thing"])
def test_obfuscated_or_unknown_class_is_card_only(cls):
    assert voice_approvable(cls) is False


@pytest.mark.parametrize("cls", ["code", "Code", "design", " PR ", "docs", "mockup", "discussion"])
def test_allowlisted_classes_approvable(cls):
    assert voice_approvable(cls) is True


def test_unknown_class_blocks_question():
    assert is_approval("ship it", _q(ONE, item_class="unknown-thing"), "ship it") is None


THREE = [Option(id="approve", label="Approve"), Option(id="fix", label="Fix"), Option(id="skip", label="Skip")]


@pytest.mark.parametrize(
    "said,want",
    [
        ("ship it approved", "approve"),
        ("Ship it. Approved!", "approve"),
        ("ship it approves", "approve"),
        ("ship it approving", "approve"),
        ("ship it fixed", "fix"),
        ("ship it fixes", "fix"),
        ("ship it skipped", "skip"),
        ("ship it skips", "skip"),
    ],
)
def test_inflected_label_accepted(said, want):
    got = is_approval(said, _q(THREE), "ship it")
    assert got is not None and got.id == want


@pytest.mark.parametrize("said", ["ship it approve it", "approved", "ship it approvedd", "ship it reapproved"])
def test_inflected_label_still_exact(said):
    assert is_approval(said, _q(THREE), "ship it") is None


def test_redraw_variants():
    q = _q([Option(id="r", label="Redraw"), Option(id="k", label="Keep")])
    for said in ("ship it redrawn", "ship it redraws", "ship it redrawing", "ship it redraw"):
        assert is_approval(said, q, "ship it").id == "r"


def test_inflection_card_only_never_approves():
    assert is_approval("ship it approved", _q(THREE, item_class="money"), "ship it") is None


def test_inflection_ambiguity_rejected():
    q = _q([Option(id="a", label="Fix"), Option(id="b", label="Fixed")])
    assert is_approval("ship it fixed", q, "ship it") is None


@pytest.mark.parametrize(
    "label,said",
    [("No", "ship it nod"), ("Go", "ship it god"), ("Ban", "ship it band"),
     ("Approve", "ship it approveed"), ("Skip", "ship it skiped"), ("Fix", "ship it fixd")],
)
def test_no_junk_inflections(label, said):
    q = _q([Option(id="x", label=label), Option(id="y", label="Other")])
    assert is_approval(said, q, "ship it") is None


@pytest.mark.parametrize(
    "label,said",
    [("Hold", "ship it holds"), ("Hold", "ship it holding"),
     ("Agree", "ship it agreeing"), ("Agree", "ship it agreed"), ("Ban", "ship it banned"),
     ("No", "ship it no"), ("Go", "ship it go")],
)
def test_more_inflections(label, said):
    q = _q([Option(id="x", label=label), Option(id="y", label="Other")])
    assert is_approval(said, q, "ship it").id == "x"


# --- numbered options: "ship it 2" == "ship it <second label>" -----------------------

from dragonos.voice.gate import card_only_choice, laptop_answer, nav_command  # noqa: E402

THREE = [Option(id="approve", label="Approve"), Option(id="fix", label="Fix"), Option(id="skip", label="Skip")]


@pytest.mark.parametrize("said, want", [
    ("ship it 1", "approve"), ("ship it 2", "fix"), ("ship it 3", "skip"),
    ("ship it one", "approve"), ("ship it two", "fix"), ("Ship it, three.", "skip"),
    ("ship it number 2", "fix"), ("ship it option 2", "fix"),
])
def test_phrase_plus_number_picks_option(said, want):
    assert is_approval(said, _q(THREE), "ship it").id == want


@pytest.mark.parametrize("said", ["ship it 0", "ship it 4", "ship it 12", "ship it 2 3", "ship it twenty"])
def test_phrase_plus_bad_number_rejected(said):
    assert is_approval(said, _q(THREE), "ship it") is None


@pytest.mark.parametrize("said", ["2", "two", "number 2", "option 2", "1"])
def test_bare_number_never_approves(said):
    assert is_approval(said, _q(THREE), "ship it") is None
    assert is_approval(said, _q(ONE), "ship it") is None
    # nor does it count as a card-only approval attempt
    assert card_only_choice(said, _q(THREE, voice_ok=False), "ship it") is None
    assert nav_command(said, _q(THREE)) is None


def test_number_on_card_only_is_an_attempt_not_an_approval():
    q = _q(THREE, voice_ok=False)
    assert is_approval("ship it 2", q, "ship it") is None
    assert card_only_choice("ship it 2", q, "ship it").id == "fix"


@pytest.mark.parametrize("labels, said", [
    (("2", "B"), "ship it 2"),              # label "2" on chip 1, chip number 2 is B
    (("Option 2", "B"), "ship it option 2"),
    (("Two", "B"), "ship it two"),
    (("A", "1"), "ship it 1"),              # label "1" on chip 2, chip number 1 is A
])
def test_label_and_chip_number_disagree_is_refused(labels, said, caplog):
    q = _q([Option(id="a", label=labels[0]), Option(id="b", label=labels[1])])
    with caplog.at_level("WARNING", logger="dragonos.voice.gate"):
        assert is_approval(said, q, "ship it") is None
    assert any("label" in r.getMessage() and "number" in r.getMessage() for r in caplog.records)


def test_label_number_without_conflict_still_works():
    assert is_approval("ship it 2", _q([Option(id="a", label="2")]), "ship it").id == "a"   # no chip 2
    q = _q([Option(id="a", label="2"), Option(id="b", label="B")])
    assert is_approval("ship it 1", q, "ship it").id == "a"      # chip 1, no label says "1"
    assert is_approval("ship it b", q, "ship it").id == "b"


@pytest.mark.parametrize("said", ["ship it item 2", "ship it item two"])
def test_item_is_a_queue_word_not_a_chip_prefix(said):
    assert is_approval(said, _q(THREE), "ship it") is None
    assert card_only_choice(said, _q(THREE, voice_ok=False), "ship it") is None


def test_laptop_permission_by_number_needs_phrase():
    q = Question(id="lq", source="laptop", title="t", body="b",
                 options=[Option("allow", "Allow"), Option("deny", "Deny")], artifact=Artifact(kind="none"),
                 item_class=None, voice_approvable=True, kind="permission")
    assert laptop_answer("ship it 1", q, "ship it") == ("allow", "")
    assert laptop_answer("ship it 2", q, "ship it") == ("deny", "")
    assert laptop_answer("1", q, "ship it") is None
    assert laptop_answer("one", q, "ship it") is None


# --- voice navigation: the remote's keys, spoken ---------------------------------------

@pytest.mark.parametrize("said, cmd", [
    ("next", ("next", None)), ("next item", ("next", None)), ("Move on.", ("next", None)),
    ("later", ("next", None)),
    ("previous", ("previous", None)), ("previous item", ("previous", None)), ("back one", ("previous", None)),
    ("go back", ("previous", None)), ("previous one", ("previous", None)),
    ("zoom", ("zoom", None)), ("zoom in", ("zoom", None)), ("Zoom out", ("unzoom", None)),
    ("blank", ("blank", None)), ("blank the screen", ("blank", None)), ("clear the screen", ("blank", None)),
    ("item 3", ("goto", 3)), ("go to 3", ("goto", 3)), ("go to item 3", ("goto", 3)), ("go to number 3", ("goto", 3)),
    ("item three", ("goto", 3)), ("show item 12", ("goto", 12)), ("Item 1.", ("goto", 1)),
])
def test_nav_command(said, cmd):
    assert nav_command(said, _q(THREE)) == cmd
    assert nav_command(said, None) == cmd


@pytest.mark.parametrize("said", ["", "3", "item", "item 0", "number 3", "go to the shops", "next please",
                                  "zoom in on the diff", "ship it 2", "item 3 please", "item 1 2"])
def test_nav_command_rejects_other_talk(said):
    assert nav_command(said, _q(THREE)) is None
    assert nav_command(said, None) is None


def test_nav_command_yields_to_an_option_label():
    q = _q([Option(id="next", label="Next"), Option(id="blank", label="Blank")])
    assert nav_command("next", q) is None
    assert nav_command("blank", q) is None
    assert nav_command("previous", q) == ("previous", None)
    assert nav_command(None, q) is None


def test_nav_details_words():
    """Plan 5c B12 (P1): "details" is a nav word in the gate; inside a sentence it is talk; a label wins."""
    from dragonos.voice.gate import DETAILS_PHRASES
    assert DETAILS_PHRASES == frozenset({"details", "show details", "more details", "show me the details",
                                         "show the details"})
    for said in ("details", "Show details.", "more details", "show me the details", "Show the details!"):
        assert nav_command(said, _q(THREE)) == ("details", None), said
        assert nav_command(said, None) == ("details", None), said
    for said in ("details please now", "the details are wrong", "detail"):
        assert nav_command(said, _q(THREE)) is None, said
    assert nav_command("details", _q([Option(id="d", label="Details"), Option(id="b", label="B")])) is None
    assert is_approval("details", _q(THREE), "ship it") is None


# --- Plan 4: store items trust their voice_approvable flag (the class allowlist covers approval/major only) ---


def _store_q(kind: str, cls):
    from dragonos.voice.queue import questions_from_items
    [q] = questions_from_items([{"id": "ORC-1", "title": "T", "kind": kind, "state": "needs-owner", "class": cls,
                                 "updated": "u1", "options": [{"id": "a", "label": "Approve"},
                                                              {"id": "b", "label": "Hold"}]}])
    return q


def test_store_task_without_class_is_voice_approvable():
    from dragonos.voice.gate import approvable, card_only_choice
    q = _store_q("task", None)
    assert approvable(q)
    assert is_approval("ship it 1", q, "ship it").id == "a"
    assert card_only_choice("ship it approve", q, "ship it") is None


def test_store_approval_without_allowlisted_class_is_card_only():
    from dragonos.voice.gate import approvable, card_only_choice
    for cls in (None, "pay"):
        q = _store_q("approval", cls)
        assert not approvable(q)
        assert is_approval("ship it 1", q, "ship it") is None
        assert card_only_choice("ship it approve", q, "ship it").id == "a"


def test_file_item_without_class_still_needs_the_allowlist():
    from dragonos.voice.gate import approvable
    q = Question(id="OPS-1", source="routine", title="T", body="", options=[Option("approve", "Approve")],
                 artifact=Artifact("none"), item_class=None, voice_approvable=True)
    assert q.origin is None
    assert not approvable(q)
    assert is_approval("ship it", q, "ship it") is None


# --- from Dragon tests/test_scroll.py -------------------------------------------------------------------

@pytest.mark.parametrize("said, cmd", [("scroll down", "scroll_down"), ("Scroll.", "scroll_down"),
                                       ("keep scrolling", "scroll_down"), ("scroll up", "scroll_up")])
def test_scroll_phrases(said, cmd):
    assert nav_command(said, _q(THREE)) == (cmd, None)


# --- 4b: spoken layout switch ---------------------------------------------------------------------------

def test_layout_command():
    from dragonos.voice.gate import MODE_PHRASES, layout_command
    assert layout_command("regular mode") == "regular"
    assert layout_command("Quiet view.") == "quiet"
    assert layout_command("quiet mode") == "quiet"
    assert layout_command("regular view") == "regular"
    assert layout_command("regular") is None
    assert layout_command("switch to regular mode please") is None
    assert layout_command(None) is None
    assert MODE_PHRASES == {"regular mode": "regular", "regular view": "regular", "quiet mode": "quiet",
                            "quiet view": "quiet"}


# --- from Dragon tests/test_ux4_near_miss.py (pure cases; Nova's SIGN_OPTIONS swapped for plain options) ---

from dragonos.voice.gate import near_miss  # noqa: E402

SIGN = Question("OPS-8", "routine", "Sign X", "draft",
                [Option("approve", "Approve"), Option("fix", "Fix"), Option("redraw", "Redraw"), Option("skip", "Skip")],
                Artifact("none"), "design", True)
ONE_CHIP = Question("OPS-7", "routine", "t", "b", [Option("approve", "Approve")], Artifact("none"), "code", True)


@pytest.mark.parametrize("said, words", [
    ("shipped it approve", "ship it approve"),
    ("Chip it, fix.", "ship it fix"),
    ("shipit approve", "ship it approve"),
    ("ship at redraw", "ship it redraw"),
    ("skip it approve", "ship it approve"),
    ("ship it to approve", "ship it approve"),
    ("ship it too", "ship it 2"),
    ("ship it to", "ship it 2"),
    ("ship it for", "ship it 4"),
    ("ship it number to", "ship it 2"),
    ("ship it redrew", "ship it redraw"),
    ("ship it now", ""),            # the phrase plus a word that is no chip: generic prompt
])
def test_near_misses_get_a_suggestion(said, words):
    assert near_miss(said, SIGN, "ship it") == words


@pytest.mark.parametrize("said", [
    "ship it approve", "ship it approved", "ship it 2", "ship it two", "approve",   # exact: real parsers
    "skip it", "chip it",                                                           # no chip named
    "the tail is too long", "what changed on this one", "no", "next",
    "ship it but make the tail stop before the nose",                               # a real remark
])
def test_not_near_misses(said):
    assert near_miss(said, SIGN, "ship it") is None


@pytest.mark.parametrize("said", ["shipped it approve", "ship it to", "ship it too", "ship it for", "chip it fix",
                                  "ship it won", "ship it tree", "ship it to approve"])
def test_near_misses_never_approve(said):
    assert is_approval(said, SIGN, "ship it") is None
    lq = Question("lq_1", "laptop", "t", "", [Option("allow", "Allow"), Option("deny", "Deny")], Artifact("none"),
                  None, True, kind="permission")
    assert laptop_answer(said, lq, "ship it") in (None, ("deny", ""))
    assert laptop_answer(said, lq, "ship it") != ("allow", "")


def test_homophone_out_of_range_is_generic():
    assert near_miss("ship it to", ONE_CHIP, "ship it") == ""  # only one chip: "2" is not a chip


# --- from Dragon tests/test_ux8_undo.py and tests/test_ux11_help.py ------------------------------------------

from dragonos.voice.gate import is_help, is_undo  # noqa: E402


@pytest.mark.parametrize("said, hit", [("undo", True), ("Undo that.", True), ("take that back", True),
                                       ("undo the tail change", False), ("wait", False)])
def test_is_undo(said, hit):
    assert is_undo(said) is hit


@pytest.mark.parametrize("said, hit", [("help", True), ("Help!", True), ("what can I say?", True),
                                       ("commands", True), ("help me fix this line", False), ("helpful", False)])
def test_is_help(said, hit):
    assert is_help(said) is hit


# --- from Dragon tests/test_bridge_api.py (gate half; bridge_api.build_question swapped for a plain Question) ---


def test_laptop_answer_only_for_laptop_questions():
    routine = Question(id="r", source="routine", title="t", body="b", options=[Option("allow", "Allow")],
                       artifact=Artifact("none"), item_class="code", voice_approvable=True, kind="permission")
    assert laptop_answer("ship it allow", routine, "ship it") is None
    lap = Question(id="lq_1", source="laptop", title="t", body="b",
                   options=[Option("allow", "Allow"), Option("deny", "Deny")], artifact=Artifact("code", text="ls"),
                   item_class=None, voice_approvable=True, kind="permission")
    assert laptop_answer("ship it allow", lap, "ship it") == ("allow", "")
    assert laptop_answer("ship it allow", lap, "") is None  # empty phrase never approves
    assert laptop_answer("", lap, "ship it") is None
    cont = Question(id="lq_2", source="laptop", title="t", body="b", options=[Option("done", "Done")],
                    artifact=Artifact("none"), item_class=None, voice_approvable=True, kind="continue")
    assert laptop_answer("   ", cont, "ship it") is None
