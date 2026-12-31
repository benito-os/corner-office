"""The gh decider (spec "What the gh shim decides"; rulings H-R2, D1; review R-H3): pure, no network.

``decide_gh`` reads argv (without the leading ``gh``) after the shell has expanded it. Single-dash tokens are read
the way pflag reads them: a run of boolean letters up to the first value letter, which takes the rest of the token
(an ``=`` right after it is dropped) or the next word, so ``-iXDELETE`` is ``-i -X DELETE``.

Listed (rule ``gh``): ``api`` with a method other than GET/HEAD, or with ``-f``/``-F``/``--field``/
``--raw-field``/``--input`` unless the method is an explicit GET, or with a method-override header; ``api graphql``
whose query holds ``mutation`` or reads a file; ``pr merge``, ``release *``, ``repo delete|edit|rename|archive|
transfer``, ``repo sync --force``, ``alias *``, ``extension install``. ``repo create`` is rule ``gh-create``, denied
in every mode (D1). ``-R``/``--repo``/``--hostname`` and their values are skipped (``modes.py:79``).
"""
from __future__ import annotations

import shlex

from dragonos.gate.effects import Effect

API_VALUE_LETTERS = "XfFHpqt"           # gh api short flags that take a value; every other letter is boolean
_TOP_VALUE_LETTERS = "R"                # -R/--repo, the inherited repo flag
_TOP_VALUE_LONG = frozenset({"--repo", "--hostname"})
_API_FIELD_FLAGS = frozenset({"-f", "-F", "--field", "--raw-field", "--input"})
_API_SKIP_VALUE = frozenset({"-p", "-q", "-t", "--preview", "--jq", "--template", "--cache", "--hostname"})
_API_VALUE_FLAGS = frozenset({"-X", "--method", "-H", "--header"}) | _API_FIELD_FLAGS | _API_SKIP_VALUE
_REPO_VERBS =frozenset({"delete", "edit", "rename", "archive", "transfer"})
_COBRA_BOOL = frozenset({"--help", "--version", "-h"})   # root flags cobra knows take no value
_EXT_NOUNS =frozenset({"extension", "extensions", "ext"})
# writes that outlast the run or the PAT (a deploy key, account keys) or change or start CI that
# holds secrets. ``repo deploy-key add|delete`` is three words deep (checked in ``_decide_reading``).
_PERSIST_WRITES = frozenset({("secret", "set"), ("secret", "delete"), ("secret", "remove"),
                             ("variable", "set"), ("variable", "delete"), ("variable", "remove"),
                             ("workflow", "run"), ("workflow", "enable"), ("ssh-key", "add"), ("gpg-key", "add")})
# final review I4: gh's built-in top-level words (gh 2.101 `gh help`, cobra aliases, help topics; `co` is left out on purpose: a
# config alias can redefine it), case as gh routes them. Any other first word is a config alias or an extension that gh expands before it
# routes, so it is listed (the twin of git's "not a git command the gate knows").
_GH_KNOWN = frozenset({
    "auth", "browse", "codespace", "cs", "discussion", "gist", "issue", "org", "pr", "project", "release", "repo",
    "skill", "cache", "run", "workflow", "agent-task", "agent-tasks", "agent", "agents", "alias", "api",
    "attestation", "at", "completion", "config", "copilot", "extension", "extensions", "ext", "gpg-key", "label",
    "licenses", "preview", "ruleset", "rs", "search", "secret", "ssh-key", "status", "variable", "version", "help",
    "accessibility", "actions", "environment", "exit-codes", "formatting", "mintty", "reference", "telemetry"})
GH_CREATE_TEXT = "gh repo create is not allowed: make the repo on GitHub by hand, then give the session its URL"


