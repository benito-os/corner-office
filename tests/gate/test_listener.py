"""Task 6: the host side of the gate. A ``Runner`` with a scripted client (no SDK process), one live owner session,
its listener opened by the runner at connect, and requests sent as the shim sends them."""
from __future__ import annotations

import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
from concurrent.futures import Future

import pytest

from dragonos.config import Config
from dragonos.gate import protocol as P
from dragonos.gate.effects import Effect
from dragonos.gate.listener import GateServer, allow_key
from dragonos.lanes.modes import BYPASS_SUFFIX
from dragonos.lanes.runner import Runner
from dragonos.store.store import Store
from tests.lanes.fake import init, make_factory, result

SID = "S-1"
PUSH = ["push", "-f", "origin", "feat:main"]


def wait_for(pred, timeout: float = 5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = pred()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def transport():
    return "tcp"


@pytest.fixture
def wait_s():
    return 5.0


@pytest.fixture
def runner_with_session(store_root, tmp_path, clock, transport, wait_s):
    saved = dict(os.environ)   # a session connect strips CLAUDE* markers from os.environ
    store = Store(store_root)
    cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"],
                 lanes_dir=store.root.parent / "lanes")
    r = Runner(store, cfg, client_factory=make_factory({0: [init("c-1"), result("c-1")]}, []))
    state = tempfile.mkdtemp(prefix="dg") if transport == "unix" else tmp_path / "gate"
    r.gate_server = GateServer(r, state_dir=state, wait_s=wait_s, transport=transport, clock=clock,
                               bin_dir="/shims")
    r.start_thread()
    folder = tmp_path / "work"
    folder.mkdir()
    sid = r.session_create(name="w", host="laptop", folder=folder.as_posix(), mode="auto").sid
    assert sid == SID
    r.session_send(sid, "hello")
    wait_for(lambda: r.session_records.get(SID).state == "idle")
    yield r
    r.shutdown()
    os.environ.clear()
    os.environ.update(saved)


class GateClient:
    """Sends requests as the shim does, with the env the runner's listener handed the session."""

    def __init__(self, runner):
        self.runner = runner

    @property
    def env(self) -> dict:
        return self.runner._owner_sessions[SID].gate_env

    def _payload(self, tool="git", effect="would force-update origin/main", rule="git-push", argv=None,
                 fingerprint="fp", sid=SID, key=None, cwd="/w") -> bytes:
        return P.request(sid, self.env[P.ENV_KEY] if key is None else key, tool,
                         list(PUSH if argv is None else argv), cwd, Effect(rule, effect), fingerprint)

    def _connect(self) -> socket.socket:
        endpoint = self.env[P.ENV_GATE]
        if endpoint.startswith("tcp:"):
            host, _, port = endpoint[4:].rpartition(":")
            return socket.create_connection((host, int(port)), timeout=5)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(endpoint)
        return s

    def send(self, timeout: float = 10, **kw) -> dict:
        s = self._connect()
        try:
            s.sendall(self._payload(**kw))
            s.settimeout(timeout)
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    raise AssertionError("closed without a reply")
                buf += chunk
            return json.loads(buf.split(b"\n", 1)[0])
        finally:
            s.close()

    def send_async(self, **kw) -> Future:
        fut: Future = Future()

        def run():
            try:
                fut.set_result(self.send(**kw))
            except BaseException as e:  # noqa: BLE001
                fut.set_exception(e)
        threading.Thread(target=run, daemon=True).start()
        return fut

    def send_and_drop(self, **kw) -> None:
        """The Bash tool's own timeout kills the shim: the request goes in, the connection closes at once."""
        s = self._connect()
        s.sendall(self._payload(**kw))
        s.close()


@pytest.fixture
def gate_client(runner_with_session):
    return GateClient(runner_with_session)


def pending(r):
    return r.session_records.get(SID).pending


def allow_pending(r, sid=SID, decision="allow"):
    rec = wait_for(lambda: r.session_records.get(sid).pending)
    r.session_reply(sid, rec.id, decision=decision)


