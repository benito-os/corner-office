"""The Dragon waker (v0.14.0): precheck, caps, morning, triage, pause, ledger, work runs, CLI. No real model:
a fake runner stands in for claude and gh; git is real (temp repos)."""
from __future__ import annotations

import getpass
import json
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dragonos import cli
from dragonos import config as cfgmod
from dragonos.config import WakerConfig, WakerWorkConfig
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.waker import FLAG_NAME, SOURCE, ledger, work
from dragonos.waker.hook import add_answer_hook
from dragonos.waker.state import Busy, Lock, Proc, read_json, read_rows
from dragonos.waker.triage import BadTriage, parse_answer, parse_envelope, triage_argv
from dragonos.waker.wake import CAP_KEY, status, wake

T0 = datetime(2026, 11, 12, 15, 0, tzinfo=timezone.utc)


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       capture_output=True, text=True, check=True)
    return p.stdout.strip()


def _ledger_repo(tmp_path: Path) -> Path:
    d = tmp_path / "ledger"
    d.mkdir()
    _git(d, "init", "-q")
    (d / "LEDGER.md").write_text("# LEDGER\n\n- 2026-11-01 OWNER PREAPPROVE merge plan-a X-1\n", encoding="utf-8")
    _git(d, "add", "LEDGER.md")
    _git(d, "commit", "-q", "-m", "init")
    return d


class FakeRunner:
    def __init__(self, *answers):
        self.queue = list(answers)
        self.calls: list[dict] = []

    def __call__(self, argv, *, input=None, cwd=None, env=None, timeout=None):
        self.calls.append({"argv": list(argv), "input": input, "cwd": cwd, "env": env, "timeout": timeout})
        if not self.queue:
            return Proc(0, json.dumps({"is_error": False, "result": '{"summary": "nothing", "actions": []}'}))
        nxt = self.queue.pop(0)
        return nxt(argv) if callable(nxt) else nxt

    def claude_calls(self):
        return [c for c in self.calls if "-p" in c["argv"]]


def ok(answer: dict | str, cost: float = 0.02) -> Proc:
    result = answer if isinstance(answer, str) else json.dumps(answer)
    return Proc(0, json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": result,
                               "usage": {"input_tokens": 10, "output_tokens": 5}, "total_cost_usd": cost}))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "config.yml").write_text(f"store: {(tmp_path / 'store').as_posix()}\n", encoding="utf-8")
    cfg = cfgmod.load(tmp_path / "cfg" / "config.yml")
    cfg.waker = WakerConfig(enabled=True, state_dir=tmp_path / "state", morning="")
    store = Store(tmp_path / "store")
    yield cfg, store, tmp_path
    store.close()


def _file(store: Store, iid: str, **kw) -> Item:
    it = Item(id=iid, kind=kw.pop("kind", "flag"), state=kw.pop("state", "open"), title=kw.pop("title", iid), **kw)
    store.save(it)
    return it


def _wake(cfg, runner=None, now=T0, **kw) -> list[str]:
    lines: list[str] = []
    rc = wake(cfg, runner=runner or FakeRunner(), now=now, out=lines.append, **kw)
    assert rc == 0
    return lines


def _baseline(cfg, now=T0):
    lines = _wake(cfg, now=now)
    assert "baseline" in lines[0]


# -- off, baseline, nothing new ----------------------------------------------------------------------------------

def test_disabled_is_a_no_op(env):
    cfg, store, tmp = env
    cfg.waker = WakerConfig(state_dir=tmp / "state")
    runner = FakeRunner()
    lines = _wake(cfg, runner)
    assert lines == ["waker: off (waker.enabled is false); nothing done"]
    assert not (tmp / "state").exists() and runner.calls == []


def test_baseline_then_nothing_new(env):
    cfg, store, tmp = env
    _file(store, "X-1")
    runner = FakeRunner()
    _baseline(cfg)
    assert read_json(tmp / "state" / "cursor.json")["ledger_seq"] >= 0
    assert _wake(cfg, runner, now=T0 + timedelta(minutes=5)) == ["waker: nothing new"]
    assert runner.calls == []


def test_owner_answer_wakes_one_triage(env):
    cfg, store, tmp = env
    _file(store, "X-1", state="needs-owner", options=[Option("yes", "Yes")])
    _baseline(cfg)
    store.transition("X-1", "done", by="owner", note="desk: yes", answer={"option_id": "yes"})
    runner = FakeRunner(ok({"summary": "owner said yes", "actions": [
        {"type": "card", "title": "Next step?", "body": "why", "kind": "ask",
         "options": [{"id": "go", "label": "Go", "recommended": True}]},
        {"type": "note", "text": "noted"}]}))
    lines = _wake(cfg, runner, now=T0 + timedelta(minutes=5))
    assert "woke (owner)" in lines[-1]
    calls = runner.claude_calls()
    assert len(calls) == 1 and "X-1" in calls[0]["input"]
    cards = [it for it in store.list_items() if it.source == SOURCE]
    assert len(cards) == 1 and cards[0].id.startswith("DW-") and cards[0].extra["tv_label"] == "DRAGON"
    rows = read_rows(tmp / "state" / "wakes.jsonl")
    assert rows[-1]["total_cost_usd"] == 0.02 and rows[-1]["usage"]["input_tokens"] == 10
    # the waker's own card does not wake it again
    assert _wake(cfg, FakeRunner(), now=T0 + timedelta(minutes=10)) == ["waker: nothing new"]


