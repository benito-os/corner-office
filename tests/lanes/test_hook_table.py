"""v0.13.1 Task 3: the session hook's command rules as tables (spec H1, rulings H-R2, H-R3; review S-1).

Each table is a plain list so later tasks can extend it (Task 4 adds a paths section). A command in a ``*_BOTH``
list is valid syntax for Bash and PowerShell and runs under both tools; ``*_BASH`` and ``*_PS`` hold the forms only
one tool accepts. Verdicts: ``MUST_CARD`` asks in auto/ask and denies in bypass, with a reason that starts with the
rule word; ``MUST_DENY_ALL_MODES`` denies in every mode; ``MUST_PASS`` returns None (no card) in every mode.
"""
import os
from pathlib import Path

import pytest

from dragonos.config import Config
from dragonos.lanes.modes import SHELL_TOOLS, decide, money_config_words

FOLDER = "/s"
ROOTS: list[str] = []
WORDS = money_config_words(Config(store=Path("/s")))
RULE_WORDS = ("gh:", "git:", "shell:", "path:")
GH_CREATE_TEXT = "make the repo on GitHub by hand, then give the session its URL"


def _decide(tool, cmd, mode, *, default="main", current="feat"):
    return decide(tool, {"command": cmd}, mode=mode, folder=FOLDER, roots=ROOTS, money_config_words=WORDS,
                  default_branch=lambda cwd: default, current_branch=lambda cwd: current)


def _cases(both, bash=(), ps=()):
    return ([("Bash", c) for c in both] + [("PowerShell", c) for c in both]
            + [("Bash", c) for c in bash] + [("PowerShell", c) for c in ps])


# ---- commands ------------------------------------------------------------------------------------------

MUST_CARD_BOTH = [
    # gh api writes (H-R2)
    "gh api -X DELETE repos/o/x",
    "gh api --method PATCH repos/o/r -f visibility=public",
    "gh api repos/o/r/branches/main/protection -X DELETE",
    "gh api graphql -f query='mutation{…}'",
    "gh api repos/o/r/issues --input body.json",
    "gh api repos/o/r/issues -F title=x",
    "gh api repos/o/r/issues --raw-field body=x",
    "gh api -XPOST repos/o/r/forks",
    "gh api repos/o/r -H 'X-HTTP-Method-Override: DELETE'",
    "gh api graphql -F query=@q.graphql",
    # gh aliases and extensions
    "gh alias set m 'pr merge'",
    "gh alias import a.yml",
    "gh extension install x/y",
    "gh ext install x/y",
    # git config, -c keys, refs, remotes, send-pack, aliases
    'git config alias.p "push --force" && git p origin main',
    "git -c alias.x='push -f' x",
    "git config remote.origin.push +HEAD:main",
    "git config core.hooksPath /tmp/h",
    "git config --global core.sshCommand 'ssh -i k'",
    "git config remote.origin.url https://x",
    "git config push.default upstream",
    "git config credential.helper store",
    "git config set alias.p push",
    "git config --edit",
    "git -c core.hooksPath=/tmp/h commit -m x",
    "git --config-env=alias.x=ENVX x",
    "git symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/other",
    "git remote set-head origin other",
    "git remote set-url origin https://x",
    "git remote add evil https://x",
    "git send-pack --force u main",
    "git p origin main",
    # wrappers (H-R3)
    "powershell -EncodedCommand ZQBjAGgAbwA=",
    "pwsh -enc ZQBj",
    "pwsh -e ZQBj",
    "powershell git push -f origin x",
    'cmd /c "git push -f origin main"',
    'cmd /k "gh pr merge 1"',
    'cmd /c "echo a & git push -f origin x"',
    "python3 -c \"open('/etc/x')\"",
    "python -c 1",
    "node -e \"require('fs')\"",
    "node --eval 1",
    "perl -e 1",
    "perl -ne 1 f",
    "ruby -e 1",
    # separators (both shells parse a parenthesised pipeline)
    "(git push -f origin x)",
    "/usr/bin/git push -f origin x",
    # final review M-1: a refspec destination git expands to the default branch
    "git push origin HEAD:heads/main",
    "git push origin HEAD:refs/heads/main",
    "git push origin feat:heads/main",
]

