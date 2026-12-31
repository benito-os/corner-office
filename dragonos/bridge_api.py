"""Bridge API: the dragon side of ``bridge/CONTRACT.md``, on the dragon's own port.

DragonOS 4c (moved from an earlier version's dragon/bridge_api.py lines 1-711): the voice allowlist classifier and
the laptop question builder only, pure functions with no ``websockets`` and no ``dragonos.desk`` import.
The routes listed below move to the desk's /v1 routes (Plan 4c Task 3); ``LaptopQuestion``, ``Bridge``
and ``BridgeConnection`` were not ported. ``lane_allowable`` (new) applies the same allowlist to a
lane's tool call.

Live Claude Code sessions on the owner's laptop reach the TV through the
bridge daemon (``bridge/dragon_bridge``), which calls these routes:

* ``PUT|DELETE /v1/sessions/{id}``, ``POST /v1/sessions/{id}/events``,
  ``GET /v1/sessions/{id}/inbox?wait=``
* ``POST /v1/questions`` -> 202 echoing the bridge's id, or 409
  ``tv_not_live`` when no TV connection has a live owner session (star).
* ``GET /v1/questions/{id}/answer?wait=`` -> 200 Answer / 204 / 410 / 404
* ``DELETE /v1/questions/{id}`` -> the bridge withdraws; the TV drops the card.

Security (CONTRACT §6):

* Every route needs ``Authorization: Bearer <cfg.bridge_token>``, compared in
  constant time. An empty ``bridge_token`` turns the bridge off (always 401).
* Laptop questions are rebuilt server side: ``item_class`` None,
  ``voice_approvable`` True, permission/relay options forced to the canonical
  ``allow``/``deny`` pair, and the exact tool call put in a ``code`` artifact
  so the owner sees verbatim what runs.
* Verdicts come only from ``gate.laptop_answer``: ``allow`` needs the spoken
  confirmation phrase plus "allow"; free text never approves. An answer is
  stored only for the id the bridge posted and only while that question is
  open (not answered, withdrawn or expired).

Long-polls wait at most ``WAIT_CAP_S``.
"""
from __future__ import annotations

import hmac
import json
import logging
import ntpath
import os
import stat
import posixpath
import re
from dataclasses import dataclass
from typing import Any

from dragonos.bridge.questions import GENERIC_DESCRIPTIONS
from dragonos.voice.protocol import Artifact, Option, Question

log = logging.getLogger("dragonos.bridge")

MAX_BODY_BYTES = 64 * 1024
MAX_HEAD_BYTES = 16 * 1024
MAX_DISCARD_BYTES = 1024 * 1024   # an oversize body up to this is read and dropped so the client sees 413
HANDSHAKE_TIMEOUT_S = 10.0        # every connection: the request must be handled (or upgraded) by then
WAIT_CAP_S = 30
DEFAULT_WAIT_S = 25
DEFAULT_EXPIRES_S = 600
MAX_EXPIRES_S = 3600
MAX_OPEN_QUESTIONS = 20
MAX_KEPT_QUESTIONS = 200          # answered/withdrawn kept so a late GET still gets its 200/410
MAX_SESSIONS = 32
MAX_INBOX = 50
TITLE_MAX = 200
BODY_MAX = 8000                   # a longer body is refused, never cut (the bridge then falls through)
OPTIONS_MAX = 8
LABEL_MAX = 120

KINDS = frozenset({"permission", "continue", "ask", "relay"})
PERMISSION_OPTIONS = [Option("allow", "Allow"), Option("deny", "Deny")]
DENY_ONLY_OPTIONS = [Option("deny", "Deny")]
KEYBOARD_HINT = 'Allow needs the keyboard; say "deny" to refuse.'
TOOL_NAME_MAX = 200
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_TITLE_TOOL = re.compile(r": allow (\S+)\?$")

# Voice-allowable laptop tools: FAIL-CLOSED ALLOWLISTS (by design).
# A permission question keeps Allow only if voice_allowable() is True for exactly the call the TV shows;
# everything else (and any classifier error) is deny-only. risky_tool == not voice_allowable.
#
# Bash: ONE command (no separators, redirects or substitution: a strict character allowlist runs before
# tokenising), a command word from SAFE_CMDS with that command's option allowlist, every path argument
# through path_ok. PowerShell: deny-only. Files: Write/Edit/MultiEdit to a non-sensitive path inside the
# session cwd. MCP: mcp__<server>__<verb>_<rest> with a read verb and no risky word. Everything else: deny.
_RISKY_MCP_WORDS = re.compile(
    r"pay|stripe|invoice|bank|quickbooks|gusto|ramp|expensify|mail|outlook|reply|forward|send|message"
    r"|docusign|shopify|deploy|publish|delete|trash|create|update|upload|share|post|run|invoke|execute"
    r"|flow|set_vacation|filter|schedule|chat|respond|token|secret|credential|password|key", re.I)
