"""Plan 5c Task 1: the card model (``dragonos/cards.py``)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dragonos.adapters.decision_queue import parse
from dragonos.cards import (ELLIPSIS, LABEL_MAX, QUESTION_MAX, WHY_MAX, Card, CardOption, age_text,
                            card_for, card_to_json, check_labels, stored_card_problem, trim)
from dragonos.store.items import Item, Option

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)
HERE = Path(__file__).parent
ADAPTER_FIXTURES = HERE.parent / "adapters" / "fixtures"


def face(card: Card) -> str:
    parts = [card.question, card.why]
    for o in card.options:
        parts += [o.label, o.description]
    return "\n".join(parts)


def queue(path: Path) -> dict:
    items = parse(path.read_text(encoding="utf-8"), source_path=str(path))
    return {i.extra["queue_id"]: i for i in items}


def stamp(delta: timedelta) -> str:
    return (NOW - delta).isoformat().replace("+00:00", "Z")


def laptop(kind="permission", body="git status", **extra) -> Item:
    if kind in ("permission", "relay"):
        options = [Option("allow", "Allow"), Option("deny", "Deny")]
    else:
        options = [Option("a", "Option A"), Option("b", "Option B"), Option("_text", "Reply")]
    ex = {"laptop_kind": kind, "expires": "2026-10-30T13:00:00Z", "tool_name": "Bash",
          "cwd": "C:/Users/me/My Projects/work/Ops/garden-ops", "voice_allowable": False,
          "session": {"session_id": "s1", "label": "garden-ops", "host": "sample-laptop"}}
    ex.update(extra)
    return Item(id="q-1", kind="ask", state="needs-owner", title="garden-ops: allow Bash?", body=body,
                source="laptop", options=options, created=stamp(timedelta(minutes=5)),
                updated=stamp(timedelta(minutes=5)), extra=ex)


def generic(**kw) -> Item:
    base = dict(id="GH-1", kind="ask", state="needs-owner", title="Merge the docs PR",
                body="The docs PR is green.\nSecond line.", project="dragonos", source="github",
                options=[Option("yes", "Merge", True), Option("no", "Leave it")],
                created=stamp(timedelta(hours=3)), updated=stamp(timedelta(hours=3)))
    base.update(kw)
    return Item(**base)


# -- decision queue ----------------------------------------------------------------------------

def test_ops1_fixture():
    ops1 = queue(ADAPTER_FIXTURES / "garden-ops-decision-queue.md")["OPS-1"]
    assert ops1.state == "needs-owner"
    c = card_for(ops1, project_name="garden-ops", now=NOW)
    assert len(c.question) <= 90 and c.question.endswith("…") and c.rough
    assert c.why == "by 2026-09-17 · if silent: hold"
    assert [(o.id, o.label, o.recommended) for o in c.options] == [
        ("yes", "Approve", True), ("no", "Reject", False), ("hold", "Hold", False)]
    assert c.options[0].description.startswith("amend `rota/watering.md`")
    assert len(c.options[0].description) <= 100
    assert "nonce" not in face(c).lower() and "4KPZ" not in face(c)
    assert "nonce: 4KPZ" in c.details and c.meta["source_label"] == "decision queue" and c.by == "parser"
    assert c.meta["project"] == "garden-ops" and c.face_details is False


def test_lib004_fixture():
    lib4 = queue(ADAPTER_FIXTURES / "library-decision-queue.md")["LIB-004"]
    c = card_for(lib4, project_name=None, now=NOW)
    assert c.question == "Poster contest submit"
    assert c.why == "if silent: hold"
    assert c.rough                      # no proposed
    assert c.options[0].id == "yes" and c.options[0].label == "Approve"
    assert c.options[0].description == ""
    assert c.meta["class"] == "listing" and c.meta["kind"] == "approval"


def test_lib002_resolved():
    lib2 = queue(ADAPTER_FIXTURES / "library-decision-queue.md")["LIB-002"]
    assert lib2.state == "done"
    c = card_for(lib2, project_name="Town library", now=NOW)
    assert c.question == "Shelf label colour"
    assert c.why.startswith("resolved") and "green" in c.why and len(c.why) <= WHY_MAX
    assert c.options == () and not c.rough


def test_resolved_with_bold_status_and_inline_proposed():
    by = queue(ADAPTER_FIXTURES / "garden-ops-decision-queue.md")
    port1 = card_for(by["PLOT-1"], project_name=None, now=NOW)
    assert port1.question.startswith("Confirm whether the spare seedling beds")
    assert "RESOLVED" not in port1.question and port1.why.startswith("resolved")
    port2 = card_for(by["PLOT-2"], project_name=None, now=NOW)
    assert port2.question.startswith("Noticeboard tidy-up") and "**" not in port2.why
    assert not port1.rough and not port2.rough


def test_noisy_line_face_is_clean():
    bik1 = queue(HERE / "fixtures" / "noisy-decision-queue.md")["BIK-001"]
    c = card_for(bik1, project_name="Bike co-op", now=NOW)
    assert c.question == "Publish the spring ride map on the board"
    assert c.why == "by 2026-11-02 · if silent: hold"
    assert c.options[0].description == "print the map, then plan a test ride"
    for noise in ("nonce", "msgid", "re-posted", "2026-10-30T02"):
        assert noise not in face(c), noise
        assert noise in c.details, noise
    assert not c.rough


def test_decision_queue_title_with_rough_marker():
    line = "AB-1 · Ship it (re-posted twice) · proposed: ship · by: 2026-11-01"
    (item,) = parse(f"## Open\n\n{line}\n", source_path="x/decision-queue.md")
    assert card_for(item, project_name=None, now=NOW).rough


# -- laptop ------------------------------------------------------------------------------------

def test_laptop_permission_face_verbatim_8000():
    body = "echo " + "x" * 7995
    assert len(body) == 8000
    c = card_for(laptop(body=body), project_name="ignored", now=NOW)
    assert c.question == "Allow Bash in garden-ops?" and c.face_details and c.details == body and not c.rough
    assert c.why.startswith("garden-ops")
    assert c.why == "garden-ops · sample-laptop"
    assert c.meta["project"] == "garden-ops" and c.meta["source_label"] == "Claude Code on the laptop"
    assert [o.id for o in c.options] == ["allow", "deny"]


def test_laptop_permission_without_host_or_label():
    it = laptop(session={"session_id": "s1"}, cwd="/home/b/work/dragonos")
    c = card_for(it, project_name=None, now=NOW)
    assert c.question == "Allow Bash in dragonos?" and c.why == "dragonos"
    it = laptop(session=None, cwd=None, tool_name=None)
    c = card_for(it, project_name=None, now=NOW)
    assert c.question and len(c.question) <= QUESTION_MAX and c.why == ""


def test_laptop_permission_recommended_only_if_hook_said():
    c = card_for(laptop(), project_name=None, now=NOW)
    assert not any(o.recommended for o in c.options)
    it = laptop()
    it.options = [Option("allow", "Allow", True), Option("deny", "Deny")]
    c = card_for(it, project_name=None, now=NOW)
    assert [(o.id, o.recommended) for o in c.options] == [("allow", True), ("deny", False)]


def test_laptop_ask_trimmed_is_rough():
    long_q = "Which of the two migration paths should I take for the store, given the lock " \
             "changes we discussed earlier today?"
    c = card_for(laptop(kind="ask", body=long_q), project_name=None, now=NOW)
    assert len(c.question) <= QUESTION_MAX and c.question.endswith(ELLIPSIS) and c.rough
    assert c.details == long_q and c.why == "garden-ops" and not c.face_details
    assert [(o.id, o.label) for o in c.options] == [("a", "Option A"), ("b", "Option B"), ("_text", "Reply")]
    short = card_for(laptop(kind="continue", body="Claude is done. What next?"), project_name=None, now=NOW)
    assert short.question == "Claude is done. What next?" and not short.rough


# -- other sources -----------------------------------------------------------------------------

def test_adapter_item_uses_tv_label():
    it = Item(id="REV-1", kind="approval", state="needs-owner", title="Review icon 3", body="Look at it.",
              project="pack", source="nova", klass="design",
              options=[Option("ok", "Looks right", True), Option("redo", "Redraw")],
              extra={"tv_label": "NOVA"})
    c = card_for(it, project_name="Writing pack", now=NOW)
    assert c.meta["source_label"] == "Nova" and c.meta["series"] is True
    assert c.question == "Review icon 3" and c.meta["project"] == "Writing pack"
    src = (Path(__file__).parents[2] / "dragonos" / "cards.py").read_text(encoding="utf-8")
    assert "nova" not in src.lower()


def test_adapter_item_bad_tv_label_falls_back():
    it = generic(source="someplugin", extra={"tv_label": "lower case"})
    c = card_for(it, project_name=None, now=NOW)
    assert c.meta["source_label"] == "someplugin" and c.meta["series"] is False


def test_tv_draft():
    it = Item(id="TV-1", kind="task", state="needs-owner", title="New task for dragonos",
              body="Fix the lock", project="dragonos", source="tv",
              options=[Option("start", "Start", True), Option("cancel", "Cancel")], extra={"draft": True})
    c = card_for(it, project_name="DragonOS", now=NOW)
    assert c.question == "Start this task?" and c.why == "New task for dragonos"
    assert [(o.id, o.label, o.recommended) for o in c.options] == [
        ("start", "Start", True), ("cancel", "Cancel", False)]
    assert not c.rough and c.details == "Fix the lock" and c.meta["source_label"] == "TV"


def test_orchestrator_item():
    it = generic(id="ORC-3", source="orchestrator",
                 body="Raw intro line\n\n[orchestrator 2026-10-29] the owner asked for this on the call\n"
                      "more detail")
    c = card_for(it, project_name=None, now=NOW)
    assert c.why == "the owner asked for this on the call"
    assert c.meta["source_label"] == "orchestrator" and not c.rough
    plain = card_for(generic(id="ORC-4", source="orchestrator", body="\nFirst line\nsecond"),
                     project_name=None, now=NOW)
    assert plain.why == "First line"
    long = card_for(generic(id="ORC-5", source="orchestrator", title="t " * 60), project_name=None, now=NOW)
    assert long.rough


def test_done_check():
    it = Item(id="ORC-9", kind="done-check", state="needs-owner", title="Done? Merge the docs PR",
              body="looks merged", source="orchestrator",
              options=[Option("yes", "Yes, it is done", True), Option("no", "Not yet")],
              extra={"target": "GH-1"})
    c = card_for(it, project_name=None, now=NOW)
    assert c.question == "Done? Merge the docs PR"
    assert c.why == "the orchestrator thinks this is finished"
    assert [o.label for o in c.options] == ["Yes, it is done", "Not yet"] and not c.rough


def test_generic_fallback_card():
    title = "word " * 60
    body = "[re-import 2026-10-28] old line\n[orchestrator 2026-10-29] a note\n\nThe real first line\nmore"
    c = card_for(generic(title=title, body=body), project_name=None, now=NOW)
    assert len(c.question) <= QUESTION_MAX and c.question.endswith(ELLIPSIS)
    assert c.why == "The real first line" and c.details == body and c.rough
    assert c.meta["source_label"] == "github" and c.meta["project"] == "dragonos"
    ok = card_for(generic(), project_name="DragonOS", now=NOW)
    assert ok.question == "Merge the docs PR" and ok.why == "The docs PR is green." and not ok.rough
    assert ok.meta["project"] == "DragonOS"


def test_generic_long_single_word_label_trimmed_hard():
    it = generic(options=[Option("a", "x" * 200, True), Option("b", "Other")])
    c = card_for(it, project_name=None, now=NOW)
    assert len(c.options[0].label) == LABEL_MAX and c.options[0].label.endswith(ELLIPSIS)


def test_more_than_four_options_is_rough():
    opts = [Option(str(i), f"Choice {chr(65 + i)}") for i in range(5)]
    c = card_for(generic(options=opts), project_name=None, now=NOW)
    assert c.rough and [o.id for o in c.options] == ["0", "1", "2", "3", "4"]


def test_options_recommended_first_stable():
    opts = [Option("a", "A"), Option("b", "B"), Option("c", "C", True)]
    c = card_for(generic(options=opts), project_name=None, now=NOW)
    assert [o.id for o in c.options] == ["c", "a", "b"]


# -- stored cards ------------------------------------------------------------------------------

def _lib4() -> Item:
    return queue(ADAPTER_FIXTURES / "library-decision-queue.md")["LIB-004"]


def _stored(options, **kw) -> dict:
    card = {"question": "Paint the shelf once the glue dries?",
            "why": "The glue needs another day", "options": options,
            "by": "orchestrator", "at": "2026-10-30T10:00:00Z"}
    card.update(kw)
    return card


def test_stored_card_wins():
    it = _lib4()
    it.extra["card"] = _stored([{"id": "hold", "label": "Wait"},
                                {"id": "yes", "label": "Submit", "description": "with the blue paint"},
                                {"id": "no", "label": "Reject"}])
    assert stored_card_problem(it) is None
    c = card_for(it, project_name=None, now=NOW)
    assert c.question == "Paint the shelf once the glue dries?"
    assert c.why == "The glue needs another day"
    # R26: yes/no/hold keep the parser's labels (what an answer means); the description still applies
    assert [(o.id, o.label, o.description, o.recommended) for o in c.options] == [
        ("yes", "Approve", "with the blue paint", True), ("no", "Reject", "", False), ("hold", "Hold", "", False)]
    assert c.by == "orchestrator" and not c.rough
    assert "LIB-004" in c.details


def test_stored_card_bad_ids_ignored():
    it = _lib4()
    it.extra["card"] = _stored([{"id": "yes", "label": "Submit"}, {"id": "no", "label": "Reject"}])
    assert "ids" in stored_card_problem(it)
    c = card_for(it, project_name=None, now=NOW)
    assert c.by == "parser" and c.rough and c.question == "Poster contest submit"


@pytest.mark.parametrize("labels", [("Two weeks", "Reject", "Hold"), ("Later", "Reject", "Hold"),
                                    ("Approve", "approve", "Hold")])
def test_stored_card_bad_labels_ignored(labels):
    it = _lib4()
    it.extra["card"] = _stored([{"id": i, "label": l} for i, l in zip(("yes", "no", "hold"), labels)])
    reason = stored_card_problem(it)
    assert reason
    c = card_for(it, project_name=None, now=NOW)
    assert c.by == "parser" and c.rough
    assert [o.label for o in c.options] == ["Approve", "Reject", "Hold"]


def test_stored_card_other_problems():
    it = _lib4()
    good = [{"id": "yes", "label": "Submit"}, {"id": "no", "label": "Reject"}, {"id": "hold", "label": "Wait"}]
    for bad in (_stored(good, question=""), _stored(good, question="q" * 91), _stored(good, why="w" * 141),
                _stored([{**good[0], "description": "d" * 101}, *good[1:]]), "not a dict",
                _stored(good, by="someone"), _stored([*good, {"id": "yes", "label": "Again"}]),
                # owner YAML edits can write non-scalar values; card_for must still return a card
                _stored([{"id": ["yes"], "label": "Submit"}, *good[1:]]),
                _stored([{"id": {}, "label": "Submit"}, *good[1:]]),
                _stored([{"id": None, "label": "Submit"}, *good[1:]]),
                _stored(good, question=["Submit?"]), _stored(good, question={"q": 1}),
                _stored(good, why=["w"]), _stored(good, by=["owner"]),
                _stored([{"id": "yes", "label": ["Submit"]}, *good[1:]]),
                _stored([{"id": "yes", "label": {}}, *good[1:]]),
                _stored([{**good[0], "description": ["d"]}, *good[1:]]),
                _stored([{**good[0], "description": {"d": 1}}, *good[1:]]),
                _stored(good[:2] + ["hold"]), _stored({"yes": "Submit"})):
        it.extra["card"] = bad
        assert stored_card_problem(it), bad
        assert card_for(it, project_name=None, now=NOW).by == "parser"
    del it.extra["card"]
    assert stored_card_problem(it) is None


def test_stored_card_by_owner():
    it = _lib4()
    it.extra["card"] = _stored([{"id": "yes", "label": "Submit"}, {"id": "no", "label": "Reject"},
                                {"id": "hold", "label": "Wait"}], by="owner")
    assert card_for(it, project_name=None, now=NOW).by == "owner"


def test_stored_card_ignored_on_laptop():
    it = laptop()
    it.extra["card"] = {"question": "Run it?", "why": "", "by": "owner",
                        "options": [{"id": "allow", "label": "Go"}, {"id": "deny", "label": "Stop"}]}
    c = card_for(it, project_name=None, now=NOW)
    assert c.question == "Allow Bash in garden-ops?" and c.by == "parser"
    assert [o.label for o in c.options] == ["Allow", "Deny"] and not c.rough
    assert stored_card_problem(it)


# -- helpers -----------------------------------------------------------------------------------

def test_check_labels():
    assert check_labels(["Approve", "Reject", "Hold"]) is None
    assert check_labels([""]) and check_labels(["x" * 25]) and check_labels(["Wait 3 days"])
    assert check_labels(["Second try"]) and check_labels(["Say no"]) and check_labels(["Go", "go"])
    assert check_labels(["Nothing"]) is None      # "no" only as a whole word


def test_trim_word_boundary():
    text, cut = trim("alpha  beta\n gamma delta", 15)
    assert (text, cut) == ("alpha beta…", True)
    assert trim("  short   one ", 90) == ("short one", False)
    exact = "a" * 89 + " b"
    assert len(trim(exact, 90)[0]) <= 90


def test_trim_hard_cut_no_space():
    text, cut = trim("x" * 300, 90)
    assert len(text) == 90 and text.endswith("…") and cut
    text, cut = trim("see /" + "p" * 300, 90)       # a lone early space is not a word boundary worth keeping
    assert len(text) == 90 and text.endswith("…") and cut


def test_age_text():
    assert age_text(stamp(timedelta(seconds=30)), NOW) == "now"
    assert age_text(stamp(timedelta(minutes=12)), NOW) == "12 m"
    assert age_text(stamp(timedelta(hours=3)), NOW) == "3 h"
    assert age_text(stamp(timedelta(hours=50)), NOW) == "2 d"
    assert age_text("", NOW) == "" and age_text("garbage", NOW) == ""
    assert age_text("2026-10-30T11:00:00", NOW) == "1 h"        # naive means UTC
    assert age_text(stamp(timedelta(minutes=-5)), NOW) == "now"  # a clock a little ahead


def test_meta_age_from_updated_or_created():
    it = generic(created=stamp(timedelta(hours=50)), updated=stamp(timedelta(minutes=12)))
    assert card_for(it, project_name=None, now=NOW).meta["age"] == "12 m"
    it.state = "open"
    assert card_for(it, project_name=None, now=NOW).meta["age"] == "2 d"


def test_meta_pending_and_unfinished():
    it = generic(extra={"pending": "merge requested, waiting on GitHub", "unfinished": "follow-up failed: boom"})
    meta = card_for(it, project_name=None, now=NOW).meta
    assert meta["pending"] == "merge requested, waiting on GitHub"
    assert meta["unfinished"] == "follow-up failed: boom"
    for extra in ({}, {"pending": "", "unfinished": ""}, {"pending": ["x"], "unfinished": 3},
                  {"pending": None}):
        meta = card_for(generic(extra=extra), project_name=None, now=NOW).meta
        assert "pending" not in meta and "unfinished" not in meta
    assert "pending" not in card_for(generic(extra=None), project_name=None, now=NOW).meta


def test_meta_tolerates_missing_fields():
    it = Item(id="X-1", kind="ask", state="needs-owner", title="t", project=None, updated="", source="weird",
              options=[])
    c = card_for(it, project_name=None, now=NOW)
    assert c.meta["project"] == "" and c.meta["age"] == "" and c.meta["source_label"] == "weird"
    assert c.options == () and c.question == "t"
    it2 = Item(id="X-2", kind="ask", state="needs-owner", title="t", updated="garbage", source=None)
    c2 = card_for(it2, project_name=None, now=NOW)
    assert c2.meta["age"] == "" and c2.meta["source_label"] == "" and "class" not in c2.meta
    it3 = Item(id="X-3", kind="ask", state="needs-owner", title="t", source="decision-queue",
               body="", extra={})
    assert card_for(it3, project_name=None, now=NOW).question == "t"


def test_card_to_json_shape():
    it = _lib4()
    it.extra["card"] = _stored([{"id": "yes", "label": "Submit", "description": "after the upload"},
                                {"id": "no", "label": "Reject"}, {"id": "hold", "label": "Wait"}])
    it.updated = stamp(timedelta(hours=3))
    it.created = stamp(timedelta(hours=50))
    out = card_to_json(card_for(it, project_name="LIB", now=NOW))
    assert set(out) == {"question", "why", "options", "meta", "details", "face_details", "rough", "by",
                        "card_only", "rubric", "images"}   # v0.12.0 D3: 9 -> 10 keys; v0.16.0: 11 (images)
    assert out["rubric"] is None                            # no rubric on the item
    assert out["images"] == []                              # v0.16.0: no images on the item
    assert out["card_only"] is True                          # Hearth S1: an approval with no voice class
    assert out["options"][0] == {"id": "yes", "label": "Approve", "description": "after the upload",
                                 "recommended": True}          # R26: the fixed label of yes
    assert out["options"][1] == {"id": "no", "label": "Reject", "recommended": False}
    assert set(out["meta"]) == {"project", "kind", "source_label", "age", "major", "updated", "created",
                                "series", "class"}
    assert out["meta"]["updated"] == it.updated and out["meta"]["created"] == it.created
    assert out["meta"]["age"] == "3 h" and out["meta"]["major"] is False
    assert isinstance(CardOption("a", "b"), CardOption)


def test_card_rubric_block():
    """v0.12.0 D3: the card's one contract addition, a rubric summary (None without a rubric)."""
    it = _lib4()
    it.extra["rubric"] = [{"id": "r1", "text": "listing live", "met": True, "evidence": "abc123"},
                          {"id": "r2", "text": "owner told", "met": None, "evidence": ""}]
    card = card_for(it, project_name="LIB", now=NOW)
    out = card_to_json(card)
    assert out["rubric"] == {"met": 1, "total": 2, "lines": it.extra["rubric"]}
    from dragonos.voice.queue import card_meta
    assert card_meta(out)["rubric"] == "1 of 2"               # the TV reads the count only
    out["rubric"]["lines"][0]["met"] = False
    assert it.extra["rubric"][0]["met"] is True              # a copy, never the item's own list
    assert "rubric" not in card_meta(card_to_json(card_for(_lib4(), project_name="LIB", now=NOW)))
    it.extra["rubric"] = "junk"
    assert card_to_json(card_for(it, project_name="LIB", now=NOW))["rubric"] is None


