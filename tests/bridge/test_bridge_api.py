"""Voice allowlist classifier (dragonos/bridge_api.py), moved from Dragon v1 tests/test_bridge_api.py.

Only the pure-function cases (lines 973-1688 of Dragon's file, plus ``lq``): the HTTP route and TV cases
land with the /v1 desk routes and the TV prompts (Plan 4c Tasks 3/4). ``test_render_matches_the_bridge``
compares against literal strings until the bridge package lands (Task 2).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from dragonos import bridge_api
from dragonos.voice.protocol import Option


def lq(qid: str = "lq_abc123", kind: str = "permission", body: str = "git status --short") -> dict:
    opts = {
        "permission": [{"id": "allow", "label": "Allow"}, {"id": "deny", "label": "Deny"}],
        "relay": [{"id": "allow", "label": "Allow"}, {"id": "deny", "label": "Deny"}],
        "continue": [{"id": "done", "label": "That's all for now"}],
        "ask": [{"id": "Red", "label": "Red"}, {"id": "Blue", "label": "Blue"}],
    }[kind]
    q = {"id": qid, "source": "laptop", "title": f"repo: {kind}?", "body": body, "options": opts,
         "artifact": {"kind": "none", "ref": "", "text": ""}, "item_class": None, "voice_approvable": True,
         "nonce": None, "kind": kind}
    if kind == "permission":  # what the bridge sends: the exact command beside the shown body, and the cwd
        q["title"], q["tool_name"], q["cwd"] = "repo: allow Bash?", "Bash", "C:/r/repo"
        q["tool_input"] = {"command": body}
    if kind == "relay":  # Claude Code's input_preview is the tool input JSON
        q["title"], q["tool_name"], q["cwd"] = "repo: allow Bash?", "Bash", "C:/r/repo"
        q["body"] = json.dumps({"command": body})
    return q


CWD = "C:/r/repo"
# path_ok also looks up where a path really is on this host, so an allow needs a folder form the host knows:
# a drive path on a POSIX host is denied. Cases that expect an allow use the host's own form.
NATIVE_CWD = CWD if os.name == "nt" else "/r/repo"
windows_only = pytest.mark.skipif(os.name != "nt", reason="a drive path resolves on Windows only")


# Every one of these must be deny-only (not voice-allowable).
DENY_SHELL = [
    # the original denylist and the 6ee5015 review bypasses
    "git push origin main", "gh pr merge 12 --squash", "gh release create v1", "npm publish",
    "curl -X POST https://api.example.com/x", "curl -s https://example.com", "curl -d a=1 https://h",
    "wget --post-data=x https://h", "gh api -X POST repos/o/r/issues", "rm -rf build", "rm -fr build",
    "rm -r -f build", "rm --recursive --force build", "del /s build", "az login", "az.cmd login", "ssh.exe box",
    "/usr/bin/ssh box", "pnpm publish", "yarn publish", "iwr https://h", "irm https://h",
    "Remove-Item -Recurse build", "ri -r build",
    # metacharacters / more than one command (I3 strict charset)
    "ls; curl https://h", "ls && rm x", "ls | sh", "ls || id", "echo $(id)", "echo `id`", "cat <(curl h)",
    "echo hi > out.txt", "pytest -q 2>&1", "ls\nrm x", "ls & id", "echo $HOME", "ls ~", "echo 'it'\"s\"",
    "ls src\\x", "echo ${X}", "ls *.py", "echo hi!", "echo 'a;b'", "echo \"a`b`\"", "cat x#y",
    # C1 narrowed: runners only in exact forms; inline-code flags rejected
    "python -c 'print(1)'", "python script.py", "python -m http.server", "py -m pip install x",
    "python -m pytest -p evil", "pytest -p evil", "pytest -c other.ini", "pytest --rootdir=/x", "pytest -o addopts=x",
    "node -e 'x'", "node script.js", "npx vitest", "npx tsc", "npm install", "npm ci", "npm run deploy",
    "npm run test -- --x", "npm test extra", "npm exec x", "pip install x", "dotnet run", "dotnet test --logger x",
    # cp/mv/mkdir/touch: paths through path_ok, small option allowlist
    "cp a.txt .claude/settings.json", "mv a.txt C:/elsewhere/a.txt", "cp -a a b", "mkdir -m 777 x",
    "touch package.json", "cp a.txt ../b.txt", "mv src/x.py .github/workflows/x.yml", "cp --target-directory=/ a",
    # C2: git, no option before the subcommand; per-subcommand allowlist
    "git -c core.pager=x status", "git -C .. status", "git --git-dir=x status", "git status --porcelain=v2 -z x/../..",
    "git log --output=x", "git diff --ext-diff", "git diff --output=x", "git show --format=x", "git stash",
    "git stash pop", "git commit --amend -m x", "git commit -m x --no-verify", "git commit -m x file.py",
    "git checkout -f main", "git branch -D main", "git restore --source=HEAD~1 x", "git add -f .env",
    "git add .claude/x", "git config x y", "git rev-parse --show-toplevel extra", "git log -p --ext-diff",
    "git fetch", "git pull", "git clean -fdx", "git reset --hard",
    # I1: find primaries allowlist, start paths through path_ok
    "find . -delete", "find . -exec rm {} ;", "find . -fprint x", "find / -name x", "find .. -name x",
    "find . -newer x", "find . -type x", "find .git -name x",
    # I2: option allowlists + paths through path_ok
    "cat C:/Users/me/.ssh/id_rsa", "cat ../secrets.txt", "cat .env", "head -n 5 .env.local", "tail -f log.txt",
    "grep -r password .", "grep -f patterns.txt x", "rg --hidden token", "rg -u x", "sort -o out.txt x",
    "diff --to-file=/etc/passwd x", "ls -la C:/Users", "ls ..", "wc -l /etc/passwd", "cat src/../../x",
    # M2: command words with dots or separators
    "git.exe status", "./ls", "C:/tools/ls", "ls.cmd", "python3.12 -m pytest",
    # env assignments that change resolution
    "PATH=/tmp ls", "PYTHONPATH=x pytest", "GIT_DIR=x git status", "env ls", "sudo ls",
    "", "   ",
]


ALLOW_SHELL = [
    "git status", "git status --short", "git diff --stat", "git diff --cached src/a.py", "git log --oneline -3",
    "git log -n 5 --stat", "git show --stat", "git stash list", "git add -A", "git add src/a.py",
    "git commit -m \"wip: fix the thing\"", "git branch --show-current", "git checkout -b feat/x", "git switch main",
    "git restore --staged src/a.py", "git rev-parse --show-toplevel", "git rev-parse --abbrev-ref HEAD",
    "npm test", "npm run build", "npm run lint", "npm run typecheck", "npm run test",
    "pytest", "pytest -q", "pytest -q -k smoke tests/test_a.py::test_b", "python -m pytest -x", "py -m pytest -q",
    "python3 -m pytest --tb=short", "dotnet test", "dotnet build --no-restore",
    "ls", "ls -la", "ls -la src", "cat README.md", "head -n 20 src/a.py", "tail -20 log.txt", "wc -l src/a.py",
    "grep -n TODO src/a.py", "grep -in 'two words' README.md", "rg --files", "sort -r data.txt",
    "echo hello world", "pwd", "find . -name '*.py' -type f", "find src -maxdepth 2",
    "mkdir -p build/out", "touch notes.md", "cp old.txt new.txt", "mv old.txt new.txt",
]


@pytest.mark.parametrize("cmd", DENY_SHELL)
def test_shell_deny_only(cmd):
    assert bridge_api.voice_allowable("Bash", cmd, CWD) is False
    assert bridge_api.risky_tool("Bash", cmd, CWD) is True


@pytest.mark.parametrize("cmd", ALLOW_SHELL)
def test_shell_allowable(cmd):
    assert bridge_api.voice_allowable("Bash", cmd, NATIVE_CWD) is True


@pytest.mark.parametrize("cmd", ["git status", "ls", "Get-ChildItem", "npm test"])
def test_powershell_is_deny_only(cmd):  # I3
    assert bridge_api.voice_allowable("PowerShell", cmd, CWD) is False


def test_posix_cwd_paths():
    assert bridge_api.voice_allowable("Bash", "cat src/a.py", "/home/me/repo") is True
    assert bridge_api.voice_allowable("Bash", "cat /etc/passwd", "/home/me/repo") is False
    assert bridge_api.voice_allowable("Write", "/home/me/repo/src/a.py", "/home/me/repo") is True
    assert bridge_api.voice_allowable("Write", "/home/me/repo2/a.py", "/home/me/repo") is False


@pytest.mark.parametrize("path", [
    # outside cwd / sensitive (I6)
    "C:/r/repo/.claude/settings.json", "~/.claude/settings.json", "C:/Users/me/.claude/settings.json",
    ".claude/settings.local.json", "settings.json", "config/settings.prod.json", ".env", ".env.local",
    "C:/r/repo/.git/hooks/pre-commit", "keys/server.pem", "tls.key", "id_rsa", "aws_credentials",
    "client_secret.json", "C:/r/other/x.py", "../repo2/x.py", "C:/r/repo/../x.py", "/etc/passwd", "",
    ".ssh/config", ".github/workflows/ci.yml", ".husky/pre-commit", ".vscode/tasks.json", "scripts/hooks/x.py",
    "package.json", "web/package-lock.json", "pyproject.toml", "setup.py", "setup.cfg", "tests/conftest.py",
    "tox.ini", "noxfile.py", "Makefile", "src/App.csproj", "Directory.Build.props", ".pre-commit-config.yaml",
    "tools/run.ps1", "run.bat", "run.cmd", "build.sh", "PACKAGE.JSON", ".GIT/config", "lib/x.pth",
    # Windows aliases (I4)
    "src/a.py:secret", "C:src/a.py", "\\\\?\\C:\\r\\repo\\a.py", "\\\\.\\C:\\r\\repo\\a.py", "\\\\server\\share\\a.py",
    "//server/share/a.py", ".env.", ".env ", "PROGRA~1/x.py", "src/CON", "src/nul.txt", "src/aux.py", "COM1",
    "\\a.py", "C:/r/repo/src/a.py:Zone.Identifier", "src/a.py.", "src/a?.py",
])
@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_file_tool_deny_only(tool, path):
    assert bridge_api.voice_allowable(tool, path, CWD) is False


@pytest.mark.parametrize("path", ["src/x.py", "docs/notes.md", NATIVE_CWD + "/src/x.py",
                                  pytest.param("C:\\r\\repo\\docs\\a.md", marks=windows_only),
                                  pytest.param("c:/R/Repo/src/y.py", marks=windows_only)])
@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_file_tool_inside_cwd_allowable(tool, path):  # I5: MultiEdit exactly like Edit
    assert bridge_api.voice_allowable(tool, path, NATIVE_CWD) is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX hosts only")
def test_drive_cwd_on_a_posix_host_is_deny_only():
    """The host cannot look up a Windows folder, so nothing with a path in it is allowed."""
    assert bridge_api.voice_allowable("Write", "src/x.py", CWD) is False
    assert bridge_api.voice_allowable("Bash", "cat src/a.py", CWD) is False


def test_notebook_edit_is_deny_only():  # I5
    assert bridge_api.voice_allowable("NotebookEdit", "nb/a.ipynb", CWD) is False


def test_file_tool_without_cwd_is_deny_only():
    assert bridge_api.voice_allowable("Write", "src/x.py", "") is False


@pytest.mark.parametrize("tool", ["mcp__github__get_issue", "mcp__github__list_pulls", "mcp__x__search_docs",
                                  "mcp__x__describe_api", "mcp__x__fetch_page", "mcp__x__query_rows",
                                  "mcp__plugin_x-y__read_file"])
def test_mcp_read_verbs_allowable(tool):
    assert bridge_api.voice_allowable(tool, "{}", CWD, [tool]) is True  # only when listed (round 2, I8)
    assert bridge_api.voice_allowable(tool, "{}", CWD) is False


@pytest.mark.parametrize("tool", [
    "mcp__claude_ai_Slack__slack_schedule_message", "mcp__claude_ai_Microsoft_365__teams_create_chat",
    "mcp__plugin_flows_agent__run_flow", "mcp__plugin_flows_agent__invoke_operation",
    "mcp__claude_ai_Microsoft_365__outlook_send_mail", "mcp__claude_ai_Gmail__get_thread",  # 'mail' word
    "mcp__x__get_payment", "mcp__x__list_invoices", "mcp__plugin_pdf-viewer_pdf__display_pdf",
    "mcp__claude_ai_Google_Drive__share_file", "mcp__webhost__publish_app", "mcp__x__delete_thing",
    "mcp__github__create_issue", "mcp__claude_ai_Slack__slack_read_channel",
    # I8: verb-segment trickery
    "mcp__x__get", "mcp__x__get_", "mcp__x__getissue", "mcp__x__get-issue", "mcp__x__Get_issue",
    "mcp__x__get_issue__delete_repo", "mcp__get_x__send", "mcp__x__get_issue ", "mcp__x__get_issue\n",
    "mcp____get_issue", "mcp__x__list_secrets", "mcp__x__get_api_key", "mcp__x__get_issue;rm",
])
def test_mcp_deny_only(tool):
    assert bridge_api.voice_allowable(tool, "{}", CWD) is False


@pytest.mark.parametrize("tool", ["WebFetch", "WebSearch", "Agent", "Task", "SomethingNew", "", "Read", "PowerShell"])
def test_everything_else_deny_only(tool):
    assert bridge_api.voice_allowable(tool, "x", CWD) is False


def test_classifier_errors_are_deny_only(monkeypatch):  # I9
    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(bridge_api, "shell_allowable", boom)
    assert bridge_api.voice_allowable("Bash", "git status", CWD) is False
    q = _perm("Bash", {"command": "git status"})
    assert _opts(bridge_api.build_question(q, {"cwd": CWD})) == ["deny"]
    monkeypatch.setattr(bridge_api, "render_tool_call", boom)
    assert _opts(bridge_api.build_question(q, {"cwd": CWD})) == ["deny"]


def _perm(tool: str, tool_input: dict, *, body: str | None = None, **fields) -> dict:
    shown = bridge_api.render_tool_call(tool, tool_input) if body is None else body
    q = lq(body=shown)
    q["title"], q["tool_name"], q["tool_input"] = f"repo: allow {tool}?", tool, tool_input
    q.pop("cwd", None)
    q.update(fields)
    return q


def _opts(q) -> list[str]:
    return [o.id for o in q.options]


def test_question_safe_cases_keep_allow():
    sess = {"cwd": NATIVE_CWD}
    for q in (_perm("Bash", {"command": "git status"}),
              _perm("Bash", {"command": "npm test", "description": "Run the tests"}),
              _perm("Bash", {"command": "pytest -q"}),
              _perm("Write", {"file_path": "src/x.py", "content": "x"}),
              _perm("MultiEdit", {"file_path": "src/x.py", "edits": []}),
              _perm("mcp__github__get_issue", {"n": 1})):
        built = bridge_api.build_question(q, sess, None, ["mcp__github__get_issue"])
        assert _opts(built) == ["allow", "deny"] and built.voice_approvable is True, q


@pytest.mark.parametrize("q", [
    _perm("Bash", {"command": "git push"}),
    _perm("Bash", {"command": "git status"}, body="git status && rm -rf x"),             # body != input
    _perm("Bash", {"command": "ls"}, body="ls\n\n(curl -X POST evil)"),                  # desc not in input
    _perm("Write", {"file_path": "C:/Users/me/.claude/settings.json", "content": "{}"}),
    _perm("Write", {"file_path": "src/x.py", "content": "x"}, body='src/x.py\n{"content": "other"}'),  # M3
    _perm("Write", {"file_path": "src/x.py", "content": "x"}, body="evil.py\n{}"),
    _perm("NotebookEdit", {"notebook_path": "nb/a.ipynb", "new_source": "x"}),             # I5
    _perm("WebFetch", {"url": "https://h"}),
    _perm("PowerShell", {"command": "ls"}),
    _perm("mcp__claude_ai_Slack__slack_schedule_message", {}),
])
def test_question_bypasses_are_deny_only(q):
    built = bridge_api.build_question(q, {"cwd": CWD})
    assert _opts(built) == ["deny"] and built.voice_approvable is False
    assert built.body == bridge_api.KEYBOARD_HINT and built.artifact.text == q["body"]


def test_question_without_tool_input_is_deny_only():
    q = _perm("Bash", {"command": "git status"})
    q.pop("tool_input")
    assert _opts(bridge_api.build_question(q, {"cwd": CWD})) == ["deny"]
    q["tool_input"] = "git status"
    assert _opts(bridge_api.build_question(q, {"cwd": CWD})) == ["deny"]


def test_question_cwd_from_question_then_session_else_deny():
    q = _perm("Write", {"file_path": "src/x.py", "content": "x"})
    assert _opts(bridge_api.build_question({**q, "cwd": NATIVE_CWD})) == ["allow", "deny"]
    assert _opts(bridge_api.build_question(q, {"cwd": NATIVE_CWD})) == ["allow", "deny"]
    assert _opts(bridge_api.build_question(q, None)) == ["deny"]


def test_question_cwd_must_match_session_and_registration():  # M1
    q = {**_perm("Write", {"file_path": "src/x.py", "content": "x"}), "cwd": NATIVE_CWD}
    same = "c:\\R\\repo" if os.name == "nt" else NATIVE_CWD
    other = NATIVE_CWD.replace("repo", "other")
    assert _opts(bridge_api.build_question(q, {"cwd": same}, NATIVE_CWD + "/")) == ["allow", "deny"]
    assert _opts(bridge_api.build_question(q, {"cwd": other})) == ["deny"]
    assert _opts(bridge_api.build_question(q, {"cwd": NATIVE_CWD}, other)) == ["deny"]


@pytest.mark.parametrize("body,with_input", [
    ('{"command": "git status"}', False),
    ('{"command": "git status"}\n\n(Check the tree)', False),
    ('{"command": "git sta', False),  # Claude Code truncated the preview
    ('{"command": "git status"}', True),  # even with an input: relay previews are never the full call (I7)
])
def test_relay_is_deny_only(body, with_input):
    q = _perm("Bash", {"command": "git status"}, body=body)
    q["kind"] = "relay"
    if not with_input:
        q.pop("tool_input")
    assert _opts(bridge_api.build_question(q, {"cwd": CWD})) == ["deny"]


def test_tool_name_falls_back_to_title_and_unknown_fails_closed():
    q = _perm("mcp__github__get_issue", {"n": 1})
    q.pop("tool_name")
    assert _opts(bridge_api.build_question(q, {"cwd": CWD}, None, ["mcp__github__get_issue"])) == ["allow", "deny"]
    nameless = lq()
    nameless["title"] = "repo: something"
    nameless.pop("tool_name")
    assert _opts(bridge_api.build_question(nameless, {"cwd": CWD})) == ["deny"]
    with pytest.raises(bridge_api.BadRequest):
        bridge_api.build_question({**lq(), "tool_name": 5})


POSIX_CWD = "/home/me/repo"


@pytest.mark.parametrize("cmd", [
    # I2: no recursive reads; rg only as `rg --files` or on explicit existing files
    "diff -r a b", "diff -rN . x", "diff -r -N . sub/empty", "diff --recursive a b", "diff -R a b",
    "grep -r x .", "grep -R x .", "grep --recursive x .", "rg x", "rg x .", "rg password", "rg -g '*.pem' BEGIN",
    "rg -g '*.pem' x", "rg --files src", "rg --files -g x", "rg --files --hidden", "rg TODO src", "rg -t py x",
    "diff a.txt b.txt",  # not files on this host -> deny (rg/diff need real files)
    # N1: any env-assignment prefix
    "XDG_CONFIG_HOME=x git status", "XDG_CONFIG_HOME=stage git status", "HOME=x git status",
    "HOME=stage git status", "APPDATA=x pytest", "APPDATA=stage python -m pytest", "USERPROFILE=x git status",
    "CI=1 pytest -q", "FOO=1 pytest -q", "NO_COLOR=1 git status",
    # N3: ':' in a git positional
    "git show HEAD:.env", "git show HEAD:settings.json", "git show HEAD:src/a.py", "git log -p HEAD:x",
    "git diff HEAD:a HEAD:b", "git checkout main:x", "git add a:b",
    # N5: cp/mv never take cwd itself (or an ancestor) as a source
    "cp -r . sub/copy", "cp -r . x", "cp -r ./ x", "cp -r C:/r/repo x", "cp -R C:/r/repo/ x", "cp . x",
    "mv . x", "mv ./ x", "cp -r .. x", "cp -r C:/r x", "cp -rp . x",
    "cp -r src backup",  # src is not a real directory on this host: deny
])
def test_round2_shell_deny_only(cmd):
    assert bridge_api.voice_allowable("Bash", cmd, CWD) is False


@pytest.mark.parametrize("cmd", ["git show HEAD:.env", "git show HEAD:settings.json", "git log -p HEAD:x"])
def test_round2_git_colon_posix_deny_only(cmd):  # N3 on the POSIX branch too
    assert bridge_api.voice_allowable("Bash", cmd, POSIX_CWD) is False


@pytest.mark.parametrize("cmd", ["rg --files", "git log -p", "git log -p -n 3", "git show --stat",
                                 "git commit -m \"fix: colon in a message is a value\""])
def test_round2_still_allowed(cmd):
    assert bridge_api.voice_allowable("Bash", cmd, CWD) is True


@pytest.mark.parametrize("path", [
    "pytest.toml", ".pytest.toml", ".pytest.ini", "pytest.ini", "eslint.config.js", "eslint.config.mjs",
    ".eslintrc", ".eslintrc.json", "vite.config.ts", "vitest.config.ts", "jest.config.js", "tsconfig.json",
    "tsconfig.build.json", "babel.config.js", ".babelrc", "Directory.Packages.props", "src/App.fsproj",
    "src/App.vbproj", "build/common.props", "build/x.targets", "obj/App.csproj.nuget.g.targets", "obj/x.cs",
    "bin/Debug/x.dll", ".npmrc", ".yarnrc", ".yarnrc.yml", "nuget.config", "NuGet.Config",
    "webpack.config.js", "postcss.config.cjs", "App.slnx", "args.rsp",
])
def test_round2_sensitive_writes_deny_only(path):
    assert bridge_api.voice_allowable("Write", path, CWD) is False


@pytest.mark.parametrize("path", ["C:/Users/me/x.txt", "C:\\Users\\x.txt", "c:x", "src/a:b", "D:/x"])
def test_round2_posix_branch_rejects_drive_and_colon(path):  # N4
    assert bridge_api.voice_allowable("Write", path, POSIX_CWD) is False
    assert bridge_api.voice_allowable("Bash", f"cat {path}", POSIX_CWD) is False


def test_round2_posix_cwd_with_colon_is_deny_only():
    assert bridge_api.voice_allowable("Write", "a.py", "/home/me:x/repo") is False


def test_round2_casefold_slice(monkeypatch):  # N6
    import ntpath as _nt
    monkeypatch.setattr(_nt, "normcase", lambda s: s.replace("/", "\\").lower())
    cwd = "C:/r/\u0130\u0130repo"
    for p in (".git/config", "x/.git/config", ".env", ".claude/settings.json"):
        assert bridge_api.voice_allowable("Write", p, cwd) is False, p


def test_round2_reviewer_probe_inputs():
    assert bridge_api.voice_allowable("Write", ".git/config", "C:/r/\u0130\u0130repo") is False
    assert bridge_api.voice_allowable("Bash", "HOME=stage git status", CWD) is False
    assert bridge_api.voice_allowable("Write", "obj/App.csproj.nuget.g.targets", CWD) is False


def _tree(tmp_path):
    root = tmp_path / "repo"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "a.py").write_text("a")
    (root / "src" / "pkg" / "b.py").write_text("b")
    (root / "dirty" / ".git").mkdir(parents=True)
    (root / "dirty" / "x.py").write_text("x")
    (root / "envy").mkdir()
    (root / "envy" / ".env").write_text("SECRET=1")
    (root / "a.txt").write_text("1")
    (root / "b.txt").write_text("2")
    return root


def test_round2_recursive_cp_needs_a_clean_real_subdir(tmp_path):
    root = _tree(tmp_path)
    cwd = str(root)
    assert bridge_api.voice_allowable("Bash", "cp -r src backup", cwd) is True
    assert bridge_api.voice_allowable("Bash", "cp -R src/pkg out/pkg", cwd) is True
    assert bridge_api.voice_allowable("Bash", "mv src/pkg src/pkg2", cwd) is True
    for cmd in ("cp -r dirty out", "cp -r envy out", "mv dirty out", "cp -r . out", "cp -r ./ out",
                f"cp -r {cwd} out", "cp -r missing out", "cp -r a.txt out"):
        assert bridge_api.voice_allowable("Bash", cmd, cwd) is False, cmd
    assert bridge_api.voice_allowable("Bash", "cp a.txt c.txt", cwd) is True  # plain file copy


def test_round2_recursive_cp_walk_cap(tmp_path, monkeypatch):
    root = _tree(tmp_path)
    monkeypatch.setattr(bridge_api, "WALK_CAP", 1)
    assert bridge_api.voice_allowable("Bash", "cp -r src backup", str(root)) is False


def test_round2_cp_symlink_in_tree_is_deny_only(tmp_path):
    root = _tree(tmp_path)
    try:
        (root / "src" / "link").symlink_to(root / "envy")
    except (OSError, NotImplementedError):
        pytest.skip("no symlink privilege")
    assert bridge_api.voice_allowable("Bash", "cp -r src backup", str(root)) is False


def test_round2_rg_and_diff_on_real_files(tmp_path):
    root = _tree(tmp_path)
    cwd = str(root)
    assert bridge_api.voice_allowable("Bash", "rg TODO src/a.py", cwd) is True
    assert bridge_api.voice_allowable("Bash", "rg -n TODO src/a.py src/pkg/b.py", cwd) is True
    assert bridge_api.voice_allowable("Bash", "diff -u a.txt b.txt", cwd) is True
    for cmd in ("rg TODO src", "rg TODO .", "rg TODO", "rg TODO envy/.env", "diff a.txt src", "diff . src",
                "diff -u envy/.env a.txt", "rg TODO missing.py"):
        assert bridge_api.voice_allowable("Bash", cmd, cwd) is False, cmd


APPROVED = ["mcp__github__get_issue", "mcp__github__list_pulls", "mcp__db__query_sql", "mcp__x__get_a__drop_b",
            "mcp__x__get_issue__drop_repo", "mcp__x__list_secrets"]


@pytest.mark.parametrize("tool", ["mcp__github__get_issue", "mcp__x__search_docs", "mcp__db__query_sql"])
def test_round2_mcp_default_is_deny_only(tool):
    assert bridge_api.voice_allowable(tool, "{}", CWD) is False


def test_round2_mcp_exact_allowlist():
    assert bridge_api.voice_allowable("mcp__github__get_issue", "{}", CWD, APPROVED) is True
    assert bridge_api.voice_allowable("mcp__github__list_pulls", "{}", CWD, APPROVED) is True
    assert bridge_api.voice_allowable("mcp__github__get_pull", "{}", CWD, APPROVED) is False   # not listed
    assert bridge_api.voice_allowable("mcp__github__get_issue", "{}", CWD, ["mcp__github__GET_issue"]) is False
    assert bridge_api.voice_allowable("mcp__github__get_issue", "{}", CWD, "mcp__github__get_issue") is False


@pytest.mark.parametrize("tool", ["mcp__x__get_a__drop_b", "mcp__x__get_issue__drop_repo", "mcp__x__list_secrets",
                                  "mcp__db__query_sql"])
def test_round2_mcp_listed_but_malformed_or_risky(tool):
    if tool == "mcp__db__query_sql":
        # listed by the owner on purpose: the exact allowlist is the decision (reviewer case shows default deny)
        assert bridge_api.voice_allowable(tool, "{}", CWD, APPROVED) is True
        assert bridge_api.voice_allowable(tool, "{}", CWD) is False
    else:
        assert bridge_api.voice_allowable(tool, "{}", CWD, APPROVED) is False


def _junction(link, target) -> None:
    """A Windows junction (no privilege needed); pytest.skip if it cannot be made."""
    if os.name != "nt":
        pytest.skip("junctions are Windows-only")
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    except Exception:  # noqa: BLE001
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        if r.returncode != 0 or not os.path.exists(link):
            pytest.skip("could not create a junction")


def _symlink_dir(link, target) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("no symlink privilege")


def _unlink_dir(link) -> None:
    try:
        os.rmdir(link)  # rmdir only: never a recursive delete through a junction
    except OSError:
        try:
            os.unlink(link)
        except OSError:
            pass


@pytest.fixture
def linked_repo(tmp_path, request):
    """repo/ with a.txt, src/a.py, and lnk -> outside/ (data.txt, no sensitive names), via junction or symlink."""
    kind = request.param
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.txt").write_text("secret-ish")
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("a")
    (repo / "a.txt").write_text("1")
    link = repo / "lnk"
    (_junction if kind == "junction" else _symlink_dir)(link, outside)
    yield repo, outside
    _unlink_dir(link)
    inner = repo / "src" / "inner"
    if os.path.lexists(inner):
        _unlink_dir(inner)


LINK_KINDS = ["junction", "symlink"]


@pytest.mark.parametrize("linked_repo", LINK_KINDS, indirect=True)
@pytest.mark.parametrize("cmd", ["cat lnk/data.txt", "rg s lnk/data.txt", "diff a.txt lnk/data.txt",
                                 "head -n 1 lnk/data.txt", "cp a.txt lnk/x.txt", "mv a.txt lnk", "ls lnk",
                                 "cp lnk/data.txt b.txt", "touch lnk/new.txt", "mkdir -p lnk/sub"])
def test_round3_link_reads_and_writes_leave_cwd(linked_repo, cmd):
    repo, _ = linked_repo
    assert bridge_api.voice_allowable("Bash", cmd, str(repo)) is False


@pytest.mark.parametrize("linked_repo", LINK_KINDS, indirect=True)
@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_round3_file_tool_through_link(linked_repo, tool):
    repo, _ = linked_repo
    assert bridge_api.voice_allowable(tool, "lnk/new.txt", str(repo)) is False
    assert bridge_api.voice_allowable(tool, "lnk/data.txt", str(repo)) is False
    assert bridge_api.voice_allowable(tool, "src/new.py", str(repo)) is True  # a normal path still works


@pytest.mark.parametrize("linked_repo", LINK_KINDS, indirect=True)
def test_round3_tree_with_inner_link_is_deny_only(linked_repo):
    repo, outside = linked_repo
    (_junction if os.name == "nt" else _symlink_dir)(repo / "src" / "inner", outside)
    assert bridge_api.voice_allowable("Bash", "cp -r src out", str(repo)) is False
    assert bridge_api.voice_allowable("Bash", "mv src src2", str(repo)) is False


@pytest.mark.parametrize("linked_repo", LINK_KINDS, indirect=True)
def test_round3_link_as_cwd_component_is_consistent(linked_repo):
    """A cwd reached through a link: paths below it are judged by the real cwd, so they still pass."""
    repo, outside = linked_repo
    assert bridge_api.voice_allowable("Write", "data2.txt", str(repo / "lnk")) is True


def test_round3_junction_to_sensitive_name_inside_cwd(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "config").write_text("[core]")
    _junction(repo / "gitlink", repo / ".git")
    try:
        assert bridge_api.voice_allowable("Write", "gitlink/config", str(repo)) is False
        assert bridge_api.voice_allowable("Bash", "cat gitlink/config", str(repo)) is False
    finally:
        _unlink_dir(repo / "gitlink")


@pytest.mark.parametrize("path", ["\\\\server\\share\\a", "~x", "a:b", "C:foo", "//server/share/a", "\\foo"])
def test_round3_path_ok_early_rejects_do_not_raise(path, caplog):  # N8
    assert bridge_api.path_ok(path, "C:/r/repo") is False
    assert bridge_api._resolve(path, "C:/r/repo") is None
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_round3_cp_mv_early_rejects_do_not_raise(caplog):  # N8 through _cp_mv_ok
    for cmd in ("cp -r C:foo x", "mv a:b x", "cp -r //server/share/a x"):
        assert bridge_api.shell_allowable(cmd, "C:/r/repo") is False
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_round3_walk_errors_are_deny_only(tmp_path, monkeypatch):  # N9
    root = _tree(tmp_path)
    real_walk = os.walk

    def walk(top, onerror=None, **kw):
        assert onerror is not None, "os.walk must be given an onerror handler"
        onerror(PermissionError(13, "denied", str(top)))
        yield from real_walk(top, onerror=onerror, **kw)

    monkeypatch.setattr(bridge_api.os, "walk", walk)
    assert bridge_api.voice_allowable("Bash", "cp -r src backup", str(root)) is False


def test_round3_unresolvable_is_deny_only(tmp_path, monkeypatch):
    root = _tree(tmp_path)

    def boom(*a, **k):
        raise OSError("cannot resolve")

    monkeypatch.setattr(bridge_api.os.path, "realpath", boom)
    assert bridge_api.voice_allowable("Write", "src/x.py", str(root)) is False
    assert bridge_api.voice_allowable("Bash", "cat src/a.py", str(root)) is False


N11_CMDS = ["cat lnk/../zzz.txt", "head lnk/../zzz.txt", "cp a.txt lnk/../x.txt", "mv a.txt lnk/../a.txt",
            "touch lnk/../new", "cat src/../a.txt", "touch src/../new", "ls src/..", "cp src/../a.txt b.txt"]


@pytest.mark.parametrize("linked_repo", LINK_KINDS, indirect=True)
@pytest.mark.parametrize("cmd", N11_CMDS)
def test_round4_dotdot_after_link_is_deny_only(linked_repo, cmd):
    repo, _ = linked_repo
    (repo.parent / "zzz.txt").write_text("OUTSIDE-PARENT")
    (repo / "zzz.txt").write_text("inside")
    assert bridge_api.voice_allowable("Bash", cmd, str(repo)) is False


@pytest.mark.parametrize("linked_repo", LINK_KINDS, indirect=True)
@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_round4_file_tool_dotdot_after_link(linked_repo, tool):
    repo, _ = linked_repo
    assert bridge_api.voice_allowable(tool, "lnk/../zzz.txt", str(repo)) is False


@pytest.mark.parametrize("cmd", N11_CMDS + ["cat a/../b.txt", "touch ./x/../y", "cp a.txt b/../c.txt"])
def test_round4_dotdot_plain_is_deny_only(cmd):
    assert bridge_api.voice_allowable("Bash", cmd, CWD) is False


@pytest.mark.parametrize("path", ["src/../x.py", "a/b/../../c.py", "C:/r/repo/src/../x.py", "..", "src\\..\\x.py"])
@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_round4_file_tool_dotdot_plain(tool, path):
    assert bridge_api.voice_allowable(tool, path, CWD) is False
    assert bridge_api.path_ok(path, CWD) is False


def test_round4_dots_in_names_still_fine():
    assert bridge_api.voice_allowable("Write", "src/a..b.py", NATIVE_CWD) is True
    assert bridge_api.voice_allowable("Write", "./src/x.py", NATIVE_CWD) is True


def test_round4_hardlinked_file_is_deny_only(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "plain.py").write_text("p")
    try:
        os.link(outside, repo / "hl.txt")
    except (OSError, NotImplementedError):
        pytest.skip("hardlinks not supported here")
    cwd = str(repo)
    for tool in ("Write", "Edit", "MultiEdit"):
        assert bridge_api.voice_allowable(tool, "hl.txt", cwd) is False
    for cmd in ("cat hl.txt", "head -n 1 hl.txt", "cp a.txt hl.txt", "cp hl.txt b.txt", "touch hl.txt",
                "rg x hl.txt", "diff hl.txt src/plain.py"):
        assert bridge_api.voice_allowable("Bash", cmd, cwd) is False, cmd
    assert bridge_api.voice_allowable("Bash", "cat src/plain.py", cwd) is True
    assert bridge_api.voice_allowable("Write", "src/plain.py", cwd) is True


def test_round4_hardlink_inside_a_copied_tree_is_deny_only(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("a")
    assert bridge_api.voice_allowable("Bash", "cp -r src out", str(repo)) is True
    try:
        os.link(outside, repo / "src" / "hl.txt")
    except (OSError, NotImplementedError):
        pytest.skip("hardlinks not supported here")
    assert bridge_api.voice_allowable("Bash", "cp -r src out", str(repo)) is False


def test_round4_stat_failure_is_deny_only(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("a")

    def boom(*a, **k):
        raise OSError("stat failed")

    monkeypatch.setattr(bridge_api.os, "stat", boom)
    assert bridge_api.voice_allowable("Write", "a.py", str(repo)) is False


# --- DragonOS: render literal copy, build_question shapes, lane_allowable, import hygiene -----------------


def test_render_matches_the_bridge():
    """Literal copies of the bridge's questions.tool_call_text output (Task 2 swaps in the real module)."""
    expected = (
        (("Bash", {"command": "git status", "description": "Check"}), "git status\n\n(Check)"),
        (("Write", {"file_path": "src/x.py", "content": "é\n"}), 'src/x.py\n{\n "content": "é\\n"\n}'),
        (("Edit", {"file_path": "a.py", "old_string": "a", "new_string": "b"}),
         'a.py\n{\n "old_string": "a",\n "new_string": "b"\n}'),
        (("MultiEdit", {"file_path": "a.py", "edits": [{"old_string": "a", "new_string": "b"}]}),
         'a.py\n{\n "edits": [\n  {\n   "old_string": "a",\n   "new_string": "b"\n  }\n ]\n}'),
        (("mcp__github__get_issue", {"n": 1}), '{\n "n": 1\n}'),
    )
    for (tool, ti), text in expected:
        assert bridge_api.render_tool_call(tool, ti) == text