# server: no "__" inside; tool: a read verb then words joined by single underscores (no "__", no trailing _)
_MCP_NAME = re.compile(r"mcp__([A-Za-z0-9](?:[A-Za-z0-9-]|_(?!_))*)__"
                       r"((?:get|list|search|read|describe|fetch|query)(?:_[a-z0-9]+)+)")

SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
FILE_TOOLS = frozenset({"Write", "Edit", "MultiEdit"})  # NotebookEdit: deny-only (ruling I5)

_WORD_CHARS = re.compile(r"[A-Za-z0-9_\-./:=,+]+")         # an unquoted word
_QUOTED_CHARS = re.compile(r"[A-Za-z0-9 _\-./:=,+*?#()]*")  # inside a whole-word quote
_TOKENS = re.compile(r"""'([^']*)'|"([^"]*)"|([^\s'"]+)""")
_ENV_ASSIGN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.S)

# --- paths ------------------------------------------------------------------------------------------

_SENSITIVE_DIRS = frozenset({".git", ".claude", ".github", ".husky", ".vscode", ".idea", "hooks", ".ssh", ".aws",
                             ".gnupg", ".azure", ".kube", ".docker", "node_modules", ".venv", "venv", ".tox",
                             ".nox", ".config", "obj", "bin"})
_SENSITIVE_NAME = re.compile(
    r"settings.*\.json|\.env.*|.*\.pem|.*\.key|id_.*|.*credential.*|.*secret.*|.*token.*|\.npmrc|\.netrc"
    r"|\.pypirc|\.git-credentials|\.gitconfig|\.gitattributes|\.gitmodules|.*\.pfx|.*\.p12|known_hosts"
    r"|authorized_keys|package\.json|package-lock\.json|pnpm-lock\.yaml|yarn\.lock|pyproject\.toml|setup\.py"
    r"|setup\.cfg|conftest\.py|tox\.ini|noxfile\.py|makefile|gnumakefile|.*\.csproj|.*\.sln|directory\.build\..*"
    r"|\.pre-commit-config\.yaml|.*\.ps1|.*\.psm1|.*\.bat|.*\.cmd|.*\.sh|.*\.pth|sitecustomize\.py"
    r"|usercustomize\.py|pytest\.ini|\.npmignore|\.yarnrc.*|global\.json|nuget\.config"
    r"|pytest\.toml|\.pytest\.(?:toml|ini)|eslint\.config\..*|\.eslintrc.*|vite\.config\..*|vitest\.config\..*"
    r"|jest\.config\..*|tsconfig.*\.json|babel\.config\..*|\.babelrc.*|.*\.config\.(?:js|cjs|mjs|ts|mts|cts)"
    r"|directory\.packages\.props|.*\.(?:fs|vb|vcx)proj|.*\.slnx|.*\.props|.*\.targets|.*\.rsp", re.I)
_WIN_RESERVED = re.compile(r"(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]|conin\$|conout\$)(\..*)?", re.I)
_WIN_BAD_CHARS = re.compile(r'[<>"|?*\x00-\x1f]')
_WIN_ABS = re.compile(r"[A-Za-z]:[\\/]")


def _sensitive(parts: list[str]) -> bool:
    if any(p.casefold() in _SENSITIVE_DIRS for p in parts):
        return True
    return bool(parts) and bool(_SENSITIVE_NAME.fullmatch(parts[-1]))


