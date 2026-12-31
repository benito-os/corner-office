"""deploy/release/dragonos-release (Hubs Phase 6, design section 5): it refuses a missing, expired, foreign-owned or
wrong-commit confirmation and never calls systemctl under --dry-run. Every command goes to a fake runner."""
from __future__ import annotations

import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

WRAPPER = Path(__file__).resolve().parent.parent / "deploy" / "release" / "dragonos-release"
SHA = "1a2b3c4d5e6f1a2b3c4d5e6f1a2b3c4d5e6f1a2b"
NOW = dt.datetime(2026, 11, 27, 13, 0, tzinfo=dt.timezone.utc)

pytestmark = pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX owners and modes")


def _load():
    """The wrapper as a module, with no bytecode written beside it (deploy/ holds text files only)."""
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader = importlib.machinery.SourceFileLoader("dragonos_release_wrapper", str(WRAPPER))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = old
    return mod


class Runner:
    """A fake for every command the wrapper runs. ``fail`` maps a word in the command to a non-zero exit;
    ``raise_on`` to an OSError. It models the box: the desk is up until ``systemctl stop`` and again after a
    ``systemctl start`` that succeeds, ``is-active`` says so, and ``dragonos backup`` exits 2 while the desk is up
    (cli.py refuses a backup while a desk answers)."""

    def __init__(self, head=SHA, remote=SHA, dirty="", branch="main", dry_out="(dry-run, would stop) dragonos.service\n",
                 fail=(), raise_on=()):
        self.calls: list[list[str]] = []
        self.head, self.remote, self.dirty, self.branch, self.dry_out = head, remote, dirty, branch, dry_out
        self.fail, self.raise_on = set(fail), set(raise_on)
        self.desk_up = True

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        joined = " ".join(argv)
        if any(w in joined for w in self.raise_on):
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        code = 1 if any(w in joined for w in self.fail) else 0
        if argv[:2] == ["systemctl", "stop"] and code == 0:
            self.desk_up = False
        elif argv[:2] == ["systemctl", "start"] and code == 0:
            self.desk_up = True
        elif argv[:2] == ["systemctl", "is-active"]:
            code = 0 if self.desk_up else 3
        elif argv[-1:] == ["backup"] and self.desk_up:
            code = 2   # "a desk is running; stop it first"
        out = ""
        if "--porcelain" in argv:
            out = self.dirty
        elif "--abbrev-ref" in argv:
            out = self.branch + "\n"
        elif argv[:2] == ["git", "ls-remote"]:
            out = f"{self.remote}\trefs/tags/v0.18.0^{{}}\n"
        elif argv[-2:] == ["rev-parse", "HEAD"]:
            out = self.head + "\n"
        elif "--dry-run" in argv:
            out = self.dry_out
        return subprocess.CompletedProcess(argv, code, out, "")


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "releases"
    (root / "dragonos").mkdir(parents=True)
    os.chmod(root, 0o755)
    os.chmod(root / "dragonos", 0o755)
    orch = tmp_path / "orch"
    (orch / "deploy" / "dragonos" / "lock").mkdir(parents=True)
    (orch / "deploy" / "dragonos" / "lock" / "dragonos.txt").write_text("dragonos v0.18.0 lock\n", encoding="utf-8")
    setup = orch / "deploy" / "dragonos" / "dragonos-setup.sh"
    setup.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(setup, 0o755)
    os.chmod(orch, 0o755)
    conf = tmp_path / "release.conf"
    conf.write_text(f"repo=example-owner/dragonos\norch_dir={orch}\nremote=https://example.invalid/dragonos\n"
                    f"src_dir={tmp_path / 'src'}\nlog_dir={tmp_path / 'setup-logs'}\n", encoding="utf-8")
    os.chmod(conf, 0o644)
    return root, conf, orch


def _confirmation(root: Path, mode=0o644, **kw) -> Path:
    data = {"schema": 1, "class": "release", "card_id": "REL-dragonos-v0.18.0@1a2b3c4",
            "repo": "example-owner/dragonos", "tag": "v0.18.0", "tag_sha": SHA, "hub": "owner", "answer": "publish",
            "allow": ["git-tag-push", "box-tagged-deploy"], "payload_digest": "0" * 64,
            "confirmed_at": "2026-11-27T12:00:00Z", "expires_at": "2026-11-27T16:00:00Z",
            "written_by": "dragonos serve 0.18.0"}
    data.update(kw)
    path = root / "dragonos" / "v0.18.0.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(path, mode)
    return path


