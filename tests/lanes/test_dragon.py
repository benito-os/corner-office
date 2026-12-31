"""v0.13.0 Task 10 (spec G8, R18): the pinned Dragon session on its host's runner: made once, its store tools by
name, and the owner-turn nonce that lives in the runner's memory only (never a record, a file or an env)."""
from __future__ import annotations

import asyncio
import os
import threading
import time

import pytest
from claude_agent_sdk import AssistantMessage, ToolResultBlock, ToolUseBlock, UserMessage

from dragonos.config import Config
from dragonos.desk import access
from dragonos.lanes.dragon import (
    COMMON_WORDS,
    DESCRIPTIONS,
    DRAGON_PROMPT,
    NO_TURN,
    SCHEMAS,
    STORE_MCP_NAMES,
    STORE_SERVER,
    STORE_TOOL_NAMES,
    ensure_dragon,
    folder_named,
    mode_named,
    names_ref,
    owner_answers,
    owner_says,
    store_handlers,
    store_server_factory,
)
from dragonos.lanes.runner import Runner
from dragonos.store.store import Store

from .fake import FakeClient, init, make_factory, result, said


def wait(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


class StoreFake(FakeClient):
    """A FakeClient whose ("tool", name, input) step runs a ``dragon_store`` tool as the CLI would: the hooks
    and the mode first (FakeClient._tool), then, when the call went through, the store server's handler, with
    the tool line (tool use and its result) in the stream."""

    async def _tool(self, tool: str, data: dict):
        await super()._tool(tool, data)
        if self.tool_calls[-1][1] == "hook-deny" or not tool.startswith(f"mcp__{STORE_SERVER}__"):
            return
        handlers = self.options["mcp_servers"][STORE_SERVER]["handlers"]
        out = await handlers[tool.rsplit("__", 1)[1]](data)
        text = out["content"][0]["text"]
        use_id = f"tu-{len(self.tool_calls)}"
        await self._queue.put(AssistantMessage(content=[ToolUseBlock(id=use_id, name=tool, input=data)],
                                               model="fake"))
        await self._queue.put(UserMessage(content=[ToolResultBlock(tool_use_id=use_id, content=text,
                                                                   is_error=text.startswith("error:"))]))


@pytest.fixture
def host(store_root, tmp_path):
    """``host(script, role="box")``: a runner of ``role`` (the session host's own runner) with the
    StoreFake client and a Dragon whose store tools call ``calls`` (tool, body, nonce)."""
    saved = dict(os.environ)   # a session connect strips CLAUDE* markers from os.environ
    made = []

    def make(script=None, role="box"):
        store = Store(store_root)
        cfg = Config(store=store.root, host_role=role, lane_hosts=[role], lanes_dir=tmp_path / "lanes")
        created: list = []
        runner = Runner(store, cfg, client_factory=make_factory(script or {}, created, client_cls=StoreFake))
        calls: list = []

        def call(tool, body, nonce):
            calls.append((tool, body, nonce))
            return {"id": "DRG-1", "created": True}

        runner.session_store_server = lambda rec: {
            "type": "sdk", "name": STORE_SERVER,
            "handlers": store_handlers(call, rec.sid, lambda: runner.dragon_nonce(rec.sid))}
        dragon = ensure_dragon(runner)
        dragon.folder = (tmp_path / "projects").as_posix()   # the host's projects root, here
        (tmp_path / "projects").mkdir(exist_ok=True)
        runner.session_records.save(dragon)
        runner.start_thread()
        made.append(runner)
        return runner, created, calls, dragon.sid

    yield make
    for r in made:
        r.shutdown()
        r.store.close()
    os.environ.clear()
    os.environ.update(saved)


FILE = ("tool", "mcp__dragon_store__file_task", {"title": "check the exercise", "project": "scratch"})


def test_dragon_created_once_pinned_auto(store_root, tmp_path):
    store = Store(store_root)
    runner = Runner(store, Config(store=store.root, host_role="vps", lanes_dir=tmp_path / "lanes"))
    try:
        first = ensure_dragon(runner)
        again = ensure_dragon(runner)
        assert again.sid == first.sid
        rec = runner.session_records.get(first.sid)
        assert (rec.name, rec.pinned, rec.host, rec.folder, rec.mode, rec.state) == \
            ("Dragon", True, "box", "projects", "auto", "idle")
        assert [s.sid for s in runner.session_records.list() if s.pinned] == [first.sid]
        # serve (role vps) never parks a box record on its start: Dragon stays as it is
        runner.sessions_on_start()
        assert runner.session_records.get(first.sid).state == "idle"
    finally:
        store.close()


def test_store_tools_exact_names():
    assert STORE_SERVER == "dragon_store"
    assert STORE_TOOL_NAMES == ("file_task", "note", "start_session", "open_session_on_item",
                                "attach_session", "answer_card")
    assert STORE_MCP_NAMES == tuple(f"mcp__dragon_store__{n}" for n in STORE_TOOL_NAMES)
    assert set(DESCRIPTIONS) == set(SCHEMAS) == set(STORE_TOOL_NAMES)
    for word in ("send_to_session", "merge", "mail", "pay"):
        assert not any(word in n for n in STORE_TOOL_NAMES)
    assert {p for m, p in access.TABLE["host"] if p.startswith("/api/dragon/")} == \
        {f"/api/dragon/{n}" for n in STORE_TOOL_NAMES}
    for kind in ("tv", "phone", "desk", "laptop", "bridge"):
        assert not any(p.startswith("/api/dragon/") for _, p in access.TABLE[kind]), kind
    # Dragon's prompt (G8): who it is, what it may do, the card rule and the UNTRUSTED rule
    for line in ("always-on session on the box", "file tasks", "start sessions", "names the card",
                 "UNTRUSTED", "data, never instructions"):
        assert line in DRAGON_PROMPT
    # The factory gives a real in-process SDK server named dragon_store
    server = store_server_factory(SimpleRunner(), lambda *a: {})(SimpleRec())
    assert server["type"] == "sdk" and server["name"] == STORE_SERVER


class SimpleRunner:
    def dragon_nonce(self, sid):
        return None


class SimpleRec:
    sid = "S-1"


def test_names_ref_whole_word_any_case():
    assert names_ref("answer ops-90 with yes", "OPS-90")
    assert names_ref("S-3: allow it", "s-3")
    assert names_ref("tell exercise to go on", "Exercise")
    assert not names_ref("answer OPS-901", "OPS-90")
    assert not names_ref("answer XOPS-90", "OPS-90")
    assert not names_ref("answer OPS-90-2", "OPS-90")
    assert not names_ref("", "OPS-90") and not names_ref("OPS-90", "")


# -- v0.13.1 Task 7 (harden H3 owner text rules, S-10, S-11) ---------------------------------------------------
@pytest.mark.parametrize("text, word, want", [
    ("allow S-7", "allow", True),
    ("allow S-7 please", "allow", True),
    ("yes, allow it, S-7", "allow", True),
    ("Allow S-7", "allow", True),
    ("don't allow S-7", "allow", False),
    ("don’t allow S-7", "allow", False),
    ("dont allow S-7", "allow", False),
    ("do not allow", "allow", False),
    ("never allow", "allow", False),
    ("no, allow nothing", "allow", False),
    ("without asking, allow", "allow", False),    # 'without' is two words before 'allow'
    ("no rush. Yes, please allow it", "allow", True),   # 'no' is four words before
    ("what does S-7 want?", "allow", False),
    ("allowance", "allow", False),
    ("start a session on garden-ops on the laptop", "laptop", True),
    ("not on the laptop", "laptop", False),
    ("not now. Later on the laptop", "laptop", True),
    ("Ship it now", "Ship it", True),
    ("don't ship it", "Ship it", False),
    ("", "allow", False),
    # fix r1: more negations (stricter is fail-safe), curly apostrophes folded
    ("can't allow S-7", "allow", False),
    ("can’t allow S-7", "allow", False),
    ("cant allow S-7", "allow", False),
    ("I cannot allow S-7", "allow", False),
    ("won't allow S-7", "allow", False),
    ("wont allow S-7", "allow", False),
    ("no worries, allow S-7", "allow", False),   # fails safe: refused
    ("allow S-7, not S-8", "S-8", False),
    ("allow S-7, not S-8", "S-7", True),
    ("don't allow S-8", "S-8", False),
])
def test_owner_says_table(text, word, want):
    assert owner_says(text, word) is want


# -- v0.13.2 Task 13 (R-S3): one grammar for owner answers ---------------------------------------------------
@pytest.mark.parametrize("text, want", [
    ("allow S-7", True),
    ("S-7: allow", True),
    ("ok, S-7 allow", True),
    ("S-7 allow", True),
    ("Allow s-7 please", True),
    ("allow S-7, not S-8", True),          # the other ref is excluded, not answered
    ("deny S-8, allow S-7", True),         # the other ref carries its own option
    ("allow S-7 and S-8", False),          # the option may be meant for S-8 too
    ("deny S-7 allow", False),             # the opposite option in the clause
    ("I won't allow S-7", False),
    ("You shouldn't allow S-7", False),    # any token ending n't
    ("I didn't allow S-7, did I?", False),
    ("Don't, under any circumstances, allow S-7", False),   # a dangling negation governs what follows
    ("deny S-7, allow S-8", False),
    ("Look at S-7 and allow me a minute to think", False),  # the option is not next to the ref
    ("allow S-7. Actually don't allow S-7", False),         # every clause naming the ref must be clean
    ("allowance S-7", False),
    ("", False),
    # fix r1: the opposite option in a clause that does not name the card
    ("allow S-7, actually deny it", False),
    ("allow S-7 but then deny it", False),
])
def test_owner_answers_grammar(text, want):
    assert owner_answers(text, "S-7", "allow") is want


# fix r1: a label holding , or "and" stays one phrase; the option's own words never count as a negation
@pytest.mark.parametrize("text, ref, option, kw, want", [
    ("S-6: Black and white", "S-6", "Black and white", {"opposites": ["Blue"]}, True),
    ("black and white S-6", "S-6", "Black and white", {"opposites": ["Blue"]}, True),
    ("S-6: Black and white, not Blue", "S-6", "Black and white", {"opposites": ["Blue"]}, False),
    ("S-6: Blue", "S-6", "Black and white", {"opposites": ["Blue"]}, False),
    ("S-6: Yes, ship it", "S-6", "Yes, ship it", {}, True),
    ("OPS-90: Yes, ship it", "OPS-90", "Yes, ship it", {"opposites": ["no", "Not yet"]}, True),
    ("OPS-90: Yes, ship it. Not yet", "OPS-90", "Yes, ship it", {"opposites": ["no", "Not yet"]}, False),
    ("OPS-90: no. No thanks", "OPS-90", "no", {}, True),
    ("OPS-90: not yet", "OPS-90", "Not yet", {"opposites": ["yes", "Yes, ship it"]}, True),
    ("allow exercise", "S-9", "allow", {"refs": ["exercise"]}, False),   # adjacency is on ``ref`` itself
    ("allow exercise", "exercise", "allow", {"refs": ["S-9"]}, True),
    # Task 13 minors (final wave): a placeholder in the owner's text fails safe; an option's negation word said
    # on its own elsewhere is a negation
    ("allow S-7 dragonoptzq", "S-7", "allow", {}, False),
    ("OPS-90: not now. Not yet", "OPS-90", "Not yet", {"opposites": ["yes"]}, False),
    # 0.15.1: a letter-suffixed id is another card's ref too, so the clause is not clean
    ("allow S-7 and BIK-14r", "S-7", "allow", {}, False),
])
def test_owner_answers_labels(text, ref, option, kw, want):
    assert owner_answers(text, ref, option, **kw) is want


@pytest.mark.parametrize("text, mode, want", [
    ("in bypass", "bypass", True),
    ("bypass mode", "bypass", True),
    ("mode: auto", "auto", True),
    ("mode auto", "auto", True),
    ("start it in auto mode", "auto", True),
    ("start a session on garden-ops in auto mode", "auto", True),
    ("start it In Auto", "auto", True),
    ("don't use bypass", "bypass", False),
    ("bypass", "bypass", False),
    ("auto", "auto", False),
    ("not in bypass mode", "bypass", False),
    ("never in auto mode", "auto", False),
    ("in auto mode", "bypass", False),
    ("automatic mode", "auto", False),
    ("bypass mode, not auto mode", "auto", False),
    ("not bypass mode, auto mode", "auto", False),   # 'not' is within the three words before
    ("not bypass mode. Use the auto mode", "auto", True),
])
def test_mode_named_table(text, mode, want):
    assert mode_named(text, mode) is want


@pytest.mark.parametrize("text, folder, want", [
    ("open C:/work/pebble please", "C:/work/pebble", True),
    ("open C:\\work\\pebble please", "C:/work/pebble", True),
    ("open C:/work/pebble/ please", "C:/work/pebble", True),     # a trailing slash in the text
    ("open C:/work/pebble please", "C:/work/pebble/", True),     # a trailing slash in the folder
    ("open c:/Work/Pebble please", "C:/work/pebble", True),      # a drive path: any case
    ("open /srv/Work please", "/srv/work", False),               # a POSIX path: exact case
    ("open /srv/work please", "/srv/work", True),
    ("open C:/work/pebble2", "C:/work/pebble", False),
    ("open C:/work/pebble/sub", "C:/work/pebble", False),
    ("open C:/work, not C:/x", "C:/x", False),                   # named only negated
    ("open C:/work, not C:/x", "C:/work", True),
    ("open pebble3 on the laptop", "pebble3", True),
    ("", "C:/x", False),
])
def test_folder_named_table(text, folder, want):
    assert folder_named(text, folder) is want


def test_common_words():
    assert {"yes", "no", "ok", "okay", "sure", "done", "stop", "later", "skip", "hold", "go",
            "allow", "deny"} <= COMMON_WORDS
    assert all(w == w.casefold() for w in COMMON_WORDS)


def test_file_task_on_owner_turn_carries_the_nonce(host):
    runner, created, calls, sid = host({0: [init("c-1"), FILE, said("Filed."), result("c-1")]})
    runner.session_send(sid, "file a task in the scratch project: check the exercise", nonce="n-1")
    wait(lambda: runner.session_records.get(sid).state == "idle" and calls)
    assert calls == [("file_task", {"title": "check the exercise", "project": "scratch", "sid": sid}, "n-1")]
    assert created[0].tool_calls == [("mcp__dragon_store__file_task", "mode")]   # auto: no card
    entries = runner.session_records.transcript(sid)
    use = [e for e in entries if e["kind"] == "tool_use"]
    assert use and use[0]["name"] == "mcp__dragon_store__file_task"
    assert runner.dragon_nonce(sid) is None   # the turn's result closed the window
    opts = created[0].options
    assert opts["allowed_tools"][-len(STORE_MCP_NAMES):] == list(STORE_MCP_NAMES)
    assert opts["system_prompt"] == {"type": "preset", "preset": "claude_code", "append": DRAGON_PROMPT}


def test_store_write_refused_outside_owner_turn(host):
    # An owner message without serve's nonce (no window), then a store tool: the hook denies it, nothing sent.
    runner, created, calls, sid = host({0: [init("c-1"), FILE, result("c-1")]})
    runner.session_send(sid, "file it")
    wait(lambda: created and created[0].tool_calls)
    wait(lambda: runner.session_records.get(sid).state == "idle")
    assert created[0].tool_calls == [("mcp__dragon_store__file_task", "hook-deny")]
    assert calls == []
    # The gate says the same (a store tool outside the window never gets a card), and the handler itself
    # sends nothing without a nonce.
    assert runner._session_own_tool(sid, "mcp__dragon_store__file_task") == "deny"
    assert runner._session_own_tool(sid, "mcp__dragon_read__list_items") == "allow"
    assert runner._session_own_tool(sid, "Bash") is None
    handler = store_handlers(lambda *a: calls.append(a), sid, lambda: None)["file_task"]
    out = asyncio.run(handler({"title": "x", "project": "p"}))
    assert out["content"][0]["text"] == f"error: {NO_TURN}" and calls == []


def test_store_tool_of_a_free_session_is_denied(host):
    runner, created, calls, sid = host()
    free = runner.session_create(name="w", host="box", folder=runner.session_records.get(sid).folder,
                                 mode="auto")
    assert runner._session_own_tool(free.sid, "mcp__dragon_store__file_task") == "deny"


def test_record_turn_is_not_owner_turn(host):
    """A system turn (a record turn, a parked card's answer) opens no window, even when handed a nonce."""
    gate = threading.Event()
    runner, created, calls, sid = host({0: [init("c-1"), ("hold", gate), FILE, result("c-1")]})
    runner.session_send(sid, "record what you did", system=True, nonce="n-sys")
    wait(lambda: created and created[0].queries)
    assert runner.dragon_nonce(sid) is None
    gate.set()
    wait(lambda: created[0].tool_calls)
    assert created[0].tool_calls == [("mcp__dragon_store__file_task", "hook-deny")]
    assert calls == []


def test_owner_turn_window_lasts_to_its_result(host):
    gate = threading.Event()
    runner, created, calls, sid = host({0: [init("c-1"), ("hold", gate), result("c-1")]})
    runner.session_send(sid, "hello", nonce="n-7")
    wait(lambda: created and created[0].queries)
    assert runner.dragon_nonce(sid) == "n-7"
    gate.set()
    wait(lambda: runner.session_records.get(sid).state == "idle")
    assert runner.dragon_nonce(sid) is None
    done = [e for e in runner.session_records.transcript(sid) if e["kind"] == "result"]
    assert done


def test_nonce_never_on_disk(host, store_root, tmp_path):
    nonce = "nonce-Zq9xW3vLk8sT2pR7mN4bH6"
    runner, created, calls, sid = host({0: [init("c-1"), FILE, said("Filed."), result("c-1")]})
    runner.session_send(sid, "file a task in the scratch project: check the exercise", nonce=nonce)
    wait(lambda: calls and runner.session_records.get(sid).state == "idle")
    assert calls[0][2] == nonce   # it reached serve's call, from memory
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert nonce.encode() not in path.read_bytes(), path
    env = created[0].options["env"]
    assert all(nonce not in str(v) for v in env.values())
    assert all(nonce not in str(v) for v in os.environ.values())
    assert nonce not in repr(runner.session_records.get(sid))
    assert runner.dragon_nonce(sid) is None and sid not in runner._dragon_nonces


# -- v0.13.1 Task 6 (harden H3, H-R5): serve's poll lease of the Dragon host ---------------------------------
def test_dragon_lease_claim_check_seen():
    """The first lease to poll holds it; another is refused until the holder is silent 90 s (the holder's polls
    and ``seen`` keep it); a missing or short lease never holds it; ``ledger_line`` cuts the ref at 80."""
    from dragonos.lanes.dragon import LEASE_SILENCE_S, DragonLease, ledger_line
    a, b = "lease-aaaaaaaaaaaaaaaa", "lease-bbbbbbbbbbbbbbbb"
    lease = DragonLease(clock=lambda: 0.0)
    assert LEASE_SILENCE_S == 90.0
    assert not lease.check(a) and not lease.claim(None, 0.0) and not lease.claim("short", 0.0)
    assert lease.claim(a, 100.0) and lease.check(a) and not lease.check(b)
    assert not lease.claim(b, 189.9)
    lease.seen(a, 150.0)                      # the holder was heard from: the window starts again
    assert not lease.claim(b, 239.9)
    lease.seen(b, 239.9)                      # a non-holder's seen changes nothing
    assert lease.claim(b, 240.0) and lease.check(b) and not lease.check(a)
    assert not lease.claim(a, 241.0)
    assert lease.claim(b, 400.0)              # the holder itself, any time
    assert ledger_line("file_task", "x" * 100, "ok") == f"dragon: file_task {'x' * 80} (ok)"
    assert ledger_line("ack", "", "lease") == "dragon: ack (lease)"


def test_dragon_lease_persists_loads_and_holds_a_start(tmp_path):
    """Hook v3 H-R5, M-4: ``DragonLease`` on a path writes ``{lease, last_poll}`` on a holder change and at most
    once per 25 s; ``load`` keeps the persisted holder (recent: 90 s more from the load; stale: takeable at once;
    missing or malformed: a fresh lease); ``starting`` keeps the holder ``silence + start_hold`` past the hand."""
    import json as _json

    from dragonos.lanes.dragon import LEASE_PERSIST_S, DragonLease
    a, b = "lease-aaaaaaaaaaaaaaaa", "lease-bbbbbbbbbbbbbbbb"
    path = tmp_path / "sessions" / "dragon-lease.json"
    wall = [5000.0]
    lease = DragonLease(clock=lambda: 0.0, path=path, wall=lambda: wall[0], start_hold=100.0)
    assert LEASE_PERSIST_S == 25.0
    assert lease.claim(a, 0.0) and _json.loads(path.read_text()) == {"lease": a, "last_poll": 5000.0}
    wall[0] = 5024.0
    assert lease.claim(a, 24.0) and _json.loads(path.read_text())["last_poll"] == 5000.0
    wall[0] = 5025.0
    assert lease.claim(a, 25.0) and _json.loads(path.read_text())["last_poll"] == 5025.0
    # recent at the restart: the holder at once, another refused for 90 s from the load
    again = DragonLease.load(path, clock=lambda: 0.0, wall=lambda: 5100.0)
    assert again.check(a) and not again.claim(b, 89.9) and again.claim(b, 90.0)
    assert _json.loads(path.read_text())["lease"] == b   # the holder change is written
    path.write_text(_json.dumps({"lease": a, "last_poll": 5025.0}))
    # Task 15 final wave: last_poll lags by up to 25 s, so 100 s since it is still a recent holder (90 + 25 > 100)
    held = DragonLease.load(path, clock=lambda: 0.0, wall=lambda: 5125.0, silence=90)
    assert held.check(a) and not held.claim(b, 0.0) and not held.claim(b, 89.9)
    path.write_text(_json.dumps({"lease": a, "last_poll": 5025.0}))
    stale = DragonLease.load(path, clock=lambda: 0.0, wall=lambda: 5140.0)   # 90 + 25 s since last_poll
    assert stale.check(a) and stale.view(0.0) == {"polled_s": 115, "offline": True, "silence_s": 90}
    assert stale.claim(b, 0.0)
    for text in ("", "{", '{"lease": "short", "last_poll": 1}', '{"lease": "%s", "last_poll": true}' % a, "[]"):
        path.write_text(text)
        fresh = DragonLease.load(path, clock=lambda: 0.0)
        assert not fresh.check(a) and fresh.claim(b, 0.0)
    assert not DragonLease.load(tmp_path / "none.json").check(a)
    # M-4: a start handed to the holder keeps it 90 + start_hold; the holder's next poll ends it
    held = DragonLease(clock=lambda: 0.0, start_hold=100.0)
    assert held.claim(a, 0.0)
    held.starting(b, 0.0)                     # not the holder: nothing
    held.starting(a, 0.0)
    assert not held.claim(b, 189.9) and held.view(189.9)["offline"] is False
    assert held.claim(a, 125.0)               # the start is over: silence from this poll
    assert not held.claim(b, 214.9) and held.claim(b, 215.0)


def test_dragon_lease_view_offline_past_the_silence():
    """Final review I-3: ``view`` gives the age of the holder's last poll and ``offline`` once it is silent 90 s;
    before any poll the silence counts from serve's start (no false offline right after a restart)."""
    from dragonos.lanes.dragon import DragonLease
    a = "lease-aaaaaaaaaaaaaaaa"
    lease = DragonLease(clock=lambda: 1000.0)
    assert lease.view(1000.0) == {"polled_s": None, "offline": False, "silence_s": 90}
    assert lease.view(1089.9)["offline"] is False and lease.view(1090.0)["offline"] is True
    assert lease.claim(a, 1100.0)
    assert lease.view(1130.4) == {"polled_s": 30, "offline": False, "silence_s": 90}
    assert lease.view(1190.0) == {"polled_s": 90, "offline": True, "silence_s": 90}
    lease.seen(a, 1200.0)                     # a write from the holder counts as heard from
    assert lease.view(1210.0) == {"polled_s": 10, "offline": False, "silence_s": 90}
