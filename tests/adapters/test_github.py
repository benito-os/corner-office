"""Plan 5a Task 5: the GitHub adapter files open PRs as task items an answer merges (or closes).

A ``FakeGitHub`` (``fake_github.py``) serves canned JSON on a local port; the token lives in ``tmp_path``."""
from __future__ import annotations

import datetime as _dt
import logging
from pathlib import Path

import pytest

from dragonos.adapters import github
from dragonos.adapters.github_api import GitHubAPI, GitHubError, read_token
from dragonos.adapters.plugin import ImportCounts, load_adapter, run_fetches, run_imports
from dragonos.cards import card_for
from dragonos.config import AdapterSpec
from dragonos.store.store import Store

from fake_github import FakeGitHub

TOKEN = "ghp_TESTTOKEN123456789"
HEAD = "abc1234" + "0" * 33
HEAD2 = "def5678" + "1" * 33


@pytest.fixture
def gh():
    fake = FakeGitHub().start()
    yield fake
    fake.stop()


@pytest.fixture
def token_file(tmp_path) -> Path:
    p = tmp_path / "cred" / "github-pr-token"
    p.parent.mkdir()
    p.write_text(TOKEN + "\n", encoding="utf-8")
    return p


def _opts(gh: FakeGitHub, token_file: Path, repos=("acme/widgets",), **more) -> dict:
    return {"repos": list(repos), "token_file": str(token_file), "api": gh.url, **more}


def _import(store: Store, options: dict) -> ImportCounts:
    return github.import_items(store, options, by="adapter:github", fetched=github.fetch(options))


def _answer(store: Store, item_id: str, option: str):
    return store.transition(item_id, "done", by="owner", note=f"desk: {option}",
                            answer={"option_id": option, "text": ""}, expect_state="needs-owner")


def test_ready_pr_is_needs_owner_with_github_label(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD, "title": "Add sprockets", "author": "ana"}])
    s = Store(store_root)
    counts = _import(s, _opts(gh, token_file))
    assert counts == ImportCounts(new=1)
    it = s.get("GH-widgets-7@abc1234")
    assert (it.kind, it.klass, it.state, it.source) == ("task", "pr", "needs-owner", "github")
    assert [o.id for o in it.options] == ["merge", "close"]
    assert it.options[0].recommended
    assert it.extra["tv_label"] == "GITHUB"
    assert it.title == "Merge #7? Add sprockets (ana)"
    assert it.body.splitlines()[0] == "checks success · 3 files · by ana"
    assert it.extra["github"]["head"] == HEAD
    assert it.extra["github"]["mergeable"] is True
    card = card_for(it, project_name=None, now=_dt.datetime.now(_dt.timezone.utc))
    assert card.question == it.title
    assert card.why == "checks success · 3 files · by ana"


def test_project_map_and_prefix(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file, project_map={"acme/widgets": "widgets"}, item_prefix="PR"))
    assert s.get("PR-widgets-7@abc1234").project == "widgets"


def test_draft_or_failing_pr_is_open(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD, "draft": True},
                             {"number": 8, "head": HEAD2, "checks": "failure"},
                             {"number": 9, "head": "9" * 40, "checks": "pending"},
                             {"number": 10, "head": "a" * 40, "mergeable": False}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    assert s.get("GH-widgets-7@abc1234").state == "open"
    assert s.get("GH-widgets-8@def5678").state == "open"
    assert s.get("GH-widgets-8@def5678").extra["github"]["checks"] == "failure"
    assert s.get("GH-widgets-9@9999999").extra["github"]["checks"] == "pending"
    assert s.get("GH-widgets-9@9999999").state == "open"
    assert s.get("GH-widgets-10@aaaaaaa").state == "open"


def test_no_checks_at_all_is_ready(store_root, gh, token_file):
    # combined status {"state": "pending", "total_count": 0} and no check runs: no checks, so ready
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD, "checks": "none"}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    it = s.get("GH-widgets-7@abc1234")
    assert it.extra["github"]["checks"] == "none"
    assert it.state == "needs-owner"


def test_mergeable_null_is_open_not_dropped(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    assert s.get("GH-widgets-7@abc1234").state == "needs-owner"
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD, "mergeable": None}])
    counts = _import(s, _opts(gh, token_file))
    it = s.get("GH-widgets-7@abc1234")
    assert it.state == "open"
    assert it.extra["github"]["mergeable"] is None
    assert counts == ImportCounts(updated=1)
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    _import(s, _opts(gh, token_file))
    assert s.get("GH-widgets-7@abc1234").state == "needs-owner"


def test_unchanged_facts_are_not_rewritten(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    assert _import(s, _opts(gh, token_file)) == ImportCounts()


def test_rewrite_keeps_orchestrator_note_and_recommended(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD, "labels": ["a"]}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    it = s.get("GH-widgets-7@abc1234")
    it.body += "\n\n[orchestrator 2026-10-31] close it"
    it.options[0].recommended, it.options[1].recommended = False, True
    s.save(it)
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD, "labels": ["a", "b"]}])
    assert _import(s, _opts(gh, token_file)) == ImportCounts(updated=1)
    it = s.get("GH-widgets-7@abc1234")
    assert "labels: a, b" in it.body
    assert it.body.endswith("\n\n[orchestrator 2026-10-31] close it")
    assert [o.recommended for o in it.options] == [False, True]


def test_new_head_drops_old_item_and_files_new(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD2}])
    counts = _import(s, _opts(gh, token_file))
    assert counts == ImportCounts(new=1, closed=1)
    assert s.get("GH-widgets-7@abc1234").state == "dropped"
    assert "github: superseded by def5678" in s.ledger_for("GH-widgets-7@abc1234")[-1]
    assert s.get("GH-widgets-7@def5678").state == "needs-owner"