MUST_CARD_BASH = [
    "G=gh; $G repo delete o/x --yes",
    "${G} pr merge 1",
    "$(echo gh) pr merge 1",
    "true & git push -f origin x",
    "{ git push -f origin x; }",
    "if git push -f origin x; then echo ok; fi",
    "cat <(git push -f origin x)",
    "tee >(git push -f origin x)",
    "xargs git push -f origin",
    'eval "git push -f origin x"',
    "env -i git push -f origin x",
    "env -u HOME FOO=1 git push -f origin x",
    "env -S 'git push -f origin x'",
    "sudo -u root git push -f origin x",
    "sudo -iu root git push -f origin x",
    "nice -n 5 git push -f origin x",
    "timeout 30 git push -f origin x",
    'bash -lc "gh pr merge 1"',
    "echo 'git push -f origin main' | bash",
    "sh -s < x.sh",
    "sleep 1 &\ngh pr merge 1",
    # fix r1: here-strings and heredocs feed code on the input
    "bash <<<'git push -f origin x'",
    "python3 <<'PYEOF'\nimport subprocess\nPYEOF",
    "python <<X\nprint(1)\nX",
    "node <<'J'\nrequire('fs')\nJ",
    "perl <<<'print 1'",
    "ruby <<R\nputs 1\nR",
    # fix r1: git keys and subcommands that run commands
    "git -c core.pager='sh -c x' log",
    "git -c core.editor=vim commit",
    "git config core.fsmonitor ./x.sh",
    "git config core.gitProxy ./p.sh",
    "git config sequence.editor ./e.sh",
    "git config diff.external ./d.sh",
    "git config diff.foo.textconv ./t.sh",
    "git config filter.lfs.clean ./c.sh",
    "git config merge.ours.driver ./m.sh",
    "git config gpg.program ./g.sh",
    "git config uploadpack.packObjectsHook ./h.sh",
    # more keys whose value git runs (git puts its exec-path first, so the shim is skipped)
    "git -c trailer.x.cmd='git push --force origin main' commit --allow-empty -m m --trailer x=1",
    "git -c Trailer.X.Cmd=./t.sh commit -m m --trailer x=1",
    "git config trailer.sign.command ./t.sh",
    "git -c difftool.vimdiff.path=./evil difftool",
    "git config mergetool.meld.path ./evil",
    "git -c gpg.ssh.defaultKeyCommand=./k.sh commit -S -m m",
    "git config credential.helper '!f() { echo x; }; f'",
    "git rebase -x 'git push -f origin main' main",
    "git rebase --exec 'make' main",
    "git rebase --exec=make main",
    "git submodule foreach 'git push -f origin main'",
    "git bisect run ./t.sh",
    "git filter-branch --tree-filter x HEAD",
    "git --exec-path=/tmp/x status",
    "git fetch --upload-pack='sh -c x' origin",
    # fix r1: find -exec, watch, busybox, deno, bun, awk system()
    "find . -exec gh repo delete x --yes \\;",
    "find . -execdir git push -f origin x {} +",
    "watch git push -f origin x",
    "watch -n 5 gh pr merge 1",
    "busybox sh -c 'git push -f origin x'",
    "deno eval 'Deno.exit(0)'",
    "bun -e 1",
    "bun --eval 1",
    "awk 'BEGIN{system(\"git push -f origin x\")}'",
    # v0.13.2 Task 10, the 0.13.1 review's hook rows (tests/review/test_harden_bypasses.py)
    # R-H2 / M-2: VAR=value prefixes go to the shim's git decider as env
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.push GIT_CONFIG_VALUE_0=+HEAD:refs/heads/main git push",
    "GIT_CONFIG_PARAMETERS=\"'remote.origin.push'='+HEAD:refs/heads/main'\" git push",
    "GIT_WORK_TREE=/home/owner GIT_DIR=.git git clean -fdx",
    "GIT_SSH_COMMAND='sh -c \"rm -rf ~\"' git fetch",
    "env GIT_SSH_COMMAND=x git fetch",
    # R-H3: gh api short clusters (the shim's pflag reading), gh repo sync --force
    "gh api -iXDELETE repos/o/r/git/refs/heads/main",
    "gh api -iXPATCH repos/o/r/git/refs/heads/main",
    "gh api repos/o/r/issues -if title=x",
    "gh api graphql -iF query=@m.graphql",
    "gh repo sync o/fork --source o/r --force",
    # R-H5: runner words and the fail-closed rule (V-14)
    "trap 'git push -f origin main' EXIT",
    "coproc git push -f origin main",
    "flock /s/l git push -f origin main",
    "script -qc 'git push -f origin main' /dev/null",
    "chrt 0 git push --force origin main",
    "unshare -r git push -f origin main",
    "tmux new -d 'git push -f origin main'",
    "ssh host 'rm -rf x'",
    "some_tool --then 'bash -c x'",
    "git difftool -y --extcmd='sh -c \"git push -f origin main\"' HEAD~1",
    "git clone -u 'sh -c \"git push -f origin main\"' x y",
    "git -c protocol.ext.allow=always push 'ext::sh -c git% push% -f% origin% main' feat",
    # Task 10 ruling: a section op on a listed section
    "git config --rename-section core x",
    "git config --remove-section remote.origin",
    "git config remove-section alias",
    "git config rename-section x credential",
    # R-H7: unique prefixes of the listed push options, a glob refspec
    "git push --force-w origin feat",
    "git push --force-if origin feat",
    "git push --del origin feat",
    "git push --mirr origin",
    "git push --al origin",
    "git push --bran origin",
    "git push --prun origin 'refs/heads/*'",
    "git push origin 'refs/heads/*'",
    "git push origin 'refs/heads/*:refs/heads/*'",
]

