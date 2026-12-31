"""v0.13.0 Task 4: permission modes and the PreToolUse ask/deny hook (spec G7, rulings R6-R8)."""
import asyncio
from pathlib import Path

import pytest

from dragonos.config import DEFAULT_SURFACE, Config
from dragonos.lanes.modes import (BYPASS_GH_REASON, SDK_MODE, SHELL_TOOLS, WRITE_TOOLS, decide, make_hook,
                                  money_config_words)

FOLDER = "/srv/proj"
ROOTS = ["/srv/claude-home", "/tmp"]
WORDS = money_config_words(Config(store=Path("/s")))


def _decide(tool, inp, mode="auto", *, default="main", current="main", folder=FOLDER, roots=ROOTS):
    return decide(tool, inp, mode=mode, folder=folder, roots=roots, money_config_words=WORDS,
                  default_branch=lambda cwd: default, current_branch=lambda cwd: current)


def _sh(cmd, mode="auto", **kw):
    return _decide("Bash", {"command": cmd}, mode, **kw)


def test_constants():
    assert SDK_MODE == {"auto": "auto", "ask": "default", "bypass": "bypassPermissions"}
    assert SHELL_TOOLS == frozenset({"Bash", "PowerShell"})
    assert WRITE_TOOLS == frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})


@pytest.mark.parametrize("cmd", ["ls", "cat src/a.py", "pytest -q", "cd sub && cat ../a.py",
                                 "git log a..b", "ls 2>/dev/null", "echo hi > out.txt",
                                 "cat /srv/proj/a.py", "cat /tmp/x", "ls /srv/claude-home/memory"])
def test_inside_folder_passes(cmd):
    assert _sh(cmd) is None
    assert _sh(cmd, "bypass") is None


ESCAPES = ["ls ..", "cd .. && rm x", "cat ~/x", 'cat "$HOME/.ssh/id"', r"type C:\Windows\x",
           "Set-Location ..; Remove-Item y", "cp a /etc/x", "cat ../../store.db",
           # fix round 1: variables and substitutions the hook cannot resolve
           "cat $XDG_CONFIG_HOME/x", "cat ${APPDATA}/x", "cp a $OLDPWD/b", 'cat "$(dirname $PWD)/x"',
           "cat $(dirname $PWD)/x", r"Get-Content $env:APPDATA\x", r"type %APPDATA%\x", "cat $PWD/../x",
           # fix round 2: an expansion anywhere in an argument
           "cat $A$B/x", "cat ${X:-/etc}/passwd", "cat $1/x", "cat $XDG_CONFIG_HOME", "cat a/$VAR/x",
           "cat /tmp/$X", "cat `dirname $PWD`/x", "cat $HOME/$X", "cd $X && cat y", "echo hi > $X/y"]


def test_resolvable_and_harmless_variables_pass():
    assert _sh("cat $PWD/a.py") is None
    assert _sh("cd sub && cat ${PWD}/a.py") is None
    assert _sh("echo $(date)") is None
    assert _sh("echo $HOSTNAME") is None
    assert _decide("PowerShell", {"command": "Get-Item x 2>$null"}) is None
    # fix round 2 ruling: print commands and messages keep their expansions
    assert _sh("echo $X") is None
    assert _sh('printf "%s" $X') is None
    assert _sh('git commit -m "fix $foo and `bar`"') is None
    assert _sh("date +%H%M%S") is None
    assert _decide("PowerShell", {"command": "Get-ChildItem src | ForEach-Object { $_.FullName }"}) is None
    assert _decide("PowerShell", {"command": "Write-Host $x"}) is None
    assert _sh("echo $(date)") is None                       # a substitution that is not listed passes
    assert _sh('git commit -m "built $(git rev-parse --short HEAD)"') is None


@pytest.mark.parametrize("cmd", [
    "echo $(cat $X)", 'echo "$(cat /etc/passwd)"', 'git commit -m "$(cat /etc/passwd)"',
    'git commit -m "a $(cat ~/.ssh/id_rsa)"', 'echo "a `cat /etc/passwd`"', "echo $(echo $(cat ../x))",
    'echo "$(gh pr merge 3)"', "echo `git push -f origin x`",
])
def test_command_substitutions_are_checked(cmd):
    """Fix round 3: a substitution is a command of its own, checked recursively wherever it sits."""
    assert _sh(cmd)[0] == "ask"
    assert _sh(cmd, "bypass")[0] == "deny"


