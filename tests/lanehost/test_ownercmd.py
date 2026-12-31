"""Hook v3 H-R1 (Task 17): the owner-command card on the laptop lane host, against a real served box (serve role
``vps``): the confirmed command runs in PowerShell 7 in the folder, under the host's own environment, and its
redacted last lines come back as the card's thread; the card closes with the code, or on the timeout."""
from __future__ import annotations

import http.client
import json
import os
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragonos.config import Config, SessionsConfig
from dragonos.desk.events import EventHub
from dragonos.desk.server import make_server
from dragonos.gate.install import shim_dir
from dragonos.lanehost import ownercmd
from dragonos.lanehost.client import BoxClient
from dragonos.lanehost.main import LaneHost
from dragonos.lanes.records import OWNER_COMMAND
from dragonos.lanes.runner import Runner
from dragonos.store.store import Store
from lanes.fake import make_factory
from surfaces import OWNER

pytestmark = pytest.mark.skipif(shutil.which("pwsh") is None, reason="PowerShell 7 (pwsh) is not installed")


def wait(cond, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


def call(s, method, path, body=None, *, cookie=None, token=None):
    host, port = s.server.server_address[:2]
    conn = http.client.HTTPConnection(host, port, timeout=10)
    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    if token:
        headers["Authorization"] = f"Bearer {token}"
    conn.request(method, path, None if body is None else json.dumps(body).encode("utf-8"), headers)
    r = conn.getresponse()
    out = json.loads(r.read().decode("utf-8") or "null")
    conn.close()
    return r.status, out


@pytest.fixture
def served(tmp_path, login):
    saved = dict(os.environ)
    root = tmp_path / "My Projects"
    (root / "work").mkdir(parents=True)
    store = Store(tmp_path / "store")
    cfg = Config(store=store.root, port=0, host_role="vps", lane_hosts=["vps"], remote_lane_hosts=["laptop"],
                 surface=OWNER, sessions=SessionsConfig(laptop_root=root))
    runner = Runner(store, cfg, client_factory=make_factory({}, []))
    runner.start_thread()
    hub = EventHub()
    hub.bind_bus(store.bus)
    server = make_server(store, cfg, runner=runner, hub=hub)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    url = "http://%s:%d" % server.server_address[:2]
    lcfg = Config(store=tmp_path / "unused-store", host_role="vps", lane_hosts=["vps"], desk_url=url,
                  sessions=SessionsConfig(laptop_root=root))
    lap = LaneHost(lcfg, BoxClient(url, server.devices.add("lap", "laptop"), timeout=5),
                   runner_factory=lambda st, c, *, lanes: Runner(st, c, lanes=lanes,
                                                                 client_factory=make_factory({}, [])),
                   root=tmp_path / "lap", sleep=lambda _s: None)
    lap.start()
    s = SimpleNamespace(server=server, store=store, runner=runner, records=runner.session_records, lap=lap,
                        root=root, folder=(root / "work").as_posix(), cookie=login(server, "phone"))
    try:
        yield s
    finally:
        lap.close(timeout=1)
        server.shutdown()
        hub.close()
        server.server_close()
        thread.join(timeout=5)
        runner.shutdown()
        os.environ.clear()
        os.environ.update(saved)


def _confirmed(s, command: str, folder: str | None = None) -> dict:
    body = {"command": command, "folder": folder or s.folder}
    status, out = call(s, "POST", "/api/sessions/owner-command", body, cookie=s.cookie)
    assert status == 409 and out["error"] == "card-only", out
    assert command in out["payload_text"] and "PowerShell 7, as you" in out["payload_text"]
    status, out = call(s, "POST", "/api/sessions/owner-command", {**body, "confirm": out["payload_digest"]},
                       cookie=s.cookie)
    assert status == 201, out
    return out


def _ran(s, sid: str):
    """The laptop took the work, the command ended there, and its record is at serve."""
    assert s.lap.poll_once(wait=0) == 1
    wait(lambda: (s.lap.runner.session_records.get(sid) or SimpleNamespace(state="")).state == "closed")
    assert s.lap.mirror.flush()
    rec = s.records.get(sid)
    card = next(c for c in rec.end_cards if c["kind"] == OWNER_COMMAND)
    texts = [e["text"] for e in s.records.transcript(sid) if e.get("kind") == "text"]
    notes = [e["text"] for e in s.records.transcript(sid) if e.get("kind") == "note"]
    return rec, card, texts, notes


def test_owner_command_runs_and_returns_output(served):
    s = served
    shims = shim_dir(s.lap.cfg)   # the gate's shim dir on the host's PATH: never on the owner command's
    os.environ["PATH"] = str(shims) + os.pathsep + os.environ.get("PATH", "")
    frames: list = []
    put = s.lap.frames.put
    s.lap.frames.put = lambda sid, frame: (frames.append(dict(frame)), put(sid, frame))[1]
    out = _confirmed(s, "Write-Output 'hello from pwsh'; Write-Output (Get-Location).Path; "
                        "Write-Output $env:PATH; exit 3")
    sid = out["sid"]
    assert s.records.get(sid).kind == OWNER_COMMAND
    assert s.runner.session_work("laptop")[0]["action"] == "session_owner_command"
    rec, card, texts, notes = _ran(s, sid)
    assert (rec.state, rec.host, card["state"], card["code"], card["line"]) == ("closed", "laptop", "closed", 3,
                                                                                "exit 3")
    out_text = "\n".join(texts)
    assert "hello from pwsh" in out_text
    assert Path(out_text.splitlines()[1]).resolve() == (s.root / "work").resolve()   # ran in the folder
    assert str(shims) not in out_text   # no gate on the owner's command
    assert notes[-1] == "exit 3"
    assert frames[-2:] == [{"type": "text", "text": "exit 3"}, {"type": "done"}]   # the done push reads the line
    assert s.runner.session_work("laptop") == []   # acked: never run twice
    status, body = call(s, "POST", f"/api/sessions/{sid}/send", {"text": "again"}, cookie=s.cookie)
    assert status == 409   # no model, no turn


def test_owner_command_output_is_redacted(served):
    s = served
    # The token is built inside PowerShell: no credential-shaped literal in this file (the leak guard).
    out = _confirmed(s, "1..300 | ForEach-Object { \"line $_\" }; Write-Output ('ghp_' + ('A' * 36)); "
                        "Write-Output 'Authorization: Bearer s3cr3tvalue'; Write-Output 'https://x/?token=abc'")
    rec, card, texts, notes = _ran(s, out["sid"])
    text = "\n".join(texts)
    assert card["code"] == 0
    assert "ghp_" + "A" * 36 not in text and "s3cr3tvalue" not in text and "token=abc" not in text
    assert "Bearer ***" in text and "token=***" in text and "***" in text.splitlines()[-3]
    lines = text.splitlines()
    assert len(lines) <= ownercmd.TAIL_LINES and "line 300" in text and "line 100\n" not in text + "\n"
    assert len(text.encode("utf-8")) <= ownercmd.TAIL_BYTES
    capped = ownercmd.cap_tail([("x" * 100) for _ in range(150)])
    assert len(capped.encode("utf-8")) <= ownercmd.TAIL_BYTES


def test_owner_command_timeout_closes_the_card(served):
    s = served
    s.lap.OWNER_TIMEOUT_S = 3
    out = _confirmed(s, "Write-Output 'before'; Start-Sleep -Seconds 60; Write-Output 'after'")
    started = time.monotonic()
    rec, card, texts, notes = _ran(s, out["sid"])
    assert time.monotonic() - started < 30
    assert (rec.state, card["state"], card["code"], card["line"]) == ("closed", "closed", None,
                                                                      "timed out after 3 s")
    assert notes[-1] == "timed out after 3 s"
    assert "before" in "\n".join(texts) and "after" not in "\n".join(texts)


# -- fix round 1 ------------------------------------------------------------------------------------------------
TOKEN = "ghp_" + "A" * 36   # built at run time: no credential-shaped literal in this file (the leak guard)


def test_owner_command_byte_cut_never_leaves_a_token_suffix():
    """Each line is cleaned whole before the cap, and the line the 8 kB cut lands in is dropped whole."""
    keep = ownercmd._Lines()
    for line in (f"token {TOKEN} end", "Authorization: Bearer s3cr3tvalue", "z" * (ownercmd.TAIL_BYTES - 20)):
        # the 8 kB cut lands 19 bytes into "Authorization: Bearer ***"
        keep.feed(line.encode("utf-8") + b"\n")
    keep.end()
    tail = ownercmd.cap_tail(keep.snapshot())
    assert "A" * 8 not in tail and "s3cr3t" not in tail and "cr3tvalue" not in tail
    assert tail.startswith("z") and len(tail.encode("utf-8")) <= ownercmd.TAIL_BYTES
    # Uncleaned text cut mid-token: the partial first line goes, never a bare suffix.
    raw = ownercmd.cap_tail([f"x {TOKEN}", "z" * (ownercmd.TAIL_BYTES - 10)])
    assert raw == "z" * (ownercmd.TAIL_BYTES - 10)


def test_owner_command_split_long_line_is_never_cut():
    """A line over LINE_CAP arrives in readline pieces: it is left out whole (a piece could hold half a token); a
    line split into pieces under the cap is cleaned whole."""
    keep = ownercmd._Lines()
    head = b"x" * (ownercmd.LINE_CAP - 5) + TOKEN[:5].encode()
    keep.feed(head)                                   # no newline: the line goes on
    keep.feed(TOKEN[5:].encode() + b" more\n")
    keep.feed(b"Authorization: Bear")
    keep.feed(b"er s3cr3tvalue\n")
    keep.feed(b"last")
    keep.end()
    lines = keep.snapshot()
    assert lines == [ownercmd.LONG_LINE, "Authorization: Bearer ***", "last"]
    assert not any(TOKEN[5:] in ln for ln in lines)


def test_owner_command_closed_before_pickup_never_runs(served, tmp_path):
    s = served
    marker = s.root / "work" / "ran.txt"
    command = f"Set-Content -Path '{marker.as_posix()}' -Value ran"
    out = _confirmed(s, command)
    sid = out["sid"]
    card_id = s.records.get(sid).end_cards[0]["id"]
    assert call(s, "POST", f"/api/sessions/{sid}/close", {}, cookie=s.cookie)[0] == 200
    assert s.lap.poll_once(wait=0) == 0               # the waiting work was cancelled
    # A delivery that reached the host anyway: serve's record is closed, so it never runs.
    forged = {"sid": sid, "action": "session_owner_command",
              "entry": {"id": "late-1", "type": "owner-command", "command": command, "folder": s.folder,
                        "card_id": card_id}}
    assert s.lap._session_work(forged) == 1
    assert s.lap._acked["late-1"]["error"].startswith("serve holds no such owner command")
    time.sleep(0.5)
    assert not marker.exists() and s.lap.runner.session_records.get(sid) is None
    assert s.records.get(sid).state == "closed"


def test_owner_command_orphan_closes_on_start(served):
    s = served
    from dragonos.lanehost.sessionwork import OWNER_RESTART_LINE
    from dragonos.lanes.records import Session
    card = {"id": "c1", "kind": OWNER_COMMAND, "command": "dir", "folder": s.folder, "state": "running"}
    s.lap.runner.session_records.save(Session(sid="S-77", name="Run: dir", host="laptop", folder=s.folder,
                                              mode="ask", state="working", kind=OWNER_COMMAND, end_cards=[card]))
    s.lap._end_owner_orphans()
    rec = s.lap.runner.session_records.get("S-77")
    assert rec.state == "closed" and rec.closed
    assert (rec.end_cards[0]["state"], rec.end_cards[0]["code"], rec.end_cards[0]["line"]) == \
        ("closed", None, OWNER_RESTART_LINE)
    notes = [e["text"] for e in s.lap.runner.session_records.transcript("S-77") if e.get("kind") == "note"]
    assert notes[-1] == OWNER_RESTART_LINE


def test_owner_command_bad_folder_is_not_run(served):
    s = served
    out = _confirmed(s, "Write-Output hi", folder=(s.root / "missing").as_posix())   # under the root, not there
    sid = out["sid"]
    rec, card, texts, notes = _ran(s, sid)
    assert rec.state == "closed" and card["state"] == "closed" and card["code"] is None
    assert card["line"].startswith("not run: folder not found") and notes[-1] == card["line"]
    assert texts == []
    acks = [e for e in s.lap.runner.session_records.transcript(sid) if e.get("kind") == "delivered"]
    assert len(acks) == 1 and acks[0]["error"].startswith("folder not found")
    assert s.runner.session_work("laptop") == []