def _main(env, runner, *args, owners=None, conf_owners=None):
    root, conf, _orch = env
    me = {os.geteuid()}
    return _load().main(["--tag", "v0.18.0", *args], confirm_dir=root, conf_path=conf, run=runner,
                        now=lambda: NOW, owners=owners if owners is not None else me,
                        conf_owners=conf_owners if conf_owners is not None else me, sleep=lambda s: None,
                        finish=lambda: NOW + dt.timedelta(minutes=2),
                        stream=lambda argv, log: runner(argv).returncode)


def _systemctl(runner):
    return [c for c in runner.calls if c and c[0] == "systemctl"]


def _result(root):
    return json.loads((root / "dragonos" / "v0.18.0.result").read_text(encoding="utf-8"))


def test_dry_run_checks_and_never_calls_systemctl(env, capsys):
    _confirmation(env[0])
    r = Runner()
    assert _main(env, r, "--dry-run") == 0
    assert _systemctl(r) == [] and "nothing changed" in capsys.readouterr().out
    assert not any("backup" in c for c in r.calls)
    setup = [c for c in r.calls if "--dry-run" in c][0]
    assert setup[0] == str(env[2] / "deploy" / "dragonos" / "dragonos-setup.sh")
    assert ["git", "ls-remote", "--", "https://example.invalid/dragonos"] == next(
        c for c in r.calls if c[:2] == ["git", "ls-remote"])[:4]


@pytest.mark.parametrize("change, message", [
    (dict(repo="someone/dragonos"), "repo is not example-owner/dragonos"),
    (dict(tag="v0.18.1"), "tag is not v0.18.0"),
    (dict(allow=["git-tag-push"]), "box-tagged-deploy is not allowed"),
    (dict(answer="hold"), "answer is not publish"),
    (dict(**{"class": "money"}), "class is not release"),
    (dict(schema=True), "schema is not 1"),
    (dict(hub="Not A Hub"), "hub is not a hub name"),
    (dict(payload_digest="xyz"), "payload_digest is not 64 hex"),
    (dict(card_id="../etc"), "card_id is not an item id"),
    (dict(confirmed_at="2026-11-27T12:00:00Z", expires_at="2026-11-28T12:00:01Z"), "outside its time window"),
    (dict(confirmed_at="2026-11-27T08:00:00Z", expires_at="2026-11-27T12:00:00Z"), "outside its time window"),
    (dict(written_by=None), None),
])
def test_confirmation_form_checks(env, capsys, change, message):
    data = dict(change)
    if data.get("written_by", "") is None:   # a missing key
        path = _confirmation(env[0])
        raw = json.loads(path.read_text(encoding="utf-8"))
        del raw["written_by"]
        path.write_text(json.dumps(raw), encoding="utf-8")
        message = "missing written_by"
    else:
        _confirmation(env[0], **data)
    r = Runner()
    assert _main(env, r) == 2
    assert message in capsys.readouterr().err and _systemctl(r) == []


def test_missing_and_oversized_confirmations_are_refused(env, capsys):
    assert _main(env, Runner(), "--dry-run") == 2 and "no confirmation" in capsys.readouterr().err
    path = _confirmation(env[0])
    path.write_text(path.read_text(encoding="utf-8") + " " * (64 * 1024), encoding="utf-8")
    assert _main(env, Runner()) == 2 and "over 65536 bytes" in capsys.readouterr().err


def test_foreign_owned_confirmation_is_refused(env, capsys):
    _confirmation(env[0])
    r = Runner()
    assert _main(env, r, owners={os.geteuid() + 4242}) == 2
    assert "not owned by root or dragonos" in capsys.readouterr().err and _systemctl(r) == []


def test_group_writable_file_or_folder_is_refused(env, capsys):
    root = env[0]
    _confirmation(root, mode=0o664)
    assert _main(env, Runner()) == 2 and "closed to group and other writes" in capsys.readouterr().err
    _confirmation(root)
    os.chmod(root / "dragonos", 0o775)
    assert _main(env, Runner()) == 2 and "writable by its group or others" in capsys.readouterr().err


