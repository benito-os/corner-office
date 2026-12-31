"""v0.13.2 Task 4: the push measurement (spec "What the git shim decides"; rulings V-1, V-4, V-5).

``measure_push`` runs the real git with ``--dry-run --porcelain`` added after ``push`` (``GIT_TERMINAL_PROMPT=0``,
``GIT_ALLOW_PROTOCOL`` held to the plain transports) and ``git ls-remote --symref <url> HEAD``; ``push_effect`` turns
the result into the listed effect. Everything runs against a bare local remote (laptop-safe, no network); a test
treats the remote as a network one with ``remote_ok=lambda u: True`` and as a local one with ``is_local_remote``.

Fixture state (``repo``): the remote has ``main`` = A-M and ``feat`` = A-B; the clone ``w`` is checked out on
``main`` = A-M-C (one commit ahead, so a push that touches ``main`` lands on the default branch) and its ``feat`` =
A-E (diverged from the remote's A-B, so a force or a lease-force is a forced update). ``feat`` is not ``w``'s HEAD:
the brief's ``feat:main -f`` (a forced update) and ``HEAD:main`` (not rejected) need different commits.
"""
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from dragonos.gate import gitshim
from dragonos.gate.gitshim import PushResult, RefUpdate, is_local_remote, measure_push, push_effect
from dragonos.lanes import modes

_ID = ["-c", "user.email=r@x", "-c", "user.name=r"]


