import contextlib
import shutil
from pathlib import Path

import pytest

import dragonos
import json
from dragonos.cli import main

FIXTURE = Path(__file__).parent / "adapters" / "fixtures" / "garden-ops-decision-queue.md"


@pytest.fixture
def env(tree, tmp_path, monkeypatch):
    cfg = tmp_path / "cfg" / "config.yml"
    monkeypatch.setenv("DRAGONOS_CONFIG", str(cfg))
    return cfg, tree, tmp_path / "store"


def _init(env):
    cfg, tree, store = env
    assert main(["init", "--root", str(tree), "--store", str(store)]) == 0


def test_init_creates_config_and_sidecars(env, capsys):
    cfg, tree, store = env
    _init(env)
    assert cfg.exists()
    assert len(list((store / "projects").glob("*/project.yml"))) == 3
    assert "projects: 3" in capsys.readouterr().out
    assert main(["init", "--root", str(tree)]) == 0  # merges roots, keeps the store
    assert cfg.read_text(encoding="utf-8").count(tree.as_posix()) == 1


def test_import_reports_new(env, capsys):
    cfg, tree, store = env
    _init(env)
    shutil.copy(FIXTURE, tree / "work/Ops/garden-ops/decision-queue.md")
    capsys.readouterr()
    assert main(["import"]) == 0
    out = capsys.readouterr().out
    assert "files: 1" in out and "new: 0" not in out
    assert main(["import"]) == 0
    assert "new: 0" in capsys.readouterr().out


def test_import_prints_projection_branch_per_file(env, capsys):
    cfg, tree, store = env
    _init(env)
    queue = tree / "work/Ops/garden-ops/decision-queue.md"
    shutil.copy(FIXTURE, queue)
    (tree / "work/Ops/garden-ops/.git/HEAD").write_text("ref: refs/heads/feature/x\n",
                                                          encoding="utf-8")
    capsys.readouterr()
    assert main(["import"]) == 0
    out = capsys.readouterr().out
    assert f"{queue.resolve().as_posix()}: projected: 0 (branch: feature/x)" in out


def test_status_counts(env, capsys):
    _init(env)
    shutil.copy(FIXTURE, env[1] / "work/Ops/garden-ops/decision-queue.md")
    main(["import"])
    capsys.readouterr()
    assert main(["status"]) == 0
    assert "needs-owner: 1" in capsys.readouterr().out


def test_status_errors_exit_1(env, capsys):
    _init(env)
    (env[2] / "projects" / "bad").mkdir()
    (env[2] / "projects" / "bad" / "project.yml").write_text("- x\n", encoding="utf-8")
    assert main(["status"]) == 1
    assert "errors: 1" in capsys.readouterr().out


def test_commands_sweep_once_after_opening(env, capsys, monkeypatch):
    from dragonos.store.store import Store
    _init(env)
    (env[2] / "items" / "BAD-1.md").write_text("---\nid: BAD-1\n", encoding="utf-8")
    calls = []
    real = Store.sweep
    monkeypatch.setattr(Store, "sweep", lambda self: calls.append(1) or real(self))
    assert main(["status"]) == 1            # the sweep's parse error is a status error
    assert "errors: 1" in capsys.readouterr().out
    assert calls == [1]
    assert main(["scan"]) == 0 and calls == [1, 1]


def test_scan_serve_usage(env, capsys, monkeypatch):
    assert main(["serve"]) == 1  # no config yet
    _init(env)
    assert main(["scan"]) == 0
    seen = {}

    class FakeServer:
        server_address = ("127.0.0.1", 9999)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            seen["closed"] = True

    def fake_make_server(store, cfg, runner=None, devices=None, hub=None, **kw):
        seen["port"] = cfg.port
        return FakeServer()

    import dragonos.desk.server as desk_server
    monkeypatch.setattr(desk_server, "make_server", fake_make_server)
    capsys.readouterr()
    assert main(["serve", "--port", "9999"]) == 0
    assert seen == {"port": 9999, "closed": True}
    assert "desk: http://127.0.0.1:9999/" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        main(["bogus"])
    assert e.value.code == 2


def test_serve_enables_the_gate_before_the_runner_thread(env, monkeypatch):
    """v0.13.2 Task 7 (fix round 1): box-placed item lanes run under serve's Runner, so serve installs the shims."""
    from dragonos.lanes.runner import Runner
    _init(env)
    order = []
    real_enable, real_start = Runner.enable_gate, Runner.start_thread

    def enable(self):
        order.append("enable_gate")
        return real_enable(self)

    def start(self, *a, **kw):
        order.append("start_thread")
        return real_start(self, *a, **kw)

    class FakeServer:
        server_address = ("127.0.0.1", 9998)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    import dragonos.desk.server as desk_server
    monkeypatch.setattr(Runner, "enable_gate", enable)
    monkeypatch.setattr(Runner, "start_thread", start)
    monkeypatch.setattr(desk_server, "make_server", lambda *a, **kw: FakeServer())
    assert main(["serve", "--port", "9998"]) == 0
    assert order[:2] == ["enable_gate", "start_thread"]


