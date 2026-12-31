"""The docs name only commands and config keys the code has (Hubs build Phase 10: "docs match the code").

Reads README.md and docs/status.md and checks, against the code at this HEAD:

- every ``dragonos <command> [<action>]`` in a code span is a subcommand of ``dragonos.cli.build_parser`` (and the
  action one of its sub-actions or choices, when the command has them);
- every ``dragonos ...`` line inside an untagged fenced block of README.md passes the same check;
- every ``--flag`` in a span or line that starts with ``dragonos <command>`` is an option of that command (or of its
  action), except ``dragonos bridge daemon``, which parses its own flags;
- a backticked list right after the words "config block(s)" names only config blocks (``planner``,
  ``waker.proactive``), and an inline mapping ``planner: {enabled: true}`` passes its block's loader;
- every dotted config key in a code span (``planner.enabled``, ``waker.proactive.auto_answer``) and every block in a
  ```` ```yaml ```` example is accepted by that block's own loader in ``dragonos.config`` (only an "unknown key" error
  counts: placeholder values in the examples are not checked here).

Words after ``dragonos`` that are not commands (the waker's commit subject ``dragonos work <item>: <title>``) are
listed in ``NOT_COMMANDS``. A dotted name whose first part is not a config block must start with one of
``NOT_CONFIG_PREFIXES`` (item fields, module paths), so a misspelt block name (``planer.enabled``) fails.
"""
import argparse
import dataclasses
import re
from pathlib import Path

import pytest
import yaml

from dragonos import cli
from dragonos import config as cfgmod

ROOT = Path(__file__).resolve().parent.parent
DOCS = tuple(d for d in ("README.md", "docs/status.md") if (ROOT / d).is_file())
NOT_COMMANDS = {"work"}   # README "Project work runs": the waker's commit subject, not a CLI command
FILE_SUFFIXES = {"json", "jsonl", "yml", "yaml", "md", "py", "db", "sh", "conf", "service", "timer", "path", "log",
                 "txt", "js", "css", "toml", "tar", "pdpkg", "zip", "env", "lock", "socket", "sql", "cmd", "exe"}
NOT_CONFIG_PREFIXES = {
    "config",      # module constants such as config.PROACTIVE_CLASS_WORDS
    "dragonos",    # module paths (dragonos.adapters.github)
    "maillinks",   # module functions (maillinks.is_mail_source)
    "extra",       # an item's extra fields (extra.images, extra.links)
    "item",        # item fields (item.state)
    "memory",      # the Claude home's memory files (memory.current)
    "publish",     # releases.apps.<app>.publish.commands, written without its parents
}
WORD = r"[a-z][a-z-]*"
COMMAND_RE = re.compile(rf"(?:^|[\s;(&|])dragonos ({WORD})(?: ({WORD}(?:\|{WORD})*))?(?![\w.])")
DOTTED_RE = re.compile(r"[a-z_]+(?:\.[a-z_]+)+")


def _fences(name: str) -> tuple[str, list[tuple[str, str]]]:
    """The text outside fenced blocks, and each fenced block as (info string, body)."""
    outside, blocks, info, body = [], [], None, []
    for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
        if line.startswith("```"):
            if info is None:
                info, body = line[3:].strip(), []
            else:
                blocks.append((info, "\n".join(body)))
                info = None
        elif info is None:
            outside.append(line)
        else:
            body.append(line)
    assert info is None, f"{name}: a fenced block is not closed"
    return "\n".join(outside), blocks


def _spans(name: str) -> list[str]:
    return re.findall(r"`([^`\n]+)`", _fences(name)[0])   # fenced blocks are checked on their own below


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _choices(parser: argparse.ArgumentParser) -> set[str] | None:
    """The words a command takes in second place: its sub-actions, or the choices of its first positional."""
    subs = _subparsers(parser)
    if subs:
        return set(subs)
    for action in parser._actions:
        if not action.option_strings and action.dest != "help":
            return set(action.choices) if action.choices else None
    return None


def _mentioned_commands() -> list[tuple[str, str, list[str]]]:
    found = []
    sources = [(name, span) for name in DOCS for span in _spans(name)]
    sources += [("README.md (fenced)", line.strip()) for info, body in _fences("README.md")[1] if not info
                for line in body.splitlines() if line.strip().startswith("dragonos ")]
    for name, span in sources:
        for m in COMMAND_RE.finditer(span):
            if m.group(1) in NOT_COMMANDS:
                continue
            found.append((name, m.group(1), m.group(2).split("|") if m.group(2) else []))
    return found


