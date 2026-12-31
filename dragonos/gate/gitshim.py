"""The git decider (spec "What the git shim decides"; rulings V-1, V-11, V-12): argv and env half, pure, no network.

``decide_git_argv`` reads argv (without the leading ``git``) after the shell has expanded it, the cwd, the env the
real git would get, and the session's ``modes._Paths`` (``None`` skips the path checks). The ungated hook calls it
too (``modes._git_reason``, Task 10) with the segment's ``VAR=value`` prefixes as env and its own ``_Paths``.

Global options are read with git's own grammar (``git.c handle_options``): ``-C``/``-c``/``--git-dir``/... take the
next word (the long ones also ``=value``), ``--help``/``-h``/``--version``/``-v`` end the options, and an option git
does not know makes git exit; the decider lists it rather than guess how a newer git routes it. Subcommand options
are read the way parse-options reads them: a single-dash word is a run of letters up to the first value letter
(``-qu sh`` is ``-q -u sh``), and a long option counts under any prefix (``--upload-p``). Where the reading is
uncertain it fails safe: value words are scanned as options too and ``--`` does not stop the scan, so the only
cost of a misread is a card.

Listed: an env command runner (``ENV_RUNNERS``, set at all: V-11 strips the host's own), an env or ``-c`` config
key from the 0.13.1 list (``modes._git_key_listed``) or ``_EXTRA_KEYS`` (the host's credential helper values
exempt, V-12), another config file through the env, ``GIT_DIR``/``GIT_WORK_TREE``/``GIT_COMMON_DIR``/``-C``/
``--git-dir``/``--work-tree`` outside the folder and roots, ``--exec-path=``, ``config`` writes to listed keys and
``config --edit``, ``remote add|set-url|set-head|rename``, ``symbolic-ref`` writes under ``refs/remotes/``,
``send-pack``/``http-push``, ``difftool|mergetool -x|--extcmd``, ``rebase -x|--exec``, ``clone|fetch|pull|
ls-remote -u|--upload-pack``, ``--receive-pack``/``--exec``, ``clone --template``/``-c``/``--config``,
``submodule foreach``, ``bisect run``, ``filter-branch``, ``for-each-repo``, ``ext::``/``fd::`` transports, and a
subcommand that is not a git built-in (an alias or a ``git-<name>`` program; case-sensitive, as git's lookup).
``push`` passes otherwise: ``measure_push`` measures it.

The push measurement (spec "What the git shim decides", rulings V-1, V-4, V-5): ``measure_push`` runs the real git
with ``--dry-run --porcelain`` after ``push`` and reads the flag column after every other source of push config has
applied (``remote.<name>.push``, ``GIT_CONFIG_*``, ``.git/config``, abbreviated options, glob refspecs); the remote's
default branch comes from ``git ls-remote --symref <url> HEAD`` on every measured push (no cache: a file the model
can write would reopen R-H2). ``push_effect`` turns that into the listed effect; ``is_local_remote`` is V-1's test
for the remotes that are never listed.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from typing import Callable, Mapping

from dragonos.gate.effects import Effect
from dragonos.lanes import modes

# Set at all in the env the real git gets, each runs a command (V-11: session_env strips the host's own).
ENV_RUNNERS = ("GIT_SSH_COMMAND", "GIT_SSH", "GIT_PROXY_COMMAND", "GIT_EXTERNAL_DIFF", "GIT_ASKPASS", "GIT_EXEC_PATH")
# The values ``strip_git_runner_env`` popped from the host's os.environ (first value wins), so host-side git
# (``claudehome.sync.git_env``, M-5) can still see the owner's GIT_SSH_COMMAND. Never passed to a child env.
POPPED_RUNNERS: dict[str, str] = {}
# credential.helper values ignored by the env config rule, on top of the host's own env shape (``_host_cred_env``).
# The shim runs in its own process, so the host cannot fill this at run time (fix round 1); it stays empty.
HOST_CRED_HELPER_VALUES: frozenset[str] = frozenset()
_GH_HELPER_RE = re.compile(r'^!"(?P<gh>[^"]+)" auth git-credential$')

_ENV_PATHS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")
_ENV_CONFIG_FILES = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG")
_DEVICES = frozenset({"/dev/null", "nul"})
_MAX_ENV_CONFIG = 4096

_GLOBAL_TERMINAL = frozenset({"--help", "-h", "--version", "-v"})
_GLOBAL_BOOL = frozenset({"-p", "--paginate", "-P", "--no-pager", "--no-replace-objects", "--bare",
                          "--literal-pathspecs", "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs",
                          "--no-optional-locks", "--no-lazy-fetch", "--no-advice", "--html-path", "--man-path",
                          "--info-path", "--exec-path"})
_GLOBAL_PATHS = ("-C", "--git-dir", "--work-tree")

# Command-running or path keys beyond the 0.13.1 list (fail safe: an honest -c rarely sets them).
_EXTRA_SECTIONS = frozenset({"protocol", "hook", "sendemail", "browser", "man"})
_EXTRA_KEYS = frozenset({"init.templatedir", "core.worktree", "core.alternaterefscommand", "web.browser"})
_EXTRA_LAST = {"remote": frozenset({"uploadpack", "vcs"}), "submodule": frozenset({"update"})}

_TRANSPORT_RE = re.compile(r"^(?:-[^=]*=)?(ext|fd)::", re.IGNORECASE)
_RUNNER_LONG_ANY = ("--exec", "--upload-pack", "--receive-pack")   # any subcommand, full names (0.13.1)


class _Opts:
    """One subcommand's parse-options shape: value letters (take the rest or the next word), optional-value letters
    (take only the glued rest), the dangerous short letters and long names: ``runner`` runs a command, ``config``
    takes ``key=value`` whose key is checked."""

    def __init__(self, values: str = "", optional: str = "", runner_short: str = "", config_short: str = "",
                 runner_long: tuple[str, ...] = (), config_long: tuple[str, ...] = ()):
        self.values, self.optional = values, optional
        self.runner_short, self.config_short = runner_short, config_short
        self.runner_long, self.config_long = runner_long, config_long


_SUB_OPTS = {
    "clone": _Opts(values="obucj", runner_short="u", config_short="c",
                   runner_long=("--upload-pack", "--template"), config_long=("--config",)),
    "init": _Opts(runner_long=("--template",)),
    # fetch -u is --update-head-ok; listed anyway (spec: "clone|fetch|ls-remote -u"), a card at worst.
    "fetch": _Opts(values="jo", runner_short="u", runner_long=("--upload-pack",)),
    "pull": _Opts(values="josX", optional="S", runner_short="u", runner_long=("--upload-pack",)),
    "ls-remote": _Opts(values="o", runner_short="u", runner_long=("--upload-pack",)),
    "archive": _Opts(values="o", runner_long=("--exec",)),
    "push": _Opts(values="o", runner_long=("--receive-pack", "--exec")),
    "difftool": _Opts(values="t", runner_short="x", runner_long=("--extcmd",)),
    "mergetool": _Opts(values="tO", runner_short="x", runner_long=("--extcmd",)),
    "rebase": _Opts(values="sXC", optional="S", runner_short="x", runner_long=("--exec",)),
}

_CONFIG_WRITE_VERBS = frozenset({"set", "unset", "rename-section", "remove-section"})
_CONFIG_READ_VERBS = frozenset({"get", "list"})
_CONFIG_SECTION_OPS = ("--rename-section", "--remove-section")


def split_globals(argv: list[str]) -> tuple[list[str], str | None, list[str]]:
    """(the global option words, the subcommand or None, the words after it), as ``git.c`` reads them: a value
    option (``modes._GIT_VALUE_OPTS``) takes the next word; ``--help``/``-h``/``--version``/``-v`` end the options
    and are returned as the subcommand; the first word not starting with ``-`` (``""`` included) is the
    subcommand. Unknown options stay in the globals (git exits on them; the decider lists them)."""
    globals_: list[str] = []
    i, n = 0, len(argv)
    while i < n:
        a = argv[i]
        if not a.startswith("-") or a in _GLOBAL_TERMINAL:
            return globals_, a, list(argv[i + 1:])
        if a in modes._GIT_VALUE_OPTS:
            globals_.extend(argv[i:i + 2])
            i += 2
            continue
        globals_.append(a)
        i += 1
    return globals_, None, []


def _read_globals(globals_: list[str]) -> list[tuple[str, str | None]]:
    """(option, value) pairs; an option git does not know comes back as ``("?", word)``."""
    out: list[tuple[str, str | None]] = []
    i, n = 0, len(globals_)
    while i < n:
        a = globals_[i]
        name, eq, val = a.partition("=")
        if a in modes._GIT_VALUE_OPTS:
            out.append((a, globals_[i + 1] if i + 1 < n else None))
            i += 2
            continue
        if eq and name.startswith("--") and (name in modes._GIT_VALUE_OPTS or name in ("--exec-path",
                                                                                      "--list-cmds")):
            out.append((name, val))
        elif a in _GLOBAL_BOOL:
            out.append((a, None))
        else:
            out.append(("?", a))
        i += 1
    return out


def _key_listed(key: str) -> bool:
    if modes._git_key_listed(key):
        return True
    k = key.lower().strip()
    parts = k.split(".")
    if parts[0] in _EXTRA_SECTIONS or k in _EXTRA_KEYS:
        return True
    return len(parts) >= 3 and parts[-1] in _EXTRA_LAST.get(parts[0], ())


# Sections that hold a listed key (the 0.13.1 list and the extras above): renaming one into place or removing one
# adds or drops that key (Task 10 ruling: ``--rename-section``/``--remove-section`` of a listed section is listed).
_LISTED_SECTIONS = (modes._GIT_KEY_SECTIONS | _EXTRA_SECTIONS | frozenset(_EXTRA_LAST)
                    | frozenset(k.split(".")[0] for k in modes._GIT_KEYS | _EXTRA_KEYS)
                    | frozenset(s for s, _ in modes._GIT_RUN_PAIRS)
                    | frozenset({"remote", "branch", "uploadpack", "diff"}))


def _section_listed(name: str) -> bool:
    """``name`` (``remote.origin``, ``alias``, ``core``) is a section, or the subsection of one, that can hold a
    listed key."""
    return name.lower().strip().split(".")[0] in _LISTED_SECTIONS


def _label(sub: str | None) -> str:
    return "git" if sub is None else "git " + shlex.quote(sub)


def _path_effect(pairs: list[tuple[str, str | None]], cwd: str, env: Mapping[str, str],
                 paths: modes._Paths) -> Effect | None:
    git_cwd = cwd
    checks: list[tuple[str, str]] = []
    for opt, val in pairs:
        if opt == "-C" and val:
            git_cwd = paths.resolve(val, git_cwd)
            if not paths.inside(git_cwd):
                return Effect("git-path", f"git -C {val}: {git_cwd} is outside the session folder")
        elif opt in _GLOBAL_PATHS and val:
            checks.append((f"git {opt}={val}", val))
    for name in _ENV_PATHS:
        val = env.get(name)
        if val:
            checks.append((f"{name}={val}", val))
    for label, val in checks:
        p = paths.resolve(val, git_cwd)
        if not paths.inside(p):
            return Effect("git-path", f"{label}: {p} is outside the session folder")
    return None


def _env_config(env: Mapping[str, str]) -> list[tuple[str, str | None]] | None:
    """The (key, value) pairs git reads from ``GIT_CONFIG_COUNT``/``_KEY_n``/``_VALUE_n`` and
    ``GIT_CONFIG_PARAMETERS``; None when git would not parse them (fail safe: listed)."""
    pairs: list[tuple[str, str | None]] = []
    count = env.get("GIT_CONFIG_COUNT")
    if count is not None:
        if not count.strip():
            n = 0
        elif re.fullmatch(r"\s*\+?\d+", count):
            n = min(int(count.strip().lstrip("+")), _MAX_ENV_CONFIG)
        else:
            return None                                  # git dies "bogus count"; an odd value is M's
        for i in range(n):
            key = env.get(f"GIT_CONFIG_KEY_{i}")
            if key is None:
                break                                    # git dies "missing config key": nothing runs
            pairs.append((key, env.get(f"GIT_CONFIG_VALUE_{i}")))
    params = env.get("GIT_CONFIG_PARAMETERS")
    if params:
        try:
            words = shlex.split(params)
        except ValueError:
            return None
        for w in words:
            key, eq, val = w.partition("=")
            pairs.append((key, val if eq else None))
            if eq:
                pairs.append((w.rpartition("=")[0], w.rpartition("=")[2]))   # a key holding "=": both readings
    return pairs


def _host_cred_env(env: Mapping[str, str]) -> bool:
    """V-12: the env shape the laptop host injects (``install.cred_helper_env``) and nothing else: exactly
    ``GIT_CONFIG_COUNT=2``, both keys ``credential.helper``, value 0 empty, value 1 ``!"<path>" auth git-credential``
    with an absolute ``<path>`` (no ``$``, backtick, quote or newline) whose basename is ``gh``/``gh.exe``. The shim
    derives it from the env alone, so it recognises the shape, not the host's own path: it does NOT protect against
    the model writing the same shape with a path of its own (``/tmp/x/gh``). By design:
    that gains the model nothing its own Bash lacks (laptop sessions already hold ``GH_TOKEN``; the shim gates git
    effects, not code execution), so the path is not pinned. Only the ``GIT_CONFIG_KEY_0/1`` pairs of
    ``GIT_CONFIG_COUNT`` are exempt (see ``_env_effect``); a ``GIT_CONFIG_PARAMETERS`` pair never is."""
    if env.get("GIT_CONFIG_COUNT", "").strip() != "2":
        return False
    if env.get("GIT_CONFIG_KEY_0") != "credential.helper" or env.get("GIT_CONFIG_KEY_1") != "credential.helper":
        return False
    if env.get("GIT_CONFIG_VALUE_0") != "":
        return False
    m = _GH_HELPER_RE.match(env.get("GIT_CONFIG_VALUE_1") or "")
    if not m:
        return False
    path = m.group("gh")
    if re.search(r"[$`\"\n\r]", path) or not re.match(r"^(?:/|[A-Za-z]:[\\/]|\\\\)", path):
        return False
    base = re.split(r"[\\/]", path)[-1].lower()
    return base in ("gh", "gh.exe")


def _env_effect(env: Mapping[str, str], sub: str | None) -> Effect | None:
    label = _label(sub)
    for name in ENV_RUNNERS:
        if name in env:
            return Effect("git-runner", f"{name}={shlex.quote(env[name])} runs a command inside {label}")
    if "GIT_TEMPLATE_DIR" in env:
        return Effect("git-runner", f"GIT_TEMPLATE_DIR={shlex.quote(env['GIT_TEMPLATE_DIR'])} can install hooks "
                                    f"for {label}")
    allow = env.get("GIT_ALLOW_PROTOCOL", "")
    if re.search(r"(?:^|:)\s*(?:ext|fd)\s*(?::|$)", allow, re.IGNORECASE):
        return Effect("git-runner", f"GIT_ALLOW_PROTOCOL={shlex.quote(allow)} allows a command transport")
    for name in _ENV_CONFIG_FILES:
        val = env.get(name)
        if val and val.strip().lower() not in _DEVICES:
            return Effect("git-config", f"{name}={shlex.quote(val)} points {label} at another config file")
    pairs = _env_config(env)
    if pairs is None:
        return Effect("git-config", f"{label} with a GIT_CONFIG_* environment git cannot read")
    # The host-shape exemption covers pairs 0 and 1 only: ``_env_config`` yields the GIT_CONFIG_COUNT pairs first
    # (the shape guarantees both keys exist), then every GIT_CONFIG_PARAMETERS pair, which is never exempt.
    host_shape = _host_cred_env(env)
    for i, (key, val) in enumerate(pairs):
        if key.lower().strip() == "credential.helper" and (val in HOST_CRED_HELPER_VALUES
                                                           or (host_shape and i < 2)):
            continue
        if _key_listed(key):
            return Effect("git-config", f"{label} with {key} set through the environment")
    return None


def _globals_effect(pairs: list[tuple[str, str | None]]) -> Effect | None:
    for opt, val in pairs:
        if opt == "?":
            return Effect("git-runner", f"git {val} is an option the gate does not read")
        if opt == "--exec-path" and val is not None:
            return Effect("git-runner", f"git --exec-path={val} runs other git programs")
        if opt in ("-c", "--config-env") and val is not None:
            key = val.partition("=")[0] if opt == "-c" else val.rpartition("=")[0]
            if _key_listed(key) or (opt == "--config-env" and _key_listed(val.partition("=")[0])):
                return Effect("git-config", f"git {opt} {key}")
    return None


def _long_hit(name: str, longs: tuple[str, ...]) -> str | None:
    """The long option of ``longs`` that ``name`` spells, in full or as a prefix (parse-options abbreviations)."""
    if len(name) < 3:
        return None
    return next((full for full in longs if full.startswith(name)), None)


def _options_effect(sub: str, rest: list[str], opts: _Opts) -> Effect | None:
    for i, w in enumerate(rest):
        nxt = rest[i + 1] if i + 1 < len(rest) else ""
        if w.startswith("--"):
            name, eq, val = w.partition("=")
            full = _long_hit(name, opts.runner_long)
            if full:
                return Effect("git-runner", f"git {sub} {full} runs a command")
            full = _long_hit(name, opts.config_long)
            if full:
                key = (val if eq else nxt).partition("=")[0]
                if _key_listed(key):
                    return Effect("git-config", f"git {sub} {full} {key}")
            continue
        if not w.startswith("-") or len(w) < 2:
            continue
        for j in range(1, len(w)):
            letter, glued = w[j], w[j + 1:]
            if letter in opts.runner_short:
                return Effect("git-runner", f"git {sub} -{letter} runs a command")
            if letter in opts.config_short:
                key = (glued.removeprefix("=") if glued else nxt).partition("=")[0]
                if _key_listed(key):
                    return Effect("git-config", f"git {sub} -{letter} {key}")
                break
            if letter in opts.values or letter in opts.optional:
                break                                    # the rest of the word is this letter's value
    return None


def _config_effect(rest: list[str]) -> Effect | None:
    """``git config`` that writes, unsets, renames or edits a listed key; reads pass. Long options count under any
    prefix; every positional is checked as a key (a misread value flag cannot hide one)."""
    pos: list[str] = []
    write = read = edit = section = False
    skip = False
    for a in rest:
        if skip:
            skip = False
            continue
        if a in modes._GIT_CONFIG_VALUE_FLAGS:
            skip = True
            continue
        if a.startswith("--"):
            name = a.partition("=")[0]
            if name in modes._GIT_CONFIG_READ:
                read = True
            elif name == "--edit" or _long_hit(name, ("--edit",)) and not _long_hit(name, ("--expiry-date",)):
                edit = True
            elif _long_hit(name, tuple(modes._GIT_CONFIG_WRITE)):
                write = True
                section = section or bool(_long_hit(name, _CONFIG_SECTION_OPS))
            continue
        if a.startswith("-") and len(a) > 1:
            for letter in a[1:]:
                if letter == "e":
                    edit = True
                elif letter == "l":
                    read = True
                elif letter == "f":
                    break
            continue
        pos.append(a)
    verb = pos[0] if pos and pos[0] in (_CONFIG_WRITE_VERBS | _CONFIG_READ_VERBS | {"edit"}) else None
    if verb:
        pos = pos[1:]
        edit = edit or verb == "edit"
        write = write or verb in _CONFIG_WRITE_VERBS
        read = read or verb in _CONFIG_READ_VERBS
        section = section or verb in ("rename-section", "remove-section")
    if edit:
        return Effect("git-config", "git config --edit")
    if not write and (read or len(pos) < 2):
        return None
    for k in pos:
        if _key_listed(k) or (section and (_section_listed(k) or k.lower().startswith("remote"))):
            return Effect("git-config", f"git config {k}")
    return None


def _positionals(rest: list[str], value_flags: frozenset[str] = frozenset()) -> list[str]:
    out: list[str] = []
    skip = False
    for a in rest:
        if skip:
            skip = False
        elif a in value_flags:
            skip = True
        elif not a.startswith("-"):
            out.append(a)
    return out


def decide_git_argv(argv: list[str], cwd: str, env: Mapping[str, str],
                    paths: modes._Paths | None) -> Effect | None:
    """The listed effect of ``git <argv>`` run in ``cwd`` with ``env``, or None when it passes (``push`` included:
    Task 4 measures it). ``paths=None`` skips the path checks. Env names are read case-blind (Windows env is)."""
    argv = list(argv)
    envu = {k.upper(): v for k, v in env.items()}
    globals_, sub, rest = split_globals(argv)
    pairs = _read_globals(globals_)
    if paths is not None:
        e = _path_effect(pairs, cwd, envu, paths)
        if e:
            return e
    e = _env_effect(envu, sub) or _globals_effect(pairs)
    if e or sub is None or sub in _GLOBAL_TERMINAL:
        return e
    for w in rest:
        m = _TRANSPORT_RE.match(w)
        if m:
            return Effect("git-runner", f"git {sub} {w}: an {m.group(1).lower()}:: transport runs a command")
    for w in rest:
        if w.startswith(_RUNNER_LONG_ANY) and not w.startswith("--exec-path"):
            return Effect("git-runner", f"git {sub} {w.partition('=')[0]} runs a command")
    if sub == "push":
        for w in rest:                               # the whole argv, `--` or not (fail safe)
            name = w.partition("=")[0]
            if len(name) >= 6 and "--no-dry-run".startswith(name):
                return Effect("git-push", "git push --no-dry-run cannot be measured")
    opts = _SUB_OPTS.get(sub)
    if opts:
        e = _options_effect(sub, rest, opts)
        if e:
            return e
    if sub == "config":
        return _config_effect(rest)
    if sub in ("send-pack", "http-push"):
        return Effect("git-push", f"git {sub} pushes without the push measurement")
    if sub in ("filter-branch", "for-each-repo"):
        return Effect("git-runner", f"git {sub} runs commands")
    pos = _positionals(rest)
    if (sub, pos[0] if pos else "") in (("submodule", "foreach"), ("bisect", "run")):
        return Effect("git-runner", f"git {sub} {pos[0]} runs a command")
    if sub == "remote":
        if pos and pos[0] in ("add", "set-url", "set-head", "rename"):
            return Effect("git-remote", f"git remote {pos[0]}")
        return None
    if sub == "symbolic-ref":
        pos = _positionals(rest, frozenset({"-m"}))
        delete = any(a == "-d" or (a.startswith("--d") and "--delete".startswith(a)) for a in rest)
        if pos and pos[0].lower().startswith("refs/remotes/") and (len(pos) >= 2 or delete):
            return Effect("git-remote", f"git symbolic-ref {pos[0]}")
        return None
    if sub not in modes._GIT_KNOWN:
        return Effect("git-runner", f"{_label(sub)} is not a git command the gate knows (an alias?)")
    return None


# ---- the push measurement (Task 4) ----------------------------------------------------------------------------

# The transports the measurement may use. GIT_ALLOW_PROTOCOL overrides every protocol.*.allow in config, so an
# ``ext::``/``fd::`` remote (or an ``insteadOf`` that rewrites to one) written into .git/config cannot run its
# command while the push is measured (Task 3 flag, by design).
MEASURE_PROTOCOLS = "file:git:http:https:ssh"
# Env the measurement holds whatever the caller's env says (none of it changes what the push would do).
_MEASURE_ENV = {"GIT_ALLOW_PROTOCOL": MEASURE_PROTOCOLS, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never",
                "LC_ALL": "C"}
# git's own usage error for a bare `git push` on a branch with no upstream (exit 128): passes so git prints it.
_NO_UPSTREAM_RE = re.compile(r"^fatal: The current branch .+ has no upstream branch\.$")
_PUSH_FLAGS = frozenset(" +-*=!")
_LANDS = frozenset(" *")                     # a fast-forward or a new ref: lands without being forced or deleted


@dataclass
class RefUpdate:
    """One porcelain line: ``flag`` (`` `` fast-forward, ``+`` forced, ``-`` deleted, ``*`` new, ``=`` up to date,
    ``!`` rejected), ``src:dst`` and git's summary. ``lost``: commits a forced update drops, when the old commit is
    known locally (``git rev-list --count new..old``)."""
    flag: str
    src: str
    dst: str
    summary: str
    lost: int | None = None


@dataclass
class PushResult:
    """What the dry run said. ``url``: the first ``To <url>`` (``urls`` holds every one: a remote may carry several
    push URLs); ``default``: the remote's default branch (None when unknown or not asked: V-5 skips the round trip
    when the dry run already lists a force or a delete); ``error``: git's last stderr line when the dry run failed
    with nothing a rejection explains; ``porcelain``: git's stdout (the remembered-allow key, V-4); ``remote``: the
    remote's name as the push named it (display, and the default-branch query: the printed ``To`` url is
    anonymised by git, so it is never queried); ``returncode``: the dry run's exit code."""
    url: str | None
    updates: list[RefUpdate]
    default: str | None
    error: str | None
    porcelain: str
    remote: str | None = None
    urls: list[str] = field(default_factory=list)
    returncode: int | None = None