def test_card_only_flag_follows_the_predicate():
    """Hearth S1: card_for sets Card.card_only from cards.card_only (the one predicate; the client never
    canonicalises a class itself) and card_to_json emits it."""
    def flag(item):
        card = card_for(item, project_name=None, now=NOW)
        assert card_to_json(card)["card_only"] is card.card_only
        return card.card_only

    assert flag(generic(kind="approval", klass="pr")) is False
    assert flag(generic(kind="approval", klass="money")) is True
    assert flag(generic(kind="approval", klass=" PR ")) is False     # canonicalised to "pr"
    assert flag(generic(kind="approval", klass="P-R")) is True       # canonical "p-r" is not on VOICE_OK
    assert flag(laptop()) is False
    assert flag(generic(kind="task")) is False                       # ungated
    assert Card.__dataclass_fields__["card_only"].default is False


# -- final-review fix wave ---------------------------------------------------------------------

@pytest.mark.parametrize("notes", [5, "a note", {"a": 1}, None])
def test_queue_odd_notes_never_raise(notes):
    """An owner-edited extra.notes that is not a list (5, a string, a mapping) never breaks the card,
    on an open or on a resolved decision-queue item."""
    it = _lib4()
    it.extra["notes"] = notes
    c = card_for(it, project_name=None, now=NOW)
    assert c.question and "notes:" not in c.details
    it.state = "done"
    assert card_for(it, project_name=None, now=NOW).why.startswith("resolved")