@pytest.mark.skipif(getattr(os, "geteuid", lambda: -1)() != 0, reason="chown needs root")
def test_a_folder_owned_by_someone_else_is_refused(env, capsys):
    root = env[0]
    _confirmation(root)
    os.chown(root / "dragonos", 54321, 54321)
    assert _main(env, Runner(), owners={0}) == 2 and "not owned by root or dragonos" in capsys.readouterr().err


def test_symlinked_confirmation_is_refused(env, tmp_path, capsys):
    real = _confirmation(env[0])
    moved = tmp_path / "elsewhere.json"
    real.rename(moved)
    real.symlink_to(moved)
    assert _main(env, Runner()) == 2 and "cannot be opened (a symlink?)" in capsys.readouterr().err


def test_release_conf_must_be_owned_by_root_and_closed_to_others(env, capsys):
    _confirmation(env[0])
    os.chmod(env[1], 0o666)
    assert _main(env, Runner()) == 2 and "owned by root and not writable by others" in capsys.readouterr().err
    os.chmod(env[1], 0o644)
    assert _main(env, Runner(), conf_owners={os.geteuid() + 4242}) == 2
    assert "owned by root" in capsys.readouterr().err


@pytest.mark.parametrize("runner, message", [
    (dict(dirty=" M x\n"), "not clean"),
    (dict(branch="feature"), "not on main"),
    (dict(remote="9" * 40), "the remote tag v0.18.0 is at 9999"),
    (dict(dry_out="(dry-run, would stop) dragonos-hub@nova.service\n"), "would stop: (dry-run, would stop) dragonos-hub"),
    (dict(fail={"--dry-run"}), "--dry-run exited 1"),
])
def test_preflight_checks(env, capsys, runner, message):
    _confirmation(env[0])
    r = Runner(**runner)
    assert _main(env, r) == 2
    assert message in capsys.readouterr().err and _systemctl(r) == []


def test_lock_must_name_the_tag(env, capsys):
    _confirmation(env[0])
    (env[2] / "deploy" / "dragonos" / "lock" / "dragonos.txt").write_text("dragonos v0.17.0\n", encoding="utf-8")
    r = Runner()
    assert _main(env, r) == 2 and "does not name v0.18.0" in capsys.readouterr().err and _systemctl(r) == []


def test_a_full_run_deploys_and_writes_the_result(env):
    root = env[0]
    _confirmation(root)
    r = Runner()
    assert _main(env, r) == 0
    assert _systemctl(r)[:2] == [["systemctl", "stop", "dragonos"], ["systemctl", "start", "dragonos"]]
    backup = next(c for c in r.calls if "backup" in c)
    assert backup == ["runuser", "-u", "dragonos", "--", "env", "HOME=/home/dragonos",
                      "DRAGONOS_CONFIG=/home/dragonos/.dragonos/config.yml", "/opt/dragonos/venv/bin/dragonos", "backup"]
    result = _result(root)
    assert result["state"] == "ok" and result["tag_sha"] == SHA and result["card_id"] == "REL-dragonos-v0.18.0@1a2b3c4"
    assert (result["started_at"], result["finished_at"]) == ("2026-11-27T13:00:00Z", "2026-11-27T13:02:00Z")
    assert "at" not in result


def test_a_head_mismatch_never_restarts_the_desk(env):
    root = env[0]
    _confirmation(root)
    r = Runner(head="8" * 40)
    assert _main(env, r) == 1
    assert (_result(root)["state"], _result(root)["step"]) == ("failed", "head")
    assert _systemctl(r) == [["systemctl", "stop", "dragonos"]]
    assert not any("--version" in c for c in r.calls)


def test_a_setup_failure_leaves_the_desk_stopped(env):
    root = env[0]
    _confirmation(root)
    r = Runner(fail={"setup.sh --phase"})
    assert _main(env, r) == 1 and _result(root)["step"] == "setup"
    assert _systemctl(r) == [["systemctl", "stop", "dragonos"]] and not any("--version" in c for c in r.calls)


def test_a_start_failure_after_a_verified_head_restarts_only_a_runnable_desk(env):
    root = env[0]
    _confirmation(root)
    r = Runner(fail={"systemctl start"})
    assert _main(env, r) == 1 and _result(root)["step"] == "start"
    assert any("--version" in c for c in r.calls)
    assert _systemctl(r).count(["systemctl", "start", "dragonos"]) == 2   # the deploy's start, then the retry
    r2 = Runner(fail={"systemctl start", "--version"})
    assert _main(env, r2) == 1 and _systemctl(r2).count(["systemctl", "start", "dragonos"]) == 1