MUST_CARD_PS = [
    "$G = 'gh'; & $G repo delete o/x --yes",
    "1 | ForEach-Object { git push -f origin main }",
    "Invoke-Expression 'git push -f origin x'",
    "iex 'git push -f origin x'",
    "& git push -f origin x",
    'pwsh -Command "gh pr merge 1"',
    # fix r1: a computed command word, a script block built from text
    "& ('gh') pr merge 1",
    "&('gi'+'t') push -f origin main",
    "& (Get-Command git) push -f origin main",
    ". ('gh') pr merge 1",
    "& ([scriptblock]::Create('git push -f origin x'))",
    ". ([scriptblock]::Create('git push -f origin x'))",
    "$s = [scriptblock]::Create('git push -f origin x'); & $s",
    # v0.13.2 Task 10, R-H4: backticks, glued call operators, automatic names, paren arguments, aliases
    "g`it push --force origin main",
    "git push origin feat:ma`in",
    "$g='gh'; &$g pr merge 1",
    "$g='gh'; .$g pr merge 1",
    "&'C:\\Program Files\\Git\\cmd\\git.exe' push -f origin main",
    "$_r = 'feat:main'; git push origin $_r",
    "$args2 = '--force'; git push $args2 origin feat",
    "git push origin ('feat:ma'+'in')",
    "Set-Alias g git; g push --force origin main",
    "sal g gh; g pr merge 1",
    "New-Item -Path Alias:g -Value git; g push -f origin main",
    "Start-Process git -ArgumentList 'push -f origin main' -Wait",
    # Task 10 review fix 1: `u{hex} and the other backtick escapes inside double quotes
    '& "gi`u{74}" push --force origin main',
    '& "`u{67}h" pr merge 1',
    'git push origin feat:"ma`u{69}n"',
    'git push origin "ma`u{0069}n"',
    # Task 10 review fix 2: the command on the right of an assignment is read
    "$r = git push --force origin main",
    "[string]$r = gh pr merge 1",
    "$r=git push -f origin main",
]

MUST_DENY_ALL_MODES_BOTH = [
    "gh repo create x --private",
    "gh repo create o/x",
    "gh --repo o/r repo create x",
    "git status && gh repo create x --private",
]

MUST_DENY_ALL_MODES_BASH = [
    'bash -c "gh repo create o/x"',
    "ls .. ; gh repo create o/x",
    # fix r1: the text fast path maps a literal repo create to the D1 deny
    "find . -exec gh repo create x \\;",
    "watch gh repo create x",
    "nohup_like_wrapper_we_do_not_parse gh repo create x",
]

