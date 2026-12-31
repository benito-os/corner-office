"""Task 7: the shim install, ``gated``, the per-session env and the laptop PAT."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from dragonos.config import Config, SessionsConfig
from dragonos.gate import gitshim
from dragonos.gate.install import (gate_env, gated, install_shims, laptop_git_env, session_tmp, shim_dir,
                                   state_dir)
from dragonos.lanes.sessions import session_env


def _cfg(tmp_path, **kw) -> Config:
    return Config(store=tmp_path / "store", lanes_dir=tmp_path / "lanes", **kw)


def test_install_writes_posix_and_cmd_shims(tmp_path):
    d = install_shims(tmp_path / "bin", sys.executable, windows=True)
    assert {p.name for p in d.iterdir()} == {"git", "gh", "git.cmd", "gh.cmd"}
    assert {p.name for p in install_shims(tmp_path / "bin2", sys.executable, windows=False).iterdir()} == {"git", "gh"}
    assert b"\r\n" in (d / "git.cmd").read_bytes()


def test_shim_scripts_quote_paths_with_spaces(tmp_path):   # Review Focus 5
    py = tmp_path / "a b" / "python.exe"
    d = install_shims(tmp_path / "c d" / "bin", str(py), windows=True)
    assert f'"{py}"' in (d / "git.cmd").read_text() and f'"{py.as_posix()}"' in (d / "git").read_text()
    assert (d / "gh").read_text().startswith("#!/bin/sh\n") and "shim gh" in (d / "gh").read_text()
    assert "-I -m dragonos.gate.shim git %*" in (d / "git.cmd").read_text()


def test_which_git_is_the_shim(tmp_path):   # runs on laptop and box
    cfg = _cfg(tmp_path)
    install_shims(shim_dir(cfg), sys.executable, windows=sys.platform == "win32")
    assert gated(cfg) is True
    env = session_env("S-1", extra=gate_env(cfg, "S-1", {}))
    assert Path(shutil.which("git", path=env["PATH"])).parent == shim_dir(cfg)
    assert env["PATH"].split(os.pathsep)[0] == str(shim_dir(cfg))


def test_missing_shim_dir_falls_back_to_hook_tables(tmp_path):   # Review Focus 1
    assert gated(Config(store=tmp_path)) is False
    cfg = _cfg(tmp_path)
    assert gated(cfg) is False                                   # nothing installed
    env = gate_env(cfg, "S-1", {})
    assert "PATH" not in env and env["TMPDIR"] == str(session_tmp(cfg, "S-1"))


def test_gated_needs_the_running_interpreter_and_enabled(tmp_path):
    cfg = _cfg(tmp_path)
    install_shims(shim_dir(cfg), str(tmp_path / "other" / "python"), windows=sys.platform == "win32")
    assert gated(cfg) is False                                   # stale: names another python
    install_shims(shim_dir(cfg), sys.executable, windows=sys.platform == "win32")
    assert gated(cfg) is True
    cfg.gate.enabled = False
    assert gated(cfg) is False


def test_session_tmp_is_private_and_per_rid(tmp_path):
    cfg = _cfg(tmp_path)
    a, b = session_tmp(cfg, "S-1"), session_tmp(cfg, "S-2")
    assert a != b and a.is_dir() and a.parent == tmp_path / "lanes" / "tmp"
    if sys.platform != "win32":
        assert a.stat().st_mode & 0o777 == 0o700
    assert state_dir(cfg).parent == shim_dir(cfg).parent


def test_session_env_strips_git_runner_vars(monkeypatch):
    for name in gitshim.ENV_RUNNERS:
        monkeypatch.setenv(name, "x")
    env = session_env("S-1")
    assert not set(gitshim.ENV_RUNNERS) & set(env)
    assert session_env("S-1", extra={"GIT_SSH_COMMAND": "mine"})["GIT_SSH_COMMAND"] == "mine"   # extra is last


def test_host_never_sets_the_listed_git_vars(tmp_path, monkeypatch):
    """Ledger carry (Task 3): the decider lists these, so the host's session env must not carry them."""
    cfg = _cfg(tmp_path)
    pat = tmp_path / "pat"
    pat.write_text("tok\n")
    cfg.sessions = SessionsConfig(laptop_pat_file=pat)
    env = gate_env(cfg, "S-1", {"DRAGONOS_GATE": "x"}, gate_on=True)
    env.update(laptop_git_env(cfg, "/usr/bin/gh"))
    for name in ("GIT_COMMON_DIR", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_TEMPLATE_DIR", "GIT_ALLOW_PROTOCOL",
                 "GIT_CONFIG_PARAMETERS", *gitshim.ENV_RUNNERS):
        assert name not in env


def test_laptop_pat_file_sets_gh_token_for_sessions_only(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert laptop_git_env(cfg, "gh") == {}                       # unset: the owner's own login stays
    pat = tmp_path / "pat.txt"
    cfg.sessions = SessionsConfig(laptop_pat_file=pat)
    assert laptop_git_env(cfg, "gh") == {}                       # unreadable: same
    pat.write_text("  ghp_secret \n")
    env = laptop_git_env(cfg, "C:/Program Files/gh/gh.exe")
    assert env["GH_TOKEN"] == "ghp_secret" and env["GIT_CONFIG_COUNT"] == "2"
    assert (env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]) == ("credential.helper", "")
    assert env["GIT_CONFIG_KEY_1"] == "credential.helper"
    assert env["GIT_CONFIG_VALUE_1"] == '!"C:/Program Files/gh/gh.exe" auth git-credential'
    assert "=" not in env["GIT_CONFIG_VALUE_1"] and gitshim.HOST_CRED_HELPER_VALUES == frozenset()   # no host global
    # the decider does not list the host's own helper values, and still lists anyone else's
    assert gitshim._env_effect(env, "push") is None
    other = dict(env, GIT_CONFIG_VALUE_1="!evil")
    assert gitshim._env_effect(other, "push") is not None
    # gate_env (what lanes get) carries no token
    assert "GH_TOKEN" not in gate_env(cfg, "S-1", {}, gate_on=True)