def expand_short(tokens: list[str], value_letters: str) -> list[str]:
    """``tokens`` with every single-dash run split pflag-style: ``-iXDELETE`` -> ``-i -X DELETE``, ``-if v`` ->
    ``-i -f v``, ``-X=DELETE`` -> ``-X DELETE``. A value letter with nothing after it takes the next word, which is
    copied as is (never expanded); a boolean letter followed by ``=`` takes the rest as its own value. ``--long``
    tokens, ``-`` and everything after ``--`` are copied unchanged."""
    out: list[str] = []
    i, n = 0, len(tokens)
    while i < n:
        t = tokens[i]
        if t == "--":
            out.extend(tokens[i:])
            break
        if not t.startswith("-") or t.startswith("--") or len(t) == 1:
            out.append(t)
            i += 1
            continue
        j = 1
        while j < len(t):
            letter = t[j]
            out.append("-" + letter)
            rest = t[j + 1:]
            if letter in value_letters:
                if rest:
                    out.append(rest[1:] if rest.startswith("=") else rest)
                elif i + 1 < n:
                    i += 1
                    out.append(tokens[i])
                break
            if rest.startswith("="):                        # -i=true: the boolean's own value, consumed
                break
            j += 1
        i += 1
    return out


def _split_top(argv: list[str]) -> tuple[list[str], list[str], str | None, list[str] | None]:
    """(positionals, argv without the repo/host flags, the ``-R``/``--repo`` value, the args after ``api`` or None)."""
    pos: list[str] = []
    kept: list[str] = []
    repo: str | None = None
    i, n = 0, len(argv)
    while i < n:
        a = argv[i]
        if a == "--":
            pos.extend(w for w in argv[i + 1:] if w)
            kept.extend(argv[i:])
            break
        if a == "":                                          # cobra never routes on an empty word
            i += 1
            continue
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            if name in _TOP_VALUE_LONG:
                if not eq:
                    val = argv[i + 1] if i + 1 < n else ""
                    i += 1
                if name == "--repo":
                    repo = val
            else:
                kept.append(a)
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            exp = expand_short([a], _TOP_VALUE_LETTERS)
            if exp[-1] == "-R":                              # -R (or -xR) takes the next word
                repo = argv[i + 1] if i + 1 < n else ""
                i += 2
                continue
            if "-R" in exp:
                repo = exp[exp.index("-R") + 1]
                rest = exp[:exp.index("-R")]
                if rest:
                    kept.append("-" + "".join(f[1:] for f in rest))
            else:
                kept.append(a)
            i += 1
            continue
        if not pos and a.lower() == "api":
            return pos, kept, repo, argv[i + 1:]
        pos.append(a)
        kept.append(a)
        i += 1
    return pos, kept, repo, None


def _clean(val: str) -> str:
    """A field value with quotes, backslashes and whitespace removed, lowercased (``mutatio''n`` is ``mutation``)."""
    return "".join(ch for ch in val if ch not in "'\"\\" and not ch.isspace()).lower()


def _api_effect(args: list[str]) -> Effect | None:
    words = expand_short(args, API_VALUE_LETTERS)
    method: str | None = None
    endpoint: str | None = None
    fields: list[tuple[str, str]] = []
    override = False
    i, n = 0, len(words)
    while i < n:
        a = words[i]
        nxt = words[i + 1] if i + 1 < n else ""
        if a == "--":
            if endpoint is None and i + 1 < n:
                endpoint = words[i + 1]
            break
        name, eq, val = a.partition("=") if a.startswith("--") else (a, "", "")
        if not eq and name in _API_VALUE_FLAGS:
            val = nxt
            i += 1
        if name in ("-X", "--method"):
            method = val
        elif name in _API_FIELD_FLAGS:
            fields.append((name, val))
        elif name in ("-H", "--header"):
            override = override or "override" in val.lower()
        elif a and not a.startswith("-") and endpoint is None:
            endpoint = a
        i += 1
    m = method.upper() if method is not None else None
    target = endpoint if endpoint is not None else "?"
    if method is None:
        shown = "POST" if fields else "GET"
    else:                                                   # the raw method when empty or odd (-X "", -X 'DEL ETE')
        shown = m if m and m.isalpha() else shlex.quote(method)
    call = f"gh api {shown} {target}"
    if override:
        return Effect("gh", call + " (method-override header)")
    if (endpoint or "").lower().strip("/") == "graphql":
        for flag, val in fields:
            body = val.split("=", 1)[1] if "=" in val else val
            if flag == "--input" or body.lstrip("'\"").startswith("@"):
                return Effect("gh", call + " (query read from a file)")
            if "mutation" in _clean(val):
                return Effect("gh", call + " (mutation)")
        if m is not None and m not in ("GET", "HEAD", "POST"):
            return Effect("gh", call)
        return None
    if m is not None and m not in ("GET", "HEAD"):
        return Effect("gh", call)
    if fields and m != "GET":
        return Effect("gh", call)
    return None