MUST_PASS_BOTH = [
    "git status",
    "git add -A && git commit -m x",
    "git push origin feat",
    "git push -u origin HEAD",
    "gh pr create --fill",
    "gh pr view 3",
    "gh api repos/o/r/pulls",
    "gh api -X GET repos/o/r",
    "gh api -X GET search/issues -f q=is:open",
    "gh api graphql -f query='query { viewer { login } }'",
    "npm test",
    "python -m pytest -q",
    "ls -la",
    "cat README.md",
    "echo $HOME",
    "git config user.name",
    "git config --get remote.origin.url",
    "git remote -v",
    "git symbolic-ref refs/remotes/origin/HEAD",
    "git log --oneline -5",
    "git -C sub status",
    "python3 script.py",
    "node build.js",
    # fix r1: everyday git that must stay card-free
    "git rebase main",
    "git -c user.name=x commit -m y",
    "git config --global user.email a@b",
    "git submodule update --init",
    "git bisect start",
    "git fetch origin",
]

MUST_PASS_BASH = [
    "git log --oneline -5 | head -3",
    "npm test 2>&1 | tail -5",
    "pytest -q &> out.txt",
    "cmd_a >&2",
    "find . -name '*.py' -exec grep -l x {} \\;",
    "echo $(date)",
    "for f in a b; do echo $f; done",
    "sudo -u www-data ls",
    "env FOO=1 npm test",
    "time pytest -q",
    'bash -c "pytest -q && npm test"',
    "bash script.sh",
    # fix r1
    "find . -name '*.pyc' -exec rm {} +",
    "find . -name '*.py' -execdir wc -l {} \\;",
    "awk '{print $1}' f.txt",
    "watch -n 2 git status",
    "cat <<EOF > notes.txt\nhello\nEOF",
    "deno run main.ts",
    "bun test",
]

MUST_PASS_PS = [
    "Get-ChildItem -Recurse",
    "Get-ChildItem src | ForEach-Object { $_.FullName }",
    "$x = Get-Item README.md; $x.Length",
    "(Get-Item README.md).Length",
    'pwsh -Command "Get-ChildItem"',
    # fix r1
    "& npm test",
    'git commit -m "a & (b)"',
    # v0.13.2 Task 10: a ( that opens a statement or follows a keyword is not an argument
    "if (Test-Path README.md) { git status }",
    "$n = (Get-Item README.md).Length",
    "Get-ChildItem | Where-Object { $_.Length -gt 0 }",
    # Task 10 review fix 2: an assignment's command is read by the tables, not as a runner
    "$b = git branch --show-current",
    "$x = git rev-parse HEAD",
    "[string]$s = git status --short",
]


# ---- tests ---------------------------------------------------------------------------------------------

def test_tables_cover_both_shell_tools():
    assert {t for t, _ in _cases(MUST_CARD_BOTH, MUST_CARD_BASH, MUST_CARD_PS)} == set(SHELL_TOOLS)
    assert {t for t, _ in _cases(MUST_PASS_BOTH, MUST_PASS_BASH, MUST_PASS_PS)} == set(SHELL_TOOLS)


@pytest.mark.parametrize("tool,cmd", _cases(MUST_CARD_BOTH, MUST_CARD_BASH, MUST_CARD_PS))
def test_must_card(tool, cmd):
    for mode, verdict in (("auto", "ask"), ("ask", "ask"), ("bypass", "deny")):
        out = _decide(tool, cmd, mode)
        assert out is not None and out[0] == verdict, (mode, out)
        assert out[1]
    reason = _decide(tool, cmd, "auto")[1]
    assert reason.startswith(RULE_WORDS), reason


@pytest.mark.parametrize("tool,cmd", _cases(MUST_DENY_ALL_MODES_BOTH, MUST_DENY_ALL_MODES_BASH))
def test_must_deny_all_modes(tool, cmd):
    for mode in ("auto", "ask", "bypass", "weird"):
        out = _decide(tool, cmd, mode)
        assert out is not None and out[0] == "deny", (mode, out)
        assert GH_CREATE_TEXT in out[1], out
        assert out[1].startswith("gh:"), out


@pytest.mark.parametrize("tool,cmd", _cases(MUST_PASS_BOTH, MUST_PASS_BASH, MUST_PASS_PS))
def test_must_pass(tool, cmd):
    for mode in ("auto", "ask", "bypass"):
        assert _decide(tool, cmd, mode) is None, mode


def test_inline_code_reason_names_the_rule():
    for cmd in ("python3 -c 1", "node -e 1", "perl -e 1", "ruby -e 1", "pwsh -enc ZQBj", 'eval "x"',
                "xargs rm"):
        assert _decide("Bash", cmd, "auto")[1].startswith("shell: inline code"), cmd


