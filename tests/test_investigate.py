"""v0.15.0 the alert investigator: its read-only tools (fake exec and fetch), redaction, the finding check, and one
pass with a fake model (finding, failure, unreadable answer, daily cap, reaping, off). No real model, no systemd."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dragonos import alerts
from dragonos.config import Config, InvestigateConfig, load
from dragonos.investigate import FLAG_NAME, LOG_NAME
from dragonos.investigate import tools as T
from dragonos.investigate.run import BadFinding, ModelResult, investigate, parse_finding, status
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.waker.state import read_rows

T0 = datetime(2026, 11, 14, 22, 30, tzinfo=timezone.utc)


class FakeExec:
    def __init__(self, out="line one\nline two", rc=0, err=""):
        self.calls: list[list[str]] = []
        self.envs: list[dict] = []
        self.out, self.rc, self.err = out, rc, err

    def __call__(self, argv, env, timeout):
        self.calls.append(list(argv))
        self.envs.append(dict(env))
        return T.Proc(self.rc, self.out, self.err)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-SECRETSECRETSECRETSECRET")
    repos = tmp_path / "repos"
    (repos / "deploy-repo" / ".git").mkdir(parents=True)
    cfg = Config(store=tmp_path / "store", repos_dir=repos)
    cfg.investigate = InvestigateConfig(enabled=True, state_dir=tmp_path / "inv", log_dir=tmp_path / "logs",
                                        routines_state=tmp_path / "routines",
                                        health_urls=(("app-deep", "https://app.example/api/health/deep"),))
    store = Store(tmp_path / "store")
    yield cfg, store, tmp_path
    store.close()


# -- tools --------------------------------------------------------------------------------------------------------

def test_journal_argv_is_fixed_and_env_has_no_token(env):
    cfg, store, _ = env
    ex = FakeExec()
    t = T.Tools(cfg, store, exec_=ex)
    assert "line one" in t.journal("dragonos-routine@tidepool-worker.service", 500, 9999)
    argv = ex.calls[0]
    assert argv[:2] == ["journalctl", "--no-pager"] and argv[-2:] == ["-u", "dragonos-routine@tidepool-worker.service"]
    assert "200" in argv and "--since=-168h" in argv
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in ex.envs[0] and ex.envs[0]["SYSTEMD_PAGER"] == ""


@pytest.mark.parametrize("unit", ["sshd.service", "dragonos.service; rm -rf /", "-udragonos.service",
                                  "../dragonos.service", "dragonos.service\n", "nginx.service", "*.service",
                                  "dragonos-*.service", 7, None])
def test_unit_refused(env, unit):
    cfg, store, _ = env
    ex = FakeExec()
    t = T.Tools(cfg, store, exec_=ex)
    assert T.call(t, "journal", {"unit": unit}).startswith("refused")
    assert T.call(t, "systemctl", {"action": "status", "unit": unit}).startswith("refused")
    assert ex.calls == []


def test_unit_extra_allowlist(env):
    cfg, store, _ = env
    cfg.investigate.units = ("nftables.service",)
    t = T.Tools(cfg, store, exec_=FakeExec())
    assert not T.call(t, "journal", {"unit": "nftables.service"}).startswith("refused")


def test_systemctl_actions(env):
    cfg, store, _ = env
    ex = FakeExec()
    t = T.Tools(cfg, store, exec_=ex)
    assert T.call(t, "systemctl", {"action": "restart", "unit": "dragonos.service"}).startswith("refused")
    t.systemctl("status", "dragonos.service")
    t.systemctl("is-active", "dragon-wake.timer")
    t.systemctl("list-timers")
    assert ex.calls[0][:2] == ["systemctl", "status"] and ex.calls[0][-2:] == ["--", "dragonos.service"]
    assert ex.calls[1] == ["systemctl", "is-active", "--", "dragon-wake.timer"]
    assert ex.calls[2][-2:] == ["dragonos*", "dragon-*"]


def test_outputs_are_scrubbed(env):
    cfg, store, _ = env
    secret = "ghp_" + "a1B2" * 10
    t = T.Tools(cfg, store, exec_=FakeExec(out=f"token={secret} Authorization: Bearer abc.def password=hunter2 "
                                              f"https://u:pw@host/x key 9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d6c"))
    out = t.journal("dragonos.service")
    for bad in (secret, "abc.def", "hunter2", "u:pw@", "9f8e7d6c5b4a39281706"):
        assert bad not in out


def test_routine_log_tail_and_refusals(env):
    cfg, store, tmp = env
    d = tmp / "logs" / "tidepool-worker"
    d.mkdir(parents=True)
    (d / "2026-11-13.log").write_text("old\n", encoding="utf-8")
    (d / "2026-11-14.log").write_text("".join(f"l{i}\n" for i in range(300)) + "api_key=zzz\n", encoding="utf-8")
    t = T.Tools(cfg, store)
    out = t.routine_log("tidepool-worker", 5)
    assert "2026-11-14.log" in out and "l299" in out and "l290" not in out and "zzz" not in out
    assert T.call(t, "routine_log", {"routine": "../etc"}).startswith("refused")
    assert T.call(t, "routine_log", {"routine": "x/y"}).startswith("refused")
    assert "no log folder" in t.routine_log("nope")


def test_routine_state(env):
    cfg, store, tmp = env
    d = tmp / "routines"
    d.mkdir()
    (d / "state.json").write_text(json.dumps({"routines": {"r1": {"fails": 3}, "r2": {"fails": 0}}}), encoding="utf-8")
    (d / "runs.jsonl").write_text(json.dumps({"routine": "r1", "outcome": "fail"}) + "\n"
                                  + json.dumps({"routine": "r2", "outcome": "ok"}) + "\n", encoding="utf-8")
    out = json.loads(T.Tools(cfg, store).routine_state("r1"))
    assert out["state"] == {"fails": 3} and [r["routine"] for r in out["last_runs"]] == ["r1"]


def test_store_tools_hide_laptop_items(env):
    cfg, store, _ = env
    store.save(Item(id="LAP-1", kind="ask", state="needs-owner", title="private question", source="laptop"))
    store.save(Item(id="RTN-1", kind="flag", state="needs-owner", title="alert", source="box-routine"))
    t = T.Tools(cfg, store)
    assert t.store_item("LAP-1") == "no such item"
    assert json.loads(t.store_item("RTN-1"))["title"] == "alert"
    assert "LAP-1" not in t.store_ledger(50)
    assert T.call(t, "store_item", {"id": "../x"}).startswith("refused")


def test_http_get_by_name_only(env):
    cfg, store, _ = env
    seen = []
    t = T.Tools(cfg, store, fetch=lambda url, timeout: (seen.append(url), (503, '{"ok": false}'))[1])
    assert t.http_get("app-deep").startswith("HTTP 503")
    assert seen == ["https://app.example/api/health/deep"]
    assert T.call(t, "http_get", {"name": "https://evil.example/"}).startswith("refused")


def test_git_log(env):
    cfg, store, _ = env
    ex = FakeExec(out="abc123 2026-11-14 x subject")
    t = T.Tools(cfg, store, exec_=ex)
    assert "subject" in t.git_log("deploy-repo", 99)
    assert ex.calls[0][0] == "git" and "--no-pager" in ex.calls[0] and "40" in ex.calls[0]
    assert t.git_log("missing") == "no such clone"
    assert T.call(t, "git_log", {"project": ".."}).startswith("refused")
    assert T.call(t, "git_log", {"project": "../x"}).startswith("refused")


def test_unknown_tool_and_errors_never_raise(env):
    cfg, store, _ = env
    t = T.Tools(cfg, store, exec_=FakeExec())
    assert T.call(t, "shell", {"cmd": "id"}).startswith("unknown tool")
    assert T.call(t, "journal", {"unit": "dragonos.service", "lines": "x"}).startswith("refused")


# -- finding ------------------------------------------------------------------------------------------------------

GOOD = {"what_broke": "The scheduler routine fails every run.", "impact": "Scheduled tasks do not run.",
        "likely_cause": "The app answers HTTP 415: the POST lacks a JSON content type.",
        "evidence": ["22:16:01 all HTTP 415", "token=abc"], "fix": "Send Content-Type: application/json",
        "confidence": "high"}


def test_parse_finding():
    f = parse_finding("Here:\n```json\n" + json.dumps(GOOD) + "\n```")
    assert f["fix"] == "Send Content-Type: application/json" and "abc" not in " ".join(f["evidence"])
    assert parse_finding(json.dumps({**GOOD, "fix": None, "confidence": "huge"}))["confidence"] == "low"
    assert parse_finding(json.dumps({**GOOD, "fix": "Nothing is needed now. Keep the token set."}))["fix"] is None
    with pytest.raises(BadFinding):
        parse_finding("no json")
    with pytest.raises(BadFinding):
        parse_finding(json.dumps({"what_broke": ""}))


# -- one pass -----------------------------------------------------------------------------------------------------

def _queued(store, iid="RTN-14", requested="2026-11-14T22:29:00Z", project=None):
    it = Item(id=iid, kind="flag", state="in-progress", title="Tidepool health: queue_full failing",
              body="Investigating…", source="box-routine", project=project, options=[],
              extra={"routine": "tidepool-check", "routine_key": "tidepool-check:health.queue_full",
                     "investigation": {"state": "queued", "requested": requested, "alert_body": "Check failing.",
                                       "alert_title": "Tidepool health: queue_full failing"}})
    store.save(it)
    return it


def _model(result: ModelResult, calls=None):
    def m(system, prompt, tools, cfg, cwd):
        if calls is not None:
            calls.append({"system": system, "prompt": prompt})
        tools.journal("dragonos-routine@tidepool-worker.service")
        return result
    return m


def test_pass_writes_the_finding(env):
    cfg, store, tmp = env
    _queued(store)
    seen = []
    (tmp / "inv").mkdir()
    (tmp / "inv" / FLAG_NAME).touch()
    assert investigate(cfg, model=_model(ModelResult(True, json.dumps(GOOD), turns=4), seen), exec_=FakeExec(),
                       now=T0, out=lambda *_: None) == 0
    it = store.get("RTN-14")
    assert it.state == "needs-owner"
    assert it.body.startswith("Finding (high confidence") and "What broke: The scheduler" in it.body
    assert "The alert as filed" in it.body and "Check failing." in it.body
    assert [o.id for o in it.options] == ["investigate", "ignore"]   # no project: no hand-off
    inv = it.extra["investigation"]
    assert inv["state"] == "done" and inv["finding"]["fix"] and inv["tools"]
    assert "RTN-14" in seen[0]["prompt"] and "tidepool-check" in seen[0]["prompt"]
    rows = read_rows(tmp / "inv" / LOG_NAME)
    assert [r["event"] for r in rows] == ["start", "finish"]
    assert not (tmp / "inv" / FLAG_NAME).exists()
    assert any("investigate: finding" in ln for ln in store.ledger_for("RTN-14"))


def test_finding_with_project_offers_apply_and_hand(env):
    cfg, store, _ = env
    from dragonos.store.projects import Project
    store.save_project(Project(slug="tidepool", name="Tidepool", path="/tmp/app"))
    _queued(store, project="tidepool")
    investigate(cfg, model=_model(ModelResult(True, json.dumps(GOOD))), exec_=FakeExec(), now=T0, out=lambda *_: None)
    opts = store.get("RTN-14").options
    assert [(o.id, o.recommended) for o in opts] == [("apply-fix", True), ("hand-laptop", False), ("ignore", False)]
    assert opts[0].label.startswith("Apply fix: Send Content-Type")
    # review 0.15.0 I-1: a finding that can start a lane is card-only (confirm step, no swipe/bulk/TV)
    from dragonos.cards import card_only, payload_text
    it = store.get("RTN-14")
    assert card_only(it) and "Content-Type" in payload_text(it, "apply-fix")
    from dragonos.notices import is_notice
    assert not is_notice(it)


@pytest.mark.parametrize("text,secret", [('{"password": "hunter2xyz"}', "hunter2xyz"),
                                         ('"api_key":"abcd1234efgh"', "abcd1234efgh"),
                                         ("DB_PASS=hunter2", "hunter2"),
                                         ("AWS_SECRET_ACCESS_KEY=AKIAxyz/abc", "AKIAxyz"),
                                         ("client_secret=Abc-123-def", "Abc-123-def"),
                                         ("Authorization: Bearer abc.def", "abc.def")])
def test_scrub_shapes(text, secret):
    assert secret not in T.scrub(text)


def test_private_units_and_projects(env):
    cfg, store, _ = env
    from dragonos.store.projects import Project
    store.save_project(Project(slug="diary", name="D", path="/tmp/p", private=True))
    store.save(Item(id="DI-1", kind="ask", state="needs-owner", title="hidden item", project="diary"))
    t = T.Tools(cfg, store, exec_=FakeExec())
    for unit in ("dragonos-sessions.service", "dragonos-dragon.service"):
        assert T.call(t, "journal", {"unit": unit}).startswith("refused")
    assert t.store_item("DI-1") == "no such item"
    assert "DI-1" not in t.store_ledger(50)


@pytest.mark.parametrize("result,word", [(ModelResult(False, error="timed out after 300 s"), "timed out"),
                                         (ModelResult(True, "I think it is fine"), "unreadable"),
                                         (ModelResult(False, error="x", limit="usage limit reached"), "usage limit")])
def test_failure_keeps_investigate_and_ignore(env, result, word):
    cfg, store, tmp = env
    _queued(store)
    investigate(cfg, model=_model(result), exec_=FakeExec(), now=T0, out=lambda *_: None)
    it = store.get("RTN-14")
    assert it.state == "needs-owner" and it.body.startswith("Investigation failed:") and word in it.body
    assert [o.id for o in it.options] == ["investigate", "ignore"]
    assert it.extra["investigation"]["state"] == "failed"
    assert read_rows(tmp / "inv" / LOG_NAME)[-1]["event"] == "fail"


def test_daily_cap(env):
    cfg, store, _ = env
    cfg.investigate.max_per_day = 1
    _queued(store, "RTN-1", "2026-11-14T22:00:00Z")
    _queued(store, "RTN-2", "2026-11-14T22:01:00Z")
    calls = []
    investigate(cfg, model=_model(ModelResult(True, json.dumps(GOOD)), calls), exec_=FakeExec(), now=T0,
                out=lambda *_: None)
    assert len(calls) == 1
    assert "daily cap of 1" in store.get("RTN-2").body
    assert store.get("RTN-2").state == "needs-owner"


def test_reaps_a_dead_run(env):
    cfg, store, _ = env
    it = _queued(store)
    it.extra["investigation"].update(state="running", started="2026-11-14T22:00:00Z")
    store.save(it)
    investigate(cfg, model=_model(ModelResult(True, json.dumps(GOOD))), now=T0, out=lambda *_: None)
    assert "interrupted" in store.get("RTN-14").body


def test_off_does_nothing(env):
    cfg, store, tmp = env
    cfg.investigate.enabled = False
    _queued(store)
    lines = []
    assert investigate(cfg, model=lambda *a: pytest.fail("no model when off"), out=lines.append) == 0
    assert "off" in lines[0] and store.get("RTN-14").state == "in-progress"


def test_status_line(env):
    cfg, store, _ = env
    lines = []
    status(cfg, now=T0, out=lines.append)
    assert lines[0].startswith("enabled: yes") and "0/10" in lines[2]


def test_config_round_trip(tmp_path):
    p = tmp_path / "config.yml"
    p.write_text("store: s\ninvestigate:\n  enabled: true\n  max_per_day: 5\n  units: [nftables.service]\n"
                 "  health_urls: {rc: 'https://app.example.com/api/health/deep'}\n", encoding="utf-8")
    c = load(p).investigate
    assert c.enabled and c.max_per_day == 5 and c.units == ("nftables.service",) and c.health_urls[0][0] == "rc"
    for bad in ("  units: ['-x']\n", "  health_urls: {rc: 'http://x/'}\n", "  health_urls: {rc: 'https://u:p@x/'}\n",
                "  health_urls: {rc: 'https://x/?a=b'}\n", "  bogus: 1\n"):
        p.write_text("store: s\ninvestigate:\n" + bad, encoding="utf-8")
        with pytest.raises(ValueError):
            load(p)


def test_units_are_confined():
    root = Path(__file__).resolve().parents[1] / "deploy" / "investigate"
    svc = (root / "dragon-investigate.service").read_text(encoding="utf-8")
    for line in ("User=dragonos", "SupplementaryGroups=systemd-journal", "NoNewPrivileges=yes", "ProtectSystem=strict",
                 "ReadWritePaths=/home/dragonos", "CapabilityBoundingSet=",
                 "ExecStart=/opt/dragonos/venv/bin/dragonos investigate",
                 "EnvironmentFile=-/etc/dragonos/waker-claude.env"):
        assert line + "\n" in svc, line
    assert "PathExists=/home/dragonos/.dragonos/investigate/investigate.flag" in \
        (root / "dragon-investigate.path").read_text(encoding="utf-8")
    assert "OnCalendar=" in (root / "dragon-investigate.timer").read_text(encoding="utf-8")
