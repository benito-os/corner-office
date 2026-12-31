"""v0.17.0 answer-triggered project work runs (``waker.work.projects``): config, the queue, the sandbox copy, the
read-back allowlist, verify, landing on the base branch, failure cards, the cap, the pause, the CLI. No real model
and no sudo: a fake runner stands in for every ``sudo -u <work uid>`` call (it unpacks the tar, edits the copy as
"the model", runs verify); git is real (temp repos)."""
from __future__ import annotations

import json
import shutil
import subprocess
import tarfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dragonos import cli
from dragonos import config as cfgmod
from dragonos.config import ProjectWorkConfig, WakerConfig, WakerWorkConfig
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.waker import project_work
from dragonos.waker.project_work import PROJECT_DENY, collect, matches
from dragonos.waker.state import Proc, read_json, read_rows
from dragonos.waker.wake import run_project, status, wake

T0 = datetime(2026, 11, 15, 2, 10, tzinfo=timezone.utc)
SLUG = "pack"


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       capture_output=True, text=True, check=True)
    return p.stdout.strip()


def _clone(tmp: Path) -> Path:
    seed = tmp / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "src").mkdir()
    (seed / "src" / "sign.ts").write_text("old\n", encoding="utf-8")
    (seed / "batches").mkdir()
    (seed / "batches" / "R8.json").write_text("{}\n", encoding="utf-8")
    (seed / "README.md").write_text("x\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(seed, "branch", "rollout")
    origin = tmp / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
    repos = tmp / "repos"
    repos.mkdir()
    subprocess.run(["git", "clone", "-q", "-b", "rollout", str(origin), str(repos / SLUG)], check=True)
    return repos


def ok(answer: dict | str, cost: float = 1.5) -> Proc:
    result = answer if isinstance(answer, str) else json.dumps(answer)
    return Proc(0, json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": result,
                               "usage": {"input_tokens": 1000, "output_tokens": 50}, "total_cost_usd": cost}))


READY = '{"status": "ready", "title": "Redraw frame", "summary": "corner made lighter"}'


def edit_copy(cwd: Path) -> None:
    (cwd / "src" / "sign.ts").write_text("new\n", encoding="utf-8")
    (cwd / "batches" / "R9.json").write_text('{"round": 9}\n', encoding="utf-8")
    (cwd / "README.md").write_text("model touched this too\n", encoding="utf-8")   # outside the allowlist


class Box:
    """The fake runner: plays sudo -u worker for tar, ln, pkill, rm, verify and claude."""

    def __init__(self, model=None, verify_rc=0, triage=None):
        self.model = model or (lambda cwd: (edit_copy(cwd), ok("done\n" + READY))[1])
        self.verify_rc = verify_rc
        self.triage = list(triage or [])
        self.calls: list[dict] = []

    def __call__(self, argv, *, input=None, cwd=None, env=None, timeout=None):
        self.calls.append({"argv": list(argv), "input": input, "cwd": cwd, "env": env, "timeout": timeout})
        if argv[0] != "sudo":   # the triage
            if self.triage:
                return self.triage.pop(0)
            return ok({"summary": "nothing", "actions": []}, cost=0.01)
        rest = argv[argv.index("--") + 1:]
        assert rest[0] == "env" and rest[1].startswith("PATH=") and rest[2:6] == ["/bin/sh", "-c", project_work.UMASK, "sh"]
        rest = rest[6:]
        if rest[:2] == ["/bin/sh", "-c"] and "tar -x" in rest[2]:
            dest, tar = Path(rest[4]), Path(rest[5])
            shutil.rmtree(dest, ignore_errors=True)
            dest.mkdir(parents=True)
            with tarfile.open(tar) as t:
                t.extractall(dest, filter="data")
            return Proc(0)
        if rest[:2] == ["/bin/sh", "-c"]:
            for d in rest[4:]:
                shutil.rmtree(d, ignore_errors=True)
            return Proc(0)
        if rest[:1] in (["ln"], ["pkill"]):
            return Proc(0)
        if "-p" in rest:
            return self.model(Path(cwd))
        return Proc(self.verify_rc, "", "verify broke" if self.verify_rc else "")

    def model_calls(self):
        return [c for c in self.calls if c["argv"][0] == "sudo" and "-p" in c["argv"]]

    def verify_calls(self):
        return [c for c in self.calls if c["argv"][0] == "sudo" and c["argv"][-1] == "check"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "config.yml").write_text(f"store: {(tmp_path / 'store').as_posix()}\n", encoding="utf-8")
    prompt = tmp_path / "redraw.md"
    prompt.write_text("# Redraw\n\nRedraw the photo frame.\n", encoding="utf-8")
    repos = _clone(tmp_path)
    (tmp_path / "sandbox" / "in").mkdir(parents=True)
    (tmp_path / "sandbox" / "runs").mkdir()
    cfg = cfgmod.load(tmp_path / "cfg" / "config.yml")
    pw = ProjectWorkConfig(prompt=prompt, paths=("src/*.ts", "batches/R*.json"), sources=("nova",),
                           require=("batches/R*.json",), verify=(("node", "check"),))
    cfg.waker = WakerConfig(enabled=True, state_dir=tmp_path / "state", morning="",
                            work=WakerWorkConfig(user="worker", repos_dir=repos, sandbox_dir=tmp_path / "sandbox",
                                                 projects={SLUG: pw}))
    store = Store(tmp_path / "store")
    yield cfg, store, tmp_path
    store.close()


