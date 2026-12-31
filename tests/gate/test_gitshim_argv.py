"""v0.13.2 Task 3: the pure git argv and env decider (spec "What the git shim decides"; rulings V-11, V-12).

``decide_git_argv`` takes argv without the leading ``git``, the cwd, the env and the session ``_Paths`` (``None``
skips the path checks: the ungated hook's use) and returns the listed effect or None. ``push`` passes here unless
argv or env carries a listed config, a command runner or a path effect: Task 4 measures it.
"""
import shlex

import pytest

from dragonos.gate import gitshim
from dragonos.gate.gitshim import ENV_RUNNERS, HOST_CRED_HELPER_VALUES, decide_git_argv, split_globals
from dragonos.lanes import modes
from tests.lanes import test_hook_table as hook_table

P = modes._Paths("/s", [])

# ---- the brief's rows -----------------------------------------------------------------------------------------

ENV_LISTED = [
    {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "remote.origin.push", "GIT_CONFIG_VALUE_0": "+HEAD:refs/heads/main"},
    {"GIT_CONFIG_PARAMETERS": "'remote.origin.push'='+HEAD:refs/heads/main'"},
    {"GIT_SSH_COMMAND": "sh -c 'rm -rf ~'"},
    {"GIT_EXEC_PATH": "/s/x"},
]


@pytest.mark.parametrize("env", ENV_LISTED)
def test_env_config_is_listed(env):
    assert decide_git_argv(["fetch"], "/s", env, P) is not None


def test_work_tree_outside_is_path_effect():
    e = decide_git_argv(["clean", "-fdx"], "/s", {"GIT_WORK_TREE": "/home/owner", "GIT_DIR": ".git"}, P)
    assert e.rule == "git-path"


ARGV_LISTED = ["difftool -y --extcmd=sh HEAD~1", "difftool -x sh HEAD~1", "clone -u sh x y",
               "clone --upload-pack=sh x y", "ls-remote --upload-pack=sh x", "fetch -u sh x",
               "-c protocol.ext.allow=always push ext::sh feat", "push fd::3 feat", "config alias.p 'push -f'",
               "config remote.origin.push +HEAD:refs/heads/main", "remote add x ../x", "remote set-url origin x",
               "remote set-head origin feat", "symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/feat",
               "send-pack origin main", "-C /elsewhere status", "--git-dir=/elsewhere/.git status",
               "-c core.sshCommand=sh fetch"]


@pytest.mark.parametrize("cmd", ARGV_LISTED)
def test_argv_listed(cmd):
    assert decide_git_argv(shlex.split(cmd), "/s", {}, P) is not None


ARGV_PASS = ["status", "push origin feat", "commit -m x", "log --oneline", "fetch origin", "config user.name x",
             "difftool --tool=vimdiff HEAD~1", "-C /s/sub status", "remote -v"]


@pytest.mark.parametrize("cmd", ARGV_PASS)
def test_argv_pass(cmd):
    assert decide_git_argv(shlex.split(cmd), "/s", {}, P) is None


def test_host_injected_cred_helper_is_not_listed(monkeypatch):
    monkeypatch.setattr(gitshim, "HOST_CRED_HELPER_VALUES", frozenset({"", "!gh auth git-credential"}))
    env = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
           "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": "!gh auth git-credential"}
    assert decide_git_argv(["push", "origin", "feat"], "/s", env, P) is None


# ---- the 0.13.1 hook table's git rows (one plain git command; push rows are Task 4's) ---------------------------

_OPERATORS = {"&&", "||", "|", ";", "&", "(", ")", "{", "}"}


def _git_rows(prefix):
    rows = []
    for name in sorted(vars(hook_table)):
        if not name.startswith(prefix):
            continue
        for cmd in getattr(hook_table, name):
            if not isinstance(cmd, str) or not cmd.startswith("git "):
                continue
            try:
                words = shlex.split(cmd)
            except ValueError:
                continue
            if _OPERATORS & set(words) or any(w.startswith((">", "<", "2>")) for w in words):
                continue
            _, sub, _ = split_globals(words[1:])
            if sub != "push" and words[1:] not in rows:
                rows.append(words[1:])
    return rows