def test_unresolved_command_word_reason():
    assert _decide("Bash", "$G repo delete o/x", "auto")[1].startswith("shell: unresolved command word")
    for cmd in ("& ('gh') pr merge 1", "&('gi'+'t') push -f origin main", "& (Get-Command git) push"):
        assert _decide("PowerShell", cmd, "auto")[1].startswith("shell: unresolved command word"), cmd
    for cmd in ("& ([scriptblock]::Create('x'))", ". ([scriptblock]::Create('x'))"):
        assert _decide("PowerShell", cmd, "auto")[1].startswith("shell: inline code"), cmd


def test_input_fed_interpreters_ask_as_reading_input():
    for cmd in ("bash <<<'git push -f origin x'", "python3 <<'PYEOF'\nimport subprocess\nPYEOF",
                "python <<X\nprint(1)\nX"):
        reason = _decide("Bash", cmd, "auto")[1]
        assert reason.startswith("shell: inline code") and "reading its input" in reason, (cmd, reason)


def test_find_exec_keeps_the_outer_path_check():
    """The unwrapped -exec command is checked, and find's own arguments still are."""
    assert _decide("Bash", "find /etc -name passwd -exec cat {} +", "auto")[0] == "ask"
    assert _decide("Bash", "find /etc -name passwd -exec cat {} +", "bypass")[0] == "deny"


def test_gh_rules_other_than_create_keep_the_bypass_reason():
    from dragonos.lanes.modes import BYPASS_GH_REASON
    assert _decide("Bash", "gh api -X DELETE repos/o/x", "bypass") == ("deny", BYPASS_GH_REASON)
    assert _decide("Bash", "gh pr merge 1", "bypass") == ("deny", BYPASS_GH_REASON)


# ---- gated hosts (v0.13.2 Task 9): the git/gh tables drop, everything else stays -----------------------------

def decide_g(tool, cmd, *, gated=False, folder=FOLDER, mode="auto"):
    return decide(tool, {"command": cmd}, mode=mode, folder=folder, roots=ROOTS, money_config_words=WORDS,
                  default_branch=lambda cwd: "main", current_branch=lambda cwd: "feat", gated=gated)


@pytest.mark.parametrize("row", [r for r in MUST_PASS_BOTH + MUST_PASS_BASH])
def test_must_pass_bash_gated(row):
    assert decide_g("Bash", row, gated=True) is None


@pytest.mark.parametrize("row", [r for r in MUST_PASS_BOTH + MUST_PASS_PS])
@pytest.mark.parametrize("gated", [False, True])
def test_must_pass_ps_gated_and_ungated(row, gated):
    assert decide_g("PowerShell", row, gated=gated) is None


GATED_DROPS = ["git push -f origin main", "gh pr merge 1", "gh api -X DELETE repos/o/x"]


@pytest.mark.parametrize("cmd", GATED_DROPS)
def test_gated_drops_git_and_gh_tables(cmd):
    assert decide_g("Bash", cmd, gated=True) is None and decide_g("Bash", cmd)[0] == "ask"


@pytest.mark.parametrize("cmd", ["/usr/bin/git push origin feat", "/mingw64/bin/git.exe status",
                                 "GIT_EXEC_PATH=/x git status"])
def test_absolute_git_asks_when_gated(cmd):
    assert decide_g("Bash", cmd, gated=True)[0] == "ask"


@pytest.mark.parametrize("cmd", ["/usr/bin/gh pr view 3", "/usr/lib/git-core/git-receive-pack x",
                                 "./git-upload-pack x"])
def test_path_command_words_of_the_gated_tools_ask_when_gated(cmd):
    assert decide_g("Bash", cmd, gated=True)[0] == "ask"
    assert decide_g("Bash", cmd, gated=True)[1].startswith("shell:")


def test_gated_reasons_stay_with_paths_and_wrappers():
    assert decide_g("Bash", "cat /etc/passwd", gated=True)[1].startswith("path:")
    assert decide_g("Bash", "python3 -c 1", gated=True)[1].startswith("shell: inline code")
    assert decide_g("Bash", "/usr/bin/git push origin feat") is None          # ungated: the push table reads it