def test_laptop_kind_list_never_raises():
    it = laptop(laptop_kind=["permission"])
    c = card_for(it, project_name=None, now=NOW)
    assert c.question and c.face_details is False          # not a permission face


def test_stored_card_cannot_relabel_fixed_ids():
    """R26: an owner file edit cannot relabel yes/no/hold; question, why and descriptions still apply."""
    it = _lib4()
    it.extra["card"] = _stored([{"id": "yes", "label": "Ship", "description": "with the green paint"},
                                {"id": "no", "label": "Drop it"}, {"id": "hold", "label": "Wait"}],
                               by="owner")
    c = card_for(it, project_name=None, now=NOW)
    assert c.by == "owner" and not c.rough
    assert c.question == "Paint the shelf once the glue dries?"
    assert [(o.id, o.label, o.description) for o in c.options] == [
        ("yes", "Approve", "with the green paint"), ("no", "Reject", ""), ("hold", "Hold", "")]


def test_stored_card_adapter_ids_keep_their_labels():
    """Other ids (adapter options) keep today's rules: the stored label wins."""
    it = generic(options=[Option("a", "Option A", True), Option("b", "Option B")])
    it.extra = {"card": {"question": "Pick one?", "why": "", "by": "orchestrator",
                         "options": [{"id": "a", "label": "Red"}, {"id": "b", "label": "Blue"}]}}
    c = card_for(it, project_name=None, now=NOW)
    assert [o.label for o in c.options] == ["Red", "Blue"] and c.by == "orchestrator"