def _win_resolve(path: str, cwd: str) -> tuple[str, str, list[str]] | None:
    """(root, full, parts below root) for a path inside a Windows cwd, or None."""
    if (path.startswith(("\\\\", "//", "\\/", "/\\")) or "~" in path or _WIN_BAD_CHARS.search(path)
            or "\\\\?\\" in path or "\\\\.\\" in path):
        return None
    if ":" in path:
        # only a leading drive followed by a separator (C:\x); C:foo (drive-relative) and ADS (x:stream) fail
        if not (_WIN_ABS.match(path) and ":" not in path[2:]):
            return None
    if path.startswith(("\\", "/")) and not _WIN_ABS.match(path):
        return None  # \foo: root of the current drive
    for comp in re.split(r"[\\/]", path):
        if comp in ("", ".", ".."):
            continue
        if comp != comp.rstrip(". ") or _WIN_RESERVED.fullmatch(comp):
            return None
    root = ntpath.normpath(cwd)
    full = ntpath.normpath(ntpath.join(root, path))
    r, f = ntpath.normcase(root).rstrip("\\"), ntpath.normcase(full)
    if not (f == r or f.startswith(r + "\\")):
        return None
    # N6: slice the case-folded full path by the case-folded root (lower() can change lengths)
    return root, full, [x for x in f[len(r):].split("\\") if x]


def _posix_resolve(path: str, cwd: str) -> tuple[str, str, list[str]] | None:
    if "~" in path or "\\" in path or ":" in path:
        return None  # N4: no drive prefix or any colon on the POSIX branch
    root = posixpath.normpath(cwd)
    full = posixpath.normpath(posixpath.join(root, path))
    r = root.rstrip("/")
    if not (full == r or full.startswith(r + "/")):
        return None
    return root, full, [x for x in full[len(r):].split("/") if x]


def _resolve(path: str, cwd: str) -> tuple[str, str, list[str]] | None:
    """(root, full, parts) for a path inside cwd, or None. Windows rules for a drive cwd, POSIX for /cwd."""
    if not isinstance(path, str) or not path or not isinstance(cwd, str) or not cwd or "\x00" in path:
        return None
    if ".." in re.split(r"[\\/]", path):
        return None  # N11: shells resolve '..' physically after a link; never judge it lexically
    if _WIN_ABS.match(cwd) and ":" not in cwd[2:] and "~" not in cwd:
        return _win_resolve(path, cwd)
    if cwd.startswith("/") and "~" not in cwd and ":" not in cwd:
        return _posix_resolve(path, cwd)
    return None


def _is_link(p: str) -> bool:
    """A symlink or a Windows junction (os.path.isjunction is 3.12+; older: realpath moved the entry)."""
    if os.path.islink(p):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return bool(isjunction(p))
    parent = os.path.realpath(os.path.dirname(p))
    return os.path.normcase(os.path.realpath(p)) != os.path.normcase(os.path.join(parent, os.path.basename(p)))


def _within(child: str, root: str) -> list[str] | None:
    """Parts of ``child`` below ``root`` (both already real and normalised), case-insensitive on Windows."""
    rc = os.path.normcase(os.path.normpath(root)).rstrip("\\/")
    rf = os.path.normcase(os.path.normpath(child))
    if rf == rc:
        return []
    if not rf.startswith(rc + os.sep):
        return None
    return [x for x in rf[len(rc) + 1:].split(os.sep) if x]


def _real_parts(full: str, cwd: str) -> list[str] | None:
    """N7: where ``full`` really is, below the real cwd. The nearest existing ancestor is resolved with
    realpath(strict=True) (junctions and symlinks followed), the missing tail appended. None (deny) if it
    lands outside the real cwd or anything cannot be resolved."""
    try:
        real_cwd = os.path.realpath(cwd)
        anc, tail = os.path.normpath(full), []
        while not os.path.lexists(anc):
            parent = os.path.dirname(anc)
            if not parent or parent == anc:
                return None
            tail.append(os.path.basename(anc))
            anc = parent
        real_full = os.path.join(os.path.realpath(anc, strict=True), *reversed(tail))
        return _within(real_full, real_cwd)
    except (OSError, ValueError, RuntimeError):
        return None


def path_ok(path: str, cwd: str) -> bool:
    """A path that resolves inside ``cwd`` and is not sensitive (VCS/agent/CI/hook/editor/build dirs,
    secrets, build and package manifests, config-as-code, scripts) -- both as written and where it really
    is on this host (junctions, symlinks and linked parents followed, N7)."""
    res = _resolve(path, cwd)
    if res is None or _sensitive(res[2]):
        return False
    real = _real_parts(res[1], cwd)
    return real is not None and not _sensitive(real) and not _hardlinked(res[1])


def _hardlinked(full: str) -> bool:
    """N12: an existing regular file with more than one link may be the same file as one outside cwd."""
    try:
        if not os.path.lexists(full):
            return False
        st = os.stat(full)
    except (OSError, ValueError):
        return True  # cannot tell: deny
    return stat.S_ISREG(st.st_mode) and st.st_nlink > 1