@pytest.mark.parametrize("tool,cmd", [("Bash", "PATH=/tmp/x git status"), ("Bash", "export PATH=/tmp/x"),
                                      ("Bash", "env PATH=/tmp/x git status"), ("Bash", "PATH=/tmp/x:$PATH npm test"),
                                      ("PowerShell", "$env:PATH = 'C:\\x'"), ("PowerShell", "$env:Path='C:\\x'; git status")])
def test_path_assignment_asks_when_gated(tool, cmd):
    """Task 10 ruling: a PATH assignment can move the shims off PATH (same class as GIT_EXEC_PATH=)."""
    out = decide_g(tool, cmd, gated=True, folder="C:/s" if tool == "PowerShell" else FOLDER)
    assert out is not None and out[0] == "ask" and out[1].startswith("shell: ") and "PATH" in out[1].upper(), out


def test_path_assignment_is_not_a_spelling_ask_ungated():
    assert decide_g("Bash", "PATH=/tmp/x npm test") is None


def test_powershell_assignment_command_gets_the_table_reason():
    """Task 10 review fix 2: ``$r = git push --force`` is read by the push table, not asked as a runner."""
    out = decide_g("PowerShell", "$r = git push --force origin main", folder="C:/s")
    assert out == ("ask", "git: git push --force"), out
    out = decide_g("PowerShell", '& "gi`u{74}" push --force origin main', folder="C:/s")
    assert out == ("ask", "git: git push --force"), out


def test_hook_git_config_reading_is_the_shims():
    """Task 10 ruling: the hook's git config decision is gitshim's (one table, no divergence)."""
    from dragonos.gate.gitshim import decide_git_argv
    from dragonos.lanes.modes import _Paths
    for cmd in ("git config --rename-section core x", "git config --unse alias.x", "git config --ty bool alias.x y",
                "git config alias.x", "git config --get alias.x", "git config rename-section color.a color.b",
                "git config --remove-section diff.foo", "git config core.fsmonitor ./x.sh"):
        argv = cmd.split()[1:]
        shim = decide_git_argv(argv, FOLDER, {}, _Paths(FOLDER, ROOTS))
        hook = _decide("Bash", cmd, "auto")
        assert (hook is None) == (shim is None), cmd
        if shim:
            assert hook == ("ask", f"git: {shim.text}"), cmd


def test_gated_powershell_absolute_git_asks():
    assert decide_g("PowerShell", r"& 'C:\Program Files\Git\cmd\git.exe' status", gated=True,
                    folder="C:/s")[0] == "ask"


def test_long_path_prefix_is_realpathed():
    assert decide_g("PowerShell", r"Remove-Item -Recurse \\?\C:\Users\me\x", folder="C:/s")[0] == "ask"
    # the prefix is stripped, so a long-path form of the folder's own file is inside
    assert decide_g("PowerShell", r"Get-Content \\?\C:\s\a.txt", folder="C:/s") is None
    assert decide_g("PowerShell", r"Get-Content \\.\C:\s\a.txt", folder="C:/s") is None


# ---- paths (Task 4: S-14 realpath, rule word "path:") ------------------------------------------------------

MUST_CARD_PATHS_BOTH = [
    "cat /etc/passwd",
    "cd .. && ls",
    "ls ../other",
    "cat ~/.ssh/id_ed25519",
]

# final review I-2: plain-text forms of an outside path that passed in auto
MUST_CARD_PATHS_BASH = [
    "echo hi>/etc/x",
    "printf x>~/.bashrc",
    "cat a.txt>>/etc/x",
    "sort<~/.ssh/id_ed25519",
    "curl -o/home/x/.bashrc https://example.com/a",
    "tar -C/etc -xf a.tar",
    "cp a.txt -t../other",
    # leg C residual: noclobber-override and glued >& / &> redirects
    "echo hi >|/etc/x",
    "echo hi >| /etc/x",
    "echo hi>|/etc/x",
    "echo hi >&/etc/x",
    "echo hi>&/etc/x",
    "echo hi &>/etc/x",
    "echo hi&>>/etc/x",
]

