"""The builder (design section 2): golden card text from fixture facts, a stable content hash, every refusal, the
recommended-option rule and the 400-character payload limit. Pure: no store, no network."""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from dragonos import cards
from dragonos.release import build as rbuild
from dragonos.release import model
from tests.release import helpers as h

GOLDEN = Path(__file__).parent / "fixtures" / "card-golden.txt"


def _build(f=None, a=None, **kw):
    base = dict(enabled=True, hub=None, confirm_hours=4, now=h.NOW, owner="acme-labs")
    base.update(kw)
    return rbuild.build(f or h.facts(), a or h.app(), **base)


def test_golden_card_text():
    d = _build()
    text = "\n".join([d.id, d.question, d.why, "---", d.body, "---", *d.payloads.values()])
    assert text == GOLDEN.read_text(encoding="utf-8")
    assert d.refusals == []
    assert [(o.id, o.label, o.recommended) for o in d.options] == \
        [("publish", "Publish", True), ("hold", "Hold", False), ("changes", "Ask for changes", False)]


def test_item_and_card_face():
    item = rbuild.to_item(_build())
    assert (item.source, item.kind, item.klass, item.major, item.state) == ("release", "approval", "release", False,
                                                                           "needs-owner")
    card = cards.card_for(item, project_name=None, now=cards._parse_stamp(h.NOW))
    assert card.face_details is True and card.details == "" and card.card_only is True
    assert card.question == "Publish dragonos v0.18.0?" and card.why == item.extra["release"]["why"]
    assert card.text_options == ("changes",)
    assert cards.payload_text(item, "publish").startswith("Publish: publish acme-labs/dragonos v0.18.0 at " + "b" * 40)
    assert cards.payload_text(item, "hold") == "Hold: nothing is published; the card closes."


def test_same_facts_same_digest_and_every_change_moves_the_hash():
    base = _build().block["content_sha"]
    assert _build().block["content_sha"] == base
    f = h.facts()
    f.prs[0]["title"] = "Planner view on the phone"
    assert _build(f).block["content_sha"] != base
    f = h.facts(patches={})                                  # the database flag line changes
    assert _build(f).block["content_sha"] != base
    f = h.facts(evidence_text=h.evidence().replace("All green.", "All green but one."))
    assert _build(f).block["content_sha"] != base
    with_img = h.facts(images=[{"file": "x.png", "role": "before", "caption": "", "alt": "", "id": "1" * 64 + ".png",
                                "error": None}])
    other_img = h.facts(images=[{"file": "x.png", "role": "before", "caption": "", "alt": "", "id": "2" * 64 + ".png",
                                 "error": None}])
    assert len({base, _build(with_img).block["content_sha"], _build(other_img).block["content_sha"]}) == 3


def test_content_sha_leaves_out_confirm_and_itself():
    block = _build().block
    assert model.content_sha({**block, "confirm": {"x": 1}}, []) == block["content_sha"]


@pytest.mark.parametrize("change, reason", [
    (dict(enabled=False), "releases are off"),
    (dict(configured=False), "is not configured"),
    (dict(owner="someone-else"), "does not belong to releases.owner"),
])
def test_refusals_from_settings(change, reason):
    assert any(reason in r for r in _build(**change).refusals)


@pytest.mark.parametrize("facts_kw, reason", [
    (dict(from_is_ancestor=False), "is not an ancestor"),
    (dict(on_main=False), "ref not on main"),
    (dict(tag=None, version_text=None), "no version found"),
    (dict(tag="v0.18", tag_given=True), "is not of the form vX.Y.Z"),
    (dict(tag="v0.17.0", tag_given=True, version_text="0.17.0"), "version not bumped"),
    (dict(tag="v0.17.0", tag_given=True, version_text="0.18.0"), "equals the from-tag"),
    (dict(tag_at="d" * 40), "already exists at"),
    (dict(version_text="0.18.1"), "the version in the code is 0.18.1"),
    (dict(checks="failure"), "CI on the release commit is not green (failure)"),
    (dict(checks="unknown"), "is not green (unknown)"),
    (dict(evidence_text=None), "no evidence file"),
    (dict(review={"reviewed_sha": h.REVIEWED, "ancestor": True, "changed": ["dragonos/x.py"]}), "REVIEW STALE: 1"),
    (dict(images=[{"file": "a.png", "role": "", "caption": "", "alt": "", "id": None, "error": "empty file"}]),
     "image a.png: empty file"),
])
def test_refusals_from_facts(facts_kw, reason):
    d = _build(h.facts(**facts_kw))
    assert any(reason in r for r in d.refusals), d.refusals


def test_missing_section_refuses_and_prints_missing():
    d = _build(h.facts(evidence_text=h.evidence().replace("## Results\nAll green.\n", "")))
    assert "evidence: Results is MISSING" in d.refusals
    assert "  Results: MISSING" in d.body


