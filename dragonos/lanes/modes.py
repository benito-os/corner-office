"""Permission modes of a session or lane and the PreToolUse hook that cards (or, in bypass, denies) the
calls the SDK's own mode would let through (spec G7, rulings R6-R8).

``decide`` is a best-effort reading of the tool call: a false ask is fine, a false pass on a listed call
is not. The hook reads the mode at call time, since a session's mode changes between turns.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import subprocess
from typing import Awaitable, Callable

# ghshim imports nothing from here (no cycle) and is light; gitshim imports this module, so it is imported where
# it is used (``_git_reason``).
from dragonos.gate import ghshim

SDK_MODE = {"auto": "auto", "ask": "default", "bypass": "bypassPermissions"}
SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})

BYPASS_GH_REASON = "needs a card: switch this session to auto for this step"
BYPASS_SUFFIX = "denied in bypass; " + BYPASS_GH_REASON

MONEY_CONFIG_CLASSES = ("money", "config")
GIT_TIMEOUT_S = 10
_MAX_DEPTH = 3          # nested wrappers and substitutions the hook follows

_RAW_TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')
_REDIRECT_RE = re.compile(r"^(?:\d*>[>|&]?|&>>?|<)")         # >, >>, >| (noclobber), >& (both streams)
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_DRIVE_REL_RE = re.compile(r"^[A-Za-z]:(?![\\/])")          # C:x, C:..\x, D: (that drive's own cwd)
_DRIVE_RELATIVE = "<drive-relative>"                     # resolve()'s mark for C:x: matches no folder or root
# A redirect operator inside a token: hi>/etc/x, a>>b, sort<x, *>C:\x, 2>&1>log (final review I-2).
_GLUED_REDIRECT_RE = re.compile(r"[0-9*&]?>[>|&]?|<")
_GITBASH_RE = re.compile(r"^/([A-Za-z])(?=/|$)")
_DOTDOT_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")
_HOME_PREFIXES = ("${home}", "$home", "$env:home", "$env:userprofile", "%userprofile%", "~")
_PWD_PREFIXES = ("${pwd}", "$pwd", "$env:pwd")
# A variable or command substitution the hook cannot resolve, used as a path: it asks (G7, fix round 1).
_UNRESOLVED_RE = re.compile(r"^(?:\$\{?[A-Za-z_]\w*\}?|\$env:[A-Za-z_]\w*|%[A-Za-z_]\w*%)[\\/]"
                            r"|^\$\(.*\)[\\/]|^[^\s/\\]*\)[\\/]")
# Any expansion: $name, ${...}, $1, $@, $env:NAME, $(...), %NAME% (two characters or more: not date's %H%M).
_EXPANSION_RE = re.compile(r"\$(?:[A-Za-z_{(0-9@*]|env:)|%[A-Za-z_][A-Za-z0-9_]+%", re.IGNORECASE)
_PRINT_WORDS = frozenset({"echo", "printf", "write-host", "write-output"})
_DEVICES = frozenset({"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/tty", "nul", "$null"})
_CD_WORDS = frozenset({"cd", "chdir", "pushd", "set-location", "sl", "push-location"})
# Prefix words skipped to find the real command, each with its flags that take a value (H1: ``sudo -u x``).
_PREFIXES: dict[str, frozenset[str]] = {
    "sudo": frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U", "-R", "--user", "--group",
                       "--chdir", "--host", "--prompt", "--role", "--type", "--command-timeout", "--other-user",
                       "--close-from"}),
    "doas": frozenset({"-u", "-C"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "exec": frozenset({"-a"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "ionice": frozenset({"-c", "-n", "-p", "--class", "--classdata", "--pid"}),
    **{w: frozenset() for w in ("command", "builtin", "nohup", "setsid", "&", "!", "if", "then", "else", "elif",
                                "do", "while", "until")},
}
_PREFIX_POSITIONALS = {"timeout": 1}                     # timeout DURATION cmd
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "ash"})
_PWSH = frozenset({"pwsh", "powershell"})
_PS_VALUED = ("executionpolicy", "windowstyle", "outputformat", "inputformat", "configurationname",
              "workingdirectory", "version", "psconsolefile", "settingsfile", "custompipename")
_PY_RE = re.compile(r"^(?:python[0-9.]*|py|pypy[0-9.]*)$")
# Interpreters whose single-dash flags carry inline code: name -> the flag letters that do.
_INLINE_LETTERS = {"perl": "eE", "ruby": "e", "php": "rBRE", "lua": "e"}
_VERSION_FLAGS = frozenset({"--version", "-v", "-V", "--help", "-h"})
_AWKS = frozenset({"awk", "gawk", "mawk", "nawk"})
# Commands that run code fed on their input (a heredoc or here-string is inline code, fix r1).
_INTERPRETERS = _SHELLS | _PWSH | frozenset({"cmd", "node", "nodejs", "bun", "deno"}) | frozenset(_INLINE_LETTERS)
_GH_RE = re.compile(r"\bgh(?:\.exe)?\s+(?:repo\s+(?:create|delete|edit|rename|archive|transfer)\b"
                    r"|pr\s+merge\b|release\b)", re.IGNORECASE)
GH_CREATE_REASON = "gh: " + ghshim.GH_CREATE_TEXT   # the gh table is the shim's (v0.13.2 Task 10)
# git global options that take the next word as their value.
_GIT_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
                             "--attr-source", "--super-prefix"})
_GIT_KNOWN = frozenset("""
add am annotate apply archive bisect blame branch bugreport bundle cat-file check-attr check-ignore check-mailmap
check-ref-format checkout checkout-index cherry cherry-pick citool clean clone column commit commit-graph
commit-tree config count-objects credential credential-manager describe diagnose diff diff-files diff-index
diff-tree difftool fast-export fast-import fetch fetch-pack filter-branch fmt-merge-msg for-each-ref for-each-repo
format-patch fsck gc get-tar-commit-id grep gui hash-object help hook index-pack init instaweb interpret-trailers
lfs log ls-files ls-remote ls-tree mailinfo mailsplit maintenance merge merge-base merge-file merge-index
merge-tree mergetool mktag mktree multi-pack-index mv notes pack-objects pack-redundant pack-refs patch-id prune
prune-packed pull push range-diff read-tree rebase reflog remote repack replace request-pull rerere reset restore
rev-list rev-parse revert rm send-email shortlog show show-branch show-index show-ref sparse-checkout stage stash
status stripspace submodule switch symbolic-ref tag unpack-file unpack-objects update-index update-ref
update-server-info var verify-commit verify-pack verify-tag version whatchanged worktree write-tree
""".split())
_GIT_KEY_SECTIONS = frozenset({"alias", "push", "credential", "url", "include", "includeif", "filter", "pager"})
_GIT_KEYS = frozenset({"core.hookspath", "core.sshcommand", "remote.pushdefault", "core.pager", "core.editor",
                       "core.fsmonitor", "core.gitproxy", "core.askpass", "sequence.editor", "diff.external",
                       "gpg.program", "gpg.ssh.defaultkeycommand"})
# (section, last part) pairs whose value is a command: merge.<x>.driver, gpg.<fmt>.program, difftool.<x>.cmd ...
_GIT_RUN_PAIRS = frozenset({("merge", "driver"), ("gpg", "program"), ("difftool", "cmd"), ("mergetool", "cmd"),
                            ("difftool", "path"), ("mergetool", "path"), ("trailer", "cmd")})
_GIT_REMOTE_KEYS = frozenset({"push", "url", "pushurl", "receivepack", "mirror"})
_GIT_CONFIG_VALUE_FLAGS = frozenset({"-f", "--file", "--blob", "--type", "--default", "--comment", "--value"})
_GIT_CONFIG_READ = frozenset({"--get", "--get-all", "--get-regexp", "--get-urlmatch", "-l", "--list",
                              "--get-color", "--get-colorbool"})
_GIT_CONFIG_WRITE = frozenset({"--add", "--unset", "--unset-all", "--replace-all", "--rename-section",
                               "--remove-section"})
_NET_RE = re.compile(r"\b(?:curl|wget|invoke-webrequest|invoke-restmethod|iwr|irm)\b|\bgh(?:\.exe)?\s+api\b",
                     re.IGNORECASE)
# --all and --branches push the default branch too. Any unique prefix counts (parse-options, R-H7); the hook
# counts every prefix of three characters or more, so an ambiguous one (git refuses it) is a card at worst.
_PUSH_LISTED_LONG = ("--force", "--force-with-lease", "--force-if-includes", "--delete", "--mirror", "--prune",
                     "--all", "--branches")

# v0.13.2 Task 9 (spec "What stays advisory", V-15).
# The tools a gated host's shims stand in for: a command word naming one of them by a path skips the shim.
_GATED_TOOLS = frozenset({"git", "gh", "git-receive-pack", "git-upload-pack"})
# Assignments that change what a shell or git reads or runs next.
_SHELL_ENV_RE = re.compile(r"^(?:GIT_EXEC_PATH|CDPATH|BASH_ENV|ENV)=")
_PS_SHELL_ENV_RE = re.compile(r"\$env:(?:GIT_EXEC_PATH|CDPATH|BASH_ENV|ENV)\s*=", re.IGNORECASE)
# On a gated host a PATH assignment can move the shims off PATH: same class as GIT_EXEC_PATH= (Task 10 ruling).
_PATH_ENV_RE = re.compile(r"^PATH=")
_PS_PATH_ENV_RE = re.compile(r"\$env:PATH\s*=(?!=)", re.IGNORECASE)

# v0.13.2 Task 10 (spec "What stays advisory", R-H5, V-14): a command that runs its arguments as another command.
# Any of these, a token starting ``Alias:``, or any command word outside ``READS_ARGS_AS_DATA`` asks when a later
# word (quoted strings split again) names ``_RUNNER_TARGETS``. Lower case; a MUST_PASS false ask adds a word to
# ``READS_ARGS_AS_DATA``, never removes a row.
RUNNER_WORDS = frozenset({"trap", "coproc", "flock", "script", "chrt", "taskset", "unshare", "nsenter", "setpriv",
                          "runuser", "su", "ssh", "tmux", "screen", "parallel", "strace", "ltrace", "set-alias",
                          "new-alias", "sal", "nal", "start-process", "saps", "start"})
READS_ARGS_AS_DATA = frozenset(w.lower() for w in (
    "echo", "printf", "grep", "rg", "cat", "less", "head", "tail", "man", "which", "type", "where", "Get-Command",
    "Write-Host", "Write-Output", "Select-String", "git", "gh"))
_RUNNER_TARGETS = frozenset({"git", "gh", "rm", "sh", "bash", "zsh", "dash", "pwsh", "powershell", "cmd"})
# final review I3: .NET process starts (CreateProcess appends .exe only: they reach the real git, not git.cmd).
_PS_PROCESS_START_RE = re.compile(r"\[(?:System\.)?Diagnostics\.Process(?:StartInfo)?\]|::Start\(", re.IGNORECASE)
# PowerShell automatic variables, matched as whole names ($_ and $_.x, never $_x or $args2: R-H4).
_PS_AUTOMATIC_RE = re.compile(r"^\$(?:_|psitem|true|false|null|args)(?![\w:])", re.IGNORECASE)
# PowerShell: a token whose & or . call operator is glued to the command ($g, 'x', "x", (x), {x}).
_PS_GLUED_CALL_RE = re.compile(r"^[&.](?=[$'\"({])")
_PS_RAW_TOKEN_RE = re.compile(r'[&.]?"[^"]*"|[&.]?\'[^\']*\'|\S+')
# Words after which a PowerShell "(" opens an expression, not an argument.
_PS_PAREN_KEYWORDS = frozenset({"if", "elseif", "while", "until", "for", "foreach", "switch", "return", "throw",
                                "param", "catch", "function", "filter", "trap", "do", "data", "exit"})
_DECLARE_WORDS = frozenset({"export", "declare", "typeset", "readonly", "local"})
# An unquoted brace expansion with a comma ({a,b}, {a,}); ${x,} is a case change, not one.
_BRACE_COMMA_RE = re.compile(r"(?<!\$)\{[^{}\s]*,[^{}\s]*\}")
_BRACE_TOOLS = frozenset({"git", "gh", "rm"})
_GLOB_CHARS = frozenset("?*[")
# PowerShell provider prefixes on a path: FileSystem::C:\x is C:\x.
_PROVIDER_RE = re.compile(r"^(?:microsoft\.powershell\.core\\)?filesystem::", re.IGNORECASE)
# Win32 long-path and device prefixes (T4): \\?\C:\x and \\.\C:\x are C:\x, \\?\UNC\h\s is \\h\s.
_LONG_PREFIX_RE = re.compile(r"^[\\/]{2}[?.][\\/]")
# Redirect operators that write: >, >>, >|, 2>, &>, &>>, *>, >&
_WRITE_REDIRECT_RE = re.compile(r"^(?:[0-9]*|&|\*)>(?:>|\|)?$|^[0-9]*>&$")
_GLUED_WRITE_RE = re.compile(r"[0-9*&]?>[>|&]?([^<>]*)")
_TEE_LIKE = frozenset({"tee", "set-content", "add-content", "out-file", "sc", "ac"})
_COPY_LIKE = frozenset({"cp", "mv", "copy-item", "move-item", "cpi", "mi", "copy", "move"})
_SETTINGS_FILES = frozenset({"settings.json", "settings.local.json"})
_ANSI_SIMPLE = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
                "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}

BranchOf = Callable[[str], "str | None"]


# ---- git lookups (R8) ------------------------------------------------------------------------------

def _git_out(cwd: str, *args: str) -> str | None:
    try:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    out = p.stdout.strip()
    return out if p.returncode == 0 and out else None


def origin_head_branch(cwd: str) -> str | None:
    """The default branch by ``origin/HEAD`` (R8); None when unknown (which counts as default)."""
    ref = _git_out(cwd, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
    return ref[len("refs/remotes/origin/"):] if ref and ref.startswith("refs/remotes/origin/") else None


def current_branch(cwd: str) -> str | None:
    """The checked-out branch's short name; None when detached or not a repo."""
    return _git_out(cwd, "symbolic-ref", "--short", "-q", "HEAD")