def test_stored_card_fixed_label_collision_is_ignored():
    """An adapter option relabelled to a fixed id's parser label would make two chips say the same word:
    the stored card is ignored (rough parser card)."""
    it = generic(options=[Option("yes", "Merge", True), Option("x", "Leave it")])
    it.extra = {"card": {"question": "Merge the docs?", "why": "", "by": "orchestrator",
                         "options": [{"id": "yes", "label": "Ship"}, {"id": "x", "label": "Merge"}]}}
    c = card_for(it, project_name=None, now=NOW)
    assert c.by == "parser" and c.rough and [o.label for o in c.options] == ["Merge", "Leave it"]


# -- Plan 5a Task 6: the card-only predicate and the confirm payload ----------------------------------

CARD_ONLY_CASES = [
    # (kind, class, major, card_only)
    ("approval", None, False, True),
    ("approval", "money", False, True),
    ("task", "pr", False, False),
    ("task", None, False, False),
    ("task", None, True, True),
    ("ask", "Money", False, True),
    ("ask", "p-r", False, True),
    ("ask", " PR ", False, False),
    ("approval", "Code", False, False),
    ("ask", "mo​ney", False, True),
    ("ask", "unknown-thing", False, True),
]


def _gated_item(kind, klass, major, **kw) -> Item:
    return generic(kind=kind, klass=klass, major=major, **kw)