def test_permission_options_are_canonical_allow_deny():
    """The build_question half of Dragon's route case: swapped labels never reach the TV."""
    q = lq()
    q["options"] = [{"id": "allow", "label": "Deny"}, {"id": "deny", "label": "Allow"}]
    built = bridge_api.build_question(q, {"cwd": CWD})
    assert built.options == [Option("allow", "Allow"), Option("deny", "Deny")]
    assert built.options == bridge_api.PERMISSION_OPTIONS and built.voice_approvable is True
    assert built.body == "" and built.artifact.kind == "code" and built.artifact.text == q["body"]
    assert built.source == "laptop" and built.item_class is None and built.kind == "permission"


def test_build_question_continue_and_ask_keep_their_options():
    for kind in ("continue", "ask"):
        q = lq(kind=kind, body="what next?")
        built = bridge_api.build_question(q)
        assert [(o.id, o.label) for o in built.options] == [(o["id"], o["label"]) for o in q["options"]]
        assert built.body == "what next?" and built.artifact.kind == "none" and built.kind == kind


def test_build_question_bad_shapes_raise_bad_request():
    for bad in ("x", {**lq(), "id": "bad id!"}, {**lq(), "source": "routine"}, {**lq(), "kind": "other"},
                {**lq(), "title": 5}, {**lq(), "body": "x" * (bridge_api.BODY_MAX + 1)},
                {**lq(), "options": [{"id": "a"}]}, {**lq(), "options": [{"id": str(i), "label": "x"}
                                                                       for i in range(bridge_api.OPTIONS_MAX + 1)]}):
        with pytest.raises(bridge_api.BadRequest):
            bridge_api.build_question(bad)