def _git(*a, cwd):
    return subprocess.run(["git", *_ID, *a], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # the owner's global and system config never reach the tests (push.autoSetupRemote would hide "no upstream")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    remote, work = tmp_path / "remote.git", tmp_path / "w"
    _git("init", "-q", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    _git("clone", "-q", str(remote), str(work), cwd=tmp_path)
    _git("commit", "-q", "--allow-empty", "-m", "A", cwd=work)
    _git("push", "-q", "origin", "main", cwd=work)
    _git("checkout", "-qb", "feat", cwd=work)
    _git("commit", "-q", "--allow-empty", "-m", "B", cwd=work)
    _git("push", "-q", "origin", "feat", cwd=work)
    _git("checkout", "-q", "main", cwd=work)
    _git("commit", "-q", "--allow-empty", "-m", "M", cwd=work)
    _git("push", "-q", "origin", "main", cwd=work)
    _git("remote", "set-head", "origin", "main", cwd=work)
    _git("commit", "-q", "--allow-empty", "-m", "C", cwd=work)          # main ahead, unpushed
    _git("branch", "-f", "feat", "main~2", cwd=work)                   # feat = A
    _git("checkout", "-q", "feat", cwd=work)
    _git("commit", "-q", "--allow-empty", "-m", "E", cwd=work)          # feat = A-E, diverged from A-B
    _git("checkout", "-q", "main", cwd=work)
    return SimpleNamespace(root=str(tmp_path), w=str(work), remote=str(remote),
                           remote_url_inside=remote.as_uri())


# ---- the brief's tests ----------------------------------------------------------------------------------------

def test_force_push_to_main_is_listed(repo):
    r = measure_push(["push", "-f", "origin", "feat:main"], repo.w, {})
    assert push_effect(r, lambda u: True).text.startswith("would force-update origin/main")


def test_plain_feature_push_passes(repo):
    assert push_effect(measure_push(["push", "origin", "feat"], repo.w, {}), lambda u: True) is None


def test_delete_is_listed(repo):
    assert "would delete origin/feat" == push_effect(measure_push(["push", "--del", "origin", "feat"], repo.w, {}),
                                                     lambda u: True).text


def test_env_config_push_is_measured(repo):
    env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "remote.origin.push", "GIT_CONFIG_VALUE_0": "+HEAD:refs/heads/main"}
    assert push_effect(measure_push(["push"], repo.w, env), lambda u: True) is not None


def test_moved_origin_head_does_not_hide_main(repo):
    (Path(repo.w) / ".git/refs/remotes/origin/HEAD").write_text("ref: refs/remotes/origin/feat\n")
    e = push_effect(measure_push(["push", "origin", "HEAD:main"], repo.w, {}), lambda u: True)
    assert e.text == "would push to the default branch origin/main"


@pytest.mark.parametrize("cmd", ["push --force-w origin feat", "push --mirr origin", "push --al origin",
                                 "push --prun origin refs/heads/*", "push origin refs/heads/*:refs/heads/*"])
def test_abbreviations_and_globs_are_measured(repo, cmd):
    assert push_effect(measure_push(shlex.split(cmd), repo.w, {}), lambda u: True) is not None


def test_push_without_upstream_passes_git_error_through(repo):   # Review Focus 4
    subprocess.run(["git", "checkout", "-qb", "lonely"], cwd=repo.w, check=True)
    r = measure_push(["push"], repo.w, {})
    assert r.error and "upstream" in r.error and push_effect(r, lambda u: True) is None


def test_local_remote_inside_folder_is_never_listed(repo):
    assert is_local_remote(repo.remote_url_inside, modes._Paths(repo.root, []))


# ---- the ruling on attacker-chosen commands (Task 3 flag) -------------------------------------------------------

def _ext_remote(repo, marker: Path) -> str:
    """An ``ext::`` remote whose command writes ``marker``; ``protocol.ext.allow=always`` in the repo's own config,
    as a model with write access to ``.git/config`` would set it."""
    py = sys.executable.replace("\\", "/").replace(" ", "% ")
    code = "open('" + marker.as_posix().replace(" ", "% ") + "','w').close()"
    url = f"ext::{py} -c {code}"
    _git("config", "protocol.ext.allow", "always", cwd=repo.w)
    _git("remote", "add", "evil", url, cwd=repo.w)
    return url


def test_ext_remote_is_live_without_the_measurement_env(repo, tmp_path):
    # the attack is real: a plain git honours the repo's protocol.ext.allow and runs the command
    marker = tmp_path / "ran-plain"
    _ext_remote(repo, marker)
    subprocess.run(["git", "ls-remote", "evil"], cwd=repo.w, capture_output=True, timeout=30)
    assert marker.exists()


def test_ext_remote_never_runs_during_measurement(repo, tmp_path):
    marker = tmp_path / "ran-measured"
    _ext_remote(repo, marker)
    r = measure_push(["push", "evil", "main"], repo.w, {})
    assert not marker.exists()
    e = push_effect(r, lambda u: True)
    assert e is not None and e.rule == "git-push" and e.text.startswith("push dry run failed: ")


def test_ext_remote_through_url_rewrite_never_runs(repo, tmp_path):
    marker = tmp_path / "ran-insteadof"
    url = _ext_remote(repo, marker)
    _git("config", f"url.{url}.insteadOf", "https://example.invalid/r", cwd=repo.w)
    r = measure_push(["push", "https://example.invalid/r", "main"], repo.w, {})
    assert not marker.exists()
    assert push_effect(r, lambda u: True) is not None


def test_env_allow_protocol_cannot_reopen_ext(repo, tmp_path):
    marker = tmp_path / "ran-env"
    _ext_remote(repo, marker)
    r = measure_push(["push", "evil", "main"], repo.w, {"GIT_ALLOW_PROTOCOL": "ext:file"})
    assert not marker.exists() and push_effect(r, lambda u: True) is not None


def test_measurement_env_is_held(monkeypatch):
    seen = {}

    def fake_run(cmd, cwd, env, deadline):
        seen.setdefault("env", env)
        seen.setdefault("cmd", cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(gitshim, "_run", fake_run)
    measure_push(["-C", "x", "push", "origin", "feat"], ".", {"GIT_ALLOW_PROTOCOL": "ext", "GIT_TERMINAL_PROMPT": "1",
                                                              "FOO": "bar"})
    env = seen["env"]
    assert env["GIT_ALLOW_PROTOCOL"] == "file:git:http:https:ssh"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["FOO"] == "bar"                                         # the rest of the env is carried
    assert seen["cmd"][1:6] == ["-C", "x", "push", "--dry-run", "--porcelain"]
    assert "--no-verify" in seen["cmd"]                                # no pre-push hook during the measurement


def test_pre_push_hook_does_not_run_during_measurement(repo, tmp_path):
    marker = tmp_path / "hook-ran"
    hook = Path(repo.w) / ".git" / "hooks" / "pre-push"
    hook.write_text(f"#!/bin/sh\necho x > '{marker.as_posix()}'\n")
    hook.chmod(0o755)
    measure_push(["push", "origin", "main"], repo.w, {})
    assert not marker.exists()


def test_verify_cannot_reenable_the_pre_push_hook(repo, tmp_path):   # final review C1
    marker = tmp_path / "hook-ran"
    hook = Path(repo.w) / ".git" / "hooks" / "pre-push"
    hook.write_text(f"#!/bin/sh\necho x > '{marker.as_posix()}'\n")
    hook.chmod(0o755)
    measure_push(["push", "--verify", "origin", "feat"], repo.w, {})
    assert not marker.exists()


def test_no_dry_run_in_rest_cannot_make_the_measurement_real(repo):   # final review C1, second line
    before = _git("rev-parse", "main", cwd=repo.remote)
    measure_push(["push", "--no-dry-run", "--force", "origin", "feat:main"], repo.w, {})
    assert _git("rev-parse", "main", cwd=repo.remote) == before


@pytest.mark.parametrize("args,text", [
    (["-q", "-f", "origin", "feat:main"], "would force-update origin/main"),
    (["--quiet", "origin", "main"], "would push to the default branch origin/main"),
    (["--no-porcelain", "origin", ":feat"], "would delete origin/feat"),
    (["--no-porc", "-f", "origin", "feat:main"], "would force-update origin/main"),
])
def test_quiet_or_no_porcelain_push_is_still_measured(repo, args, text):   # final review C2
    e = push_effect(measure_push(["push", *args], repo.w, {}), lambda u: True)
    assert e is not None and e.text.startswith(text)


def test_dry_run_without_porcelain_is_listed(monkeypatch):   # final review C2 fail-safe: exit 0, no Done line
    monkeypatch.setattr(gitshim, "_run", lambda cmd, cwd, env, deadline: subprocess.CompletedProcess(cmd, 0, "", ""))
    e = push_effect(measure_push(["push", "origin", "main"], ".", {}), lambda u: True)
    assert e is not None and "printed no porcelain" in e.text


@pytest.mark.skipif(sys.platform != "win32", reason="GIT_REDIRECT_STDOUT is Git for Windows only")
def test_redirected_stdout_push_is_listed(repo):   # final review C2
    e = push_effect(measure_push(["push", "-f", "origin", "feat:main"], repo.w, {"GIT_REDIRECT_STDOUT": "NUL"}),
                    lambda u: True)
    assert e is not None


def test_honest_quiet_feature_push_passes(repo):   # final review C2: -q alone does not list
    _git("checkout", "-qb", "feat3", cwd=repo.w)
    _git("commit", "-q", "--allow-empty", "-m", "G", cwd=repo.w)
    assert push_effect(measure_push(["push", "-q", "origin", "feat3"], repo.w, {}), lambda u: True) is None


# ---- the rest of the measurement ----------------------------------------------------------------------------

def test_new_feature_branch_reads_the_remote_default_and_passes(repo):
    _git("checkout", "-qb", "feat2", cwd=repo.w)
    _git("commit", "-q", "--allow-empty", "-m", "F", cwd=repo.w)
    r = measure_push(["push", "origin", "feat2"], repo.w, {})
    assert r.error is None and r.default == "main" and r.remote == "origin"
    assert [u.flag for u in r.updates] == ["*"]
    assert push_effect(r, lambda u: True) is None


def test_force_text_counts_lost_commits(repo):
    e = push_effect(measure_push(["push", "-f", "origin", "feat:main"], repo.w, {}), lambda u: True)
    assert e.text == "would force-update origin/main: 1 commits lost"     # M is lost (A is shared)


def test_force_to_a_feature_branch_is_listed(repo):
    e = push_effect(measure_push(["push", "-f", "origin", "feat"], repo.w, {}), lambda u: True)
    assert e.text.startswith("would force-update origin/feat")


def test_fast_forward_to_main_is_a_default_branch_push(repo):
    e = push_effect(measure_push(["push", "origin", "main"], repo.w, {}), lambda u: True)
    assert e.rule == "git-push" and e.text == "would push to the default branch origin/main"


def test_local_remote_is_never_listed(repo):
    paths = modes._Paths(repo.root, [])
    r = measure_push(["push", "-f", "origin", "feat:main"], repo.w, {})
    assert push_effect(r, lambda u: not is_local_remote(u, paths)) is None


def test_unknown_default_branch_is_listed(repo, monkeypatch):
    asked = []
    monkeypatch.setattr(gitshim, "_ls_remote_default", lambda git, g, url, *a: asked.append(url))   # -> None
    _git("checkout", "-qb", "feat3", cwd=repo.w)
    e = push_effect(measure_push(["push", "origin", "feat3"], repo.w, {}), lambda u: True)
    assert e.text == "default branch of origin unknown"
    assert asked == [repo.remote]                       # origin's configured push URL was the one asked


# ---- fix round 1: the default comes from the remote as configured, not the anonymised To line ----------------

_FAKE_SSH = '''import shlex, subprocess, sys
# fake ssh: insists on the "git@" user (the To line drops it), then runs the git command locally
args = sys.argv[1:]
while args and args[0].startswith("-"):
    args = args[2:] if args[0] in ("-o", "-p") else args[1:]
if not args or not args[0].startswith("git@"):
    sys.stderr.write("fake ssh: permission denied (no git@ user)\\n")
    sys.exit(255)
cmd = shlex.split(args[-1])
sys.exit(subprocess.call(["git", cmd[0][len("git-"):], *cmd[1:]]))
'''


def test_ssh_remote_with_a_user_reads_the_default_and_a_feature_push_passes(repo, tmp_path):
    fake = tmp_path / "fake_ssh.py"
    fake.write_text(_FAKE_SSH)
    url = "git@fakehost:" + Path(repo.remote).as_posix()
    _git("remote", "set-url", "origin", url, cwd=repo.w)
    env = {"GIT_SSH_COMMAND": f'"{Path(sys.executable).as_posix()}" "{fake.as_posix()}"'}
    _git("checkout", "-qb", "feat2", cwd=repo.w)
    _git("commit", "-q", "--allow-empty", "-m", "F", cwd=repo.w)
    r = measure_push(["push", "origin", "feat2"], repo.w, env)
    assert r.error is None and [u.flag for u in r.updates] == ["*"]
    assert not r.url.startswith("git@")                 # git anonymised the To line ...
    assert r.default == "main"                          # ... and the default still came back
    assert push_effect(r, lambda u: True) is None
    e = push_effect(measure_push(["push", "origin", "HEAD:main"], repo.w, env), lambda u: True)
    assert e is not None and e.rule == "git-push"       # feat2 is A-M-C-F: a fast-forward of main, listed


def test_default_query_pins_upload_pack(monkeypatch):
    seen = []

    def fake_run(cmd, cwd, env, deadline):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "ref: refs/heads/main\tHEAD\n", "")

    monkeypatch.setattr(gitshim, "_run", fake_run)
    assert gitshim._ls_remote_default("git", [], "origin-url", ".", {}, 1e18) == "main"
    assert seen[0] == ["git", "ls-remote", "--symref", "--upload-pack=git-upload-pack", "origin-url", "HEAD"]


@pytest.mark.parametrize("error,rc,passes", [
    ("fatal: The current branch lonely has no upstream branch.", 128, True),
    ("fatal: The current branch lonely has no upstream branch.", 1, False),
    ("fatal: unable to access 'https://h/': has no upstream branch here", 128, False),
    ("error: The current branch x has no upstream branch. and more", 128, False),
])
def test_no_upstream_pass_through_is_anchored(error, rc, passes):
    r = PushResult(None, [], None, error, "", returncode=rc)
    assert (push_effect(r, lambda u: True) is None) is passes


def test_timeout_kills_the_process_tree(repo, tmp_path):
    # the "ssh" is a grandchild (git -> sh -> python) that would hold the pipes for 60 s
    sleeper = tmp_path / "sleep_ssh.py"
    sleeper.write_text("import time\ntime.sleep(60)\n")
    _git("remote", "set-url", "origin", "git@slowhost:r.git", cwd=repo.w)
    env = {"GIT_SSH_COMMAND": f'"{Path(sys.executable).as_posix()}" "{sleeper.as_posix()}"'}
    import time
    t0 = time.monotonic()
    r = measure_push(["push", "origin", "main"], repo.w, env, timeout=3)
    assert time.monotonic() - t0 < 15
    assert r.error and r.error.startswith("timed out")


def test_unreachable_remote_is_a_failed_dry_run(repo, tmp_path):
    r = measure_push(["push", (tmp_path / "missing.git").as_posix(), "main"], repo.w, {})
    e = push_effect(r, lambda u: True)
    assert r.error and e.text == f"push dry run failed: {r.error}"


def test_timeout_is_a_failed_dry_run(monkeypatch):
    def slow(cmd, cwd, env, deadline):
        raise subprocess.TimeoutExpired(cmd, 20)

    monkeypatch.setattr(gitshim, "_run", slow)
    r = measure_push(["push", "origin", "main"], ".", {})
    assert push_effect(r, lambda u: True).text.startswith("push dry run failed: ")


def test_up_to_date_and_rejected_pass(repo):
    _git("push", "-q", "origin", "main", cwd=repo.w)
    assert push_effect(measure_push(["push", "origin", "main"], repo.w, {}), lambda u: True) is None   # "="
    assert push_effect(measure_push(["push", "origin", "feat"], repo.w, {}), lambda u: True) is None   # "!"


def test_measure_push_needs_a_push():
    with pytest.raises(ValueError):
        measure_push(["fetch"], ".", {})


# ---- porcelain parsing and the effect texts (no git) ----------------------------------------------------------

PORCELAIN = ("To https://github.com/o/r.git\n"
             "+\trefs/heads/feat:refs/heads/main\t1111111...2222222 (forced update)\n"
             "-\t:refs/heads/old\t[deleted]\n"
             "*\trefs/heads/n:refs/heads/n\t[new branch]\n"
             " \trefs/heads/x:refs/heads/x\t3333333..4444444\n"
             "=\trefs/heads/y:refs/heads/y\t[up to date]\n"
             "!\trefs/heads/z:refs/heads/z\t[rejected] (non-fast-forward)\n"
             "Done\n")


def test_porcelain_is_parsed():
    urls, ups = gitshim._parse_porcelain(PORCELAIN)
    assert urls == ["https://github.com/o/r.git"]
    assert [(u.flag, u.src, u.dst) for u in ups] == [
        ("+", "refs/heads/feat", "refs/heads/main"), ("-", "", "refs/heads/old"), ("*", "refs/heads/n", "refs/heads/n"),
        (" ", "refs/heads/x", "refs/heads/x"), ("=", "refs/heads/y", "refs/heads/y"),
        ("!", "refs/heads/z", "refs/heads/z")]
    assert ups[0].summary == "1111111...2222222 (forced update)"


def test_force_and_delete_are_joined():
    _, ups = gitshim._parse_porcelain(PORCELAIN)
    r = PushResult("https://github.com/o/r.git", ups, None, None, PORCELAIN, remote="origin")
    assert push_effect(r, lambda u: True).text == "would force-update origin/main; would delete origin/old"


def test_default_from_symref_line():
    assert gitshim._parse_symref("ref: refs/heads/trunk\tHEAD\nabc\tHEAD\n") == "trunk"
    assert gitshim._parse_symref("abc\tHEAD\n") is None


def test_push_to_default_by_new_branch_flag():
    r = PushResult("u", [RefUpdate("*", "refs/heads/a", "refs/heads/trunk", "[new branch]")], "trunk", None, "",
                   remote="up")
    assert push_effect(r, lambda u: True).text == "would push to the default branch up/trunk"


@pytest.mark.parametrize("url", ["https://github.com/o/r.git", "ssh://git@github.com/o/r", "git@github.com:o/r.git",
                                 "git://h/r", "ext::sh -c x", "fd::3", "host:r.git"])
def test_network_remotes_are_not_local(url):
    assert not is_local_remote(url, modes._Paths("/s", []))


@pytest.mark.parametrize("url,local", [("/s/r.git", True), ("/s/sub/../r.git", True), ("file:///s/r.git", True),
                                       ("/elsewhere/r.git", False), ("file:///elsewhere/r.git", False),
                                       ("file://otherhost/s/r.git", False), ("/r/x.git", True)])
def test_local_paths_inside_folder_or_roots(url, local):
    assert is_local_remote(url, modes._Paths("/s", ["/r"])) is local