def cards_raised(r, sid=SID) -> int:
    return sum(1 for e in r.session_records.transcript(sid)
               if e.get("kind") == "prompt" and str(e.get("tool", "")).startswith("gate:"))


def set_mode(r, sid, mode):
    r.session_set_mode(sid, mode)
    wait_for(lambda: r._owner_sessions[sid].gate.mode == mode)


# -- the card -------------------------------------------------------------

def test_open_env_names_the_endpoint_wait_and_bin(runner_with_session, gate_client):
    env = gate_client.env
    assert env[P.ENV_GATE].startswith("tcp:127.0.0.1:") and len(env[P.ENV_KEY]) == 32
    assert env[P.ENV_WAIT] == "5" and env[P.ENV_BIN] == "/shims"
    assert env[P.ENV_FOLDER].endswith("work")


def test_listed_request_raises_a_gate_card(runner_with_session, gate_client):
    fut = gate_client.send_async(tool="git", effect="would force-update origin/main", rule="git-push")
    rec = wait_for(lambda: pending(runner_with_session))
    assert rec.tool == "gate:git" and rec.input["effect"] == "would force-update origin/main"
    assert rec.input["command"] == "push -f origin feat:main" and rec.input["cwd"] == "/w"
    assert runner_with_session.session_records.get(SID).state == "asks"
    runner_with_session.session_reply(SID, rec.id, decision="allow")
    r = fut.result(5)
    assert r["decision"] == "allow" and r["mode"] == "auto"


def test_owner_deny_is_a_deny_with_the_desk_reason(runner_with_session, gate_client):
    fut = gate_client.send_async()
    allow_pending(runner_with_session, decision="deny")
    r = fut.result(5)
    assert r["decision"] == "deny" and r["reason"] == "owner denied in the desk"


def test_bypass_denies_without_a_card(runner_with_session, gate_client):
    set_mode(runner_with_session, SID, "bypass")
    r = gate_client.send(tool="git", effect="would force-update origin/main")
    assert r["decision"] == "deny" and BYPASS_SUFFIX in r["reason"]
    assert r["reason"] == f"would force-update origin/main: {BYPASS_SUFFIX}" and r["mode"] == "bypass"
    assert runner_with_session.session_records.get(SID).pending is None
    assert cards_raised(runner_with_session) == 0


def test_allow_after_shim_died_is_remembered(runner_with_session, gate_client):   # Review Focus 2
    gate_client.send_and_drop(tool="git", argv=["push", "-f", "origin", "feat:main"], fingerprint="fp")
    allow_pending(runner_with_session, SID)
    r = gate_client.send(tool="git", argv=["push", "-f", "origin", "feat:main"], fingerprint="fp")
    assert r["decision"] == "allow" and cards_raised(runner_with_session, SID) == 1
    key = allow_key(SID, "git", PUSH, "/w", "fp")
    assert runner_with_session.gate_server.remembered(key)


@pytest.mark.parametrize("wait_s", [0.3])
def test_no_answer_in_wait_s_is_pending_and_the_card_stays(runner_with_session, gate_client):
    r = gate_client.send()
    assert r["decision"] == "pending" and r["mode"] == "auto"
    assert pending(runner_with_session) is not None   # the card stays open on the phone
    allow_pending(runner_with_session)
    wait_for(lambda: pending(runner_with_session) is None)
    assert gate_client.send()["decision"] == "allow" and cards_raised(runner_with_session) == 1


def test_changed_effect_cards_again(runner_with_session, gate_client):
    fut = gate_client.send_async(fingerprint="fp")
    allow_pending(runner_with_session)
    assert fut.result(5)["decision"] == "allow"
    fut = gate_client.send_async(fingerprint="fp2")   # same argv, the dry run now measures something else
    allow_pending(runner_with_session)
    assert fut.result(5)["decision"] == "allow" and cards_raised(runner_with_session) == 2