@pytest.mark.parametrize("raise_on, step", [("setup.sh --phase", "setup"), ("rev-parse HEAD", "head")])
def test_an_os_error_while_the_install_may_be_half_replaced_never_restarts(env, raise_on, step):
    root = env[0]
    _confirmation(root)
    r = Runner(raise_on={raise_on})
    assert _main(env, r) == 1
    result = _result(root)
    assert (result["state"], result["step"]) == ("failed", step) and "FileNotFoundError" in result["detail"]
    assert ["systemctl", "start", "dragonos"] not in _systemctl(r) and not any("--version" in c for c in r.calls)


@pytest.mark.parametrize("raise_on, step", [("systemctl stop", "stop"), ("venv/bin/dragonos backup", "backup")])
def test_an_os_error_before_anything_is_installed_restarts_the_old_desk(env, raise_on, step):
    root = env[0]
    _confirmation(root)
    r = Runner(raise_on={raise_on})
    assert _main(env, r) == 1 and _result(root)["step"] == step
    assert any("--version" in c for c in r.calls) and ["systemctl", "start", "dragonos"] in _systemctl(r)


def test_the_desk_is_stopped_before_the_backup(env):
    """B1: ``dragonos backup`` refuses while a desk answers; the fake refuses too, so the order is pinned."""
    root = env[0]
    _confirmation(root)
    r = Runner()
    assert _main(env, r) == 0 and _result(root)["state"] == "ok"
    order = [c[1] if c[0] == "systemctl" else c[-1] for c in r.calls if c[0] == "systemctl" or c[-1] == "backup"]
    assert order[:2] == ["stop", "backup"]


def test_a_failed_backup_starts_the_old_desk_again(env):
    root = env[0]
    _confirmation(root)
    r = Runner(fail={"venv/bin/dragonos backup"})
    assert _main(env, r) == 1 and _result(root)["step"] == "backup"
    assert _systemctl(r)[0] == ["systemctl", "stop", "dragonos"] and r.desk_up is True
    assert not any("setup.sh --phase" in " ".join(c) for c in r.calls)


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
                                 subprocess.SubprocessError("x")])