def test_import_finds_queues_per_project_not_templates(tree, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    bik = tree / "work/Juniper/Notes/Clover"
    (bik / ".git").mkdir(parents=True)
    (bik / "ops").mkdir()
    (bik / "ops/decision-queue.md").write_text("## Open\n\nBIK-1 · ship it\n", encoding="utf-8")
    shutil.copy(FIXTURE, tree / "work/Ops/garden-ops/decision-queue.md")
    tpl = tree / "work/Ops/garden-ops/templates/decision-queue.md"
    tpl.parent.mkdir()
    tpl.write_text("## Open\n\nTPL-1 · template line\n", encoding="utf-8")
    store = tmp_path / "store"
    assert main(["init", "--root", str(tree / "work"), "--store", str(store)]) == 0
    capsys.readouterr()
    assert main(["import"]) == 0
    assert "files: 2 " in capsys.readouterr().out
    from dragonos.store.store import Store
    s = Store(store)
    slugs = {p.path.rsplit("/", 1)[1]: p.slug for p in s.list_projects()}
    assert slugs["Clover"] == "clover" and slugs["Juniper"] == "juniper"
    by_q = {i.extra["queue_id"]: i for i in s.list_items()}
    assert "TPL-1" not in by_q
    assert by_q["BIK-1"].project == "clover" and by_q["OPS-1"].project == "garden-ops"
    s.close()


def test_find_queues_uses_host_dir(env, tmp_path):
    from dataclasses import replace

    from dragonos.cli import find_queues
    from dragonos.store.store import Store
    cfg, tree, store = env
    _init(env)
    s = Store(store)
    ops = next(p for p in s.list_projects() if p.slug == "garden-ops")
    queue = Path(ops.path) / "decision-queue.md"
    assert (queue, "garden-ops") in find_queues(s, "vps")   # legacy: path on every host
    s.save_project(replace(ops, paths={"laptop": ops.path}))
    assert all(slug != "garden-ops" for _, slug in find_queues(s, "vps"))
    assert (queue, "garden-ops") in find_queues(s, "laptop")
    box = tmp_path / "box" / "garden-ops"
    box.mkdir(parents=True)
    (box / "decision-queue.md").write_text("## Open\n\nOPS-9 · box ask\n", encoding="utf-8")
    s.save_project(replace(ops, paths={"laptop": ops.path, "vps": box.as_posix()}))
    assert (box / "decision-queue.md", "garden-ops") in find_queues(s, "vps")
    s.close()


# -- final review: I5, I7, per-file import errors ------------------------------

def test_status_with_unicode_ledger_piped_exits_0(env):
    import os
    import subprocess
    import sys
    cfg, tree, store = env
    from dragonos.store.items import Item
    from dragonos.store.store import Store
    _init(env)
    s = Store(store)   # the ledger lives in store.db: write the line through the store
    s.save(Item(id="AB-1@x", kind="ask", state="needs-owner", title="t"))
    s.transition("AB-1@x", "done", by="owner", note="desk: yes")
    s.close()
    child_env = {k: v for k, v in os.environ.items()
                 if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    child_env["DRAGONOS_CONFIG"] = str(cfg)
    repo = Path(__file__).parent.parent
    proc = subprocess.run([sys.executable, "-m", "dragonos.cli", "status"], cwd=repo,
                          env=child_env, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert "needs-owner→done · by: owner" in proc.stdout.decode("utf-8")


@pytest.mark.parametrize("host", ["0.0.0.0", "::", ""])
def test_serve_refuses_wildcard_hosts(env, capsys, host):
    import dragonos.config as cfgmod
    _init(env)
    cfg = cfgmod.load(env[0]); cfg.host = host; cfgmod.save(cfg, env[0])
    capsys.readouterr()
    assert main(["serve", "--port", "0"]) == 2
    err = capsys.readouterr().err
    assert "refusing to serve on" in err and "bind one address" in err


class _FakeServer:
    server_address = ("127.0.0.1", 1)

    def serve_forever(self):
        raise KeyboardInterrupt

    def server_close(self):
        pass


def _serve_on(env, monkeypatch, host):
    import dragonos.config as cfgmod
    import dragonos.desk.server as desk_server
    _init(env)
    seen = []
    monkeypatch.setattr(desk_server, "make_server",
                        lambda s, c, **kw: seen.append(c.host) or _FakeServer())
    cfg = cfgmod.load(env[0]); cfg.host = host; cfgmod.save(cfg, env[0])
    assert main(["serve"]) == 0
    assert seen == [host]


def test_serve_accepts_tailnet_address_without_warning(env, monkeypatch, capsys):
    _serve_on(env, monkeypatch, "100.64.0.1")
    assert "warning: " not in capsys.readouterr().err


def test_serve_warns_on_public_address(env, monkeypatch, capsys):
    _serve_on(env, monkeypatch, "203.0.113.5")
    assert ("warning: 203.0.113.5 is not a tailnet or loopback address (no TLS)"
            in capsys.readouterr().err)


@pytest.mark.parametrize("host, warns", [
    ("127.0.0.1", False), ("localhost", False), ("::1", False), ("127.0.0.2", False),
    ("100.64.0.1", False), ("100.127." + "255.254", False), ("fd7a:115c:a1e0::1", False),
    ("[fd7a:115c:a1e0::1]", False), ("100.128.0.1", True), ("10.0.0.5", True),
    ("fd7a:115c:a1e1::1", True), ("desk.example", True), ("deploy-repo", True),
])
def test_check_bind_host(host, warns):
    from dragonos.cli import check_bind_host
    warning = check_bind_host(host)
    assert (warning is not None) == warns, warning
    if host in ("desk.example", "deploy-repo"):
        assert "not a tailnet address" in warning


@pytest.mark.parametrize("host", ["", "0.0.0.0", "::", "[::]", " 0.0.0.0 "])
def test_check_bind_host_refuses_wildcards(host):
    from dragonos.cli import BindRefused, check_bind_host
    with pytest.raises(BindRefused):
        check_bind_host(host)


class _Clock:
    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def test_bind_retries_until_address_appears():
    from dragonos.cli import _bind_with_retry
    clock, calls, server = _Clock(), [], object()

    def make():
        calls.append(1)
        if len(calls) <= 2:
            raise OSError(99, "Cannot assign requested address")
        return server

    assert _bind_with_retry(make, sleep=clock.sleep, clock=clock) is server
    assert clock.sleeps == [2, 2]


def test_bind_retries_on_winerror_10049():
    from dragonos.cli import _bind_with_retry
    clock, calls, server = _Clock(), [], object()

    def make():
        calls.append(1)
        if len(calls) == 1:
            e = OSError(10049, "The requested address is not valid in its context")
            e.winerror = 10049
            raise e
        return server

    assert _bind_with_retry(make, sleep=clock.sleep, clock=clock) is server
    assert clock.sleeps == [2]


def test_bind_gives_up_after_60_s():
    from dragonos.cli import BIND_RETRY_S, _bind_with_retry
    clock = _Clock()

    def make():
        raise OSError(99, "Cannot assign requested address")

    with pytest.raises(OSError) as info:
        _bind_with_retry(make, sleep=clock.sleep, clock=clock)
    assert info.value.errno == 99
    assert BIND_RETRY_S == 60 and BIND_RETRY_S <= clock.now <= BIND_RETRY_S + 2


def test_bind_reraises_other_errors_at_once():
    from dragonos.cli import _bind_with_retry
    clock = _Clock()

    def make():
        raise OSError(98, "Address already in use")

    with pytest.raises(OSError):
        _bind_with_retry(make, sleep=clock.sleep, clock=clock)
    assert clock.sleeps == []


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as info:
        main(["--version"])
    assert info.value.code == 0
    assert capsys.readouterr().out.strip() == f"dragonos {dragonos.__version__}"


def test_serve_accepts_loopback_names(env, monkeypatch):
    import dragonos.config as cfgmod
    import dragonos.desk.server as desk_server
    _init(env)
    seen = []

    class FakeServer:
        server_address = ("127.0.0.1", 1)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr(desk_server, "make_server", lambda s, c, runner=None, devices=None, hub=None, **kw: seen.append(c.host) or FakeServer())
    for host in ("127.0.0.1", "localhost", "::1"):
        cfg = cfgmod.load(env[0]); cfg.host = host; cfgmod.save(cfg, env[0])
        assert main(["serve"]) == 0
    assert seen == ["127.0.0.1", "localhost", "::1"]


def test_import_reports_failing_file_and_continues(env, capsys):
    import dragonos.config as cfgmod
    cfg, tree, store = env
    _init(env)
    good = tree / "work/Ops/garden-ops/decision-queue.md"
    shutil.copy(FIXTURE, good)
    bad = tree / "work/Juniper/Juniper/ops/decision-queue.md"
    bad.parent.mkdir()
    bad.write_bytes(b"## Open\n\nAB-1 \xff\xfe broken\n")
    capsys.readouterr()
    assert main(["import"]) == 1
    captured = capsys.readouterr()
    assert f"error: {bad.resolve().as_posix()}: " in captured.err
    assert "files: 2 " in captured.out and "new: 0" not in captured.out
    assert sorted(q.name for q in cfgmod.load(cfg).queues) == ["decision-queue.md"] * 2


def test_lanes_command_lists_and_summarises(env, monkeypatch, capsys):
    from dragonos.lanes.records import Lane, LaneStore, Prompt
    from dragonos.lanes.runner import Runner
    from dragonos.store.store import Store
    cfg, tree, store = env
    _init(env)
    monkeypatch.setattr(Runner, "start_thread",
                        lambda self, sweep=False: pytest.fail("no runner thread"))
    seeded = Store(store)
    lanes = LaneStore(seeded)
    lanes.save(Lane(item_id="AB-1", host="laptop", cwd="/p", session_id="s-1", state="stopped",
                    turns=4, last_activity="2026-10-28T10:00:00Z",
                    pending=Prompt(id="p1", kind="question", created="2026-10-28T10:00:00Z")))
    lanes.save(Lane(item_id="AB-2", host="vps", cwd="/q", state="stopped"))
    lanes.count_start("laptop")
    seeded.close()
    capsys.readouterr()
    assert main(["lanes"]) == 0
    out = capsys.readouterr().out
    assert ("AB-1  stopped   host=laptop  session=s-1  turns=4  last=2026-10-28T10:00:00Z"
            "  pending: question") in out
    assert "AB-2  stopped   host=vps  session=-  turns=0  last=-" in out
    assert out.rstrip().splitlines()[-1] == \
        "live: 0 of 3 (from records) · starts today: 1 of 15 (laptop)"


def test_lanes_command_counts_running_records_of_this_host(env, capsys):
    from dragonos.lanes.records import Lane, LaneStore
    from dragonos.store.store import Store
    _init(env)
    seeded = Store(env[2])
    lanes = LaneStore(seeded)
    lanes.save(Lane(item_id="AB-1", host="laptop", cwd="/p", state="running"))
    lanes.save(Lane(item_id="AB-2", host="laptop", cwd="/p", state="idle"))
    lanes.save(Lane(item_id="AB-3", host="vps", cwd="/p", state="running"))
    seeded.close()
    capsys.readouterr()
    assert main(["lanes"]) == 0
    assert "live: 2 of 3 (from records) · starts today: 0 of 15 (laptop)" in capsys.readouterr().out


def _fake_serve(monkeypatch, calls):
    import dragonos.desk.server as desk_server
    from dragonos.lanes.runner import Runner

    class FakeServer:
        server_address = ("127.0.0.1", 9999)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            calls.append("server_close")

    def fake_make_server(store, cfg, runner=None, devices=None, hub=None, **kw):
        calls.append(("make_server", type(runner).__name__))
        return FakeServer()

    monkeypatch.setattr(desk_server, "make_server", fake_make_server)
    # v0.12.1 R6: serve sweeps leftover worktrees; "start_thread" is recorded only with sweep=True.
    monkeypatch.setattr(Runner, "start_thread", lambda self, sweep=False: calls.append(
        "start_thread" if sweep else "start_thread, no sweep"))
    monkeypatch.setattr(Runner, "shutdown", lambda self: calls.append("shutdown"))


@pytest.mark.parametrize("var", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_serve_warns_when_api_key_set(env, monkeypatch, capsys, var):
    import dragonos.config as cfgmod
    _init(env)
    cfg = cfgmod.load(env[0]); cfg.orchestrator = True; cfgmod.save(cfg, env[0])   # init writes it off
    calls = []
    _fake_serve(monkeypatch, calls)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv(var, "x")
    capsys.readouterr()
    assert main(["serve", "--port", "9999"]) == 0
    captured = capsys.readouterr()
    assert (f"warning: {var} is set; lanes would bill the API, not your subscription"
            in captured.err)
    assert calls == [("make_server", "Runner"), "start_thread", "shutdown", "server_close"]
    lines = captured.out.splitlines()
    assert lines[0] == "desk: http://127.0.0.1:9999/"
    assert lines[1] == "lanes: host laptop, serving laptop, vps, cli bundled"
    assert lines[2] == ("orchestrator: every 20 min, brief at 7:00, idle ticks 3, "
                        "tick ceiling 48")


def test_serve_prints_orchestrator_off(env, monkeypatch, capsys):
    import dragonos.config as cfgmod
    _init(env)
    cfg = cfgmod.load(env[0]); cfg.orchestrator = False; cfgmod.save(cfg, env[0])
    _fake_serve(monkeypatch, [])
    capsys.readouterr()
    assert main(["serve"]) == 0
    assert capsys.readouterr().out.splitlines()[2] == "orchestrator: off"


def test_serve_port_in_use_exits_2(env, monkeypatch, capsys):
    import errno

    import dragonos.desk.server as desk_server
    from dragonos.lanes.runner import Runner
    _init(env)
    calls = []

    def busy(store, cfg, runner=None, devices=None, hub=None, **kw):
        raise OSError(errno.EADDRINUSE, "address in use")

    monkeypatch.setattr(desk_server, "make_server", busy)
    monkeypatch.setattr(Runner, "start_thread", lambda self, sweep=False: calls.append("start_thread"))
    monkeypatch.setattr(Runner, "shutdown", lambda self: calls.append("shutdown"))
    capsys.readouterr()
    assert main(["serve", "--port", "9999"]) == 2
    assert "port 9999 is already in use (another dragonos serve?)" in capsys.readouterr().err
    assert calls == []   # bind first: the runner thread never starts


def test_serve_port_in_use_leaves_the_first_serves_lanes_alone(env, monkeypatch, capsys):
    """A second serve that cannot bind must not mark the first serve's live lanes stale."""
    import errno

    import dragonos.desk.server as desk_server
    from dragonos.lanes.records import ORCHESTRATOR_ID, Lane, LaneStore
    from dragonos.store.store import Store
    _init(env)
    seeded = Store(env[2])
    lanes = LaneStore(seeded)
    lanes.save(Lane(item_id="AB-1", host="laptop", cwd="/p", state="running"))
    lanes.save(Lane(item_id=ORCHESTRATOR_ID, host="laptop", cwd="/o", state="idle",
                    orch={"last_tick": "2026-10-28T10:00:00Z", "paused": ""}))
    ledger_before = (env[2] / "ledger.md").read_text(encoding="utf-8")

    def busy(store, cfg, runner=None, devices=None, hub=None, **kw):
        raise OSError(errno.EADDRINUSE, "address in use")

    monkeypatch.setattr(desk_server, "make_server", busy)   # the real start_thread stays
    assert main(["serve", "--port", "9999"]) == 2
    assert lanes.get("AB-1").state == "running"
    assert lanes.get(ORCHESTRATOR_ID).state == "idle"
    assert not (env[2] / "orchestrator" / "CLAUDE.md").exists()   # _orch_init never ran
    assert (env[2] / "ledger.md").read_text(encoding="utf-8") == ledger_before
    seeded.close()


@pytest.mark.skipif(__import__("os").name != "nt",
                    reason="SO_REUSEADDR lets two sockets share a port only on Windows")
def test_make_server_refuses_a_bound_port(tmp_path):
    import socket

    from dragonos.config import Config
    from dragonos.desk.server import make_server
    from dragonos.store.store import Store
    (tmp_path / "s").mkdir()
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # A first server that allows address reuse, as ThreadingHTTPServer does by default:
    # on Windows a second SO_REUSEADDR socket would silently share its port.
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    store = Store(tmp_path / "s")
    try:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        port = holder.getsockname()[1]
        with pytest.raises(OSError):
            server = make_server(store, Config(store=tmp_path / "s", port=port))
            server.server_close()
    finally:
        holder.close()
        store.close()


def _fake_tick(monkeypatch, calls, views, *, on_tick=None):
    """Runner with no thread: tick_now records the cfg, orchestrator_view walks ``views``."""
    import dragonos.cli as cli
    from dragonos.lanes.runner import Runner
    monkeypatch.setattr(cli, "TICK_POLL", 0)
    state = {"n": 0}

    def tick_now(self):
        calls.append(("tick_now", self.cfg.orchestrator))
        if on_tick is not None:
            on_tick(self)
        return views[0]

    def view(self):
        i = min(state["n"], len(views) - 1)
        state["n"] += 1
        return views[i]

    # v0.12.1 R6: a tick never sweeps; "start_thread" is recorded only with sweep=False.
    monkeypatch.setattr(Runner, "start_thread", lambda self, sweep=False: calls.append(
        "start_thread, sweep" if sweep else "start_thread"))
    monkeypatch.setattr(Runner, "tick_now", tick_now)
    monkeypatch.setattr(Runner, "orchestrator_view", view)
    monkeypatch.setattr(Runner, "shutdown", lambda self: calls.append("shutdown"))
    monkeypatch.setattr(cli, "_desk_running", lambda cfg: False)   # whatever runs on this box


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def _status_server(body: bytes, *, hold=None, status: int = 200):
    """A loopback HTTP server on a free port whose /api/status answers ``status`` with
    ``body``; with ``hold`` (a threading.Event) it waits for the event before answering."""
    import http.server
    import threading

    class Status(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if hold is not None:
                hold.wait(5)
            self.send_response(status if self.path == "/api/status" else 404)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Status)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_tick_refuses_while_the_desk_is_up(env, monkeypatch, capsys):
    import dragonos.config as cfgmod
    from dragonos.lanes.runner import Runner

    _init(env)
    monkeypatch.setattr(Runner, "__init__", lambda *a, **k: pytest.fail("no runner"))
    with _status_server(b'{"store": "C:/store", "counts": {}}') as port:
        cfg = cfgmod.load(env[0]); cfg.host, cfg.port = "127.0.0.1", port; cfgmod.save(cfg, env[0])
        capsys.readouterr()
        assert main(["tick"]) == 1
        err = capsys.readouterr().err
        assert f"desk is running on 127.0.0.1:{port}; use Tick now in the desk" in err


@pytest.mark.parametrize("body, desk", [
    (b'{"store": "C:/store"}', True),
    (b'{"hello": 1}', False),
    (b"{}", False),
    (b'["store"]', False),
    (b"not json", False),
    (b"\xff\xfe", False),
])
def test_desk_running_probe_requires_store_key(body, desk):
    from dragonos.cli import _desk_running
    from dragonos.config import Config
    with _status_server(body) as port:
        assert _desk_running(Config(store="x", host="127.0.0.1", port=port)) is desk


def test_desk_running_probe_not_a_desk_on_other_status():
    from dragonos.cli import _desk_running
    from dragonos.config import Config
    with _status_server(b'{"store": "C:/store"}', status=404) as port:
        assert _desk_running(Config(store="x", host="127.0.0.1", port=port)) is False


def test_desk_running_probe_fails_closed_on_timeout(monkeypatch):
    """A desk too busy to answer in time still counts as a desk."""
    import threading

    import dragonos.cli as cli
    from dragonos.config import Config
    monkeypatch.setattr(cli, "PROBE_TIMEOUT", 0.2)
    hold = threading.Event()
    with _status_server(b'{"hello": 1}', hold=hold) as port:
        try:
            assert cli._desk_running(Config(store="x", host="127.0.0.1", port=port)) is True
        finally:
            hold.set()


def test_desk_running_probe_fails_closed_on_a_full_body(monkeypatch):
    import dragonos.cli as cli
    from dragonos.config import Config
    monkeypatch.setattr(cli, "PROBE_CAP", 16)
    with _status_server(b'{"hello": "' + b"a" * 64 + b'"}') as port:
        assert cli._desk_running(Config(store="x", host="127.0.0.1", port=port)) is True
    with _status_server(b'{"hello": 1}') as port:   # under the cap: read and judged
        assert cli._desk_running(Config(store="x", host="127.0.0.1", port=port)) is False


def test_tick_probe_requires_store_key(env, monkeypatch, capsys):
    """A 200 from something that is not a desk does not stop the tick."""
    import dragonos.cli as cli
    import dragonos.config as cfgmod
    _init(env)
    calls = []
    summary = "Tick: filed 0, recommended 0, closed 0, done-checks 0, notes 0, brief no."
    real_probe = cli._desk_running
    _fake_tick(monkeypatch, calls, [_view(), _view("idle", "2026-10-28T10:00:00Z", summary)])
    monkeypatch.setattr(cli, "_desk_running", real_probe)   # the fakes stub it; probe for real
    with _status_server(b'{"hello": 1}') as port:
        cfg = cfgmod.load(env[0]); cfg.host, cfg.port = "127.0.0.1", port; cfgmod.save(cfg, env[0])
        capsys.readouterr()
        assert main(["tick"]) == 0
    assert summary in capsys.readouterr().out
    assert calls == ["start_thread", ("tick_now", True), "shutdown"]


def test_desk_probe_counts_401_as_running(env, monkeypatch):
    """Plan 5: /api/status needs a session, so a desk answers the probe 401 "hello first"."""
    from dragonos.cli import _desk_running
    from dragonos.config import Config
    with _status_server(b'{"error": "hello first"}', status=401) as port:
        assert _desk_running(Config(store="x", host="127.0.0.1", port=port)) is True
    with _status_server(b'{"error": "unauthorized"}', status=401) as port:
        assert _desk_running(Config(store="x", host="127.0.0.1", port=port)) is False
    with _status_server(b"not json", status=401) as port:
        assert _desk_running(Config(store="x", host="127.0.0.1", port=port)) is False


def test_desk_running_probe_false_when_nothing_listens():
    from dragonos.cli import _desk_running
    from dragonos.config import Config
    assert _desk_running(Config(store="x", host="127.0.0.1", port=_free_port())) is False


def _view(state="idle", last_tick=None, summary=""):
    return {"enabled": True, "state": state, "paused": "", "last_tick": last_tick,
            "last_summary": summary}


def test_tick_prints_summary_and_forces_orchestrator_on(env, monkeypatch, capsys):
    import dragonos.config as cfgmod
    _init(env)
    cfg = cfgmod.load(env[0]); cfg.orchestrator = False; cfgmod.save(cfg, env[0])
    calls = []
    summary = "Tick: filed 1, recommended 0, closed 0, done-checks 0, notes 0, brief no."
    _fake_tick(monkeypatch, calls, [_view(), _view("running"),
                                    _view("idle", "2026-10-28T10:00:00Z", summary)])
    capsys.readouterr()
    assert main(["tick"]) == 0
    assert summary in capsys.readouterr().out
    assert calls == ["start_thread", ("tick_now", True), "shutdown"]


def test_tick_skipped_prints_reason_and_exits_1(env, monkeypatch, capsys):
    _init(env)
    calls = []

    def refuse(runner):
        runner.store.ledger_free("orchestrator", by="dragonos", note="tick skipped: tick ceiling")

    _fake_tick(monkeypatch, calls, [_view()], on_tick=refuse)
    capsys.readouterr()
    assert main(["tick"]) == 1
    assert "tick skipped: tick ceiling" in capsys.readouterr().out
    assert calls[-1] == "shutdown"


def test_tick_times_out_and_exits_1(env, monkeypatch, capsys):
    import dragonos.cli as cli
    _init(env)
    calls = []
    _fake_tick(monkeypatch, calls, [_view("running")])
    monkeypatch.setattr(cli, "TICK_WAIT", 0)
    capsys.readouterr()
    assert main(["tick"]) == 1
    assert "did not finish" in capsys.readouterr().err
    assert calls[-1] == "shutdown"


def test_brief_writes_the_file_without_a_session(env, monkeypatch, capsys):
    from dragonos.lanes.records import _local_today
    from dragonos.lanes.runner import Runner
    _init(env)
    store = env[2]
    monkeypatch.setattr(Runner, "start_thread", lambda self, sweep=False: pytest.fail("no runner"))
    capsys.readouterr()
    assert main(["brief", "--date", "2026-10-01", "--note", "Watch the widget."]) == 0
    path = store / "briefs" / "2026-10-01.md"
    assert capsys.readouterr().out.strip() == path.as_posix()
    text = path.read_text(encoding="utf-8")
    assert "# Brief 2026-10-01" in text and "Watch the widget." in text
    assert main(["brief"]) == 0
    assert (store / "briefs" / f"{_local_today()}.md").exists()
    assert main(["brief", "--date", "2026-13-01"]) == 1
    assert "invalid date" in capsys.readouterr().err


def test_serve_without_api_key_prints_no_warning(env, monkeypatch, capsys):
    import dragonos.config as cfgmod
    _init(env)
    cfg = cfgmod.load(env[0]); cfg.claude_cli = "/usr/bin/claude"; cfgmod.save(cfg, env[0])
    calls = []
    _fake_serve(monkeypatch, calls)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    capsys.readouterr()
    assert main(["serve"]) == 0
    captured = capsys.readouterr()
    assert "warning" not in captured.err
    assert "lanes: host laptop, serving laptop, vps, cli /usr/bin/claude" in captured.out


def test_config_lane_fields_round_trip(tmp_path):
    import dragonos.config as cfgmod
    from dragonos.config import Config
    path = tmp_path / "config.yml"
    cfgmod.save(Config(store=tmp_path / "s", host_role="vps", lane_hosts=["vps"], max_lanes=2,
                       idle_minutes=5, daily_starts=4, claude_cli="/usr/bin/claude"), path)
    back = cfgmod.load(path)
    assert (back.host_role, back.lane_hosts, back.max_lanes, back.idle_minutes, back.daily_starts, back.claude_cli) == \
        ("vps", ["vps"], 2, 5, 4, "/usr/bin/claude")
    old = tmp_path / "old.yml"; old.write_text("store: x\n", encoding="utf-8")
    assert cfgmod.load(old).lane_hosts == ["laptop", "vps"] and cfgmod.load(old).host_role == "laptop"


def test_config_orchestrator_fields_round_trip(tmp_path):
    import dragonos.config as cfgmod
    from dragonos.config import Config
    path = tmp_path / "config.yml"
    cfgmod.save(Config(store=tmp_path / "s", orchestrator=False, tick_minutes=5, brief_hour=6,
                       idle_ticks=2, tick_ceiling=9), path)
    back = cfgmod.load(path)
    assert (back.orchestrator, back.tick_minutes, back.brief_hour, back.idle_ticks,
            back.tick_ceiling) == (False, 5, 6, 2, 9)
    old = tmp_path / "old.yml"; old.write_text("store: x\n", encoding="utf-8")
    legacy = cfgmod.load(old)
    assert (legacy.orchestrator, legacy.tick_minutes, legacy.brief_hour, legacy.idle_ticks,
            legacy.tick_ceiling) == (True, 20, 7, 3, 48)


def test_status_prints_first_build_line(tmp_path, capsys, monkeypatch):
    import re
    import dragonos.config as cfgmod
    fixture = Path(__file__).parent / "store" / "fixtures" / "markdown_store"
    root = tmp_path / "store"
    shutil.copytree(fixture, root)
    ledger = root / "ledger.md"
    lines = ledger.read_text(encoding="utf-8").splitlines()
    ledger.write_text("".join(ln + "\n" for ln in lines if ln.strip()
                              and ln != "a line someone typed by hand"), encoding="utf-8")
    cfg = tmp_path / "cfg" / "config.yml"
    monkeypatch.setenv("DRAGONOS_CONFIG", str(cfg))
    cfgmod.save(cfgmod.Config(store=root), cfg)
    assert main(["status"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "store: built store.db from 3 items, 4 ledger lines"
    assert len([ln for ln in out if re.fullmatch(r"fts5: (yes|no)", ln)]) == 1
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "built store.db" not in out and re.search(r"^fts5: (yes|no)$", out, re.M)


def test_store_thread_survives_a_raising_sweep(monkeypatch, caplog):
    import logging
    import threading
    import types

    from dragonos import cli

    swept = threading.Event()
    calls = []

    class FakeStore:
        def sweep(self):
            calls.append(1)
            if len(calls) >= 2:
                swept.set()
            raise RuntimeError("sweep bug")

        def close(self):
            pass

    monkeypatch.setattr(cli, "backup", lambda store, keep: None)
    thread = cli._StoreThread(FakeStore(), types.SimpleNamespace(sweep_seconds=1, backup_keep=1))
    with caplog.at_level(logging.WARNING, logger=cli.log.name):
        thread.start()
        try:
            assert swept.wait(10)                  # a second sweep ran after the first raised
            assert thread._thread.is_alive()
        finally:
            thread.stop()
    assert not thread._thread.is_alive()
    assert any("sweep failed: sweep bug" in r.getMessage() for r in caplog.records)


def test_device_add_hook_prints_no_page_url(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    assert main(["device", "add", "box-hook", "--kind", "hook"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("token: ") and "url:" not in out and "/api/live-sessions" in out


def test_device_add_hub_needs_hub(tmp_path, monkeypatch, capsys):
    """Hubs Phase 9: ``device add NAME --kind hub --hub SLUG``; --kind hub without --hub, or --hub on another kind,
    is refused; the list names the hub."""
    from dragonos.desk.devices import DeviceRegistry
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    assert main(["device", "add", "nova-hub", "--kind", "hub"]) == 1
    assert "needs --hub" in capsys.readouterr().err
    assert main(["device", "add", "nova-hook", "--kind", "hook", "--hub", "nova"]) == 1
    assert "takes no hub" in capsys.readouterr().err
    assert main(["device", "add", "nova-hub", "--kind", "hub", "--hub", "nova"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("token: ") and "url:" not in out and "hub-token" in out
    token = out.splitlines()[0].removeprefix("token: ")
    assert DeviceRegistry(tmp_path / "cfg" / "devices.yml").verify(token).hub == "nova"
    assert main(["device", "list"]) == 0
    assert "nova-hub  hub (nova)  " in capsys.readouterr().out


def test_device_add_list_revoke(tmp_path, monkeypatch, capsys):
    from dragonos.desk.devices import DeviceRegistry
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    registry = tmp_path / "cfg" / "devices.yml"
    assert main(["device", "add", "tv-living", "--kind", "tv"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("token: ")
    token = out[0][len("token: "):]
    assert len(token) == 32
    assert out[1:] == [f"url: http://127.0.0.1:8780/?mode=tv&token={token}",
                       "shown once: store it now"]
    assert DeviceRegistry(registry).verify(token).name == "tv-living"
    assert main(["device", "add", "pixel", "--kind", "phone"]) == 0
    out = capsys.readouterr().out
    assert "url: http://127.0.0.1:8780/?mode=phone&token=" in out
    assert "shown once: store it now" in out
    assert main(["device", "add", "pixel", "--kind", "laptop"]) == 1
    assert "device pixel exists; revoke it first" in capsys.readouterr().err
    assert main(["device", "add", "Bad!", "--kind", "tv"]) == 1
    assert capsys.readouterr().err.strip()
    assert main(["device", "list"]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert [ln.split("  ")[:2] for ln in lines] == [["tv-living", "tv"], ["pixel", "phone"]]
    assert "scrypt" not in out and token not in out
    assert main(["device", "revoke", "tv-living"]) == 0
    assert main(["device", "revoke", "tv-living"]) == 1
    assert "no device tv-living" in capsys.readouterr().err
    assert DeviceRegistry(registry).verify(token) is None
    with pytest.raises(SystemExit):
        main(["device", "add", "x", "--kind", "fridge"])


def test_role_persists_and_lists(tmp_path, monkeypatch, capsys):
    """v0.13.0 Task 3: ``device add NAME --kind host --role box`` prints the token once; the role
    persists in devices.yml and ``device list`` shows ``host (box)``."""
    from dragonos.desk.devices import DeviceRegistry, role_of
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    registry = tmp_path / "cfg" / "devices.yml"
    assert main(["device", "add", "box1", "--kind", "host", "--role", "box"]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[0].startswith("token: ")
    token = lines[0][len("token: "):]
    assert len(token) == 32 and out.count(token) == 1
    assert lines[-1] == "shown once: store it now"
    device = DeviceRegistry(registry).verify(token)
    assert device.kind == "host" and device.role == "box" and role_of(device) == "box"
    assert main(["device", "add", "box2", "--kind", "host"]) == 1   # a host needs a role
    assert "role" in capsys.readouterr().err
    assert main(["device", "add", "tv1", "--kind", "tv", "--role", "box"]) == 1
    assert "role" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["device", "add", "x", "--kind", "host", "--role", "vps"])
    capsys.readouterr()
    assert main(["device", "add", "lap", "--kind", "laptop"]) == 0
    capsys.readouterr()
    assert main(["device", "list"]) == 0
    out = capsys.readouterr().out
    assert [ln.split("  ")[:2] for ln in out.splitlines()] == [["box1", "host (box)"],
                                                              ["lap", "laptop"]]
    assert token not in out


def test_device_add_dragon_flag(tmp_path, monkeypatch, capsys):
    """v0.13.1 Task 6 (harden D2): ``device add NAME --kind host --role box --dragon`` mints the Dragon host's
    token (flag in devices.yml, ``host (box, dragon)`` in the list); ``--dragon`` elsewhere is refused."""
    from dragonos.desk.devices import DeviceRegistry
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    assert main(["device", "add", "dragon-host", "--kind", "host", "--role", "box", "--dragon"]) == 0
    out = capsys.readouterr().out
    token = out.splitlines()[0][len("token: "):]
    assert "--save-token" in out and out.count(token) == 1
    assert DeviceRegistry(tmp_path / "cfg" / "devices.yml").verify(token).dragon is True
    assert main(["device", "add", "lap-host", "--kind", "host", "--role", "laptop", "--dragon"]) == 1
    assert "dragon" in capsys.readouterr().err
    assert main(["device", "list"]) == 0
    assert capsys.readouterr().out.split("  ")[:2] == ["dragon-host", "host (box, dragon)"]


def test_session_host_dragon_flag(env, monkeypatch, capsys):
    """``session-host --dragon`` builds the Dragon host (``SessionHost(dragon=True)``); without it a plain one."""
    import dragonos.config as cfgmod
    import dragonos.sessionhost.main as shmain
    from dragonos.desk.devices import write_private
    _init(env)
    cfg = cfgmod.load(env[0])
    cfg.desk_url = "http://127.0.0.1:9"
    cfgmod.save(cfg, env[0])
    write_private(env[0].parent / "host-token", "tok-box\n")
    made = []

    class FakeHost:
        def __init__(self, cfg, client, **kw):
            made.append(kw.get("dragon"))

        def start(self):
            pass

        def run(self, stop):
            return 0

        def close(self, timeout=10):
            return True

    monkeypatch.setattr(shmain, "SessionHost", FakeHost)
    assert main(["session-host", "--dragon"]) == 0
    assert "(Dragon)" in capsys.readouterr().out
    assert main(["session-host"]) == 0
    assert made == [True, False]


def test_revoke_drops_push_subscriptions(tmp_path, monkeypatch, capsys):
    # Plan 5b Task 4: a revoked device's Web Push subscriptions go with it
    from dragonos.push_store import PushStore
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    assert main(["device", "add", "phone1", "--kind", "phone"]) == 0
    assert main(["device", "add", "phone2", "--kind", "phone"]) == 0
    pushes = PushStore(tmp_path / "cfg" / "push.yml")
    sub = {"endpoint": "https://push.example.com/send/1", "keys": {"p256dh": "BK", "auth": "au"}}
    other = {"endpoint": "https://push.example.com/send/2", "keys": {"p256dh": "BK", "auth": "au"}}
    pushes.add("phone1", sub)
    pushes.add("phone2", other)
    capsys.readouterr()
    assert main(["device", "revoke", "phone1"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == ["revoked: phone1", "push: dropped 1 subscription(s)"]
    assert pushes.for_device("phone1") == []
    assert pushes.all() == [("phone2", other)]
    assert main(["device", "revoke", "phone2"]) == 0
    assert main(["device", "add", "tv1", "--kind", "tv"]) == 0
    capsys.readouterr()
    assert main(["device", "revoke", "tv1"]) == 0
    assert capsys.readouterr().out.splitlines() == ["revoked: tv1"]   # none: no push line


def test_device_add_tv_url_uses_the_configured_port(env, capsys):
    import dragonos.config as cfgmod
    _init(env)
    cfg = cfgmod.load(env[0]); cfg.port = 8791; cfgmod.save(cfg, env[0])
    capsys.readouterr()
    assert main(["device", "add", "tv", "--kind", "tv"]) == 0
    assert "url: http://127.0.0.1:8791/?mode=tv&token=" in capsys.readouterr().out


def test_device_add_prints_tailnet_url(env, capsys):
    import dragonos.config as cfgmod
    _init(env)
    cfg = cfgmod.load(env[0]); cfg.host = "100.64.0.1"; cfgmod.save(cfg, env[0])
    capsys.readouterr()
    assert main(["device", "add", "pixel", "--kind", "phone"]) == 0
    out = capsys.readouterr().out
    assert "url: http://100.64.0.1:8780/?mode=phone&token=" in out
    assert main(["device", "add", "study", "--kind", "desk"]) == 0
    assert "url: http://100.64.0.1:8780/?mode=desk&token=" in capsys.readouterr().out
    cfg = cfgmod.load(env[0]); cfg.host = "fd7a:115c::5"; cfgmod.save(cfg, env[0])
    assert main(["device", "add", "tv", "--kind", "tv"]) == 0
    assert "url: http://[fd7a:115c::5]:8780/?mode=tv&token=" in capsys.readouterr().out


def test_device_add_laptop_prints_token_once(env, capsys):
    from dragonos.desk.devices import DeviceRegistry
    cfg_dir = env[0].parent
    _init(env)
    before = sorted(p.name for p in cfg_dir.iterdir())
    capsys.readouterr()
    assert main(["device", "add", "laptop", "--kind", "laptop"]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[0].startswith("token: ")
    token = lines[0][len("token: "):]
    assert "save it on the laptop with: dragonos lane-host --save-token" in out
    assert "url:" not in out and out.count(token) == 1
    assert DeviceRegistry(cfg_dir / "devices.yml").verify(token).kind == "laptop"
    assert sorted(p.name for p in cfg_dir.iterdir()) == sorted({*before, "devices.yml"})


def test_serve_passes_the_device_registry_and_redacts_logs(env, monkeypatch):
    import logging

    import dragonos.desk.server as desk_server
    from dragonos.desk.redact import RedactFilter
    from dragonos.lanes.runner import Runner
    _init(env)
    seen = {}

    class FakeServer:
        server_address = ("127.0.0.1", 9999)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    def fake_make_server(store, cfg, runner=None, devices=None, hub=None, **kw):
        seen["devices"] = devices
        return FakeServer()

    root_handler = logging.StreamHandler()
    dragonos_handler = logging.StreamHandler()
    logging.getLogger().addHandler(root_handler)
    logging.getLogger("dragonos").addHandler(dragonos_handler)
    monkeypatch.setattr(desk_server, "make_server", fake_make_server)
    monkeypatch.setattr(Runner, "start_thread", lambda self, sweep=False: None)
    monkeypatch.setattr(Runner, "shutdown", lambda self: None)
    try:
        assert main(["serve", "--port", "9999"]) == 0
        assert main(["serve", "--port", "9999"]) == 0   # a second serve adds no second filter
        assert seen["devices"].path == env[0].parent / "devices.yml"
        for h in (root_handler, dragonos_handler, logging.lastResort):
            assert sum(isinstance(f, RedactFilter) for f in h.filters) == 1, h
    finally:
        logging.getLogger().removeHandler(root_handler)
        logging.getLogger("dragonos").removeHandler(dragonos_handler)
        for h in (logging.lastResort,):
            for f in [f for f in h.filters if isinstance(f, RedactFilter)]:
                h.removeFilter(f)


def _serve_with(monkeypatch, serve_forever, calls: list) -> None:
    """serve with a fake server whose serve_forever is ``serve_forever``; the engine's close is recorded."""
    import dragonos.desk.server as desk_server
    from dragonos.lanes.runner import Runner
    from dragonos.voice.engine import VoiceEngine

    class FakeServer:
        server_address = ("127.0.0.1", 9999)

        def server_close(self):
            calls.append("server_close")

    FakeServer.serve_forever = lambda self: serve_forever()
    monkeypatch.setattr(desk_server, "make_server", lambda *a, **kw: FakeServer())
    monkeypatch.setattr(Runner, "start_thread", lambda self, sweep=False: None)
    monkeypatch.setattr(Runner, "shutdown", lambda self: None)
    monkeypatch.setattr(VoiceEngine, "start", lambda self: None)
    real_close = VoiceEngine.close
    monkeypatch.setattr(VoiceEngine, "close", lambda self: (calls.append("engine_close"), real_close(self)))


def test_serve_logs_info_to_stderr_redacted(env, monkeypatch, capsys):
    """Final review M1: serve's INFO lines reach stderr, with ?token= values redacted; the handler goes
    when serve ends."""
    import logging

    from dragonos.desk.redact import RedactFilter
    _init(env)
    calls: list = []

    def serve_forever():
        logging.getLogger("dragonos.desk").info("events: tv-living (tv) connected")
        logging.getLogger("dragonos.desk").info("GET /?mode=tv&token=abcdef0123456789secret")
        raise KeyboardInterrupt

    _serve_with(monkeypatch, serve_forever, calls)
    before = list(logging.getLogger("dragonos").handlers)
    capsys.readouterr()
    try:
        assert main(["serve", "--port", "9999"]) == 0
        err = capsys.readouterr().err
        assert "events: tv-living (tv) connected" in err
        assert "token=***" in err and "abcdef0123456789secret" not in err
        assert logging.getLogger("dragonos").handlers == before
    finally:
        if logging.lastResort is not None:
            for f in [f for f in logging.lastResort.filters if isinstance(f, RedactFilter)]:
                logging.lastResort.removeFilter(f)


@pytest.mark.parametrize("name", ["SIGTERM", "SIGBREAK"])
def test_serve_stops_on_sigterm_like_ctrl_c(env, monkeypatch, name):
    """Final review M3: SIGTERM (and SIGBREAK on Windows) take Ctrl-C's path, so engine.close() commits
    held answers; the old handlers come back afterwards."""
    import signal
    sig = getattr(signal, name, None)
    if sig is None:
        pytest.skip(f"{name} does not exist here")
    _init(env)
    calls: list = []
    def serve_forever():
        if not callable(signal.getsignal(sig)):   # never raise into the default handler: it kills pytest
            raise AssertionError(f"serve installed no {name} handler")
        signal.raise_signal(sig)

    _serve_with(monkeypatch, serve_forever, calls)
    before = signal.getsignal(sig)
    assert main(["serve", "--port", "9999"]) == 0
    assert calls == ["engine_close", "server_close"]
    assert signal.getsignal(sig) == before


def test_serve_binds_the_event_hub_and_closes_it_first(env, monkeypatch):
    from dragonos.desk.events import EventHub
    _init(env)
    calls = []
    _fake_serve(monkeypatch, calls)
    monkeypatch.setattr(EventHub, "bind_bus", lambda self, bus: calls.append("bind_bus"))
    monkeypatch.setattr(EventHub, "close", lambda self: calls.append("hub_close"))
    assert main(["serve", "--port", "9999"]) == 0
    assert calls == [("make_server", "Runner"), "start_thread", "bind_bus", "shutdown",
                     "hub_close", "server_close"]


def test_serve_builds_starts_and_closes_the_voice_engine(env, monkeypatch):
    import dragonos.desk.server as desk_server
    from dragonos.desk.events import EventHub
    from dragonos.lanes.runner import Runner
    from dragonos.voice.engine import VoiceEngine
    _init(env)
    calls, got = [], {}

    class FakeServer:
        server_address = ("127.0.0.1", 9999)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            calls.append("server_close")

    def fake_make_server(store, cfg, runner=None, devices=None, hub=None, engine=None, **kw):
        got.update(hub=hub, engine=engine)
        calls.append("make_server")
        return FakeServer()

    monkeypatch.setattr(desk_server, "make_server", fake_make_server)
    monkeypatch.setattr(Runner, "start_thread", lambda self, sweep=False: None)
    monkeypatch.setattr(Runner, "shutdown", lambda self: calls.append("shutdown"))
    monkeypatch.setattr(EventHub, "close", lambda self: calls.append("hub_close"))
    monkeypatch.setattr(VoiceEngine, "start", lambda self: calls.append("engine_start"))
    real_close = VoiceEngine.close
    monkeypatch.setattr(VoiceEngine, "close",
                        lambda self: (calls.append("engine_close"), real_close(self)))
    assert main(["serve", "--port", "9999"]) == 0
    engine = got["engine"]
    assert isinstance(engine, VoiceEngine) and engine.hub is got["hub"]
    assert engine.state_dir == env[0].parent
    assert calls == ["make_server", "engine_start", "engine_close", "shutdown", "hub_close",
                     "server_close"]


def test_serve_builds_starts_and_closes_the_bridge_before_the_hub(env, monkeypatch):
    """Plan 4c Task 3: serve passes a BridgeV1 on the engine's hub and desk lock and the device
    registry, starts its sweep, and closes it before hub.close()."""
    import dragonos.desk.server as desk_server
    from dragonos.desk.bridge_v1 import BridgeV1
    from dragonos.desk.events import EventHub
    from dragonos.lanes.runner import Runner
    from dragonos.voice.engine import VoiceEngine
    _init(env)
    calls, got = [], {}

    class FakeServer:
        server_address = ("127.0.0.1", 9999)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            calls.append("server_close")

    def fake_make_server(store, cfg, runner=None, devices=None, hub=None, engine=None,
                         bridge=None, **kw):
        got.update(devices=devices, hub=hub, engine=engine, bridge=bridge)
        return FakeServer()

    monkeypatch.setattr(desk_server, "make_server", fake_make_server)
    monkeypatch.setattr(Runner, "start_thread", lambda self, sweep=False: None)
    monkeypatch.setattr(Runner, "shutdown", lambda self: None)
    monkeypatch.setattr(EventHub, "close", lambda self: calls.append("hub_close"))
    monkeypatch.setattr(VoiceEngine, "start", lambda self: None)
    monkeypatch.setattr(BridgeV1, "start", lambda self: calls.append("bridge_start"))
    monkeypatch.setattr(BridgeV1, "close", lambda self: calls.append("bridge_close"))
    assert main(["serve", "--port", "9999"]) == 0
    bridge = got["bridge"]
    assert isinstance(bridge, BridgeV1)
    assert bridge.hub is got["hub"] and bridge.desk_lock is got["engine"].desk_lock
    assert bridge.devices is got["devices"] and bridge.sessions.registry is got["devices"]
    assert calls == ["bridge_start", "bridge_close", "hub_close", "server_close"]


def _serve_capturing_engine(monkeypatch) -> dict:
    import dragonos.desk.server as desk_server
    from dragonos.desk.events import EventHub
    from dragonos.lanes.runner import Runner
    from dragonos.voice.engine import VoiceEngine
    got: dict = {}

    class FakeServer:
        server_address = ("127.0.0.1", 9999)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    def fake_make_server(store, cfg, runner=None, devices=None, hub=None, engine=None, **kw):
        got["engine"] = engine
        return FakeServer()

    monkeypatch.setattr(desk_server, "make_server", fake_make_server)
    monkeypatch.setattr(Runner, "start_thread", lambda self, sweep=False: None)
    monkeypatch.setattr(Runner, "shutdown", lambda self: None)
    monkeypatch.setattr(EventHub, "close", lambda self: None)
    monkeypatch.setattr(VoiceEngine, "start", lambda self: None)
    return got


def test_serve_says_voice_silent_with_its_reason(env, monkeypatch, capsys):
    from dragonos.voice.speech import NoTranscriber, SilentSpeaker
    _init(env)
    got = _serve_capturing_engine(monkeypatch)
    capsys.readouterr()
    assert main(["serve", "--port", "9999"]) == 0
    assert "voice: silent (piper_binary and piper_voice not set)" in capsys.readouterr().out
    assert isinstance(got["engine"].speaker, SilentSpeaker)
    assert isinstance(got["engine"].transcriber, NoTranscriber)


def test_serve_says_voice_piper_with_the_voice_file_name(env, monkeypatch, capsys, tmp_path):
    from dragonos.voice.speech import PiperSpeaker
    _init(env)
    binary, voice = tmp_path / "piper.exe", tmp_path / "en_US-amy-medium.onnx"
    binary.write_bytes(b"")
    voice.write_bytes(b"")
    cfg = env[0]
    text = cfg.read_text(encoding="utf-8")
    cfg.write_text(text + f"voice:\n  piper_binary: '{binary.as_posix()}'\n  piper_voice: '{voice.as_posix()}'\n",
                   encoding="utf-8")
    got = _serve_capturing_engine(monkeypatch)
    capsys.readouterr()
    assert main(["serve", "--port", "9999"]) == 0
    assert "voice: piper en_US-amy-medium.onnx" in capsys.readouterr().out
    assert isinstance(got["engine"].speaker, PiperSpeaker)


def test_serve_closes_the_engine_when_the_port_is_busy(env, monkeypatch):
    import errno

    import dragonos.desk.server as desk_server
    from dragonos.voice.engine import VoiceEngine
    _init(env)
    closed = []

    def busy(store, cfg, runner=None, devices=None, hub=None, **kw):
        raise OSError(errno.EADDRINUSE, "address in use")

    monkeypatch.setattr(desk_server, "make_server", busy)
    real_close = VoiceEngine.close
    monkeypatch.setattr(VoiceEngine, "close", lambda self: (closed.append(1), real_close(self)))
    assert main(["serve", "--port", "9999"]) == 2
    assert closed == [1]


def test_passcode_command_needs_an_action_and_lives_beside_the_config(env, monkeypatch, capsys):
    import getpass

    from dragonos.voice.passcode import default_path
    _init(env)
    capsys.readouterr()
    with pytest.raises(SystemExit):
        main(["passcode"])
    with pytest.raises(SystemExit):
        main(["passcode", "rotate"])
    said = iter(["blue four seven", "blue 4 7"])
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(said))
    assert main(["passcode", "set"]) == 0
    assert default_path() == env[0].parent / "passcode.json" and default_path().is_file()
    assert "passcode set in" in capsys.readouterr().out
    assert main(["passcode", "status"]) == 0
    assert "passcode: set" in capsys.readouterr().out


def test_bridge_settings_prints_absolute_hook(tmp_path, capsys):
    import json
    import sys
    assert main(["bridge", "settings"]) == 0
    settings = json.loads(capsys.readouterr().out)
    assert "_comment" not in settings
    hooks = settings["hooks"]
    assert sorted(hooks) == sorted(["SessionStart", "SessionEnd", "PermissionRequest", "Stop", "PreToolUse",
                                    "Notification", "UserPromptSubmit"])
    py = Path(sys.executable).resolve().as_posix()
    commands = [h["command"] for groups in hooks.values() for g in groups for h in g["hooks"]]
    assert len(commands) == 7
    for command in commands:
        assert command.startswith(f'"{py}" "') and command.endswith('dragonos_hook.py"')
        assert "\\" not in command and "<PY>" not in command and "<HOOK>" not in command
        hook = command.split('" "', 1)[1].rstrip('"')
        assert Path(hook).is_absolute() and Path(hook).is_file()
    assert hooks["PreToolUse"][0]["matcher"] == "AskUserQuestion"
    assert hooks["PermissionRequest"][0]["hooks"][0]["timeout"] == 900
    assert hooks["UserPromptSubmit"][0]["hooks"][0]["async"] is True  # only withdraws a card; never holds a prompt
    assert main(["bridge", "settings", "--python", str(tmp_path / "py.exe")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hooks"]["Stop"][0]["hooks"][0]["command"].startswith(f'"{(tmp_path / "py.exe").as_posix()}" "')


def test_device_add_bridge_saves_token_file(tmp_path, monkeypatch, capsys):
    from dragonos.desk.devices import DeviceRegistry
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    assert main(["device", "add", "laptop-bridge", "--kind", "bridge"]) == 0
    out = capsys.readouterr().out
    path = tmp_path / "cfg" / "bridge-token"
    token = path.read_text(encoding="utf-8").strip()
    assert len(token) >= 32 and token not in out
    assert out.splitlines() == [f"token saved to {path} (the bridge daemon reads it)", "shown once: never"]
    device = DeviceRegistry(tmp_path / "cfg" / "devices.yml").verify(path.read_text(encoding="utf-8"))
    assert device is not None and device.kind == "bridge"


def test_bridge_daemon_subcommand_calls_daemon_main(monkeypatch):
    import dragonos.bridge.daemon as daemon
    seen = []
    monkeypatch.setattr(daemon, "main", lambda argv=None: seen.append(argv) or 0)
    assert main(["bridge", "daemon", "--port", "0", "--desk-url", "http://127.0.0.1:9", "-v"]) == 0
    assert seen == [["--port", "0", "--desk-url", "http://127.0.0.1:9", "-v"]]


def test_config_dir_follows_dragonos_config(tmp_path, monkeypatch):
    from dragonos import cli
    from dragonos.config import config_dir
    from dragonos.voice import passcode
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "c" / "config.yml"))
    assert config_dir() == tmp_path / "c"
    assert cli._devices_path() == tmp_path / "c" / "devices.yml"
    assert passcode.default_path() == tmp_path / "c" / "passcode.json"
    monkeypatch.delenv("DRAGONOS_CONFIG")
    assert config_dir() == Path.home() / ".dragonos"


# --- Plan 4c Task 5: talk in serve ------------------------------------------------------------------------


def test_serve_builds_talks_and_closes_them_after_the_engine(env, monkeypatch, capsys):
    from dragonos.voice import converse
    from dragonos.voice.engine import VoiceEngine
    from dragonos.voice.talk import Conversation, StreamConversation
    _init(env)
    got = _serve_capturing_engine(monkeypatch)
    order: list[str] = []
    real_engine_close, real_talks_close = VoiceEngine.close, converse.Talks.close
    monkeypatch.setattr(VoiceEngine, "close", lambda self: (order.append("engine"), real_engine_close(self)))
    monkeypatch.setattr(converse.Talks, "close", lambda self: (order.append("talks"), real_talks_close(self)))
    capsys.readouterr()
    assert main(["serve", "--port", "9999"]) == 0
    assert "talk: haiku" in capsys.readouterr().out.splitlines()
    talks = got["engine"].talks
    assert isinstance(talks, converse.Talks)
    assert order == ["engine", "talks"]
    stream = talks.stream_factory("seed")       # built, never started: no CLI in tests
    conv = talks.conversation_factory("seed")
    assert isinstance(stream, StreamConversation) and isinstance(conv, Conversation)
    assert (stream.binary, stream.model, stream.seed) == ("claude", "haiku", "seed")
    assert (conv.binary, conv.model, conv.seed) == ("claude", "haiku", "seed")


def test_serve_talk_off(env, monkeypatch, capsys):
    _init(env)
    cfg = env[0]
    cfg.write_text(cfg.read_text(encoding="utf-8") + "voice:\n  talk: false\n", encoding="utf-8")
    got = _serve_capturing_engine(monkeypatch)
    capsys.readouterr()
    assert main(["serve", "--port", "9999"]) == 0
    assert "talk: off" in capsys.readouterr().out.splitlines()
    assert got["engine"].talks is None


# --- owner adapters (Plan 4c Task 7) ---------------------------------------------------------------------


@pytest.fixture
def plug_dir(tmp_path):
    import sys
    folder = tmp_path / "plug"
    folder.mkdir()
    yield folder
    for name in ("demo_plug", "broken_plug", "missing_plug"):
        sys.modules.pop(name, None)
    sys.path[:] = [p for p in sys.path if p != str(folder)]


def _adapters_config(env, plug_dir, modules):
    import dragonos.config as cfgmod
    from dragonos.config import AdapterSpec
    cfg = cfgmod.load(env[0])
    cfg.adapters = [AdapterSpec(m, str(plug_dir), {"n": 1}) for m in modules]
    cfgmod.save(cfg, env[0])


DEMO_PLUG = '''
from dragonos.store.items import Item
SOURCE = "demo"
def import_items(store, options, *, by):
    store.save(Item(id="DEMO-1", kind="decision", state="needs-owner", title="t", source=SOURCE))
    return {"new": options["n"]}
'''


def test_import_runs_adapters_and_reports(env, plug_dir, capsys):
    import dragonos.config as cfgmod
    from dragonos.store.store import Store
    _init(env)
    (plug_dir / "demo_plug.py").write_text(DEMO_PLUG, encoding="utf-8")
    (plug_dir / "broken_plug.py").write_text('SOURCE = "broken"\ndef import_items(store, options, *, by):\n'
                                             '    raise RuntimeError("no pack")\n', encoding="utf-8")
    _adapters_config(env, plug_dir, ["demo_plug", "broken_plug", "missing_plug"])
    capsys.readouterr()
    assert main(["import"]) == 1
    captured = capsys.readouterr()
    assert "adapter demo_plug: new 1 updated 0 closed 0" in captured.out.splitlines()
    assert "error: adapter broken_plug: no pack" in captured.err.splitlines()
    assert "error: adapter missing_plug: " in captured.err
    last = captured.out.rstrip().splitlines()[-1]   # the summary line is the queues' own, unchanged
    assert last.startswith("files: ") and "errors" not in last
    assert [a.module for a in cfgmod.load(env[0]).adapters] == ["demo_plug", "broken_plug", "missing_plug"]
    store = Store(env[2])
    try:
        assert store.get("DEMO-1").source == "demo"
    finally:
        store.close()


def test_import_with_good_adapters_exits_0(env, plug_dir, capsys):
    _init(env)
    (plug_dir / "demo_plug.py").write_text(DEMO_PLUG, encoding="utf-8")
    _adapters_config(env, plug_dir, ["demo_plug"])
    assert main(["import"]) == 0


def test_serve_loads_adapters_for_answer_hooks(env, plug_dir, monkeypatch, capsys):
    import dragonos.desk.server as desk_server
    _init(env)
    (plug_dir / "demo_plug.py").write_text(DEMO_PLUG + "def on_answer(store, item, options):\n    pass\n",
                                           encoding="utf-8")
    _adapters_config(env, plug_dir, ["demo_plug", "missing_plug"])
    got = _serve_capturing_engine(monkeypatch)
    seen = {}
    fake = desk_server.make_server

    def capture(store, cfg, **kw):
        seen["hooks"] = kw.get("answer_hooks")
        return fake(store, cfg, **kw)

    monkeypatch.setattr(desk_server, "make_server", capture)
    capsys.readouterr()
    assert main(["serve", "--port", "9999"]) == 0
    captured = capsys.readouterr()
    assert "adapters: demo_plug" in captured.out.splitlines()
    assert "warning: adapter missing_plug not loaded: " in captured.err
    assert set(seen["hooks"]) == {"demo"} and got["engine"].answer_hooks is seen["hooks"]


def test_serve_without_adapters_prints_no_adapters_line(env, monkeypatch, capsys):
    _init(env)
    _serve_capturing_engine(monkeypatch)
    capsys.readouterr()
    assert main(["serve", "--port", "9999"]) == 0
    assert not any(line.startswith("adapters:") for line in capsys.readouterr().out.splitlines())


def test_serve_resumes_follow_ups_at_start(env, plug_dir, monkeypatch, capsys):
    import dragonos.adapters.plugin as plugin
    from dragonos.adapters.followup import FollowUps
    _init(env)
    (plug_dir / "demo_plug.py").write_text(DEMO_PLUG + "def follow_up(store, item, options):\n    pass\n",
                                           encoding="utf-8")
    _adapters_config(env, plug_dir, ["demo_plug"])
    _serve_capturing_engine(monkeypatch)
    order: list = []
    real_hooks = plugin.answer_hooks

    def hooks(adapters, followups=None):
        order.append("hooks")
        return real_hooks(adapters, followups)

    def resume(self, adapters):
        order.append(("resume", [a.source for a in adapters]))
        return 0

    monkeypatch.setattr(plugin, "answer_hooks", hooks)
    monkeypatch.setattr(FollowUps, "resume", resume)
    assert main(["serve", "--port", "9999"]) == 0
    assert order == ["hooks", ("resume", ["demo"])]


def test_status_prints_token_line(env, capsys):
    import dragonos.config as cfgmod
    from dragonos.adapters import github
    from dragonos.config import AdapterSpec
    _init(env)
    token = "ghp_STATUSTOKEN987654321"
    token_file = env[0].parent / "pr-token"
    token_file.write_text(token, encoding="utf-8")
    cfg = cfgmod.load(env[0])
    cfg.adapters = [AdapterSpec("dragonos.adapters.github", None,
                                {"repos": ["acme/widgets"], "token_file": str(token_file)})]
    cfgmod.save(cfg, env[0])
    capsys.readouterr()
    assert main(["status"]) == 0
    assert not any(line.startswith("github:") for line in capsys.readouterr().out.splitlines())
    github._token_seen(401)
    state = env[0].parent / github.TOKEN_STATE
    assert state.exists()
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "github: token refused since " in out
    assert token not in out and token not in state.read_text(encoding="utf-8")


# -- lane-host (Plan 5 Task 6) -------------------------------------------------
def test_lane_host_needs_desk_url(env, capsys):
    _init(env)
    capsys.readouterr()
    assert main(["lane-host"]) == 2
    assert "desk_url" in capsys.readouterr().err


def test_lane_host_needs_token_file(env, capsys):
    import dragonos.config as cfgmod
    _init(env)
    cfg = cfgmod.load(env[0])
    cfg.desk_url = "http://127.0.0.1:9"
    cfgmod.save(cfg, env[0])
    capsys.readouterr()
    assert main(["lane-host"]) == 2
    err = capsys.readouterr().err
    assert "laptop_token_file" in err and "--save-token" in err


def test_cli_session_host_needs_token(env, monkeypatch, capsys):
    """v0.13.0 Task 12: ``session-host`` needs desk_url and the host token (``host_token_file``, default
    ``host-token`` beside the config); ``--save-token`` reads it from stdin and never echoes it."""
    import io
    import dragonos.config as cfgmod
    _init(env)
    capsys.readouterr()
    assert main(["session-host"]) == 2
    assert "desk_url" in capsys.readouterr().err
    cfg = cfgmod.load(env[0])
    cfg.desk_url = "http://127.0.0.1:9"
    cfgmod.save(cfg, env[0])
    assert main(["session-host"]) == 2
    err = capsys.readouterr().err
    assert "host_token_file" in err and "--save-token" in err
    monkeypatch.setattr("sys.stdin", io.StringIO("tok-box\n"))
    assert main(["session-host", "--save-token"]) == 0
    path = env[0].parent / "host-token"
    assert path.read_text(encoding="utf-8") == "tok-box"
    assert "tok-box" not in capsys.readouterr().out
    other = env[0].parent / "elsewhere" / "tok"
    cfg = cfgmod.load(env[0])
    cfg.host_token_file = other
    cfgmod.save(cfg, env[0])
    assert cfgmod.load(env[0]).host_token_file == other
    assert main(["session-host"]) == 2
    assert other.as_posix() in capsys.readouterr().err.replace("\\", "/")


def test_lane_host_save_token(env, monkeypatch, capsys):
    import io
    import os
    import stat
    monkeypatch.setattr("sys.stdin", io.StringIO("tok\n"))
    assert main(["lane-host", "--save-token"]) == 0
    path = env[0].parent / "laptop-token"
    assert path.read_text(encoding="utf-8") == "tok"
    out = capsys.readouterr().out
    assert out.strip() == f"token saved to {path}"   # the token itself is never echoed
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_lane_host_polls_until_ctrl_c(env, capsys):
    import _thread
    import threading

    import dragonos.config as cfgmod
    from dragonos.desk.devices import write_private
    from lanehost.fake_box import TOKEN, FakeBox

    box = FakeBox().start()
    try:
        _init(env)
        cfg = cfgmod.load(env[0])
        cfg.desk_url = box.url
        cfgmod.save(cfg, env[0])
        write_private(env[0].parent / "laptop-token", TOKEN + "\n")
        capsys.readouterr()

        def interrupt_after_polls():
            deadline = threading.Event()
            for _ in range(200):
                if sum(r["path"] == "/api/host/work" for r in box.requests) >= 2:
                    break
                deadline.wait(0.02)
            _thread.interrupt_main()   # Ctrl-C

        threading.Thread(target=interrupt_after_polls, daemon=True).start()
        assert main(["lane-host"]) == 0
    finally:
        box.close()
    out = capsys.readouterr().out
    lanes = (env[0].parent / "lanes").as_posix()
    assert f"lane-host: {box.url} as laptop, lanes in {lanes}" in out
    assert "lane-host: stopping" in out
    assert box.requests[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    # final review F7: the hidden Task Scheduler run leaves its console lines in <config dir>/lane-host.log
    logged = (env[0].parent / "lane-host.log").read_text(encoding="utf-8")
    assert f"lane-host: {box.url} as laptop" in logged and "lane-host: stopping" in logged
    assert TOKEN not in logged


# -- Plan 5 Task 7: the sync cycle inside serve -------------------------------------------------
SYNC_ERRORS = [["git", "git: store: fatal: unable to access 'https://github.com/x/store.git/'"],
               ["import", "decision-queue.md: bad line"]]


@pytest.fixture
def served(tmp_path, login):
    import threading

    from dragonos.config import Config
    from dragonos.desk.server import make_server
    from dragonos.store.store import Store
    store = Store(tmp_path / "store")
    server = make_server(store, Config(store=store.root, port=0), sync_errors=lambda: SYNC_ERRORS)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server, login
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        store.close()


def test_status_shows_sync_errors(served):
    import json
    import urllib.request
    server, login = served
    login(server)
    host, port = server.server_address[:2]
    with urllib.request.urlopen(f"http://{host}:{port}/api/status", timeout=5) as r:
        body = json.loads(r.read().decode("utf-8"))
    assert body["errors"] == SYNC_ERRORS


def test_store_thread_runs_the_sync_cycle_after_each_sweep(monkeypatch):
    import threading
    import types

    from dragonos import cli

    calls: list[str] = []
    ticked = threading.Event()

    class FakeStore:
        def sweep(self):
            calls.append("sweep")

        def close(self):
            pass

    class FakeCycle:
        def store_tick(self):
            calls.append("store_tick")

        def import_tick(self):
            calls.append("import_tick")
            ticked.set()

    monkeypatch.setattr(cli, "backup", lambda store, keep: None)
    thread = cli._StoreThread(FakeStore(), types.SimpleNamespace(sweep_seconds=1, backup_keep=1), FakeCycle())
    thread.start()
    try:
        assert ticked.wait(10)
    finally:
        thread.stop()
    assert calls[:3] == ["sweep", "store_tick", "import_tick"]


def test_serve_builds_one_sync_cycle_on_the_desk_lock(env, monkeypatch):
    import dragonos.desk.server as desk_server
    from dragonos import cli
    _init(env)
    seen: dict = {}
    real = cli.SyncCycle

    def capture_cycle(store, cfg, desk_lock, **kw):
        seen["cycle"] = real(store, cfg, desk_lock, **kw)
        seen["lock"] = desk_lock
        return seen["cycle"]

    class FakeServer:
        server_address = ("127.0.0.1", 9999)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    def fake_make_server(store, cfg, **kw):
        seen["sync_errors"] = kw.get("sync_errors")
        seen["brief_status"] = kw.get("brief_status")
        seen["engine"] = kw.get("engine")
        return FakeServer()

    monkeypatch.setattr(cli, "SyncCycle", capture_cycle)
    monkeypatch.setattr(desk_server, "make_server", fake_make_server)
    assert main(["serve", "--port", "9999"]) == 0
    assert seen["sync_errors"] == seen["cycle"].errors
    assert seen["brief_status"] == seen["cycle"].brief_status
    assert seen["lock"] is seen["engine"].desk_lock


# -- Plan 5 Task 8: backup, export, import-store, projects ----------------------------------
def test_backup_force_replaces_today(env, monkeypatch, capsys):
    from dragonos import cli
    from dragonos.store import backup as backup_mod
    cfg, tree, store = env
    _init(env)
    monkeypatch.setattr(cli, "_desk_running", lambda cfg: False)
    monkeypatch.setattr(backup_mod, "_local_today", lambda: "2026-10-29")
    target = store / "backups" / "store-2026-10-29.db"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"stale")
    capsys.readouterr()
    assert main(["backup"]) == 0
    assert capsys.readouterr().out.strip() == f"backup: {target.as_posix()}"
    assert target.read_bytes()[:16] == b"SQLite format 3\x00"
    assert sorted(p.name for p in target.parent.iterdir()) == [target.name]   # no temp left
    monkeypatch.setattr(cli, "_desk_running", lambda cfg: True)
    assert main(["backup"]) == 2
    assert "desk is running" in capsys.readouterr().err


def test_export_refuses_while_desk_runs(env, monkeypatch, capsys, tmp_path):
    from dragonos import cli
    _init(env)
    out = tmp_path / "move.tar"
    monkeypatch.setattr(cli, "_desk_running", lambda cfg: True)
    assert main(["export", "--out", str(out)]) == 2
    assert "desk is running" in capsys.readouterr().err and not out.exists()
    monkeypatch.setattr(cli, "_desk_running", lambda cfg: False)
    assert main(["export", "--out", str(out)]) == 0
    text = capsys.readouterr().out
    assert out.is_file() and "projects 3" in text and "items 0" in text


def test_export_then_import_store_cli(env, monkeypatch, capsys, tmp_path):
    from dragonos import cli
    cfg, tree, store = env
    _init(env)
    monkeypatch.setattr(cli, "_desk_running", lambda cfg: False)
    out = tmp_path / "move.tar"
    assert main(["export", "--out", str(out)]) == 0
    box = tmp_path / "box" / "config.yml"
    monkeypatch.setenv("DRAGONOS_CONFIG", str(box))
    box.parent.mkdir()
    box.write_text(f"store: {(tmp_path / 'box' / 'store').as_posix()}\n", encoding="utf-8")
    capsys.readouterr()
    assert main(["import-store", str(out)]) == 0
    text = capsys.readouterr().out
    assert "manifest projects 3 store 3" in text and "check 0" in text
    assert main(["import-store", str(out)]) == 2          # the box store is no longer empty
    assert "not empty" in capsys.readouterr().err


def test_import_store_cli_names_swept_owner_edits(env, monkeypatch, capsys, tmp_path):
    from dragonos import cli
    from dragonos.store import transfer
    _init(env)
    monkeypatch.setattr(cli, "_desk_running", lambda cfg: False)
    counts = {"items": 3, "ledger": 0, "projects": 1, "devices": 0}
    monkeypatch.setattr(transfer, "import_store", lambda *a, **kw: {
        "manifest": counts, "store": counts, "check": 0, "relativized": 1,
        "imported": ["K-1"], "conflicts": ["K-2"], "sweep_errors": [("K-3.md", "bad yaml")],
        "differences": []})
    capsys.readouterr()
    assert main(["import-store", str(tmp_path / "move.tar")]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "imported owner edit: K-1" in lines
    assert ("edit conflict: K-2 (row kept; the edited file is items/K-2.md.conflict-*)"
            in lines)
    assert "sweep: K-3.md: bad yaml" in lines
    assert lines[-1] == "check 0"


def test_projects_set_host_all_and_set_path(env, monkeypatch, capsys):
    _init(env)
    assert main(["projects", "set-host", "laptop", "--all"]) == 0
    assert main(["projects", "set-path", "garden-ops", "--host", "vps",
                 "/home/dragonos/repos/garden-ops"]) == 0
    capsys.readouterr()
    assert main(["projects", "list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 3 and all(line.split()[1] == "laptop" for line in lines)
    assert "garden-ops  laptop  fixed  vps=/home/dragonos/repos/garden-ops" in lines
    assert main(["projects", "set-path", "garden-ops", "--host", "laptop", "C:\\x\\garden-ops"]) == 0
    assert main(["projects", "set-host", "vps", "juniper"]) == 0
    capsys.readouterr()
    main(["projects", "list"])
    lines = capsys.readouterr().out.splitlines()
    assert "garden-ops  laptop  fixed  vps=/home/dragonos/repos/garden-ops laptop=C:/x/garden-ops" in lines
    assert any(line.startswith("juniper  vps  ") for line in lines)
    assert main(["projects", "set-host", "vps", "nope"]) == 1
    assert main(["projects", "set-path", "nope", "--host", "vps", "/x"]) == 1
    assert main(["projects", "set-host", "vps"]) == 2     # neither --all nor a slug
    assert "unknown project" in capsys.readouterr().err


def test_init_writes_capability_default_for_laptop(env):
    from dragonos import config as cfgmod
    cfg, tree, store = env
    _init(env)
    assert cfgmod.load(cfg).capabilities == ["browser", "desktop"]   # v0.12.0: the surface's words
    loaded = cfgmod.load(cfg)
    loaded.capabilities = ["desktop"]
    cfgmod.save(loaded, cfg)
    assert main(["init", "--root", str(tree)]) == 0      # an existing config keeps its list
    assert cfgmod.load(cfg).capabilities == ["desktop"]


def test_init_writes_orchestrator_off(env):
    """Public cut: a new config starts with the orchestrator off; an existing config keeps its value."""
    from dragonos import config as cfgmod
    cfg, tree, store = env
    _init(env)
    assert cfgmod.load(cfg).orchestrator is False
    assert "orchestrator: false" in cfg.read_text(encoding="utf-8")
    loaded = cfgmod.load(cfg)
    loaded.orchestrator = True
    cfgmod.save(loaded, cfg)
    assert main(["init", "--root", str(tree)]) == 0
    assert cfgmod.load(cfg).orchestrator is True


def test_init_laptop_lists_surface_words(env):
    """v0.12.0 D10: a new laptop config lists every capability word of its surface (the generic defaults)
    and writes no surface key, so the file loads as it was saved."""
    from dragonos import config as cfgmod
    cfg, tree, store = env
    _init(env)
    loaded = cfgmod.load(cfg)
    assert loaded.capabilities == list(cfgmod.DEFAULT_SURFACE.capability_words)
    assert loaded.surface.is_default
    assert "capability_words" not in cfg.read_text(encoding="utf-8")


def test_help_works_with_a_broken_config(env, capsys):
    """Final review: ``dragonos -h`` reads the config for the capability words; a config that is not
    valid YAML gives the default help, never a traceback (0.11.0 behaviour)."""
    cfg, tree, store = env
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("store: [unclosed\n  host: : :\n", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        main(["-h"])
    assert e.value.code == 0
    assert "usage" in capsys.readouterr().out.lower()


@pytest.mark.parametrize("text", ["store: null\n", "store: /s\nroots: 5\n", "store: /s\nport: [1]\n"])
def test_help_works_with_a_wrong_shape_config(env, capsys, text):
    """Final re-review M2: valid YAML of the wrong shape (a TypeError in load) gives the default help too."""
    cfg, tree, store = env
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(text, encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        main(["-h"])
    assert e.value.code == 0
    assert "usage" in capsys.readouterr().out.lower()


def test_status_prints_surface_line(env, capsys):
    from surfaces import OWNER_FIXTURE
    cfg, tree, store = env
    _init(env)
    capsys.readouterr()
    main(["status"])
    assert "surface: defaults" in capsys.readouterr().out.splitlines()
    text = cfg.read_text(encoding="utf-8")
    owner = "\n".join(l for l in OWNER_FIXTURE.read_text(encoding="utf-8").splitlines()
                      if not l.startswith("store:"))
    cfg.write_text(text + "\n" + owner + "\n", encoding="utf-8")
    main(["status"])
    assert "surface: config (5 capability words, 7 card classes)" in capsys.readouterr().out.splitlines()


def test_init_writes_no_capabilities_off_the_laptop(env, monkeypatch):
    from dragonos import config as cfgmod
    cfg, tree, store = env
    real = cfgmod.Config
    monkeypatch.setattr("dragonos.cli.Config",
                        lambda **kw: real(**{**kw, "host_role": "vps"}))
    _init(env)
    assert cfgmod.load(cfg).capabilities == []


def test_projects_set_placement(env, capsys):
    _init(env)
    capsys.readouterr()
    assert main(["projects", "set-placement", "auto", "garden-ops"]) == 0
    assert capsys.readouterr().out.splitlines() == ["garden-ops: placement auto"]
    main(["projects", "list"])
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("garden-ops  vps  auto  ") for line in lines)
    assert sum(" fixed " in f"{line} " for line in lines) == 2
    assert main(["projects", "set-placement", "auto", "--all"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 3
    main(["projects", "list"])
    assert all(line.split()[2] == "auto" for line in capsys.readouterr().out.splitlines())
    assert main(["projects", "set-placement", "fixed", "nope"]) == 1
    assert "unknown project" in capsys.readouterr().err
    assert main(["projects", "set-placement", "auto"]) == 2
    with pytest.raises(SystemExit):
        main(["projects", "set-placement", "sometimes", "garden-ops"])


def test_set_usage_ceiling_cli(env, capsys):
    """v0.12.0 D6: ``projects set-usage-ceiling <slug> <usd|unset>`` on the project sidecar."""
    from dragonos.store.store import Store
    cfg, tree, store = env
    _init(env)
    capsys.readouterr()
    assert main(["projects", "set-usage-ceiling", "garden-ops", "0.05"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "garden-ops: usage ceiling (API-equivalent) $0.05 per day"]
    assert Store(store).get_project("garden-ops").usage_ceiling_day == 0.05
    assert main(["projects", "set-usage-ceiling", "garden-ops", "0"]) == 0
    assert capsys.readouterr().out.splitlines() == ["garden-ops: usage ceiling (API-equivalent) off"]
    assert Store(store).get_project("garden-ops").usage_ceiling_day == 0.0
    assert main(["projects", "set-usage-ceiling", "garden-ops", "unset"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "garden-ops: usage ceiling (API-equivalent) unset (host default: off)"]
    assert Store(store).get_project("garden-ops").usage_ceiling_day is None
    text = (store / "projects" / "garden-ops" / "project.yml").read_text(encoding="utf-8")
    assert "usage_ceiling_day" not in text
    assert main(["projects", "set-usage-ceiling", "nope", "1"]) == 1
    assert "unknown project: nope" in capsys.readouterr().err
    for bad in ("-1", "lots", "nan", "inf"):
        assert main(["projects", "set-usage-ceiling", "garden-ops", bad]) == 2
        assert "usage ceiling must be a number >= 0 (USD) or unset" in capsys.readouterr().err


def test_status_usage_lines(env, capsys):
    """v0.12.0 D6: one line per project with lanes today: ``$a of $b``, ``$a of off`` or ``unknown``."""
    from dragonos.lanes.records import LaneStore
    from dragonos.store.store import Store
    cfg, tree, store = env
    _init(env)
    s = Store(store)
    p = s.get_project("garden-ops")
    p.usage_ceiling_day = 0.05
    s.save_project(p)
    lanes = LaneStore(s)
    lanes.add_usage("garden-ops", 0.03)
    lanes.add_usage("juniper", 1.5)
    lanes.add_usage("private-notes", None)
    capsys.readouterr()
    main(["status"])
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("usage")]
    assert lines == ["usage (API-equivalent) garden-ops: $0.03 of $0.05",
                     "usage (API-equivalent) juniper: $1.50 of off",
                     "usage (API-equivalent) private-notes: unknown"]


def test_status_without_lanes_today_prints_no_usage_line(env, capsys):
    _init(env)
    capsys.readouterr()
    main(["status"])
    assert not [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("usage")]


# -- handoff (Plan 5e Task 7) --------------------------------------------------------------------
def _handoff_item(env, item_id="X-1"):
    from dragonos.store.items import Item
    from dragonos.store.store import Store
    _init(env)
    s = Store(env[2])
    s.save(Item(id=item_id, kind="task", state="open", title="Do it", project="garden-ops"))
    s.close()


def _extra(env, item_id="X-1"):
    from dragonos.store.store import Store
    s = Store(env[2])
    try:
        return s.get(item_id).extra or {}
    finally:
        s.close()


def _git_cli(cwd, *args):
    import os
    import subprocess
    env = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e.x",
           "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e.x"}
    p = subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=cwd,
                       capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def _repo_on(tmp_path, branch_name):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_cli(repo, "init", "-q", "-b", "main")
    _git_cli(repo, "commit", "-q", "--allow-empty", "-m", "a")
    _git_cli(repo, "checkout", "-q", "-b", branch_name)
    return repo


class FakeBoxClient:
    calls: list = []

    def __init__(self, base_url, token):
        FakeBoxClient.calls.append(("init", base_url, token))

    def handoff(self, item_id, **kw):
        FakeBoxClient.calls.append(("handoff", item_id, kw))
        if "note" in kw:
            return {"handoff": {**kw["note"], "host_from": "laptop"}}
        return {"requested": {"to": kw.get("to"), "unpin": bool(kw.get("unpin")),
                              "at": "2026-10-31T09:00:00Z", "by": "laptop"}}


def _laptop_mode(env, monkeypatch):
    import dragonos.config as cfgmod
    from dragonos.desk.devices import write_private
    cfg = cfgmod.load(env[0])
    cfg.desk_url = "http://box.example:8780"
    cfgmod.save(cfg, env[0])
    write_private(env[0].parent / "laptop-token", "secret-token\n")
    FakeBoxClient.calls = []
    monkeypatch.setattr("dragonos.lanehost.client.BoxClient", FakeBoxClient)


def test_handoff_on_the_box_writes_a_store_request(env, capsys):
    _handoff_item(env)
    capsys.readouterr()
    assert main(["handoff", "X-1", "--to", "laptop"]) == 0
    assert capsys.readouterr().out.strip() == \
        "handoff requested: X-1 -> laptop; the desk moves it within a tick"
    request = _extra(env)["handoff_request"]
    assert (request["to"], request["unpin"], request["by"]) == ("laptop", False, "cli")
    assert request["at"]
    assert main(["handoff", "X-1", "--unpin"]) == 0
    request = _extra(env)["handoff_request"]
    assert (request["to"], request["unpin"]) == (None, True)
    assert main(["handoff", "X-1"]) == 2                          # neither --to nor --unpin
    assert main(["handoff", "X-1", "--to", "laptop", "--unpin"]) == 2
    assert main(["handoff", "X-1", "--to", "mars"]) == 2          # not a lane host
    assert main(["handoff", "NOPE-1", "--to", "laptop"]) == 1


def test_handoff_on_the_laptop_calls_the_desk(env, capsys, monkeypatch):
    _handoff_item(env)
    _laptop_mode(env, monkeypatch)
    capsys.readouterr()
    assert main(["handoff", "X-1", "--to", "vps"]) == 0
    out = capsys.readouterr().out
    assert FakeBoxClient.calls == [("init", "http://box.example:8780", "secret-token"),
                                   ("handoff", "X-1", {"to": "vps"})]
    assert out.strip() == "handoff requested: X-1 -> vps; the desk moves it within a tick"
    assert "secret-token" not in out
    assert "handoff_request" not in _extra(env)                   # nothing written locally
    assert main(["handoff", "X-1", "--unpin"]) == 0
    assert FakeBoxClient.calls[-1] == ("handoff", "X-1", {"unpin": True})


def test_handoff_note_resolves_the_item_from_the_branch(env, capsys, monkeypatch, tmp_path):
    _handoff_item(env)
    repo = _repo_on(tmp_path, "dragon/X-1")
    head = _git_cli(repo, "rev-parse", "HEAD")
    monkeypatch.chdir(repo)
    capsys.readouterr()
    assert main(["handoff", "--note", "run the tests"]) == 0
    note = _extra(env)["handoff"]
    assert (note["done"], note["next"], note["open"]) == ("", "run the tests", "")
    assert (note["branch"], note["head"], note["host_from"]) == ("dragon/X-1", head, "laptop")
    assert note["written"]
    assert main(["handoff", "--note", "Done: built it\nNext: test it\nmore\nOpen: colour?"]) == 0
    note = _extra(env)["handoff"]
    assert (note["done"], note["next"], note["open"]) == ("built it", "test it\nmore", "colour?")


def test_handoff_note_needs_a_dragon_branch_or_item(env, capsys, monkeypatch, tmp_path):
    _handoff_item(env)
    monkeypatch.chdir(_repo_on(tmp_path, "feature"))
    capsys.readouterr()
    assert main(["handoff", "--note", "x"]) == 2
    assert capsys.readouterr().err.strip() == \
        "handoff --note: not on a dragon/<item-id> branch; give --item"
    assert main(["handoff", "--note", "x", "--item", "X-1"]) == 0
    note = _extra(env)["handoff"]
    assert (note["next"], note["branch"]) == ("x", "feature")


def test_push_keys_prints_public_only(env, capsys):
    pytest.importorskip("cryptography")
    import json

    vapid = env[0].parent / "vapid.json"
    assert main(["push", "keys"]) == 0
    first = capsys.readouterr()
    private = json.loads(vapid.read_text(encoding="utf-8"))["private"]
    public = json.loads(vapid.read_text(encoding="utf-8"))["public"]
    assert first.out.splitlines() == [f"vapid: created {vapid}", f"public key: {public}"]
    assert main(["push", "keys"]) == 0
    again = capsys.readouterr()
    assert again.out.splitlines() == [f"vapid: kept {vapid}", f"public key: {public}"]
    for out in (first, again):
        assert private not in out.out and private not in out.err


def test_push_keys_without_crypto_exits_1(env, capsys, monkeypatch):
    from dragonos import push

    monkeypatch.setattr(push, "have_crypto", lambda: False)
    assert main(["push", "keys"]) == 1
    assert capsys.readouterr().err.strip() == \
        'push: cryptography not installed (pip install "dragonos[push]")'


def test_push_list_shows_host_not_endpoint(env, capsys):
    from dragonos.push_store import PushStore

    assert main(["push", "list"]) == 0
    assert capsys.readouterr().out.strip() == "no push subscriptions"
    PushStore(env[0].parent / "push.yml").add("phone1", {
        "endpoint": "https://fcm.googleapis.com/fcm/send/SECRETPATH",
        "keys": {"p256dh": "BKey", "auth": "au"}})
    assert main(["push", "list"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("phone1  fcm.googleapis.com  ")
    assert "SECRETPATH" not in out and len(out.strip().splitlines()) == 1


def test_init_makes_vapid_keys(env, capsys, monkeypatch):
    pytest.importorskip("cryptography")
    from dragonos import push

    vapid = env[0].parent / "vapid.json"
    _init(env)
    assert f"vapid: created {vapid}" in capsys.readouterr().out
    assert push.load_keys(vapid) is not None
    _init(env)
    assert f"vapid: kept {vapid}" in capsys.readouterr().out
    monkeypatch.setattr(push, "have_crypto", lambda: False)
    _init(env)
    assert 'push: extra not installed (pip install "dragonos[push]")' in capsys.readouterr().out


def test_status_prints_push_line(env, capsys, monkeypatch):
    from dragonos import push

    _init(env)
    capsys.readouterr()
    monkeypatch.setattr(push, "have_webpush", lambda: False)
    assert main(["status"]) == 0
    lines = capsys.readouterr().out.splitlines()
    fts = next(i for i, line in enumerate(lines) if line.startswith("fts5: "))
    assert lines[fts + 1] == "push: extra not installed"
    monkeypatch.setattr(push, "have_webpush", lambda: True)
    (env[0].parent / "vapid.json").unlink(missing_ok=True)
    assert main(["status"]) == 0
    assert "push: no keys (dragonos push keys)" in capsys.readouterr().out


def test_push_test_without_extra_exits_1(env, capsys, monkeypatch):
    from dragonos import push

    _init(env)
    capsys.readouterr()
    monkeypatch.setattr(push, "have_webpush", lambda: False)
    assert main(["push", "test", "phone1"]) == 1
    assert capsys.readouterr().err.strip() == "push: extra not installed"


def test_push_test_sends_to_one_device(env, capsys, monkeypatch):
    import json

    from dragonos import push
    from dragonos.push_store import PushStore

    _init(env)
    capsys.readouterr()
    monkeypatch.setattr(push, "have_webpush", lambda: True)
    monkeypatch.setattr(push, "load_keys", lambda path: push.VapidKeys(public="pub", private="priv"))
    calls = []

    def fake_factory(keys, subject, *, timeout=10.0):
        def deliver(sub, payload):
            calls.append((sub["endpoint"], json.loads(payload)))
            return 201
        return deliver

    monkeypatch.setattr(push, "webpush_deliver", fake_factory)
    assert main(["push", "test", "phone1"]) == 1   # no subscription yet
    assert capsys.readouterr().err.strip() == "push: no subscription for phone1"
    store = PushStore(env[0].parent / "push.yml")
    store.add("phone1", {"endpoint": "https://push.example.com/send/A",
                         "keys": {"p256dh": "BK", "auth": "au"}})
    store.add("phone2", {"endpoint": "https://push.example.com/send/B",
                         "keys": {"p256dh": "BK", "auth": "au"}})
    assert main(["push", "test", "phone1"]) == 0
    assert capsys.readouterr().out.strip() == "sent 1, removed 0, failed 0"
    assert calls == [("https://push.example.com/send/A",
                      {"title": "DragonOS", "body": "Test from DragonOS",
                       "tag": "dragonos-needs-you", "url": "/?mode=phone"})]


def test_serve_wires_push_when_on(env, capsys, monkeypatch):
    from dragonos import push

    _init(env)
    (env[0].parent / "push.yml").write_text("{{ not yaml", encoding="utf-8")   # corrupt: serve runs
    monkeypatch.setattr(push, "have_webpush", lambda: True)
    monkeypatch.setattr(push, "load_keys", lambda path: push.VapidKeys(public="pub", private="priv"))
    monkeypatch.setattr(push, "webpush_deliver", lambda keys, subject, **kw: (lambda s, p: 201))
    seen = {}
    real = push.PushSender

    class Sender(real):
        def __init__(self, store, subs, **kw):
            super().__init__(store, subs, **kw)
            seen["sender_subs"] = subs

        def close(self, timeout=5.0):
            seen["closed"] = True
            super().close(timeout)

    monkeypatch.setattr(push, "PushSender", Sender)

    class FakeServer:
        server_address = ("127.0.0.1", 9999)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            seen["server_closed"] = True

    def fake_make_server(store, cfg, **kw):
        seen["pushes"], seen["push_key"] = kw["pushes"], kw["push_key"]
        return FakeServer()

    import dragonos.desk.server as desk_server
    monkeypatch.setattr(desk_server, "make_server", fake_make_server)
    capsys.readouterr()
    assert main(["serve", "--port", "9999"]) == 0
    assert seen["push_key"] == "pub" and seen["pushes"] is seen["sender_subs"]
    assert seen["closed"] and seen["server_closed"]
    assert "push: on, 0 subscriptions on 0 devices" in capsys.readouterr().out


def test_serve_without_push_extra(env, capsys, monkeypatch):
    from dragonos import push

    _init(env)
    monkeypatch.setattr(push, "have_webpush", lambda: False)
    seen = {}

    class FakeServer:
        server_address = ("127.0.0.1", 9999)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    def fake_make_server(store, cfg, **kw):
        seen["push_key"] = kw["push_key"]
        return FakeServer()

    import dragonos.desk.server as desk_server
    monkeypatch.setattr(desk_server, "make_server", fake_make_server)
    capsys.readouterr()
    assert main(["serve", "--port", "9999"]) == 0
    assert seen["push_key"] is None
    assert capsys.readouterr().out.count("push: extra not installed") == 1


def test_status_with_non_utf8_vapid_says_no_keys(env, capsys, monkeypatch):
    from dragonos import push

    _init(env)
    (env[0].parent / "vapid.json").write_bytes(b"\xff\xfe\x00garbage\x80")
    capsys.readouterr()
    monkeypatch.setattr(push, "have_webpush", lambda: True)
    assert main(["status"]) == 0
    assert "push: no keys (dragonos push keys)" in capsys.readouterr().out


def test_handoff_note_on_the_laptop_posts_it(env, capsys, monkeypatch, tmp_path):
    _handoff_item(env)
    _laptop_mode(env, monkeypatch)
    repo = _repo_on(tmp_path, "dragon/X-1")
    monkeypatch.chdir(repo)
    assert main(["handoff", "--note", "pick it up"]) == 0
    (_, item_id, kw) = FakeBoxClient.calls[-1]
    assert item_id == "X-1" and kw == {"note": {
        "done": "", "next": "pick it up", "open": "", "branch": "dragon/X-1",
        "head": _git_cli(repo, "rev-parse", "HEAD")}}
    assert "handoff" not in _extra(env)


def test_playbook_status_and_upgrade_cli(env, capsys):
    cfg, tree, store = env
    _init(env)
    from dragonos.config import load
    from dragonos.orchestrator.playbook import playbook_text
    surface = load(cfg).surface
    path = store / "orchestrator" / "CLAUDE.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(playbook_text(surface), encoding="utf-8", newline="\n")      # the 0.11.0 file
    capsys.readouterr()
    assert main(["playbook", "status"]) == 0
    assert capsys.readouterr().out.strip() == "behind (v1 -> v2)"
    assert main(["playbook", "upgrade"]) == 0
    assert "v2" in capsys.readouterr().out
    assert main(["playbook", "status"]) == 0
    assert capsys.readouterr().out.strip() == "current"
    path.write_text("# mine\n", encoding="utf-8")
    assert main(["playbook", "status"]) == 0
    assert capsys.readouterr().out.strip() == "edited"
    assert main(["playbook", "upgrade"]) == 0
    assert "--replace" in capsys.readouterr().out
    assert (path.parent / "CLAUDE.md.new").exists() and path.read_text(encoding="utf-8") == "# mine\n"
    assert main(["playbook", "upgrade", "--replace"]) == 0
    assert "CLAUDE.md.bak-" in capsys.readouterr().out
    assert list(path.parent.glob("CLAUDE.md.bak-*"))
    assert main(["playbook", "status"]) == 0
    assert capsys.readouterr().out.strip() == "current"


def test_recipes_cli_list_and_check(env, capsys):
    """v0.12.0 D7: ``recipes list`` and ``recipes check`` over <store>/recipes/ (check exits 1 on a problem)."""
    cfg, tree, store = env
    _init(env)
    capsys.readouterr()
    assert main(["recipes", "list"]) == 0
    assert capsys.readouterr().out.strip() == f"no recipes in {store / 'recipes'}"
    assert main(["recipes", "check"]) == 0
    assert capsys.readouterr().out.strip() == f"ok: 0 recipes in {store / 'recipes'}"
    d = store / "recipes"
    d.mkdir()
    (d / "pr-review.md").write_text("---\nname: PR review\nsay: [pr review, review prs]\nneeds: [browser]\n"
                                    "done_when: [every open PR has a card]\n---\nReview {project}. {detail}\n",
                                    encoding="utf-8")
    assert main(["recipes", "list"]) == 0
    assert capsys.readouterr().out.strip() == (
        "pr-review: PR review · say: pr review, review prs · project: (from the detail) · needs: browser"
        " · done when: 1")
    assert main(["recipes", "check"]) == 0
    assert capsys.readouterr().out.strip() == f"ok: 1 recipe in {d}"
    (d / "tidy.md").write_text("---\nname: Tidy\nsay: [Review PRs]\nneeds: [gpu]\n---\nTidy {where}\n",
                               encoding="utf-8")
    (d / "bad.md").write_text("nothing\n", encoding="utf-8")
    assert main(["recipes", "check"]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("recipes/bad.md: missing opening front matter fence")
    assert out[1:] == [
        "recipes/tidy.md: unknown slot {where} (only {project} and {detail})",
        "recipes/tidy.md: needs word 'gpu' is not a capability word (browser, desktop)",
        "recipes/tidy.md: say 'review prs' is also in recipes/pr-review.md"]
    assert main(["recipes", "list"]) == 0
    got = capsys.readouterr()
    assert got.out.count("\n") == 2 and "skipped recipes/bad.md" in got.err


# -- Hubs Phase 6: release card --dry-run ------------------------------------------------------------------------------
def _tree_bytes(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_release_dry_run_writes_nothing_and_exits_3(tmp_path, monkeypatch, capsys):
    from dragonos.store.store import Store
    from tests.release import helpers as h
    repo = tmp_path / "repo"
    repo.mkdir()
    h.git(repo, "init", "-q", "-b", "main")
    h.write(repo, "app/__init__.py", '__version__ = "0.1.0"\n')
    h.git(repo, "add", "-A")
    h.git(repo, "commit", "-q", "-m", "start")
    h.git(repo, "tag", "v0.1.0")
    h.write(repo, "app/x.py", "x = 1\n")
    h.git(repo, "add", "-A")
    h.git(repo, "commit", "-q", "-m", "more")
    store_dir, confirm_dir = tmp_path / "store", tmp_path / "releases"
    (confirm_dir / "app").mkdir(parents=True)
    (confirm_dir / "app" / "keep.txt").write_text("x", encoding="utf-8")
    Store(store_dir).close()
    cfg = tmp_path / "config.yml"
    # confirm_dir must be a POSIX absolute path (a box folder); on Windows drop the drive, which resolves the same.
    cfg.write_text(f"""store: {store_dir.as_posix()}
releases:
  enabled: true
  owner: example-owner
  confirm_dir: {confirm_dir.as_posix()[len(confirm_dir.drive):]}
  apps:
    app:
      repo: example-owner/app
      platform: box
      version: {{kind: self}}
      version_file: {{path: app/__init__.py, pattern: '__version__ = "(.+)"'}}
      publish: {{commands: [git-tag-push, box-tagged-deploy]}}
""", encoding="utf-8")
    monkeypatch.setenv("DRAGONOS_CONFIG", str(cfg))
    before = (_tree_bytes(store_dir), _tree_bytes(confirm_dir))
    code = main(["release", "card", "--repo", "app", "--from", "v0.1.0", "--to", "main", "--checkout", str(repo),
                     "--dry-run", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 3
    assert (_tree_bytes(store_dir), _tree_bytes(confirm_dir)) == before
    assert out["refusals"] == ["version not bumped: app/__init__.py says 0.1.0, the same as v0.1.0",
                               "CI on the release commit is not green (not read)",
                               "no evidence file: docs/releases/v0.1.0.md is missing at the release commit"]
    assert out["confirmation"]["confirmed_at"] == "<at confirm>" and out["question"] == "Publish app v0.1.0?"
    assert main(["release", "card", "--repo", "app", "--from", "v0.1.0", "--to", "main", "--checkout",
                     str(repo), "--dry-run"]) == 3
    assert "REFUSALS" in capsys.readouterr().out