def test_pr_gone_is_dropped_but_answered_left_alone(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}, {"number": 8, "head": HEAD2},
                             {"number": 9, "head": "9" * 40}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    _answer(s, "GH-widgets-8@def5678", "merge")
    gh.repo("acme/widgets", [], closed=[{"number": 7, "head": HEAD, "merged": True},
                                        {"number": 8, "head": HEAD2, "merged": True},
                                        {"number": 9, "head": "9" * 40, "merged": False}])
    counts = _import(s, _opts(gh, token_file))
    assert counts == ImportCounts(closed=2)
    assert s.get("GH-widgets-7@abc1234").state == "done"
    assert "github: merged outside DragonOS" in s.ledger_for("GH-widgets-7@abc1234")[-1]
    assert s.get("GH-widgets-9@9999999").state == "dropped"
    assert "github: closed" in s.ledger_for("GH-widgets-9@9999999")[-1]
    answered = s.get("GH-widgets-8@def5678")
    assert answered.state == "done" and answered.answer["option_id"] == "merge"
    assert "desk: merge" in s.ledger_for("GH-widgets-8@def5678")[-1]


def test_in_progress_and_blocked_never_touched(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    s.transition("GH-widgets-7@abc1234", "in-progress", by="owner")
    gh.repo("acme/widgets", [])
    assert _import(s, _opts(gh, token_file)) == ImportCounts()
    assert s.get("GH-widgets-7@abc1234").state == "in-progress"


def test_missing_token_logs_once_and_changes_nothing(store_root, gh, tmp_path, caplog):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    s = Store(store_root)
    missing = tmp_path / "nope" / "token"
    opts = _opts(gh, missing)
    caplog.set_level(logging.DEBUG)
    fetched = github.fetch(opts)
    assert fetched is None
    assert github.import_items(s, opts, by="adapter:github", fetched=fetched) == ImportCounts()
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert str(missing) in warnings[0].getMessage()
    assert "skipped" in warnings[0].getMessage()
    assert s.list_items() == []
    assert gh.calls() == []


def test_failed_repo_leaves_its_items(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.repo("acme/gadgets", [{"number": 3, "head": HEAD2}])
    s = Store(store_root)
    opts = _opts(gh, token_file, repos=("acme/widgets", "acme/gadgets"))
    _import(s, opts)
    gh.repo("acme/widgets", [], status=500)
    gh.repo("acme/gadgets", [], closed=[{"number": 3, "head": HEAD2, "merged": False}])
    fetched = github.fetch(opts)
    assert isinstance(fetched["acme/widgets"], GitHubError)
    assert str(fetched["acme/widgets"]) == "500 Server Error"
    counts = github.import_items(s, opts, by="adapter:github", fetched=fetched)
    assert counts == ImportCounts(closed=1)
    assert s.get("GH-widgets-7@abc1234").state == "needs-owner"
    assert s.get("GH-gadgets-3@def5678").state == "dropped"


def test_on_answer_marks_pending(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    s = Store(store_root)
    opts = _opts(gh, token_file)
    _import(s, opts)
    item = _answer(s, "GH-widgets-7@abc1234", "merge")
    github.on_answer(s, item, opts)
    it = s.get(item.id)
    assert it.extra["pending"] == "merge requested, waiting on GitHub"
    assert it.extra["github"]["pending"] == "merge"
    assert gh.calls("PUT") == []   # no network in on_answer
    card = card_for(it, project_name=None, now=_dt.datetime.now(_dt.timezone.utc))
    assert card.meta["pending"] == "merge requested, waiting on GitHub"


def test_merge_follow_up_success_ledgers_sha(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.route("PUT", "/repos/acme/widgets/pulls/7/merge", 200,
             {"sha": "fedcba9876543210" + "0" * 24, "merged": True, "message": "Pull Request merged"})
    s = Store(store_root)
    opts = _opts(gh, token_file, merge_method="rebase")
    _import(s, opts)
    item = _answer(s, "GH-widgets-7@abc1234", "merge")
    github.on_answer(s, item, opts)
    s.set_extra(item.id, {"unfinished": "follow-up failed: earlier"}, by="dragonos")
    github.follow_up(s, s.get(item.id), opts)
    it = s.get(item.id)
    assert it.state == "done"
    assert "github: merged fedcba987654" in s.ledger_for(item.id)[-2]
    assert "pending" not in it.extra and "unfinished" not in it.extra
    assert "pending" not in it.extra["github"]
    put = gh.calls("PUT")[0]
    assert put[2] == {"merge_method": "rebase", "sha": HEAD}
    headers = {k.lower(): v for k, v in put[3].items()}   # urllib capitalizes header names
    assert headers["authorization"] == f"Bearer {TOKEN}"
    assert headers["x-github-api-version"] == "2022-11-28"
    assert headers["accept"] == "application/vnd.github+json"
    assert headers["user-agent"] == "dragonos"


def test_merge_default_is_a_merge_commit_pinned_to_the_head(store_root, gh, token_file):
    """Hub repos allow only merge commits (per-commit authorship for the audit), so the default is ``merge``."""
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.route("PUT", "/repos/acme/widgets/pulls/7/merge", 200,
             {"sha": "fedcba9876543210" + "0" * 24, "merged": True, "message": "Pull Request merged"})
    s = Store(store_root)
    opts = _opts(gh, token_file)
    _import(s, opts)
    item = _answer(s, "GH-widgets-7@abc1234", "merge")
    github.on_answer(s, item, opts)
    github.follow_up(s, s.get(item.id), opts)
    assert s.get(item.id).state == "done"
    assert gh.calls("PUT")[0][2] == {"merge_method": "merge", "sha": HEAD}


def test_close_follow_up(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.route("PATCH", "/repos/acme/widgets/pulls/7", 200, {"number": 7, "state": "closed"})
    s = Store(store_root)
    opts = _opts(gh, token_file)
    _import(s, opts)
    item = _answer(s, "GH-widgets-7@abc1234", "close")
    github.on_answer(s, item, opts)
    assert s.get(item.id).extra["pending"] == "close requested, waiting on GitHub"
    github.follow_up(s, s.get(item.id), opts)
    assert gh.calls("PATCH")[0][2] == {"state": "closed"}
    assert any("github: closed" in line for line in s.ledger_for(item.id))
    assert "pending" not in s.get(item.id).extra


def test_merge_sends_head_sha_and_409_reopens(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.route("PUT", "/repos/acme/widgets/pulls/7/merge", 409,
             {"message": "Head branch was modified. Review and try the merge again."})
    s = Store(store_root)
    opts = _opts(gh, token_file)
    _import(s, opts)
    item = _answer(s, "GH-widgets-7@abc1234", "merge")
    github.on_answer(s, item, opts)
    github.follow_up(s, s.get(item.id), opts)   # does not raise
    assert gh.calls("PUT")[0][2]["sha"] == HEAD
    it = s.get(item.id)
    assert it.state == "needs-owner"
    text = "409 Head branch was modified. Review and try the merge again."
    assert any(f"github: merge failed: {text}" in line for line in s.ledger_for(item.id))
    assert it.extra["github"]["failed"] == text
    assert "pending" not in it.extra and "pending" not in it.extra["github"]
    assert it.answer["option_id"] == "merge"
    assert it.body.splitlines()[0] == f"merge failed: {text}"
    card = card_for(it, project_name=None, now=_dt.datetime.now(_dt.timezone.utc))
    assert card.why.startswith("merge failed: 409")


def test_reopened_item_with_moved_head_is_dropped(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.route("PUT", "/repos/acme/widgets/pulls/7/merge", 409, {"message": "Head branch was modified."})
    s = Store(store_root)
    opts = _opts(gh, token_file)
    _import(s, opts)
    item = _answer(s, "GH-widgets-7@abc1234", "merge")
    github.follow_up(s, s.get(item.id), opts)
    assert s.get(item.id).state == "needs-owner"
    _import(s, opts)   # same head, same facts: the failure line stays
    assert s.get(item.id).body.startswith("merge failed: 409")
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD2}])
    counts = _import(s, opts)
    assert counts == ImportCounts(new=1, closed=1)
    assert s.get(item.id).state == "dropped"
    assert s.get("GH-widgets-7@def5678").state == "needs-owner"


def test_follow_up_without_token_reopens(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    s = Store(store_root)
    opts = _opts(gh, token_file)
    _import(s, opts)
    item = _answer(s, "GH-widgets-7@abc1234", "merge")
    github.on_answer(s, item, opts)
    token_file.unlink()
    github.follow_up(s, s.get(item.id), opts)   # the failure path: back to the owner, not silently done
    it = s.get(item.id)
    assert it.state == "needs-owner"
    assert it.body.splitlines()[0] == "merge failed: token file missing"
    assert it.extra["github"]["failed"] == "token file missing"
    assert "pending" not in it.extra
    assert any("github: merge failed: token file missing" in line for line in s.ledger_for(item.id))
    assert gh.calls("PUT") == []


def test_follow_up_refuses_repo_no_longer_configured(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    s = Store(store_root)
    opts = _opts(gh, token_file)
    _import(s, opts)
    item = _answer(s, "GH-widgets-7@abc1234", "merge")
    github.on_answer(s, item, opts)
    github.follow_up(s, s.get(item.id), _opts(gh, token_file, repos=("acme/gadgets",)))
    it = s.get(item.id)
    assert it.state == "done" and "pending" not in it.extra
    assert any("github: merge refused: acme/widgets not in options.repos" in line
               for line in s.ledger_for(item.id))
    assert gh.calls("PUT") == []


def test_authorization_not_sent_on_a_redirect(gh):
    other = FakeGitHub().start()
    try:
        other.route("GET", "/landed", 200, {"ok": True})
        gh.route("GET", "/moved", 302, {}, headers={"Location": f"{other.url}/landed"})
        assert GitHubAPI(gh.url, TOKEN).get("/moved") == {"ok": True}
        [(_, _, _, headers)] = other.calls()
        assert "authorization" not in {k.lower() for k in headers}
        assert TOKEN not in str(headers)
    finally:
        other.stop()


@pytest.mark.parametrize("api, ok", [
    ("https://github.example/api/v3", True),
    ("http://127.0.0.1:8080", True),
    ("http://localhost", True),
    ("http://api.github.com", False),
    ("http://127.0.0.1.evil.example", False),
    ("ftp://api.github.com", False),
])
def test_api_must_be_https_except_localhost(token_file, api, ok):
    opts = {"repos": ["acme/widgets"], "token_file": str(token_file), "api": api}
    if ok:
        github._options(opts)
    else:
        with pytest.raises(ValueError, match="https"):
            github._options(opts)


def _page2(gh: FakeGitHub) -> None:
    """Serve the open list (as set by ``gh.repo``) at ``per_page=2`` too (OPEN_PAGE patched to 2)."""
    gh.route("GET", "/repos/acme/widgets/pulls?state=open&per_page=2", 200,
             gh.routes[("GET", "/repos/acme/widgets/pulls?state=open&per_page=100")][1])


def test_truncated_open_list_keeps_absent_items(store_root, gh, token_file, monkeypatch):
    from dragonos.adapters import github_api
    monkeypatch.setattr(github_api, "OPEN_PAGE", 2)
    s = Store(store_root)
    opts = _opts(gh, token_file)
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    _page2(gh)
    _import(s, opts)
    assert s.get("GH-widgets-7@abc1234").state == "needs-owner"
    # #7 moves to page 2: the first page is full (2 of 2) with #9 and #10; #7 is in neither list
    gh.repo("acme/widgets", [{"number": 9, "head": "9" * 40}, {"number": 10, "head": "a" * 40}])
    _page2(gh)
    fetched = github.fetch(opts)
    assert fetched["acme/widgets"]["truncated"] is True
    assert github.import_items(s, opts, by="adapter:github", fetched=fetched) == ImportCounts(new=2)
    assert s.get("GH-widgets-7@abc1234").state == "needs-owner"
    # a page that is not full: the same absence closes it
    gh.repo("acme/widgets", [{"number": 9, "head": "9" * 40}])
    _page2(gh)
    assert _import(s, opts) == ImportCounts(closed=2)
    assert s.get("GH-widgets-7@abc1234").state == "dropped"
    assert s.get("GH-widgets-10@aaaaaaa").state == "dropped"


def test_token_never_logged_or_stored(store_root, gh, token_file, caplog):
    caplog.set_level(logging.DEBUG)
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.route("PUT", "/repos/acme/widgets/pulls/7/merge", 401, {"message": "Bad credentials"})
    s = Store(store_root)
    opts = _opts(gh, token_file)
    _import(s, opts)
    item = _answer(s, "GH-widgets-7@abc1234", "merge")
    github.on_answer(s, item, opts)
    github.follow_up(s, s.get(item.id), opts)
    assert any("401 Bad credentials" in line for line in s.ledger_for(item.id))
    api = GitHubAPI(gh.url, TOKEN)
    assert TOKEN not in repr(api)
    with pytest.raises(GitHubError) as e:
        api.get("/nowhere")
    assert TOKEN not in str(e.value) and TOKEN not in repr(e.value)
    s.close()
    for rec in caplog.records:
        assert TOKEN not in rec.getMessage()
    for path in store_root.rglob("*"):
        if path.is_file():
            assert TOKEN.encode() not in path.read_bytes(), path


def test_read_token(tmp_path):
    p = tmp_path / "t"
    assert read_token(p) is None
    p.write_text("  abc \n", encoding="utf-8")
    assert read_token(p) == "abc"


def test_loads_through_plugin(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    a = load_adapter(AdapterSpec("dragonos.adapters.github", options=_opts(gh, token_file)))
    assert a.source == "github" and github.TV_LABEL == "GITHUB"
    s = Store(store_root)
    fetched = run_fetches([a], timeout=10)
    [(_, counts)] = run_imports(s, [a], fetched=fetched)
    assert counts == ImportCounts(new=1)
    [(_, counts)] = run_imports(s, [a])   # inline fetch (dragonos import)
    assert counts == ImportCounts()


@pytest.mark.parametrize("bad", [
    {"repos": []},
    {"repos": "acme/widgets"},
    {"repos": ["widgets"]},
    {"token_file": ""},
    {"item_prefix": "gh"},
    {"item_prefix": "TOOLONGPREFIX"},
    {"merge_method": "fast-forward"},
    {"project_map": ["acme/widgets"]},
])
def test_bad_options_fail_the_adapter_not_the_import(store_root, gh, token_file, bad):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    opts = {**_opts(gh, token_file), **bad}
    with pytest.raises(ValueError):
        github.fetch(opts)
    a = load_adapter(AdapterSpec("dragonos.adapters.github", options=opts))
    [(_, result)] = run_imports(s, [a], fetched=run_fetches([a], timeout=10))
    assert isinstance(result, ValueError)
    assert s.get("GH-widgets-7@abc1234").state == "needs-owner"


# -- follow-ups 0.10.1 item 9: a refused token shows in dragonos status ----------------------------------

def _refuse(gh: FakeGitHub, repo: str, status: int) -> None:
    gh.route("GET", f"/repos/{repo}/pulls?state=open&per_page=100", status, {"message": "Bad credentials"})


def test_token_refused_is_recorded_and_cleared(store_root, gh, token_file, _config_dir):
    import json
    state = _config_dir / github.TOKEN_STATE
    opts = _opts(gh, token_file, repos=("acme/widgets", "acme/gadgets"))
    _refuse(gh, "acme/widgets", 401)
    _refuse(gh, "acme/gadgets", 401)
    fetched = github.fetch(opts)
    assert all(isinstance(v, GitHubError) and v.status == 401 for v in fetched.values())
    data = json.loads(state.read_text(encoding="utf-8"))
    assert data["status"] == 401 and data["refused_since"]
    assert github.status_line(opts) == f"github: token refused since {data['refused_since']}"
    state.write_text(json.dumps({"refused_since": "2026-01-01T00:00:00Z", "status": 401}), encoding="utf-8")
    github.fetch(opts)   # refused again: the first time is kept
    assert json.loads(state.read_text(encoding="utf-8"))["refused_since"] == "2026-01-01T00:00:00Z"
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])   # one repo read: the token works
    github.fetch(opts)
    assert not state.exists() and github.status_line(opts) is None
    # follow_up hitting 403 records it too
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    assert not state.exists()
    gh.route("PUT", "/repos/acme/widgets/pulls/7/merge", 403, {"message": "Resource not accessible"})
    item = _answer(s, "GH-widgets-7@abc1234", "merge")
    github.on_answer(s, item, opts)
    github.follow_up(s, s.get(item.id), opts)
    assert json.loads(state.read_text(encoding="utf-8"))["status"] == 403
    assert TOKEN not in state.read_text(encoding="utf-8")
    s.close()


def test_one_refused_repo_beside_a_read_one_records_nothing(gh, token_file, _config_dir):
    _refuse(gh, "acme/widgets", 401)
    gh.repo("acme/gadgets", [{"number": 3, "head": HEAD2}])
    github.fetch(_opts(gh, token_file, repos=("acme/widgets", "acme/gadgets")))
    assert not (_config_dir / github.TOKEN_STATE).exists()


# -- follow-ups 0.10.1 item 11: each repo has its own fetch budget -------------------------------------

def test_snapshot_slow_repo_times_out_alone(monkeypatch):
    import threading
    import time

    from dragonos.adapters import github_api
    release = threading.Event()

    def fake_repo_snapshot(gh, repo):
        if repo == "acme/slow":
            release.wait(5)
        return {"open": [], "closed": {}, "truncated": False}

    monkeypatch.setattr(github_api, "repo_snapshot", fake_repo_snapshot)
    assert github_api.REPO_FETCH_S == 45
    repos = ["acme/a", "acme/slow", "acme/b"] + [f"acme/r{n}" for n in range(10)]
    start = time.monotonic()
    try:
        out = github_api.snapshot(GitHubAPI("http://127.0.0.1:1", TOKEN), repos, repo_timeout=0.2)
    finally:
        release.set()
    assert time.monotonic() - start < 1
    assert list(out) == repos
    slow = out["acme/slow"]
    assert isinstance(slow, GitHubError) and slow.status == 0 and "timed out" in str(slow)
    assert str(slow) == "0 timed out after 0.2 s"
    assert all(isinstance(out[r], dict) for r in repos if r != "acme/slow")


# -- follow-ups 0.10.1 item 12: _failed never clobbers a concurrent save ---------------------------------

def test_failed_does_not_clobber_a_concurrent_update(store_root, gh, token_file, monkeypatch):
    from itertools import count

    from dragonos.store import store as store_mod
    ticks = count()

    def now() -> str:   # the store's clock has 1 s resolution: give every write its own second
        n = next(ticks)
        return f"2026-11-03T{n // 3600:02d}:{n // 60 % 60:02d}:{n % 60:02d}Z"

    monkeypatch.setattr(store_mod, "_now", now)
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.route("PUT", "/repos/acme/widgets/pulls/7/merge", 409, {"message": "Head branch was modified."})
    s = Store(store_root)
    opts = _opts(gh, token_file)
    _import(s, opts)
    item = _answer(s, "GH-widgets-7@abc1234", "merge")
    github.on_answer(s, item, opts)
    real = s.transition

    def transition_then_concurrent_save(*args, **kw):
        moved = real(*args, **kw)
        other = s.get(moved.id)
        other.body = "a concurrent writer's body"
        s.save(other)
        return moved

    monkeypatch.setattr(s, "transition", transition_then_concurrent_save)
    github.follow_up(s, s.get(item.id), opts)
    it = s.get(item.id)
    assert it.state == "needs-owner"
    assert it.body == "a concurrent writer's body"
    assert any("github: merge failed: 409 Head branch was modified." in line for line in s.ledger_for(item.id))
    s.close()


def test_failed_holds_the_write_lock_against_a_concurrent_writer(store_root, gh, token_file,
                                                                 monkeypatch):
    """Review I1: transition and body save are one transaction. A writer on another thread
    that starts between them waits for both and then sees the failed body; the real clock
    is used (a same-second writer is the case expect_updated alone cannot see)."""
    import threading

    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.route("PUT", "/repos/acme/widgets/pulls/7/merge", 409, {"message": "Head branch was modified."})
    s = Store(store_root)
    opts = _opts(gh, token_file)
    _import(s, opts)
    item = _answer(s, "GH-widgets-7@abc1234", "merge")
    github.on_answer(s, item, opts)
    real = s.transition
    seen: list[tuple[str, str]] = []
    blocked: list[bool] = []
    started = threading.Event()

    def concurrent_writer(iid: str) -> None:
        started.set()
        try:
            with s.write():   # BEGIN IMMEDIATE: waits while _failed holds the lock
                cur = s.get(iid)
                seen.append((cur.state, cur.body))
                cur.body = "a concurrent writer's body"
                s.save(cur)
        finally:
            s.close()   # this thread's connection

    def transition_then_concurrent_writer(*args, **kw):
        moved = real(*args, **kw)
        writer = threading.Thread(target=concurrent_writer, args=(moved.id,), daemon=True)
        writer.start()
        started.wait(5)
        writer.join(0.5)   # without one transaction the writer finishes here, before the body save
        blocked.append(writer.is_alive())
        threads.append(writer)
        return moved

    threads: list[threading.Thread] = []
    monkeypatch.setattr(s, "transition", transition_then_concurrent_writer)
    github.follow_up(s, s.get(item.id), opts)
    threads[0].join(10)
    assert not threads[0].is_alive()
    assert blocked == [True]
    assert len(seen) == 1
    state, body = seen[0]
    assert state == "needs-owner"
    assert body.startswith("merge failed: 409 Head branch was modified.")
    it = s.get(item.id)
    assert it.state == "needs-owner"
    assert it.body == "a concurrent writer's body"
    s.close()


# -- v0.14.2: a token that may not read checks (fine-grained PAT, no "Checks" permission) ----------------

_PAT_403 = {"message": "Resource not accessible by personal access token"}


def _refuse_checks(gh: FakeGitHub, repo: str, head: str, what: str = "check-runs", status: int = 403) -> None:
    path = (f"/repos/{repo}/commits/{head}/check-runs?per_page=100" if what == "check-runs"
            else f"/repos/{repo}/commits/{head}/status")
    gh.route("GET", path, status, _PAT_403)


def test_check_runs_403_reads_the_repo_with_checks_unknown(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD, "author": "ana"}])
    _refuse_checks(gh, "acme/widgets", HEAD)
    fetched = github.fetch(_opts(gh, token_file))
    assert isinstance(fetched["acme/widgets"], dict)   # the repo is read, not "not read: 403"
    s = Store(store_root)
    counts = github.import_items(s, _opts(gh, token_file), by="adapter:github", fetched=fetched)
    assert counts.new == 1
    it = s.get("GH-widgets-7@abc1234")
    assert it.extra["github"]["checks"] == "unknown"
    assert it.state == "open"   # not green: never ready, exactly like pending
    assert it.body.splitlines()[0] == "CI status unknown — check GitHub · 3 files · by ana"
    card = card_for(it, project_name=None, now=_dt.datetime.now(_dt.timezone.utc))
    assert card.why == "CI status unknown — check GitHub · 3 files · by ana"


@pytest.mark.parametrize("what,status", [("status", 403), ("status", 404), ("check-runs", 404)])
def test_status_or_check_runs_refused_is_unknown(store_root, gh, token_file, what, status):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    _refuse_checks(gh, "acme/widgets", HEAD, what, status)
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    it = s.get("GH-widgets-7@abc1234")
    assert (it.extra["github"]["checks"], it.state) == ("unknown", "open")


def test_unreadable_check_runs_never_hide_a_read_failure(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 8, "head": HEAD2, "checks": "failure"}])
    _refuse_checks(gh, "acme/widgets", HEAD2)
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    assert s.get("GH-widgets-8@def5678").extra["github"]["checks"] == "failure"


def test_check_runs_500_still_fails_the_repo(gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    _refuse_checks(gh, "acme/widgets", HEAD, status=500)
    fetched = github.fetch(_opts(gh, token_file))
    assert isinstance(fetched["acme/widgets"], GitHubError) and fetched["acme/widgets"].status == 500


def test_unknown_gates_like_pending():
    base = {"draft": False, "mergeable": True, "files": 1, "author": "a"}
    for checks in ("unknown", "pending", "failure"):
        assert github._state({**base, "checks": checks}) == "open"
    for checks in ("success", "none"):
        assert github._state({**base, "checks": checks}) == "needs-owner"


def test_unknown_item_cannot_be_answered_merge(store_root, gh, token_file):
    from dragonos.store.store import Conflict
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    _refuse_checks(gh, "acme/widgets", HEAD)
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    with pytest.raises(Conflict):
        _answer(s, "GH-widgets-7@abc1234", "merge")
    assert not gh.calls("PUT")


def test_unknown_turns_ready_when_checks_become_readable(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    _refuse_checks(gh, "acme/widgets", HEAD)
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    assert s.get("GH-widgets-7@abc1234").state == "open"
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])   # the permission is granted: success again
    _import(s, _opts(gh, token_file))
    it = s.get("GH-widgets-7@abc1234")
    assert (it.extra["github"]["checks"], it.state) == ("success", "needs-owner")
    assert it.body.splitlines()[0] == "checks success · 3 files · by octo"


def test_unreadable_checks_logged_once_per_repo_at_info(store_root, gh, token_file, caplog):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}, {"number": 8, "head": HEAD2}])
    _refuse_checks(gh, "acme/widgets", HEAD)
    _refuse_checks(gh, "acme/widgets", HEAD2)
    with caplog.at_level(logging.INFO, logger="dragonos.adapters"):
        github.fetch(_opts(gh, token_file))
    lines = [r for r in caplog.records if "not readable" in r.getMessage()]
    assert len(lines) == 1 and lines[0].levelno == logging.INFO
    assert "acme/widgets check runs not readable (403" in lines[0].getMessage()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert TOKEN not in caplog.text


