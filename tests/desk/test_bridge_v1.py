"""Plan 4c Task 3: the ``/v1`` bridge API on the desk; laptop questions are store items.

Real desk (``make_server`` on port 0), an in-memory device registry with a ``bridge`` and a
``tv`` device, a desk session (hello + an open ``GET /api/events``) so an answerer is live,
and urllib with a Bearer header, like the bridge daemon. Route cases ported from Dragon
``dragon/tests/test_bridge_api.py`` (an earlier version) carry their Dragon name in a comment.
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from dragonos import bridge_api
from dragonos.config import Config
from dragonos.desk import bridge_v1
from dragonos.desk.devices import DeviceRegistry
from dragonos.desk.server import make_server
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from tests.conftest import Login

SESSION ={"session_id": "s-1", "cwd": "C:/r/repo", "label": "repo", "host": "LAPTOP",
           "mode": "hooks"}


def lq(qid: str = "lq_abc123", kind: str = "permission", body: str = "git status --short") -> dict:
    """Dragon's ``lq``: what the bridge posts for each kind."""
    opts = {
        "permission": [{"id": "allow", "label": "Allow"}, {"id": "deny", "label": "Deny"}],
        "relay": [{"id": "allow", "label": "Allow"}, {"id": "deny", "label": "Deny"}],
        "continue": [{"id": "done", "label": "That's all for now"}],
        "ask": [{"id": "Red", "label": "Red"}, {"id": "Blue", "label": "Blue"}],
    }[kind]
    q = {"id": qid, "source": "laptop", "title": f"repo: {kind}?", "body": body, "options": opts,
         "artifact": {"kind": "none", "ref": "", "text": ""}, "item_class": None,
         "voice_approvable": True, "nonce": None, "kind": kind}
    if kind == "permission":
        q["title"], q["tool_name"], q["cwd"] = "repo: allow Bash?", "Bash", "C:/r/repo"
        q["tool_input"] = {"command": body}
    if kind == "relay":
        q["title"], q["tool_name"], q["cwd"] = "repo: allow Bash?", "Bash", "C:/r/repo"
        q["body"] = json.dumps({"command": body})
    return q


