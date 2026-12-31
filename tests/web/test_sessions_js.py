"""v0.13.0 Task 18: the phone's Sessions group and the session rows in Needs you, under node (skips without it)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).parent
WEB = HERE.parents[1] / "dragonos" / "desk" / "web"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _home_digest(shas: list[str]) -> str:
    """R-S2: serve's ``session_routes.home_digest`` of a card whose files carry ``shas`` (the page mirrors it)."""
    from dragonos.desk.session_routes import home_digest
    return home_digest({"files": [{"path": f"f{i}", "sha256": s} for i, s in enumerate(shas)]})


def _run(script: str, target: str) -> dict:
    out = subprocess.run([NODE, str(HERE / "js" / script), str(WEB / target)], capture_output=True, text=True,
                         timeout=30, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def lst() -> dict:
    return _run("sessions_list.mjs", "sessions.js")


def test_group_order_and_headings(lst):
    # B-6: one list with a Sessions group (not tabs): Dragon pinned first, then live, then recent, then More
    assert [f["sid"] for f in lst["facts"]] == ["S-0", "S-2", "S-3", "", "S-9"]
    assert lst["facts"][0]["pinned"] and lst["facts"][0]["meta"] == "box · idle"
    assert lst["facts"][0]["last"] == "Morning brief is up."
    assert lst["subs"] == ["Live", "Recent"]
    assert lst["heading"] == "Sessions5"
    assert lst["moreBtn"] == ["More (4)"]
    assert lst["memory"] == ["memory: 1 conflict kept"]
    assert lst["emptyRows"] == 0 and lst["emptyMemory"] == 0


def test_row_facts(lst):
    f = {x["sid"]: x for x in lst["facts"]}
    assert f["S-2"]["waits"] and f["S-2"]["badge"] == ["OPS-90"]
    assert f["S-2"]["meta"] == "box · pebble · auto · asks"
    assert not f["S-3"]["waits"] and f["S-3"]["last"] == "waiting for the laptop"
    assert f["S-3"]["meta"].startswith("laptop") and f["S-3"]["meta"].endswith("waiting for the laptop")
    assert f[""]["badge"] == ["OPS-12"]   # an item lane: no sid, the task badge


def test_tap_opens_and_new_session(lst):
    assert lst["opened"][:2] == ["S-2", "OPS-12"] and lst["newed"] == 1


def test_needs_you_rows_merge_and_answer(lst):
    # newest card first; the card without a stamp keeps its place after the stamped ones
    assert lst["merged"] == ["S-6", "S-5", "S-7", "OPS-12", "S-4", "S-8"]
    chips = [n["chips"] for n in lst["needFacts"]]
    assert chips == [["8080", "9090"], ["Allow", "Deny"], [], [], ["Record all", "Record none"], []]
    assert lst["needFacts"][0]["q"] == "Which port?"
    assert lst["answers"] == [["S-6", {"prompt_id": "c6", "option": "8080"}],
                              ["S-4", {"card": "record", "option": "record_all"}]]
    assert lst["opened"][-1] == "need:S-6"


def test_session_hash(lst):
    assert lst["hash"] == ["S-3", None, None]


@pytest.fixture(scope="module")
def phone() -> dict:
    return _run("sessions_phone.mjs", "desk.js")


def test_phone_list_composes_items_then_session_rows(phone):
    # B-6: no tabs: the band holds the items first, then the session rows; the Sessions group is in the one list
    f = phone["first"]
    assert f["band"] == [{"id": "OPS-1", "sid": None}, {"id": None, "sid": "S-2"}]
    # v0.14.5: the Dragon is a button on the glance bar above the list (never depends on scroll); the band leads
    assert f["sections"][0] == "needs-band"
    assert "sessions-group" in f["sections"][1]
    assert f["strip"] == "Dragonidle now›"
    # the hosts and the orchestrator wrap in the glance panel and the foot line (with the build), never cut
    assert f["hosts"] == "box sessions off · laptop asleep · orchestrator now"
    assert f["foot"].startswith("DragonOS") and f["foot"].endswith("box sessions off · laptop asleep · orchestrator now")
    # the header and the band heading come from one count: OPS-1 (item) + S-2 (session card); OPS-1's lane prompt dedups
    assert f["status"] == "2 need you · box sessions off · laptop asleep · orchestrator now"
    assert "Dragon" in f["sessionsText"] and "memory: 1 conflict kept" in f["sessionsText"]
    assert f["hits"] >= 2   # both session routes were read


def test_phone_strip_follows_status_dragon_offline(phone):
    """Final review I-3: the phone's strip reads ``/api/status`` ``dragon.offline`` on each load."""
    assert phone["offline"]["off"] == {"cls": "gl-btn gl-dragon offline", "text": "Dragonoffline now›"}
    assert phone["offline"]["back"] == {"cls": "gl-btn gl-dragon", "text": "Dragonidle now›"}


def test_hash_opens_the_thread_and_frames_reread(phone):
    # Task 19 conversion: the real thread screen opened S-3 (watched, read, shown) instead of a test opener
    assert phone["first"]["threads"] == ["S-3"] and phone["first"]["threadRead"]
    assert phone["first"]["screen"] == "thread"
    assert [r["sid"] for r in phone["afterFrame"]] == [None, "S-2", "S-4"]   # the record card came with no state frame
    assert [p for p in phone["posts"] if p[0] not in ("/api/hello", "/api/sessions/S-3/watch")] == [
        ["/api/sessions/S-2/reply", {"prompt_id": "p1", "option": "allow"}]]


def test_phone_new_session_sheet_and_task_mode_chip(phone):
    s = phone["sheet"]
    assert s["shown"] and s["closed"] and s["threads"][-1] == "S-9" and s["sends"] == 0
    assert s["start"] == [["/api/sessions", {"host": "box", "folder": "pebble", "name": "pebble", "mode": "auto",
                                             "new_folder": True}]]
    assert phone["mode"]["chips"] == ["ask", "auto"]
    assert phone["mode"]["posts"] == [["/api/items/OPS-1/mode", {"mode": "auto"}]]


# -- Task 19: the thread, the new-session sheet, the task mode chip -------------------------------------------
@pytest.fixture(scope="module")
def thread() -> dict:
    return _run("sessions_thread.mjs", "sessions.js")


def test_thread_opens_watched_and_rendered(thread):
    o = thread["open"]
    assert o["watch"] == ["/api/sessions/S-1/watch"] and o["gets"] == ["/api/sessions/S-1"]
    assert [(e["cls"], e["text"]) for e in o["log"]] == [
        ("msg me", "Make me a small phone game."), ("msg dr", "Plan: a canvas game."), ("tool", "▸ Write index.html")]
    assert o["name"] == "Pebble game" and o["where"] == "box · auto ▾" and o["stop"] and o["focused"] == 1


def test_thread_deltas_stream_then_text_replaces(thread):
    s = thread["stream"]
    assert s["streaming"][-1] == {"cls": "msg dr live", "text": "Hello", "cursor": 1}
    assert s["after"][-1] == {"cls": "msg dr", "text": "Hello world.", "cursor": 0}
    assert len(s["after"]) == 4


def test_thread_reconnect_replays_after_and_partial_without_duplicates(thread):
    r = thread["reconnect"]
    assert r["gets"] == ["/api/sessions/S-1?after=5"] and r["rewatch"] == ["/api/sessions/S-1/watch"]
    assert r["replay"][-1] == {"cls": "msg dr live", "text": "Partial so far", "cursor": 1}
    assert len(r["replay"]) == 5
    assert [e["text"] for e in r["after"]].count("Partial so far!") == 1 and len(r["after"]) == 5
    assert r["after"][-1]["cursor"] == 0


def test_thread_tool_line(thread):
    assert thread["tool"][-1] == "▸ Bash {'command': 'git push'} · ok"


def test_thread_card_inline_and_question_chips(thread):
    c = thread["card"]
    assert c["shown"] and "gh repo create x" in c["text"] and c["cleared"]
    assert c["posts"] == [["/api/sessions/S-1/reply", {"prompt_id": "c1", "option": "allow"}]]
    q = thread["question"]
    assert q["chips"] == ["Pebble Run", "Log Hop"]
    assert q["posts"] == [["/api/sessions/S-1/reply", {"prompt_id": "q1", "option": "Log Hop"}]]


def test_thread_card_only_opens_the_confirm_sheet(thread):
    c = thread["confirm"]
    assert c["before"] and c["shown"] and c["hiddenAfter"]
    assert "This is exactly what will happen:" in c["text"] and 'allow: Bash {"command": "git push"}' in c["text"]
    assert c["digest"][:12] in c["text"]
    # Task 8 (H4): confirm sheet shows confirm_text (not payload), the text it hashes, on the 409 path too
    assert "session permission card c2" in c["text"] and "PAYLOAD-ONLY" not in c["text"]
    assert c["posts"] == [["/api/sessions/S-1/reply", {"prompt_id": "c2", "option": "allow"}],
                          ["/api/sessions/S-1/reply", {"prompt_id": "c2", "option": "allow", "confirm": c["digest"]}]]


def test_thread_dragon_confirm_frame_opens_the_sheet_for_that_card(thread):
    """F-6: Dragon's card-only confirm frame (``ref`` + ``digest``) never becomes Dragon's own card; it opens the
    confirm sheet, whose Confirm answers the named item (``/answer``) or session (``/reply``) with the digest."""
    d = thread["dragon"]
    assert d["cards"] == 0 and d["shown"] and "yes: merge the branch" in d["text"] and d["digest"][:12] in d["text"]
    assert "OPS-7" in d["line"]
    assert d["itemPosts"] == [["/api/items/OPS-7/answer", {"option_id": "yes", "updated": "2026-11-08T01:00:00Z",
                                                          "confirm": d["digest"]}]]
    assert d["hiddenAfter"]
    assert d["sessionCards"] == 0 and d["sessionShown"]
    assert d["sessionPosts"] == [["/api/sessions/S-2/reply", {"prompt_id": "p9", "option": "allow",
                                                             "confirm": d["sessionDigest"]}]]


def test_thread_confirm_opens_only_with_confirm_true(thread):
    """Task 8 (H4, S-4): only serve's own confirm frame (``confirm: true``) opens the sheet; ``ref`` + ``digest``
    alone (a forged host card) does not."""
    assert thread["dragon"]["shown"] and thread["dragon"]["sessionShown"]
    assert thread["forged"] == {"shown": False, "posts": []}


def test_thread_confirm_sheet_shows_confirm_text(thread):
    """Task 8 (H4): the sheet shows exactly ``confirm_text`` (what the digest covers), never ``payload``."""
    d = thread["dragon"]
    assert "Merge OPS-7?" in d["text"] and "PAYLOAD-ONLY" not in d["text"]
    assert "session permission card p9" in d["sessionText"] and "PAYLOAD-ONLY" not in d["sessionText"]


def test_thread_done_row(thread):
    d = thread["done"]
    assert d["free"] == ["Keep talking", "Make it a task", "Close"] and d["focused"] == 1 and not d["stop"]
    assert thread["pinned"] == ["Keep talking"] and not thread["pinnedClose"]
    assert thread["attached"]["chips"] == ["Keep talking"] and thread["attached"]["badge"] == "OPS-90"


def test_thread_ring_mode_stop(thread):
    assert thread["ring"] == {"posts": [["/api/sessions/S-1/ring", {"on": True}]], "pressed": "true"}
    m = thread["mode"]
    assert m["open"] and m["chips"] == ["auto", "ask", "bypass"]
    assert m["posts"] == [["/api/sessions/S-1/mode", {"mode": "ask"}]] and m["where"] == "box · ask ▾"
    assert thread["stopPosts"] == [["/api/sessions/S-1/stop", {}]]


def test_thread_compose_and_talk_never_send(thread):
    s = thread["send"]
    assert s["posts"] == [["/api/sessions/S-1/send", {"text": "Make the logs faster."}]] and s["field"] == ""
    assert s["owner"] == ["Make me a small phone game.", "Make the logs faster."]   # replay adopts, no duplicate
    assert s["doneGone"] and s["stop"]
    t = thread["talk"]
    assert t["mic"] and t["field"] == "call it pebble run" and t["posts"] == []


def test_thread_leave_unwatches(thread):
    assert thread["leave"] == {"posts": [["/api/sessions/S-1/unwatch", {}]], "backs": 1}


def test_thread_end_cards(thread):
    e = thread["end"]
    assert e["cards"] == 2 and e["reopen"] and e["composeHidden"] and e["diff"] == ["+one", "-two"]
    assert e["toggled"] == ["true", "true"]
    assert e["posts"] == [
        ["/api/sessions/S-7/reply", {"card": "record", "option": "record_all", "skip": ["items-0"],
                                     "revert": ["memory/games.md"]}],
        ["/api/sessions/S-7/reply", {"card": "home-change", "card_id": "home-change-S-7",   # R-S2: names the card
                                     "digest": _home_digest(["b" * 64, "a" * 64]),
                                     "accept": ["skills/a.md"], "decline": ["skills/b.md"]}]]
    assert thread["change"] and all(g.startswith("/api/sessions/S-7") for g in thread["change"])
    assert thread["changed"] >= 2


def test_thread_cut_home_card_declines_only(thread):
    # harden H5 (S-8): a cut diff cannot be reviewed on the phone: Decline only, every file declined
    c = thread["cut"]
    assert c["buttons"] == ["Decline"]
    assert "too large to review on the phone: decline, or review on the laptop" in c["text"]
    assert c["posts"] == [["/api/sessions/S-11/reply", {"card": "home-change", "card_id": "home-change-S-11-1",
                                                         "digest": _home_digest(["", ""]), "accept": [],
                                                         "decline": ["skills/big.md", "skills/c.md"]}]]
    # fix r1: the cut line's suffix and a binary diff count as cut without the flag; a plain diff does not
    assert thread["cutBy"] == [["Decline"], ["Decline"], ["Accept", "Decline", "Answer"]]


def test_thread_guarded_home_card_offers_no_accept(thread):
    # Hubs build Phase 8: agents/ changes only in the Claude home repo: an agents-only card is Decline only, with the
    # card's own note; in a mixed card the agents file has Decline alone
    g = thread["guarded"]
    assert g["buttons"] == ["Decline"] and "a guarded path; it changes only in the Claude home repo" in g["text"]
    assert thread["mixed"] == ["Decline", "Accept", "Decline", "Answer"]



def test_thread_reads_an_entry_with_no_frame(thread):
    # fix round 1 (I-1): a frame past a hole reads ?after=<floor>; the note is drawn once, before the text
    g = thread["gap"]
    assert g["gets"] == ["/api/sessions/S-5?after=2"]
    assert g["log"] == ["Go.", "On it.", "phone: allow · confirm: abcdef012345", "Pushed."]


def test_thread_late_read_draws_everything_once_in_order(thread):
    r = thread["race"]
    assert r["gets"][0] == "/api/sessions/S-5?after=4"
    assert r["log"] == ["Go.", "On it.", "phone: allow · confirm: abcdef012345", "Pushed.", "Again.",
                        "From the desk.", "Both done."]
    assert thread["replay"] == r["log"] + ["Again."]

@pytest.fixture(scope="module")
def sheet() -> dict:
    return _run("sessions_sheet.mjs", "sessions.js")


def test_sheet_defaults_box_auto(sheet):
    f = sheet["first"]
    assert [w["on"] for w in f["where"]] == [True, False]
    assert f["where"][0]["text"] == "Boxalways on · 1.1 GB free"
    assert f["where"][1]["label"] == "Laptop asleep · starts when it wakes"
    assert f["modes"] == [{"text": "auto", "on": True}, {"text": "ask every time", "on": False},
                          {"text": "bypass", "on": False}]
    # H7 conversion: New folder… is last; the sheet opens on the host's most recent folder (the live pebble-run)
    assert [x["text"] for x in f["folders"]] == ["DragonOS", "pebble-run", "nova", "New folder…"]
    assert f["folders"][1]["on"] and not f["start"] and sheet["firstName"] == "pebble-run"
    assert sheet["newFirst"] == {"start": True, "why": "Pick a folder or name a new one"}   # Start waits for a name
    assert f["sync"] == "Memory, CLAUDE.md map and skills sync first (last pull 06:40)"


def test_sheet_shows_free_and_last_pull_from_hosts(sheet):
    """Harden K-1: the Where line's free figure and the sync line's last pull come from ``status.hosts.<role>``
    (the chosen host's); ``sessions.last_pull`` is no longer read."""
    assert sheet["first"]["where"][0]["text"] == "Boxalways on · 1.1 GB free"
    assert sheet["first"]["sync"] == "Memory, CLAUDE.md map and skills sync first (last pull 06:40)"
    assert sheet["laptop"]["sync"] == "Memory, CLAUDE.md map and skills sync first (last pull 21:05)"
    assert sheet["boxAgain"]["sync"] == "Memory, CLAUDE.md map and skills sync first (last pull 06:40)"
    assert sheet["badPull"] == "Memory, CLAUDE.md map and skills sync first"


def test_sheet_new_folder_names_and_warns(sheet):
    n = sheet["newFolder"]
    assert n["name"] == "pebble-run" and n["warn"] == "Pebble game is live in this folder" and not n["start"]


def test_sheet_laptop_has_no_bypass(sheet):
    lap = sheet["laptop"]
    assert sheet["laptop"]["bypassOnBox"]
    assert [w["on"] for w in lap["where"]] == [False, True]
    assert [m["text"] for m in lap["modes"]] == ["auto", "ask every time"] and lap["modes"][0]["on"]
    assert [x["text"] for x in lap["folders"]] == ["garden-ops", "New folder…"]


def test_sheet_start_posts_and_opens_without_send(sheet):
    p = sheet["project"]
    assert p["name"] == "DragonOS" and p["warn"] == "" and p["kept"] == "Icon pass"
    s = sheet["start"]
    assert s["posts"] == [["/api/sessions", {"host": "box", "folder": "nova", "name": "Icon pass", "mode": "auto",
                                             "new_folder": False}]]
    assert s["started"] == [["S-9", {"focus": True}]]
    assert not any(path.endswith("/send") for path, _ in s["posts"])
    assert sheet["refused"] == {"result": "folder not found", "started": 1} and sheet["cancelled"] == 1
    assert sheet["bare"]["where"] == ["Box always on", "Laptop asleep · starts when it wakes"]
    assert sheet["bare"]["sync"] == "Memory, CLAUDE.md map and skills sync first"


def test_task_mode_chip(sheet):
    t = sheet["task"]
    assert t["first"] == [{"text": "ask", "on": True}, {"text": "auto", "on": False}]
    assert t["posts"] == [["/api/items/OPS-1/mode", {"mode": "auto"}]] and t["set"] == ["auto"]
    assert t["after"] == [{"text": "ask", "on": False}, {"text": "auto", "on": True}]
    assert t["preset"] == [{"text": "ask", "on": False}, {"text": "auto", "on": True}]


# -- v0.13.1 Task 13 (H7): the phone list -------------------------------------------------------------------------

def test_dragon_strip_renders_above_the_band(lst):
    assert lst["stripFacts"]["cls"] == "dragon-strip" and lst["stripFacts"]["text"] == "Dragonidle3 mMorning brief is up."
    assert lst["stripFacts"]["opened"] == ["S-0"]


def test_dragon_strip_shows_offline(lst):
    """Final review I-3: with ``offline`` the strip says offline (not the record's idle) and carries the class."""
    off = lst["stripFacts"]["offline"]
    assert off["cls"] == "dragon-strip offline" and off["text"] == "Dragonoffline3 mMorning brief is up."
    assert off["aria"].startswith("Dragon, offline, ")


def test_session_age_formats_seconds(lst):
    assert lst["fmt"] == ["6 h", "now", "3 m", "2 d", ""]   # 2026-11-14: one age format with ageText
    f = {x["sid"]: x for x in lst["facts"]}
    assert f["S-2"]["age"] == "3 m" and f["S-9"]["age"] == "2 d"


def test_pinned_row_shows_state_word_and_same_aria_text(lst):
    pinned = lst["facts"][0]
    assert pinned["meta"] == "box · idle" and pinned["last"] == "Morning brief is up."
    assert pinned["aria"] == "Dragon, box · idle, Morning brief is up."
    assert lst["facts"][1]["aria"] == "Ops sweep, waiting on you, box · pebble · auto · asks, editing board.py"


def _css():
    from .test_tv_contrast import _strip_comments
    return _strip_comments((WEB / "desk.css").read_text(encoding="utf-8"))


def test_per_state_dot_classes_styled():
    css = _css()
    for state in ("working", "idle", "parked", "closed", "waiting-host"):
        assert f".dot.{state}" in css, state
    assert "display: none" not in _decl(css, "[data-mode=phone] .session-row.waits .dot")
    waits = _decl(css, "[data-mode=phone] .session-row.waits")
    assert "var(--accent)" in waits and "--accent-fill" not in waits
    assert "--accent-fill" not in _decl(css, "[data-mode=phone] .session-row .dot.waits")


def _decl(css: str, selector: str) -> str:
    import re
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        if sel.strip() == selector:
            return body
    return ""


def test_new_session_is_primary():
    d = _decl(_css(), "[data-mode=phone] .sessions-foot .new-session")
    assert "width: 100%" in d and "var(--accent-fill)" in d and "var(--accent-fill-ink)" in d and "border: 0" in d


def test_pinned_row_has_the_honey_border():
    assert "var(--accent)" in _decl(_css(), "[data-mode=phone] .session-row.pinned")


def test_top_bar_min_width_0_and_body_clips_x():
    css = _css()
    assert "min-width: 0" in _decl(css, "[data-mode=phone] .top-bar")
    assert "overflow-x: clip" in _decl(css, "[data-mode=phone] body")


# -- v0.13.1 Task 14 (H7): thread chrome, send once, pending row, keyboard, sheet defaults ---------------------------

def test_send_twice_fast_sends_once(thread):
    o = thread["once"]
    assert o["sends"] == 1 and o["readOnly"] and o["disabled"]
    assert o["log"] == [["msg me", "hello there"], ["note pending", "sending…"]] and o["hintHidden"]
    a = o["afterOk"]
    assert not a["readOnly"] and not a["disabled"] and a["field"] == ""
    # an error restores both controls, keeps the text, takes the bubble and the row back
    e = thread["errAck"]
    assert not e["readOnly"] and not e["disabled"] and e["field"] == "will fail"
    assert e["log"] == [] and e["result"] == "host did not answer" and e["hint"]


def test_pending_row_clears_on_first_frame(thread):
    o = thread["once"]
    assert o["queued"] == ["hello there", "starting…"]
    # "delivered" alone is not success and changes nothing (after an error ack it is ignored: errAck.log == [])
    assert o["delivered"] == ["hello there", "starting…"]
    assert o["cleared"] == [["msg me", "hello there"], ["msg dr", "On it."]]
    # a local send gets no queued frame: the row reads starting… after the POST, until the first delta
    assert thread["local"] == {"row": ["starting…"], "after": 0}


def test_ctrl_enter_sends_and_enter_on_coarse_pointer_does_not(thread):
    k = thread["keys"]
    assert k["coarseEnter"] == 0 and k["ctrlEnter"] == 1 and k["prevented"] == 1
    assert k["fineEnter"] == 1 and k["shiftEnter"] == 0


def test_textarea_has_enterkeyhint_send_and_autogrows(thread):
    assert thread["field"] == {"hint": "send", "height": "96px"}
    css = _css()
    assert "resize: none" in _decl(css, "[data-mode=phone] .thread-compose .field")
    assert "max-height: calc(8 * 1.4em" in _decl(css, "[data-mode=phone] .thread-compose .field")


def test_empty_thread_shows_the_hint(thread):
    assert thread["hintDragon"] == {"text": "Dragon · box · all your context. Ask anything; it answers here.",
                                    "hidden": False}
    assert thread["hintFolder"] == {"text": "pebble-run on box, mode auto. Your first message starts it.",
                                    "hidden": False}


def test_head_is_one_row_with_bell_toggle_and_mode_chip(thread):
    h = thread["head"]
    assert h["kids"] == ["back", "title", "secondary stop", "ring"] and h["bell"] == "Ring anyway"
    assert h["mode"] == "auto ▾"
    d = _decl(_css(), "[data-mode=phone] .thread-head")
    assert "flex-wrap: nowrap" in d
    assert "width: 44px" in _decl(_css(), "[data-mode=phone] .thread-head .ring")
    assert "border: 0" in _decl(_css(), "[data-mode=phone] .back")


def test_thread_hides_top_and_uses_dvh():
    css = _css()
    assert "[data-mode=phone][data-screen=thread] .top {" in css
    assert "100dvh" in _decl(css, "[data-mode=phone] .thread-screen")
    assert "100dvh" in _decl(css, "[data-mode=phone] .session-sheet")


def test_list_is_inert_while_thread_open(phone):
    i = phone["inert"]
    assert i["thread"] is True and i["threadAria"] == "true"
    assert i["list"] is False
    assert i["sheet"] is True and i["sheetAria"] == "true"


def test_scrim_tap_cancels(phone):
    assert phone["inert"]["scrim"] == {"hidden": True, "inert": False}
    assert "color-mix" in _decl(_css(), "[data-mode=phone] .sheet-layer")


def test_viewport_has_interactive_widget():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "interactive-widget=resizes-content" in html


def test_sheet_defaults_to_the_host_that_is_up(sheet):
    d = sheet["down"]
    assert [w["on"] for w in d["where"]] == [False, True]          # box down + laptop awake -> laptop
    assert d["where"][0]["down"] and not d["where"][1]["down"]
    assert sheet["both"] == [True, False]                          # both down: the box
    assert "var(--warn)" in _decl(_css(), "[data-mode=phone] .session-sheet .where-opt.down .m")


def test_sheet_defaults_to_the_last_folder(sheet):
    assert sheet["first"]["folders"][1] == {"text": "pebble-run", "on": True}
    assert sheet["down"]["folders"][0] == {"text": "garden-ops", "on": True}      # none recent on the laptop: first project
    assert sheet["firstProject"] == [["DragonOS", True], ["New folder…", False]]


def test_disabled_start_says_why(sheet):
    assert sheet["empty"] == {"start": True, "why": "Pick a folder or name a new one", "folders": ["New folder…"]}
    assert sheet["refused"]["result"] == "folder not found"        # a start's own word is never overwritten
    assert sheet["scrolled"] == 1                                   # a focused input scrolls into view
    acts = _decl(_css(), "[data-mode=phone] .session-sheet .acts")
    assert "position: sticky" in acts and "var(--surface)" in acts


def test_error_ack_after_queued_clears_row_and_restores_text(thread):
    q = thread["queuedErr"]
    assert q["stuck"] == [["msg me", "queued then failed"], ["note pending", "starting…"]]
    assert q["log"] == [] and q["field"] == "queued then failed" and not q["readOnly"]
    assert q["result"] == "host failed"


def test_pending_row_clears_on_done_and_closed_state(thread):
    q = thread["queuedErr"]
    assert q["done"] == [1, 0] and q["closed"] == [1, 0]


def test_stored_result_entry_clears_the_pending_row(thread):
    """Final review T14: a catch-up read with a stored ``result`` (no done frame reached the page) clears the row."""
    assert thread["storedResult"] == [1, 0]


def test_idle_state_frame_before_queued_does_not_clear_the_row(thread):
    r = thread["realOrder"]
    assert r["startingRow"] == ["starting…"]
    assert r["after"] == [] and r["field"] == "real order"


def test_host_answer_frame_does_not_hide_card(thread):
    """Hook v3 Task 19: a host's answer frame has no ``by``; only serve's own (``by: "serve"``) hides the card."""
    assert thread["hostAnswer"] == [1, 0]


def test_unsend_removes_the_named_bubble(thread):
    n = thread["namedUnsend"]
    assert n["twoSends"][-2:] == ["first send", "second send"]
    assert "first send" not in n["after"] and n["after"][-1] == "second send" and n["field"] == "first send"


def test_thread_early_error_ack_takes_the_bubble_waiting_on_its_reply(thread):   # final wave, Task 19 minor
    e = thread["earlyAck"]
    assert "early ack" not in e["beforeReply"] and "early ack" not in e["after"]
    assert e["field"] == "early ack" and e["readOnly"] is False