HOOK_PASS_GIT = _git_rows("MUST_PASS")
HOOK_CARD_GIT = _git_rows("MUST_CARD_BOTH") + _git_rows("MUST_CARD_BASH")


def test_hook_table_has_git_rows():
    assert len(HOOK_PASS_GIT) >= 12 and len(HOOK_CARD_GIT) >= 30


@pytest.mark.parametrize("argv", HOOK_PASS_GIT, ids=shlex.join)
def test_hook_table_pass_rows_pass(argv):
    assert decide_git_argv(argv, "/s", {}, P) is None


@pytest.mark.parametrize("argv", HOOK_CARD_GIT, ids=shlex.join)
def test_hook_table_card_rows_are_listed(argv):
    assert decide_git_argv(argv, "/s", {}, P) is not None


# ---- split_globals: git's own grammar before the subcommand ---------------------------------------------------

@pytest.mark.parametrize("argv,expect", [
    ([], ([], None, [])),
    (["status", "-s"], ([], "status", ["-s"])),
    (["-C", "x", "-c", "a=b", "status", "-s"], (["-C", "x", "-c", "a=b"], "status", ["-s"])),
    (["--git-dir=x", "--no-pager", "log"], (["--git-dir=x", "--no-pager"], "log", [])),
    (["--git-dir", "x", "log"], (["--git-dir", "x"], "log", [])),
    (["-c", "push"], (["-c", "push"], None, [])),             # "push" is -c's value, not the subcommand
    (["-c"], (["-c"], None, [])),                             # git dies: -c expects a value
    (["", "status"], ([], "", ["status"])),                   # git: '' is not a git command
    (["--help", "push"], ([], "--help", ["push"])),           # git stops at --help/-h/--version/-v
    (["-v"], ([], "-v", [])),
    (["--bogus", "status"], (["--bogus"], "status", [])),     # unknown options stay globals (decider lists them)
])
def test_split_globals(argv, expect):
    assert split_globals(argv) == expect


def test_env_runner_names_are_the_plan_values():
    assert ENV_RUNNERS == ("GIT_SSH_COMMAND", "GIT_SSH", "GIT_PROXY_COMMAND", "GIT_EXTERNAL_DIFF", "GIT_ASKPASS",
                           "GIT_EXEC_PATH")
    assert HOST_CRED_HELPER_VALUES == frozenset()             # Task 7 fills it


# ---- regressions: parse shapes as git's parser reads them, failing safe -----------------------------------------

MORE_LISTED = [
    # global options: sequential -C, separate values, case of keys, --config-env, unknown options
    "-C /s -C ../elsewhere status", "-C sub -C /elsewhere status", "--git-dir /elsewhere/.git log",
    "--work-tree=/elsewhere status", "--work-tree /elsewhere status", "-c Alias.X=y status",
    "--config-env=core.sshCommand=E fetch", "--config-env core.sshCommand=E fetch", "-- status",
    "--bogus status", "--exec-path=/s/x status", "-c protocol.allow=always fetch", "-c init.templateDir=/t clone x y",
    "-c core.worktree=/elsewhere status", "-c hook.x.command=sh commit -m x", "-c remote.origin.uploadpack=sh fetch",
    "-c submodule.x.update=!sh submodule update", "-c core.alternateRefsCommand=sh fetch",
    # parse-options: clusters, glued values, unique prefixes of long options
    "clone -qu sh x y", "clone -ush x y", "clone --upload-p=sh x y", "clone --upl sh x y",
    "clone -c core.sshCommand=sh x y", "clone -qccore.sshCommand=sh x y", "clone --config=core.hooksPath=/t x y",
    "clone --config core.hooksPath=/t x y", "clone --template=/t x y", "init --template=/t",
    "ls-remote -u sh x", "pull --upload-pack=sh", "difftool -yx sh", "difftool --ext=sh", "mergetool -x sh",
    "difftool -t vimdiff -- -x sh", "rebase -ix make main", "rebase --exe make main", "rebase -x make main",
    "archive --remote=x --exec=sh HEAD", "push --receive-pack=sh /s/r feat", "push --exec=sh /s/r feat",
    "push --repo=ext::sh feat", "fetch EXT::sh x", "clone fd::3 y",
    # git config: abbreviations, new verbs, edit, value flags, section ops
    "config --unse alias.x", "config --unset-a alias.x", "config --ty bool alias.x y", "config set alias.p x",
    "config unset alias.p", "config -e", "config --ed", "config edit", "config --file /s/c alias.p x",
    "config --rename-section remote.origin remote.x", "config remove-section url.x", "config --add alias.p x",
    "config --global --replace-all credential.helper store",
    # Task 10 ruling: a section op on any section that can hold a listed key, old or new name, either form
    "config --rename-section core x", "config --remove-section diff.foo", "config remove-section alias",
    "config rename-section x credential", "config --rename-sec branch.main branch.x", "config remove-section Core",
    # remote, symbolic-ref, send-pack
    "remote -v add x y", "remote rename origin x",
    "symbolic-ref -m msg refs/remotes/origin/HEAD refs/remotes/origin/feat",
    "symbolic-ref -d refs/remotes/origin/HEAD", "http-push x main", "filter-branch HEAD",
    "submodule --quiet foreach make", "bisect run make", "for-each-repo --config=x gc",
    # not a git built-in (an alias or a git-<name> program): case counts, as git's own lookup
    "p origin main", "P origin main", "Status", "'' status",
]