def test_gate_env_merges_listener_vars_and_temp(tmp_path):
    cfg = _cfg(tmp_path)
    env = gate_env(cfg, "S-3", {"DRAGONOS_GATE": "127.0.0.1:1", "DRAGONOS_GATE_KEY": "k"}, gate_on=True,
                   base_path="/usr/bin")
    tmp = str(session_tmp(cfg, "S-3"))
    assert env["PATH"] == str(shim_dir(cfg)) + os.pathsep + "/usr/bin"
    assert env["DRAGONOS_GATE"] == "127.0.0.1:1" and env["DRAGONOS_GATE_KEY"] == "k"
    assert env["TMPDIR"] == env["TEMP"] == env["TMP"] == tmp


def test_host_helper_env_is_exempt_in_a_fresh_shim_process(tmp_path):
    """Fix round 1 (V-12): the decider runs in ``python -I -m dragonos.gate.shim``, a process that never saw
    ``laptop_git_env``; the exemption must come from the env shape alone."""
    import json
    import subprocess
    pat = tmp_path / "pat"
    pat.write_text("tok")
    cfg = _cfg(tmp_path)
    cfg.sessions = SessionsConfig(laptop_pat_file=pat)
    env = laptop_git_env(cfg, "C:\\Program Files\\GitHub CLI\\gh.exe")
    code = ("import json,sys; sys.path.insert(0, sys.argv[2]); from dragonos.gate.gitshim import decide_git_argv; env=json.loads(sys.argv[1]);"
            "print(json.dumps([decide_git_argv(a, '/tmp', env, None) is None for a in "
            "(['status'], ['push', 'origin', 'feat'])]))")
    root = str(Path(gitshim.__file__).parents[2])
    out = subprocess.run([sys.executable, "-I", "-c", code, json.dumps(env), root], capture_output=True, text=True,
                         timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [True, True]   # no env effect (push is measured separately by Task 4)
    # control: another helper in the same position is listed in that fresh process too
    bad = dict(env, GIT_CONFIG_VALUE_1="!evil")
    out = subprocess.run([sys.executable, "-I", "-c", code, json.dumps(bad), root], capture_output=True, text=True,
                         timeout=60)
    assert json.loads(out.stdout)[0] is False


def test_helper_shape_is_exact(tmp_path):
    cfg = _cfg(tmp_path)
    pat = tmp_path / "pat"
    pat.write_text("tok")
    cfg.sessions = SessionsConfig(laptop_pat_file=pat)
    good = laptop_git_env(cfg, "/usr/bin/gh")
    assert gitshim._host_cred_env(good) and gitshim._env_effect(good, "status") is None
    for bad in (dict(good, GIT_CONFIG_VALUE_1='!"/tmp/evil" auth git-credential'),
                dict(good, GIT_CONFIG_VALUE_1='!"/usr/bin/gh" auth git-credential; x'),
                dict(good, GIT_CONFIG_VALUE_1='!"$(x)/gh" auth git-credential'),
                dict(good, GIT_CONFIG_VALUE_1='!"/tmp/`x`/gh" auth git-credential'),
                dict(good, GIT_CONFIG_VALUE_1='!"gh" auth git-credential'),
                dict(good, GIT_CONFIG_VALUE_1='!"bin/gh" auth git-credential'),
                dict(good, GIT_CONFIG_VALUE_0="!x"), dict(good, GIT_CONFIG_COUNT="3"),
                dict(good, GIT_CONFIG_KEY_0="core.sshcommand")):
        assert not gitshim._host_cred_env(bad)
        assert gitshim._env_effect(bad, "status") is not None


def test_strip_git_runner_env_pops_the_host_process(monkeypatch):
    from dragonos.lanes.sessions import strip_git_runner_env, strip_parent_env
    for name in gitshim.ENV_RUNNERS:
        monkeypatch.setenv(name, "x")
    assert set(strip_git_runner_env()) == set(gitshim.ENV_RUNNERS)
    assert not set(gitshim.ENV_RUNNERS) & set(os.environ)
    monkeypatch.setenv("GIT_SSH_COMMAND", "y")
    assert "GIT_SSH_COMMAND" in strip_parent_env() and "GIT_SSH_COMMAND" not in os.environ


def test_parameters_pair_with_the_helper_value_is_still_listed(tmp_path):
    """Fix round 2: the exemption covers the GIT_CONFIG_KEY_0/1 pairs only, never a GIT_CONFIG_PARAMETERS pair."""
    cfg = _cfg(tmp_path)
    pat = tmp_path / "pat"
    pat.write_text("tok")
    cfg.sessions = SessionsConfig(laptop_pat_file=pat)
    good = laptop_git_env(cfg, "/usr/bin/gh")
    assert gitshim._env_effect(good, "status") is None
    sneaky = dict(good, GIT_CONFIG_PARAMETERS="'credential.helper=!evil'")
    assert gitshim._env_effect(sneaky, "status") is not None
    only_params = {"GIT_CONFIG_PARAMETERS": "'credential.helper=" + good["GIT_CONFIG_VALUE_1"] + "'"}
    assert gitshim._env_effect(only_params, "status") is not None