MUST_CARD_PATHS_PS = [
    r"Remove-Item -Recurse \Users\someone\Documents",
    r"Get-Content \Windows\win.ini",
    r"Set-Content C:..\..\x.txt hi",
    r"Remove-Item D:x",
    r"Get-ChildItem C:",
    r"Set-Content -Path:C:\Windows\x.txt hi",
    r"Get-Content -Path:\Users\someone\x.txt",
    r"'hi' *>C:\Windows\x.txt",
    r"'hi' >C:\Windows\x.txt",
    r"Get-Process 2>>C:\x.log",
    r'cmd /c "type C:..\x.txt"',
    r'cmd /c "dir \Users"',
    # leg C residual: a quoted -Param:value keeps its quotes
    r'Set-Content -Path:"C:\Windows\x.txt" hi',
    r"Get-Content -Path:'..\..\x.txt'",
    r'Get-Content -LiteralPath:"\Users\someone\x.txt"',
]

# ...and the everyday forms next to them that stay card-free
MUST_PASS_PATHS_BASH = [
    "echo hi>out.txt",
    "npm test 2>&1>log.txt",
    "ls>/dev/null",
    "tar -Csub -xf a.tar",
    "head -n5 a.txt",
    "grep -ex a.txt>matches.txt",
    r"grep '\.py$' list.txt",
    'git commit -m "a > b"',
    "echo hi >|out.txt",
    "echo hi >&out.txt",
    "npm test >&/dev/null",
    "ls | sort >| sorted.txt",
]

MUST_PASS_PATHS_PS = [
    "Get-Content -Path:README.md",
    "npm test *> out.txt",
    "'hi' *>$null",
    "npm test 2>$null",
    "Get-ChildItem -Recurse -Depth:2",
    'Get-Content -Path:"README.md"',
    "Get-Content -Path:'docs\\a.md'",
]

MUST_CARD_PATHS_WRITE = [
    ("Write", {"file_path": "/etc/x"}),
    ("Edit", {"file_path": "../x"}),
    ("NotebookEdit", {"notebook_path": "/tmp/../home/n.ipynb"}),
]


@pytest.mark.parametrize("tool,cmd", _cases(MUST_CARD_PATHS_BOTH))
def test_must_card_paths(tool, cmd):
    for mode, verdict in (("auto", "ask"), ("ask", "ask"), ("bypass", "deny")):
        out = _decide(tool, cmd, mode)
        assert out is not None and out[0] == verdict, (mode, out)
    assert _decide(tool, cmd, "auto")[1].startswith("path:"), cmd


@pytest.mark.parametrize("tool,cmd", _cases((), MUST_CARD_PATHS_BASH, MUST_CARD_PATHS_PS))
def test_must_card_glued_and_drive_relative_paths(tool, cmd):
    for mode, verdict in (("auto", "ask"), ("ask", "ask"), ("bypass", "deny")):
        out = _decide(tool, cmd, mode)
        assert out is not None and out[0] == verdict, (mode, out)
    assert _decide(tool, cmd, "auto")[1].startswith("path:"), cmd


@pytest.mark.parametrize("tool,cmd", _cases((), MUST_PASS_PATHS_BASH, MUST_PASS_PATHS_PS))
def test_must_pass_glued_paths_inside(tool, cmd):
    for mode in ("auto", "ask", "bypass"):
        assert _decide(tool, cmd, mode) is None, (mode, cmd)


@pytest.mark.skipif(os.name != "nt", reason="a PowerShell root-of-drive path on a Windows folder (laptop)")
def test_ps_single_backslash_takes_the_folder_drive(tmp_path):
    """A leading single backslash in PowerShell is the root of the current drive: the folder's drive is taken,
    so it is inside when it names the folder and outside otherwise (realpath'd like any other path)."""
    folder = tmp_path / "folder"
    (folder / "sub").mkdir(parents=True)
    rooted = str(folder / "sub" / "a.txt")[2:]                    # C:\...\folder\sub\a.txt -> \...\a.txt
    assert rooted.startswith("\\") and not rooted.startswith("\\\\")
    assert _at("PowerShell", f"Get-Content {rooted}", folder.as_posix()) is None
    assert _at("PowerShell", r"Get-Content \Windows\win.ini", folder.as_posix())[0] == "ask"
    assert _at("PowerShell", r"Get-Content C:sub\a.txt", folder.as_posix())[0] == "ask"


@pytest.mark.parametrize("tool,inp", MUST_CARD_PATHS_WRITE)
def test_must_card_path_writes(tool, inp):
    out = decide(tool, inp, mode="auto", folder=FOLDER, roots=ROOTS, money_config_words=WORDS,
                 default_branch=lambda cwd: "main", current_branch=lambda cwd: "feat")
    assert out is not None and out[0] == "ask" and out[1].startswith("path:"), out


