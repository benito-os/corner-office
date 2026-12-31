"""tv.js (the TV view, ported from Dragon dragon/web/app.js) under node with a fake DOM, a fake event stream
and a fetch recorder (skips without node).

The Dragon cases keep their assertions; each comes from the Dragon test named in its docstring
(an earlier version). APP is now dragonos/desk/web/tv.js.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).parent
JS = HERE / "js"
WEB = HERE.parents[1] / "dragonos" / "desk" / "web"
APP = WEB / "tv.js"
NODE = shutil.which("node")

needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def node_json(script: str, *extra: str) -> dict:
    out = subprocess.run([NODE, str(JS / script), str(APP), *extra], capture_output=True, text=True,
                         encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


# --- Dragon client cases (node) -------------------------------------------------------------------------------


@needs_node
def test_client_session_hidden_audio_phrase_and_locks():
    """From Dragon tests/test_final.py."""
    r = node_json("session.mjs")
    assert r["starsBeforeFirst"] == 0 and r["starsBeforeSecond"] == 0   # I6: no star before every utterance
    assert r["starsAfterBlack"] == 1                                     # a real session end still re-stars
    assert r["decodedVisible"] == 1 and r["decodedHidden"] == 0          # I5: hidden page: no sound
    assert r["captionHidden"] == "New from the laptop: needs permission."
    # Plan 5c: numbered chips, no phrase (the server's hint says it), the recommended one starred, then
    # an unnumbered "details" chip that is never locked
    assert r["chipText"] == ["1 · Approve ★", "2 · Reject", "3 · Hold", "details"]
    assert r["chipLocks"] == [True, False, True, False]                  # M2 (missing flag = locked)
    assert r["detailsAction"] == ["", "", "", "details"]
    assert r["hiddenSeen"] == 0                                          # N1: hidden page: no seen_end
    assert r["visibleSeen"] == [{"type": "seen_end", "shown_id": "hid", "show_seq": 5}]  # ...until visible


@needs_node
def test_client_keeps_the_session_on_clear_live():
    """From Dragon tests/test_clear_relay.py. N-B1: clear{live:true} keeps sessionLive (no extra star before
    the next utterance); live false or missing drops it."""
    assert node_json("clear_session.mjs") == {
        "liveStars": 0, "deadStars": 1, "missingStars": 1, "screen": "clear"}


@needs_node
def test_client_drops_session_on_socket_close():
    """From Dragon tests/test_ux9_session_open.py (the stream stands in for the socket)."""
    assert node_json("reconnect_session.mjs") == {"liveStars": 0, "afterReconnectStars": 1}


@needs_node
def test_client_labels_and_idle():
    """From Dragon tests/test_ux10_reopen.py."""
    r = node_json("labels_idle.mjs")
    # Plan 5c: the quiet header comes from question.meta (series -> "<source_label> · i of n" counted among
    # queue items with the same label; laptop -> Claude Code · session · age; else project · kind · age)
    assert r["labels"] == {"NOVA-b": "Nova · 2 of 3", "OPS-7": "Ops Seven · approval · 3 h",
                           "lq_1": "Claude Code · garden-ops · now"}
    for id_, text in r["labels"].items():
        assert "nonce" not in text and "fresh session" not in text and id_ not in text
    assert r["at61"] == {"wiped": 0, "screen": "pending"}
    assert r["at181"] == {"wiped": 1, "screen": "mark"}


@needs_node
def test_client_help_card():
    """From Dragon tests/test_ux11_help.py."""
    r = node_json("help_card.mjs")
    assert "help" in r["hint"] and "explain" not in r["hint"]
    assert r["shown"] == {"on": True, "helping": True, "lines": ["a", "b"]}
    assert r["afterKey"] == {"on": False, "sentOnKey": 0}  # the key only closed the card
    assert r["afterQuestion"] is False


@needs_node
def test_client_scrolls_long_cards_and_reports_seen_end_once():
    """From Dragon tests/test_scroll.py."""
    r = node_json("scroll.mjs")
    assert r["lockedChips"] == [True, False] and r["moreOn"] is True    # "Allow (read to end)", fade on
    assert r["topBeforeStart"] == 0 and r["seenBefore"] == 0           # 2 s pause first
    assert 70 <= r["afterTwoSeconds"] <= 90                            # ~40 px/s
    assert r["afterRight"] == r["afterTwoSeconds"] + 240               # RIGHT scrolls down
    assert r["duringPause"] == r["afterRight"]                         # auto-scroll pauses after a key
    assert r["afterLeft"] == r["afterTwoSeconds"]                      # LEFT scrolls up
    assert r["afterSpokenDown"] == r["afterRight"]                     # scroll{down} from "scroll down"
    assert r["end"] >= 596
    assert r["seen"] == [{"type": "seen_end", "shown_id": "q1", "show_seq": 7}]
    assert r["seenCountLater"] == 1                                    # once
    assert r["unlockedChips"] == [False, False] and r["moreAtEnd"] is False
    assert r["reshowSeen"] == {"type": "seen_end", "shown_id": "q1", "show_seq": 9} and r["reshowTop"] >= 596
    assert r["shortSeen"] == [{"type": "seen_end", "shown_id": "q2", "show_seq": 12}]  # fits: at once


@needs_node
def test_client_round1_late_images_hidden_states_idle_and_cache():
    """From Dragon tests/test_scroll.py."""
    r = node_json("scroll_fix.mjs")
    assert r["imgSeenBeforeLoad"] == 0 and r["imgSeenRightAfterLoad"] == 0   # C1: unread until it loads
    assert r["imgSeenAfterScroll"] == ["img1"]                              # then scrolled to the end
    assert r["imgErrorSeen"] == ["img2"]                                    # a failed image is final
    assert r["hiddenMoved"] is False and r["hiddenSeen"] == 0               # I1: no scrolling on the mark
    assert r["reshowAfterMarkSeen"] == 0 and r["reshowAfterMarkTop"] == 0   # the re-show starts over
    assert r["longWiped"] == 0 and r["longScrolling"] >= 9                  # I2: 4000 px read hands-free
    assert r["longSeen"] == 1 and r["longScreen"] == "pending"
    assert r["rightAtEndSelected"] == 0                                     # M6: RIGHT at the end -> chips
    assert r["cacheSeen"] == {"type": "seen_end", "shown_id": "long", "show_seq": 8}  # M2: cache
    assert r["cacheLocks"] == [False, False]
    assert r["askLocks"] == [True, False]                                   # M1: default locked
    assert r["fixLocks"] == [True, False]
    assert r["cachedImageSeen"] == ["cached"]                               # R1-4: cached image settles
    assert r["newDigestSeen"] == 0 and r["newDigestLocks"] == [True, False]  # R1-3: digest keys the cache
    assert r["posterLocks"] == [True, True]                                 # R1-2: ask chips all locked


@needs_node
def test_client_reduced_motion_never_auto_scrolls_but_keys_unlock():
    """From Dragon tests/test_scroll.py."""
    r = node_json("scroll_fix.mjs", "reduced")
    assert r["reducedTop"] == 0 and r["reducedSeenBefore"] == 0
    assert r["reducedSeenAfterKeys"] == [{"type": "seen_end", "shown_id": "r1", "show_seq": 1}]


# --- Dragon source checks on the page ----------------------------------------------------------------------


def _js() -> str:
    return APP.read_text(encoding="utf-8")


def test_client_uses_the_server_label():
    """From Dragon tests/test_clear_relay.py."""
    js = _js()
    assert "it.label" in js and '"clear"' in js


def test_client_shows_busy_refusals():
    """From Dragon tests/test_hardening.py."""
    js = _js()
    i = js.index('case "error":')
    assert 'msg.reason === "busy"' in js[i:i + 200] and "banner(" in js[i:i + 200]


def test_option_locks_come_from_the_server():
    """From Dragon tests/test_final.py (the page half of test_option_locked_single_source)."""
    js = _js()
    assert "NEVER_LOCKED" not in js and "deny_only" not in js and "opt.locked" in js


def test_press_star_copy_is_gone():
    """From Dragon tests/test_ux9_session_open.py (the page half)."""
    assert "Press star first" not in _js()


def test_no_phone_in_copy():
    """From Dragon tests/test_ux2_card_only.py (the page half)."""
    assert "goes to your phone" not in _js()


# --- the port onto client.js -------------------------------------------------------------------------------


@needs_node
def test_tv_transport():
    r = node_json("tv_transport.mjs")
    assert r["firstPost"] == "/api/hello"
    assert r["helloBody"] == {"token": "tok-9", "device": "tv", "mode": "tv"}
    assert r["replaced"] == ["/?mode=tv"] and r["searchAfter"] == "?mode=tv"   # the token leaves the URL
    assert r["starBeforeOpen"] == 0                                    # queued until the stream is open
    assert r["starsAfterOpen"] == [{"action": "star"}] and r["starAfterHello"]  # then sent, once
    assert r["seen"] == [{"shown_id": "q1", "show_seq": 3}]
    assert r["utterance"] == [{"text": "ship it 1", "shown_id": "q1", "show_seq": 3}]
    assert r["utteranceLowerSeq"] == {"text": "ship it 2", "shown_id": "q1", "show_seq": 1}
    assert r["wantsOk"] is True
    assert r["choose"] == [{"item_id": "q1", "option_id": "approve"}]
    assert r["audio"][0] == {"pcm16_b64": "AAAA", "rate": 16000, "shown_id": "q1", "show_seq": 1}
    assert r["audio"][1]["rate"] == 16000
    assert r["bannerOnBusy"] == "One moment — say that again"
    assert r["utteranceNothingShown"] == {"text": "anything", "shown_id": None, "show_seq": None}
    assert r["dragonKeys"] == ["onKey", "onMicAudio", "onMicState", "onMicText", "state", "wantsOk"]
    assert r["stateKeys"] == sorted(["screen", "zoomed", "question", "selected", "wantsOk", "connected",
                                     "speaking", "micActive", "caption", "queue", "current", "banner",
                                     "undoable"])   # Hearth B3 (T2 conversion): undoable added
    assert r["connected"] is True
    assert r["sentTypes"] == ["audio", "choose", "control", "seen_end", "utterance"]


@needs_node
def test_tv_rehello_after_the_stream_closes():
    """Review Focus 3, page side: CLOSED stream -> hello with the kept token -> stream reopened."""
    r = node_json("tv_rehello.mjs")
    assert r["launch"] == ["/api/hello", "/api/control", "/api/hello", "/api/control"]  # 401: once more
    assert r["searchAfter"] == "?mode=tv"
    assert r["offline"] is True and r["early"] is False
    assert r["rehello"] == [{"path": "/api/hello", "body": {"token": "tok-7", "device": "tv", "mode": "tv"}}]
    assert r["reopened"] is True
    assert r["offlineAfter"] is False and r["connected"] is True


@needs_node
def test_tv_layout_regular_and_quiet():
    r = node_json("tv_layout.mjs")
    assert r["zoomNoCard"] == ["regular"]
    assert r["iframe"] == {"src": "/?mode=desk&embed=tv", "id": "regular"} and r["stageHidden"] is True
    assert r["scrolls"] == [[0, 240], [0, -240]] and r["upDownControls"] == []
    assert r["leaveControls"] == ["quiet", "quiet", "quiet"]
    assert r["screenInRegular"] == "black" and r["iframes"] == 1
    assert r["iframeAfterQuiet"] is True and r["stageHiddenAfterQuiet"] is False
    assert r["zoomWithCard"] == ["zoom"] and r["zoomed"] is True


def test_tv_keeps_the_token_in_memory_only():
    js = _js()
    for needle in ("localStorage", "sessionStorage", "document.cookie", "WebSocket"):
        assert needle not in js
    assert 'history.replaceState(null, "", "/?mode=tv")' in js


@needs_node
def test_tv_labels_lane_prompts():
    """Plan 4c Task 4: a lane prompt is labelled as a lane, a laptop item as Claude Code. Neither label
    carries the question's nonce. Plan 5c: the words come from question.meta (source_label "lane")."""
    r = node_json("tv_lane_label.mjs")
    assert r["labels"] == {"lane:T-1:p1": "Lane · dragonos · permission", "lane:T-1:q1": "Lane · dragonos · ask",
                           "lq_1": "Claude Code · garden-ops · 2 min"}
    for text in r["labels"].values():
        assert "0123456789abcdef" not in text and "2026-10-29" not in text


