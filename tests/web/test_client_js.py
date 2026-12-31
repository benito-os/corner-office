"""client.js under node with a fake EventSource and fetch (skips without node)."""
from __future__ import annotations

import functools
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).parent
CLIENT = HERE.parents[1] / "dragonos" / "desk" / "web" / "client.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


DESK = CLIENT.with_name("desk.js")


def _run(script: str, target: Path = CLIENT, *args: str) -> dict:
    out = subprocess.run([NODE, str(HERE / "js" / script), str(target), *args], capture_output=True,
                         text=True, timeout=30, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_client_reconnect():
    r = _run("client_reconnect.mjs")
    assert r["helloStatus"] == 200 and r["helloFirst"]
    assert r["helloBody"] == {"token": "tok-1", "device": "tv", "mode": "tv"}
    assert r["frames"] == [{"type": "change", "kind": "item", "key": "A", "state": "done"}]
    assert r["res"] == {"status": 200, "data": {"status": 200}}
    assert r["postCalls"] == ["/api/items/X/answer", "/api/hello", "/api/items/X/answer"]
    assert r["reopen"] == [{"after": 1000, "early": False, "reopened": True},
                           {"after": 2000, "early": False, "reopened": True}]
    assert r["rehellos"] == 2
    assert r["resetDelay"] == 1000
    assert r["transientNoReopen"]
    assert r["states"][0] == "open" and "down" in r["states"]
    assert not r["tokenInStorage"]


def test_desk_polls_a_busy_lane_while_the_stream_is_up():
    r = _run("desk_lane_poll.mjs", DESK)
    assert r == {"opened": 1, "idleUp": 0, "runningUp": 3, "pendingUp": 3, "idleUpAgain": 0,
                 "idleDown": 3}


def test_client_keeps_token_in_memory_only():
    src = CLIENT.read_text(encoding="utf-8")
    for needle in ("localStorage", "sessionStorage", "document.cookie", "history."):
        assert needle not in src


def test_desk_keeps_token_in_local_storage_and_strips_url():
    r = _run("desk_token.mjs", DESK)
    first, second = r["first"], r["second"]
    assert first["hello"] == {"token": "tok-d", "device": "desk", "mode": "desk"}
    assert first["stored"] == "tok-d"
    assert "token" not in first["href"] and "mode=desk" in first["href"]
    assert first["order"][0] == "/api/hello" and "/api/items" in first["order"]
    assert second["hello"] == {"token": "tok-d", "device": "desk", "mode": "desk"}
    assert second["order"][0] == "/api/hello" and "/api/items" in second["order"]


def test_desk_shows_requested_lane_and_laptop_band():
    """Plan 5 Task 5: a laptop lane the box requested, a stale request, and the laptop's status band."""
    r = _run("desk_remote_lane.mjs", DESK)
    assert r["band"] == ["laptop: away (last seen 09:15)", "laptop: 2 starts today"]
    assert r["bandHidden"] is False
    assert "waiting for the laptop" in r["requested"]["status"]
    assert r["requested"]["startHidden"] and not r["requested"]["stopHidden"]   # Stop cancels the request
    assert "the laptop did not pick this up in 24 h" in r["stale"]["status"]
    assert not r["stale"]["startHidden"]   # a remote lane starts again while the laptop is away


def test_desk_shows_laptop_items_exactly():
    """Plan 4c Task 4: desk and phone render a laptop item's body verbatim, its meta line, the deny-only
    line, and a Reply chip that needs text. Plan 5c Task 8: the panel is the card; a permission's exact body
    is the face (#panel-body holds one pre.exact), any other raw body sits only inside #panel-details."""
    r = _run("desk_laptop.mjs", DESK)
    body = "git push origin main\n\n(Push <b>it</b> *now*)\t# exact"
    perm = r["perm"]
    assert "exact" in perm["faceClass"].split() and perm["face"] == body and not perm["faceHidden"]
    assert perm["laptop"] == "laptop · permission · Bash · C:/r/repo" and not perm["laptopHidden"]
    assert perm["note"] == "On the TV this is deny-only. Allow here runs it." and not perm["noteHidden"]
    assert perm["options"] == [{"label": "Allow", "disabled": False}, {"label": "Deny", "disabled": False}]
    cont = r["cont"]
    assert cont["laptop"] == "laptop · continue" and cont["noteHidden"]
    assert cont["options"] == [{"label": "That's all for now", "disabled": False},
                               {"label": "Reply", "disabled": True}]
    assert r["typed"][1] == {"label": "Reply", "disabled": False}
    assert r["blank"][1] == {"label": "Reply", "disabled": True}
    routine = r["routine"]
    assert routine["faceHidden"] and routine["face"] == ""            # no exact face for a routine item
    assert routine["details"] == "**md**"                             # its raw body, only under Details
    assert routine["laptopHidden"] and routine["noteHidden"]
    assert all(p["credentials"] == "same-origin" for p in r["posts"])   # the session cookie goes along


# -- Plan 5c Task 8: the minimal desk ------------------------------------------------------------

@pytest.fixture(scope="module")
def layout() -> dict:
    return _run("desk_layout.mjs", DESK)


def test_desk_list_shows_questions(layout):
    lst = layout["list"]
    # needs-you first (newest first), then the secondary lists
    assert [r["id"] for r in lst["needs"]] == ["NOVA-s6-q-blue", "OPS-1"]
    assert lst["needs"][1]["text"].startswith("Ship the triage fix?")
    assert lst["needs"][0]["text"].startswith("Which blue goes in the set?")
    assert [r["id"] for r in lst["flow"]] == ["OPS-2"] and [r["id"] for r in lst["proposals"]] == ["LIB-3"]
    for row in lst["needs"] + lst["flow"] + lst["proposals"]:
        assert row["id"] not in row["text"]                     # ids live in data-id only
    assert "NOVA-s6-q-blue" not in json.dumps([r["text"] for r in lst["needs"]])
    assert lst["counts"] == "2 need you" and lst["needsN"] == "2"


def test_desk_filter_pills(layout):
    assert layout["list"]["pills"] == ["All projects", "Garden Ops", "Nova icon pack",
                                       "Town library"]   # projects with live items only
    f = layout["filtered"]
    assert f["needs"] == ["OPS-1"] and f["flow"] == ["OPS-2"] and f["proposals"] == []
    assert f["pressed"] == "true" and f["allPressed"] == "false" and f["needsN"] == "1"
    assert layout["unfiltered"] == {"needs": ["NOVA-s6-q-blue", "OPS-1"], "flow": ["OPS-2"]}


def test_desk_panel_renders_card(layout):
    p = layout["panel"]
    assert p["hidden"] is False and p["title"] == "Ship the triage fix?"
    assert p["why"] == "Tests are green; the routine waits on you."
    assert [(o["num"], o["label"], o["tag"]) for o in p["options"]] == [
        ("1", "Hold", "recommended"), ("2", "Approve", None), ("3", "Reject", None)]
    assert "nonce: ZZ14" in p["details"] and not p["rawOutside"]   # raw text only under Details
    assert p["current"] == "true"                                  # the open row is marked
    assert p["answerDisabled"] and p["afterStray"]                 # a document click is no pick
    assert p["afterPick"] == {"disabled": False, "pressed": ["false", "true", "false"]}


def test_desk_panel_rerender_rule(layout):
    r = layout["rerender"]
    assert r["untouched"] == "First change."                       # untouched panel follows the change
    assert r["picked"] == {"why": "First change.", "pressed": ["false", "false", "true"],
                           "answerDisabled": False}                # a pressed option keeps the panel
    # re-opening draws the latest (Second); a typed note then keeps the panel through the third change
    assert r["typed"] == {"why": "Second change.", "note": "a thought"}
    assert r["other"] == "Second change."                          # another item's frame: no redraw
    assert r["again"] == "Third change."


def test_desk_brief_rendered(layout):
    b = layout["brief"]
    assert {"H2", "UL", "LI", "P", "STRONG", "CODE"} <= set(b["tags"]) and "PRE" not in b["tags"]
    assert "Overnight" in b["text"] and "#" not in b["text"] and "**" not in b["text"]
    assert b["open"] is True and b["hidden"] is False and b["date"]   # today's brief opens
    assert b["briefText"] is False                                 # no <pre id="brief-text"> any more
    assert b["link"] == "OPS-1" and b["opened"] == "Ship the triage fix?"   # its item link opens the card
    html = (CLIENT.with_name("index.html")).read_text(encoding="utf-8")
    assert 'id="brief-text"' not in html and 'id="brief-band"' in html


def test_desk_theme_toggle(layout):
    t = layout["theme"]
    assert t["label0"] == "Theme: light"
    assert t["after"] == {"theme": "dark", "stored": "dark", "label": "Theme: dark"}
    assert t["broken"] == {"theme": "light", "label": "Theme: light"}   # storage off: still toggles


def test_desk_css_takes_colours_from_tokens():
    """desk.css defines no token tokens.css owns (no :root colour copies, no dark blocks of its own)."""
    import re
    web = CLIENT.parent
    tokens = set(re.findall(r"(--[a-z0-9-]+)\s*:", (web / "tokens.css").read_text(encoding="utf-8")))
    desk = re.sub(r"/\*.*?\*/", "", (web / "desk.css").read_text(encoding="utf-8"), flags=re.S)
    assert not (set(re.findall(r"(--[a-z0-9-]+)\s*:", desk)) & tokens)
    assert "prefers-color-scheme" not in desk and 'data-theme="dark"' not in desk


def test_index_keeps_panel_ids():
    html = CLIENT.with_name("index.html").read_text(encoding="utf-8")
    desk = html[html.index('<template id="desk-view">'):]
    desk = desk[:desk.index("</template>")]
    for pid in ("panel-title", "panel-meta", "panel-laptop", "panel-laptop-note", "panel-body", "options",
                "answer-text", "answer-btn", "panel-result", "panel-why", "panel-details", "lane-start",
                "lane-stop", "lane-status", "hosts", "counts", "orchestrator-status", "tick-now", "filter",
                "needs", "brief-band", "brief-body", "theme"):
        assert f'id="{pid}"' in desk, pid
    assert "fonts.googleapis" not in html and "https://" not in desk   # P8: no third-party requests


def test_run_a_command_sheet_is_wired():
    """Hook v3 Task 18 (H-R1): the desk's button starts hidden, the sheet is one exported function that draws serve's
    exact text as text (textContent, never innerHTML) with the shell line, and the confirm is a single send."""
    web = CLIENT.parent
    html = (web / "index.html").read_text(encoding="utf-8")
    assert re.search(r'<button[^>]*id="run-cmd"[^>]*\shidden(\s|>)', html)
    js = (web / "sessions.js").read_text(encoding="utf-8")
    sheet = js[js.index("export function runCommandSheet"):]
    sheet = sheet[:sheet.index("export function taskModeChips")]
    assert 'OWNER_COMMAND_LINE = "PowerShell 7, as you"' in js
    assert "exact.textContent = data.payload_text" in sheet and "innerHTML" not in sheet
    assert "confirm: digest" in sheet and "runBtn.disabled = true" in sheet
    desk = DESK.read_text(encoding="utf-8")
    assert "runCommandSheet" in desk and "onRun: canRunCommand()" in desk


# -- Plan 5c Task 9: the phone layout ------------------------------------------------------------

@pytest.fixture(scope="module")
def phone() -> dict:
    return _run("phone_layout.mjs", DESK)


def test_phone_groups_by_project(phone):
    groups = phone["list"]["groups"]
    # Hearth G3: the quiet rows by project (in /api/projects order); closed items left out
    assert [(g["name"], g["n"]) for g in groups] == [("Town library", "1"), ("Garden Ops", "1")]
    assert [[r["id"] for r in g["rows"]] for g in groups] == [["LIB-3"], ["OPS-2"]]
    assert all(r["needs"] is False for g in groups for r in g["rows"])
    # ... and one needs-you band across every project, newest first, first in the DOM (CSS order moves it down)
    band = phone["list"]["needsBand"]
    assert band == {"name": "Needs you", "n": "3", "ids": ["NOVA-s6", "OPS-1", "lq_p"],
                    "needs": [True, True, True], "first": True}
    assert groups[1]["rows"][0]["text"].startswith("Tidy the runbook")
    for g in groups:
        for r in g["rows"]:
            assert r["id"] not in r["text"]                               # ids in data-id only
    assert phone["list"]["screens"] == {"list": False, "card": True, "brief": True}
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    assert "[data-mode=phone] .row.needs" in css and "border-left" in css
    assert "foldBands" not in DESK.read_text(encoding="utf-8")           # retired for the phone
    # v0.12.2 G3.3: a quiet row does not name its project (the sticky heading does); `kind · age` in one cell;
    # a needs row keeps its project (the band spans projects)
    for g in groups:
        for r in g["rows"]:
            for name in ("Garden Ops", "Town library"):
                assert name not in r["text"], (r["id"], name)
    assert groups[1]["rows"][0]["right"].startswith("task")
    assert all("Garden Ops" in t or "Nova icon pack" in t for t in phone["list"]["bandTexts"].values())
    # v0.12.2 G3.6: card-only / laptop markers (Task 3 only marks; the swipe tasks read the classes)
    marks = phone["list"]["marks"]
    assert marks["NOVA-s6"] == {"cardOnly": True, "laptop": False, "lock": True, "lockHidden": "true",
                                 "lockBeforeChip": True, "sr": "card only"}
    assert marks["lq_p"] == {"cardOnly": False, "laptop": True, "lock": False, "lockHidden": None,
                             "lockBeforeChip": None, "sr": None}
    assert marks["OPS-1"]["cardOnly"] is False and marks["OPS-1"]["laptop"] is False and not marks["OPS-1"]["lock"]
    assert phone["list"]["updated"]["OPS-1"] == "2026-10-30T09:00:00Z"


def test_phone_laptop_items_get_their_own_heading():
    """Plan 5c polish: a laptop item whose session label equals a project name is not a second "Garden Ops"."""
    # Hearth G3: both need the owner, so both sit in the one needs band (no project headings there); the laptop
    # row names its source where a row names its project, so "Garden Ops" is never read twice.
    r = _run("phone_laptop_group.mjs", DESK)
    assert r["groups"] == []
    assert r["needs"] == [{"id": "lq_1", "meta": "Claude Code on the laptop · ask"},
                          {"id": "OPS-1", "meta": "Garden Ops · approval"}]


def test_phone_card_screen(phone):
    c = phone["card"]
    assert c["screens"] == {"list": True, "card": False, "brief": True}  # full screen: the list is gone
    assert c["title"] == "Ship the triage fix?" and c["why"] == "Tests are green."
    assert c["labels"] == ["Hold", "Approve", "Reject"]                  # recommended first
    assert c["answer0"] == "Answer" and c["answerDisabled0"]
    assert c["detailsOpen"] is False and "nonce: ZZ14" in c["details"]   # the accordion, collapsed
    assert c["answer1"] == "Answer: Hold" and not c["answerDisabled1"]
    assert c["answer2"] == "Answer: Reject"
    assert c["back"] == {"list": False, "card": True, "brief": True}     # the back bar returns to the list
    assert c["reopened"] == {"answer": "Answer", "title": "Which blue goes in the set?"}
    lp = phone["laptop"]
    assert lp["faceClass"] == "exact" and lp["face"] == "git push origin main  # exact" and not lp["faceHidden"]
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    assert "[data-mode=phone] .opt" in css and "min-height: var(--tap)" in css


def test_phone_brief_link(phone):
    b = phone["brief"]
    assert b["listBrief"] == {"bandHidden": True, "bodyKids": 0}          # no brief on the list screen
    assert b["before"] == {"list": False, "card": True, "brief": True}
    assert b["after"] == {"list": True, "card": True, "brief": False}
    assert {"H2", "UL", "LI", "STRONG", "CODE"} <= set(b["tags"]) and "**" not in b["text"]
    assert b["linkHidden"] is False
    assert b["linkOpened"] == {"title": "Ship the triage fix?",
                               "screens": {"list": True, "card": False, "brief": True}}
    assert b["backed"] == {"list": False, "card": True, "brief": True}
    html = CLIENT.with_name("index.html").read_text(encoding="utf-8")
    desk = html[html.index('<template id="desk-view">'):]
    desk = desk[:desk.index("</template>")]
    for pid in ("list-screen", "card-screen", "brief-screen", "card-back", "brief-back", "brief-link",
                "brief-screen-body", "phone-list", "phone-status"):
        assert f'id="{pid}"' in desk, pid


def test_phone_status_line(phone):
    s = phone["status"]
    assert s["hidden"] is False and "\n" not in s["text"]
    assert s["text"] == "3 need you · laptop on · orchestrator 4 m"


# -- Hearth Task 3 (G3): the phone's dock, order and targets ----------------------------------------------------

def _rule(css: str, selector: str) -> str:
    """The declarations of every rule whose selector list names ``selector`` exactly, joined."""
    out = []
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for sels, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        if selector in [s.strip() for s in sels.split(",")]:
            out.append(body)
    assert out, selector
    return ";".join(out)


def _px(body: str, prop: str) -> int:
    m = re.findall(rf"(?:^|[;\s]){prop}\s*:\s*(\d+)px", body)
    assert m, (prop, body)
    return int(m[-1])


def _desk_template() -> str:
    html = CLIENT.with_name("index.html").read_text(encoding="utf-8")
    desk = html[html.index('<template id="desk-view">'):]
    return desk[:desk.index("</template>")]


def test_phone_dock_has_talk_and_answer():
    """The card's sticky dock (the answer form's row): Talk (64 px round, the Web Speech path) and the one
    Answer button; the list's dock tab is Brief."""
    desk = _desk_template()
    dock = desk[desk.index('class="other dock"'):]
    dock = dock[:dock.index("</div>")]
    assert 'id="talk-answer"' in dock and 'id="answer-btn"' in dock
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    body = _rule(css, "[data-mode=phone] .dock")
    assert "position: sticky" in body and re.search(r"bottom:\s*0", body)
    talk = _rule(css, "[data-mode=phone] .dock .talk")
    assert _px(talk, "width") == _px(talk, "height") == 64
    assert _px(_rule(css, "[data-mode=phone] #answer-btn"), "min-height") >= 56
    # the list's dock: Talk (opens the top needs-you card, phone_speech.mjs) and the Brief tab. It is a `.dock`,
    # so it is sticky at the bottom too: its own `.dock.list-dock` rule sets no position (the cascade's answer is
    # `.dock`'s sticky), and no rule pads the list for a fixed dock.
    lst = desk[desk.index('class="dock list-dock"'):]
    lst = lst[:lst.index("</div>")]
    assert 'id="list-dock"' in lst and 'id="list-talk"' in lst and 'id="list-talk-note"' in lst
    assert 'id="brief-link"' in lst
    own = _rule(css, "[data-mode=phone] .dock.list-dock")
    assert "position" not in own and "nowrap" in own
    assert "[data-mode=phone] .list-dock {" not in css and "position: fixed" not in _rule(
        css, "[data-mode=phone] .dock")
    # 2026-11-14: the list screen drops .work's bottom padding (the sticky dock is the foot of a short list, no page
    # scroll); it never pads the list for a fixed dock
    work = _rule(css, "[data-mode=phone][data-screen=list] .work")
    assert work.strip() in ("", "padding-bottom: 0;"), work
    assert _px(_rule(css, "[data-mode=phone] .list-dock .brief-link"), "min-height") >= 56
    assert ">Talk</button>" in dock and "Speak" not in desk            # Hearth G3: "Talk", not "Speak"


def test_phone_list_dock_and_strip(phone):
    """The list dock shows (its Talk hidden here: this page has no speech API; phone_speech.mjs covers Talk); the
    brief strip: today's counts and the lane-start budget bar."""
    s = phone["strip"]
    assert (s["hidden"], s["dockHidden"], s["talkHidden"]) == (True, False, True)   # v0.14.5: off the phone's top
    assert s["line"] == "Today: 3 need you, 0 done, 2 lanes running."
    # v0.14.5: the sentence lives in the glance panel on the phone
    assert s["today"] == "Today: 0 done, 2 lanes running · 11 of 40 lane starts used"
    assert (s["barHidden"], s["bar"], s["startsHidden"], s["starts"]) == (
        False, {"max": 40, "value": 11}, False, "11 of 40 lane starts used")


def test_phone_header_mark():
    """The dragon mark in the header, drawn from the #dragon sprite; shown on the phone only (for now)."""
    desk = _desk_template()
    top = desk[desk.index('<header class="top">'):desk.index("</header>")]
    assert 'id="top-mark"' in top and '<use href="#dragon"/>' in top and 'aria-hidden="true"' in top
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    assert "display: block" in _rule(css, "[data-mode=phone] .top-mark")
    assert _px(_rule(css, "[data-mode=phone] .top-mark"), "width") == 40


def test_phone_needs_band_first():
    """v0.12.2 G3.1: the one needs-you band sits under the header, the quiet groups below (the DOM order is
    unchanged: the band is first). It has no `margin-top: auto` and no order above the groups'."""
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    m = re.search(r"order:\s*(\d+)", _rule(css, "[data-mode=phone] .needs-band"))
    n = re.search(r"order:\s*(\d+)", _rule(css, "[data-mode=phone] .group"))
    assert "display: flex" in _rule(css, "[data-mode=phone] .phone-list")
    assert m is None or n is None or int(m.group(1)) < int(n.group(1))
    assert not re.search(r"margin-top:\s*auto", _rule(css, "[data-mode=phone] .needs-band"))
    assert not re.search(r"order:\s*[2-9]", _rule(css, "[data-mode=phone] .needs-band"))


def test_phone_rows_48():
    """G3.3: a quiet row is one 48 px line: an 8 px state cell, the question, `kind · age`."""
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    body = _rule(css, "[data-mode=phone] .row:not(.needs)")
    assert _px(body, "min-height") == 48
    assert re.search(r"grid-template-columns:\s*8px minmax\(0, 1fr\) auto", body)
    assert re.search(r"column-gap:\s*4px", body) and "align-items: center" in body
    assert re.search(r"padding:\s*6px 12px 6px 0", body)
    assert "display: none" not in _rule(css, "[data-mode=phone] .row:not(.needs) .dot")   # the glyph is back
    assert re.search(r"-webkit-line-clamp:\s*2", _rule(css, "[data-mode=phone] .row:not(.needs) .q"))
    assert re.search(r"-webkit-line-clamp:\s*2", _rule(css, "[data-mode=phone] .row.needs .q"))
    assert "12px 12px 12px 9px" in _rule(css, "[data-mode=phone] .row.needs")


def test_phone_sticky_headings():
    """G3.5: the group headings and the needs band's stick under the 104 px header."""
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    for sel in ("[data-mode=phone] .group h2", "[data-mode=phone] .needs-band h2"):
        body = _rule(css, sel)
        assert "position: sticky" in body and "top: 104px" in body, sel
        assert "z-index: 1" in body and "background: var(--bg)" in body, sel
        assert "font: 600 13px/1 var(--font-display)" in body, sel   # T8 (R17): was font: 700 13px/1 sans


def test_phone_header_104():
    """G3.2: a 56 px bar (mark, name, status) and one 48 px pill line; the quiet-hours line, Theme, Desktop layout
    and Notify leave the sticky header and sit under the list."""
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    bar = _rule(css, "[data-mode=phone] .top-bar")
    assert _px(bar, "height") == 56
    assert "var(--tap)" in _rule(css, "[data-mode=phone] .filter button")
    assert re.search(r"padding:\s*0 14px", _rule(css, "[data-mode=phone] .filter button"))
    assert re.search(r"gap:\s*6px", _rule(css, "[data-mode=phone] .filter"))
    assert _px(_rule(css, "[data-mode=phone] .top-mark"), "width") == 40
    desk = _desk_template()
    top = desk[desk.index('<header class="top">'):desk.index("</header>")]
    for gone in ('id="quiet-hours"', 'id="theme"', 'id="mode-switch"', 'id="notify"'):
        assert gone not in top, gone
        assert gone in desk, gone                       # ... but still on the page, in the list's tools row
    tools = desk[desk.index('id="list-tools"'):desk.index('id="list-dock"')]
    for here in ('id="quiet-hours"', 'id="theme"', 'id="mode-switch"', 'id="notify"'):
        assert here in tools, here
    assert 'id="phone-status"' in top[top.index('class="top-bar"'):top.index('id="filter"')]


def test_phone_targets():
    """G3: every target at least 48 px; tiles and options 60, Answer and Confirm 56."""
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    assert _px(_rule(css, "[data-mode=phone] .row"), "min-height") >= 48
    assert _px(_rule(css, "[data-mode=phone] .row:not(.needs)"), "min-height") >= 48
    assert _px(_rule(css, "[data-mode=phone] .row.needs"), "min-height") >= 60
    assert _px(_rule(css, "[data-mode=phone] .opt"), "min-height") >= 60
    assert _px(_rule(css, "[data-mode=phone] .confirm-actions button"), "min-height") >= 56
    assert _px(_rule(css, "[data-mode=phone] .notify"), "min-height") >= 48
    sheet = _rule(css, "[data-mode=phone] .confirm")
    assert "position: fixed" in sheet and re.search(r"bottom:\s*0", sheet)


# -- Ruling R19: the open panel's redraw rule, the answer's pressed state, the fallback face ----------

@pytest.fixture(scope="module")
def redraw() -> dict:
    return _run("desk_redraw.mjs", DESK)


def test_desk_redraw_ignores_age_and_keeps_details_open(redraw):
    assert redraw["tick"] == {"sameButtons": True, "sameDetails": True, "why": "First why."}
    assert redraw["real"] == {"redrawn": True, "why": "Second why.", "detailsOpen": True, "newBox": True}
    assert redraw["reopened"] == {"detailsOpen": False}


def test_desk_answer_clears_pressed_keeps_result(redraw):
    a = redraw["answered"]
    assert a["posted"] == ["yes"] and "OPS-1 answered yes" in a["result"]
    assert a["after"]["why"] == "Third why, after the answer."          # a later frame redraws (C13)
    assert "OPS-1 answered yes" in a["after"]["result"]                 # the result line stays
    assert a["after"]["pressed"] == ["false", "false"]                   # nothing pressed after the answer


def test_desk_answer_with_note_follows_change_frames(redraw):
    n = redraw["noted"]
    assert n["posted"] == {"option_id": "no", "text": "ship it after lunch", "updated": "2026-10-30T09:00:00Z"}
    assert n["note"] == "" and n["label"] == "Answer"                  # a sent answer clears the note
    assert n["after"]["why"] == "Five, changed after the answer."      # the closed item still follows (C13)
    assert n["after"]["pressed"] == ["false", "false"]
    assert n["after"]["result"] == "answered"                          # the kept result line


def test_desk_cardof_fallback_face_only_for_permission(redraw):
    f = redraw["faces"]
    assert f["lq_perm"]["face"] == "rm -rf build" and not f["lq_perm"]["faceHidden"]
    assert f["lq_relay"]["face"] == "relay text" and not f["lq_relay"]["faceHidden"]
    for lid, body in (("lq_ask", "Which branch?"), ("lq_cont", "Done for now.")):
        assert f[lid]["face"] is None and f[lid]["faceHidden"], lid
        assert f[lid]["details"] == body, lid                            # the raw body under Details


@functools.cache
def _confirm_run(mode: str, digest: str, box: str) -> dict:
    out = subprocess.run([NODE, str(HERE / "js" / "desk_confirm.mjs"), str(DESK), mode, digest, box],
                         capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


# Hearth S1 (Task 3): the option tap on a card_only card, the sheet, the guard and the changed card.
CONFIRM_CASES = ("tap_on_card_only_probes_once", "tap_on_ordinary_never_posts",
                 "probe_carries_updated_and_stale_redraws", "confirm_guard_400ms", "changed_payload_keeps_sheet",
                 "no_card_only_field_keeps_old_path", "sheet_swipe_down_backs",
                 # fix round 1: a reply belongs to its card and its pick; no `updated`, no probe
                 "late_confirm_after_moving_is_dropped", "late_reply_after_close_is_dropped",
                 "probe_follows_latest_pick", "no_updated_keeps_old_path", "no_unhandled_errors",
                 # final review: I1 the keyboard on Confirm; item 6 a failed digest; M3 a moved pick's commit
                 "held_enter_repeat_never_confirms", "fresh_enter_after_guard_posts_once",
                 "enter_held_from_before_sheet_never_confirms", "digest_failure_reenables_confirm",
                 "moved_pick_commit_reloads",
                 # Hearth follow-ups: a refused key on sheet 1 never blocks sheet 2; the note hint, card-only only
                 "key_blocked_reset_on_new_sheet", "note_hint_card_only_only")


@pytest.mark.parametrize("box", ["new", "old"])
@pytest.mark.parametrize("mode", ["desk", "phone"])
@pytest.mark.parametrize("case", CONFIRM_CASES)
def test_card_only_sheet_on_the_option_tap(case, mode, box):
    """S1: a card_only card's option tap sends one probe ({option_id, text: "", updated}, no confirm); its 409
    confirm raises the sheet (payload verbatim, "Digest <12 hex>" of confirm_text, or of the payload from an
    older box); a stale probe redraws and never posts again; Confirm within 400 ms of the sheet is ignored; a
    changed payload keeps the sheet up with the banner and the old payload struck; an ordinary card or a card
    without the field never posts on the tap; a swipe down on the sheet is Back."""
    r = _confirm_run(mode, "subtle", box)
    assert set(r["cases"]) == set(CONFIRM_CASES)
    assert r["cases"][case] is True, r["cases"]


@pytest.mark.parametrize("box", ["new", "old"])
@pytest.mark.parametrize("mode", ["desk", "phone"])
@pytest.mark.parametrize("digest", ["subtle", "local"])
def test_desk_card_only_confirm_panel(mode, digest, box):
    """Plan 5a Task 6: a 409 ``confirm`` shows the exact payload (a text node, never HTML) under the fixed
    heading with Confirm / Back; Back sends nothing; Confirm resends the same request plus the SHA-256 hex
    (crypto.subtle, or the local fallback on a plain-http page) of the 409's ``confirm_text`` (v0.10.1 item
    10), or of the payload from an older box that sends none; the panel shows that same text (H7: shown = hashed); a 409
    ``card-only`` shows the payload with "answer on the desk". The phone takes the same path."""
    import hashlib
    r = _confirm_run(mode, digest, box)
    payload = r["payload"]
    first = r["first"]
    shown_text = payload if box == "old" else r["confirmText"]   # v0.13.1 H7: shown text = hashed text
    assert (first["shown"], first["heading"], first["payload"], first["payloadIsText"]) == (
        True, "This is exactly what will happen:", shown_text, True)
    # Hearth: Confirm names the pick ("Confirm: <label>")
    assert (first["ok"], first["back"], first["posts"], first["answerDisabled"]) == (
        "Confirm: Yes", "Back", 1, True)
    assert (r["back"]["shown"], r["back"]["posts"], r["back"]["answerDisabled"]) == (False, 1, False)
    assert r["again"] == {"shown": True, "posts": 2}
    sent = r["confirmed"]["posts"]
    assert len(sent) == 3 and not r["confirmed"]["shown"]
    asked = {"option_id": "yes", "text": "a note", "updated": "u1"}
    assert sent[0] == sent[1] == asked
    hashed = payload if box == "old" else r["confirmText"]
    assert box == "old" or (hashed != payload and hashed.endswith(payload))
    assert sent[2] == {**asked, "confirm": hashlib.sha256(hashed.encode("utf-8")).hexdigest()}
    assert "confirm: abc" in r["confirmed"]["result"]
    assert r["cardOnly"] == {"shown": False, "result": "Yes: pay the invoice (answer on the desk)",
                             "cls": "result error"}


def test_desk_placement_needs_and_move():
    """Plan 5e Task 9: the panel's placement line; Edit needs prompts (cancel or empty: no POST) and POSTs the
    comma list; Move to box POSTs /handoff and redraws the line; a refusal shows the server's error text."""
    r = _run("desk_placement.mjs", DESK)
    assert r["first"] == {"hidden": False, "reason": "laptop · needs plotter", "needs": ["plotter"], "move": "Move to box",
                          "unpushed": "unpushed: push failed: no origin", "result": ["result", ""]}
    assert r["noPost"] == 0
    assert r["prompts"][0] == ["Needs (comma list: a, b)", "plotter"]   # needs_prompt_from_status: words from /api/status
    assert r["afterNeeds"]["needs"] == ["browser", "plotter"]
    assert r["afterNeeds"]["reason"] == "laptop · needs browser, plotter"
    assert (r["afterMove"]["reason"], r["afterMove"]["move"]) == ("box · pinned", "Move to laptop")
    assert r["refused"]["result"] == ["result error", "lane already runs on laptop"]


# -- Hearth B4 / G4 (Task 4): the desk by day and its keyboard layer -------------------------------------------

@functools.cache
def _keys_run(mode: str) -> dict:
    out = subprocess.run([NODE, str(HERE / "js" / "desk_keys.mjs"), str(DESK), mode],
                         capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


DESK_KEY_CASES = ("jk_moves_rows", "digit_picks_option", "digit_on_card_only_raises_sheet",
                  "keys_ignored_in_inputs_and_with_modifiers", "escape_order", "uppercase_works",
                  "legend_lists_keys", "letters_details_lane_filter_talk", "no_unhandled_errors",
                  # fix round 1: the row's lane facts and the fold's summary lines
                  "in_progress_row_facts", "fold_summary_lines",
                  # v0.12.2 Task 6 (G6): the selection's keys
                  "x_selects_current", "x_again_unselects", "shift_j_extends_down", "shift_k_extends_up",
                  "a_focuses_bulk_bar", "u_undoes_inside_hold", "u_after_window_noop")


@pytest.mark.parametrize("case", DESK_KEY_CASES)
def test_desk_keys(case):
    """B4: J/K rows as shown, 1-9 the open card's options (a card_only card probes and focuses Confirm), Enter
    answers with no sheet up, Esc sheet -> legend -> card, D/L///T, ? the legend; never in inputs or with
    Ctrl/Alt/Meta; letters case-insensitive."""
    r = _keys_run("desk")
    assert set(r["cases"]) == set(DESK_KEY_CASES)
    assert r["cases"][case] is True, r["cases"]


@pytest.mark.parametrize("mode", ["phone", "embed"])
def test_desk_keys_inactive_on_phone_and_embed(mode):
    want = {"phone_and_embed_inactive": True}
    if mode == "embed":   # fix round 1: the TV page keeps its pre-Hearth desk list (Plan 5e)
        want["embed_keeps_pre_hearth_list"] = True
    assert _keys_run(mode)["cases"] == want


def test_desk_by_day_stays_off_the_tv_page():
    """Fix round 1: every G4 rule is scoped `[data-mode=desk]:not([data-embed])`, so the TV page's 26 px rem
    scaling is untouched; on the TV page the fold's summary, the Done today band and the brief strip are hidden."""
    css = re.sub(r"/\*.*?\*/", "", CLIENT.with_name("desk.css").read_text(encoding="utf-8"), flags=re.S)
    assert not re.search(r"\[data-mode=desk\](?!:not\(\[data-embed\]\) )", css)
    for sel in ("[data-embed=tv] .fold > summary", "[data-embed=tv] .done-band", "[data-embed=tv] .brief-strip"):
        assert "display: none" in _rule(css, sel), sel


def test_desk_header_keys_button_and_legend():
    """G4 header: the dragon mark, "Desk", the filter, status, and "?" (#keys-btn) for the legend (#keys-legend,
    hidden until asked; desk.js fills it). The list's fold holds Blocked, Done today, Proposals and Projects."""
    desk = _desk_template()
    top = desk[desk.index('<header class="top">'):desk.index("</header>")]
    assert 'id="top-mark"' in top and 'id="keys-btn"' in top and 'aria-controls="keys-legend"' in top
    legend = re.search(r'<[^>]*id="keys-legend"[^>]*>', desk).group(0)
    assert " hidden" in legend
    fold = desk[desk.index('id="fold"'):]
    fold = fold[:fold.index("</details>")]
    for pid in ("blocked", "done-today", "proposals", "projects"):
        assert f'id="{pid}"' in fold, pid
    assert 'id="needs"' not in fold and 'id="flow"' not in fold   # Needs you and In progress stay out
    assert 'id="panel" tabindex="-1"' in desk


def test_desk_day_layout():
    """G4 by day: 64 px header, a 420 px list column, 17 px body, 34 px question, 13 px state glyphs, no pills
    on the desk (glyph plus words; `.pill` keeps its look on the phone), the mark in amber, a visible focus ring."""
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    D = "[data-mode=desk]:not([data-embed]) "   # fix round 1: never the desk inside the TV page
    assert _px(_rule(css, D + ".top"), "min-height") == 64
    assert "420px" in _rule(css, D + ".work")
    assert _px(_rule(css, D + "body"), "font-size") == 17
    assert _px(_rule(css, D + ".panel .card-q"), "font-size") == 34
    dot = _rule(css, D + ".row .dot")
    assert _px(dot, "width") == _px(dot, "height") == 13
    pill = _rule(css, D + ".pill")
    assert re.search(r"background:\s*none", pill) and re.search(r"border:\s*0", pill)
    assert "[data-mode=phone] .pill" not in css   # the phone keeps card.css's pill
    mark = _rule(css, D + ".top-mark")
    assert "display: block" in mark and "var(--accent)" in mark and _px(mark, "width") == 36
    assert "outline" in _rule(css, D + ":focus-visible")
    assert "display: none" in _rule(css, "[data-mode=phone] .keys-btn")
    assert "display: none" in _rule(css, "[data-embed=tv] .keys-btn")


def test_place_buttons_enabled_on_new_card():
    """Opening a card while a placement POST is in flight resets the posting flag: the new card's buttons work."""
    r = _run("desk_placement.mjs", DESK)
    assert r["inFlightDisabled"] is True
    assert r["newCardEnabled"] == [False, False]
    assert r["posts"] == [{"path": "/api/items/X-2/needs", "body": {"needs": ["browser", "plotter"]}},
                          {"path": "/api/items/X-2/handoff", "body": {"to": "vps"}},
                          {"path": "/api/items/X-2/handoff", "body": {"to": "laptop"}}]


def test_card_rubric_block():
    """v0.12.0 D3: the desk and the phone panel (card.js) show "Done when: 1 of 2 met" on the face and each
    criterion with its mark and evidence under Details."""
    r = _run("card_rubric.mjs", CLIENT.with_name("card.js"))
    lines = ["✓ a log line in docs/log/engine.md (abc123 docs/log/engine.md:4)", "· branch pushed"]
    for case in ("div", "panel"):
        assert r[case]["face"] == ["Done when: 1 of 2 met"], r[case]
        assert r[case]["lines"] == lines and r[case]["pre"] == ["raw line"]
    assert r["onlyRubric"]["lines"] == lines and r["onlyRubric"]["pre"] == []
    assert r["onlyRubric"]["detailsHidden"] is False
    assert r["none"]["face"] == [] and r["none"]["lines"] == [] and r["none"]["pre"] == ["raw line"]
    assert r["failed"] == {"face": ["Done when: 0 of 1 met"], "lines": ["✗ x"], "pre": ["raw line"],
                           "detailsHidden": False}


def test_desk_lane_usage_line():
    """v0.12.0 D6: the lane line shows "usage $a of $b" (two decimals) when the project has a usage
    ceiling; off (0) or no figure: the line as before; a lane view without a budget still shows it."""
    r = _run("desk_lane_usage.mjs", DESK)["cases"]["lane_usage_line"]
    base = "1 of 2 live · 3 of 15 starts today"
    assert r["set"] == {"text": base + " · usage $0.03 of $0.05", "hidden": False}
    assert r["off"] == {"text": base, "hidden": False}
    assert r["none"] == {"text": base, "hidden": False}
    assert r["remote"] == {"text": "usage $1.20 of $2.00", "hidden": False}


# -- v0.12.2 G4 (Task 4): swipe gestures on the phone list and the hold strip ------------------------------------

@functools.cache
def _swipe_run() -> dict:
    return _run("phone_swipe.mjs", DESK)


SWIPE_CASES = ("swipe_right_plain_holds", "undo_inside_window", "strip_gone_after_window",
               "swipe_right_card_only_opens", "swipe_right_laptop_opens", "swipe_right_draft_opens",
               "swipe_right_card_only_409_opens_card", "swipe_right_stale_409", "swipe_left_later", "bring_back",
               "swipe_left_quiet_noop", "swipe_vertical_posts_nothing", "reduced_motion_no_transform",
               "reload_shows_own_strip", "touch_fallback_holds", "swipe_mostly_vertical_no_fire",
               "click_after_swipe_swallowed", "no_unhandled_errors",
               # fix wave 4: no Later on a needs-owner row with no options
               "swipe_left_no_options_noop",
               # fix wave 6: Undo answered by a 409 changed reloads and says "This changed"
               "undo_changed_409_reloads",
               # Hubs build Phase 7b: no Later on a read-only card
               "swipe_left_read_only_noop")


@pytest.mark.parametrize("case", SWIPE_CASES)
def test_phone_swipe(case):
    """G4: swipe right on a plain needs-you row holds its recommended answer ({option_id, text: "", updated,
    hold: true}); the row leaves and the strip shows "<Label> · <question>", "held <n> s" and Undo (POST /undo puts
    the row back); after 20 s the strip goes with no POST. Card-only, laptop and draft rows reveal Open and open
    the card (no POST, never the sheet); a 409 card-only opens the card; a 409 stale reloads and says so. Swipe
    left is Later (the "Later (n)" fold, Bring back); a quiet row has none. A vertical move posts nothing; reduced
    motion never slides the row and drops the bar. A reload shows this device's strip from held.mine."""
    r = _swipe_run()
    assert set(r["cases"]) == set(SWIPE_CASES)
    assert r["cases"][case] is True, r["detail"]


def test_phone_hold_strip_template_and_css():
    """G4: #hold-strip (line, countdown, Undo, bar) and the list note sit in a sticky dock between the list's
    tools and the list dock; the strip is 56 px, Undo and Bring back at least 48 px, the revealed action at least
    48 px wide; rows pan vertically only (the swipe is the page's); no shrinking bar under reduced motion."""
    desk = _desk_template()
    seg = desk[desk.index('id="list-tools"'):desk.index('id="list-dock"')]
    hold = seg[seg.index('id="hold-dock"'):]
    for want in ('id="list-note"', 'id="hold-strip"', 'id="hold-line"', 'id="hold-count"', 'id="hold-undo"',
                 'id="hold-bar"', ">Undo</button>"):
        assert want in hold, want
    assert 'role="status"' in hold
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    dock = _rule(css, "[data-mode=phone] .hold-dock")
    assert "position: sticky" in dock and "bottom:" in dock
    strip = _rule(css, "[data-mode=phone] .hold-strip")
    assert _px(strip, "height") == 56 and _px(strip, "min-height") == 56
    assert _px(_rule(css, "[data-mode=phone] .hold-undo"), "min-height") >= 48
    assert _px(_rule(css, "[data-mode=phone] .hold-undo"), "min-width") >= 48
    assert _px(_rule(css, "[data-mode=phone] .bring-back"), "min-height") >= 48
    assert _px(_rule(css, "[data-mode=phone] .later-fold > summary"), "min-height") >= 48
    assert _px(_rule(css, "[data-mode=phone] .swipe-act"), "min-width") >= 48
    assert "touch-action: pan-y" in _rule(css, "[data-mode=phone] li.swipe > .row")
    for sel in ("[data-mode=phone] .hold-strip[hidden]", "[data-mode=phone] .list-note[hidden]"):
        assert "display: none" in _rule(css, sel), sel
    reduced = css[css.index("@media (prefers-reduced-motion: reduce)"):]
    assert ".hold-bar" in reduced[:reduced.index("}")]
    assert "animation" not in _rule(css, "[data-mode=phone] .hold-bar")   # the animation is motion-only
    # Task 5 follow-up: off the phone the (empty) hold dock takes no room on the desk or inside ?embed=tv
    assert "display: none" in _rule(css, ".hold-dock")


# -- v0.12.2 G5 (Task 5): select mode and the bulk bar ------------------------------------------------------------

@functools.cache
def _select_run(mode: str = "") -> dict:
    return _run("phone_select.mjs", DESK, *([mode] if mode else []))


SELECT_CASES = ("long_press_moved_is_not_select", "long_press_enters", "select_kind", "bar_counts_card_only",
                "no_answer_button_when_labels_differ", "bulk_later_needs_only", "bulk_open_walks",
                "mark_read_hollow", "select_group", "cancel_and_esc_exit", "strip_above_bulk_bar",
                "back_exits_select", "cancel_pops_history", "back_ends_walk", "touch_long_press_release",
                "no_unhandled_errors",
                # re-review: a bulk Undo with a changed item says "This changed" and reloads
                "bulk_undo_changed_says_so")


@pytest.mark.parametrize("case", SELECT_CASES)
def test_phone_select(case):
    """G5: a 500 ms still press enters select mode (a 12 px move does not); the bulk bar replaces the list dock;
    kind pills and heading checkboxes select in bulk; with 3 plain PR and 2 card-only rows selected the bar shows
    "Merge 3" and "2 card-only stay; open them one by one" and the bulk answer body carries only the 3 plain ids,
    held as one group ("Merge 3 · held 20 s", Undo by group); mixed labels hide the answer button; Later sends
    needs-you rows only; Open walks the selection with Back; Read writes `dragonos_read` {id: updated} and the
    glyph turns hollow until the item changes; Cancel and Esc leave select mode."""
    r = _select_run()
    assert set(r["cases"]) == set(SELECT_CASES)
    assert r["cases"][case] is True, r["detail"]


def test_phone_select_storage_throws():
    """G5.4: a localStorage that throws on every access leaves the page working: rows render, Read marks the
    row read for this page, no exception."""
    r = _select_run("throws")
    assert r["cases"] == {"read_storage_throws": True}, r["detail"]


def test_phone_bulk_bar_template_and_css():
    """G5.2: `.bulk-bar` is a sibling after `.list-dock` (the dock's own rules unchanged): Later, Open, Read and the
    answer button, 56 px each in equal parts, with a count line; select checkboxes are 48 x 48; a selected row
    shows a check and the accent bar (not colour alone); off the phone the bar is hidden (the desk's own rule only
    outside ?embed=tv)."""
    desk = _desk_template()
    after = desk[desk.index('id="list-dock"'):]
    after = after[after.index("</div>") + len("</div>"):]
    bulk = after[after.index('class="bulk-bar"'):]
    bulk = bulk[:bulk.index("</section>")]
    for want in ('id="bulk-bar"', 'id="bulk-later"', 'id="bulk-open"', 'id="bulk-read"', 'id="bulk-answer"',
                 'id="bulk-count"', ">Later</button>", ">Open</button>", ">Read</button>"):
        assert want in bulk, want
    assert after.index('class="bulk-bar"') < after.index('class="list-band"')   # right after the list dock
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    btn = _rule(css, "[data-mode=phone] .bulk-bar button")
    assert _px(btn, "min-height") == 56 and "flex: 1 1 0" in btn
    assert "position: sticky" in _rule(css, "[data-mode=phone] .bulk-bar")
    for sel in ("[data-mode=phone] .sel-check", "[data-mode=phone] .sel-group"):
        body = _rule(css, sel)
        assert _px(body, "width") == 48 and _px(body, "height") == 48, sel
    sel_row = _rule(css, '[data-mode=phone] .row[aria-selected="true"]')
    assert "box-shadow" in sel_row and "var(--accent)" in sel_row
    assert "content:" in _rule(css, '[data-mode=phone] .row[aria-selected="true"] .sel-check::after')
    assert "display: none" in _rule(css, ".bulk-bar")
    assert "display: none" in _rule(css, ".bulk-bar[hidden]")
    # the list dock's pinned rule is untouched (test_phone_dock_has_talk_and_answer reads it too)
    assert "position" not in _rule(css, "[data-mode=phone] .dock.list-dock")
    # fix round 1: while the bulk bar shows, the hold strip rides above it (the bar with its count line is taller
    # than the list dock the strip's 84 px offset was sized for): measured --bulk-h, else at least the bar's tallest
    lift = _rule(css, "[data-mode=phone] .list-col[data-select] .hold-dock")
    assert "var(--bulk-h" in lift
    calc_px = lambda body: int(re.findall(r"bottom:\s*calc\((\d+)px", body)[0])  # noqa: E731
    assert calc_px(lift) >= 8 + 56 + 4 + 18 + 12
    assert calc_px(lift) > calc_px(_rule(css, "[data-mode=phone] .hold-dock"))
    # the read glyph: filled until read on this device, hollow once read
    assert "background" in _rule(css, "[data-mode=phone] .row:not(.needs) .dot:not(.read)")


def test_desk_select_mode_css():
    """v0.12.2 Task 6: the desk's select marks, bulk bar and hold strip, every rule under
    `[data-mode=desk]:not([data-embed])` (nothing reaches the TV page): buttons >= 48 px, the bar sticky, the strip
    lifted over the bar by --bulk-h, a selected row = check + accent bar, the cursor a dashed outline, motion only
    when allowed."""
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    D = "[data-mode=desk]:not([data-embed]) "
    assert "position: sticky" in _rule(css, D + ".bulk-bar")
    assert _px(_rule(css, D + ".bulk-bar button"), "min-height") >= 48
    assert _px(_rule(css, D + ".hold-undo"), "min-height") >= 48
    sel = _rule(css, D + '.row[aria-selected="true"]')
    assert "box-shadow" in sel and "var(--accent-fill)" in sel
    assert "content:" in _rule(css, D + '.row[aria-selected="true"] .sel-check::after')
    assert "dashed" in _rule(css, D + ".row.cursor")
    assert "var(--bulk-h" in _rule(css, D + ".list-col[data-select] .hold-dock")
    assert "display: flex" in _rule(css, D + ".hold-dock")
    assert "display: none" in _rule(css, D + ".hold-strip[hidden]")
    # the hold bar's animation only with motion allowed
    plain = re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", css)
    assert not re.search(r"\[data-mode=desk\]:not\(\[data-embed\]\) \.hold-fill\s*\{[^}]*animation", plain)
    assert "animation" in re.search(
        r"prefers-reduced-motion: no-preference\)\s*\{\s*\[data-mode=desk\]:not\(\[data-embed\]\) \.hold-fill[^}]*\}",
        css).group(0)


# -- v0.12.2 Task 7 (G7): the card dock, the exact face and the confirm sheet's actions ---------------------------

def test_phone_card_dock_84():
    """G7.1: the note input and its label sit above the `.other` row, not in the card dock; the dock holds Talk +
    Answer only and is 84 px (8 + 64 Talk + 12), was 144 with the note's line."""
    desk = _desk_template()
    dock = desk[desk.index('class="other dock"'):]
    dock = dock[:dock.index("</div>")]
    assert 'id="answer-text"' not in dock and 'for="answer-text"' not in dock
    assert re.findall(r'<(?:button|input|label|select|textarea)\b[^>]*\bid="([^"]+)"', dock) == ["talk-answer", "answer-btn"]
    assert desk.index('id="answer-text"') < desk.index('class="other dock"')
    assert desk.index('for="answer-text"') < desk.index('id="answer-text"')
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    body = _rule(css, "[data-mode=phone] .dock")
    assert re.search(r"padding:\s*var\(--sp-2\) 0 calc\(var\(--sp-3\) \+ env\(safe-area-inset-bottom\)\)", body)
    assert _px(_rule(css, "[data-mode=phone] .dock .talk"), "height") == 64      # 8 + 64 + 12 = 84
    assert "[data-mode=phone] .answer-note input" in css                          # the note keeps its phone look


def test_phone_exact_30dvh():
    """G7.2: the phone's exact face is capped at 30dvh (the base 24rem stays for the desk)."""
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    assert "max-height: 30dvh" in _rule(css, "[data-mode=phone] pre.exact")
    assert "max-height: 24rem" in _rule(CLIENT.with_name("card.css").read_text(encoding="utf-8"), "pre.exact")


def test_phone_confirm_actions_sticky():
    """G7.3: Back / Confirm stay at the sheet's foot while a long payload scrolls (the sheet itself is the scroller,
    the payload gets none, so the swipe-down guard's `box.scrollTop` still reads the sheet)."""
    css = CLIENT.with_name("desk.css").read_text(encoding="utf-8")
    body = _rule(css, "[data-mode=phone] .confirm-actions")
    assert "position: sticky" in body and re.search(r"bottom:\s*0", body)
    assert "background: var(--surface)" in body
    assert "margin: 0 -16px" in body and "env(safe-area-inset-bottom)" in body
    # the payload never scrolls on its own: no rule naming .confirm-payload sets overflow / overflow-x / overflow-y
    # (overflow-wrap is wrapping, not scrolling)
    payload = [body for sels, body in re.findall(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", css, flags=re.S))
               if ".confirm-payload" in sels]
    assert payload, ".confirm-payload"
    assert not any(re.search(r"(?:^|[;\s])overflow(?:-[xy])?\s*:", body) for body in payload), payload


# -- v0.14.5: live pill, one-tap row buttons, notices fold, edge guard ---------------------------------------------

@functools.cache
def _ux0145_run() -> dict:
    return _run("phone_ux0145.mjs", DESK)


UX0145_CASES = ("pill_live", "notices_fold", "notices_not_counted", "notices_open_rows", "row_act_only_eligible",
                "row_act_holds_and_undo", "seen_all_bulk", "edge_swipe_ignored", "pill_reconnecting_offline",
                "pill_tap_refreshes", "foot_names_build", "empty_list_draws", "no_unhandled_errors")


@pytest.mark.parametrize("case", UX0145_CASES)
def test_phone_ux0145(case):
    """v0.14.5: the pill says Live (seconds since the box was heard), Reconnecting, Offline (the list washed, the row
    buttons off) and a tap reloads; acknowledge-only flags fold under the decisions as Notices, out of the "need
    you" count, with "Seen all" as one bulk hold; a row a swipe may answer (not major) has a real button that holds
    the recommended answer with Undo; card-only rows say "confirm on the card"; an edge swipe is ignored."""
    r = _ux0145_run()
    assert set(r["cases"]) == set(UX0145_CASES)
    assert r["cases"][case] is True, r["detail"]


def test_phone_ux0145_template():
    """v0.14.5: the pill sits in the header bar; the glance bar and its panel (with the live strip) sit above the
    list; the foot line sits in the list tools; the edge guard and the shared bulk hold are in desk.js."""
    page = _desk_template()
    top = page[page.index('<header class="top">'):page.index("</header>")]
    assert 'id="live-pill"' in top
    assert page.index('id="glance"') < page.index('id="glance-panel"') < page.index('id="live-strip"') \
        < page.index('id="phone-list"')
    assert 'id="foot-status"' in page[page.index('id="list-tools"'):]
    desk = DESK.read_text(encoding="utf-8")
    assert "x < EDGE_PX || x > (window.innerWidth || 9999) - EDGE_PX" in desk
    assert desk.count('{ action: "answer", items: eligible.map(') == 1   # bulkAnswer and seenAll share postBulkHold
    card = CLIENT.with_name("card.js").read_text(encoding="utf-8")
    assert 'age.setAttribute("data-stamp"' in card   # the ages tick in place every 30 s


# -- v0.14.6: new-version bar, quiet recovery from a box restart --------------------------------------------------------

@functools.cache
def _polish0146_run() -> dict:
    return _run("phone_polish0146.mjs", DESK)


POLISH0146_CASES = ("storage_kept", "version_same_no_bar", "restart_never_offline", "restart_back_live_no_tap",
                    "version_change_shows_bar", "reload_waits_for_sw", "soft_fail_quiet_then_live",
                    "tap_failure_is_visible", "reload_without_sw", "desk_error_not_quiet", "quiet_retry_ends",
                    "no_unhandled_errors")


@pytest.mark.parametrize("case", POLISH0146_CASES)
def test_phone_polish0146(case):
    """v0.14.6: a deploy under an open phone page reads "Reconnecting…" (never Offline), the wiped session re-hellos
    with the stored token and the list is Live again with no tap; the new build shows "New version <v> · Reload",
    which waits for the new service worker before reloading; a failed automatic load right after the box was heard
    stays quiet and retries, a failed tap says Offline; the page asks to keep its storage (the pairing token)."""
    r = _polish0146_run()
    assert set(r["cases"]) == set(POLISH0146_CASES)
    assert r["cases"][case] is True, r["detail"]


def test_update_bar_template():
    """v0.14.6: the update bar is in the desk view (desk and phone), outside the header, hidden until needed."""
    page = _desk_template()
    assert 'id="update-bar"' in page and 'id="update-reload"' in page and 'id="update-text"' in page
    assert page.index("</header>") < page.index('id="update-bar"') < page.index('<main class="work">')
    bar = page[page.index('id="update-bar"'):]
    assert bar[:bar.index(">")].rstrip().endswith("hidden")