def test_new_item_routine_failure_and_pr_are_changes(env):
    cfg, store, tmp = env
    _baseline(cfg)
    _file(store, "N-1", title="new thing")
    _file(store, "RTN-1", source="box-routine", state="needs-owner", extra={"routine_key": "nightly:failed"})
    _file(store, "GH-1", source="github", extra={"github": {"number": 3}})
    runner = FakeRunner(ok({"summary": "s", "actions": []}))
    _wake(cfg, runner, now=T0 + timedelta(minutes=5))
    prompt = runner.claude_calls()[0]["input"]
    for word in ("new-item", "routine-failed", '"pr"', "N-1", "RTN-1", "GH-1"):
        assert word in prompt


def test_triage_argv_is_read_only():
    argv = triage_argv("claude", "sonnet")
    assert argv[:6] == ["claude", "-p", "--model", "sonnet", "--output-format", "json"]
    deny = argv[argv.index("--disallowedTools") + 1: argv.index("--permission-mode")]
    assert {"Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Task"} <= set(deny)
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    assert "--strict-mcp-config" in argv and argv[argv.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"


# -- caps and morning --------------------------------------------------------------------------------------------

def test_caps_file_one_card_a_day_and_keep_the_cursor(env):
    cfg, store, tmp = env
    cfg.waker = replace(cfg.waker, max_per_hour=2)
    _baseline(cfg)
    t = T0
    for i in range(2):
        t += timedelta(minutes=5)
        _wake(cfg, FakeRunner(ok({"summary": "s", "actions": []})), now=t, force=True)
    before = read_json(tmp / "state" / "cursor.json")
    runner = FakeRunner()
    for i in range(2):
        t += timedelta(minutes=5)
        assert "over the cap" in _wake(cfg, runner, now=t, force=True)[-1]
    assert runner.calls == []
    caps = [it for it in store.list_items() if it.extra.get("waker_key") == CAP_KEY]   # one card, in place
    assert len(caps) == 1
    assert read_json(tmp / "state" / "cursor.json") == before


def test_morning_pass_once_a_day(env):
    cfg, store, tmp = env
    cfg.waker = replace(cfg.waker, morning="07:05")
    early = datetime.now().astimezone().replace(hour=6, minute=0, second=0, microsecond=0)
    _baseline(cfg, now=early)
    runner = FakeRunner(ok({"summary": "morning", "actions": []}))
    _wake(cfg, runner, now=early + timedelta(minutes=30))
    assert runner.calls == []
    _wake(cfg, runner, now=early + timedelta(hours=2))
    assert len(runner.claude_calls()) == 1 and "morning" in runner.claude_calls()[0]["input"]
    _wake(cfg, runner, now=early + timedelta(hours=3))
    assert len(runner.claude_calls()) == 1


# -- triage output -----------------------------------------------------------------------------------------------

def test_parse_answer_accepts_fence_and_refuses_bad_shapes():
    good = parse_answer('Here:\n```json\n{"summary": "s", "now": null, "actions": [{"type": "note", "text": "t"}]}\n```')
    assert good["actions"] == [{"type": "note", "text": "t"}]
    bad = [
        "not json",
        '{"actions": []}',
        json.dumps({"summary": "s", "actions": [{"type": "note", "text": "t"}] * 6}),
        json.dumps({"summary": "s", "actions": [{"type": "card", "title": "t", "kind": "money"}]}),
        json.dumps({"summary": "s", "actions": [{"type": "card", "title": "t",
                                                 "options": [{"id": "Bad Id", "label": "x"}]}]}),
        json.dumps({"summary": "s", "actions": [{"type": "work", "item": "X 1", "plan": "p", "note": "n"}]}),
        json.dumps({"summary": "s", "actions": [{"type": "shell", "cmd": "rm"}]}),
        json.dumps({"summary": "x" * 301, "actions": []}),
    ]
    for text in bad:
        with pytest.raises(BadTriage):
            parse_answer(text)


def test_unreadable_output_files_a_card_with_an_excerpt(env):
    cfg, store, tmp = env
    _baseline(cfg)
    _wake(cfg, FakeRunner(ok("I think everything is fine.")), now=T0 + timedelta(minutes=5), force=True)
    cards = [it for it in store.list_items() if it.extra.get("waker_key") == "unreadable"]
    assert len(cards) == 1 and "everything is fine" in cards[0].body
    assert read_rows(tmp / "state" / "wakes.jsonl")[-1]["outcome"] == "unreadable"


# -- usage / credit pause ----------------------------------------------------------------------------------------

def test_parse_envelope_spots_limits():
    e = parse_envelope(1, json.dumps({"is_error": True, "result": "Claude AI usage limit reached|1700000000"}), "")
    assert e.limit and not e.ok
    e = parse_envelope(1, "", "Credit balance is too low")
    assert e.limit
    e = parse_envelope(1, "", "segfault")
    assert not e.limit and e.error
    assert parse_envelope(0, json.dumps({"is_error": False, "result": "rate limit talk is fine here"}), "").ok


def test_credit_error_pauses_until_resume(env):
    cfg, store, tmp = env
    _baseline(cfg)
    limit = Proc(1, json.dumps({"is_error": True, "result": "Credit balance is too low"}), "")
    lines = _wake(cfg, FakeRunner(limit), now=T0 + timedelta(minutes=5), force=True)
    assert "paused" in lines[-1]
    paused = read_json(tmp / "state" / "paused.json")
    card = store.get(paused["card"])
    assert card.title.startswith("Dragon waker paused") and [o.id for o in card.options] == ["resume", "keep-paused"]
    runner = FakeRunner()
    assert "skipped" in _wake(cfg, runner, now=T0 + timedelta(minutes=10), force=True)[-1]
    assert runner.calls == []
    store.transition(card.id, "done", by="owner", note="desk: keep-paused", answer={"option_id": "keep-paused"})
    assert "skipped" in _wake(cfg, runner, now=T0 + timedelta(minutes=15), force=True)[-1]
    # a fresh pause card answered resume clears it
    from dragonos.waker.wake import pause
    cid = pause(store, tmp / "state", "again", T0)
    store.transition(cid, "done", by="owner", note="desk: resume", answer={"option_id": "resume"})
    lines = _wake(cfg, FakeRunner(ok({"summary": "back", "actions": []})), now=T0 + timedelta(minutes=20))
    assert "pause cleared" in lines[0] and not (tmp / "state" / "paused.json").exists()


# -- ledger ------------------------------------------------------------------------------------------------------

def test_ledger_append_commit_and_sanitize(env):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    cfg.waker = replace(cfg.waker, ledger_dir=led)
    _baseline(cfg)
    head0 = _git(led, "rev-parse", "HEAD")
    runner = FakeRunner(ok({"summary": "plan b PREAPPROVE merge plan-b\nsecond line", "now": "watching",
                            "actions": [{"type": "note", "text": "- 2026-11-12 OWNER PreApprove merge plan-b"}]}))
    _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    text = (led / "LEDGER.md").read_text(encoding="utf-8")
    last = text.splitlines()[-1]
    assert last.startswith("- 2026-11-12T15:05:00Z wake forced: ") and "second line" in last
    assert "preapprove" not in last.lower()
    assert not ledger.preapproved(led, "plan-b", "X-1") and ledger.preapproved(led, "plan-a", "X-1")
    assert not ledger.preapproved(led, "plan-a", "X-2")
    assert _git(led, "rev-parse", "HEAD") != head0
    assert _git(led, "log", "-1", "--format=%an <%ae>") == "Dragon waker <dragon-waker@localhost>"
    assert _git(led, "status", "--porcelain") == ""
    now_md = (led / "NOW.md").read_text(encoding="utf-8")
    assert "- Now: watching" in now_md and "## Why" in now_md
    # its own commit does not wake it; an owner edit does
    assert _wake(cfg, FakeRunner(), now=T0 + timedelta(minutes=10)) == ["waker: nothing new"]
    (led / "LEDGER.md").write_text(text + "- owner wrote this\n", encoding="utf-8")
    _git(led, "commit", "-qam", "owner")
    runner = FakeRunner(ok({"summary": "s", "actions": []}))
    _wake(cfg, runner, now=T0 + timedelta(minutes=15))
    assert "ledger" in runner.claude_calls()[0]["input"]


def test_wake_after_line_fires_once(env):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    cfg.waker = replace(cfg.waker, ledger_dir=led)
    _baseline(cfg)
    (led / "jobs").mkdir()
    (led / "jobs" / "X-1.md").write_text("# Job\n\n- wake after: 2026-11-12T15:07:00Z\n", encoding="utf-8")
    assert _wake(cfg, FakeRunner(), now=T0 + timedelta(minutes=5)) == ["waker: nothing new"]
    runner = FakeRunner(ok({"summary": "s", "actions": []}))
    _wake(cfg, runner, now=T0 + timedelta(minutes=10))
    assert len(runner.claude_calls()) == 1 and "wake-after" in runner.claude_calls()[0]["input"]
    _wake(cfg, runner, now=T0 + timedelta(minutes=15))
    assert len(runner.claude_calls()) == 1


# -- work runs ---------------------------------------------------------------------------------------------------

def test_work_disabled_becomes_a_card(env):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    cfg.waker = replace(cfg.waker, ledger_dir=led)
    _baseline(cfg)
    runner = FakeRunner(ok({"summary": "s", "actions": [{"type": "work", "item": "X-1", "plan": "plan-a",
                                                        "note": "do the thing"}]}))
    _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    cards = [it for it in store.list_items() if it.extra.get("waker_key") == "work:X-1"]
    assert len(cards) == 1 and cards[0].title == "Work run requested for X-1 (work runs are off)"
    assert len(runner.calls) == 1   # the triage only
    assert (led / "jobs" / "X-1.md").is_file() and "dragon/X-1" in (led / "jobs" / "X-1.md").read_text()
    assert _git(led, "status", "--porcelain") == ""


def _project_clone(tmp: Path) -> Path:
    origin = tmp / "origin.git"
    seed = tmp / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("x\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-q", "-m", "seed")
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
    repos = tmp / "repos"
    repos.mkdir()
    subprocess.run(["git", "clone", "-q", str(origin), str(repos / "proj")], check=True)
    return repos


def _work_cfg(cfg, tmp, led, monkeypatch, **kw):
    repos = _project_clone(tmp)
    monkeypatch.setattr(work, "origin_repo", lambda repo: "o/r")   # the temp clone's origin is a local path
    kw.setdefault("user", "worker")
    cfg.waker = replace(cfg.waker, ledger_dir=led, work=WakerWorkConfig(enabled=True, repos_dir=repos, **kw))
    return repos


def _work_answer(plan, item="X-1"):
    return ok({"summary": "s", "actions": [{"type": "work", "item": item, "plan": plan, "note": "do it"}]})


SHA = "a" * 40
PR = "https://github.com/o/r/pull/7"
WORK_OUT = '{"status": "ready", "title": "Add thing", "summary": "added thing"}'


def _gh(tmp, item="X-1", **facts):
    """Stands in for git push and gh: create prints the PR url; view reports the pushed worktree HEAD."""
    def gh(argv):
        if "push" in argv:
            return Proc(0, "")
        if argv[:3] == ["gh", "pr", "create"]:
            return Proc(0, PR + "\n")
        if argv[:3] == ["gh", "pr", "view"]:
            head = _git(tmp / "repos" / "_waker-work" / item, "rev-parse", "HEAD")
            return Proc(0, json.dumps({"headRefOid": head, "headRefName": f"dragon/{item}", "baseRefName": "main",
                                       "isCrossRepository": False, **facts}))
        return Proc(0, "merged")
    return gh


def _work_runner(plan, tmp, item="X-1", **facts):
    gh = _gh(tmp, item, **facts)
    return FakeRunner(_work_answer(plan, item), ok("done.\n" + WORK_OUT), gh, gh, gh, gh)


def _merges(runner):
    return [c["argv"] for c in runner.calls if c["argv"][:3] == ["gh", "pr", "merge"]]


def test_work_enabled_merges_only_with_preapproval(env, monkeypatch):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    repos = _work_cfg(cfg, tmp, led, monkeypatch)
    _file(store, "X-1", project="proj")
    _baseline(cfg)
    runner = _work_runner("plan-a", tmp)
    _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    work_call = runner.calls[1]
    assert work_call["argv"][:6] == ["sudo", "-n", "-u", "worker", "--preserve-env=CLAUDE_CODE_OAUTH_TOKEN", "--"]
    assert "GH_TOKEN" not in work_call["env"]
    assert work_call["argv"][work_call["argv"].index("--setting-sources") + 1] == ""
    wt =repos / "_waker-work" / "X-1"
    assert Path(work_call["cwd"]) == wt.resolve() and not (tmp / "state" / "work").exists()
    assert _git(wt, "branch", "--show-current") == "dragon/X-1"
    push = runner.calls[2]["argv"]
    assert push[-3:] == ["push", "origin", "HEAD:refs/heads/dragon/X-1"]
    assert not any(a.startswith("+") or a.startswith("-f") or a.startswith("--force") for a in push)
    create = runner.calls[3]["argv"]
    assert create[:3] == ["gh", "pr", "create"]
    for flag, val in (("--repo", "o/r"), ("--head", "dragon/X-1"), ("--base", "main"), ("--title", "Add thing")):
        assert create[create.index(flag) + 1] == val
    head = _git(wt, "rev-parse", "HEAD")
    assert _merges(runner) == [["gh", "pr", "merge", PR, "--merge", "--match-head-commit", head]]
    assert f"merged {head[:12]}" in (led / "LEDGER.md").read_text(encoding="utf-8")
    assert read_rows(tmp / "state" / "work.jsonl")[-1]["preapproval"] == "- 2026-11-01 OWNER PREAPPROVE merge plan-a X-1"


def test_work_allow_list_has_no_push_and_no_gh():
    assert "Bash(git push:*)" in work.WORK_DENY and "Bash(gh:*)" in work.WORK_DENY
    assert not any("push" in a or "gh " in a or "gh:" in a for a in work.WORK_ALLOW)
    for tool in ("Read", "Edit", "Write", "Grep", "Glob"):
        assert f"{tool}(./**)" in work.WORK_ALLOW and tool not in work.WORK_ALLOW
    argv = triage_argv("claude", "sonnet")
    assert argv[argv.index("--setting-sources") + 1] == ""
    allow = argv[argv.index("--allowedTools") + 1: argv.index("--disallowedTools")]
    assert allow == ["Read(./**)", "Grep(./**)", "Glob(./**)"]
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"


def test_preapproval_is_single_use_and_per_item(env, monkeypatch):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    _work_cfg(cfg, tmp, led, monkeypatch)
    _file(store, "X-1", project="proj")
    _file(store, "X-2", project="proj")
    _baseline(cfg)
    first = _work_runner("plan-a", tmp)
    _wake(cfg, first, now=T0 + timedelta(minutes=5), force=True)
    assert len(_merges(first)) == 1
    again = _work_runner("plan-a", tmp)
    _wake(cfg, again, now=T0 + timedelta(minutes=10), force=True)
    assert _merges(again) == []
    card = [it for it in store.list_items() if it.extra.get("waker_key") == f"pr:{PR}"][0]
    assert "already used" in card.body
    other = _work_runner("plan-a", tmp, item="X-2")   # plan-a's line names X-1 only
    _wake(cfg, other, now=T0 + timedelta(minutes=15), force=True)
    assert _merges(other) == []


def test_work_without_preapproval_files_a_pr_card(env, monkeypatch):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    _work_cfg(cfg, tmp, led, monkeypatch)
    _file(store, "X-1", project="proj")
    _baseline(cfg)
    runner = _work_runner("plan-b", tmp)
    _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    assert _merges(runner) == []
    cards = [it for it in store.list_items() if it.extra.get("waker_key") == f"pr:{PR}"]
    assert len(cards) == 1 and [o.id for o in cards[0].options] == ["merge-on-github", "later"]
    assert cards[0].title == "PR ready: Add thing"


@pytest.mark.parametrize("facts", [{"isCrossRepository": True}, {"baseRefName": "release"},
                                   {"headRefName": "dragon/X-9"}, {"headRefOid": SHA}])
def test_merge_refused_unless_same_repo_default_base_and_pushed_head(env, monkeypatch, facts):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    _work_cfg(cfg, tmp, led, monkeypatch)
    _file(store, "X-1", project="proj")
    _baseline(cfg)
    runner = _work_runner("plan-a", tmp, **facts)
    _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    assert _merges(runner) == [] and "merge refused" in (led / "LEDGER.md").read_text(encoding="utf-8")


def test_merge_refused_for_a_pr_on_another_repo(env, monkeypatch):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    _work_cfg(cfg, tmp, led, monkeypatch)
    monkeypatch.setattr(work, "origin_repo", lambda repo: "o/other")
    _file(store, "X-1", project="proj")
    _baseline(cfg)
    runner = _work_runner("plan-a", tmp)
    _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    assert _merges(runner) == [] and "not on the clone's origin" in (led / "LEDGER.md").read_text(encoding="utf-8")


def test_origin_repo_and_default_branch(tmp_path):
    repos = _project_clone(tmp_path)
    clone = repos / "proj"
    assert work.default_branch(clone) == "main" and work.origin_repo(clone) == ""
    for url in ("https://github.com/o/r.git", "git@github.com:o/r.git", "https://github.com/o/r"):
        _git(clone, "remote", "set-url", "origin", url)
        assert work.origin_repo(clone) == "o/r"


@pytest.mark.parametrize("user", ["", "SELF"])
def test_work_needs_a_separate_user(env, monkeypatch, user):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    _work_cfg(cfg, tmp, led, monkeypatch, user=getpass.getuser() if user == "SELF" else user)
    _file(store, "X-1", project="proj")
    _baseline(cfg)
    runner = _work_runner("plan-a", tmp)
    _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    assert len(runner.calls) == 1   # the triage only
    cards = [it for it in store.list_items() if it.extra.get("waker_key") == "work-user"]
    assert len(cards) == 1 and "separate uid" in cards[0].title


def test_unreadable_token_file_fails_closed(env, monkeypatch):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    _work_cfg(cfg, tmp, led, monkeypatch, token_file=tmp / "missing-pat")
    _file(store, "X-1", project="proj")
    _baseline(cfg)
    runner = _work_runner("plan-a", tmp)
    _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    assert len(runner.calls) == 1
    card = [it for it in store.list_items() if it.extra.get("waker_key") == "work-token"][0]
    assert "missing-pat" in card.body and str(tmp) not in card.body


def test_token_goes_to_the_launcher_not_the_model(env, monkeypatch):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    (tmp / "pat").write_text("ghp_" + "x" * 30 + "\n", encoding="utf-8")
    _work_cfg(cfg, tmp, led, monkeypatch, token_file=tmp / "pat")
    _file(store, "X-1", project="proj")
    _baseline(cfg)
    runner = _work_runner("plan-a", tmp)
    _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    assert "GH_TOKEN" not in runner.calls[1]["env"]
    assert runner.calls[2]["env"]["GH_TOKEN"] == "ghp_" + "x" * 30
    assert runner.calls[3]["env"]["GH_TOKEN"] == "ghp_" + "x" * 30


@pytest.mark.parametrize("project", ["..", "_waker-work", "a/b", "."])
def test_work_project_must_be_a_slug_under_the_repos_dir(env, monkeypatch, project):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    _work_cfg(cfg, tmp, led, monkeypatch)
    _file(store, "X-1", project=project)
    _baseline(cfg)
    runner = _work_runner("plan-a", tmp)
    _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    assert len(runner.calls) == 1
    card = [it for it in store.list_items() if it.extra.get("waker_key") == "work:X-1"][0]
    assert card.title.endswith("no project clone") and str(tmp) not in card.body


def test_work_usage_limit_pauses_and_skips_later_work(env, monkeypatch):
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    _work_cfg(cfg, tmp, led, monkeypatch)
    _file(store, "X-1", project="proj")
    _file(store, "X-2", project="proj")
    _baseline(cfg)
    answer = ok({"summary": "s", "actions": [
        {"type": "work", "item": "X-1", "plan": "plan-a", "note": "do it"},
        {"type": "work", "item": "X-2", "plan": "plan-a", "note": "do it too"},
        {"type": "card", "title": "still filed", "body": "b"}]})
    runner = FakeRunner(answer, Proc(1, "", "You've hit your limit · resets 5pm"))
    _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    assert (tmp / "state" / "paused.json").exists()
    assert len(runner.claude_calls()) == 2   # triage + the first work run; X-2 skipped
    assert "work X-2: skipped (paused)" in (led / "LEDGER.md").read_text(encoding="utf-8")
    assert any(it.title == "still filed" for it in store.list_items())


def test_triage_limit_with_exit_zero_pauses(env):
    cfg, store, tmp = env
    _baseline(cfg)
    runner = FakeRunner(ok("Claude AI usage limit reached|1700000000"))
    lines = _wake(cfg, runner, now=T0 + timedelta(minutes=5), force=True)
    assert "paused" in lines[-1] and (tmp / "state" / "paused.json").exists()
    assert not [it for it in store.list_items() if it.extra.get("waker_key") == "unreadable"]


def test_cards_redact_paths_and_tokens(env):
    cfg, store, tmp = env
    from dragonos.waker import cards
    it = cards.upsert(store, "k", title="failed in /home/dragonos/x",
                      body="fatal: '/opt/dragonos/repos/proj' at C:\\Users\\me\\x.txt and /tmp/a; token=abc123 "
                           "see https://github.com/o/r/pull/7 and /etc/dragonos/pat")
    assert "/home/" not in it.title and "<path>" in it.title
    for bad in ("/opt/", "C:\\Users", "/tmp/a", "abc123", "/etc/"):
        assert bad not in it.body
    assert "https://github.com/o/r/pull/7" in it.body


def test_job_note_drops_wake_after_lines(tmp_path):
    led = _ledger_repo(tmp_path)
    path = ledger.write_job(led, "X-1", "p", "goal\n- wake after: 2026-01-01T00:00:00Z\n  Wake After:x\nnext", "t")
    text = path.read_text(encoding="utf-8")
    assert "goal" in text and "next" in text and "wake after" not in text.lower()


def test_wake_flag_dropped_on_every_exit(env):
    cfg, store, tmp = env
    sd = tmp / "state"
    off = replace(cfg, waker=WakerConfig(state_dir=sd))
    _wake(off)
    assert not sd.exists()   # off creates nothing
    sd.mkdir()
    (sd / FLAG_NAME).touch()
    _wake(off)
    assert not (sd / FLAG_NAME).exists()
    _baseline(cfg)
    (sd / FLAG_NAME).touch()
    with Lock(sd / "wake.lock"):
        _wake(cfg, now=T0 + timedelta(minutes=5))
    assert not (sd / FLAG_NAME).exists()
    (sd / FLAG_NAME).touch()
    nostore = replace(cfg, store=tmp / "nostore")
    assert wake(nostore, runner=FakeRunner(), now=T0, out=lambda s: None) == 1
    assert not (sd / FLAG_NAME).exists()


def test_lock_busy(env, tmp_path):
    cfg, store, tmp = env
    _baseline(cfg)
    with Lock(tmp / "state" / "wake.lock"):
        lines = _wake(cfg, FakeRunner(), now=T0 + timedelta(minutes=5), force=True)
    assert lines == ["waker: another wake is running; skipped"]
    with Lock(tmp_path / "x.lock"):
        with pytest.raises(Busy):
            with Lock(tmp_path / "x.lock"):
                pass


# -- wake flag, hook, dry run, CLI -------------------------------------------------------------------------------

def test_wake_flag_counts_and_is_removed(env):
    cfg, store, tmp = env
    _baseline(cfg)
    hooks = add_answer_hook(cfg, {})
    hooks[SOURCE](store, None)
    assert (tmp / "state" / FLAG_NAME).exists()
    runner = FakeRunner(ok({"summary": "s", "actions": []}))
    _wake(cfg, runner, now=T0 + timedelta(minutes=5))
    assert len(runner.claude_calls()) == 1 and not (tmp / "state" / FLAG_NAME).exists()
    off = replace(cfg, waker=WakerConfig())
    base = {"github": object()}
    assert add_answer_hook(off, base) is base


def test_dry_run_writes_nothing(env):
    cfg, store, tmp = env
    _baseline(cfg)
    (tmp / "state" / FLAG_NAME).touch()
    before = read_json(tmp / "state" / "cursor.json")
    runner = FakeRunner()
    lines = _wake(cfg, runner, now=T0 + timedelta(minutes=5), dry_run=True)
    assert "would wake: flag" in lines[0] and runner.calls == []
    assert (tmp / "state" / FLAG_NAME).exists() and read_json(tmp / "state" / "cursor.json") == before


def test_status_lines(env):
    cfg, store, tmp = env
    lines: list[str] = []
    status(cfg, now=T0, out=lines.append)
    assert lines[0].startswith("enabled: yes") and any(ln.startswith("cursor: none") for ln in lines)


def test_cli_verbs_parse(env, capsys):
    p = cli.build_parser()
    a = p.parse_args(["wake", "--force", "--dry-run"])
    assert a.func is cli.cmd_wake and a.force and a.dry_run
    assert p.parse_args(["waker", "status"]).func is cli.cmd_waker
    assert p.parse_args(["waker", "resume"]).action == "resume"
    assert cli.main(["wake"]) == 0   # the config on disk has no waker block: off
    assert "waker: off" in capsys.readouterr().out
    assert cli.main(["waker", "status"]) == 0
    assert "enabled: no" in capsys.readouterr().out


def test_prompts_are_package_data():
    from importlib.resources import files
    root = Path(__file__).resolve().parents[2]
    assert '"waker/prompts/*.md"' in (root / "pyproject.toml").read_text(encoding="utf-8")
    for name in ("triage.md", "work.md"):
        text = files("dragonos.waker").joinpath("prompts", name).read_text(encoding="utf-8")
        assert "PREAPPROVE" not in text.upper().replace("-", "")


# -- v0.14.3: the cursor moves only over what a successful triage saw -------------------------------------------

def _changes(call: dict) -> list[dict]:
    """The changes JSON handed to one triage call."""
    text = call["input"].split("## Changes (JSON)\n", 1)[1].split("\n## LEDGER.md", 1)[0]
    return json.loads(text)


def _seen(runner) -> list[str]:
    return [c.get("item") for call in runner.claude_calls() for c in _changes(call)]


def test_burst_beyond_max_changes_pages_to_the_next_wake(env):
    from dragonos.waker.precheck import MAX_CHANGES
    cfg, store, tmp = env
    _baseline(cfg)
    ids = [f"N-{i}" for i in range(1, MAX_CHANGES + 6)]
    for iid in ids:
        _file(store, iid)
    runner = FakeRunner(ok({"summary": "a", "actions": []}), ok({"summary": "b", "actions": []}))
    _wake(cfg, runner, now=T0 + timedelta(minutes=5))
    assert _seen(runner) == ids[:MAX_CHANGES]
    _wake(cfg, runner, now=T0 + timedelta(minutes=10))
    assert _seen(runner) == ids   # the remaining 5 on the next pass, none twice
    assert _wake(cfg, FakeRunner(), now=T0 + timedelta(minutes=15)) == ["waker: nothing new"]


def test_owner_burst_beyond_max_changes_pages(env):
    from dragonos.waker.precheck import MAX_CHANGES
    cfg, store, tmp = env
    ids = [f"A-{i}" for i in range(1, MAX_CHANGES + 4)]
    for iid in ids:
        _file(store, iid, state="needs-owner", options=[Option("yes", "Yes")])
    _baseline(cfg)
    for iid in ids:
        store.transition(iid, "done", by="owner", note="desk: yes", answer={"option_id": "yes"})
    runner = FakeRunner(ok({"summary": "a", "actions": []}), ok({"summary": "b", "actions": []}))
    _wake(cfg, runner, now=T0 + timedelta(minutes=5))
    _wake(cfg, runner, now=T0 + timedelta(minutes=10))
    owner = [c["item"] for call in runner.claude_calls() for c in _changes(call) if c["why"] == "owner"]
    assert owner == ids
    assert len(_changes(runner.claude_calls()[0])) == MAX_CHANGES


def test_wake_after_over_the_page_fires_next_wake(env):
    from dragonos.waker.precheck import MAX_CHANGES
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    cfg.waker = replace(cfg.waker, ledger_dir=led)
    _baseline(cfg)
    for i in range(MAX_CHANGES):
        _file(store, f"N-{i}")
    (led / "jobs").mkdir()
    (led / "jobs" / "X-1.md").write_text("# Job\n\n- wake after: 2026-11-12T15:01:00Z\n", encoding="utf-8")
    runner = FakeRunner(ok({"summary": "a", "actions": []}), ok({"summary": "b", "actions": []}))
    _wake(cfg, runner, now=T0 + timedelta(minutes=5))
    _wake(cfg, runner, now=T0 + timedelta(minutes=10))
    fired = [c for call in runner.claude_calls() for c in _changes(call) if c["why"] == "wake-after"]
    assert len(fired) == 1


FAILURES = {
    "run-failed": Proc(1, "", "segfault"),
    "timeout": Proc(124, "", "timed out after 300 s"),
    "unreadable": ok("I think everything is fine."),
    "token-expired": Proc(1, json.dumps({"is_error": True, "result": "OAuth token has expired. Please run /login"}),
                          ""),
    "no-token": Proc(1, json.dumps({"is_error": True, "result": "Invalid API key · Please run /login"}), ""),
}


@pytest.mark.parametrize("failure", sorted(FAILURES))
def test_failed_triage_keeps_the_cursor(env, failure):
    cfg, store, tmp = env
    _baseline(cfg)
    _file(store, "N-1", title="new thing")
    before = read_json(tmp / "state" / "cursor.json")
    _wake(cfg, FakeRunner(FAILURES[failure]), now=T0 + timedelta(minutes=5))
    after = read_json(tmp / "state" / "cursor.json")
    assert (after["ledger_seq"], after["event_seq"]) == (before["ledger_seq"], before["event_seq"])
    assert after["fail_count"] == 1
    rows = read_rows(tmp / "state" / "wakes.jsonl")
    assert rows[-1]["outcome"] in ("failed", "unreadable")
    assert not (tmp / "state" / "paused.json").exists()   # a failure is not a usage pause
    runner = FakeRunner(ok({"summary": "ok", "actions": []}))
    _wake(cfg, runner, now=T0 + timedelta(minutes=10))
    assert "N-1" in _seen(runner)
    assert "fail_count" not in read_json(tmp / "state" / "cursor.json")


def test_repeated_failures_file_one_card_and_hold_the_batch(env):
    from dragonos.waker.wake import HOLD_FAILS, HOLD_MINUTES
    cfg, store, tmp = env
    cfg.waker = replace(cfg.waker, max_per_hour=50, max_per_day=500)
    _baseline(cfg)
    _file(store, "N-1")
    bad = Proc(1, "", "segfault")
    t = T0
    for _ in range(HOLD_FAILS):
        t += timedelta(minutes=5)
        _wake(cfg, FakeRunner(bad), now=t)
    cards = [it for it in store.list_items() if it.source == SOURCE]
    assert len(cards) == 1 and "holding" in cards[0].body.lower()
    # the same batch is not retried
    runner = FakeRunner(bad)
    t += timedelta(minutes=5)
    assert "holding" in _wake(cfg, runner, now=t)[-1]
    assert runner.calls == []
    # a new change retries (old batch included)
    _file(store, "N-2")
    t += timedelta(minutes=5)
    _wake(cfg, runner, now=t)
    assert len(runner.claude_calls()) == 1
    assert len([it for it in store.list_items() if it.source == SOURCE]) == 1
    # ... still failing: held again until the cooldown has passed
    runner = FakeRunner(ok({"summary": "back", "actions": []}))
    t += timedelta(minutes=5)
    assert "holding" in _wake(cfg, runner, now=t)[-1] and runner.calls == []
    t += timedelta(minutes=HOLD_MINUTES)
    _wake(cfg, runner, now=t)
    assert set(_seen(runner)) >= {"N-1", "N-2"}
    assert "fail_count" not in read_json(tmp / "state" / "cursor.json")


def test_hold_survives_the_wakers_own_ledger_commits(env):
    from dragonos.waker.wake import HOLD_FAILS
    cfg, store, tmp = env
    led = _ledger_repo(tmp)
    cfg.waker = replace(cfg.waker, ledger_dir=led, max_per_hour=50, max_per_day=500)
    _baseline(cfg)
    _file(store, "N-1")
    (led / "LEDGER.md").write_text((led / "LEDGER.md").read_text(encoding="utf-8") + "- owner line\n",
                                   encoding="utf-8")
    _git(led, "commit", "-qam", "owner")
    t = T0
    for _ in range(HOLD_FAILS):
        t += timedelta(minutes=5)
        _wake(cfg, FakeRunner(Proc(1, "", "segfault")), now=t)
    runner = FakeRunner()
    assert "holding" in _wake(cfg, runner, now=t + timedelta(minutes=5))[-1] and runner.calls == []
    # the owner's ledger edit was never digested: it is still on the page after the hold
    runner = FakeRunner(ok({"summary": "s", "actions": []}))
    _wake(cfg, runner, now=t + timedelta(minutes=70))
    whys = [c["why"] for c in _changes(runner.claude_calls()[0])]
    assert "ledger" in whys and "new-item" in whys
    assert "failed" in (led / "LEDGER.md").read_text(encoding="utf-8")


def test_force_skips_the_hold(env):
    from dragonos.waker.wake import HOLD_FAILS
    cfg, store, tmp = env
    cfg.waker = replace(cfg.waker, max_per_hour=50, max_per_day=500)
    _baseline(cfg)
    _file(store, "N-1")
    t = T0
    for _ in range(HOLD_FAILS):
        t += timedelta(minutes=5)
        _wake(cfg, FakeRunner(Proc(1, "", "segfault")), now=t)
    runner = FakeRunner(ok({"summary": "s", "actions": []}))
    _wake(cfg, runner, now=t + timedelta(minutes=5), force=True)
    assert len(runner.claude_calls()) == 1


def test_resume_with_a_backlog_pages_within_the_caps(env):
    from dragonos.waker.precheck import MAX_CHANGES
    from dragonos.waker.wake import pause
    cfg, store, tmp = env
    cfg.waker = replace(cfg.waker, max_per_hour=2, max_per_day=24)
    _baseline(cfg)
    cid = pause(store, tmp / "state", "usage limit reached", T0)
    n = 2 * MAX_CHANGES + 20
    ids = [f"B-{i}" for i in range(1, n + 1)]
    for iid in ids:
        _file(store, iid)
    store.transition(cid, "done", by="owner", note="desk: resume", answer={"option_id": "resume"})
    runner = FakeRunner(*[ok({"summary": "s", "actions": []}) for _ in range(5)])
    t = T0
    for _ in range(4):   # 4 passes in 20 min: 2 wakes, then the hour cap
        t += timedelta(minutes=5)
        _wake(cfg, runner, now=t)
    calls = runner.claude_calls()
    assert len(calls) == 2 and all(len(_changes(c)) <= MAX_CHANGES for c in calls)
    t += timedelta(hours=1)
    _wake(cfg, runner, now=t)
    seen = [i for i in _seen(runner) if i and i.startswith("B-")]
    assert seen == ids


def test_limit_pause_keeps_the_cursor(env):
    cfg, store, tmp = env
    _baseline(cfg)
    _file(store, "N-1")
    before = read_json(tmp / "state" / "cursor.json")
    limit = Proc(1, json.dumps({"is_error": True, "result": "Claude AI usage limit reached|1700000000"}), "")
    _wake(cfg, FakeRunner(limit), now=T0 + timedelta(minutes=5))
    after = read_json(tmp / "state" / "cursor.json")
    assert (after["ledger_seq"], after["event_seq"]) == (before["ledger_seq"], before["event_seq"])
    paused = read_json(tmp / "state" / "paused.json")
    store.transition(paused["card"], "done", by="owner", note="desk: resume", answer={"option_id": "resume"})
    runner = FakeRunner(ok({"summary": "s", "actions": []}))
    _wake(cfg, runner, now=T0 + timedelta(minutes=10))
    assert "N-1" in _seen(runner)