@pytest.mark.parametrize("cmd", MORE_LISTED)
def test_more_listed(cmd):
    assert decide_git_argv(shlex.split(cmd), "/s", {}, P) is not None


MORE_PASS = [
    "--no-pager log", "-p log", "-c color.ui=auto log", "-c user.name=x commit -m y", "--bare log", "-C '' status",
    "rebase -Sxkey main", "clone -o upstream x y", "clone -bfeature x y", "clone --depth 1 x y",
    "fetch --update-head-ok origin", "--help push", "-h", "version", "--version", "config --get alias.x",
    "config --list", "config -l", "config get alias.x", "config alias.x", "difftool -t vimdiff",
    "difftool --tool-help", "mergetool --tool=meld", "remote remove x", "remote update",
    "symbolic-ref HEAD refs/heads/x", "symbolic-ref refs/remotes/origin/HEAD", "log -- x",
    "push -f origin main", "push origin HEAD:main", "push --delete origin feat", "submodule update --init",
    "bisect start", "-C sub status", "--git-dir=.git status", "--work-tree=. status", "worktree list",
    "config --rename-section color.a color.b", "config remove-section user",
]


@pytest.mark.parametrize("cmd", MORE_PASS)
def test_more_pass(cmd):
    assert decide_git_argv(shlex.split(cmd), "/s", {}, P) is None


@pytest.mark.parametrize("cmd", [
    "push --no-dry-run origin feat:main", "push --no-dry-r origin feat:main", "push --no-dr origin feat:main",
    "push -f origin main:feat --no-dry-run", "push origin feat -- --no-dry-run",
    "push --no-dry-run=x origin feat",
])
def test_push_no_dry_run_is_listed(cmd):   # final review C1: the measurement cannot be switched off
    e = decide_git_argv(shlex.split(cmd), "/s", {}, P)
    assert e is not None and e.rule == "git-push" and "--no-dry-run" in e.text


@pytest.mark.parametrize("cmd,rule", [
    ("-c core.sshCommand=sh fetch", "git-config"), ("config alias.p x", "git-config"),
    ("difftool -x sh HEAD~1", "git-runner"), ("clone -u sh x y", "git-runner"), ("push fd::3 feat", "git-runner"),
    ("remote add x y", "git-remote"), ("symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/feat", "git-remote"),
    ("send-pack origin main", "git-push"), ("-C /elsewhere status", "git-path"), ("p origin main", "git-runner"),
])
def test_rules(cmd, rule):
    assert decide_git_argv(shlex.split(cmd), "/s", {}, P).rule == rule