def _measure_env(env: Mapping[str, str]) -> dict[str, str]:
    """``env`` laid over this process's own environ (the shim passes its environ, so the dry run sees what the real
    git will), then ``_MEASURE_ENV`` on top. Windows names are case-blind: keys fold to upper case there."""
    fold = (lambda k: k.upper()) if os.name == "nt" else (lambda k: k)
    out = {fold(k): v for k, v in os.environ.items()}
    out.update({fold(k): v for k, v in env.items()})
    out.update(_MEASURE_ENV)
    return out


def _kill_tree(p: subprocess.Popen) -> None:
    """Kill ``p`` and what it started (``git-remote-https``, ``ssh``, a credential helper): a grandchild holding the
    pipes would otherwise outlive the timeout. POSIX: the process group ``p`` leads; Windows: ``taskkill /T``."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=10)
        else:
            import signal
            os.killpg(p.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        p.kill()
    except OSError:
        pass


def _run(cmd: list[str], cwd: str, env: dict[str, str], deadline: float) -> subprocess.CompletedProcess:
    """Run ``cmd`` within ``deadline``; on timeout the whole process tree is killed and TimeoutExpired raised."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired(cmd, 0)
    extra = {} if os.name == "nt" else {"start_new_session": True}
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", **extra)
    try:
        out, err = p.communicate(timeout=left)
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        try:
            p.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError):
            pass
        raise
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def _parse_porcelain(out: str) -> tuple[list[str], list[RefUpdate]]:
    """(the ``To <url>`` urls, the ref lines after them). A line is ``<flag>\\t<src>:<dst>\\t<summary>``."""
    urls: list[str] = []
    ups: list[RefUpdate] = []
    for line in out.splitlines():
        if line.startswith("To "):
            urls.append(line[3:].strip())
            continue
        if not urls or len(line) < 2 or line[0] not in _PUSH_FLAGS or line[1] != "\t":
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        src, _, dst = parts[1].rpartition(":")
        ups.append(RefUpdate(line[0], src, dst, "\t".join(parts[2:])))
    return urls, ups