@pytest.mark.parametrize("kind,klass,major,expected", CARD_ONLY_CASES)
def test_card_only_predicate(kind, klass, major, expected):
    from dragonos.cards import card_only, card_only_fields
    assert card_only_fields(kind, klass, major) is expected
    assert card_only(_gated_item(kind, klass, major)) is expected


def test_card_only_never_for_laptop_or_draft_items():
    from dragonos.cards import card_only
    assert card_only(laptop()) is False
    lap = laptop()
    lap.kind, lap.klass = "approval", "money"
    assert card_only(lap) is False
    draft = generic(source="tv", kind="approval", extra={"draft": True})
    assert card_only(draft) is False
    not_draft = generic(source="tv", kind="approval", extra={"draft": "yes"})   # only `is True` counts
    assert card_only(not_draft) is True
    odd_class = generic(kind="ask", klass=5)   # a non-string class reads as no class
    assert card_only(odd_class) is False


@pytest.mark.parametrize("kind,klass,major,expected", CARD_ONLY_CASES)
def test_voice_and_cards_share_one_predicate(kind, klass, major, expected):
    from dragonos import cards
    from dragonos.voice import gate
    assert gate.VOICE_OK is cards.VOICE_OK
    gated = kind == "approval" or major or klass is not None
    assert (gate.voice_approvable(klass) if gated else True) == (not cards.card_only_fields(kind, klass, major))