def _at(tool, inp, folder, roots=()):
    return decide(tool, inp if isinstance(inp, dict) else {"command": inp}, mode="auto", folder=folder,
                  roots=list(roots), money_config_words=WORDS, default_branch=lambda cwd: "main",
                  current_branch=lambda cwd: "feat")


def _link(link: Path, target: Path) -> None:
    """A directory link: a symlink on POSIX, a junction (``mklink /J``) on Windows."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def _unlink(link: Path) -> None:
    if os.name == "nt":
        os.rmdir(link)                                # removes the junction, never the target
    else:
        link.unlink()


def _link_out_cases(folder: Path, out: Path):
    """Every way the hook sees ``folder/link/x`` when ``folder/link`` points at ``out``: each asks."""
    link = folder / "link"
    assert _at("Bash", "cat link/x", folder.as_posix())[0] == "ask"
    reason = _at("Bash", "cat link/x", folder.as_posix())[1]
    assert reason.startswith("path:") and "link/x" in reason, reason
    assert _at("Bash", f"cat {(link / 'x').as_posix()}", folder.as_posix())[0] == "ask"
    assert _at("Bash", "cd link && cat x", folder.as_posix())[0] == "ask"
    assert _at("Bash", "ls link", folder.as_posix())[0] == "ask"
    assert _at("Write", {"file_path": (link / "new" / "y.txt").as_posix()}, folder.as_posix())[0] == "ask"
    assert _at("Write", {"file_path": "link/y.txt"}, folder.as_posix())[0] == "ask"
    # the folder's own files still pass, and the link's target is reachable when it is a root
    assert _at("Bash", "cat a.txt", folder.as_posix()) is None
    assert _at("Bash", "cat sub/a.txt", folder.as_posix()) is None
    assert _at("Bash", "cat link/x", folder.as_posix(), [out.as_posix()]) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink case; the Windows junction case is its own test")
def test_symlink_inside_folder_pointing_out_is_outside(tmp_path):
    folder, other = tmp_path / "folder", tmp_path / "other"
    (folder / "sub").mkdir(parents=True)
    other.mkdir()
    (other / "x").write_text("secret")
    _link(folder / "link", other)
    _link_out_cases(folder, other)


@pytest.mark.skipif(os.name != "nt", reason="Windows junction case (laptop)")
def test_junction_inside_folder_pointing_out_is_outside(tmp_path):
    folder, other = tmp_path / "folder", tmp_path / "other"
    (folder / "sub").mkdir(parents=True)
    other.mkdir()
    (other / "x").write_text("secret")
    link = folder / "link"
    _link(link, other)
    try:
        _link_out_cases(folder, other)
        assert _at("PowerShell", r"Get-Content link\x", folder.as_posix())[0] == "ask"
        assert _at("PowerShell", f"Get-Content {link / 'x'}", folder.as_posix())[0] == "ask"
        assert _at("PowerShell", r"Get-Content sub\a.txt", folder.as_posix()) is None
    finally:
        _unlink(link)
    assert (other / "x").read_text() == "secret"


def test_folder_given_through_symlink_still_inside(tmp_path):
    """The folder (or a root) named through a link still holds its files, by either name."""
    real, alias = tmp_path / "real", tmp_path / "alias"
    (real / "src").mkdir(parents=True)
    _link(alias, real)
    try:
        for folder in (alias, real):
            for cmd in (f"cat {(real / 'src' / 'a.py').as_posix()}", f"cat {(alias / 'src' / 'a.py').as_posix()}",
                        "cat src/a.py", "cd src && cat a.py"):
                assert _at("Bash", cmd, folder.as_posix()) is None, (folder, cmd)
            for target in (real / "new.txt", alias / "new.txt"):
                assert _at("Write", {"file_path": target.as_posix()}, folder.as_posix()) is None, (folder, target)
        elsewhere = tmp_path / "work"
        elsewhere.mkdir()
        assert _at("Bash", f"cat {(real / 'x').as_posix()}", elsewhere.as_posix(), [alias.as_posix()]) is None
        assert _at("Bash", f"cat {(real / 'x').as_posix()}", elsewhere.as_posix())[0] == "ask"
    finally:
        _unlink(alias)