def _parse_symref(out: str) -> str | None:
    for line in out.splitlines():
        ref, _, name = line.partition("\t")
        if name.strip() == "HEAD" and ref.startswith("ref: refs/heads/"):
            return ref[len("ref: refs/heads/"):].strip() or None
    return None


def _last_error(stderr: str, rc: int) -> str:
    """git's message: its last ``fatal:``/``error:`` line, else its last line, else the exit code."""
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.startswith(("fatal:", "error:")):
            return ln
    return lines[-1] if lines else f"git exited {rc}"


def _ls_remote_default(git: str, globals_: list[str], url: str, cwd: str, env: dict[str, str],
                       deadline: float) -> str | None:
    """The default branch ``url`` advertises (``ls-remote --symref --upload-pack=git-upload-pack <url> HEAD``), None
    when it cannot say. ``--upload-pack`` is pinned so no configured ``uploadpack`` runs, whatever ``url`` names."""
    if not url or url.startswith("-"):
        return None
    try:
        p = _run([git, *globals_, "ls-remote", "--symref", "--upload-pack=git-upload-pack", url, "HEAD"], cwd, env,
                 deadline)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return _parse_symref(p.stdout) if p.returncode == 0 else None


def _git_out(git: str, globals_: list[str], args: list[str], cwd: str, env: dict[str, str],
             deadline: float) -> str | None:
    try:
        p = _run([git, *globals_, *args], cwd, env, deadline)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