def _is_file(path: str, cwd: str) -> bool:
    """path_ok and an existing regular file (not a directory, not a link): for readers that would recurse
    into a directory (rg) or compare directories (diff). Unknown on this host = not a file (deny)."""
    res = _resolve(path, cwd)
    if res is None or not res[2] or not path_ok(path, cwd):
        return False
    full = res[1]
    return os.path.isfile(full) and not _is_link(full)


WALK_CAP = 2000


def _walk_error(err: OSError) -> None:
    raise err  # N9: an unreadable folder must not be skipped silently


def _tree_ok(full: str, root: str) -> bool:
    """A real directory below root whose whole tree has no sensitive path, no symlinks or junctions and
    nothing whose real path leaves the real root (cap WALK_CAP). Any walk error is a deny."""
    try:
        if not os.path.isdir(full) or _is_link(full):
            return False
        real_root = os.path.realpath(root, strict=True)
        n = 0
        for dirpath, dirnames, filenames in os.walk(full, onerror=_walk_error):
            for name in dirnames + filenames:
                n += 1
                if n > WALK_CAP:
                    return False
                entry = os.path.join(dirpath, name)
                if _is_link(entry):
                    return False
                rel = os.path.relpath(entry, root).replace("\\", "/")
                if _sensitive([x for x in rel.split("/") if x and x != "."]):
                    return False
                real = _within(os.path.realpath(entry, strict=True), real_root)
                if real is None or _sensitive(real) or _hardlinked(entry):
                    return False
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def _cp_mv_ok(exe: str, args: list[str], cwd: str) -> bool:
    """N5: no source may be cwd itself (or an ancestor: path_ok already refuses those); a recursive cp (or a
    directory mv) only from a subdirectory whose tree is clean."""
    spec = _SIMPLE[exe]
    if not _args_ok(args, spec, cwd):
        return False
    flags = [a for a in args if a.startswith("-")]
    pos = [a for a in args if not a.startswith("-")]
    recursive = any(set(f[1:]) & {"r", "R"} for f in flags if not f.startswith("--"))
    for src in pos[:-1]:
        res = _resolve(src, cwd)
        if res is None or not res[2]:
            return False  # cwd itself ('.', './', the absolute cwd)
        root, full, _ = res
        if recursive or (exe == "mv" and os.path.isdir(full)):
            if not _tree_ok(full, root):
                return False
    return True


# --- shell --------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Spec:
    flags: frozenset[str] = frozenset()        # no-value options ("-l", "--stat"); single letters combine
    values: frozenset[str] = frozenset()       # options taking a value ("-n 5", "-n5", "--max-count=5")
    positional: str = "path"                   # "path" | "files" | "any" | "none" | "pattern+path" | "pattern+files"
    no_colon: bool = False                     # N3 (git): no ':' in any positional (rev:path reads)
    digits: bool = False                       # "-20" (head/tail/git log)
    min_pos: int = 0


def _f(*names: str) -> frozenset[str]:
    return frozenset(names)


def _args_ok(args: list[str], spec: _Spec, cwd: str) -> bool:
    pos: list[str] = []
    only_pos = False
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if only_pos or a == "-" or not a.startswith("-"):
            pos.append(a)
            continue
        if a == "--":
            only_pos = True
            continue
        if spec.digits and re.fullmatch(r"-[0-9]+", a):
            continue
        if a.startswith("--"):
            name, eq, _ = a.partition("=")
            if eq:
                if name not in spec.values:
                    return False
            elif a in spec.flags:
                pass
            elif a in spec.values:
                if i >= len(args):
                    return False
                i += 1
            else:
                return False
            continue
        # short: -x, -xVALUE (value option), -abc (combined flags)
        if a in spec.flags:
            continue
        if a[:2] in spec.values:
            if len(a) == 2:
                if i >= len(args):
                    return False
                i += 1
            continue
        if all(f"-{ch}" in spec.flags for ch in a[1:]):
            continue
        return False
    if len(pos) < spec.min_pos:
        return False
    if spec.no_colon and any(":" in p for p in pos):
        return False
    if spec.positional == "none":
        return not pos
    if spec.positional == "any":
        return True
    if spec.positional.startswith("pattern+"):
        pos = pos[1:]
    if spec.positional.endswith("files"):
        return all(_is_file(p, cwd) for p in pos)
    return all(path_ok(p.split("::", 1)[0], cwd) for p in pos)