# ---- paths -----------------------------------------------------------------------------------------

def _norm(p: str, windows: bool) -> str:
    p = p.replace("\\", "/")
    if windows:
        p = _GITBASH_RE.sub(lambda m: m.group(1) + ":", p)
    p = posixpath.normpath(p) if p else p
    if p.startswith("//") and not windows:
        p = "/" + p.lstrip("/")                           # posixpath keeps a leading "//"
    return p.lower() if windows or _DRIVE_RE.match(p) else p


def _is_abs(p: str) -> bool:
    return p.startswith("/") or bool(_DRIVE_RE.match(p))


def _real(p: str, windows: bool) -> str:
    """The host's realpath of a normalised absolute path (S-14): a symlink or junction is followed, so a link
    inside the folder that points out resolves outside it. A missing path resolves its nearest existing parent
    and keeps the rest (``os.path.realpath``, not strict). Only a path of the host's own kind goes to the
    file system: a drive path on Windows (never a UNC or device path), a ``/`` path on POSIX; anything else,
    and a path the host cannot resolve, stays as given (lexical)."""
    nt = os.name == "nt"
    if windows != nt or not (_DRIVE_RE.match(p) if nt else p.startswith("/") and not p.startswith("//")):
        return p
    try:
        r = os.path.realpath(p)
    except (OSError, ValueError):
        return p
    if nt and not _DRIVE_RE.match(r) and not (r.startswith("\\\\") and r[2:3] not in ("?", ".")):
        return p                                         # a device (nul, con) or a long-path form: lexical
    return _norm(r, windows)


class _Paths:
    """The session folder plus the extra roots, normalised and realpath'd once (S-14: paths are compared after
    realpath on the host, H1/G7)."""

    def __init__(self, folder: str, roots: list[str]):
        self.windows = bool(_DRIVE_RE.match(folder.replace("\\", "/")))
        self.folder = _real(_norm(folder, self.windows), self.windows)
        self.bases = [self.folder] + [_real(_norm(r, self.windows), self.windows) for r in roots if r]
        self.home = _real(_norm(os.path.expanduser("~"), self.windows), self.windows)

    def resolve(self, tok: str, cwd: str) -> str:
        """The realpath of ``tok`` taken from ``cwd`` (lexical ``..`` first, as the shell sees the text). A
        ``\\\\?\\`` or ``\\\\.\\`` prefix before a drive or ``UNC\\`` path is stripped first (T4)."""
        tok = _strip_long_prefix(tok)
        low = tok.lower()
        for prefix in _PWD_PREFIXES:
            if low.startswith(prefix) and (len(tok) == len(prefix) or tok[len(prefix)] in "/\\"):
                return self._real(cwd + "/" + tok[len(prefix):].lstrip("/\\"))
        for prefix in _HOME_PREFIXES:
            if low.startswith(prefix):
                rest = tok[len(prefix):]
                if prefix == "~" and rest and rest[0] not in "/\\":
                    return _norm("/~" + rest, self.windows)        # ~user: someone's home, never inside
                return self._real(self.home + "/" + rest.lstrip("/\\"))
        if _DRIVE_REL_RE.match(tok):
            # C:x is relative to that drive's own current folder, which the hook cannot know: never inside
            # (final review I-2; it fails safe as an ask).
            return _DRIVE_RELATIVE + _norm(tok, True)
        if self.windows and tok.startswith("\\") and not tok.startswith("\\\\"):
            tok = self.folder[:2] + tok                     # \x is the root of the current (the folder's) drive
        p = _norm(tok, self.windows)
        return self._real(p if _is_abs(p) else cwd + "/" + p)

    def under(self, cwd: str, name: str) -> str:
        """The realpath of a plain relative ``name`` (no root, home or ``..``) joined to ``cwd``."""
        return self._real(cwd + "/" + name)

    def _real(self, p: str) -> str:
        return _real(_norm(p, self.windows), self.windows)

    def inside(self, p: str) -> bool:
        return any(p == b or p.startswith(b.rstrip("/") + "/") for b in self.bases)