def _answer(store: Store, iid="NOVA-r8.PHOTO.std", option="fix", text="the corner is too dark",
            project=None, source="nova") -> Item:
    store.save(Item(id=iid, kind="approval", state="needs-owner", title="NOVA · PHOTO · draft", project=project,
                    source=source, options=[Option("approve", "Approve"), Option("fix", "Fix"),
                                            Option("redraw", "Redraw"), Option("skip", "Skip")],
                    extra={"card": {"question": "Is it right?", "why": "spacing"}}))
    store.transition(iid, "done", by="owner", note=f"phone: {option}", answer={"option_id": option, "text": text})
    return store.get(iid)


def _wake(cfg, runner, now):
    return wake(cfg, runner=runner, now=now, out=lambda *_: None)


def _baseline(cfg):
    _wake(cfg, Box(), T0)


# -- config ------------------------------------------------------------------------------------------------------

def test_config_round_trip_and_checks(tmp_path):
    raw = ("store: s\nwaker:\n  enabled: true\n  work:\n    user: dragonos-work\n    sandbox_dir: /var/lib/w\n"
           "    projects:\n      nova-icon-pack:\n        prompt: /opt/w/nova.md\n        paths: [src/std/**]\n"
           "        sources: [nova]\n        base: style-rollout\n        links: {tools/kit/node_modules: /opt/w/nm}\n"
           "        path_prepend: [/opt/w/node/bin]\n        verify: [[node, --test, a.ts]]\n")
    p = tmp_path / "c.yml"
    p.write_text(raw, encoding="utf-8")
    c = cfgmod.load(p)
    pw = c.waker.work.projects["nova-icon-pack"]
    assert c.waker.work.enabled is False and pw.on_answers == ("fix", "redraw") and pw.base == "style-rollout"
    assert pw.links == (("tools/kit/node_modules", Path("/opt/w/nm")),) and pw.verify == (("node", "--test", "a.ts"),)
    cfgmod.save(c, tmp_path / "d.yml")
    assert cfgmod.load(tmp_path / "d.yml") == c
    for bad in ("paths: [../x]", "paths: [/etc/x]", "paths: [.git/hooks/*]", "paths: []", "prompt: rel.md",
                "verify: [node]", "base: ../x", "on_answers: []", "colour: red"):
        key = bad.split(":")[0]
        lines = [ln for ln in raw.splitlines() if not ln.strip().startswith(key + ":")] + [f"        {bad}"]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with pytest.raises(ValueError):
            cfgmod.load(p)


def test_absent_projects_key_changes_nothing(tmp_path):
    p = tmp_path / "c.yml"
    p.write_text("store: s\nwaker:\n  enabled: true\n", encoding="utf-8")
    c = cfgmod.load(p)
    assert c.waker.work.projects == {} and c.waker.work.sandbox_dir is None
    cfgmod.save(c, tmp_path / "d.yml")
    assert "projects" not in (tmp_path / "d.yml").read_text(encoding="utf-8")