_LS = _Spec(_f("-l", "-a", "-A", "-h", "-R", "-t", "-r", "-S", "-1", "-d", "-F", "-G"))
_PYTEST = _Spec(_f("-q", "-v", "-x", "-s", "-l", "--lf", "--ff", "--co", "--collect-only", "--sw",
                   "--stepwise", "--no-header", "-ra", "-rA", "--exitfirst", "--quiet", "--verbose"),
                _f("-k", "-m", "--tb", "--maxfail", "--durations", "-n"))
_SIMPLE: dict[str, _Spec] = {
    "ls": _LS, "dir": _LS,
    "cat": _Spec(_f("-n", "-b", "-A", "-E", "-s", "-v", "-T")),
    "head": _Spec(_f("-q"), _f("-n", "-c"), digits=True),
    "tail": _Spec(_f("-q"), _f("-n", "-c"), digits=True),
    "wc": _Spec(_f("-l", "-w", "-c", "-m")),
    "sort": _Spec(_f("-r", "-n", "-u", "-f", "-h", "-V", "-b"), _f("-k", "-t")),
    "diff": _Spec(_f("-u", "-q", "-w", "-b", "-i", "-y", "-B"), positional="files", min_pos=2),
    "grep": _Spec(_f("-i", "-n", "-l", "-L", "-c", "-v", "-w", "-x", "-E", "-F", "-H", "-h", "-o", "-s", "-q"),
                  _f("-A", "-B", "-C", "-m", "--include", "--exclude"), positional="pattern+path", min_pos=1),
    "rg": _Spec(_f("-i", "-n", "-l", "-c", "-v", "-w", "-F", "-s"), _f("-A", "-B", "-C", "-m"),
                positional="pattern+files", min_pos=2),  # never without files: rg recurses by default
    "echo": _Spec(_f("-n"), positional="any"),
    "pwd": _Spec(positional="none"),
    "cp": _Spec(_f("-r", "-R", "-p", "-f"), min_pos=2),
    "mv": _Spec(_f("-f"), min_pos=2),
    "mkdir": _Spec(_f("-p"), min_pos=1),
    "touch": _Spec(min_pos=1),
    "pytest": _PYTEST,
}

_FIND_PRIMARIES_V = _f("-name", "-iname", "-type", "-maxdepth", "-mindepth", "-path", "-ipath")
_FIND_PRIMARIES = _f("-print")


def _find_ok(args: list[str], cwd: str) -> bool:
    i = 0
    starts = []
    while i < len(args) and not args[i].startswith("-"):
        starts.append(args[i])
        i += 1
    if not all(path_ok(s, cwd) for s in starts):
        return False
    while i < len(args):
        a = args[i]
        if a in _FIND_PRIMARIES:
            i += 1
        elif a in _FIND_PRIMARIES_V and i + 1 < len(args):
            if a == "-type" and args[i + 1] not in ("f", "d", "l"):
                return False
            i += 2
        else:
            return False
    return True


def _g(flags: frozenset[str] = frozenset(), values: frozenset[str] = frozenset(), **kw: Any) -> _Spec:
    return _Spec(flags, values, no_colon=True, **kw)


_GIT: dict[str, _Spec] = {
    "status": _g(_f("-s", "--short", "-b", "--branch", "--porcelain")),
    "diff": _g(_f("--stat", "--name-only", "--name-status", "--cached", "--staged", "-w", "--shortstat",
                     "--numstat", "--no-color")),
    "log": _g(_f("--oneline", "--stat", "--graph", "--decorate", "-p", "--name-only", "--name-status",
                    "--no-color", "--reverse"),
                 _f("-n", "--max-count", "--author", "--since", "--until", "--grep"), digits=True),
    "show": _g(_f("--stat", "--name-only", "--name-status", "--oneline", "-s", "--no-color")),
    "add": _g(_f("-A", "-u", "--all", "-v")),
    "commit": _g(_f("-q", "-a"), _f("-m", "--message"), positional="none"),
    "branch": _g(_f("--list", "-a", "-v", "-r", "--show-current")),
    "checkout": _g(_f("-q"), _f("-b")),
    "switch": _g(_f("-q"), _f("-c", "--create")),
    "restore": _g(_f("--staged", "--worktree", "-q")),
    "rev-parse": _g(_f("--show-toplevel", "--abbrev-ref", "--short", "--is-inside-work-tree", "--git-dir",
                          "--verify"), positional="any"),
}