_PUSH_VALUE_LONG = ("--repo", "--push-option", "--receive-pack", "--exec")


def _push_repository(rest: list[str]) -> str | None:
    """The ``<repository>`` the push names: its first positional, else ``--repo``'s value."""
    repo_opt: str | None = None
    i, n = 0, len(rest)
    while i < n:
        w = rest[i]
        if w == "--":
            return rest[i + 1] if i + 1 < n else repo_opt
        if w.startswith("--"):
            name, eq, val = w.partition("=")
            full = _long_hit(name, _PUSH_VALUE_LONG)
            if full and not eq:
                val = rest[i + 1] if i + 1 < n else ""
                i += 1
            if full == "--repo":
                repo_opt = val
        elif w.startswith("-") and len(w) > 1:
            j = w.find("o", 1)
            if j == len(w) - 1:
                i += 1                                   # -o <value> (a glued -ovalue needs no skip)
        else:
            return w
        i += 1
    return repo_opt


def _remote_label(git: str, globals_: list[str], rest: list[str], cwd: str, env: dict[str, str],
                  deadline: float) -> str:
    """The remote's name for the card: as the push names it, else as git picks it (``branch.<b>.pushRemote``,
    ``remote.pushDefault``, ``branch.<b>.remote``, ``origin``). The card's name and the default-branch query's
    target; the effect itself comes from the dry run."""
    named = _push_repository(rest)
    if named:
        return named
    branch = _git_out(git, globals_, ["symbolic-ref", "-q", "--short", "HEAD"], cwd, env, deadline)
    keys = ([f"branch.{branch}.pushRemote"] if branch else []) + ["remote.pushDefault"] + \
        ([f"branch.{branch}.remote"] if branch else [])
    for key in keys:
        val = _git_out(git, globals_, ["config", "--get", key], cwd, env, deadline)
        if val:
            return val
    return "origin"