def test_globs_are_one_level_unless_double_star():
    assert matches("src/a.ts", ("src/*.ts",)) and not matches("src/x/a.ts", ("src/*.ts",))
    assert matches("src/x/a.ts", ("src/**",)) and matches("a/b/c.png", ("**/*.png",))
    assert not matches("README.md", ("src/**", "batches/R*.json"))


def test_model_may_not_push_or_use_git():
    for word in ("Bash(git push:*)", "Bash(gh:*)", "Bash(git:*)", "Bash(sudo:*)", "Bash(curl:*)", "WebFetch"):
        assert word in PROJECT_DENY


# -- the flow ----------------------------------------------------------------------------------------------------

def test_fix_answer_runs_lands_and_never_pushes(env):
    cfg, store, tmp = env
    _baseline(cfg)
    _answer(store)
    box = Box()
    _wake(cfg, box, T0 + timedelta(minutes=5))
    [call] = box.model_calls()
    argv = call["argv"]
    assert argv[:7] == ["sudo", "-n", "-H", "-u", "worker", "--preserve-env=CLAUDE_CODE_OAUTH_TOKEN", "--"]
    assert argv[argv.index("--model") + 1] == "opus" and argv[argv.index("--setting-sources") + 1] == ""
    assert Path(call["cwd"]) == tmp / "sandbox" / "runs" / "NOVA-r8.PHOTO.std"
    assert "the corner is too dark" in call["input"] and "Redraw the photo frame." in call["input"]
    assert "Is it right?" in call["input"] and "GH_TOKEN" not in call["env"]
    clone = tmp / "repos" / SLUG
    assert _git(clone, "branch", "--show-current") == "rollout"
    assert (clone / "src" / "sign.ts").read_text() == "new\n" and (clone / "batches" / "R9.json").is_file()
    assert (clone / "README.md").read_text() == "x\n"   # outside the allowlist: never taken
    log = _git(clone, "log", "--format=%s", "-3")
    assert "Merge dragonos work NOVA-r8.PHOTO.std: Redraw frame" in log
    assert _git(clone, "rev-list", "--count", "origin/rollout..HEAD") == "2"   # landed locally, not pushed
    assert not any("push" in c["argv"] for c in box.calls)
    assert not (tmp / "repos" / "_waker-work" / "NOVA-r8.PHOTO.std").exists()
    assert not (tmp / "sandbox" / "runs" / "NOVA-r8.PHOTO.std").exists()
    assert len(box.verify_calls()) == 1
    rows = read_rows(tmp / "state" / "work.jsonl")
    assert [r["status"] for r in rows] == ["started", "landed"]
    row = rows[-1]
    assert row["status"] == "landed" and row["files"] == ["batches/R9.json", "src/sign.ts"]
    assert row["total_cost_usd"] == 1.5 and row["plan"] == f"project:{SLUG}"
    assert read_json(tmp / "state" / "project-work.json")["queue"] == []
    # the same answer is never run twice
    box2 = Box()
    _wake(cfg, box2, T0 + timedelta(minutes=10))
    assert box2.model_calls() == []


def test_other_answers_and_projects_do_not_run(env):
    cfg, store, tmp = env
    _baseline(cfg)
    _answer(store, "NOVA-a", option="approve")
    _answer(store, "OTHER-1", option="fix", source="github")
    box = Box()
    _wake(cfg, box, T0 + timedelta(minutes=5))
    assert box.model_calls() == []


def test_project_slug_matches_without_source(env):
    cfg, store, tmp = env
    _baseline(cfg)
    cfg.waker.work.projects[SLUG] = replace(cfg.waker.work.projects[SLUG], sources=())
    _answer(store, "P-1", option="redraw", source="other")
    it = store.get("P-1")
    it.project = SLUG
    store.save(it, touch=False)
    box = Box()
    _wake(cfg, box, T0 + timedelta(minutes=5))
    assert len(box.model_calls()) == 1


