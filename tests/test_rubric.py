"""v0.12.0 D3 (spec G7): the outcome rubric, pure."""
import pytest

from dragonos import rubric
from dragonos.rubric import (EVIDENCE_MAX, MAX_CRITERIA, TEXT_MAX, grade, open_ids, parse_done_when, summary,
                             table, validate)


def test_constants():
    assert (MAX_CRITERIA, TEXT_MAX, EVIDENCE_MAX) == (6, 200, 300)


def test_parse_two_parts_trailing_semicolon():
    out = parse_done_when("a;  b ;")
    assert out == [{"id": "r1", "text": "a", "met": None, "evidence": ""},
                   {"id": "r2", "text": "b", "met": None, "evidence": ""}]


def test_parse_seven_parts_keeps_six():
    out = parse_done_when("; ".join(f"c{n}" for n in range(1, 8)))
    assert [c["id"] for c in out] == ["r1", "r2", "r3", "r4", "r5", "r6"]
    assert out[-1]["text"] == "c6"


def test_parse_empty_and_long():
    assert parse_done_when("") == [] and parse_done_when(" ; ;") == []
    assert len(parse_done_when("x" * 500)[0]["text"]) == TEXT_MAX


def test_grade_unknown_id_refused():
    with pytest.raises(ValueError, match="unknown criterion"):
        grade(parse_done_when("a; b"), [{"id": "r9", "met": True, "evidence": "abc123"}])


def test_grade_met_true_needs_evidence():
    with pytest.raises(ValueError, match="evidence"):
        grade(parse_done_when("a; b"), [{"id": "r1", "met": True, "evidence": "  "}])


def test_grade_met_false_without_evidence_accepted():
    out = grade(parse_done_when("a; b"), [{"id": "r2", "met": False, "evidence": ""}])
    assert out[1] == {"id": "r2", "text": "b", "met": False, "evidence": ""}
    assert out[0]["met"] is None   # not named: keeps its grade


def test_grade_trims_evidence_and_refuses_odd_shapes():
    out = grade(parse_done_when("a"), [{"id": "r1", "met": True, "evidence": " " + "e" * 400}])
    assert out[0]["evidence"] == "e" * EVIDENCE_MAX
    with pytest.raises(ValueError):
        grade(parse_done_when("a"), [{"id": "r1", "met": "yes", "evidence": "x"}])
    with pytest.raises(ValueError):
        grade(parse_done_when("a"), [])
    with pytest.raises(ValueError, match="no rubric"):
        grade([], [{"id": "r1", "met": False}])


def test_validate_refuses_bad_shapes():
    assert validate(None) == []
    for bad in ("x", [1], [{"id": "q1", "text": "a", "met": None, "evidence": ""}],
                [{"id": "r1", "text": "", "met": None, "evidence": ""}],
                [{"id": "r1", "text": "a", "met": True, "evidence": ""}],
                [{"id": "r1", "text": "a", "met": None, "evidence": ""}] * 2,
                parse_done_when("a") * 7):
        with pytest.raises(ValueError):
            validate(bad)


def test_summary_counts_and_open_ids():
    graded = grade(parse_done_when("a; b; c"), [{"id": "r1", "met": True, "evidence": "abc123"},
                                                 {"id": "r3", "met": False, "evidence": ""}])
    s = summary(graded)
    assert s["met"] == 1 and s["total"] == 3 and [c["id"] for c in s["lines"]] == ["r1", "r2", "r3"]
    assert open_ids(graded) == ["r2", "r3"]
    assert summary(None) is None and summary([]) is None and summary("junk") is None
    assert table(graded) == "rubric: r1 ✓ abc123; r2 · b; r3 ✗ c"
    assert table(None) == ""


def test_of_item_reads_extra():
    class It:
        extra = {"rubric": parse_done_when("a")}
    assert rubric.of_item(It()) == parse_done_when("a")
    It.extra = {"rubric": "junk"}
    assert rubric.of_item(It()) == []