@needs_node
def test_card_rubric_block():
    """v0.12.0 D3: the TV shows the rubric count only, in the where-line meta."""
    r = node_json("tv_rubric.mjs")
    assert r["withRubric"] == "P · task · 3 h · 1 of 2 met"
    assert r["without"] == "P · task · 3 h"


@needs_node
def test_card_images_on_the_tv():
    """v0.16.0: meta.images take the dragon's place (#tv-images): same-origin tiles, label · caption; none: dragon back."""
    r = node_json("tv_images.mjs")
    s = r["shown"]
    assert s["hidden"] is False and s["withImages"] is True and s["artifact"] == 0
    assert s["wrap"] == "card-images n2" and s["n"] == 2
    assert s["srcs"] == ["http://tv/api/images/" + "a" * 64 + ".svg", "http://tv/api/images/" + "b" * 64 + ".png"]
    assert s["alts"] == ["Draft kite", "Sample"]
    assert s["caps"] == ["Draft · standard", "Source · Sample 1"]
    assert s["sizes"] == [[512, 512], [129, 62]]
    # a card with its own artifact keeps it, its images beside it
    assert r["withArtifact"]["artifact"] == 1 and r["withArtifact"]["images"] == 1
    assert r["plain"] == {"hidden": True, "withImages": False}