def test_symlink_and_unlisted_files_are_refused(tmp_path):
    sb, tree = tmp_path / "sb", tmp_path / "tree"
    (sb / "src").mkdir(parents=True)
    (tree / "src").mkdir(parents=True)
    (sb / "src" / "a.ts").write_text("new", encoding="utf-8")
    (tree / "src" / "a.ts").write_text("old", encoding="utf-8")
    (sb / "src" / "same.ts").write_text("same", encoding="utf-8")
    (tree / "src" / "same.ts").write_text("same", encoding="utf-8")
    (sb / "other.txt").write_text("x", encoding="utf-8")
    secret = tmp_path / "secret"
    secret.write_text("token", encoding="utf-8")
    try:
        (sb / "src" / "link.ts").symlink_to(secret)
    except OSError:
        pytest.skip("no symlinks here")
    changed, refused = collect(sb, tree, ("src/*.ts",), set())
    assert [r for r, _ in changed] == ["src/a.ts"]
    assert refused == ["src/link.ts (symlink)"]


def test_run_without_required_file_fails_with_card(env):
    cfg, store, tmp = env
    _baseline(cfg)
    _answer(store)

    def model(cwd):
        (cwd / "src" / "sign.ts").write_text("new\n", encoding="utf-8")
        return ok(READY)
    _wake(cfg, Box(model=model), T0 + timedelta(minutes=5))
    clone = tmp / "repos" / SLUG
    assert (clone / "src" / "sign.ts").read_text() == "old\n"
    [card] = [i for i in store.list_items() if i.extra.get("waker_key") == "pwork:NOVA-r8.PHOTO.std"]
    assert "a required file is missing" in card.title and card.state == "needs-owner"
    assert (tmp / "sandbox" / "runs" / "NOVA-r8.PHOTO.std").exists()   # kept for a look


def test_blocked_run_and_verify_failure_do_not_land(env):
    cfg, store, tmp = env
    _baseline(cfg)
    _answer(store)
    _wake(cfg, Box(model=lambda cwd: ok('{"status": "blocked", "title": "x", "summary": "photo unreadable"}')),
          T0 + timedelta(minutes=5))
    [card] = [i for i in store.list_items() if i.extra.get("waker_key") == "pwork:NOVA-r8.PHOTO.std"]
    assert "blocked" in card.title and "photo unreadable" in card.body
    clone = tmp / "repos" / SLUG
    head = _git(clone, "rev-parse", "HEAD")
    run_project(cfg, "NOVA-r8.PHOTO.std", now_run=True, runner=Box(verify_rc=1), now=T0 + timedelta(minutes=10),
                out=lambda *_: None)
    assert _git(clone, "rev-parse", "HEAD") == head
    card = store.get(card.id)
    assert "verify failed" in card.title and "verify broke" in card.body


def test_clone_off_its_base_branch_is_refused(env):
    cfg, store, tmp = env
    cfg.waker.work.projects[SLUG] = replace(cfg.waker.work.projects[SLUG], base="main")
    _baseline(cfg)
    _answer(store)
    box = Box()
    _wake(cfg, box, T0 + timedelta(minutes=5))
    assert box.model_calls() == []
    [card] = [i for i in store.list_items() if i.extra.get("waker_key") == "pwork:NOVA-r8.PHOTO.std"]
    assert "base branch" in card.title


def test_day_cap_and_missing_work_uid_keep_the_job(env):
    cfg, store, tmp = env
    _baseline(cfg)
    cfg.waker.work = replace(cfg.waker.work, user="")
    _answer(store)
    box = Box()
    _wake(cfg, box, T0 + timedelta(minutes=5))
    assert box.model_calls() == [] and project_work.pending(tmp / "state") == 1
    cfg.waker.work = replace(cfg.waker.work, user="worker", max_runs_day=1)
    rows = tmp / "state" / "work.jsonl"
    from dragonos.waker.wake import _local
    day = _local(T0 + timedelta(minutes=10), cfg.timezone).date().isoformat()
    rows.write_text(json.dumps({"ts": "2026-11-15T01:00:00Z", "local_date": day, "item": "Z"}) + "\n",
                    encoding="utf-8")
    _wake(cfg, box, T0 + timedelta(minutes=10))
    assert box.model_calls() == [] and project_work.pending(tmp / "state") == 1
    rows.unlink()
    _wake(cfg, box, T0 + timedelta(minutes=15))
    assert len(box.model_calls()) == 1 and project_work.pending(tmp / "state") == 0


