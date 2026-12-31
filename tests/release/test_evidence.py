"""The evidence file: its sections, a missing one, a stale review, control characters, clipping."""
from dragonos.release import evidence as ev
from tests.release.helpers import REVIEWED, evidence


def test_sections_and_front_matter():
    got = ev.parse(evidence(), tag="v0.18.0", from_tag="v0.17.0")
    assert got.missing == [] and got.problems == []
    assert got.sections["environment"] == "Box test VM, store copy from Monday."
    assert got.sections["read"] == "The full diff from v0.17.0." and got.sections["hold_back"] == "nothing"
    assert not ev.holds_back(got)
    assert got.front["reviewed_sha"] == REVIEWED


def test_missing_file_section_and_review():
    assert ev.parse(None).missing == ["file"]
    text = evidence().replace("## Results\nAll green.\n", "").replace("### Would hold back\nnothing\n", "")
    got = ev.parse(text, tag="v0.18.0", from_tag="v0.17.0")
    assert got.missing == ["Results", "Review: Would hold back"]
    assert got.sections["results"] == ev.MISSING
    assert ev.holds_back(got)   # a missing hold-back is never read as nothing


def test_front_matter_problems():
    text = evidence().replace("release: v0.18.0", "release: v0.19.0").replace("verdict: publish", "verdict: maybe")
    got = ev.parse(text, tag="v0.18.0", from_tag="v0.17.0")
    assert "release: says v0.19.0, the card is v0.18.0" in got.problems
    assert "verdict: is not publish or hold" in got.problems


def test_stale_review():
    assert ev.fresh({"ancestor": True, "changed": ["docs/releases/v0.18.0.md"]}, "docs/releases/") == (True, 0)
    assert ev.fresh({"ancestor": True, "changed": ["docs/releases/x.md", "a.py", "b.py"]}, "docs/releases/") == (False, 2)
    assert ev.fresh({"ancestor": False, "changed": []}, "docs/releases/") == (False, -1)
    assert ev.fresh(None, "docs/releases/") == (False, -1)


def test_control_bidi_redaction_and_clipping():
    text = evidence().replace("All green.", "ok\x1b[31m ‮green‬ token=abc123 " + "x" * 2000)
    got = ev.parse(text, tag="v0.18.0", from_tag="v0.17.0").sections["results"]
    assert "\x1b" not in got and "‮" not in got and "abc123" not in got
    assert len(got) == ev.EVIDENCE_MAX and got.endswith("…")
    long = evidence().replace("The full diff from v0.17.0.", "y" * 5000)
    assert len(ev.parse(long).sections["read"]) == ev.REVIEW_MAX


def test_any_one_word_review_heading():
    text = evidence().replace("## Review", "## Hub review")
    assert ev.parse(text).missing == []