def _git_ok(args: list[str], cwd: str) -> bool:
    if not args or args[0].startswith("-"):
        return False  # no option before the subcommand (C2)
    sub, rest = args[0], args[1:]
    if sub == "stash":
        return rest == ["list"]
    spec = _GIT.get(sub)
    if spec is None:
        return False
    if sub == "rev-parse":
        return _args_ok(rest, spec, cwd) and all(p in ("HEAD", "--") or p.startswith("-") for p in rest)
    return _args_ok(rest, spec, cwd)


def _runner_ok(base: str, args: list[str], cwd: str) -> bool:
    """Test/build runners, exact forms only."""
    if base in ("python", "python3", "py"):
        return args[:2] == ["-m", "pytest"] and _args_ok(args[2:], _PYTEST, cwd)
    if base == "npm":
        return args == ["test"] or (len(args) == 2 and args[0] == "run"
                                    and args[1] in ("test", "lint", "build", "typecheck"))
    if base == "dotnet":
        return (bool(args) and args[0] in ("test", "build")
                and _args_ok(args[1:], _Spec(_f("--no-restore", "--nologo", "--no-build")), cwd))
    return False


def _tokens(command: str) -> list[str] | None:
    """Whole-word tokens of a single command, or None if anything is outside the strict charset."""
    pos = 0
    out: list[str] = []
    s = command.strip()
    while pos < len(s):
        m = _TOKENS.match(s, pos)
        if not m:
            return None
        sq, dq, bare = m.groups()
        if bare is not None:
            if not _WORD_CHARS.fullmatch(bare):
                return None
            out.append(bare)
        else:
            text = sq if sq is not None else dq
            if not _QUOTED_CHARS.fullmatch(text):
                return None
            out.append(text)
        pos = m.end()
        if pos < len(s):
            if not s[pos].isspace() or s[pos] in "\r\n\x0b\x0c":
                return None  # quotes glued to a word, or a newline (a second command)
            while pos < len(s) and s[pos] == " ":
                pos += 1
            if pos < len(s) and s[pos].isspace():
                return None
    return out


def shell_allowable(command: str, cwd: str) -> bool:
    if not isinstance(command, str) or not command.strip():
        return False
    words = _tokens(command)
    if not words:
        return False
    if _ENV_ASSIGN.fullmatch(words[0]):
        return False  # N1: any NAME=value prefix (HOME, XDG_CONFIG_HOME, APPDATA ... redirect config loads)
    exe, args = words[0], words[1:]
    if not re.fullmatch(r"[a-z][a-z0-9-]*", exe):
        return False  # no dots, separators or drive letters in the command word (M2)
    if exe == "git":
        return _git_ok(args, cwd)
    if exe == "find":
        return _find_ok(args, cwd)
    if exe in ("python", "python3", "py", "npm", "dotnet"):
        return _runner_ok(exe, args, cwd)
    if exe == "rg" and args == ["--files"]:
        return True  # lists names only (respects ignore files), reads no content
    if exe in ("cp", "mv"):
        return _cp_mv_ok(exe, args, cwd)
    spec = _SIMPLE.get(exe)
    return spec is not None and _args_ok(args, spec, cwd)


# --- MCP and dispatch ----------------------------------------------------------------------------------

def mcp_allowable(tool_name: str, approved: Any = ()) -> bool:
    """I8: only exact names the owner listed in config ``voice.mcp_tools`` (default none), and each must
    still look like a read tool with no risky word."""
    name = tool_name or ""
    if not isinstance(approved, (list, tuple, set, frozenset)) or name not in approved:
        return False
    if not _MCP_NAME.fullmatch(name) or name.count("__") != 2:
        return False
    return not _RISKY_MCP_WORDS.search(name)


def voice_allowable(tool_name: str, target: str, cwd: str, mcp_tools: Any = ()) -> bool:
    """``target``: the shell command (Bash) or the file path (Write/Edit/MultiEdit); unused for MCP.
    ``mcp_tools``: config ``voice.mcp_tools``."""
    try:
        name = tool_name or ""
        if name == "Bash":
            return shell_allowable(target, cwd)
        if name in FILE_TOOLS:
            return path_ok(target, cwd)
        if name.startswith("mcp__"):
            return mcp_allowable(name, mcp_tools)
        return False  # PowerShell, NotebookEdit, WebFetch, unknown tools, missing name
    except Exception:  # noqa: BLE001 - any classifier failure is deny-only (I9)
        log.exception("voice_allowable failed; deny-only")
        return False