def test_powershell_subexpressions_are_checked():
    assert _decide("PowerShell", {"command": 'Write-Host "$(Get-Content C:\\Windows\\x)"'})[0] == "ask"
    assert _decide("PowerShell", {"command": 'Write-Host "$(Get-Date)"'}) is None


@pytest.mark.parametrize("tool,cmd", [
    ("Bash", 'bash -c "git push --force origin x; echo done"'),
    ("Bash", 'bash -c "git push origin main && echo ok"'),
    ("Bash", "sh -c 'echo a | git push -f origin x'"),
    ("Bash", 'bash -c "echo ok; cat ../x"'),
    ("PowerShell", 'pwsh -Command "git push -f origin x; echo"'),
    ("PowerShell", "powershell -Command 'echo a; git push origin main'"),
    ("PowerShell", 'pwsh -Command "Write-Host hi; Get-Content ..\\x"'),
])
def test_wrapper_strings_with_separators(tool, cmd):
    assert _decide(tool, {"command": cmd}, current="x")[0] == "ask"
    assert _decide(tool, {"command": cmd}, "bypass", current="x")[0] == "deny"


def test_quoted_separators_do_not_split():
    assert _sh('git commit -m "a; cd .. && b"') is None
    assert _sh("echo 'x | cat ../y'") is None


@pytest.mark.parametrize("tool", sorted(SHELL_TOOLS))
@pytest.mark.parametrize("cmd", ESCAPES)
def test_hook_escapes_parametrised(tool, cmd):
    for mode, verdict in (("auto", "ask"), ("ask", "ask"), ("bypass", "deny")):
        out = _decide(tool, {"command": cmd}, mode)
        assert out is not None and out[0] == verdict, (mode, out)
        assert out[1]


def test_escape_through_cd_then_relative():
    assert _sh("cd sub && cat ../../x")[0] == "ask"
    assert _sh("cd")[0] == "ask"                           # bash: cd alone goes home


def test_windows_folder_forms():
    win = "C:/Users/u/proj"
    roots = ["C:/Users/u/.claude"]
    assert _decide("PowerShell", {"command": r"type C:\Users\u\proj\a.txt"}, folder=win, roots=roots) is None
    assert _decide("Bash", {"command": "cat /c/Users/u/proj/a.txt"}, folder=win, roots=roots) is None
    assert _decide("PowerShell", {"command": r"Get-Content c:\users\u\.claude\x"}, folder=win, roots=roots) is None
    assert _decide("PowerShell", {"command": r"Get-Content C:\Users\u\other\x"}, folder=win, roots=roots)[0] == "ask"
    assert _decide("PowerShell", {"command": "Get-Content $env:USERPROFILE\\x"}, folder=win, roots=roots)[0] == "ask"
    assert _decide("PowerShell", {"command": "type %USERPROFILE%\\x"}, folder=win, roots=roots)[0] == "ask"


def test_write_outside_folder():
    for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("MultiEdit", "file_path"),
                      ("NotebookEdit", "notebook_path")):
        assert _decide(tool, {key: "/tmp/../home/x"}, "auto")[0] == "ask"
        assert _decide(tool, {key: "/tmp/../home/x"}, "ask")[0] == "ask"     # ruling R7
        assert _decide(tool, {key: "/tmp/../home/x"}, "bypass")[0] == "deny"
        assert _decide(tool, {key: "/srv/claude-home/memory/x.md"}, "bypass") is None
        assert _decide(tool, {key: "/srv/proj/src/a.py"}, "auto") is None
        assert _decide(tool, {key: "src/a.py"}, "bypass") is None


def test_read_tools_never_listed():
    assert _decide("Read", {"file_path": "/etc/passwd"}, "bypass") is None
    assert _decide("Grep", {"pattern": "x", "path": "/"}, "auto") is None