def test_queue_question_voice_flag_follows_card_only(tmp_path):
    from dragonos.cards import card_only
    from dragonos.store.store import Store
    from dragonos.voice.queue import questions_from_items
    store = Store(tmp_path / "store")
    try:
        for n, (kind, klass, major, _) in enumerate(CARD_ONLY_CASES):
            it = _gated_item(kind, klass, major, id=f"C-{n}")
            store.save(it)
        items = {i.id: i for i in store.list_items()}
        from dragonos.desk.answers import item_json
        qs = questions_from_items([item_json(i) for i in items.values()])
        assert qs and all(q.voice_approvable is (not card_only(items[q.id])) for q in qs)
    finally:
        store.close()


def test_payload_text_pure_and_uses_proposed():
    from dragonos.cards import payload_digest, payload_text
    it = generic(kind="approval", klass="money", source="decision-queue",
                 options=[Option("yes", "Yes", True), Option("no", "No")],
                 extra={"proposed": "refund  $40\n to order 1182"})
    assert payload_text(it, "yes") == "Yes: refund $40 to order 1182"
    assert payload_text(it, "yes") == payload_text(it, "yes")
    assert payload_text(it, "no") == "No: refund $40 to order 1182"
    assert payload_text(it, "zz") == "zz: refund $40 to order 1182"      # unknown option: its id
    d = payload_digest(payload_text(it, "yes"))
    assert len(d) == 64 and d == payload_digest("Yes: refund $40 to order 1182")
    assert d != payload_digest(payload_text(it, "no"))