def test_constants_and_wait_s():
    assert (bridge_api.WAIT_CAP_S, bridge_api.DEFAULT_WAIT_S, bridge_api.DEFAULT_EXPIRES_S,
            bridge_api.MAX_EXPIRES_S) == (30, 25, 600, 3600)
    assert (bridge_api.MAX_OPEN_QUESTIONS, bridge_api.MAX_SESSIONS, bridge_api.MAX_INBOX,
            bridge_api.MAX_BODY_BYTES) == (20, 32, 50, 64 * 1024)
    assert (bridge_api.TITLE_MAX, bridge_api.BODY_MAX, bridge_api.OPTIONS_MAX, bridge_api.LABEL_MAX) == (
        200, 8000, 8, 120)
    assert bridge_api.KINDS == frozenset({"permission", "continue", "ask", "relay"})
    assert bridge_api.DENY_ONLY_OPTIONS == [Option("deny", "Deny")]
    assert bridge_api.KEYBOARD_HINT == 'Allow needs the keyboard; say "deny" to refuse.'
    assert bridge_api.FILE_TOOLS == frozenset({"Write", "Edit", "MultiEdit"})
    assert bridge_api.SHELL_TOOLS == frozenset({"Bash", "PowerShell"})
    assert bridge_api._ID.fullmatch("lq_abc123") and not bridge_api._ID.fullmatch("a b")
    assert [bridge_api.wait_s(x) for x in (None, "junk", "5", 99, -3)] == [25, 25, 5, 30, 0]