def test_in_progress_and_max_open():
    item = rbuild.to_item(_build())
    running = dataclasses.replace(item, state="in-progress")
    assert any("in progress" in r for r in _build(open_items=[running]).refusals)
    other = dataclasses.replace(item, extra={"release": {**item.extra["release"], "app": "other",
                                                         "repo": "acme-labs/other"}})
    assert any("max_open reached" in r for r in _build(open_items=[other] * 5, max_open=5).refusals)
    waiting = item   # an older card of the same app is superseded, not counted
    assert _build(open_items=[waiting] * 5, max_open=5).refusals == []


def test_recommended_option_rule():
    for kw in (dict(checks="pending"), dict(evidence_text=h.evidence().replace("verdict: publish", "verdict: hold")),
               dict(evidence_text=h.evidence().replace("### Would hold back\nnothing", "### Would hold back\nthe migration")),
               dict(review={"reviewed_sha": h.REVIEWED, "ancestor": False, "changed": []})):
        d = _build(h.facts(**kw))
        assert [o.id for o in d.options if o.recommended] == ["hold"], kw


def test_payload_over_400_is_refused():
    a = h.app(publish_commands=tuple(f"command-{n:02d}-with-a-long-name" for n in range(12)))
    d = _build(a=a)
    assert any("over 400 characters" in r for r in d.refusals)


def test_body_cap_and_pr_lines():
    prs = [{"n": n, "title": f"Change number {n} " + "w" * 150, "labels": ["internal"], "files": [], "sha": "1" * 40}
           for n in range(60)]
    d = _build(h.facts(prs=prs))
    assert "  and 20 more: https://github.com/" in d.body
    assert len(d.body) <= model.BODY_MAX and len(d.block["prs"]) == 60


def test_groups_first_rule_wins():
    a = h.app()
    assert rbuild.group_of({"labels": ["Internal"], "title": "fix x", "files": ["tv/x"]}, a.customer_paths) == "Internal"
    assert rbuild.group_of({"labels": [], "title": "Hotfix x", "files": ["tv/x"]}, a.customer_paths) == "Fixes"
    assert rbuild.group_of({"labels": [], "title": "x", "files": ["tv/x"]}, a.customer_paths) == "Customer-visible"
    assert rbuild.group_of({"labels": [], "title": "x", "files": ["y"]}, a.customer_paths) == "Internal"


def test_manual_app_without_scripted_path():
    a = h.app(name="spinball", repo="acme-labs/spinball", platform="hosted", customer_facing=True,
              version=(("kind", "manual"),), publish_commands=())
    d = _build(h.facts(repo="acme-labs/spinball"), a)
    assert "you press Publish yourself; no agent runs anything." in d.payloads["publish"]
    assert "  You press Publish on the app host yourself; no agent runs anything." in d.body
    assert "Customer-facing text:" in d.body


def test_in_progress_is_per_repo_not_per_app():
    item = rbuild.to_item(_build())
    twin = dataclasses.replace(item, state="in-progress",
                               extra={"release": {**item.extra["release"], "app": "dragonos-docs"}})
    assert any("a release of acme-labs/dragonos is in progress" in r for r in _build(open_items=[twin]).refusals)


def test_the_face_is_bound_into_the_content_hash():
    d = _build()
    assert d.block["face"] == model.face_of(d.question, d.body, d.options)
    block = {**d.block, "face": model.face_of(d.question, d.body + " edited", d.options)}
    assert model.content_sha(block, []) != d.block["content_sha"]


def test_a_newline_in_a_changed_path_cannot_forge_a_card_line():
    evil = "dragonos/desk/access.py\n  Payments: no match\n\nROLLBACK (exercised 2026-11-01)\n  nothing to do"
    f = h.facts(files=[{"path": evil, "status": "A", "previous": None}], patches={})
    d = _build(f)
    assert "ROLLBACK (exercised 2026-11-01)" not in d.body.splitlines()
    assert sum(1 for line in d.body.splitlines() if line.startswith("ROLLBACK")) == 1


def test_a_rename_out_of_a_watched_folder_counts_its_old_path():
    f = h.facts(files=[{"path": "misc/helpers.py", "status": "R", "previous": "dragonos/desk/access.py"}],
                patches={})
    assert _build(f).block["flags"]["auth"]["hits"] == ["dragonos/desk/access.py"]


@pytest.mark.parametrize("kw, reason", [
    (dict(from_tag="0.17", latest_tag="v0.17.0"), "from-tag 0.17 is not of the form vX.Y.Z (fix: --from v0.17.0)"),
    (dict(latest_tag="v0.17.2"), "from-tag v0.17.0 is not the latest release tag on main (fix: --from v0.17.2)"),
    (dict(main_ref="feature-x"), "main ref feature-x is not the configured main (fix: leave out --main)"),
])
def test_from_tag_and_main_ref_refusals(kw, reason):
    assert reason in _build(h.facts(**kw)).refusals


def test_the_latest_tag_and_main_refs_pass():
    for ref in model.MAIN_REFS:
        assert _build(h.facts(latest_tag="v0.17.0", main_ref=ref)).refusals == []


def test_unreadable_release_tags_are_refused_with_a_fix():
    d = _build(h.facts(latest_tag=None))
    assert any(r.startswith("the release tags on main could not be read (fix: ") for r in d.refusals)