def test_payload_text_falls_back_to_first_paragraph_then_title():
    from dragonos.cards import payload_text
    body = "[re-import 2026-10-30] moved\n\nSend the   invoice\nto Acme today.\n\nSecond paragraph."
    it = generic(kind="approval", body=body, extra={"proposed": "   "})
    assert payload_text(it, "yes") == "Merge: Send the invoice to Acme today."
    empty = generic(kind="approval", body="\n[orchestrator 2026-10-30] x\n", title="Pay the bill")
    assert payload_text(empty, "no") == "Leave it: Pay the bill"


def test_payload_text_is_cut_to_400():
    from dragonos.cards import ELLIPSIS, payload_text
    it = generic(kind="approval", extra={"proposed": "word " * 200})
    text = payload_text(it, "yes")
    assert len(text) <= 400 and text.endswith(ELLIPSIS) and text.startswith("Merge: word word")


def test_payload_text_disambiguates_equal_labels():
    """v0.10.1 item 13: two options with the same (collapsed) label get their ids, so the confirm panel
    and its digest tell them apart; a unique label reads as before."""
    from dragonos.cards import payload_text
    it = generic(kind="approval", options=[Option("a", "Merge", True), Option("b", " Merge ")],
                 extra={"proposed": "merge the docs PR"})
    a, b = payload_text(it, "a"), payload_text(it, "b")
    assert a.startswith("Merge (a): ") and b.startswith("Merge (b): ") and a != b
    assert a == "Merge (a): merge the docs PR"
    unique = generic(kind="approval", extra={"proposed": "merge the docs PR"})
    assert payload_text(unique, "yes") == "Merge: merge the docs PR"
    assert payload_text(unique, "no") == "Leave it: merge the docs PR"