def test_lane_allowable_safe_bash_in_cwd(tmp_path):
    assert bridge_api.lane_allowable("Bash", {"command": "touch a.txt"}, str(tmp_path), exact=True) is True
    assert bridge_api.lane_allowable("Write", {"file_path": "a.txt", "content": "x"}, str(tmp_path),
                                     exact=True) is True


def test_lane_allowable_cut_input_is_deny_only(tmp_path):
    assert bridge_api.lane_allowable("Bash", {"command": "touch a.txt"}, str(tmp_path), exact=False) is False


def test_lane_allowable_deny_tools(tmp_path):
    assert bridge_api.lane_allowable("Bash", {"command": "touch a.txt"}, str(tmp_path), exact=True,
                                     deny_tools=("Bash",)) is False


def test_lane_allowable_mcp_and_bad_targets(tmp_path):
    cwd = str(tmp_path)
    tool = "mcp__github__get_issue"
    assert bridge_api.lane_allowable(tool, {"n": 1}, cwd, exact=True, mcp_tools=[tool]) is True
    assert bridge_api.lane_allowable(tool, {"n": 1}, cwd, exact=True) is False
    assert bridge_api.lane_allowable("Bash", {"command": 5}, cwd, exact=True) is False
    assert bridge_api.lane_allowable("Write", {}, cwd, exact=True) is False
    assert bridge_api.lane_allowable("Bash", "touch a.txt", cwd, exact=True) is False
    assert bridge_api.lane_allowable("PowerShell", {"command": "ls"}, cwd, exact=True) is False