# -- v0.18.0 planner: the last push of each mapped repo, only while the planner is on ---------------------------
PUSHED = "2026-11-26T10:00:00Z"


def _meta_calls(gh, repo="acme/widgets"):
    return [r for r in gh.calls("GET") if r[1] == f"/repos/{repo}"]


def test_last_push_read_and_ledgered_only_with_the_planner(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.repo("acme/other", [])
    gh.repo_meta("acme/widgets", PUSHED)
    gh.repo_meta("acme/other", PUSHED)
    s = Store(store_root)
    mapped = {"acme/widgets": "widgets"}
    _import(s, _opts(gh, token_file, repos=("acme/widgets", "acme/other"), project_map=mapped))
    assert _meta_calls(gh) == [] and s.ledger_for("widgets") == []        # planner off: no call, no line
    _import(s, _opts(gh, token_file, repos=("acme/widgets", "acme/other"), project_map=mapped, planner=True))
    assert len(_meta_calls(gh)) == 1 and _meta_calls(gh, "acme/other") == []   # only the mapped repo
    lines = s.ledger_for("widgets")
    assert len(lines) == 1 and lines[0].endswith(f"by: adapter:github · github: pushed acme/widgets {PUSHED}")
    _import(s, _opts(gh, token_file, project_map=mapped, planner=True))
    assert len(s.ledger_for("widgets")) == 1                               # the same push: no new line
    gh.repo_meta("acme/widgets", "2026-11-27T08:00:00Z")
    _import(s, _opts(gh, token_file, project_map=mapped, planner=True))
    assert s.ledger_for("widgets")[-1].endswith("github: pushed acme/widgets 2026-11-27T08:00:00Z")


def test_last_push_unreadable_changes_nothing_else(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.repo_meta("acme/widgets", None, status=404)
    s = Store(store_root)
    counts = _import(s, _opts(gh, token_file, project_map={"acme/widgets": "widgets"}, planner=True))
    assert counts == ImportCounts(new=1) and s.ledger_for("widgets") == []
    gh.repo_meta("acme/widgets", "not a time")
    _import(s, _opts(gh, token_file, project_map={"acme/widgets": "widgets"}, planner=True))
    assert s.ledger_for("widgets") == []


def test_load_adapters_sets_the_planner_option(gh, token_file):
    from dragonos.adapters.plugin import load_adapters
    spec = AdapterSpec(module="dragonos.adapters.github", options={**_opts(gh, token_file), "planner": True})
    [off], _ = load_adapters([spec])
    [on], _ = load_adapters([spec], planner=True)
    assert off.spec.options["planner"] is False and on.spec.options["planner"] is True   # config wins over options
    assert spec.options["planner"] is True   # the config's own entry is not changed


def test_two_repos_on_one_project_keep_the_latest_push(store_root, gh, token_file):
    """Re-audit 1: the project reads the newest push time across its repos, whatever order the lines were written."""
    import datetime as dt
    from dragonos import planner
    from dragonos.store.projects import Project
    gh.repo("o/app", [])
    gh.repo("o/docs", [])
    gh.repo_meta("o/app", "2026-11-27T08:00:00Z")
    gh.repo_meta("o/docs", "2025-01-01T00:00:00Z")
    s = Store(store_root)
    s.save_project(Project(slug="app", path="/r/app", name="App"))
    _import(s, _opts(gh, token_file, repos=("o/app", "o/docs"), project_map={"o/app": "app", "o/docs": "app"},
                     planner=True))
    assert [ln.rsplit(" · ", 1)[1] for ln in s.ledger_for("app")] == [
        "github: pushed o/app 2026-11-27T08:00:00Z", "github: pushed o/docs 2025-01-01T00:00:00Z"]
    [row] = planner.from_store(s, [], dt.datetime(2026, 11, 27, 12, tzinfo=dt.timezone.utc))
    assert (row["status"], row["reason"], row["sources"]["commit"]) == (
        "active", "commit pushed", "2026-11-27T08:00:00Z")


def test_push_recording_reads_the_ledger_once_per_import_by_key(store_root, gh, token_file, monkeypatch):
    """Re-audit 2: one ledger read per import, whatever the number of mapped repos, through the key index."""
    repos = [f"o/r{n}" for n in range(5)]
    for r in repos:
        gh.repo(r, [])
        gh.repo_meta(r, PUSHED)
    s = Store(store_root)
    for n in range(300):
        s.ledger_free("noise", by="dragonos", note=f"line {n}")
    calls = []
    real = s.ledger_latest
    monkeypatch.setattr(s, "ledger_latest", lambda **kw: (calls.append(kw), real(**kw))[1])
    opts = _opts(gh, token_file, repos=repos, project_map={r: f"p{n}" for n, r in enumerate(repos)}, planner=True)
    _import(s, opts)
    _import(s, opts)
    assert len(calls) == 2 and all(set(c["keys"]) == {f"p{n}" for n in range(5)} for c in calls)
    assert all(len(s.ledger_for(f"p{n}")) == 1 for n in range(5))
    plan = " ".join(str(tuple(r)) for r in s.conn.execute(
        "EXPLAIN QUERY PLAN SELECT MAX(seq) FROM ledger WHERE key IN ('p0', 'p1') AND by = 'x' GROUP BY key"))
    assert "ledger_key_seq" in plan


def test_slow_push_read_leaves_the_pr_import_intact(store_root, gh, token_file, monkeypatch, caplog):
    """Re-audit 3: the push reads stop at their own budget; the PR snapshot is used as read."""
    import time as _time
    monkeypatch.setattr(github, "PUSHED_BUDGET_S", 0.5)
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.repo_meta("acme/widgets", PUSHED)
    gh.delays[("GET", "/repos/acme/widgets")] = 3.0
    s = Store(store_root)
    opts = _opts(gh, token_file, project_map={"acme/widgets": "widgets"}, planner=True)
    start = _time.monotonic()
    with caplog.at_level(logging.WARNING, logger="dragonos.adapters"):
        fetched = github.fetch(opts)
    assert _time.monotonic() - start < 2.5
    counts = github.import_items(s, opts, by="adapter:github", fetched=fetched)
    assert counts == ImportCounts(new=1) and s.ledger_for("widgets") == []
    assert any("last push not read" in r.getMessage() for r in caplog.records)


# -- Hubs Phase 9 (offload design §4): a hub repo's worker branches, only while hubs.worker_refs is on ---------------
REFS = "/repos/acme/widgets/git/matching-refs/heads/worker/nova/"
SHA1, SHA2 = "1" * 40, "2" * 40
ON = {"acme/widgets": "nova"}


def _ref(branch: str, sha: str, kind: str = "commit") -> dict:
    return {"ref": f"refs/heads/{branch}", "object": {"sha": sha, "type": kind}}


def _ref_calls(gh):
    return [r for r in gh.calls("GET") if "/git/matching-refs/" in r[1]]


def _worker_lines(s: Store, hub: str = "nova") -> list[str]:
    return [ln.rsplit(" · ", 1)[1] for ln in s.ledger_for(f"hubworkers.{hub}", n=1000)]


def test_worker_refs_read_only_when_on_and_one_line_per_new_sha(store_root, gh, token_file):
    gh.repo("acme/widgets", [])
    gh.route("GET", REFS, 200, [_ref("worker/nova/typo-sweep", SHA1)])
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    _import(s, _opts(gh, token_file, worker_refs={"acme/other": "nova"}))   # not this repo
    assert _ref_calls(gh) == [] and _worker_lines(s) == []
    on = _opts(gh, token_file, worker_refs={"ACME/Widgets": "nova"})
    _import(s, on)
    assert [c[1] for c in _ref_calls(gh)] == [REFS]                    # the mapped hub's prefix only
    assert _worker_lines(s) == [f"github: worker-ref acme/widgets:worker/nova/typo-sweep {SHA1}"]
    assert " · by: adapter:github · github: worker-ref " in s.ledger_for("hubworkers.nova")[0]
    _import(s, on)
    assert len(_worker_lines(s)) == 1                                   # the same sha: no new line
    gh.route("GET", REFS, 200, [_ref("worker/nova/typo-sweep", SHA2), _ref("worker/ops/x", SHA1)])
    _import(s, on)
    assert _worker_lines(s)[-1] == f"github: worker-ref acme/widgets:worker/nova/typo-sweep {SHA2}"
    assert _worker_lines(s, "ops") == []                                # another hub's branch is never kept
    gh.route("GET", REFS, 200, [_ref("worker/nova/typo-sweep", SHA1)])   # back to an older sha: a new line
    _import(s, on)
    assert len(_worker_lines(s)) == 3


@pytest.mark.parametrize("branch,sha,kind", [
    ("worker/nova", SHA1, "commit"), ("worker/nova/a/b", SHA1, "commit"), ("worker/Nova/x", SHA1, "commit"),
    ("worker/novan/x", SHA1, "commit"), ("worker/nova/" + "s" * 33, SHA1, "commit"),
    ("worker/nova/-x", SHA1, "commit"), ("worker/nova/x y", SHA1, "commit"), ("worker/nova/x", "abc", "commit"),
    ("worker/nova/x", "A" * 40, "commit"), ("worker/nova/x", SHA1, "tag"), ("workers/nova/x", SHA1, "commit"),
])
def test_worker_ref_names_outside_the_pattern_are_ignored(store_root, gh, token_file, branch, sha, kind):
    gh.repo("acme/widgets", [])
    gh.route("GET", REFS, 200, [_ref(branch, sha, kind), {"ref": 3}, "x", {"ref": "refs/tags/worker/nova/x",
                                                                          "object": {"sha": SHA1}}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file, worker_refs=ON))
    assert [r["key"] for r in s.ledger_latest(by="adapter:github", note_prefix="github: worker-ref ")] == []


def test_worker_refs_capped_at_fifty_after_the_hub_filter_and_the_cut_logged(store_root, gh, token_file, caplog):
    gh.repo("acme/widgets", [])
    strangers = [_ref(f"worker/other/w{n}", SHA1) for n in range(60)]   # not the mapped hub: never take a place
    gh.route("GET", REFS, 200, strangers + [_ref(f"worker/nova/w{n}", SHA1) for n in range(60)])
    s = Store(store_root)
    with caplog.at_level(logging.WARNING, logger="dragonos.adapters"):
        _import(s, _opts(gh, token_file, worker_refs=ON))
    lines = _worker_lines(s)
    assert len(lines) == 50 and lines[-1].endswith(f"worker/nova/w49 {SHA1}")
    assert _worker_lines(s, "other") == []
    assert any("10 more worker branches of hub nova" in r.getMessage() for r in caplog.records)


def _cut_notices(s):
    return [it for it in s.items_with_extra("waker_key") if it.extra["waker_key"].startswith("worker-refs-cut:")]


def test_recorded_worker_refs_never_take_the_caps_places(store_root, gh, token_file):
    # Phase 9 re-audit N4: refs whose sha is already recorded are dropped before the cap, so branch 51+ wake the hub
    gh.repo("acme/widgets", [])
    gh.route("GET", REFS, 200, [_ref(f"worker/nova/w{n}", SHA1) for n in range(60)])
    s = Store(store_root)
    _import(s, _opts(gh, token_file, worker_refs=ON))
    assert len(_worker_lines(s)) == 50
    [notice] = _cut_notices(s)                            # one notice for the cut, a Seen-only flag
    assert notice.state == "needs-owner" and [o.id for o in notice.options] == ["seen"]
    assert "acme/widgets" in notice.title and "10" in notice.body
    _import(s, _opts(gh, token_file, worker_refs=ON))      # next pass: the 50 recorded are skipped, the 10 land
    assert len(_worker_lines(s)) == 60 and _worker_lines(s)[-1].endswith(f"worker/nova/w59 {SHA1}")
    gh.route("GET", REFS, 200, [_ref(f"worker/nova/w{n}", SHA2) for n in range(60)])
    _import(s, _opts(gh, token_file, worker_refs=ON))      # another cut: still the one notice
    assert len(_worker_lines(s)) == 110 and len(_cut_notices(s)) == 1


def test_a_hub_slug_too_long_for_worker_branches_is_never_read(store_root, gh, token_file, caplog):
    gh.repo("acme/widgets", [])
    s = Store(store_root)
    with caplog.at_level(logging.WARNING, logger="dragonos.adapters"):
        counts = _import(s, _opts(gh, token_file, worker_refs={"acme/widgets": "h" * 25}))
    assert counts == ImportCounts() and _ref_calls(gh) == []
    assert any("worker branches not read" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("status,body", [(404, {"message": "Not Found"}), (200, {"not": "a list"}),
                                         (403, {"message": "Resource not accessible"})])
def test_a_worker_refs_failure_keeps_the_pr_import(store_root, gh, token_file, caplog, status, body):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.route("GET", REFS, status, body)
    s = Store(store_root)
    with caplog.at_level(logging.WARNING, logger="dragonos.adapters"):
        counts = _import(s, _opts(gh, token_file, worker_refs=ON))
    assert counts == ImportCounts(new=1) and _worker_lines(s) == []
    assert any("worker branches not read" in r.getMessage() for r in caplog.records)


def test_slow_worker_refs_stop_at_the_push_budget(store_root, gh, token_file, monkeypatch):
    import time as _time
    monkeypatch.setattr(github, "PUSHED_BUDGET_S", 0.5)
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD}])
    gh.repo_meta("acme/widgets", PUSHED)
    gh.route("GET", REFS, 200, [_ref("worker/nova/x", SHA1)])
    gh.delays[("GET", REFS)] = 3.0
    s = Store(store_root)
    opts = _opts(gh, token_file, project_map={"acme/widgets": "widgets"}, planner=True, worker_refs=ON)
    start = _time.monotonic()
    fetched = github.fetch(opts)
    assert _time.monotonic() - start < 2.5
    assert github.import_items(s, opts, by="adapter:github", fetched=fetched) == ImportCounts(new=1)
    assert len(s.ledger_for("widgets")) == 1 and _worker_lines(s) == []   # the push read still landed