def test_push_rules():
    assert _sh("git push")[0] == "ask"                                       # current branch is main
    assert _sh("git push", current="dragon/X-1") is None
    assert _sh("git push origin dragon/X-1") is None
    assert _sh("git push -u origin dragon/X-1") is None
    assert _sh("git push origin main")[0] == "ask"
    assert _sh("git push origin HEAD:refs/heads/main", current="x")[0] == "ask"
    assert _sh("git push origin HEAD", current="main")[0] == "ask"
    for flag in ("-f", "--force", "--force-with-lease", "--force-with-lease=x:abc", "--delete", "-fu", "--all"):
        assert _sh(f"git push {flag} origin x")[0] == "ask", flag
    assert _sh("git push origin +x")[0] == "ask"
    assert _sh("git push origin :x")[0] == "ask"                              # a delete refspec
    assert _sh("git push origin x", default=None)[0] == "ask"                 # unknown default (R8)
    assert _sh("git -C sub push -f origin x")[0] == "ask"
    assert _sh("git push -f origin x", "bypass")[0] == "deny"
    assert _sh("bash -c 'git push --force origin x'")[0] == "ask"
    assert _sh("git status && git push origin dragon/X-1") is None


def test_push_default_branch_reads_the_cwd():
    seen = []
    decide("Bash", {"command": "cd sub && git push origin x"}, mode="auto", folder=FOLDER, roots=ROOTS,
           money_config_words=WORDS, default_branch=lambda cwd: seen.append(cwd) or "main",
           current_branch=lambda cwd: "x")
    assert seen == ["/srv/proj/sub"]


def test_gh_rules():
    # harden D1 (conversion): gh repo create is denied in every mode; it no longer cards in auto/ask
    for mode in ("auto", "ask", "bypass"):
        out = _sh("gh repo create x --private", mode)
        assert out[0] == "deny" and "make the repo on GitHub by hand" in out[1], (mode, out)
    assert BYPASS_GH_REASON == "needs a card: switch this session to auto for this step"
    for cmd in ("gh repo delete x --yes", "gh repo edit x", "gh repo rename y", "gh repo archive x",
                "gh repo transfer x o", "gh pr merge 3", "gh release create v1"):
        assert _sh(cmd)[0] == "ask", cmd
        assert _sh(cmd, "ask")[0] == "ask", cmd
        assert _sh(cmd, "bypass")[0] == "deny", cmd
    assert _sh("gh pr view 3") is None
    assert _sh("gh repo view x") is None
    assert _decide("PowerShell", {"command": "gh pr merge 3 --squash"})[0] == "ask"
    for cmd in ("gh -R o/r pr merge 3", "gh pr -R o/r merge 3", "gh pr --repo o/r merge 3",
                "gh --repo o/r release create v1", "gh --repo=o/r pr merge 3"):
        assert _sh(cmd)[0] == "ask", cmd
        assert _sh(cmd, "bypass") == ("deny", BYPASS_GH_REASON), cmd
    assert _sh("gh repo --hostname h create x")[0] == "deny"                  # D1 (conversion)
    assert _sh("gh -R o/r pr view 3") is None
    assert _sh("gh pr create --title merge") is None


def test_money_config_words():
    assert set(WORDS) >= {"refund", "payment", "invoice", "config", "connector"}
    assert "customer" not in WORDS
    assert _decide("mcp__x__create_payment", {})[0] == "ask"
    assert _decide("mcp__x__pay_bill", {"amount": 3})[0] == "ask"
    assert _decide("mcp__x__send", {"body": "Your refund is ready"})[0] == "ask"
    assert _decide("mcp__x__send", {"body": "hello"}) is None
    assert _decide("mcp__x__create_payment", {}, "bypass")[0] == "deny"
    assert _sh("curl https://x/refund")[0] == "ask"
    assert _sh("gh api repos/o/r/actions/connector")[0] == "ask"
    assert _decide("PowerShell", {"command": "Invoke-RestMethod https://x/invoice"})[0] == "ask"
    assert _sh("git config user.name") is None                               # ruling R6: no network
    assert _sh("curl https://x/health") is None


def test_money_config_words_follow_the_surface():
    from dataclasses import replace
    surface = replace(DEFAULT_SURFACE, card_classes=(("money", ("zorkmid",)), ("config", ("knob",)),
                                                     ("legal", ("contract",))))
    cfg = replace(Config(store=Path("/s")), surface=surface)
    assert money_config_words(cfg) == ["zorkmid", "knob"]