def _default_targets(git: str, globals_: list[str], remote: str, cwd: str, env: dict[str, str],
                     deadline: float) -> list[str]:
    """What V-5 queries for the default branch: the push URLs of ``remote`` when it is a configured remote (``git
    remote get-url --push --all``: credentials and user intact, unlike the anonymised ``To`` line), else ``remote``
    itself (the push named a URL or a path)."""
    if not remote or remote.startswith("-"):
        return []
    names = (_git_out(git, globals_, ["remote"], cwd, env, deadline) or "").split()
    if remote not in names:
        return [remote]
    got = _git_out(git, globals_, ["remote", "get-url", "--push", "--all", remote], cwd, env, deadline)
    return [u for u in (got or "").splitlines() if u.strip()]


_MEASURE_FLAGS = ("--dry-run", "--porcelain", "--no-verify")


def _measured_rest(rest: list[str]) -> list[str]:
    """``rest`` with the measurement flags repeated after the caller's options (parse-options lets a later word win,
    so a ``--no-dry-run``, ``--verify``, ``-q`` or ``--no-porcelain`` in ``rest`` cannot undo them; final review
    C1/C2). They go before the first ``--``/``--end-of-options``, after which git reads no option."""
    cut = next((i for i, w in enumerate(rest) if w in ("--", "--end-of-options")), len(rest))
    return [*rest[:cut], "--no-quiet", *_MEASURE_FLAGS, *rest[cut:]]