def test_usage_limit_pauses_and_keeps_the_job(env):
    cfg, store, tmp = env
    _baseline(cfg)
    _answer(store)
    limit = Proc(1, json.dumps({"is_error": True, "result": "Claude usage limit reached; resets 5am"}))
    _wake(cfg, Box(model=lambda cwd: limit), T0 + timedelta(minutes=5))
    assert (tmp / "state" / "paused.json").exists() and project_work.pending(tmp / "state") == 1


def test_triage_work_request_for_a_queued_item_is_skipped(env):
    cfg, store, tmp = env
    _baseline(cfg)
    _answer(store)
    triage = ok({"summary": "s", "actions": [{"type": "work", "item": "NOVA-r8.PHOTO.std", "plan": "p",
                                              "note": "redraw it"}]})
    box = Box(triage=[triage])
    _wake(cfg, box, T0 + timedelta(minutes=5))
    assert "project work run" in box.calls[0]["input"]   # the triage is told
    assert len(box.model_calls()) == 1                    # one run, the project's


def test_status_and_cli(env, capsys):
    cfg, store, tmp = env
    lines = []
    status(cfg, now=T0, out=lines.append)
    assert any(ln.startswith("project work runs: pack on fix, redraw (0 queued)") for ln in lines)
    rc = run_project(cfg, "NOPE-1", runner=Box(), now=T0, out=lines.append)
    assert rc == 1 and "matches no waker.work.projects rule" in lines[-1]
    args = cli.build_parser().parse_args(["waker", "run-project", "NOVA-1"])
    assert args.item_id == "NOVA-1" and args.action == "run-project" and args.now is False
    _answer(store)
    assert run_project(cfg, "NOVA-r8.PHOTO.std", now=T0, out=lines.append) == 0
    assert (tmp / "state" / "wake.flag").exists() and project_work.pending(tmp / "state") == 1


def test_fifo_and_crash_never_loop(env, monkeypatch):
    """review 1 + 2: a FIFO left in the copy is refused without blocking; a launcher exception is one card and the
    job is gone from the queue (counted once), never retried every wake."""
    import os
    cfg, store, tmp = env
    sb, tree = tmp / "sb", tmp / "tree"
    (sb / "src").mkdir(parents=True)
    (tree / "src").mkdir(parents=True)
    if hasattr(os, "mkfifo"):
        os.mkfifo(sb / "src" / "pipe.ts")
        changed, refused = collect(sb, tree, ("src/*.ts",), set())
        assert changed == [] and refused and "pipe.ts" in refused[0]
    _baseline(cfg)
    _answer(store)
    monkeypatch.setattr(project_work, "collect", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    _wake(cfg, Box(), T0 + timedelta(minutes=5))
    assert project_work.pending(tmp / "state") == 0
    [card] = [i for i in store.list_items() if i.extra.get("waker_key") == "pwork:NOVA-r8.PHOTO.std"]
    assert "launcher failed" in card.title and "disk" in card.body
    assert [r["status"] for r in read_rows(tmp / "state" / "work.jsonl")] == ["started"]


def test_dot_paths_and_caps_are_refused(tmp_path, monkeypatch):
    sb, tree = tmp_path / "sb", tmp_path / "tree"
    (sb / "src" / ".hidden").mkdir(parents=True)
    tree.mkdir()
    (sb / "src" / ".hidden" / "a.ts").write_text("x", encoding="utf-8")
    for i in range(5):
        (sb / "src" / f"f{i}.ts").write_text(str(i), encoding="utf-8")
    changed, refused = collect(sb, tree, ("src/**",), set())
    assert len(changed) == 5 and refused == ["src/.hidden/a.ts (a dot path)"]
    monkeypatch.setattr(project_work, "MAX_FILES", 2)
    changed, refused = collect(sb, tree, ("src/**",), set())
    assert len(changed) == 3 and any("stopped at 3" in r for r in refused)