@needs_node
def test_tv_drops_audio_when_server_says_off():
    """hello says audio false: no POST /api/audio; onMicText still posts /api/utterance."""
    r = node_json("tv_audio_off.mjs")
    assert r["posts"] == ["/api/utterance"]
    # final review F6: the dropped frame still ends the mic state (no TV stuck "listening")
    assert r["listening"] is True and r["afterAudio"] is False


# --- Plan 5c Task 6: the card on the TV -------------------------------------------------------------------


@needs_node
def test_tv_card_title_once_hint_and_details():
    r = node_json("tv_card.mjs")
    assert r["title"] == "Order the blue paint?" and r["titleCount"] == 1   # once on the payload
    assert r["body"] == "Past its deadline, so hold applies until you answer." and r["bodyWhy"] is True
    assert r["hint"] == 'say "ship it" and the number · "later" puts it away · "help"'
    assert r["detailsPosts"] == [{"action": "details"}] and r["choosePosts"] == []
    assert r["detailsBody"] == "Item BIK-001\nIf silent: hold" and r["detailsClass"] is True
    assert r["emptyDetailsBody"] == r["detailsBody"]                       # empty text: nothing changes
    assert r["seenKept"] is True                                           # A1: details do not reset seen
    assert r["restoredBody"] == "Past its deadline, so hold applies until you answer."
    assert r["restoredClass"] is False
    assert r["noQuestionDetails"] == ""                                    # nothing on screen: ignored
    assert r["chooseFirst"] == [{"item_id": "q1", "option_id": "approve"}]  # OK on chip 1 still chooses