def test_confirm_text_changes_with_question_why_label_payload():
    """v0.10.1 item 10: the confirm digest covers the card's question and why and the payload; the card's
    meta (age, updated time) is left out, so the clock alone never changes it."""
    from dragonos.cards import confirm_text, payload_text

    def item(question="Pick one?", why="Because.", label="Option A", proposed="do the thing", updated=None):
        it = generic(kind="approval", options=[Option("a", label, True), Option("b", "Option B")],
                     extra={"proposed": proposed,
                            "card": {"question": question, "why": why, "by": "orchestrator",
                                     "options": [{"id": "a", "label": "Red"}, {"id": "b", "label": "Blue"}]}})
        if updated is not None:
            it.updated = updated
        return it

    base = confirm_text(item(), "a", now=NOW)
    assert base == "\n".join(["Pick one?", "Because.", payload_text(item(), "a")])
    for changed in (item(question="Pick two?"), item(why="Other reason."), item(label="Option Z"),
                    item(proposed="do another thing")):
        assert confirm_text(changed, "a", now=NOW) != base
    assert confirm_text(item(updated=stamp(timedelta(days=9))), "a", now=NOW) == base
    assert confirm_text(item(), "a", now=NOW + timedelta(days=30)) == base
    assert confirm_text(item(), "b", now=NOW) != base