def _command_lines() -> list[tuple[str, str]]:
    """Spans and fenced lines that start with ``dragonos <command>``, comments cut."""
    out = [(name, span) for name in DOCS for span in _spans(name) if span.startswith("dragonos ")]
    out += [("README.md (fenced)", line.split("#", 1)[0].strip()) for info, body in _fences("README.md")[1]
            if not info for line in body.splitlines() if line.strip().startswith("dragonos ")]
    return out


def _flag_cases() -> list[tuple[str, str, str]]:
    cases = []
    for doc, line in _command_lines():
        m = COMMAND_RE.match(line)
        if not m or m.group(1) in NOT_COMMANDS or (m.group(1), m.group(2)) == ("bridge", "daemon"):
            continue
        for flag in sorted(set(re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", line))):
            cases.append((doc, line, flag))
    return cases


@pytest.mark.parametrize("doc,line,flag", _flag_cases(), ids=lambda v: v if v.startswith("--") else None)
def test_named_flag_exists(doc, line, flag):
    m = COMMAND_RE.match(line)
    parser = _subparsers(cli.build_parser(None))[m.group(1)]
    subs = _subparsers(parser)
    action = (m.group(2) or "").split("|")[0]
    if subs and action in subs:
        parser = subs[action]
    options = {o for a in parser._actions for o in a.option_strings}
    assert flag in options, f"{doc}: `{line}` uses {flag}; dragonos/cli.py has {sorted(options)}"


def test_flags_are_checked():
    flags = {f for _, _, f in _flag_cases()}
    assert {"--dry-run", "--kind", "--save-token"} <= flags


def test_fenced_commands_are_checked():
    fenced = {(cmd, tuple(a)) for doc, cmd, a in _mentioned_commands() if doc.endswith("(fenced)")}
    assert ("lane-host", ()) in fenced and ("projects", ("set-placement",)) in fenced


def test_docs_name_commands():
    mentioned = _mentioned_commands()
    names = {cmd for _, cmd, _ in mentioned}
    for needed in ("release", "roles", "wake", "waker", "serve"):   # the Hubs build's and a baseline one
        assert needed in names, f"the docs no longer name `dragonos {needed}`; update this test's list"


@pytest.mark.parametrize("doc,command,actions", _mentioned_commands(),
                         ids=lambda v: v if isinstance(v, str) else "|".join(v) or "-")
def test_named_command_exists(doc, command, actions):
    commands = _subparsers(cli.build_parser(None))
    assert command in commands, f"{doc} names `dragonos {command}`, which dragonos/cli.py does not define"
    allowed = _choices(commands[command])
    if allowed is None:
        return   # the second word is an argument (an item id, a path), not an action
    for word in actions:
        assert word in allowed, f"{doc} names `dragonos {command} {word}`; cli.py has {sorted(allowed)}"


def _loader(block: str):
    return getattr(cfgmod, f"_load_{block}", None)


def _check(block: str, value: object, where: str) -> None:
    try:
        _loader(block)(value)
    except ValueError as exc:
        assert "unknown key" not in str(exc), f"{where}: {exc}"
    except (TypeError, AttributeError, KeyError):
        pass   # a placeholder value of the wrong shape; the key names are what this test checks


def _nest(parts: list[str]) -> object:
    out: object = None
    for part in reversed(parts):
        out = {part: out}
    return out


def _dotted_keys() -> list[tuple[str, str]]:
    found = set()
    for name in DOCS:
        for span in _spans(name):
            if not DOTTED_RE.fullmatch(span):
                continue
            parts = span.split(".")
            if parts[-1] in FILE_SUFFIXES or parts[0] in NOT_CONFIG_PREFIXES:
                continue
            found.add((name, span))
    return sorted(found)


def test_docs_name_hubs_config_keys():
    keys = {k for _, k in _dotted_keys()}
    for needed in ("planner.enabled", "waker.proactive.enabled", "roles.agents_sync", "releases.enabled",
                   "mail.enabled", "hubs.map"):
        assert any(k == needed or k.startswith(needed + ".") for k in keys), needed


@pytest.mark.parametrize("doc,key", _dotted_keys())
def test_named_config_key_exists(doc, key):
    block, *rest = key.split(".")
    assert _loader(block) is not None, (f"{doc} names `{key}`, but `{block}` is no config block with a loader in "
                                        f"dragonos/config.py (a typo, or add the prefix to NOT_CONFIG_PREFIXES)")
    _check(block, _nest(rest), f"{doc} names `{key}`")


BLOCK_LIST_RE = re.compile(r"config blocks? ((?:`[^`\n]+`(?:,? (?:and |or |then )?|\.|;|:|\)| )?){1,10})")


def _listed_blocks() -> list[tuple[str, str]]:
    found = []
    for name in DOCS:
        text = _fences(name)[0]
        for m in BLOCK_LIST_RE.finditer(text):
            found += [(name, b) for b in re.findall(r"`([^`\n]+)`", m.group(1))]
    return found


def test_block_lists_are_found():
    if "docs/status.md" not in DOCS:
        pytest.skip("the block lists live in docs/status.md (private ops notes, not in this tree)")
    assert {"planner", "roles"} <= {b for _, b in _listed_blocks()}


@pytest.mark.parametrize("doc,block", _listed_blocks())
def test_listed_config_block_exists(doc, block):
    head, *rest = block.split(".")
    assert re.fullmatch(r"[a-z_]+(\.[a-z_]+)*", block) and _loader(head) is not None, (
        f"{doc} lists `{block}` as a config block; dragonos/config.py has no such block")
    if rest:
        _check(head, _nest(rest), f"{doc} names `{block}`")


INLINE_NOT_BLOCKS = {"flags", "businesses"}   # inline mappings of keys inside a block (releases app, roles)


def _inline_blocks() -> list[tuple[str, str]]:
    return [(name, span) for name in DOCS for span in _spans(name) if re.fullmatch(r"[a-z_]+: \{.*\}", span)]


def test_inline_blocks_are_found():
    assert ("README.md", "planner: {enabled: true}") in _inline_blocks()


@pytest.mark.parametrize("doc,span", _inline_blocks())
def test_inline_block_loads(doc, span):
    data = yaml.safe_load(span)
    fields = {f.name for f in dataclasses.fields(cfgmod.Config)}
    for block, value in data.items():
        if block in INLINE_NOT_BLOCKS:
            continue
        assert block in fields and _loader(block) is not None, (
            f"{doc} `{span}`: `{block}` is no config block in dragonos/config.py (a typo, or add it to "
            f"INLINE_NOT_BLOCKS when it is a key inside a block)")
        _check(block, value, f"{doc} `{span}`")


def _yaml_blocks() -> list[tuple[str, int, dict]]:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    out = []
    for n, body in enumerate(re.findall(r"```yaml\n(.*?)```", text, flags=re.S)):
        data = yaml.safe_load(body)
        if isinstance(data, dict):
            out.append(("README.md", n, data))
    return out


def test_config_blocks_named_in_yaml_examples_exist():
    fields = {f.name for f in dataclasses.fields(cfgmod.Config)}
    blocks = set()
    for _, _, data in _yaml_blocks():
        blocks.update(data)
    for block in ("waker", "hubs", "releases", "mail", "roles"):
        assert block in blocks, f"README has no yaml example for `{block}:`"
    unknown = sorted(b for b in blocks if b not in fields and b not in cfgmod.SURFACE_KEYS)
    assert not unknown, f"README yaml examples name config blocks the Config has no field for: {unknown}"


@pytest.mark.parametrize("doc,n,data", _yaml_blocks(), ids=lambda v: str(v) if isinstance(v, int) else None)
def test_yaml_example_keys_load(doc, n, data):
    for block, value in data.items():
        if _loader(block) is not None:
            _check(block, value, f"{doc} yaml example {n} `{block}:`")


def test_planner_routes_named_in_docs_exist():
    from dragonos.desk import access
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "GET /api/planner" in readme and "POST /api/projects/<slug>/pause" in readme
    assert ("GET", "/api/planner") in access.PLANNER_ROUTES
    assert ("POST", "/api/projects/<id>/pause") in access.PLANNER_ROUTES