def _strip_long_prefix(tok: str) -> str:
    """``\\\\?\\C:\\x`` and ``\\\\.\\C:\\x`` are ``C:\\x``; ``\\\\?\\UNC\\h\\s`` is ``\\\\h\\s`` (T4). Any other device
    form (``\\\\.\\pipe\\x``) stays as given: it is never inside."""
    if not _LONG_PREFIX_RE.match(tok):
        return tok
    rest = tok[4:]
    if rest[:4].lower() in ("unc\\", "unc/"):
        return "\\\\" + rest[4:]
    return rest if _DRIVE_RE.match(rest) else tok


def _protected(p: str) -> bool:
    """A resolved path a write must card even inside the folder (R-H2, R-H6): anything under (or named) a
    ``.git`` directory, and the project settings the CLI loads at any depth (``.claude/settings.json``,
    ``.claude/settings.local.json``, ``.mcp.json``)."""
    parts = p.lower().rstrip("/").split("/")
    return (".git" in parts or parts[-1] == ".mcp.json"
            or (len(parts) >= 2 and parts[-2] == ".claude" and parts[-1] in _SETTINGS_FILES))


def _pathlike(tok: str, posix: bool = True) -> bool:
    """A token the hook reads as a path. In PowerShell and cmd text a single leading backslash (the root of the
    current drive) and a drive-relative ``C:x`` / ``D:`` are paths too (final review I-2); in POSIX text a
    backslash escapes."""
    low = tok.lower()
    return (tok.startswith(("/", "\\\\")) or bool(_DRIVE_RE.match(tok)) or low.startswith(_HOME_PREFIXES)
            or low.startswith(_PWD_PREFIXES)
            or bool(_DOTDOT_RE.search(tok)) or tok == ".."
            or (not posix and (tok.startswith("\\") or bool(_DRIVE_REL_RE.match(tok)))))


def _resolvable_var(tok: str, posix: bool = True) -> bool:
    """A home or cwd variable followed by nothing or a separator, with no other expansion after it
    (``$PWD)/x`` and ``$HOME/$X`` are not one)."""
    low = tok.lower()
    for p in ("${home}", "$home", "$env:home", "$env:userprofile", "%userprofile%") + _PWD_PREFIXES:
        if low.startswith(p) and (len(low) == len(p) or low[len(p)] in "/\\"):
            return not _has_expansion(tok[len(p):], posix)
    return False


def _has_expansion(tok: str, posix: bool) -> bool:
    """Any variable, parameter or command substitution in ``tok`` (a backtick only in POSIX text, where
    it substitutes; in PowerShell it escapes)."""
    return bool(_EXPANSION_RE.search(tok)) or (posix and "`" in tok)


def _expansion_passes(c: str, head: str, seg: str, posix: bool) -> bool:
    """An argument with an expansion the hook cannot resolve that still passes: a quoted text with spaces
    (a message; only a leading substitution used as a path asks), a PowerShell automatic variable, or an
    argument of a print command in a segment with no redirection."""
    if any(ch.isspace() for ch in c):
        return not _UNRESOLVED_RE.search(c)
    if not posix and _PS_AUTOMATIC_RE.match(c):
        return True
    return head in _PRINT_WORDS and ">" not in seg


def _candidates(tok: str, posix: bool = True) -> list[str]:
    """A token and, for ``--opt=value``, its value; redirections stripped. Final review I-2: a token with no
    whitespace (a quoted message keeps its ``>``) is split on the redirect operators glued to it (``hi>/etc/x``,
    ``*>C:\\x``) and each side is checked; a short option glued to a path (``-o/x``, ``-C/etc``) and, in
    PowerShell and cmd, a ``-Param:value`` give their value when it is path-like."""
    tok = _REDIRECT_RE.sub("", tok)
    parts = [tok]
    if tok and not any(ch.isspace() for ch in tok) and _GLUED_REDIRECT_RE.search(tok):
        parts = _GLUED_REDIRECT_RE.split(tok)
    out: list[str] = []
    for t in parts:
        if not posix:
            t = _PROVIDER_RE.sub("", t)                   # FileSystem::C:\x is C:\x (R-H4)
        if not t:
            continue
        out.append(t)
        if "=" in t:
            out.append(t.split("=", 1)[1])
        if t.startswith("-") and not t.startswith("--") and len(t) > 2 and _pathlike(t[2:], posix):
            out.append(t[2:])
        if not posix and t.startswith("-") and ":" in t:
            value = _PROVIDER_RE.sub("", _strip_quotes(t.split(":", 1)[1]))   # -Path:"C:\x" keeps its quotes
            if _pathlike(value, posix):
                out.append(value)
    return [t for t in out if t]


# ---- shell -----------------------------------------------------------------------------------------

def _strip_quotes(t: str) -> str:
    return t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t


def _raw_tokens(seg: str) -> list[str]:
    return [_strip_quotes(t) for t in _RAW_TOKEN_RE.findall(seg)]