def test_remembered_allow_expires(runner_with_session, gate_client, clock):
    fut = gate_client.send_async()
    allow_pending(runner_with_session)
    assert fut.result(5)["decision"] == "allow"
    clock.t += 599
    assert gate_client.send()["decision"] == "allow" and cards_raised(runner_with_session) == 1
    clock.t += 2   # 601 s after the allow
    fut = gate_client.send_async()
    allow_pending(runner_with_session)
    assert fut.result(5)["decision"] == "allow" and cards_raised(runner_with_session) == 2


def test_two_shim_requests_queue_on_the_prompt_lock(runner_with_session, gate_client):   # Review Focus 3
    r = runner_with_session
    a = gate_client.send_async(argv=["push", "-f", "origin", "a:main"], effect="would force-update origin/main")
    first = wait_for(lambda: pending(r))
    b = gate_client.send_async(argv=["push", "-f", "origin", "b:main"], effect="would delete origin/b")
    time.sleep(0.3)
    assert pending(r).id == first.id and cards_raised(r) == 1   # one card at a time: the second waits
    r.session_reply(SID, first.id, decision="allow")
    assert a.result(5)["decision"] == "allow"
    second = wait_for(lambda: (p := pending(r)) is not None and p.id != first.id and p)
    assert second.input["effect"] == "would delete origin/b"
    r.session_reply(SID, second.id, decision="deny")
    assert b.result(5)["decision"] == "deny" and cards_raised(r) == 2


def test_tcp_wrong_key_is_denied(runner_with_session, gate_client):
    r = gate_client.send(key="0" * 32)
    assert r == {"decision": "deny", "reason": "bad key", "mode": ""}
    assert cards_raised(runner_with_session) == 0


def test_unknown_sid_is_denied(runner_with_session, gate_client):
    r = gate_client.send(sid="S-99")
    assert r["decision"] == "deny" and r["reason"] == "unknown session"
    assert cards_raised(runner_with_session) == 0


def test_malformed_line_is_denied(runner_with_session, gate_client):
    s = gate_client._connect()
    try:
        s.sendall(b'{"v": 1}\n')
        s.settimeout(5)
        assert json.loads(s.recv(4096).split(b"\n", 1)[0])["decision"] == "deny"
    finally:
        s.close()


def test_park_closes_the_listener_and_a_reconnect_opens_it_again(runner_with_session):
    r = runner_with_session
    assert r.gate_server.is_open(SID)
    r.session_park(SID)
    wait_for(lambda: not r.gate_server.is_open(SID))
    r.session_send(SID, "again")
    wait_for(lambda: r.gate_server.is_open(SID) and SID in r._owner_sessions)


def test_no_gate_server_leaves_the_session_without_gate_env(store_root, tmp_path):
    saved = dict(os.environ)
    store = Store(store_root)
    cfg = Config(store=store.root, host_role="laptop", lane_hosts=["laptop", "vps"],
                 lanes_dir=store.root.parent / "lanes")
    r = Runner(store, cfg, client_factory=make_factory({0: [init("c-1"), result("c-1")]}, []))
    r.start_thread()
    try:
        folder = tmp_path / "work"
        folder.mkdir()
        sid = r.session_create(name="w", host="laptop", folder=folder.as_posix(), mode="auto").sid
        r.session_send(sid, "hello")
        wait_for(lambda: r.session_records.get(sid).state == "idle")
        assert r.gate_server is None and r._owner_sessions[sid].gate_env == {}
    finally:
        r.shutdown()
        os.environ.clear()
        os.environ.update(saved)


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets: POSIX only")
@pytest.mark.parametrize("transport", ["unix"])
def test_socket_is_0600_and_removed_on_close(runner_with_session, gate_client):
    path = gate_client.env[P.ENV_GATE]
    assert gate_client.env[P.ENV_KEY] == ""
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    fut = gate_client.send_async()
    allow_pending(runner_with_session)
    assert fut.result(5)["decision"] == "allow"
    runner_with_session.gate_server.close(SID)
    assert not os.path.exists(path)