def _force(words: list[str]) -> bool:
    for w in words:
        if w == "--":
            return False
        name, eq, val = w.partition("=")
        if name == "--force" and (not eq or val.lower() not in ("false", "0", "f")):
            return True
    return False


def decide_gh(argv: list[str]) -> Effect | None:
    """The listed effect of ``gh <argv>``, or None when it passes.

    Two readings of the routing are decided and the stricter wins (``gh-create`` first, then any listed effect):
    the flat one (only ``-R``/``--repo``/``--hostname`` take a value) and cobra's (``stripFlags``: a ``--flag``
    without ``=`` or a two-character ``-x`` takes the next word, except ``--help``/``--version``/``-h``), so
    ``gh pr --squash 1 merge`` and ``gh -i repos/o/r/... api -X DELETE`` route as gh routes them. Empty words
    never route (cobra skips them). Unlike cobra, both readings keep routing on the words after ``--`` (cobra
    stops there): more positionals can only list more, so the difference fails safe."""
    argv = list(argv)
    pos, kept, repo, api_args = _split_top(argv)
    text = "gh " + shlex.join(kept) + (f" (repo {repo})" if repo else "")
    effects = [_decide_reading(pos, api_args, argv, text), _decide_reading(*_split_cobra(argv), argv, text)]
    for e in effects:
        if e is not None and e.rule == "gh-create":
            return e
    named = [e for e in effects if e is not None and not e.text.endswith(_UNKNOWN_TAIL)]
    return next(iter(named), None) or next((e for e in effects if e is not None), None)


_UNKNOWN_TAIL = "is not a gh command the gate knows (an alias or extension?)"


def _split_cobra(argv: list[str]) -> tuple[list[str], list[str] | None]:
    """(positionals, the args ``api`` parses or None) as cobra's ``stripFlags`` routes them; ``api`` gets every
    word but its own (cobra hands the flags before the subcommand to the subcommand's parser)."""
    pos: list[str] = []
    i, n = 0, len(argv)
    while i < n:
        a = argv[i]
        if a == "--":
            pos.extend(w for w in argv[i + 1:] if w)
            break
        if a == "":
            i += 1
            continue
        if a.startswith("-"):
            takes_next = "=" not in a and a not in _COBRA_BOOL and (a.startswith("--") or len(a) == 2)
            i += 2 if takes_next else 1
            continue
        if not pos and a.lower() == "api":
            return pos, argv[:i] + argv[i + 1:]
        pos.append(a)
        i += 1
    return pos, None


def _decide_reading(pos: list[str], api_args: list[str] | None, argv: list[str], text: str) -> Effect | None:
    if api_args is not None:
        return _api_effect(api_args)
    noun, verb = [w.lower() for w in (pos + ["", ""])[:2]]
    if noun == "repo" and verb == "create":
        return Effect("gh-create", GH_CREATE_TEXT)
    if pos and pos[0] and pos[0] not in _GH_KNOWN:
        return Effect("gh", f"gh {pos[0]} {_UNKNOWN_TAIL}")
    listed = (noun == "alias"
              or (noun in _EXT_NOUNS and verb == "install")
              or noun == "release"
              or (noun == "repo" and verb in _REPO_VERBS)
              or (noun == "repo" and verb == "sync" and _force(argv))
              or (noun == "pr" and verb in ("merge", "review"))         # review can approve
              or (noun, verb) in _PERSIST_WRITES
              or (noun == "repo" and verb == "deploy-key" and (pos + ["", "", ""])[2].lower() in ("add", "delete")))
    return Effect("gh", text) if listed else None