@needs_node
def test_tv_queue_rows_show_questions():
    r = node_json("tv_card.mjs")
    rows = r["rows"]
    assert len(rows) == 4 and all(len(t) <= 48 for t in rows)   # Hearth B6 (T2 conversion): was 6 rows
    assert rows[0] == "Order the blue paint?"
    assert rows[1].endswith("…") and rows[1].startswith("Claude Code wants to run git push origin")
    assert r["srcs"][:2] == ["OPS", "LAPTOP"]
    assert r["more"] == {"className": "more", "text": "and 5 more", "pill": True}  # was 3


# --- Hearth v0.11.0 Task 2: B1, the held strip, BACK = undo, the card-only line (ledger R4, R7) -----------------


@needs_node
def test_hearth_tv():
    r = node_json("tv_hearth.mjs")
    # b1_first_right_lands_on_recommended
    assert r["firstRight"] == {"selected": 1, "wantsOk": True}
    assert r["secondRight"] == 2
    assert r["noRecommended"] == 0
    assert r["leftFromNothing"] == r["chips"] - 1 == 3                  # LEFT from nothing: details, as today
    # ok_talks_until_focus
    assert r["okTalks"] is False and r["okTalksAgain"] is False
    # held_strip_and_undoable
    assert r["held"] == {"hidden": False, "text": "Done: Merge. Say 'undo' within 20 s", "undoable": True}
    assert r["heldLater"]["text"] == "Done: Merge. Say 'undo' within 15 s"
    assert r["heldLater"]["bar"].endswith("%") and 70 <= float(r["heldLater"]["bar"][:-1]) <= 76
    assert r["heldEnd"] == {"hidden": True, "undoable": False}
    assert r["heldShell"] == "Done: Merge. Press Back or say 'undo' within 20 s"
    assert r["heldOldShell"] == "Done: Merge. Say 'undo' within 20 s"
    # back_in_window_sends_undo
    assert r["backInWindow"]["sent"] == ["undo"] and r["backInWindow"]["screen"] != "black"
    # back_after_deadline_blanks (Review Focus 2)
    assert r["afterDeadline"] == {"undoable": False, "hidden": True}
    assert r["backAfter"] == {"sent": ["blank"], "screen": "black"}
    # regular_back_undoes_in_window / regular_back_after_window_quiets (zoom and blank still quiet)
    assert r["regularBackInWindow"] == [{"type": "control", "action": "undo"}]
    assert r["regularBackAfter"] == [{"type": "control", "action": "quiet"}]
    assert r["regularZoom"] == [{"type": "control", "action": "quiet"}]
    assert r["regularBlank"] == [{"type": "control", "action": "quiet"}]
    # blank_key_always_blanks
    assert r["blankInWindow"]["sent"] == ["blank"] and r["blankInWindow"]["screen"] == "black"
    # card_only_line
    assert r["cardOnly"] == r["line"]
    assert r["cardOnlySay"] == "Say it on your phone."
    assert r["laptop"] != r["line"] and r["laptopFresh"] == ""
    assert r["readNote"] is True
    # queue_four_rows
    assert r["queueRows"] == 4 and r["queueMore"] == ["and 2 more"]
    assert re.fullmatch(r"Nothing waiting\. \d\d:\d\d", r["clear"]), r["clear"]
    # where_line_and_pill (G2, fix round 1)
    assert r["whereCardOnly"] == [{"className": "g need", "text": ""},
                                  {"className": "where", "text": "Needs you, 1 of 4"},
                                  {"className": "pill card-only", "text": "Legal, card only"},
                                  {"className": "meta", "text": "Juniper · approval · 2 d"}]
    assert "K3QX" not in json.dumps(r["whereCardOnly"]) and "w1" not in json.dumps(r["whereCardOnly"])
    assert r["whereVoice"] == [{"className": "g need", "text": ""}, {"className": "where", "text": "Needs you, 2 of 4"},
                               {"className": "pill", "text": "Customer text"}]
    assert r["whereAfterQueue"] == "Needs you, 1 of 3"
    assert r["whereOffStrip"] == [{"className": "g need", "text": ""}, {"className": "where", "text": "Needs you"}]
    # drawn_dragon_default_raster_override
    assert r["art"] == {"svgShown": True, "markShown": True, "imgs": [], "artNext": None, "markNext": None}
    a = node_json("tv_hearth.mjs", "raster")["art"]
    assert a["svgShown"] is False and a["markShown"] is False
    assert {"className": "raster", "src": "/static/dragon-head.png", "hidden": False} in a["imgs"]
    assert a["artNext"] == a["markNext"] == "/static/dragon-head.png"     # the mark follows the head


def test_hearth_key_line_and_state_copy():
    """The key legend is client text (R7); the held, card-only and clear copy are the brief's words."""
    page = (WEB / "index.html").read_text(encoding="utf-8")
    assert '<p id="keys">◀ ▶ move · OK choose · ▲ ▼ other cards</p>' in page
    js = _js()
    for needle in ("Press Back or say 'undo' within", "Say 'undo' within", "/DragonShell\\/(\\d+)\\.(\\d+)/",
                   "This one needs your card, not your voice. Choose here, then confirm the exact words on your "
                   "phone or desk.", "Nothing waiting. "):
        assert needle in js, needle


def test_tv_page_has_no_html_injection_and_no_phrase_in_chips():
    js = _js()
    for needle in ("innerHTML", "outerHTML", "insertAdjacentHTML", "phraseFor", "fresh session", "nonce "):
        assert needle not in js, needle