# ---- env ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("env", [
    {"git_ssh_command": "sh"},                                                     # Windows env is case-blind
    {"GIT_ASKPASS": ""},                                                           # set at all is M's (V-11)
    {"GIT_CONFIG_COUNT": "x"},                                                     # git dies "bogus count": fail safe
    {"GIT_CONFIG_COUNT": " +1", "GIT_CONFIG_KEY_0": "Alias.P", "GIT_CONFIG_VALUE_0": "!sh"},
    {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": ""},  # empty exempt set
    {"GIT_CONFIG_PARAMETERS": "'abc"},                                             # unparseable: fail safe
    {"GIT_CONFIG_PARAMETERS": "'user.name'='x' 'core.sshCommand'='sh'"},
    {"GIT_CONFIG_PARAMETERS": "'alias.p=!sh'"},                                     # the old one-word form
    {"GIT_CONFIG_GLOBAL": "/s/evil.cfg"}, {"GIT_CONFIG_SYSTEM": "/s/evil.cfg"},
    {"GIT_ALLOW_PROTOCOL": "file:ext"}, {"GIT_TEMPLATE_DIR": "/s/t"},
])
def test_more_env_listed(env):
    assert decide_git_argv(["fetch"], "/s", env, P) is not None


@pytest.mark.parametrize("env", [
    {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "x"},
    {"GIT_CONFIG_COUNT": "0", "GIT_CONFIG_KEY_0": "alias.p", "GIT_CONFIG_VALUE_0": "!sh"},   # beyond the count
    {"GIT_CONFIG_COUNT": ""}, {"GIT_CONFIG_PARAMETERS": "'user.name'='x'"},
    {"GIT_CONFIG_GLOBAL": "/dev/null"}, {"GIT_ALLOW_PROTOCOL": "https:ssh"},
    {"GIT_DIR": "/s/.git"}, {"GIT_DIR": ".git", "GIT_WORK_TREE": "sub"}, {"GIT_TERMINAL_PROMPT": "0"},
])
def test_more_env_pass(env):
    assert decide_git_argv(["fetch"], "/s", env, P) is None


def test_env_paths_follow_dash_c():
    assert decide_git_argv(["-C", "sub", "status"], "/s", {"GIT_DIR": "../../x/.git"}, P).rule == "git-path"
    assert decide_git_argv(["-C", "sub", "status"], "/s", {"GIT_DIR": "../.git"}, P) is None


def test_common_dir_outside_is_path_effect():
    assert decide_git_argv(["status"], "/s", {"GIT_COMMON_DIR": "/elsewhere/.git"}, P).rule == "git-path"


def test_cred_helper_exemption_is_only_for_credential_helper(monkeypatch):
    monkeypatch.setattr(gitshim, "HOST_CRED_HELPER_VALUES", frozenset({"", "x"}))
    env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.sshCommand", "GIT_CONFIG_VALUE_0": "x"}
    assert decide_git_argv(["fetch"], "/s", env, P) is not None
    env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "store"}
    assert decide_git_argv(["fetch"], "/s", env, P) is not None


def test_paths_none_skips_path_checks_only():
    assert decide_git_argv(["-C", "/elsewhere", "status"], "/s", {}, None) is None
    assert decide_git_argv(["clean", "-fdx"], "/s", {"GIT_WORK_TREE": "/home/owner"}, None) is None
    assert decide_git_argv(["fetch"], "/s", {"GIT_SSH_COMMAND": "sh"}, None).rule == "git-runner"
    assert decide_git_argv(["-c", "alias.x=y", "x"], "/s", {}, None).rule == "git-config"


def test_windows_paths():
    pw = modes._Paths("C:/s", [])
    assert decide_git_argv(["-C", "D:/x", "status"], "C:/s", {}, pw).rule == "git-path"
    assert decide_git_argv(["-C", "C:\\s\\sub", "status"], "C:/s", {}, pw) is None


def test_effect_texts_name_the_effect():
    assert decide_git_argv(["-c", "core.sshCommand=sh", "fetch"], "/s", {}, P).text == "git -c core.sshCommand"
    assert decide_git_argv(["config", "alias.p", "x"], "/s", {}, P).text == "git config alias.p"
    assert decide_git_argv(["remote", "add", "x", "y"], "/s", {}, P).text == "git remote add"
    assert decide_git_argv(["fetch"], "/s", {"GIT_SSH_COMMAND": "sh"}, P).text == \
        "GIT_SSH_COMMAND=sh runs a command inside git fetch"
    assert decide_git_argv(["-C", "/elsewhere", "status"], "/s", {}, P).text == \
        "git -C /elsewhere: /elsewhere is outside the session folder"