def risky_tool(tool_name: str, tool_input_text: str, cwd: str = "", mcp_tools: Any = ()) -> bool:
    """Compatibility name: risky == not voice-allowable (fail closed)."""
    return not voice_allowable(tool_name, tool_input_text, cwd, mcp_tools)


def render_tool_call(tool_name: str, tool_input: dict) -> str:
    """Server-side copy of the bridge's questions.tool_call_text: the body must equal it exactly (M3)."""
    if tool_name in ("Bash", "PowerShell") and isinstance(tool_input.get("command"), str):
        desc = tool_input.get("description")
        if desc in GENERIC_DESCRIPTIONS:
            desc = None
        return f"{tool_input['command']}" + (f"\n\n({desc})" if desc else "")
    key = "notebook_path" if tool_name == "NotebookEdit" else "file_path"
    if tool_name in ("Write", "Edit", "MultiEdit", "NotebookEdit") and isinstance(tool_input.get(key), str):
        rest = {k: v for k, v in tool_input.items() if k != key}
        return f"{tool_input[key]}\n{json.dumps(rest, indent=1, ensure_ascii=False)}"
    return json.dumps(tool_input, indent=1, ensure_ascii=False)


def _target_for(kind: str, tool: str, body: str, d: dict) -> str | None:
    """The command / path the shown body stands for, or None (deny-only) if the full tool input is not
    present or does not render to exactly the shown body. Relay previews never carry the full input (I7)."""
    ti = d.get("tool_input")
    if kind != "permission" or not isinstance(ti, dict):
        return None
    if render_tool_call(tool, ti) != body:
        return None
    if tool == "Bash":
        v = ti.get("command")
    elif tool in FILE_TOOLS:
        v = ti.get("file_path")
    else:
        v = ""
    return v if isinstance(v, str) else None


def _same_dir(a: str, b: str) -> bool:
    if _WIN_ABS.match(a) or _WIN_ABS.match(b):
        return ntpath.normcase(ntpath.normpath(a)).rstrip("\\") == ntpath.normcase(ntpath.normpath(b)).rstrip("\\")
    return posixpath.normpath(a) == posixpath.normpath(b)


def question_allowable(kind: str, tool: str, body: str, d: dict, session: Any, registered_cwd: str | None,
                       mcp_tools: Any = ()) -> bool:
    """Whole decision for one permission/relay question; any error is deny-only."""
    try:
        if not tool:
            return False
        q_cwd = d.get("cwd") if isinstance(d.get("cwd"), str) else ""
        s_cwd = session.get("cwd") if isinstance(session, dict) and isinstance(session.get("cwd"), str) else ""
        cwd = q_cwd or s_cwd
        if not cwd:
            return False
        for other in (s_cwd, registered_cwd or ""):
            if other and not _same_dir(cwd, other):
                return False  # M1: the question's cwd must be the session's
        target = _target_for(kind, tool, body, d)
        return target is not None and voice_allowable(tool, target, cwd, mcp_tools)
    except Exception:  # noqa: BLE001
        log.exception("question classification failed; deny-only")
        return False


def token_ok(header: Any, token: str) -> bool:
    """``Authorization: Bearer <token>`` check, constant time; an empty configured token never matches."""
    if not token or not isinstance(header, str):
        return False
    scheme, _, got = header.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(got.strip().encode("utf-8", "replace"), token.encode("utf-8"))


def wait_s(raw: Any) -> int:
    """``?wait=`` in seconds, clamped to 0..WAIT_CAP_S; missing or junk -> DEFAULT_WAIT_S (then capped)."""
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = DEFAULT_WAIT_S
    return max(0, min(WAIT_CAP_S, n))


class BadRequest(ValueError):
    pass


def _str(d: dict, key: str, limit: int, *, default: str | None = None) -> str:
    v = d.get(key, default)
    if not isinstance(v, str):
        raise BadRequest(f"question.{key} must be a string")
    if len(v) > limit:
        raise BadRequest(f"question.{key} is longer than {limit} chars")
    return v