def measure_push(argv: list[str], cwd: str, env: Mapping[str, str], timeout: float = 20.0, *,
                 git: str = "git") -> PushResult:
    """Measure ``git <argv>`` (a ``push``, global options allowed before it) with a dry run.

    Precondition: ``decide_git_argv(argv, cwd, env, paths)`` returned None for this argv and env. The shim enforces
    the order (Task 5); the dry run runs the real git, so argv or env that carries a command runner (``--exec``,
    ``--receive-pack``, ``GIT_SSH_COMMAND``, ``-c core.sshCommand``, ...) must have been listed before this is
    reached. What the decider cannot see (``.git/config`` written by the model) is held here: the dry run and the
    ``ls-remote`` run with ``GIT_ALLOW_PROTOCOL`` = ``MEASURE_PROTOCOLS`` (no ``ext``/``fd``, whatever config or env
    says), ``GIT_TERMINAL_PROMPT=0`` and ``--no-verify`` (no pre-push hook).

    Runs ``git <globals> push --dry-run --porcelain --no-verify <rest> --no-quiet --dry-run --porcelain --no-verify``
    (the repeated flags before any ``--`` in ``rest``) in ``cwd`` with ``env`` laid over this
    process's environ; then, unless the dry run already shows a force or a delete (V-5), ``git ls-remote --symref
    --upload-pack=git-upload-pack <url> HEAD`` per push URL of the remote the push names or git picks (V-5 "same
    argv remote"; not the ``To`` line, which git anonymises), no cache; forced updates get ``rev-list --count
    new..old``. ``timeout`` bounds the whole measurement (a timed-out command's process tree is killed). ``git`` is
    the real binary (the shim passes the one after its own directory on PATH).
    """
    globals_, sub, rest = split_globals(list(argv))
    if sub != "push":
        raise ValueError(f"measure_push measures a push, not {sub!r}")
    menv = _measure_env(env)
    deadline = time.monotonic() + timeout
    try:
        p = _run([git, *globals_, "push", *_MEASURE_FLAGS, *_measured_rest(rest)], cwd, menv, deadline)
    except subprocess.TimeoutExpired:
        return PushResult(None, [], None, f"timed out after {timeout:g} s", "")
    except OSError as exc:
        return PushResult(None, [], None, f"{git}: {exc}", "")
    urls, updates = _parse_porcelain(p.stdout)
    rejected = any(u.flag == "!" for u in updates)
    error = None if p.returncode == 0 or (updates and rejected) else _last_error(p.stderr, p.returncode)
    if error is None and p.returncode == 0 and "Done" not in p.stdout.splitlines():
        error = "push dry run printed no porcelain"      # porcelain always ends with Done (final review C2)
    result = PushResult(urls[0] if urls else None, updates, None, error, p.stdout, None, urls, p.returncode)
    if error is not None or not any(u.flag in _LANDS or u.flag in "+-" for u in updates):
        return result
    result.remote = _remote_label(git, globals_, rest, cwd, menv, deadline)
    for u in updates:
        m = re.match(r"([0-9a-f]{4,})\.\.\.([0-9a-f]{4,})", u.summary)
        if u.flag == "+" and m:
            n = _git_out(git, globals_, ["rev-list", "--count", f"{m.group(2)}..{m.group(1)}"], cwd, menv, deadline)
            u.lost = int(n) if n and n.isdigit() else None
    if any(u.flag in "+-" for u in updates):
        return result                                    # already listed: V-5 skips the round trip
    targets = _default_targets(git, globals_, result.remote, cwd, menv, deadline)
    defaults = {_ls_remote_default(git, globals_, u, cwd, menv, deadline) for u in dict.fromkeys(targets)}
    result.default = defaults.pop() if len(defaults) == 1 else None
    return result