def test_parse_failure_with_a_path_asks():
    assert _sh("cat 'unclosed ~/x")[0] == "ask"
    assert _sh("echo 'unclosed") is None


def test_unknown_mode_denies():
    assert _sh("ls ..", "weird")[0] == "deny"


def test_hook_output_shape():
    hook = make_hook(lambda: "auto", folder=FOLDER, roots=ROOTS, money_config_words=WORDS)
    out = asyncio.run(hook({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                            "tool_input": {"command": "ls .."}}, "tu1", {}))
    assert set(out) == {"hookSpecificOutput"}
    spec = out["hookSpecificOutput"]
    assert spec["hookEventName"] == "PreToolUse"
    assert spec["permissionDecision"] == "ask"
    assert isinstance(spec["permissionDecisionReason"], str) and spec["permissionDecisionReason"]
    assert asyncio.run(hook({"tool_name": "Bash", "tool_input": {"command": "ls"}}, "tu2", {})) == {}


def test_hook_reads_mode_at_call_time():
    mode = ["auto"]
    hook = make_hook(lambda: mode[0], folder=FOLDER, roots=ROOTS, money_config_words=WORDS)
    call = {"tool_name": "Write", "tool_input": {"file_path": "/etc/x"}}
    assert asyncio.run(hook(call, "a", {}))["hookSpecificOutput"]["permissionDecision"] == "ask"
    mode[0] = "bypass"
    assert asyncio.run(hook(call, "b", {}))["hookSpecificOutput"]["permissionDecision"] == "deny"
    mode[0] = "ask"
    assert asyncio.run(hook(call, "c", {}))["hookSpecificOutput"]["permissionDecision"] == "ask"


# ---- v0.13.2 Task 9: gated hooks, spellings, .git and settings writes ------------------------------------------