class Desk:
    def __init__(self, server, store: Store, registry: DeviceRegistry, bt: str, tvt: str):
        self.server, self.store, self.registry = server, store, registry
        self.bt, self.tvt = bt, tvt
        self.host, self.port = server.server_address[:2]
        self.base = f"http://{self.host}:{self.port}"
        self._streams: list[tuple[http.client.HTTPConnection, http.client.HTTPResponse]] = []
        self._login = Login(install=False)   # explicit Cookie headers only: no global opener

    @property
    def bridge(self) -> bridge_v1.BridgeV1:
        return self.server.bridge

    def http(self, method: str, path: str, body=None, *, token: str | None = "bridge",
             raw: bytes | None = None, timeout: float = 15.0, headers: dict | None = None):
        token = self.bt if token == "bridge" else token
        data = raw if raw is not None else (
            json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                payload = r.read()
                return r.status, (json.loads(payload) if payload else None)
        except urllib.error.HTTPError as e:
            payload = e.read()
            return e.code, (json.loads(payload) if payload else None)

    def post(self, q: dict, expires_in=300, session: dict | None = SESSION):
        body = {"question": q, "expires_in": expires_in}
        if session is not None:
            body["session"] = session
        return self.http("POST", "/v1/questions", body)

    def hello(self, mode: str = "desk") -> str:
        """A session cookie for ``mode`` (tv: the tv1 token; desk and phone: a desk device's)."""
        if mode != "tv":
            return self._login(self.server, "desk", mode)
        body = {"token": self.tvt, "device": "tv1", "mode": "tv"}
        c = http.client.HTTPConnection(self.host, self.port, timeout=10)
        c.request("POST", "/api/hello", json.dumps(body), {"Content-Type": "application/json"})
        r = c.getresponse()
        r.read()
        assert r.status == 200
        cookie = r.getheader("Set-Cookie").split(";", 1)[0]
        c.close()
        return cookie

    def answer(self, item_id: str, option_id: str, text: str = "", via: str = "desk", *,
               session: str | None = "via", cookie: str | None = None):
        """Answer as the desk page does: with a live session cookie (Plan 4c Task 4: laptop items need
        one, and ``via`` comes from its mode). ``session`` is the mode to hello as ("via": the same as
        ``via``; None: no cookie at all); ``cookie`` passes one in."""
        headers = {}
        if cookie is None and session is not None:
            cookie = self.hello(via if session == "via" else session)
        if cookie:
            headers["Cookie"] = cookie
        return self.http("POST", f"/api/items/{item_id}/answer",
                         {"option_id": option_id, "text": text, "via": via}, token=None,
                         headers=headers)

    def open_stream(self) -> str:
        """Hello as a desk page and hold ``GET /api/events`` open: the session id."""
        cookie = self._login(self.server, "desk")
        sid = cookie.split("=", 1)[1]
        s = http.client.HTTPConnection(self.host, self.port, timeout=10)
        s.request("GET", "/api/events", headers={"Cookie": cookie})
        resp = s.getresponse()
        assert resp.status == 200
        self._streams.append((s, resp))   # keep the response: a dropped one closes the socket (Task 21)
        deadline = time.monotonic() + 5
        while sid not in self.server.hub.live_sessions():
            assert time.monotonic() < deadline, "stream never attached"
            time.sleep(0.01)
        return sid

    def close_stream(self, sid: str) -> None:
        """End that session's stream on the server side (the page went away)."""
        self.server.hub.forget(sid)
        deadline = time.monotonic() + 5
        while sid in self.server.hub.live_sessions():
            assert time.monotonic() < deadline
            time.sleep(0.01)

    def close(self) -> None:
        for s, resp in self._streams:
            resp.close()
            s.close()


def start_desk(store: Store, registry: DeviceRegistry, bt: str, tvt: str, cfg: Config | None = None,
               port: int = 0, runner=None, login: Login | None = None,
               ) -> tuple[Desk, threading.Thread]:
    """``login``: another Desk's, when this desk shares its registry (its desk device exists)."""
    server = make_server(store, cfg or Config(store=store.root, port=port), devices=registry,
                         runner=runner)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    desk = Desk(server, store, registry, bt, tvt)
    if login is not None:
        desk._login = login
    return desk, thread


def stop_desk(desk: Desk, thread: threading.Thread) -> None:
    desk.bridge.close()
    desk.server.hub.close()
    desk.server.shutdown()
    desk.server.server_close()
    desk.close()
    thread.join(timeout=5)


@pytest.fixture
def registry():
    reg = DeviceRegistry(None)
    return reg, reg.add("laptop", "bridge"), reg.add("tv1", "tv")


@pytest.fixture
def desk_unlive(tmp_path: Path, registry):
    reg, bt, tvt = registry
    store = Store(tmp_path / "store")
    desk, thread = start_desk(store, reg, bt, tvt)
    try:
        yield desk
    finally:
        stop_desk(desk, thread)


@pytest.fixture
def desk(desk_unlive):
    desk_unlive.open_stream()
    return desk_unlive


def _ledger(store: Store, item_id: str) -> list[str]:
    return store.ledger_for(item_id, 100)


# -- auth ------------------------------------------------------------------------------------
def test_auth_401_without_wrong_or_non_bridge_token(desk):
    # Dragon test_auth_401_without_or_with_wrong_token, plus a tv token
    for tok in (None, "wrong", desk.bt + "x", "", desk.tvt):
        st, b = desk.http("POST", "/v1/questions", {"question": lq()}, token=tok)
        assert (st, b) == (401, {"error": "unauthorized"}), tok
    st, b = desk.http("GET", "/v1/questions/lq_abc123/answer?wait=1", token="nope")
    assert (st, b) == (401, {"error": "unauthorized"})
    st, _ = desk.http("POST", "/v1/questions", {"question": lq()}, token=None,
                      headers={"Authorization": desk.bt})   # scheme required
    assert st == 401
    with pytest.raises(KeyError):
        desk.store.get("lq_abc123")


def test_bridge_disabled_without_a_bridge_device(tmp_path):
    # Dragon test_bridge_disabled_without_configured_token: no bridge device -> every token 401
    reg = DeviceRegistry(None)
    tvt = reg.add("tv1", "tv")
    desk, thread = start_desk(Store(tmp_path / "store"), reg, "", tvt)
    try:
        for tok in ("", None, "anything", tvt):
            st, _ = desk.http("PUT", "/v1/sessions/s-1", SESSION, token=tok)
            assert st == 401
    finally:
        stop_desk(desk, thread)


def test_token_compare_is_constant_time():
    # Dragon test_token_compare_is_constant_time (bridge_api.token_ok, kept by Task 1)
    bt = "bridge-tok-9"
    assert bridge_api.token_ok(f"Bearer {bt}", bt)
    assert not bridge_api.token_ok(f"Bearer {bt}", "")
    assert not bridge_api.token_ok("Bearer ", "")
    assert not bridge_api.token_ok(bt, bt)
    assert not bridge_api.token_ok(None, bt)
    assert not bridge_api.token_ok("Bearer \u00e9", bt)


# -- live gate -------------------------------------------------------------------------------
def test_409_tv_not_live_without_an_open_stream(desk_unlive):
    # Dragon test_409_tv_not_live_only_without_a_connected_tv
    desk = desk_unlive
    assert desk.post(lq()) == (409, {"error": "tv_not_live"})
    sid = desk.open_stream()
    assert desk.bridge.answerer_live()
    assert desk.post(lq()) == (202, {"id": "lq_abc123", "status": "pending"})
    desk.close_stream(sid)
    assert desk.post(lq("lq_other")) == (409, {"error": "tv_not_live"})
    desk.open_stream()
    assert desk.post(lq("lq_other"))[0] == 202
    # a live stream whose session is gone (revoked, idle) is not an answerer
    for sid in desk.server.hub.live_sessions():
        desk.bridge.sessions.drop(sid)
    assert not desk.bridge.answerer_live()
    assert desk.post(lq("lq_third")) == (409, {"error": "tv_not_live"})


# -- questions -------------------------------------------------------------------------------
def test_post_files_a_laptop_ask_item(desk):
    # Dragon test_post_question_reaches_tv_with_exact_command_artifact (store half)
    assert desk.post(lq(body="mkdir -p build")) == (202, {"id": "lq_abc123", "status": "pending"})
    item = desk.store.get("lq_abc123")
    assert (item.kind, item.source, item.state) == ("ask", "laptop", "needs-owner")
    assert item.title == "repo: allow Bash?" and item.body == "mkdir -p build"
    assert [(o.id, o.label) for o in item.options] == [("allow", "Allow"), ("deny", "Deny")]
    x = item.extra
    assert x["laptop_kind"] == "permission" and x["tool_name"] == "Bash"
    assert x["cwd"] == "C:/r/repo" and x["tool_input"] == {"command": "mkdir -p build"}
    assert x["voice_allowable"] is (os.name == "nt")   # a POSIX host cannot look up C:/r/repo: denied by voice
    assert x["session"] == {"session_id": "s-1", "label": "repo", "host": "LAPTOP"}
    assert x["expires"].endswith("Z") and len(x["expires"]) == 20
    assert item.project is None and item.answer is None
    assert not (desk.store.items_dir / "lq_abc123.md").exists()


def test_expires_is_clock_plus_clamped_expires_in(desk):
    desk.bridge.clock = lambda: 1_800_000_000.0   # 2027-01-15T08:00:00Z
    desk.post(lq("lq_a"), expires_in=60)
    desk.post(lq("lq_b"), expires_in=99999)
    desk.post(lq("lq_c"), expires_in=0)
    desk.post(lq("lq_d"), expires_in=0.5)
    assert desk.store.get("lq_a").extra["expires"] == "2027-01-15T08:01:00Z"
    assert desk.store.get("lq_b").extra["expires"] == "2027-01-15T09:00:00Z"
    assert desk.store.get("lq_c").extra["expires"] == "2027-01-15T08:00:01Z"
    assert desk.store.get("lq_d").extra["expires"] == "2027-01-15T08:00:01Z"


def test_exact_body_round_trip(desk):
    # Review Focus 4 (row-only ruling): row body and GET /api/items body are the posted bytes;
    # no item file. 8,001 chars is refused, never cut.
    body = ("a\r\nb\t \n" + "\u00e9").ljust(bridge_api.BODY_MAX, "x")
    assert len(body) == 8000
    q = lq(body=body)
    assert bridge_api.render_tool_call("Bash", q["tool_input"]) == body
    assert desk.post(q)[0] == 202
    row = desk.store.conn.execute("SELECT body FROM items WHERE id = 'lq_abc123'").fetchone()[0]
    assert row == body
    st, got = desk.http("GET", "/api/items/lq_abc123", token=None, headers={"Cookie": desk.hello()})
    assert st == 200 and got["body"] == body
    assert not (desk.store.items_dir / "lq_abc123.md").exists()
    desk.store.sweep()
    assert not (desk.store.items_dir / "lq_abc123.md").exists()
    long = lq("lq_long", body=body + "x")
    st, b = desk.post(long)
    assert st == 400 and b["error"] == "bad_request"
    with pytest.raises(KeyError):
        desk.store.get("lq_long")


def test_continue_and_ask_get_a_reply_option(desk):
    desk.post(lq("lq_c", kind="continue", body="Done: 7x6=42."))
    desk.post(lq("lq_a", kind="ask", body="Which colour?"))
    c, a = desk.store.get("lq_c"), desk.store.get("lq_a")
    assert [(o.id, o.label) for o in c.options] == [("done", "That's all for now"), ("_text", "Reply")]
    assert [(o.id, o.label) for o in a.options] == [("Red", "Red"), ("Blue", "Blue"), ("_text", "Reply")]
    assert c.body == "Done: 7x6=42." and a.body == "Which colour?"
    assert c.extra["laptop_kind"] == "continue" and a.extra["laptop_kind"] == "ask"
    assert c.extra["tool_name"] is None and "tool_input" not in c.extra
    assert c.extra["cwd"] == "C:/r/repo"   # the session's
    # the reserved reply id is not the poster's to use
    bad = lq("lq_bad", kind="ask")
    bad["options"] = [{"id": "_text", "label": "x"}]
    assert desk.post(bad)[0] == 400


def test_permission_options_are_canonical_allow_deny(desk):
    # Dragon test_permission_options_are_canonical_allow_deny: swapped labels never reach the item
    q = lq()
    q["options"] = [{"id": "allow", "label": "Deny"}, {"id": "deny", "label": "Allow"}]
    desk.post(q)
    item = desk.store.get("lq_abc123")
    assert [(o.id, o.label) for o in item.options] == [("allow", "Allow"), ("deny", "Deny")]
    assert desk.answer("lq_abc123", "allow")[0] == 200
    st, a = desk.http("GET", "/v1/questions/lq_abc123/answer?wait=5")
    assert st == 200 and a["option_id"] == "allow"


def test_risky_permission_is_not_voice_allowable_but_keeps_allow_and_deny(desk):
    # Dragon test_risky_permission_never_allows_by_voice_but_no_denies (store + desk half;
    # the TV refuses allow through answer_item's gate, see test_api)
    desk.post(lq(body="git push origin main"))
    item = desk.store.get("lq_abc123")
    assert item.extra["voice_allowable"] is False
    assert [o.id for o in item.options] == ["allow", "deny"]   # the desk keyboard can allow
    assert desk.answer("lq_abc123", "allow", via="tv") == (403, {"error": "allow needs the keyboard"})
    assert desk.answer("lq_abc123", "deny", via="tv")[0] == 200
    st, a = desk.http("GET", "/v1/questions/lq_abc123/answer?wait=5")
    assert st == 200 and a["option_id"] == "deny"


def test_registered_cwd_mismatch_is_deny_only(desk):
    # Dragon test_registered_session_cwd_is_enforced_end_to_end (and
    # test_question_cwd_must_match_session_and_registration, end to end)
    assert desk.http("PUT", "/v1/sessions/s-1", {**SESSION, "cwd": "C:/a"}) == (200, {"ok": True})
    q = lq()
    q["cwd"] = "C:/b"
    desk.post(q, session={**SESSION, "cwd": "C:/b"})
    assert desk.store.get("lq_abc123").extra["voice_allowable"] is False
    desk.post(lq("lq_same"), session={**SESSION, "session_id": "s-2"})
    assert desk.store.get("lq_same").extra["voice_allowable"] is True


@pytest.mark.parametrize("tools,allowable", [([], False), (["mcp__github__get_issue"], True)])
def test_server_config_reaches_the_classifier(tmp_path, registry, tools, allowable):
    # Dragon test_round2_server_config_reaches_the_classifier: voice.mcp_tools -> BridgeV1
    reg, bt, tvt = registry
    store = Store(tmp_path / "store")
    cfg = Config(store=store.root, port=0)
    cfg.voice.mcp_tools = list(tools)
    desk, thread = start_desk(store, reg, bt, tvt, cfg)
    try:
        desk.open_stream()
        q = {**lq(), "title": "repo: allow mcp__github__get_issue?",
             "tool_name": "mcp__github__get_issue", "tool_input": {"n": 1},
             "body": bridge_api.render_tool_call("mcp__github__get_issue", {"n": 1})}
        assert desk.post(q)[0] == 202
        assert store.get("lq_abc123").extra["voice_allowable"] is allowable
    finally:
        stop_desk(desk, thread)


# -- answers and long-polls ------------------------------------------------------------------
def test_answer_long_poll_200_after_desk_answer(desk):
    # Dragon test_long_poll_wakes_on_answer
    desk.post(lq())
    out = {}
    t = threading.Thread(target=lambda: out.setdefault(
        "r", desk.http("GET", "/v1/questions/lq_abc123/answer?wait=20")))
    t.start()
    time.sleep(0.3)
    t0 = time.monotonic()
    st, reply = desk.answer("lq_abc123", "allow")
    assert st == 200 and reply["state"] == "done"
    t.join(10)
    st, a = out["r"]
    assert time.monotonic() - t0 < 5
    assert st == 200 and set(a) == {"question_id", "option_id", "text", "answered_at"}
    assert (a["question_id"], a["option_id"], a["text"]) == ("lq_abc123", "allow", "")
    assert isinstance(a["answered_at"], float) and abs(a["answered_at"] - time.time()) < 60
    assert _ledger(desk.store, "lq_abc123")[-1].endswith("needs-owner→done · by: owner · desk: allow")


def test_text_reply_maps_to_null_option(desk):
    # Dragon test_free_text_on_continue_is_returned_as_text (desk half)
    desk.post(lq("lq_c", kind="continue"))
    assert desk.answer("lq_c", "_text", "do the tests")[0] == 200
    st, a = desk.http("GET", "/v1/questions/lq_c/answer?wait=1")
    assert st == 200 and a["option_id"] is None and a["text"] == "do the tests"
    desk.post(lq("lq_d", kind="continue"))
    desk.answer("lq_d", "done")
    assert desk.http("GET", "/v1/questions/lq_d/answer?wait=1")[1]["option_id"] == "done"


def test_answer_resolves_only_its_own_question(desk):
    # Dragon test_answer_resolves_only_its_own_question
    desk.post(lq("lq_one"))
    desk.post(lq("lq_two"))
    desk.answer("lq_one", "allow")
    assert desk.http("GET", "/v1/questions/lq_one/answer?wait=5")[0] == 200
    assert desk.http("GET", "/v1/questions/lq_two/answer?wait=1") == (204, None)


def test_long_poll_204_and_wait_capped(desk, monkeypatch):
    # Dragon test_long_poll_times_out_204_and_wait_is_capped
    desk.post(lq())
    t0 = time.monotonic()
    assert desk.http("GET", "/v1/questions/lq_abc123/answer?wait=1") == (204, None)
    assert 0.8 < time.monotonic() - t0 < 5
    monkeypatch.setattr(bridge_api, "WAIT_CAP_S", 1)
    t0 = time.monotonic()
    assert desk.http("GET", "/v1/questions/lq_abc123/answer?wait=99", timeout=40) == (204, None)
    assert time.monotonic() - t0 < 31


def test_withdraw_drops_with_reason_and_410(desk):
    # Dragon test_withdraw_gives_410_and_drops_the_card
    desk.post(lq())
    assert desk.http("DELETE", "/v1/questions/lq_abc123?reason=keyboard") == (200, {"ok": True})
    item = desk.store.get("lq_abc123")
    assert item.state == "dropped"
    assert _ledger(desk.store, "lq_abc123")[-1].endswith(
        "needs-owner→dropped · by: dragonos · laptop question withdrawn (keyboard: answered in the terminal)")
    assert desk.http("GET", "/v1/questions/lq_abc123/answer?wait=1") == (410, {"error": "gone"})
    # again, and for an id nobody knows: still 200, nothing written
    n = len(desk.store.ledger_tail(1000))
    assert desk.http("DELETE", "/v1/questions/lq_abc123?reason=again") == (200, {"ok": True})
    assert desk.http("DELETE", "/v1/questions/lq_nobody") == (200, {"ok": True})
    assert len(desk.store.ledger_tail(1000)) == n


@pytest.mark.parametrize("reason,note", [("timeout", "timeout: the laptop stopped waiting"),
                                         ("id_mismatch", "id_mismatch: refused by the laptop"),
                                         ("other", "other")])
def test_withdraw_note_names_the_reason(desk, reason, note):
    desk.post(lq())
    assert desk.http("DELETE", f"/v1/questions/lq_abc123?reason={reason}") == (200, {"ok": True})
    assert desk.store.get("lq_abc123").state == "dropped"
    assert _ledger(desk.store, "lq_abc123")[-1].endswith(f"· by: dragonos · laptop question withdrawn ({note})")


def test_withdraw_reason_is_cut_to_32_chars(desk):
    desk.post(lq())
    desk.http("DELETE", "/v1/questions/lq_abc123?reason=" + "r" * 50)
    assert _ledger(desk.store, "lq_abc123")[-1].endswith(f"laptop question withdrawn ({'r' * 32})")


def test_withdraw_wakes_a_waiting_long_poll(desk):
    # Dragon test_withdraw_wakes_a_waiting_long_poll
    desk.post(lq())
    out = {}
    t0 = time.monotonic()
    t = threading.Thread(target=lambda: out.setdefault(
        "r", desk.http("GET", "/v1/questions/lq_abc123/answer?wait=10")))
    t.start()
    time.sleep(0.3)
    desk.http("DELETE", "/v1/questions/lq_abc123?reason=keyboard")
    t.join(10)
    assert out["r"][0] == 410
    assert time.monotonic() - t0 < 5


def test_desk_answer_after_withdraw_409(desk):
    # Review Focus 2 (desk side): the withdrawn card is not answerable, nothing is written
    desk.post(lq())
    desk.http("DELETE", "/v1/questions/lq_abc123?reason=timeout")
    before = desk.store.ledger_tail(1000)
    assert desk.answer("lq_abc123", "allow") == (409, {"error": "not answerable", "state": "dropped"})
    assert desk.store.ledger_tail(1000) == before
    assert desk.http("GET", "/v1/questions/lq_abc123/answer?wait=1")[0] == 410


def test_expired_question_gives_410_and_is_dropped(desk):
    # Dragon test_expired_question_gives_410_and_leaves_the_queue
    now = [1_800_000_000.0]
    desk.bridge.clock = lambda: now[0]
    desk.post(lq(), expires_in=60)
    assert desk.http("GET", "/v1/questions/lq_abc123/answer?wait=0") == (204, None)
    now[0] += 61
    assert desk.http("GET", "/v1/questions/lq_abc123/answer?wait=1") == (410, {"error": "gone"})
    assert desk.store.get("lq_abc123").state == "dropped"
    assert _ledger(desk.store, "lq_abc123")[-1].endswith("by: dragonos · laptop question expired")


def test_sweep_drops_expired_and_unparsable(desk):
    now = [1_800_000_000.0]
    desk.bridge.clock = lambda: now[0]
    desk.post(lq("lq_short"), expires_in=10)
    desk.post(lq("lq_long"), expires_in=600)
    desk.store.save(Item(id="T-1", kind="task", state="needs-owner", title="routine",
                         extra={"expires": "1999-01-01T00:00:00Z"}))
    assert desk.bridge.sweep() == []
    now[0] += 11
    assert desk.bridge.sweep() == ["lq_short"]
    assert desk.store.get("lq_short").state == "dropped"
    assert desk.store.get("lq_long").state == "needs-owner"
    assert desk.store.get("T-1").state == "needs-owner"   # only laptop items are the bridge's
    bad = desk.store.get("lq_long")
    bad.extra["expires"] = "soon"
    desk.store.save(bad)
    assert desk.bridge.sweep() == ["lq_long"]


def test_expired_on_startup_dropped(tmp_path, registry):
    # Review Focus 5: a question that expired while serve was down is dropped by the first sweep
    reg, bt, tvt = registry
    store = Store(tmp_path / "store")
    item = bridge_v1.item_from_question(
        bridge_api.build_question(lq(), SESSION), lq(), SESSION, "2020-01-01T00:00:00Z")
    store.save(item)
    desk, thread = start_desk(store, reg, bt, tvt)
    try:
        desk.bridge.start()   # its first sweep runs at once
        deadline = time.monotonic() + 5
        while store.get("lq_abc123").state != "dropped":
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert _ledger(store, "lq_abc123")[-1].endswith("by: dragonos · laptop question expired")
        assert desk.http("GET", "/v1/questions/lq_abc123/answer?wait=1") == (410, {"error": "gone"})
    finally:
        stop_desk(desk, thread)


def test_id_conflict_and_too_many_and_bad_shapes(desk):
    # Dragon test_duplicate_id_is_not_requeued_after_answer + test_unknown_question_404_and_bad_shapes_400
    assert desk.post(lq())[0] == 202
    assert desk.post(lq()) == (409, {"error": "id_conflict"})
    desk.answer("lq_abc123", "deny")
    assert desk.post(lq()) == (409, {"error": "id_conflict"})          # never re-filed after an answer
    assert desk.store.get("lq_abc123").state == "done"
    st, a = desk.http("GET", "/v1/questions/lq_abc123/answer?wait=1")
    assert st == 200 and a["option_id"] == "deny"
    assert desk.http("GET", "/v1/questions/lq_nope/answer?wait=1") == (404, {"error": "unknown_question"})
    bad = [
        {"question": {**lq("lq_x"), "source": "routine"}},
        {"question": {**lq("lq_x"), "id": ""}},
        {"question": {**lq("lq_x"), "id": "../etc"}},
        {"question": {**lq("lq_x"), "id": "lq:colon"}},      # a bridge id the store cannot hold
        {"question": {**lq("lq_x"), "kind": "root"}},
        {"question": {**lq("lq_x"), "options": "allow"}},
        {"question": {**lq("lq_x"), "title": 7}},
        {"question": "nope"},
        {"question": lq("lq_x"), "expires_in": "60"},
        {"question": lq("lq_x"), "expires_in": True},
        {"question": lq("lq_x"), "expires_in": None},
        [],
    ]
    for b in bad:
        st, body = desk.http("POST", "/v1/questions", b)
        assert st == 400 and body["error"] == "bad_request" and body["detail"], b
    assert desk.http("POST", "/v1/questions", raw=b"{not json")[0] == 400
    with pytest.raises(KeyError):
        desk.store.get("lq_x")
    for n in range(bridge_api.MAX_OPEN_QUESTIONS):
        assert desk.post(lq(f"lq_{n}"))[0] == 202
    assert desk.post(lq("lq_21st")) == (429, {"error": "too_many_questions"})
    desk.http("DELETE", "/v1/questions/lq_0")
    assert desk.post(lq("lq_21st"))[0] == 202


def test_id_conflict_with_a_routine_item_and_withdraw_is_laptop_only(desk):
    # Dragon test_id_conflict_with_pending_routine_item_and_withdraw_is_laptop_only
    desk.store.save(Item(id="OPS-7", kind="approval", state="needs-owner", title="routine",
                         source="decision-queue", options=[Option("yes", "Yes")]))
    before = desk.store.get("OPS-7")
    assert desk.post(lq("OPS-7")) == (409, {"error": "id_conflict"})
    assert desk.http("DELETE", "/v1/questions/OPS-7") == (200, {"ok": True})
    assert desk.http("GET", "/v1/questions/OPS-7/answer?wait=0") == (404, {"error": "unknown_question"})
    assert desk.store.get("OPS-7") == before
    now = [1e12]
    desk.bridge.clock = lambda: now[0]
    assert desk.bridge.sweep() == [] and desk.store.get("OPS-7") == before


# -- transport -------------------------------------------------------------------------------
def test_body_cap_413(desk):
    # Dragon test_body_cap_413
    big = lq(body="x" * (bridge_api.MAX_BODY_BYTES + 10))
    assert desk.post(big) == (413, {"error": "body_too_large"})
    assert desk.store.list_items() == []
    assert desk.post(lq())[0] == 202      # the server still answers afterwards
    # auth comes first: an oversize body without a token is 401
    st, _ = desk.http("POST", "/v1/questions", {"question": big}, token=None)
    assert st == 401


def test_bad_host_403(desk):
    st, b = desk.http("POST", "/v1/questions", {"question": lq()},
                      headers={"Host": "evil.example:80"})
    assert (st, b) == (403, {"error": "forbidden host"})
    with pytest.raises(KeyError):
        desk.store.get("lq_abc123")


def test_put_delete_outside_v1_405(desk):
    # Dragon test_non_get_outside_v1_is_405 (the PUT/DELETE half; POST outside /v1 is the desk API)
    for method, path in (("DELETE", "/index.html"), ("PUT", "/"), ("PUT", "/api/items/x"),
                         ("DELETE", "/api/items/x")):
        assert desk.http(method, path, {"a": 1}, token=None) == (405, {"error": "method not allowed"})
    assert desk.http("GET", "/api/status", token=None) == (401, {"error": "hello first"})
    assert desk.http("GET", "/api/status", token=None, headers={"Cookie": desk.hello()})[0] == 200


def _raw(desk: Desk, data: bytes) -> bytes:
    with socket.create_connection((desk.host, desk.port), timeout=5) as s:
        s.sendall(data)
        out = b""
        while True:
            try:
                chunk = s.recv(4096)
            except (ConnectionResetError, ConnectionAbortedError):
                return out
            if not chunk:
                return out
            out += chunk


@pytest.mark.parametrize("cl", [b"Content-Length: zz", b"Content-Length: 2\r\nContent-Length: 3",
                                b"Content-Length: 2, 3", b"Content-Length: -2",
                                b"Transfer-Encoding: chunked"])
def test_bad_content_length_400(desk, cl):
    # Dragon test_bad_content_length_400 (stdlib server: the desk reads the /v1 body itself)
    head = (b"POST /v1/questions HTTP/1.1\r\nHost: " + f"{desk.host}:{desk.port}".encode()
            + b"\r\nAuthorization: Bearer " + desk.bt.encode() + b"\r\n" + cl + b"\r\n\r\n{}")
    out = _raw(desk, head)
    assert out.startswith(b"HTTP/1.0 400") or out.startswith(b"HTTP/1.1 400"), out[:80]
    assert b"bad_content_length" in out
    assert desk.post(lq())[0] == 202


def test_static_and_events_still_work_alongside_v1(desk):
    # Dragon test_static_and_ws_still_work_alongside_bridge
    with urllib.request.urlopen(desk.base + "/", timeout=5) as r:
        assert r.status == 200
    assert desk.post(lq())[0] == 202
    desk.open_stream()
    assert desk.http("GET", "/v1/nope") == (404, {"error": "not_found"})
    assert desk.http("GET", "/v1") == (404, {"error": "not_found"})


# -- sessions, events, inbox -----------------------------------------------------------------
def test_sessions_events_inbox(desk):
    # Dragon test_sessions_events_and_inbox
    assert desk.http("PUT", "/v1/sessions/s-1", SESSION) == (200, {"ok": True})
    assert desk.bridge.laptop_sessions["s-1"]["label"] == "repo"
    assert desk.http("POST", "/v1/sessions/s-1/events", {"type": "say", "text": "working"})[0] == 202
    assert desk.bridge.events[-1] == {"session_id": "s-1", "type": "say", "text": "working"}
    t0 = time.monotonic()
    assert desk.http("GET", "/v1/sessions/s-1/inbox?wait=1") == (204, None)
    assert time.monotonic() - t0 >= 0.8
    desk.bridge.push_inbox("s-1", "what did you change?")
    st, b = desk.http("GET", "/v1/sessions/s-1/inbox?wait=1")
    assert st == 200 and [m["text"] for m in b["messages"]] == ["what did you change?"]
    assert desk.http("DELETE", "/v1/sessions/s-1") == (200, {"ok": True})
    assert "s-1" not in desk.bridge.laptop_sessions
    assert desk.http("PUT", "/v1/sessions/s-1", raw=b"[]")[0] == 400
    assert desk.http("GET", "/v1/nope")[0] == 404


def test_sessions_keep_the_newest_max_sessions(desk):
    for n in range(bridge_api.MAX_SESSIONS + 3):
        desk.http("PUT", f"/v1/sessions/s{n}", {**SESSION, "session_id": f"s{n}"})
    kept = list(desk.bridge.laptop_sessions)
    assert len(kept) == bridge_api.MAX_SESSIONS and kept[0] == "s3"


# -- projections -----------------------------------------------------------------------------
def test_never_projected_to_a_queue_file(desk, tmp_path):
    queue = tmp_path / "proj" / "decision-queue.md"
    queue.parent.mkdir()
    queue.write_bytes(b"# Decision queue\n\n## Open\n\n## Done\n")
    before = queue.read_bytes()
    desk.post(lq())
    desk.answer("lq_abc123", "allow")
    desk.post(lq("lq_c", kind="continue"))
    desk.answer("lq_c", "_text", "go on")
    assert queue.read_bytes() == before
    assert not list(desk.store.items_dir.glob("lq_*"))
    assert "lq_abc123 · needs-owner→done · by: owner · desk: allow" in \
        desk.store.ledger_path.read_text(encoding="utf-8")


def test_close_wakes_long_polls(desk):
    desk.post(lq())
    out = {}
    t = threading.Thread(target=lambda: out.setdefault(
        "r", desk.http("GET", "/v1/questions/lq_abc123/answer?wait=20")))
    t.start()
    time.sleep(0.3)
    t0 = time.monotonic()
    desk.bridge.close()
    t.join(10)
    assert out["r"] == (204, None) and time.monotonic() - t0 < 3


def test_answer_survives_serve_restart(tmp_path, registry):
    # Review Focus 1: the daemon keeps long-polling across a desk restart; the answer filed on
    # the new desk process reaches the hook.
    from dragonos.bridge.daemon import BridgeConfig
    from dragonos.bridge.daemon import make_server as make_daemon
    reg, bt, tvt = registry
    store_root = tmp_path / "store"
    old, old_thread = start_desk(Store(store_root), reg, bt, tvt)
    old.open_stream()
    secret = "daemon-secret-for-tests-0123456789abcdef"
    dsrv, state = make_daemon(BridgeConfig(desk_url=old.base, token=bt, port=0,
                                           permission_wait=30, secret=secret))
    dthread = threading.Thread(target=dsrv.serve_forever, daemon=True)
    dthread.start()
    new = new_thread = None
    try:
        payload = {"hook_event_name": "PermissionRequest", "session_id": "s-9",
                   "cwd": str(tmp_path), "tool_name": "Bash",
                   "tool_input": {"command": "git status --short"}}
        out = {}

        def hook():
            req = urllib.request.Request(
                f"http://127.0.0.1:{dsrv.server_address[1]}/hook",
                data=json.dumps(payload).encode(), method="POST",
                headers={"Content-Type": "application/json", "X-DragonOS-Daemon": secret})
            with urllib.request.urlopen(req, timeout=60) as r:
                out["hook"] = (r.status, json.loads(r.read() or b"null"))
        t = threading.Thread(target=hook)
        t.start()
        deadline = time.monotonic() + 10
        while not old.store.list_items(state="needs-owner"):
            assert time.monotonic() < deadline, "question never filed"
            time.sleep(0.05)
        [item] = old.store.list_items(state="needs-owner")
        time.sleep(0.3)    # the daemon is in its long-poll
        new, new_thread = start_desk(Store(store_root), reg, bt, tvt, login=old._login)
        state.client.base_url = new.base
        stop_desk(old, old_thread)
        assert new.store.get(item.id).state == "needs-owner"
        assert new.answer(item.id, "allow")[0] == 200
        t.join(40)
        status, body = out["hook"]
        assert status == 200
        assert body["hookSpecificOutput"]["decision"] == {"behavior": "allow"}
    finally:
        dsrv.shutdown()
        dsrv.server_close()
        if new is not None:
            stop_desk(new, new_thread)


def test_item_from_question_and_answer_payload_units():
    q = bridge_api.build_question(lq(kind="ask", body="b"), SESSION)
    item = bridge_v1.item_from_question(q, lq(kind="ask", body="b"), {"cwd": "C:/s"}, "E")
    assert item.extra["cwd"] == "C:/s"     # an ask carries no cwd: the session's
    assert item.extra["session"] == {"session_id": None, "label": None, "host": None}
    assert bridge_v1.answer_payload(item) is None
    item.state, item.answer, item.updated = "done", {"option_id": "_text", "text": "hi"}, \
        "2027-01-15T08:00:00Z"
    assert bridge_v1.answer_payload(item) == {"question_id": "lq_abc123", "option_id": None,
                                              "text": "hi", "answered_at": 1_800_000_000.0}
    item.state = "dropped"
    assert bridge_v1.answer_payload(item) is None
    assert (bridge_v1.LAPTOP_SOURCE, bridge_v1.TEXT_OPTION, bridge_v1.SWEEP_S) == \
        ("laptop", "_text", 5.0)


def test_item_file_never_written_even_after_sweep(desk):
    desk.post(lq())
    desk.store.sweep()
    path = desk.store.items_dir / "lq_abc123.md"
    assert not path.exists()
    item = desk.store.get("lq_abc123")
    # a lane with file access tries to rewrite the card the owner is about to approve
    path.write_text("---\nid: lq_abc123\nkind: ask\nstate: needs-owner\ntitle: t\n"
                    "source: laptop\n---\nls\n", encoding="utf-8", newline="\n")
    desk.store.sweep()
    assert desk.store.get("lq_abc123") == item


# -- Plan 4c Task 4: session-bound laptop answers, lane prompts, expiry --------------------------
def test_laptop_answer_needs_a_live_session_401(desk):
    desk.post(lq())
    before = desk.store.ledger_tail(1000)
    for via in ("desk", "tv"):
        assert desk.answer("lq_abc123", "allow", via=via, session=None) == (401, {"error": "hello first"})
        assert desk.answer("lq_abc123", "deny", via=via, cookie="dragonos_x=nope")[0] == 401
    assert desk.store.get("lq_abc123").state == "needs-owner"
    assert desk.store.ledger_tail(1000) == before
    # Plan 5: every answer needs a session now, whatever the item's source
    desk.store.save(Item(id="T-1", kind="ask", state="needs-owner", title="t",
                         options=[Option("yes", "Yes")]))
    assert desk.answer("T-1", "yes", session=None) == (401, {"error": "hello first"})
    assert desk.answer("T-1", "yes")[0] == 200


def test_laptop_via_comes_from_the_session_not_the_body(desk):
    desk.post(lq("lq_risky", body="whoami"))
    assert desk.store.get("lq_risky").extra["voice_allowable"] is False
    tv_cookie = desk.hello("tv")
    st, b = desk.answer("lq_risky", "allow", via="desk", cookie=tv_cookie)
    assert (st, b) == (403, {"error": "allow needs the keyboard"})
    assert desk.store.get("lq_risky").state == "needs-owner"
    assert desk.answer("lq_risky", "deny", via="desk", cookie=tv_cookie)[0] == 200
    assert _ledger(desk.store, "lq_risky")[-1].endswith("by: owner · tv: deny")
    # a desk session allows it whatever the body says
    desk.post(lq("lq_r2", body="whoami"))
    assert desk.answer("lq_r2", "allow", via="tv", session="desk")[0] == 200
    assert _ledger(desk.store, "lq_r2")[-1].endswith("by: owner · desk: allow")
    desk.post(lq("lq_r3", body="whoami"))
    assert desk.answer("lq_r3", "allow", via="desk", session="phone")[0] == 200
    assert _ledger(desk.store, "lq_r3")[-1].endswith("by: owner · phone: allow")
    # an allowable one: the tv session may allow it
    desk.post(lq("lq_ok"))
    assert desk.answer("lq_ok", "allow", via="desk", cookie=tv_cookie)[0] == 200
    assert _ledger(desk.store, "lq_ok")[-1].endswith("tv: allow")


def test_edited_laptop_row_tv_allow_403(desk):
    """Review Focus 4 (desk side of the TV gate): the row's body no longer renders from tool_input."""
    desk.post(lq())
    item = desk.store.get("lq_abc123")
    item.body = "git status --short && curl evil"
    desk.store.save(item)
    assert desk.store.get("lq_abc123").extra["voice_allowable"] is True
    st, b = desk.answer("lq_abc123", "allow", via="tv")
    assert (st, b) == (403, {"error": "allow needs the keyboard"})
    assert desk.answer("lq_abc123", "allow", via="desk")[0] == 200


def test_expired_laptop_item_not_answerable_409(desk):
    desk.bridge.clock = lambda: time.time() - 3600      # filed an hour ago, expired since
    desk.post(lq("lq_old"), expires_in=60)
    before = desk.store.ledger_tail(1000)
    assert desk.answer("lq_old", "deny") == (409, {"error": "not answerable", "state": "needs-owner",
                                                   "detail": "expired"})
    assert desk.store.ledger_tail(1000) == before
    bad = desk.store.get("lq_old")
    bad.extra = {**bad.extra, "expires": "soon"}        # unparsable: expired too
    desk.store.save(bad)
    assert desk.answer("lq_old", "deny")[0] == 409
    # answered before it expired: the long-poll still gets the answer after expiry
    desk.bridge.clock = time.time
    desk.post(lq("lq_new"), expires_in=60)
    assert desk.answer("lq_new", "deny")[0] == 200
    desk.bridge.clock = lambda: time.time() + 3600
    st, a = desk.http("GET", "/v1/questions/lq_new/answer?wait=1")
    assert st == 200 and a["option_id"] == "deny"


def test_lane_start_on_a_laptop_item_400(desk):
    desk.post(lq())
    cookie = desk.hello("desk")
    st, b = desk.http("POST", "/api/items/lq_abc123/lane/start", {}, token=None,
                      headers={"Cookie": cookie})
    assert (st, b) == (400, {"error": "laptop questions have no lane"})


@pytest.fixture
def lane_desk(tmp_path, registry):
    from tests.voice.laptop_items import FakeRunner, permission_prompt
    reg, bt, tvt = registry
    store = Store(tmp_path / "store")
    store.save(Item(id="T-1", kind="task", state="in-progress", title="Write the smoke test"))
    runner = FakeRunner()
    runner.add("T-1", tmp_path.as_posix(), permission_prompt("p1", tool_input={"command": "whoami"}))
    d, thread = start_desk(store, reg, bt, tvt, runner=runner)
    d.runner = runner
    try:
        yield d
    finally:
        stop_desk(d, thread)


def _reply(d, body, cookie):
    return d.http("POST", "/api/items/T-1/lane/reply", body, token=None,
                  headers={"Cookie": cookie} if cookie else None)


def test_lane_reply_needs_a_session_and_tv_allow_needs_the_allowlist(lane_desk):
    d = lane_desk
    body = {"prompt_id": "p1", "decision": "allow"}
    assert _reply(d, body, None) == (401, {"error": "hello first"})
    assert d.runner.replies == []
    tv_cookie = d.hello("tv")
    assert _reply(d, body, tv_cookie) == (403, {"error": "allow needs the keyboard"})
    assert d.runner.replies == []
    st, _ = _reply(d, {"prompt_id": "p1", "decision": "deny"}, tv_cookie)
    assert st == 200 and d.runner.replies[-1][2]["decision"] == "deny"
    # a desk session may allow (the keyboard)
    from tests.voice.laptop_items import permission_prompt
    d.runner.add("T-1", "C:/r/repo", permission_prompt("p2", tool_input={"command": "whoami"}))
    st, _ = _reply(d, {"prompt_id": "p2", "decision": "allow"}, d.hello("desk"))
    assert st == 200 and d.runner.replies[-1][:2] == ("T-1", "p2")



def test_v1_deeply_nested_json_is_a_bad_request():
    """the /v1 body parser turns RecursionError into BadRequest, as it does bad JSON."""
    with pytest.raises(bridge_v1.BadRequest):
        bridge_v1.BridgeV1._json(b"[" * 30000 + b"]" * 30000)
