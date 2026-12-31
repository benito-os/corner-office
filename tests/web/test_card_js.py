"""Plan 5c Task 7: the shared card (card.js), the brief renderer (brief.js) and boot.js's stylesheets, under
node with a tree-shaped fake DOM (skips without node)."""
from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from dragonos.cards import age_text

HERE = Path(__file__).parent
WEB = HERE.parents[1] / "dragonos" / "desk" / "web"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _run(script: str, target: str) -> dict:
    out = subprocess.run([NODE, str(HERE / "js" / script), str(WEB / target)], capture_output=True,
                         text=True, timeout=30, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def card() -> dict:
    return _run("card_render.mjs", "card.js")


def test_card_images():
    """v0.16.0: images above the question: same-origin /api/images/ only, lazy, alt + label + caption, a tap zooms."""
    r = _run("card_images.mjs", "card.js")
    a, b = "a" * 64, "b" * 64
    assert r["count"] == 2 and r["hidden"] is False and "n2" in r["cls"].split()
    assert r["srcs"] == [f"/api/images/{a}.svg", f"/api/images/{b}.png"]
    assert r["alts"] == ["Draft kite icon", "Sample picture"]
    assert r["lazy"] == ["lazy", "lazy"]
    assert r["sizes"] == [["512", "512"], ["129", "62"]]
    assert r["captions"] == ["Draft · icon set", "Source · Sample 1, frame 1"]
    assert r["labels"] == ["Zoom: Draft kite icon", "Zoom: Sample picture"]
    assert r["types"] == ["button", "button"]
    assert r["zooms"] == [[2, 1, "Source"]]
    assert r["noneHidden"] is True and r["noneCount"] == 0
    assert r["manyCount"] == 4


def test_card_render(card):
    s = card["store"]
    assert s["title"] == "Ship the October newsletter?"
    assert s["why"] == "by 2026-11-02 · if silent: hold" and not s["whyHidden"]
    assert "Garden ops" in s["meta"] and "decision" in s["meta"] and "3 h" in s["meta"]
    assert "OPS-12" not in s["meta"]
    # recommended first, numbered from 1, tagged; the others keep their order
    assert [o["id"] for o in s["options"]] == ["approve", "reject", "hold"]
    assert [o["num"] for o in s["options"]] == ["1", "2", "3"]
    assert [o["label"] for o in s["options"]] == ["Approve", "Reject", "Hold"]
    assert s["options"][0]["rec"] == ["recommended"] and s["options"][0]["recommendedClass"]
    assert all(o["rec"] == [] and not o["recommendedClass"] for o in s["options"][1:])
    assert s["options"][0]["desc"] == "Send the draft as written."
    assert s["options"][1]["desc"] is None
    assert all(o["tag"] == "BUTTON" and o["type"] == "button" and o["pressed"] == "false" for o in s["options"])
    assert s["moreOptions"] == 0
    # store items: no face; details collapsed, holding the raw text
    assert s["faceHidden"] and s["faceText"] == ""
    assert s["details"] == [{"open": False, "summary": "Details",
                             "pre": "[re-import 2026-10-29] raw line\nnonce 48cf4837 msgid <x@y>"}]
    # a click presses that option alone and hands its id to onPick
    assert s["picks"] == ["reject", "approve"]
    assert s["pressedAfterClicks"] == [["false", "true", "false"], ["true", "false", "false"]]
    assert s["changes"] == 1
    assert s["refill"] == {"options": 3, "details": 1}


def test_card_render_more_options(card):
    s = card["seven"]
    assert s["direct"] == 6
    assert s["more"] == 1 and s["moreTag"] == "DETAILS" and s["moreOpen"] is False
    assert s["moreButtons"] == ["o7"]
    assert s["nums"] == [str(n) for n in range(1, 8)]
    assert s["morePicked"] == "o7"
    assert s["pressed"] == ["false"] * 6 + ["true"]


def test_card_render_laptop_face(card):
    s = card["laptop"]
    assert not s["faceHidden"] and s["pre"] == 1 and s["exact"]
    assert s["bodyLength"] == 8000 and s["length"] == 8000 and s["equal"]
    assert s["whyHidden"]
    assert s["labels"] == ["Allow", "Deny", "Reply"]
    assert s["reply"] == [True]
    assert s["faceAfterRefill"] == {"hidden": True, "text": ""}


def test_row_shows_question_not_id(card):
    r = card["row"]
    assert r["tag"] == "BUTTON" and r["type"] == "button" and r["dataId"] == "OPS-12@48cf4837"
    assert "row" in r["cls"].split() and "needs" in r["cls"].split()
    assert r["q"] == "Ship the October newsletter?"
    assert "Ship the October newsletter?" in r["text"]
    assert "OPS-12" not in r["text"] and "48cf4837" not in r["text"] and "re-import" not in r["text"]
    assert r["meta"] == "Garden ops · decision"
    assert r["dot"] == 1 and r["chip"] == "Approve" and r["age"] == "3 h"
    assert "needs" not in r["quiet"]["cls"].split()
    assert r["quiet"]["chip"] == 0 and r["quiet"]["meta"] == "decision" and r["quiet"]["age"] == ""


def test_row_options_and_markers(card):
    """v0.12.2 G3.6: `renderRow(card, item, {project})`; card-only and laptop rows carry their markers."""
    v = card["row"]["v0122"]
    assert card["row"]["meta"] == "Garden ops · decision"                # the default keeps project · kind
    assert v["noProjectMeta"] == "decision" and "Garden ops" not in v["noProjectText"]
    assert v["defaultCls"].split() == ["row", "needs"]                         # no marker classes by default
    assert "card-only" in v["cardOnlyCls"].split() and "laptop" not in v["cardOnlyCls"].split()
    assert v["lock"] and v["lockTag"].lower() == "svg" and v["lockAria"] == "true" and v["lockUse"] == "#lock"
    assert v["sr"] == ["card only"] and v["lockBeforeChip"]
    assert "laptop" in v["laptopCls"].split() and "card-only" not in v["laptopCls"].split()
    assert v["updated"] == "2026-10-30T09:00:00Z" and v["updatedDataset"] == "2026-10-30T09:00:00Z"


def test_card_meta_pending_and_unfinished(card):
    n = card["notes"]
    assert n["pending"] == ["merge requested, waiting on GitHub"]
    assert n["unfinished"] == ["follow-up failed: <b>boom</b>"]   # text, never parsed
    assert n["muted"] == 2 and n["tags"] == ["SPAN", "SPAN"]
    assert n["afterRefill"] == 0
    assert "merge requested" not in card["store"]["meta"]


def test_age_text_matches_python(card):
    now = dt.datetime(2026, 10, 30, 12, 0, tzinfo=dt.timezone.utc)

    def ago(s: float) -> str:
        return (now - dt.timedelta(seconds=s)).isoformat()

    py = {
        "now": age_text(ago(119), now), "two_min": age_text(ago(120), now), "m59": age_text(ago(59 * 60 + 59), now),
        "h1": age_text(ago(3600), now), "h23": age_text(ago(24 * 3600 - 1), now), "d1": age_text(ago(24 * 3600), now),
        "d9": age_text(ago(9 * 86400 + 5), now), "naive": age_text("2026-10-30T11:48:00", now),
        "zulu": age_text("2026-10-30T09:00:00Z", now), "offset": age_text("2026-10-30T10:00:00+01:00", now),
        "future": age_text("2026-10-30T13:00:00Z", now),
        "empty": age_text("", now), "garbage": age_text("garbage", now), "none": age_text(None, now),
        "dateOnly": age_text("2026-10-28", now),
    }
    assert card["ages"] == py
    assert py["now"] == "now" and py["two_min"] == "2 m" and py["h1"] == "1 h" and py["d9"] == "9 d"


def test_brief_render():
    r = _run("brief_render.mjs", "brief.js")
    b = r["basic"]
    assert b["tree"] == [
        {"tag": "h2", "kids": ["A"]},
        {"tag": "ul", "kids": [{"tag": "li", "kids": ["one"]},
                               {"tag": "li", "kids": [{"tag": "strong", "kids": ["two"]}]}]},
        {"tag": "p", "kids": ["see ", {"tag": "a", "cls": "item-link", "href": "#", "kids": ["OPS-1@48cf4837"]}]},
    ]
    assert b["seen"] == ["OPS-1@48cf4837"] and b["clicks"] == [True]
    assert r["strongs"] == ["two"]
    t = r["richTree"]
    assert t[0] == {"tag": "h3", "kids": ["Today"]} and t[1] == {"tag": "h4", "kids": ["Small"]}
    assert t[2] == {"tag": "p", "kids": ["first line second line with ", {"tag": "code", "kids": ["dragonos tick"]}]}
    assert t[3]["tag"] == "ul"
    first = t[3]["kids"][0]["kids"]
    assert first == [{"tag": "code", "kids": ["**not bold**"]}, " and <b>x</b>"]
    assert t[4] == {"tag": "p", "kids": ["a **dangling marker"]}
    assert t[5] == {"tag": "p", "kids": [{"tag": "code", "kids": ["OPS-9"]}, " stays code"]}
    assert r["richLinks"] == ["NOVA-12", "BIK-7@deadbeef", "BIK-014r", "BIK-14r@deadbeef"]   # v0.15.1: BIK-9rr no
    assert r["empty"] == {"blank": 0, "spaces": 0}
    assert r["plain"] == "a b c"


def test_boot_embed_forces_dark():
    r = _run("boot_theme.mjs", "boot.js")
    desk_sheets = ["/static/tokens.css", "/static/card.css", "/static/desk.css"]
    e = r["embedded"]
    assert e["theme"] == "dark" and e["embed"] == "tv" and e["mode"] == "desk"
    assert [(l["tag"], l["rel"], l["href"]) for l in e["links"]] == [("LINK", "stylesheet", h) for h in desk_sheets]
    assert e["importedBeforeLast"] == [0, 0, 0]          # desk.js waits for all three sheets
    assert len(e["imports"]) == 1 and "desk.js" in e["imports"][0]
    p = r["plain"]
    assert p["theme"] is None and [l["href"] for l in p["links"]] == desk_sheets
    assert len(p["imports"]) == 1 and "desk.js" in p["imports"][0]
    assert [l["href"] for l in r["phone"]["links"]] == desk_sheets and r["phone"]["theme"] is None
    tv = r["tv"]
    assert [l["href"] for l in tv["links"]] == ["/static/tv.css"] and tv["theme"] is None
    assert len(tv["imports"]) == 1 and "tv.js" in tv["imports"][0]


@pytest.fixture(scope="module")
def placement() -> dict:
    return _run("placement_render.mjs", "card.js")


def test_placement_fixed_item(placement):
    s = placement["fixed"]
    assert s["place"] and not s["hidden"]
    assert s["reason"] == ["laptop · fixed"] and s["needs"] == []
    assert s["edit"] == [["BUTTON", "button", "Edit needs"]]
    assert s["move"] is None and s["unpushed"] == [] and s["nofit"] == 0 and s["hasResult"]
    assert s["results"] == [["P", ""]]


def test_placement_needs_move_and_unpushed(placement):
    s = placement["auto"]
    assert s["reason"] == ["laptop · needs plotter, desktop"] and s["needs"] == ["plotter", "desktop"]
    assert s["move"] == [["BUTTON", "button", "Move to box", "vps"]]
    assert s["unpushed"] == ["unpushed: push failed: no origin"] and s["chipClass"] == [True]
    assert s["nofit"] == 1
    # the fixed card's edit, then the move and the edit here; the disabled move adds nothing
    assert placement["calls"] == [["edit", []], ["move", "vps"], ["edit", ["plotter", "desktop"]]]


def test_placement_none_and_refill(placement):
    n = placement["none"]
    assert n["hidden"] and n["buttons"] == 0 and n["reason"] == [] and n["results"] == []
    r = placement["refill"]
    assert r["reason"] == ["box · pinned"] and r["move"] == [["BUTTON", "button", "Move to laptop", "laptop"]]
    assert r["buttons"] == 2
    assert placement["words"] == ["box", "laptop", "gpu", "box"]   # v0.13.0 Task 3: box shows box