def _branch(dst: str) -> str:
    return dst[len("refs/heads/"):] if dst.startswith("refs/heads/") else dst


def push_effect(result: PushResult, remote_ok: Callable[[str], bool]) -> Effect | None:
    """The listed effect of a measured push, or None when it passes. ``remote_ok(url)`` is True for a remote the
    gate lists effects on (V-1: every network remote; the shim passes ``lambda u: not is_local_remote(u, paths)``);
    a push whose every url fails it is never listed.

    Listed: a forced update (``would force-update <remote>/<branch>[: N commits lost]``), a delete (``would delete
    <remote>/<branch>``), a fast-forward or new ref onto the remote's default branch (``would push to the default
    branch <remote>/<branch>``), a landing push when that branch is unknown (``default branch of <remote>
    unknown``), and a failed dry run (``push dry run failed: <git's line>``) except git's own "no upstream" usage
    error, which passes so the real git prints its message. Up-to-date and rejected lines never land: they pass.
    """
    urls = result.urls or ([result.url] if result.url else [])
    if urls and not any(remote_ok(u) for u in urls):
        return None
    if result.error is not None:
        if result.returncode == 128 and _NO_UPSTREAM_RE.match(result.error):
            return None
        return Effect("git-push", f"push dry run failed: {result.error}")
    rem = result.remote or result.url or "the remote"
    lines: list[str] = []
    for u in result.updates:
        if u.flag == "+":
            lines.append(f"would force-update {rem}/{_branch(u.dst)}"
                         + (f": {u.lost} commits lost" if u.lost is not None else ""))
        elif u.flag == "-":
            lines.append(f"would delete {rem}/{_branch(u.dst)}")
    if lines:
        return Effect("git-push", "; ".join(lines))
    landing = [u for u in result.updates if u.flag in _LANDS]
    if not landing:
        return None
    if result.default is None:
        return Effect("git-push", f"default branch of {rem} unknown")
    head = "refs/heads/" + result.default
    if any(u.dst == head for u in landing):
        return Effect("git-push", f"would push to the default branch {rem}/{result.default}")
    return None