def test_make_hook_gated_drops_the_gh_table():
    call = {"tool_name": "Bash", "tool_input": {"command": "gh pr merge 1"}}
    ungated = make_hook(lambda: "auto", folder=FOLDER, roots=ROOTS, money_config_words=WORDS)
    gated = make_hook(lambda: "auto", folder=FOLDER, roots=ROOTS, money_config_words=WORDS, gated=True)
    assert asyncio.run(ungated(call, "a", {}))["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert asyncio.run(gated(call, "b", {})) == {}
    out = asyncio.run(gated({"tool_name": "Bash", "tool_input": {"command": "cat /etc/x"}}, "c", {}))
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"


@pytest.mark.parametrize("cmd", [
    "git push $'\\x2df' origin feat",              # \xHH
    "git push origin feat:$'\\155ain'",              # \NNN octal
    "git push origin $'feat:\\u006dain'",            # \uHHHH
    "$'\\x67it' push --force origin x",
    "cat $'\\x2fetc/passwd'",
])
def test_ansi_c_quoting_is_decoded(cmd):
    assert _sh(cmd, current="feat")[0] == "ask"


def test_ansi_c_inside_double_quotes_is_literal():
    assert _sh('git commit -m "$\'\\x2fetc\'"') is None
    assert _sh("echo $'a\\nb' > out.txt") is None


@pytest.mark.parametrize("cmd", ["/usr/bin/gi? status", "/usr/bin/g* status", "/usr/bin/g[h] pr view 1",
                                 "{git,status}", "gh pr {view,1}", "rm -rf {a,/etc}", "git push origin {feat,}"])
def test_globs_and_braces_ask(cmd):
    out = _sh(cmd)
    assert out is not None and out[0] == "ask" and out[1].startswith("shell:"), out


@pytest.mark.parametrize("cmd", ["[ -f a.txt ] && cat a.txt", "[[ -n x ]] && ls", "echo {a,b}", "ls {src,docs}",
                                 'git commit -m "{a,b}"', "git commit -m '{x,}'", "rm a.txt", "touch {a,b}.txt",
                                 "find . -name '*.py' -exec rm {} +"])
def test_globs_and_braces_that_pass(cmd):
    assert _sh(cmd) is None, cmd


@pytest.mark.parametrize("cmd", ["CDPATH=/home cd x", "BASH_ENV=./e.sh bash s.sh", "ENV=./e sh s.sh",
                                 "GIT_EXEC_PATH=/x git status", "env CDPATH=/ cd x", "export CDPATH=/home",
                                 "CDPATH=/home"])
def test_shell_reading_assignments_ask(cmd):
    out = _sh(cmd)
    assert out is not None and out[0] == "ask" and out[1].startswith("shell:"), out
    assert _sh(cmd, "bypass")[0] == "deny"


@pytest.mark.parametrize("cmd", ["ENV=1 gh repo create x", "CDPATH=/ gh repo create x", "gh repo create {a,b}",
                                 "gh repo create x > .git/x", "gh repo create x | tee .mcp.json"])
def test_gh_repo_create_still_denied_when_a_spelling_or_write_rule_fires(cmd):
    """D1 (review fix r1): an earlier rule ending the segment never turns the repo-create deny into an ask."""
    for mode in ("auto", "ask", "bypass"):
        out = _sh(cmd, mode)
        assert out is not None and out[0] == "deny" and out[1].startswith("gh:"), (mode, out)


def test_ordinary_assignments_pass():
    assert _sh("FOO=1 npm test") is None
    assert _sh("ENVIRONMENT=dev npm test") is None


@pytest.mark.parametrize("tool,inp", [
    ("Write", {"file_path": "/srv/proj/.git/config"}),
    ("Edit", {"file_path": ".git/hooks/pre-push"}),
    ("Write", {"file_path": "/srv/proj/sub/.git/info/attributes"}),
    ("Write", {"file_path": "/srv/proj/.git"}),
    ("Write", {"file_path": "/srv/proj/.claude/settings.json"}),
    ("Write", {"file_path": "/srv/proj/sub/.claude/settings.local.json"}),
    ("Write", {"file_path": "/srv/proj/pkg/.mcp.json"}),
    ("Bash", {"command": "echo x > .git/config"}),
    ("Bash", {"command": "echo x>>.git/config"}),
    ("Bash", {"command": "echo x | tee -a .git/hooks/pre-push"}),
    ("Bash", {"command": "cp hook.sh .git/hooks/pre-push"}),
    ("Bash", {"command": "mv x .claude/settings.json"}),
    ("Bash", {"command": "cp -t .git/hooks a.sh"}),
    ("Bash", {"command": "cd sub && echo {} > .mcp.json"}),
    ("PowerShell", {"command": "Set-Content .git/config x"}),
    ("PowerShell", {"command": "'x' | Out-File -FilePath .claude\\settings.local.json"}),
])
def test_writes_under_dot_git_and_project_settings_ask(tool, inp):
    for mode, verdict in (("auto", "ask"), ("ask", "ask"), ("bypass", "deny")):
        out = _decide(tool, inp, mode)
        assert out is not None and out[0] == verdict, (mode, out)
    assert _decide(tool, inp)[1].startswith("path:")


@pytest.mark.parametrize("tool,inp", [
    ("Bash", {"command": "cat .git/config"}),
    ("Bash", {"command": "cp .git/config backup.txt"}),
    ("Bash", {"command": "cat .claude/settings.json > copy.json"}),
    ("PowerShell", {"command": "Get-Content .git/HEAD"}),
    ("Write", {"file_path": "/srv/proj/.claude/notes.md"}),
    ("Write", {"file_path": "/srv/proj/.gitignore"}),
    ("Write", {"file_path": "/srv/proj/docs/mcp.json"}),
])
def test_reads_and_neighbours_of_dot_git_pass(tool, inp):
    assert _decide(tool, inp) is None


@pytest.mark.parametrize("cmd,verdict", [
    (r"Remove-Item -Recurse FileSystem::C:\Users\me\x", "ask"),
    (r"Remove-Item Microsoft.PowerShell.Core\FileSystem::C:\Users\me\x", "ask"),
    (r"Remove-Item filesystem::C:\Users\me\x", "ask"),
    (r"Get-Content FileSystem::C:\s\a.txt", None),
    (r"Remove-Item \\.\C:\Users\me\x", "ask"),
])
def test_provider_and_device_prefixes_are_stripped(cmd, verdict):
    out = _decide("PowerShell", {"command": cmd}, folder="C:/s", roots=[])
    assert (out[0] if out else None) == verdict, out