def test_load_adapters_sets_the_worker_refs_option(gh, token_file):
    from dragonos.adapters.plugin import load_adapters
    spec = AdapterSpec(module="dragonos.adapters.github",
                       options={**_opts(gh, token_file), "worker_refs": {"x/y": "h"}})
    [off], _ = load_adapters([spec])
    [on], _ = load_adapters([spec], worker_refs=ON, planner=True)
    assert off.spec.options["worker_refs"] == {} and on.spec.options["worker_refs"] == ON
    assert on.spec.options["planner"] is True and spec.options["worker_refs"] == {"x/y": "h"}
    with pytest.raises(ValueError, match="worker_refs"):
        github.fetch({**_opts(gh, token_file), "worker_refs": ["acme/widgets"]})


# -- 2026-11-29: a token that cannot read checks is said once, as one notice per repo -----------------------------

def _checks_notices(s: Store) -> list:
    return [it for it in s.list_items() if it.title.startswith("GitHub token cannot read checks")]


def test_unreadable_checks_file_one_notice_per_repo_once(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD, "author": "ana"}])
    _refuse_checks(gh, "acme/widgets", HEAD)
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    _import(s, _opts(gh, token_file))
    (notice,) = _checks_notices(s)
    assert notice.title == "GitHub token cannot read checks for acme/widgets"
    assert notice.state == "needs-owner" and "Checks: read" in notice.body
    s.transition(notice.id, "done", by="owner", note="seen")
    _import(s, _opts(gh, token_file))
    assert len(_checks_notices(s)) == 1   # never a second one for the repo


def test_readable_checks_file_no_notice(store_root, gh, token_file):
    gh.repo("acme/widgets", [{"number": 7, "head": HEAD, "author": "ana"}])
    s = Store(store_root)
    _import(s, _opts(gh, token_file))
    assert _checks_notices(s) == []