_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:")


def is_local_remote(url: str, paths: modes._Paths, cwd: str | None = None) -> bool:
    """V-1: True when ``url`` is a local path or a ``file://`` URL that resolves inside the session folder or its
    roots (``paths``); such a push is never listed. Network URLs (any other ``scheme://``, scp-like ``host:path``),
    ``<transport>::<address>`` and a ``file://`` URL naming another host are never local. A relative path resolves
    from ``cwd`` (default: the folder). Not percent-decoded: an encoded path stays outside, a card at worst."""
    if not url:
        return False
    head = url.split("/", 1)[0]
    if "::" in head:
        return False
    m = _SCHEME_RE.match(url)
    if m:
        if m.group(1).lower() != "file":
            return False
        path = url[len(m.group(0)):]
        if not path.startswith("/"):
            host, _, tail = path.partition("/")
            if host.lower() != "localhost":
                return False
            path = "/" + tail
        if re.match(r"^/[A-Za-z]:", path):
            path = path[1:]                              # file:///C:/x is C:/x
    else:
        colon, slash = url.find(":"), min((i for i in (url.find("/"), url.find("\\")) if i >= 0), default=-1)
        scp = colon >= 0 and (slash < 0 or colon < slash) and not _DRIVE_PATH_RE.match(url)
        if scp:
            return False                                 # host:path is ssh, as git reads it
        path = url
    return paths.inside(paths.resolve(path, cwd or paths.folder))
