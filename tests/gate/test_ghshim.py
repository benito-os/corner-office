"""v0.13.2 Task 2: the pure gh decider (spec "What the gh shim decides"; rulings H-R2, D1; review R-H3).

``expand_short`` reads single-dash tokens the way pflag does (``-iXDELETE`` = ``-i -X DELETE``); ``decide_gh``
takes argv without the leading ``gh`` and returns the listed effect or None.
"""
import shlex

import pytest

from dragonos.gate.effects import NO_GATE_TEXT, PENDING_TEXT, UNREACHABLE_TEXT, Effect
from dragonos.gate.ghshim import API_VALUE_LETTERS, decide_gh, expand_short
from tests.lanes.test_hook_table import (MUST_CARD_BASH, MUST_CARD_BOTH, MUST_CARD_PS, MUST_PASS_BASH,
                                         MUST_PASS_BOTH, MUST_PASS_PS)


@pytest.mark.parametrize("argv,expect", [
    (["api", "-iXDELETE", "repos/o/r/git/refs/heads/main"], ["api", "-i", "-X", "DELETE", "repos/o/r/git/refs/heads/main"]),
    (["api", "repos/o/r/issues", "-if", "title=x"], ["api", "repos/o/r/issues", "-i", "-f", "title=x"]),
    (["api", "graphql", "-iF", "query=@m.graphql"], ["api", "graphql", "-i", "-F", "query=@m.graphql"]),
])
def test_expand_short_pflag(argv, expect):
    assert expand_short(argv, API_VALUE_LETTERS) == expect


@pytest.mark.parametrize("argv,expect", [
    (["-X=DELETE", "x"], ["-X", "DELETE", "x"]),             # pflag drops the "=" after a value letter
    (["-X", "-iq", "y"], ["-X", "-iq", "y"]),                # a value word is never expanded itself
    (["--", "-iX"], ["--", "-iX"]),                          # nothing after "--" is a flag
    (["-", "--method=GET", "-i"], ["-", "--method=GET", "-i"]),
])
def test_expand_short_edges(argv, expect):
    assert expand_short(argv, API_VALUE_LETTERS) == expect


LISTED = ["api -iXDELETE repos/o/r/git/refs/heads/main", "api -iXPATCH repos/o/r/git/refs/heads/main",
          "api repos/o/r/issues -if title=x", "api graphql -iF query=@m.graphql",
          "repo sync o/fork --source o/r --force", "api -X DELETE repos/o/x", "api -X=DELETE repos/o/x",
          "api --method=patch repos/o/r", "api https://api.github.com/graphql -f query=x",
          "api graphql -f query=mutation{x}", "alias set m 'pr merge'", "ext install x/y", "extension install x/y",
          "-R o/r pr merge 1", "--repo=o/r pr merge 1", "release create v1", "repo delete o/r", "repo edit o/r",
          "repo rename x", "repo archive o/r", "repo transfer o/r x", "api repos/o/r --input body.json",
          # fix r1: cobra strips flags before routing (an unknown --flag or -x takes the next word)
          "pr --squash 1 merge", "pr -s 1 merge", "repo --yes o/r delete",
          "-i repos/o/r/git/refs/heads/main api -X DELETE",
          # fix r2: an empty word never routes
          "'' pr merge 1",
          # writes that persist outside the PAT or run CI that holds secrets
          "repo deploy-key add k.pub --allow-write", "secret set X --body y", "secret delete X",
          "variable set X --body y", "variable delete X", "workflow run ci.yml", "workflow enable ci.yml",
          "ssh-key add k.pub", "gpg-key add k.asc", "pr review 1 --approve", "pr review 1 -a",
          "pr review 1 -ab ok"]   # any review is listed: short flags cluster (fail safe)
PASS = ["pr create --fill", "pr view 1", "api repos/o/r/pulls", "api -X GET repos/o/r/pulls -f state=open",
        "auth status", "repo view o/r", "issue list", "run list", "api graphql -f query={viewer{login}}",
        "secret list", "variable list", "workflow list", "repo deploy-key list"]


@pytest.mark.parametrize("cmd", LISTED)
def test_listed_gh_effects(cmd):
    e = decide_gh(shlex.split(cmd))
    assert e is not None and e.rule == "gh"


@pytest.mark.parametrize("cmd", PASS)
def test_unlisted_gh_passes(cmd):
    assert decide_gh(shlex.split(cmd)) is None