def build_question(d: Any, session: Any = None, registered_cwd: str | None = None,
                   mcp_tools: Any = ()) -> Question:
    """Validate the bridge's Question (CONTRACT §3.2) and rebuild it with server-side invariants.

    ``session`` (the POST's session object) supplies the cwd when the question has none;
    ``registered_cwd`` (from PUT /v1/sessions) must match it when known."""
    if not isinstance(d, dict):
        raise BadRequest("question must be an object")
    qid = d.get("id")
    if not isinstance(qid, str) or not _ID.fullmatch(qid):
        raise BadRequest("question.id missing or malformed")
    if d.get("source") != "laptop":
        raise BadRequest("question.source must be 'laptop'")
    kind = d.get("kind")
    if kind not in KINDS:
        raise BadRequest(f"question.kind must be one of {sorted(KINDS)}")
    title = _str(d, "title", TITLE_MAX)
    body = _str(d, "body", BODY_MAX, default="")
    raw_opts = d.get("options", [])
    if not isinstance(raw_opts, list) or len(raw_opts) > OPTIONS_MAX:
        raise BadRequest("question.options must be a list")
    options: list[Option] = []
    for o in raw_opts:
        if not (isinstance(o, dict) and isinstance(o.get("id"), str) and isinstance(o.get("label"), str)
                and 0 < len(o["id"]) <= LABEL_MAX and len(o["label"]) <= LABEL_MAX):
            raise BadRequest("question.options entries need string id and label")
        options.append(Option(o["id"], o["label"]))
    if kind in ("permission", "relay"):
        # The exact tool call goes in a code artifact (shown verbatim); the verdict options are fixed.
        # Only an allowlisted call (voice_allowable) keeps Allow; anything else is deny-only, so no allow can
        # come back to the bridge and, unless the owner denies, the hook times out and the terminal decides.
        tool = d.get("tool_name")
        if tool is not None and (not isinstance(tool, str) or len(tool) > TOOL_NAME_MAX):
            raise BadRequest("question.tool_name must be a string")
        if not tool:
            m = _TITLE_TOOL.search(title)
            tool = m.group(1) if m else ""
        if not question_allowable(kind, tool, body, d, session, registered_cwd, mcp_tools):
            return Question(id=qid, source="laptop", title=title, body=KEYBOARD_HINT,
                            options=list(DENY_ONLY_OPTIONS), artifact=Artifact("code", "", body),
                            item_class=None, voice_approvable=False, kind=kind)
        return Question(id=qid, source="laptop", title=title, body="", options=list(PERMISSION_OPTIONS),
                        artifact=Artifact("code", "", body), item_class=None, voice_approvable=True, kind=kind)
    return Question(id=qid, source="laptop", title=title, body=body, options=options,
                    artifact=Artifact("none"), item_class=None, voice_approvable=True, kind=kind)


def _clean_session(s: Any) -> dict:
    if not isinstance(s, dict):
        return {}
    return {str(k)[:64]: v[:512] for k, v in s.items() if isinstance(v, str)}


def lane_allowable(tool_name: str, tool_input: dict, cwd: str, *, exact: bool, deny_tools: Any = (),
                   mcp_tools: Any = ()) -> bool:
    """DragonOS (new): may the owner allow this lane tool call by voice? Only when the shown input is the
    whole call (``exact``), the tool is not in config ``voice.deny_tools`` and ``voice_allowable`` passes
    for its target (the Bash command, the file tool's ``file_path``, "" otherwise). Fail closed: any error
    or a non-string target is deny-only."""
    try:
        if not exact or tool_name in deny_tools:
            return False
        if tool_name == "Bash":
            target = tool_input["command"]
        elif tool_name in FILE_TOOLS:
            target = tool_input["file_path"]
        else:
            target = ""
        if not isinstance(target, str):
            return False
        return voice_allowable(tool_name, target, cwd, mcp_tools)
    except Exception:  # noqa: BLE001 - any failure is deny-only
        log.exception("lane_allowable failed; deny-only")
        return False


def stored_allowable(extra: Any, body: Any) -> bool:
    """DragonOS (Plan 4c Task 4): may the TV allow this stored laptop item by voice? The one test for
    both the TV queue's chips and ``answer_item``'s gate: the classifier said so when it was filed
    (``extra.voice_allowable is True``), the full tool input was kept and it still renders to exactly
    the body the owner reads. A relay (no ``tool_input``), an edited body or any error is deny-only."""
    try:
        if not isinstance(extra, dict) or extra.get("voice_allowable") is not True:
            return False
        tool, tool_input = extra.get("tool_name"), extra.get("tool_input")
        if not isinstance(tool, str) or not tool or not isinstance(tool_input, dict):
            return False
        return isinstance(body, str) and render_tool_call(tool, tool_input) == body
    except Exception:  # noqa: BLE001 - any failure is deny-only
        log.exception("stored_allowable failed; deny-only")
        return False