def test_any_exception_during_setup_still_writes_the_result(env, exc):
    root = env[0]
    _confirmation(root)
    r = Runner()

    def boom(argv, log):
        r.calls.append(list(argv))
        raise exc
    me = {os.geteuid()}
    call = lambda: _load().main(["--tag", "v0.18.0"], confirm_dir=root, conf_path=env[1], run=r, now=lambda: NOW,
                                owners=me, conf_owners=me, sleep=lambda s: None, stream=boom)
    if isinstance(exc, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            call()
    else:
        assert call() == 1
    result = _result(root)
    assert (result["state"], result["step"]) == ("failed", "setup") and type(exc).__name__ in result["detail"]
    assert ["systemctl", "start", "dragonos"] not in _systemctl(r)


def test_setup_output_is_streamed_to_a_capped_log(env, tmp_path, monkeypatch):
    mod = _load()
    script = tmp_path / "setup.sh"
    script.write_text("#!/bin/sh\nfor i in 1 2 3 4 5; do echo line $i stage checksum mismatch; done\nexit 1\n",
                      encoding="utf-8")
    os.chmod(script, 0o755)
    log = tmp_path / "logs" / "v0.18.0.setup.log"
    assert mod.stream_run([str(script)], log, cap=60) == 1
    text = log.read_text(encoding="utf-8")
    assert text.startswith("line 1 stage checksum mismatch") and text.endswith("... log capped\n")


def test_the_result_is_written_through_an_exclusive_temporary_file(env, tmp_path):
    root = env[0]
    _confirmation(root)
    victim = tmp_path / "victim.txt"
    victim.write_text("root-owned file\n", encoding="utf-8")
    for n in range(3):   # a planted hard link under any name the old code used is never written through
        os.link(victim, root / "dragonos" / f".v0.18.0.result.{os.getpid()}{'.x' * n}.tmp")
    assert _main(env, Runner()) == 0
    assert victim.read_text(encoding="utf-8") == "root-owned file\n" and _result(root)["state"] == "ok"


def test_every_command_gets_a_fixed_path(env):
    _confirmation(env[0])
    seen = []

    class R(Runner):
        def __call__(self, argv, **kw):
            seen.append(kw.get("env"))
            return super().__call__(argv, **kw)
    assert _main(env, R(), "--dry-run") == 0
    assert seen and all(e and e["PATH"] == _load().PATH_ENV for e in seen)


def test_orch_dir_and_setup_script_must_be_closed_to_others(env, capsys):
    _confirmation(env[0])
    os.chmod(env[2], 0o777)
    assert _main(env, Runner(), "--dry-run") == 2 and "orch_dir" in capsys.readouterr().err
    os.chmod(env[2], 0o755)
    setup = env[2] / "deploy" / "dragonos" / "dragonos-setup.sh"
    os.chmod(setup, 0o777)
    assert _main(env, Runner(), "--dry-run") == 2 and "the setup script" in capsys.readouterr().err


def test_a_real_subprocess_dry_run_on_a_temp_tree(tmp_path):
    """No fake runner: real git against a temporary deploy repository checkout and a local remote with the tag, a real
    setup script that prints the running-desk line. --dry-run changes nothing."""
    import shutil
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    from tests.release import helpers as rh
    remote = tmp_path / "remote"
    remote.mkdir()
    rh.git(remote, "init", "-q", "-b", "main")
    rh.write(remote, "x.txt", "x\n")
    rh.git(remote, "add", "-A")
    rh.git(remote, "commit", "-q", "-m", "x")
    rh.git(remote, "tag", "v0.18.0")
    sha = rh.git(remote, "rev-parse", "HEAD")
    orch = tmp_path / "orch"
    orch.mkdir()
    rh.git(orch, "init", "-q", "-b", "main")
    rh.write(orch, "deploy/dragonos/lock/dragonos.txt", "dragonos v0.18.0\n")
    rh.write(orch, "deploy/dragonos/dragonos-setup.sh",
             "#!/bin/sh\necho '(dry-run, would stop) dragonos.service'\nexit 0\n")
    os.chmod(orch / "deploy" / "dragonos" / "dragonos-setup.sh", 0o755)
    rh.git(orch, "add", "-A")
    rh.git(orch, "commit", "-q", "-m", "lock: dragonos v0.18.0")
    for d in (orch, orch / "deploy", orch / "deploy" / "dragonos"):
        os.chmod(d, 0o755)
    root = tmp_path / "releases"
    (root / "dragonos").mkdir(parents=True)
    os.chmod(root, 0o755)
    os.chmod(root / "dragonos", 0o755)
    conf = tmp_path / "release.conf"
    conf.write_text(f"repo=example-owner/dragonos\norch_dir={orch}\nremote={remote}\n", encoding="utf-8")
    os.chmod(conf, 0o644)
    _confirmation(root, tag_sha=sha)
    me = {os.geteuid()}
    old = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("GIT_")}
    try:
        code = _load().main(["--tag", "v0.18.0", "--dry-run"], confirm_dir=root, conf_path=conf, now=lambda: NOW,
                            owners=me, conf_owners=me)
    finally:
        os.environ.update(old)
    assert code == 0
    assert sorted(p.name for p in (root / "dragonos").iterdir()) == ["v0.18.0.json"]


def test_every_command_gets_roots_home(env):
    _confirmation(env[0])
    seen = []

    class R(Runner):
        def __call__(self, argv, **kw):
            seen.append(kw.get("env"))
            return super().__call__(argv, **kw)
    assert _main(env, R(), "--dry-run") == 0
    import pwd
    assert all(e["HOME"] == pwd.getpwuid(os.geteuid()).pw_dir for e in seen)


def test_an_unwritable_log_folder_stops_nothing(env, tmp_path):
    root = env[0]
    _confirmation(root)
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x", encoding="utf-8")
    conf = env[1]
    conf.write_text(conf.read_text(encoding="utf-8") + f"log_dir={blocker / 'logs'}\n", encoding="utf-8")
    r = Runner()
    me = {os.geteuid()}
    code = _load().main(["--tag", "v0.18.0"], confirm_dir=root, conf_path=conf, run=r, now=lambda: NOW, owners=me,
                        conf_owners=me, sleep=lambda s: None,
                        stream=lambda argv, log: (log.parent.mkdir(parents=True, exist_ok=True), r(argv))[1].returncode)
    assert code == 1 and _result(root)["step"] == "log"   # the stream makes its folder as stream_run does
    assert _systemctl(r) == [] and r.desk_up is True