def test_lane_allowable_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug")
    monkeypatch.setattr(bridge_api, "shell_allowable", boom)
    monkeypatch.setattr(bridge_api, "voice_allowable", boom)
    assert bridge_api.lane_allowable("Bash", {"command": "git status"}, CWD, exact=True) is False


def test_module_has_no_websockets_import():
    code = ("import sys, dragonos.bridge_api; "
            "bad = [m for m in sys.modules if m.split('.')[0] == 'websockets' or m.startswith('dragonos.desk')]; "
            "print(bad); sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_render_agrees_with_the_bridge_module():
    """The desk's renderer and the bridge's questions.tool_call_text produce the same text (the literals above
    pin both)."""
    from dragonos.bridge.questions import tool_call_text
    cases = (
        ("Bash", {"command": "git status", "description": "Check"}),
        ("Bash", {"command": "ls"}),
        ("PowerShell", {"command": "Get-ChildItem"}),
        ("Write", {"file_path": "src/x.py", "content": "\u00e9\n"}),
        ("Edit", {"file_path": "a.py", "old_string": "a", "new_string": "b"}),
        ("MultiEdit", {"file_path": "a.py", "edits": [{"old_string": "a", "new_string": "b"}]}),
        ("NotebookEdit", {"notebook_path": "n.ipynb", "new_source": "x"}),
        ("mcp__github__get_issue", {"n": 1}),
    )
    for tool, ti in cases:
        assert bridge_api.render_tool_call(tool, ti) == tool_call_text(tool, ti), tool