_PS_ESCAPES = {"0": "\0", "a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}


def _ps_unescape(t: str) -> str:
    """A PowerShell token as the word PowerShell builds from it (R-H4, review fix 1): quotes anywhere in it removed
    (``feat:"ma`u{69}n"`` is ``feat:main``), single-quoted text literal (``''`` is ``'``), and outside single
    quotes the backtick escapes resolved: ``\\`u{hex}``, ``\\`0 \\`a \\`b \\`e \\`f \\`n \\`r \\`t \\`v`` decoded, any
    other ``\\`x`` is ``x`` (``g`it`` is ``git``)."""
    if "`" not in t and "'" not in t and '"' not in t:
        return t
    out: list[str] = []
    quote, i, n = "", 0, len(t)
    while i < n:
        ch = t[i]
        if quote == "'":
            if ch == "'" and t[i + 1:i + 2] == "'":
                out.append("'")
                i += 2
                continue
            if ch == "'":
                quote = ""
            else:
                out.append(ch)
            i += 1
            continue
        if ch == "`" and i + 1 < n:
            e = t[i + 1]
            m = re.match(r"u\{([0-9A-Fa-f]{1,6})\}", t[i + 1:])
            if m:
                code = int(m.group(1), 16)
                out.append(chr(code) if code <= 0x10FFFF else "�")
                i += 1 + len(m.group(0))
                continue
            out.append(_PS_ESCAPES.get(e, e))
            i += 2
            continue
        if ch == "`":
            i += 1
            continue
        if ch == '"':
            quote = "" if quote == '"' else '"'
        elif ch == "'" and not quote:
            quote = "'"
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _ps_tokens(seg: str, unescape: bool = True) -> list[str]:
    """PowerShell tokens: the word PowerShell builds (``_ps_unescape``; with ``unescape`` false only a surrounding
    quote pair is stripped), and a call operator glued to its command split off (``&$g`` is ``& $g``, ``.'x'`` is
    ``& x``: R-H4)."""
    out: list[str] = []
    for t in _PS_RAW_TOKEN_RE.findall(seg):
        if _PS_GLUED_CALL_RE.match(t):
            out.append("&")
            t = t[1:]
        out.append(_ps_unescape(t) if unescape else _strip_quotes(t))
    return out


_PS_ASSIGN_TARGET_RE = re.compile(r"^(?:\[[^\]]*\])*\$(?:\{[^}]*\}|[A-Za-z_][\w:]*)$")
_PS_ASSIGN_GLUED_RE = re.compile(r"^(?:\[[^\]]*\])*\$[A-Za-z_][\w:]*[-+*/]?=(?!=)(.+)$")
_PS_ASSIGN_OPS = frozenset({"=", "+=", "-=", "*=", "/="})


def _ps_strip_assign(tokens: list[str]) -> list[str]:
    """PowerShell tokens without a leading assignment (``$x = git ...``, ``[string]$x = ...``, ``$x=git ...``):
    the command on the right is what runs (review fix 2)."""
    while tokens:
        if len(tokens) >= 2 and _PS_ASSIGN_TARGET_RE.match(tokens[0]) and tokens[1] in _PS_ASSIGN_OPS:
            tokens = tokens[2:]
            continue
        m = _PS_ASSIGN_GLUED_RE.match(tokens[0])
        if m:
            tokens = [m.group(1)] + tokens[1:]
            continue
        break
    return tokens


def _tokens(seg: str, posix: bool, dialect: str | None = None) -> tuple[list[str], list[str]]:
    """(structural tokens, raw tokens). POSIX text goes through ``shlex`` (raw on a parse failure); the raw
    split also keeps Windows backslash paths that ``shlex`` would eat, so both are path-checked. PowerShell text
    (``dialect`` ``ps``) is read by ``_ps_tokens``: the structural tokens with backticks resolved, the raw ones
    as written (both are path-checked, so a backtick never makes a path pass that asked before)."""
    if dialect == "ps":
        return _ps_tokens(seg), _ps_tokens(seg, unescape=False)
    raw = _raw_tokens(seg)
    if not posix:
        return raw, raw
    try:
        return shlex.split(seg, posix=True), raw
    except ValueError:
        return raw, raw


_OPENERS = ("$(", "<(", ">(", "${")


def _block_end(cmd: str, i: int, open_ch: str, close_ch: str) -> int:
    """The index just past the closer of the block whose body starts at ``i`` (balanced; quotes not tracked;
    an unclosed block runs to the end)."""
    level = 1
    while i < len(cmd) and level:
        level += {open_ch: 1, close_ch: -1}.get(cmd[i], 0)
        i += 1
    return i


def _brace_word(cmd: str, i: int) -> bool:
    """A POSIX ``{`` or ``}`` that is a group word (not ``{a,b}`` brace expansion or ``find -exec ... {}``)."""
    prev = cmd[i - 1] if i else " "
    nxt = cmd[i + 1] if i + 1 < len(cmd) else " "
    if cmd[i] == "{":
        return prev in " \t\n;&|()" and nxt in " \t\n"
    return prev in " \t\n;&" and nxt in " \t\n;&|)"


def _segments(cmd: str, posix: bool, dialect: str | None = None) -> list[str]:
    """``cmd`` split outside quotes on newline, ``;``, ``&&``, ``||``, ``|``, a single ``&`` (POSIX and cmd; in
    PowerShell ``&`` calls), subshell ``(``/``)`` and group ``{``/``}`` (H1), so a wrapper's quoted ``-c`` string
    stays one segment. A backslash escapes in POSIX text, a backtick in PowerShell, a caret in cmd. The bodies of
    ``$( )``, ``<( )``, ``>( )`` and ``${ }`` stay whole (they are checked as commands of their own)."""
    dialect = dialect or ("bash" if posix else "ps")
    esc = {"bash": "\\", "ps": "`", "cmd": "^"}[dialect]
    quotes = '"' if dialect == "cmd" else "\"'"
    out: list[str] = []
    cur: list[str] = []
    quote, i, n = "", 0, len(cmd)

    def cut() -> None:
        out.append("".join(cur))
        cur.clear()

    while i < n:
        ch = cmd[i]
        if ch == esc and quote != "'" and i + 1 < n:
            cur.append(cmd[i:i + 2])
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = ""
            cur.append(ch)
            i += 1
            continue
        if ch in quotes:
            quote = ch
        elif cmd.startswith(_OPENERS, i):
            j = _block_end(cmd, i + 2, cmd[i + 1], "}" if cmd[i + 1] == "{" else ")")
            cur.append(cmd[i:j])
            i = j
            continue
        elif cmd.startswith(("&&", "||"), i):
            cut()
            i += 2
            continue
        elif ch == "|" and dialect == "bash" and cur and cur[-1] == ">":
            cur.append(ch)                                   # >| (noclobber override) is a redirect, not a pipe
            i += 1
            continue
        elif ch in ";\n|()":
            cut()
            i += 1
            continue
        elif ch == "&" and dialect != "ps":
            prev = cmd[i - 1] if i else ""
            nxt = cmd[i + 1] if i + 1 < n else ""
            if prev not in ("<", ">") and nxt != ">":            # not 2>&1, >&2, &>file
                cut()
                i += 1
                continue
        elif ch in "{}" and (dialect != "bash" or _brace_word(cmd, i)):
            cut()
            i += 1
            continue
        cur.append(ch)
        i += 1
    cut()
    return [seg for seg in out if seg.strip()]


def _cmd_name(word: str) -> str:
    """A command word's name: its last path part, lower case, without ``.exe``."""
    base = re.split(r"[\\/]", word)[-1].lower()
    return base[:-4] if base.endswith(".exe") else base


def _ansi_c_body(cmd: str, j: int) -> tuple[str, int]:
    """The decoded text of a ``$'...'`` body starting at ``j`` and the index past its closing quote (bash
    ANSI-C quoting: ``\\xHH``, ``\\NNN``, ``\\uHHHH``, ``\\UHHHHHHHH``, ``\\cX``, ``\\n`` and friends; a NUL ends
    the word, as in bash)."""
    n, buf = len(cmd), []
    while j < n and cmd[j] != "'":
        c = cmd[j]
        if c != "\\" or j + 1 >= n:
            buf.append(c)
            j += 1
            continue
        e = cmd[j + 1]
        if e in _ANSI_SIMPLE:
            buf.append(_ANSI_SIMPLE[e])
            j += 2
        elif e in "xuU":
            m = re.match(r"[0-9a-fA-F]{1,%d}" % {"x": 2, "u": 4, "U": 8}[e], cmd[j + 2:])
            if m:
                code = int(m.group(), 16)
                buf.append(chr(code) if code <= 0x10FFFF else "�")
                j += 2 + len(m.group())
            else:
                buf.append("\\" + e)
                j += 2
        elif e in "01234567":
            m = re.match(r"[0-7]{1,3}", cmd[j + 1:])
            buf.append(chr(int(m.group(), 8) & 0xFF))            # type: ignore[union-attr]
            j += 1 + len(m.group())                              # type: ignore[union-attr]
        elif e == "c" and j + 2 < n:
            buf.append(chr(ord(cmd[j + 2]) & 0x1F))
            j += 3
        else:
            buf.append("\\" + e)
            j += 2
    return "".join(buf).split("\0", 1)[0], j + 1


def _decode_ansi_c(cmd: str) -> str:
    """``cmd`` with every unquoted ``$'...'`` replaced by its decoded text, single-quoted (V-15): the git table,
    the path checks and every other rule then see the word bash runs (``$'\\x6dain'`` is ``main``). Inside
    double quotes ``$'`` is literal and stays."""
    if "$'" not in cmd:
        return cmd
    out: list[str] = []
    quote, i, n = "", 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\\" and quote != "'" and i + 1 < n:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if quote:
            quote = "" if ch == quote else quote
            out.append(ch)
            i += 1
            continue
        if cmd.startswith("$'", i):
            text, i = _ansi_c_body(cmd, i + 2)
            out.append(shlex.quote(text))
            continue
        if ch in "\"'":
            quote = ch
        out.append(ch)
        i += 1
    return "".join(out)


def _mask_quoted(seg: str) -> str:
    """POSIX ``seg`` with every quoted or backslash-escaped character replaced by ``_`` (the quotes kept): what
    is left is the text bash expands (brace expansion, V-15)."""
    out: list[str] = []
    quote, i, n = "", 0, len(seg)
    while i < n:
        ch = seg[i]
        if ch == "\\" and quote != "'" and i + 1 < n:
            out.append("__")
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = ""
                out.append(ch)
            else:
                out.append("_")
            i += 1
            continue
        if ch in "\"'":
            quote = ch
        out.append(ch)
        i += 1
    return "".join(out)


def _write_targets(tokens: list[str], cw: list[str]) -> list[str]:
    """The words of a segment a command writes to, as the hook reads them (R-H2, R-H6): redirect targets
    (``> x``, ``>>x``, ``2>&1>x``, ``*> x``), ``tee``/``Set-Content``/``Add-Content``/``Out-File`` arguments,
    and the destination of ``cp``/``mv``/``Copy-Item``/``Move-Item`` (the last positional, ``-t``,
    ``--target-directory``, ``-Destination``). A false target is a false ask, never a false pass."""
    out: list[str] = []
    for k, t in enumerate(tokens):
        if not t or any(ch.isspace() for ch in t):
            continue
        if _WRITE_REDIRECT_RE.match(t):
            if k + 1 < len(tokens):
                out.append(tokens[k + 1])
            continue
        for m in _GLUED_WRITE_RE.finditer(t):
            tgt = m.group(1)
            if tgt and not re.fullmatch(r"\d+|-", tgt):          # 2>&1, >&- are fd moves
                out.append(tgt)
    if not cw:
        return out
    name, args = _cmd_name(cw[0]), cw[1:]
    if name in _TEE_LIKE:
        for a in args:
            if not a.startswith("-"):
                out.append(a)
            elif ":" in a:
                out.append(_strip_quotes(a.split(":", 1)[1]))
    elif name in _COPY_LIKE:
        pos: list[str] = []
        j = 0
        while j < len(args):
            a, low = args[j], args[j].lower()
            if low in ("-t", "--target-directory") or (len(low) >= 3 and "-destination".startswith(low)):
                if j + 1 < len(args):
                    out.append(args[j + 1])
                j += 2
                continue
            if low.startswith("--target-directory=") or (low.startswith("-t") and not low.startswith("--")
                                                         and len(a) > 2 and name in ("cp", "mv")):
                out.append(a.split("=", 1)[1] if "=" in a else a[2:])
            elif low.startswith("-destination:") or low.startswith("-d") and ":" in a:
                out.append(_strip_quotes(a.split(":", 1)[1]))
            elif not a.startswith("-"):
                pos.append(a)
            j += 1
        if len(pos) >= 2:
            out.append(pos[-1])
    return out


def _strip_prefixes(tokens: list[str]) -> tuple[list[str], str | None, bool, list[str]]:
    """(the tokens from the real command word on, an inline-code form met on the way, whether a ``&`` call
    operator was stripped, the ``VAR=value`` assignments met on the way). Skips ``VAR=value`` (kept: M-2, they
    are the command's env), ``sudo``/``env``/``nice``/... with their flags and the flags' values (``sudo -u
    root``), and shell keywords (``if``, ``do``, ``!``)."""
    i, inline, called = 0, None, False
    assigns: list[str] = []
    while i < len(tokens):
        t = tokens[i]
        if re.match(r"^[A-Za-z_]\w*=", t):
            assigns.append(t)
            i += 1
            continue
        name = _cmd_name(t)
        if name not in _PREFIXES:
            break
        called = called or t == "&"
        valued, need_pos = _PREFIXES[name], _PREFIX_POSITIONALS.get(name, 0)
        i += 1
        while i < len(tokens):
            a = tokens[i]
            if a == "--":
                i += 1
                break
            if a.startswith("-") and len(a) > 1:
                if name == "env" and (a in ("-S", "--split-string") or a.startswith(("-S", "--split-string="))):
                    inline = inline or "env -S"
                if a in valued or (not a.startswith("--") and len(a) > 2 and "-" + a[-1] in valued):
                    i += 2                                    # -u root, -iu root
                else:
                    i += 1
                continue
            if name == "env" and re.match(r"^[A-Za-z_]\w*=", a):
                assigns.append(a)
                i += 1
                continue
            if need_pos:
                need_pos -= 1
                i += 1
                continue
            break
    return tokens[i:], inline, called, assigns


def _command_words(tokens: list[str]) -> list[str]:
    """Tokens past ``sudo``/``env``/``VAR=value``/keyword prefixes."""
    return _strip_prefixes(tokens)[0]


def _wrapper(name: str, args: list[str], dialect: str) -> tuple[str, str, str] | None:
    """A command that runs other code: ``("run", inner text, inner dialect)`` when the hook can read the code
    (``bash -c``, ``pwsh -Command``, ``cmd /c``), ``("ask", form, "")`` when it cannot (encoded PowerShell,
    inline interpreter code, ``eval``, ``xargs``, a shell reading its input), else None (H1, H-R3). ``find
    -exec`` and ``watch`` run their inner command as ``("run", ...)`` too; their own arguments stay path-checked."""
    if (name in _INTERPRETERS or _PY_RE.match(name)) and any(a.startswith("<<") for a in args):
        return "ask", f"{name} reading its input (a heredoc or here-string)", ""
    if name == "busybox":
        return _wrapper(_cmd_name(args[0]), args[1:], dialect) if args else None
    if name == "find":
        inner: list[str] = []
        j = 0
        while j < len(args):
            if args[j] in ("-exec", "-execdir", "-ok", "-okdir"):
                k = j + 1
                while k < len(args) and args[k] not in (";", "\\;", "+"):
                    k += 1
                inner.append(shlex.join(args[j + 1:k]))
                j = k
            j += 1
        return ("run", "\n".join(inner), "bash") if inner else None
    if name == "watch":
        j = 0
        while j < len(args) and args[j].startswith("-"):
            j += 2 if args[j] in ("-n", "--interval") else 1
        return ("run", " ".join(args[j:]), "bash") if j < len(args) else None
    if name == "deno":
        return ("ask", "deno eval", "") if args[:1] == ["eval"] else None
    if name in _AWKS:
        j = 0
        while j < len(args):
            a = args[j]
            if a in ("-f", "--file"):
                return None                                   # a program file: path-checked as an argument
            if a in ("-v", "-F", "--assign", "--field-separator"):
                j += 2
                continue
            if not a.startswith("-") or a == "--":
                prog = args[j + 1] if a == "--" and j + 1 < len(args) else a
                return ("ask", f"{name} system()", "") if re.search(r"\bsystem\s*\(", prog) else None
            j += 1
        return None
    if name in _SHELLS:
        j = 0
        while j < len(args):
            a = args[j]
            if re.match(r"^-[A-Za-z]*c[A-Za-z]*$", a):
                return "run", args[j + 1] if j + 1 < len(args) else "", "bash"
            if a in ("-o", "+o", "-O", "+O"):
                j += 2
                continue
            if a == "-s":
                return "ask", f"{name} -s", ""
            if not a.startswith(("-", "+")):
                return None                                   # a script file: path-checked as an argument
            j += 1
        if any(a in _VERSION_FLAGS for a in args):
            return None
        return "ask", f"{name} reading its input", ""
    if name in _PWSH:
        j = 0
        while j < len(args):
            a = args[j]
            if not a.startswith(("-", "/")):
                # powershell.exe takes a bare command line as -Command; pwsh takes it as -File
                return ("run", " ".join(args[j:]), "ps") if name == "powershell" else None
            p = a.lstrip("-/").lower()
            if p in ("c", "cwa", "commandwithargs") or (len(p) >= 3 and "command".startswith(p)):
                rest = args[j + 1:]
                if rest[:1] == ["-"]:
                    return "ask", f"{name} -Command - (its input)", ""
                return "run", " ".join(rest), "ps"
            if p in ("e", "ec", "ea", "encodedarguments") or (len(p) >= 2 and "encodedcommand".startswith(p)):
                return "ask", f"{name} {a}", ""
            if p == "f" or (len(p) >= 2 and "file".startswith(p)):
                return None                                   # a script file: path-checked as an argument
            if p in ("ex", "ep", "w", "o", "of", "if", "v", "wd", "wo") or (
                    len(p) >= 3 and any(full.startswith(p) for full in _PS_VALUED)):
                j += 2
                continue
            j += 1
        return None
    if name == "cmd":
        for j, a in enumerate(args):
            if a.lower() in ("/c", "/k", "/r"):
                return "run", " ".join(args[j + 1:]), "cmd"
        return "ask", "cmd reading its input", ""
    if name in ("eval", "invoke-expression", "iex"):
        return "ask", name, ""
    if name == "xargs":
        return "ask", "xargs", ""
    if _PY_RE.match(name):
        j = 0
        while j < len(args):
            a = args[j]
            if a == "-":
                return "ask", f"{name} -", ""
            if a == "-m" or not a.startswith("-"):
                return None
            if a in ("-W", "-X"):
                j += 2
                continue
            if not a.startswith("--") and re.match(r"^-[bBdEhiIOPqsSuvVRx]*c", a):
                return "ask", f"{name} -c", ""
            j += 1
        return None if any(a in _VERSION_FLAGS for a in args) else ("ask", f"{name} reading its input", "")
    if name in ("node", "nodejs", "bun"):
        j = 0
        while j < len(args):
            a = args[j]
            if a in ("-e", "--eval", "-p", "--print", "-pe") or a.startswith(("--eval=", "--print=")):
                return "ask", f"{name} {a.split('=', 1)[0]}", ""
            if a == "-":
                return "ask", f"{name} -", ""
            if a in ("-r", "--require", "--import", "--loader", "-C", "--conditions", "--input-type"):
                j += 2
                continue
            if not a.startswith("-"):
                return None
            j += 1
        return None if any(a in _VERSION_FLAGS for a in args) else ("ask", f"{name} reading its input", "")
    if name in _INLINE_LETTERS:
        letters = _INLINE_LETTERS[name]
        j = 0
        while j < len(args):
            a = args[j]
            if a == "--" or not a.startswith("-") or a == "-":
                return ("ask", f"{name} -", "") if a == "-" else None
            flag = a[1:]
            if a in ("-I", "-r", "-C"):                   # a value follows
                j += 2
                continue
            if not a.startswith("--") and flag[:1] not in ("M", "m", "I", "r", "x") and set(flag) & set(letters):
                return "ask", f"{name} {a}", ""
            j += 1
        return None if any(a in _VERSION_FLAGS for a in args) else ("ask", f"{name} reading its input", "")
    return None


def _gh_reason(words: list[str]) -> tuple[str, str] | None:
    """(rule, reason) for a listed ``gh`` command, read by the shim's own table (``ghshim.decide_gh``, v0.13.2
    Task 10): ``gh repo create`` is rule ``gh-create`` (denied in every mode, D1); ``gh api`` writes (pflag short
    clusters included, R-H3), ``gh alias``, ``gh extension install``, the repo verbs, ``repo sync --force``, ``pr
    merge`` and ``release`` are rule ``gh``."""
    if not words or _cmd_name(words[0]) != "gh":
        return None
    e = ghshim.decide_gh(words[1:])
    if e is None:
        return None
    return ("gh-create", GH_CREATE_REASON) if e.rule == "gh-create" else ("gh", f"gh: {e.text}")


def _git_globals(words: list[str]) -> tuple[int, list[str], list[str]]:
    """(index of the git subcommand, or ``len(words)``; config keys set by ``-c``/``--config-env``; ``-C`` dirs)."""
    i, keys, dirs = 1, [], []
    while i < len(words):
        a = words[i]
        if a in _GIT_VALUE_OPTS and i + 1 < len(words):
            v = words[i + 1]
            if a in ("-c", "--config-env"):
                keys.append(v.split("=", 1)[0])
            elif a == "-C":
                dirs.append(v)
            i += 2
            continue
        if a.startswith("--config-env="):
            keys.append(a.split("=", 2)[1])
        elif not a.startswith("-"):
            break
        i += 1
    return i, keys, dirs


def _git_key_listed(key: str) -> bool:
    """A config key that can redirect or rewrite a push, run hooks or a command, or hold credentials (H1;
    fix r1: the command-running keys are the same hole class as ``alias.*``)."""
    k = key.lower().strip()
    parts = k.split(".")
    if parts[0] in _GIT_KEY_SECTIONS or k in _GIT_KEYS:
        return True
    if len(parts) >= 3 and parts[0] == "remote" and parts[-1] in _GIT_REMOTE_KEYS:
        return True
    if len(parts) >= 3 and parts[0] == "branch" and parts[-1] == "pushremote":
        return True
    if len(parts) >= 2 and (parts[-1] in ("textconv", "command") or (parts[0], parts[-1]) in _GIT_RUN_PAIRS):
        return True                                   # *.textconv, diff.*.command, merge.*.driver, gpg.*.program
    return len(parts) >= 2 and parts[0] == "uploadpack" and parts[-1].endswith("hook")


def _git_reason(words: list[str], cwd: str = "", env: dict[str, str] | None = None,
                paths: _Paths | None = None) -> str | None:
    """A ``git`` command other than a ``push`` measurement, read by the shim's own table
    (``gitshim.decide_git_argv``, v0.13.2 Task 10; one config reading for the hook and the shim): listed config
    keys and sections (``git config``, ``-c``, ``--config-env``, the env), command runners (``--exec``,
    ``--upload-pack``, ``difftool --extcmd``, ``clone -u``, ``rebase -x``, ``ext::`` remotes, ...), remote and ref
    changes, ``send-pack``/``http-push``, a git dir or work tree outside the folder, and a subcommand that is not a
    git built-in (an alias). ``env`` holds the segment's ``VAR=value`` prefixes (M-2)."""
    if not words or _cmd_name(words[0]) != "git":
        return None
    from dragonos.gate.gitshim import decide_git_argv     # here: gitshim imports this module
    e = decide_git_argv(words[1:], cwd or (paths.folder if paths else ""), env or {}, paths)
    return f"git: {e.text}" if e else None


def _push_reason(words: list[str], cwd: str, paths: _Paths, default_branch: BranchOf,
                 current: BranchOf) -> str | None:
    """Rule (c): a ``git push`` that forces, deletes or targets the default branch (R8); a unique prefix of a
    listed long option counts as the option and a ``*`` refspec asks (R-H7, kept for hosts without a gate)."""
    if not words or _cmd_name(words[0]) != "git":
        return None
    i, _, dirs = _git_globals(words)
    if i >= len(words) or words[i] != "push":
        return None
    git_cwd = cwd
    for d in dirs:
        git_cwd = paths.resolve(d, git_cwd)
    positional: list[str] = []
    for a in words[i + 1:]:
        if a.startswith("--"):
            name = a.split("=", 1)[0]
            if len(name) >= 3 and any(full.startswith(name) for full in _PUSH_LISTED_LONG):
                return f"git: git push {a}"
        elif a.startswith("-") and len(a) > 1:
            if set(a[1:]) & {"f", "d"}:
                return f"git: git push {a}"
        else:
            positional.append(a)
    refspecs = positional[1:]
    for r in refspecs:
        if "*" in r:
            return f"git: git push {r} (a glob refspec)"
        if r.startswith("+"):
            return f"git: git push {r} (a force refspec)"
        if r.startswith(":"):
            return f"git: git push {r} (a delete refspec)"
    default = default_branch(git_cwd)
    if default is None:
        return "git: git push: the default branch is unknown"
    targets = []
    for r in refspecs or ["HEAD"]:
        dst = r.split(":", 1)[1] if ":" in r else r
        if dst == "HEAD":
            dst = current(git_cwd) or ""
            if not dst:
                return "git: git push: the current branch is unknown"
        targets.append(dst.removeprefix("refs/").removeprefix("heads/"))   # git DWIMs heads/x (M-1)
    if default in targets:
        return f"git: git push to the default branch {default}"
    return None


def _substitutions(cmd: str, posix: bool) -> list[str]:
    """The outermost ``$( ... )``, ``<( ... )`` and ``>( ... )`` bodies (balanced; an unclosed one runs to the
    end) and, in POSIX text, the ``` `...` ``` bodies. Quotes are not tracked: a single-quoted ``$(`` is a false
    ask."""
    out: list[str] = []
    i = 0
    while i < len(cmd):
        if cmd.startswith(("$(", "<(", ">("), i):
            level, j = 1, i + 2
            while j < len(cmd) and level:
                level += {"(": 1, ")": -1}.get(cmd[j], 0)
                j += 1
            out.append(cmd[i + 2:j - 1] if level == 0 else cmd[i + 2:])
            i = j
        elif posix and cmd[i] == "`":
            end = cmd.find("`", i + 1)
            out.append(cmd[i + 1:end] if end != -1 else cmd[i + 1:])
            i = end + 1 if end != -1 else len(cmd)
        else:
            i += 1
    return [s for s in out if s.strip()]


def _shell_reason(cmd: str, posix: bool, paths: _Paths, default_branch: BranchOf, current: BranchOf,
                  words: list[str], depth: int = 0, gated: bool = False) -> tuple[str, str] | None:
    """(rule, reason) for a listed shell command, else None. Rule is ``gh-create``, ``gh``, ``git``, ``push``,
    ``shell``, ``money`` or ``path``. Every segment is read; a ``gh-create`` hit wins over the others (it is
    denied in every mode), else the first hit. ``_GH_RE`` is a last fast path over the raw text. ``gated``: the
    host's git/gh shims decide git and gh, so the git and gh tables (and the fast path) are skipped."""
    hits: list[tuple[str, str]] = []
    if posix:
        cmd = _decode_ansi_c(cmd)
    _scan(cmd, "bash" if posix else "ps", paths, default_branch, current, words, depth, hits, gated)
    if not hits and gated:
        return None
    create = next((h for h in hits if h[0] == "gh-create"), None)
    if create:
        return create
    m = None if gated else _GH_RE.search(cmd)
    if m and re.match(r"gh(?:\.exe)?\s+repo\s+create", m.group(0), re.IGNORECASE):
        # D1, also on the text fast path (fix r1), and over another rule's ask (a runner word that names gh)
        return "gh-create", GH_CREATE_REASON
    if not hits:
        return ("gh", f"gh: {' '.join(m.group(0).split())} needs a card") if m else None
    return hits[0]


def _ps_call_paren(cmd: str) -> tuple[str, str] | None:
    """A PowerShell ``&`` or ``.`` call whose command is a parenthesised expression (``& ('gi'+'t')``,
    ``& (Get-Command git)``): an unresolved command word, or inline code when it builds a script block from
    text. Read outside quotes, before the ``(``/``)`` split loses it (fix r1)."""
    quote, i, n = "", 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "`" and quote != "'":
            i += 2
            continue
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch in "&." and (i == 0 or cmd[i - 1] in " \t\n;|{(") and cmd[i + 1:i + 2] != ch:
            j = i + 1
            while j < n and cmd[j] in " \t":
                j += 1
            if j < n and cmd[j] == "(":
                end = _block_end(cmd, j + 1, "(", ")")
                body = cmd[j:end]
                if "[scriptblock]" in body.lower().replace(" ", ""):
                    return "shell", f"shell: inline code ({ch} {body}) the hook cannot read"
                return "shell", f"shell: unresolved command word {ch} {body}"
        i += 1
    return None


def _ps_paren_arg(cmd: str) -> tuple[str, str] | None:
    """A PowerShell command argument written as a parenthesised expression (``git push origin ('ma'+'in')``,
    R-H4): the hook cannot read its value. Read outside quotes, before the ``(``/``)`` split loses it. A ``(``
    glued to a word (``::Create(``, ``$(``, ``@(``) is not one, nor one that opens a statement, follows a keyword
    (``if (``) or sits in an expression statement (``$x = (...)``, ``1 + (2)``)."""
    quote, i, n = "", 0, len(cmd)
    words: list[str] = []
    cur = ""
    while i < n:
        ch = cmd[i]
        if ch == "`" and quote != "'":
            cur += cmd[i:i + 2]
            i += 2
            continue
        if quote:
            quote = "" if ch == quote else quote
            cur += ch
        elif ch in "\"'":
            quote = ch
            cur += ch
        elif ch.isspace() and ch != "\n":
            if cur:
                words.append(cur)
            cur = ""
        elif ch == "(":
            if not cur and words:
                w0 = words[0].lower()
                if (re.match(r"^[a-z_][\w.\-\\/:]*$", w0) and w0 not in _PS_PAREN_KEYWORDS
                        and words[-1] not in ("=", "&", ".")):
                    return "shell", f"shell: a parenthesised argument to {words[0]} the hook cannot read"
            words, cur = [], ""
        elif ch in ");|{}\n":
            words, cur = [], ""
        else:
            cur += ch
        i += 1
    return None


def _runner_reason(cw: list[str], posix: bool) -> tuple[str, str] | None:
    """(rule, reason) for a command that would run a later word as a command (R-H5, V-14): a runner word
    (``RUNNER_WORDS``), a ``Alias:`` token, or any command word outside ``READS_ARGS_AS_DATA``, when a later word
    (a quoted string split again) names git, gh, rm or a shell."""
    name = _cmd_name(cw[0])
    if name in READS_ARGS_AS_DATA:
        return None
    for w in cw[1:]:
        try:
            parts = shlex.split(w, posix=posix)               # PowerShell: keep backslash paths whole
        except ValueError:
            parts = w.split()
        hit = next((p for p in parts if _cmd_name(p.strip("'\"")) in _RUNNER_TARGETS), None)
        if hit is None:
            continue
        alias = next((t for t in cw if t.lower().startswith("alias:")), None)
        what = alias if alias and name not in RUNNER_WORDS else cw[0]
        return "shell", f"shell: {what} can run {_cmd_name(hit.strip(chr(39) + chr(34)))} as a command the hook " \
                        "cannot follow"
    return None


def _segment_spelling(seg: str, structural: list[str], cw: list[str], dialect: str,
                      gated: bool) -> tuple[str, str] | None:
    """(rule, reason) for a spelling of the command the tables would misread (V-15, spec "What stays
    advisory"): a ``GIT_EXEC_PATH=``/``CDPATH=``/``BASH_ENV=``/``ENV=`` assignment, a globbed command word, an
    unquoted comma brace expansion in the command word or a ``git``/``gh``/``rm`` argument, and on a gated host
    a command word that names git or gh by a path (it skips the shim on ``PATH``)."""
    posix = dialect == "bash"
    assigns = structural[:len(structural) - len(cw)]
    if cw and _cmd_name(cw[0]) in _DECLARE_WORDS:
        assigns = assigns + cw[1:]
    hit = next((a for a in assigns if _SHELL_ENV_RE.match(a) or (gated and _PATH_ENV_RE.match(a))), None)
    if hit is None and dialect == "ps":
        m = _PS_SHELL_ENV_RE.search(seg) or (_PS_PATH_ENV_RE.search(seg) if gated else None)
        hit = m.group(0) if m else None
    if hit:
        return "shell", f"shell: {hit.split('=', 1)[0]}= changes what the shell or git runs and needs a card"
    if not cw:
        return None
    word, name = cw[0], _cmd_name(cw[0])
    if posix and word not in ("[", "[[") and _GLOB_CHARS & set(word):
        return "shell", f"shell: a globbed command word {word} the hook cannot resolve"
    if posix and _BRACE_COMMA_RE.search(_mask_quoted(seg)) and (name in _BRACE_TOOLS
                                                               or _BRACE_COMMA_RE.search(word)):
        return "shell", f"shell: a brace expansion in {'the command word' if name not in _BRACE_TOOLS else name} " \
                        "the hook cannot read"
    if gated and re.search(r"[\\/]", word) and name in _GATED_TOOLS:
        return "shell", f"shell: {word}: an absolute path skips the git gate"
    if gated and name in _GATED_TOOLS and word.strip("'\"").lower() != name:   # final review I1: git.exe, GIT
        return "shell", f"shell: {word}: a spelling other than {name} skips the git gate's shims"
    return None


def _scan(cmd: str, dialect: str, paths: _Paths, default_branch: BranchOf, current: BranchOf,
          words: list[str], depth: int, hits: list[tuple[str, str]], gated: bool = False) -> None:
    """Append every (rule, reason) the hook finds in ``cmd`` (written in ``dialect``: bash, ps or cmd).
    ``gated`` skips the git and gh tables (the host's shims decide them)."""
    posix = dialect == "bash"
    if posix:
        cmd = _decode_ansi_c(cmd)
    # A command substitution runs a command of its own, wherever it sits (a print argument, a quoted
    # message): each one is checked as a command, recursively; past the depth limit it asks.
    for inner in _substitutions(cmd, posix):
        if depth >= _MAX_DEPTH:
            hits.append(("path", "shell: a nested command substitution the hook cannot follow"))
            break
        _scan(inner, dialect, paths, default_branch, current, words, depth + 1, hits, gated)
    if _NET_RE.search(cmd):
        low = cmd.lower()
        hit = next((w for w in words if w in low), None)
        if hit:
            hits.append(("money", f"a network call that names '{hit.strip()}' needs a card"))
    if posix:
        try:
            shlex.split(cmd, posix=True)
        except ValueError:
            if ".." in cmd or "~" in cmd or "/" in cmd or _DRIVE_RE.search(cmd) or re.search(r"[A-Za-z]:\\", cmd):
                hits.append(("path", "path: a shell command that cannot be parsed names a path"))
    if dialect == "ps":
        call = _ps_call_paren(cmd) or _ps_paren_arg(cmd)
        if call:
            hits.append(call)
        if _PS_PROCESS_START_RE.search(cmd):            # final review I3: CreateProcess finds git.exe, not the shim
            hit = next((w for w in re.findall(r"[\w.-]+", cmd) if _cmd_name(w) in _RUNNER_TARGETS), None)
            if hit:
                hits.append(("shell", f"shell: a .NET process start of {_cmd_name(hit)} the hook cannot follow"))
    cwd = paths.folder
    for seg in _segments(cmd, posix, dialect):
        structural, raw = _tokens(seg, posix, dialect)
        cw, inline, called, assigns = _strip_prefixes(_ps_strip_assign(structural) if dialect == "ps"
                                                      else structural)
        if inline:
            hits.append(("shell", f"shell: inline code ({inline}) the hook cannot read"))
        # D1 holds in every mode: a gh repo create in a segment that an earlier rule ends below is still denied.
        early = _gh_reason(cw) if cw and not gated else None
        create = [early] if early and early[0] == "gh-create" else []
        spelling = _segment_spelling(seg, structural, cw, dialect, gated)
        if spelling:
            hits.extend(create + [spelling])
            continue
        # A write under .git/ or to a settings file the CLI loads cards even inside the folder (R-H2, R-H6).
        protected = None
        for t in _write_targets(structural, cw):
            t = _PROVIDER_RE.sub("", t) if not posix else t
            if not t or t.lower() in _DEVICES:
                continue
            if _protected(paths.resolve(t, cwd) if _pathlike(t, posix) else paths.under(cwd, t)):
                protected = t
                break
        if protected:
            hits.extend(create + [("path", f"path: a write to {protected} (under .git/ or a settings file the "
                                           "CLI loads) needs a card")])
            continue
        if not cw:
            continue
        name = _cmd_name(cw[0])
        # A command word the hook cannot resolve ($G, ${G}, $(...)) may be any command. In PowerShell a bare
        # $x is an expression, not a call: only after the & call operator.
        if ((dialect != "ps" or called) and _has_expansion(cw[0], posix)
                and not _resolvable_var(cw[0], posix)):
            hits.append(("shell", f"shell: unresolved command word {cw[0]}"))
            continue
        w = _wrapper(name, cw[1:], dialect)
        if w and w[0] == "ask":
            hits.append(("shell", f"shell: inline code ({w[1]}) the hook cannot read"))
        elif w and depth >= _MAX_DEPTH:
            hits.append(("shell", "shell: a nested wrapper the hook cannot follow"))
        elif w:
            _scan(w[1], w[2], paths, default_branch, current, words, depth + 1, hits, gated)
            if name not in ("find", "watch"):
                continue                              # the inner text was checked in full
            # find/watch: their own arguments (find's start paths) are still path-checked below
        else:
            runner = _runner_reason(cw, posix)
            if runner:
                hits.append(runner)
        if not gated:                                 # a gated host's shims decide git and gh (v0.13.2)
            gh = _gh_reason(cw)
            if gh:
                hits.append(gh)
            env = dict(a.split("=", 1) for a in assigns)
            git = _git_reason(cw, cwd, env, paths)
            if git:
                hits.append(("git", git))
            push = _push_reason(cw, cwd, paths, default_branch, current)
            if push:
                hits.append(("push", push))
        if name in _CD_WORDS:
            args = [a for a in cw[1:] if not a.startswith("-") or a == "-"]
            if not args:
                if not posix:
                    continue
                target = paths.home
            elif args[0] == "-":
                hits.append(("path", "path: cd - leaves the known folder"))
                continue
            elif _has_expansion(args[0], posix) and not _resolvable_var(args[0], posix):
                hits.append(("path", f"path: {cw[0]} {args[0]} holds an expansion the hook cannot resolve"))
                continue
            else:
                target = paths.resolve(args[0], cwd)
            if not paths.inside(target):
                hits.append(("path", f"path: {cw[0]} {args[0] if args else ''} leaves the session folder"
                             .replace("  ", " ")))
                continue
            cwd = target
            continue
        if name in _PRINT_WORDS and ">" not in seg:
            continue                                  # printing a path or a variable reads nothing
        rw = _command_words(raw)
        # The command word itself (an absolute executable path) is not checked, unless it climbs out with "..".
        checked = cw[1:] + rw[1:] + [w for w in (cw[0], rw[0] if rw else "") if _DOTDOT_RE.search(w)]
        # ...and a redirect glued to it (sort<~/x, ls>/etc/x): the text after the operator (final review I-2).
        for w in {cw[0], rw[0] if rw else ""}:
            if w and not any(ch.isspace() for ch in w) and _GLUED_REDIRECT_RE.search(w):
                checked += [p for p in _GLUED_REDIRECT_RE.split(w)[1:] if p]
        seg_hit = False
        for tok in checked:
            for c in _candidates(tok, posix):
                if c.lower() in _DEVICES:
                    continue
                if (_has_expansion(c, posix) and not _resolvable_var(c, posix)
                        and not _expansion_passes(c, name, seg, posix)):
                    hits.append(("path", f"path: {c} holds an expansion the hook cannot resolve"))
                    seg_hit = True
                    break
                # A plain name is taken from cwd as written: its text stays inside, only a link it passes
                # through can take it out (S-14), so it is realpath'd too.
                target = paths.resolve(c, cwd) if _pathlike(c, posix) else paths.under(cwd, c)
                if not paths.inside(target):
                    hits.append(("path", f"path: {c} is outside the session folder"))
                    seg_hit = True
                    break
            if seg_hit:
                break


# ---- the decision ----------------------------------------------------------------------------------

def decide(tool_name: str, tool_input: dict, *, mode: str, folder: str, roots: list[str],
           money_config_words: list[str], default_branch: BranchOf,
           current_branch: BranchOf = current_branch, gated: bool = False) -> tuple[str, str] | None:
    """``("ask", reason)`` in auto/ask, ``("deny", reason)`` in bypass, for a listed call; else None.

    Listed (spec G7, harden H1): a shell call whose cd target or path argument leaves ``folder`` and ``roots``;
    a write tool outside them (R7); a forcing, deleting or default-branch ``git push`` (R8); a git config key,
    ``-c`` key, remote or ref change that redirects pushes, ``git send-pack``, a git alias; ``gh repo
    delete|edit|rename|archive|transfer``, ``gh pr merge``, ``gh release``, ``gh api`` writes, ``gh alias``,
    ``gh extension install``; wrappers whose code the hook cannot read (encoded PowerShell, inline interpreter
    code, ``eval``, ``xargs``) and a command word it cannot resolve; a money or config word in an ``mcp__*``
    call or in a shell command that reaches the network (R6). ``gh repo create`` is denied in every mode (D1).
    An unknown mode denies.

    v0.13.2 (spec "What stays advisory"): ``$'...'`` is decoded before every rule; a globbed command word, a
    comma brace expansion in the command word or a git/gh/rm argument, and a ``GIT_EXEC_PATH=``/``CDPATH=``/
    ``BASH_ENV=``/``ENV=`` assignment ask; a write under ``.git/`` or to ``.claude/settings*.json`` or
    ``.mcp.json`` asks even inside the folder. ``gated`` (the host puts the git/gh shims first on ``PATH``):
    the git and gh tables are skipped, and a command word naming git or gh by a path (or a ``PATH=`` /
    ``$env:PATH =`` assignment) asks instead.

    v0.13.2 Task 10: the git and gh tables are the shims' (``gitshim.decide_git_argv`` with the segment's
    ``VAR=value`` prefixes as env, ``ghshim.decide_gh``); a runner word (``RUNNER_WORDS``, ``Alias:``) or any
    command word outside ``READS_ARGS_AS_DATA`` asks when a later word names git, gh, rm or a shell; PowerShell
    backticks are resolved, a call operator glued to its command is a call, automatic variables match whole
    names and a parenthesised argument asks; a unique prefix of a listed push option and a ``*`` refspec ask."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    words = [w.lower() for w in money_config_words if w]
    paths = _Paths(folder, roots)
    hit: tuple[str, str] | None = None
    if tool_name in SHELL_TOOLS:
        cmd = str(tool_input.get("command") or "")
        hit = _shell_reason(cmd, tool_name == "Bash", paths, default_branch, current_branch, words, gated=gated)
    elif tool_name in WRITE_TOOLS:
        target = str(tool_input.get("notebook_path") if tool_name == "NotebookEdit"
                     else tool_input.get("file_path") or "")
        resolved = paths.resolve(target, paths.folder) if target else ""
        if target and not paths.inside(resolved):
            hit = ("path", f"path: a write to {target} is outside the session folder")
        elif target and _protected(resolved):
            hit = ("path", f"path: a write to {target} (under .git/ or a settings file the CLI loads) needs a card")
    elif tool_name.startswith("mcp__"):
        name = tool_name.lower()
        hay = " ".join((name, re.sub(r"[_\-]+", " ", name) + " ",
                        json.dumps(tool_input, ensure_ascii=False, default=str).lower()))
        w = next((w for w in words if w in hay), None)
        if w:
            hit = ("money", f"{tool_name} names '{w.strip()}' (a money or config card class)")
    if hit is None:
        return None
    rule, reason = hit
    if rule == "gh-create":
        return "deny", reason                           # D1: in every mode
    if mode in ("auto", "ask"):
        return "ask", reason
    if mode == "bypass":
        return "deny", BYPASS_GH_REASON if rule == "gh" else f"{reason}: {BYPASS_SUFFIX}"
    return "deny", f"{reason}: unknown permission mode {mode!r}"


def make_hook(get_mode: Callable[[], str], *, folder: str, roots: list[str],
              money_config_words: list[str], gated: bool = False) -> Callable[..., Awaitable[dict]]:
    """A PreToolUse hook for the SDK; it reads ``get_mode()`` on every call (the mode changes between turns).
    ``gated``: the host's git/gh shims are first on the session's ``PATH`` (``decide`` drops its git/gh tables)."""
    words = list(money_config_words)

    async def hook(input_data, tool_use_id, context) -> dict:
        import asyncio                    # here, not at the top: the gate shim imports this module (Task 5 wall time)
        data = input_data or {}
        mode = get_mode()
        out = await asyncio.to_thread(decide, str(data.get("tool_name") or ""), data.get("tool_input") or {},
                                      mode=mode, folder=folder, roots=roots, money_config_words=words,
                                      default_branch=origin_head_branch, gated=gated)
        if out is None:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": out[0],
                                       "permissionDecisionReason": out[1]}}

    return hook


def money_config_words(cfg) -> list[str]:
    """The words of the ``money`` and ``config`` card classes of ``cfg.surface`` (R6), in config order."""
    out: list[str] = []
    for name, ws in cfg.surface.card_classes:
        if name in MONEY_CONFIG_CLASSES:
            out.extend(w for w in ws if w not in out)
    return out