@pytest.mark.parametrize("argv", [["m", "1"], ["zz"], ["co", "pr", "merge", "1"], ["co", "1"], ["PR", "merge", "1"], ["-R", "o/r", "m", "1"]])
def test_unknown_top_level_word_is_listed(argv):            # final review I4: a gh alias or extension
    e = decide_gh(argv)
    assert e is not None and e.rule == "gh" and "not a gh command the gate knows" in e.text


@pytest.mark.parametrize("argv", [["pr", "list"], ["cs", "list"], ["rs", "list"], ["version"],
                                  ["--version"], ["help", "pr"], ["agent-task", "list"], ["skill", "list"], []])
def test_known_top_level_words_pass(argv):                  # final review I4
    assert decide_gh(argv) is None


@pytest.mark.parametrize("argv", [["", "pr", "merge", "1"], ["pr", "", "merge"],
                                  ["", "api", "-X", "DELETE", "repos/o/x"]])
def test_empty_words_never_route(argv):                     # fix r2: cobra's stripFlags skips "" words
    e = decide_gh(argv)
    assert e is not None and e.rule == "gh"


def test_empty_word_api_names_the_endpoint():
    assert decide_gh(["", "api", "-X", "DELETE", "repos/o/x"]).text == "gh api DELETE repos/o/x"


@pytest.mark.parametrize("cmd", ["repo create x --public", "-R o/r repo create", "repo --public x create",
                                 "'' repo create x"])
def test_repo_create_is_gh_create(cmd):
    assert decide_gh(shlex.split(cmd)).rule == "gh-create"


# ---- the 0.13.1 hook table's gh rows (command word ``gh``; other rows are wrappers the hook unwraps) ----------

def _gh_rows(*tables):
    rows = []
    for table in tables:
        for cmd in table:
            if cmd.startswith("gh ") and cmd not in rows:
                rows.append(cmd[len("gh "):])
    return rows


HOOK_CARD_GH = _gh_rows(MUST_CARD_BOTH, MUST_CARD_BASH, MUST_CARD_PS)
HOOK_PASS_GH = _gh_rows(MUST_PASS_BOTH, MUST_PASS_BASH, MUST_PASS_PS)


def test_hook_table_has_gh_rows():
    assert len(HOOK_CARD_GH) >= 10 and len(HOOK_PASS_GH) >= 5


@pytest.mark.parametrize("cmd", HOOK_CARD_GH)
def test_hook_table_card_rows_are_listed(cmd):
    e = decide_gh(shlex.split(cmd))
    assert e is not None and e.rule == "gh"


@pytest.mark.parametrize("cmd", HOOK_PASS_GH)
def test_hook_table_pass_rows_pass(cmd):
    assert decide_gh(shlex.split(cmd)) is None


# ---- effect text and the copy constants ------------------------------------------------------------------------

def test_effect_text_names_the_call():
    assert decide_gh(["api", "-iXDELETE", "repos/o/r/git/refs/heads/main"]).text == \
        "gh api DELETE repos/o/r/git/refs/heads/main"
    assert decide_gh(["api", "repos/o/r/issues", "-if", "title=x"]).text == "gh api POST repos/o/r/issues"
    assert decide_gh(["-R", "o/r", "pr", "merge", "1"]).text == "gh pr merge 1 (repo o/r)"


def test_effect_text_shows_a_raw_odd_method():
    assert decide_gh(["api", "-X", "", "repos/o/r"]).text == "gh api '' repos/o/r"
    assert decide_gh(["api", "-X", "DEL ETE", "repos/o/r"]).text == "gh api 'DEL ETE' repos/o/r"


def test_cobra_routing_reading_names_the_call():
    assert decide_gh(["-i", "repos/o/r/git/refs/heads/main", "api", "-X", "DELETE"]).text == \
        "gh api DELETE repos/o/r/git/refs/heads/main"


def test_gh_create_text_carries_the_d1_copy():
    e = decide_gh(["repo", "create", "x", "--public"])
    assert e == Effect("gh-create", "gh repo create is not allowed: make the repo on GitHub by hand, "
                                    "then give the session its URL")


def test_copy_constants_exact():
    assert PENDING_TEXT == "card pending: answer it on the phone, then run the command again"
    assert NO_GATE_TEXT == "no gate: run this from the session's shell"
    assert UNREACHABLE_TEXT == "gate unreachable; retry in a minute"


def test_effect_rejects_an_unknown_rule():
    with pytest.raises(ValueError):
        Effect("nope", "x")
