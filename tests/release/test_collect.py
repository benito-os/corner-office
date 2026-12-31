"""The collectors: git plumbing on a temporary repo (merges, squash commits, direct commits, renames) and the GitHub
mode on a fake API (pages, the call budget, the 300-file limit, a commit not on main). No network."""
from __future__ import annotations

import base64
import json

import pytest

from dragonos.adapters.github_api import GitHubError
from dragonos.release import collect, evidence
from dragonos.release.model import MAX_FILES
from tests.release import helpers as h

VF = ("app/__init__.py", '__version__ = "(.+)"')


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    h.git(r, "init", "-q", "-b", "main")
    h.write(r, "app/__init__.py", '__version__ = "0.1.0"\n')
    h.write(r, "app/old_name.py", "x = 1\n")
    h.write(r, "package.json", '{"dependencies": {"a": "1"}}\n')
    h.git(r, "add", "-A")
    h.git(r, "commit", "-q", "-m", "start")
    h.git(r, "tag", "v0.1.0")
    # a PR merged with a merge commit
    h.git(r, "checkout", "-q", "-b", "feature")
    h.write(r, "client/src/Home.tsx", "export const t = 'Hi';\n")
    h.git(r, "add", "-A")
    h.git(r, "commit", "-q", "-m", "Home page text")
    h.git(r, "checkout", "-q", "main")
    h.git(r, "merge", "-q", "--no-ff", "feature", "-m", "Merge PR #5: Home page text")
    # a squash-merged PR, a direct commit with a rename, and a manifest change
    h.write(r, "server/auth.ts", "app.get('/api/me', h)\n")
    h.git(r, "add", "-A")
    h.git(r, "commit", "-q", "-m", "fix: sign-in check (#6)")
    h.git(r, "mv", "app/old_name.py", "app/new_name.py")
    h.write(r, "package.json", '{"dependencies": {"a": "1", "b": "2"}}\n')
    h.write(r, "app/__init__.py", '__version__ = "0.2.0"\n')
    h.git(r, "add", "-A")
    h.git(r, "commit", "-q", "-m", "Published your App")
    return r


def test_git_mode_reads_prs_loose_commits_renames_and_manifests(repo):
    f = collect.collect_git(repo, repo="o/app", from_tag="v0.1.0", to_ref="main", version_file=VF)
    assert f.mode == "git" and f.from_is_ancestor is True and f.on_main is True
    assert f.tag == "v0.2.0" and f.version_text == "0.2.0" and f.tag_at is None
    assert [(p["n"], p["title"]) for p in f.prs] == [(5, "Home page text"), (6, "fix: sign-in check")]
    assert f.prs[0]["files"] == ["client/src/Home.tsx"] and f.prs[0]["labels"] == []
    assert [c["subject"] for c in f.loose] == ["Published your App"]
    renamed = next(x for x in f.files if x["path"] == "app/new_name.py")
    assert renamed["status"] == "R" and renamed["previous"] == "app/old_name.py"
    assert f.patches["server/auth.ts"]["added"] == ["app.get('/api/me', h)"]
    assert json.loads(f.manifests["package.json"]["to"])["dependencies"]["b"] == "2"
    assert f.checks == "not read" and f.files_complete is True and f.evidence_text is None
    assert f.evidence_path == "docs/releases/v0.2.0.md"


def test_git_mode_not_on_main_existing_tag_and_unknown_refs(repo):
    h.git(repo, "checkout", "-q", "-b", "side")
    h.write(repo, "z.txt", "z\n")
    h.git(repo, "add", "-A")
    h.git(repo, "commit", "-q", "-m", "side work")
    h.git(repo, "tag", "v0.2.0", "main")
    f = collect.collect_git(repo, repo="o/app", from_tag="v0.1.0", to_ref="side", version_file=VF)
    assert f.on_main is False and f.tag_at == h.git(repo, "rev-parse", "main")
    bad = collect.collect_git(repo, repo="o/app", from_tag="v9.9.9", to_ref="side")
    assert bad.from_sha is None and "from-tag v9.9.9 not found in the clone" in bad.notes


def test_git_mode_reads_evidence_and_review_freshness(repo):
    reviewed = h.git(repo, "rev-parse", "HEAD")
    h.write(repo, "docs/releases/v0.2.0.md", h.evidence(reviewed).replace("v0.18.0", "v0.2.0").replace("v0.17.0", "v0.1.0"))
    h.git(repo, "add", "-A")
    h.git(repo, "commit", "-q", "-m", "release notes")
    f = collect.collect_git(repo, repo="o/app", from_tag="v0.1.0", to_ref="main", version_file=VF)
    assert f.evidence_text and f.review == {"reviewed_sha": reviewed, "ancestor": True,
                                             "changed": ["docs/releases/v0.2.0.md"]}


def test_over_300_files_is_incomplete(tmp_path):
    r = tmp_path / "big"
    r.mkdir()
    h.git(r, "init", "-q", "-b", "main")
    h.write(r, "a.txt", "a\n")
    h.git(r, "add", "-A")
    h.git(r, "commit", "-q", "-m", "a")
    h.git(r, "tag", "v1.0.0")
    for n in range(MAX_FILES + 5):
        h.write(r, f"f/{n}.txt", f"{n}\n")
    h.git(r, "add", "-A")
    h.git(r, "commit", "-q", "-m", "many")
    f = collect.collect_git(r, repo="o/big", from_tag="v1.0.0", to_ref="main", tag="v1.1.0")
    assert f.files_complete is False and len(f.files) == MAX_FILES


# -- API mode -------------------------------------------------------------------------------------------------------
FROM, TO, MAIN = "1" * 40, "2" * 40, "3" * 40


def _content(text: str) -> dict:
    return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


class FakeGitHub:
    def __init__(self, *, commits=3, files=2, on_main=True, closed_pages=1):
        self.calls: list[str] = []
        shas = [f"{n:040x}" for n in range(1, commits + 1)]
        self.shas = shas
        self.routes = {
            "/repos/o/app/commits/v0.1.0": {"sha": FROM, "commit": {"committer": {"date": "2026-11-01T00:00:00Z"}}},
            "/repos/o/app/commits/main": {"sha": TO, "commit": {"committer": {"date": "2026-11-20T00:00:00Z"}}},
            f"/repos/o/app/compare/{TO}...main": {"status": "ahead" if on_main else "diverged",
                                                  "behind_by": 0 if on_main else 2},
            f"/repos/o/app/contents/app/__init__.py?ref={TO}": _content('__version__ = "0.2.0"\n'),
            f"/repos/o/app/commits/{TO}/status": {"statuses": [{"state": "success"}]},
            f"/repos/o/app/commits/{TO}/check-runs?per_page=100": {"check_runs": []},
        }
        file_list = [{"filename": f"src/{n}.py", "status": "modified", "patch": "@@\n+x = 1\n-y"}
                     for n in range(files)]
        pages = [shas[i:i + 100] for i in range(0, len(shas), 100)] or [[]]
        for i, page in enumerate(pages, 1):
            self.routes[f"/repos/o/app/compare/{FROM}...{TO}?per_page=100&page={i}"] = {
                "behind_by": 0, "total_commits": len(shas), "files": file_list if i == 1 else [],
                "commits": [{"sha": s, "commit": {"message": f"commit {s[-3:]}\n\nbody"}} for s in page]}
        merged = {"number": 7, "title": "Add thing", "merge_commit_sha": shas[-1], "merged_at": "x",
                  "updated_at": "2026-11-19T00:00:00Z", "labels": [{"name": "fix"}]}
        self.routes["/repos/o/app/pulls?state=closed&sort=updated&direction=desc&per_page=50&page=1"] = \
            [merged] + [{"number": 100 + n, "merge_commit_sha": "f" * 40, "merged_at": None,
                         "updated_at": "2026-11-18T00:00:00Z"} for n in range(49 if closed_pages > 1 else 0)]
        self.routes["/repos/o/app/pulls?state=closed&sort=updated&direction=desc&per_page=50&page=2"] = \
            [{"number": 99, "merge_commit_sha": "e" * 40, "merged_at": "x", "updated_at": "2026-10-01T00:00:00Z"}]
        self.routes["/repos/o/app/pulls/7/files?per_page=100"] = [{"filename": "src/0.py"}]
        self.routes["/repos/o/app/tags?per_page=100"] = [{"name": "v0.1.0", "commit": {"sha": FROM}},
                                                         {"name": "v0.3.0", "commit": {"sha": "9" * 40}}]
        self.routes[f"/repos/o/app/compare/{FROM}...main"] = {"behind_by": 0}
        self.routes[f"/repos/o/app/compare/{'9' * 40}...main"] = {"behind_by": 1}   # a later tag off main
        self.routes["/repos/o/app/pulls/7/commits?per_page=100"] = [{"sha": shas[-1]}]

    def get(self, path):
        self.calls.append(path)
        if path not in self.routes:
            raise GitHubError(404, "Not Found")
        return self.routes[path]


def _api(gh, **kw):
    return collect.collect_github(gh, repo="o/app", from_tag="v0.1.0", to_ref="main", version_file=VF, **kw)


def test_api_mode_reads_the_range_prs_and_checks():
    gh = FakeGitHub()
    f = _api(gh)
    assert f.mode == "api" and f.from_sha == FROM and f.to_sha == TO and f.on_main is True
    assert f.tag == "v0.2.0" and f.tag_at is None and f.checks == "success"
    assert [(p["n"], p["labels"], p["files"]) for p in f.prs] == [(7, ["fix"], ["src/0.py"])]
    assert [c["subject"] for c in f.loose] == ["commit 001", "commit 002"]
    assert f.patches["src/0.py"] == {"added": ["x = 1"], "removed": 1}
    assert f.files_complete and f.calls == len(gh.calls)
    assert all(not c.startswith(("/repos/o/app/git/refs", "PUT", "POST")) for c in gh.calls)


def test_api_mode_pages_commits_and_closed_prs():
    gh = FakeGitHub(commits=150, closed_pages=2)
    f = _api(gh)
    assert len(f.loose) + len(f.prs) == 150
    assert f"/repos/o/app/compare/{FROM}...{TO}?per_page=100&page=2" in gh.calls
    assert "/repos/o/app/pulls?state=closed&sort=updated&direction=desc&per_page=50&page=2" in gh.calls


def test_api_mode_budget_and_file_limit():
    f = _api(FakeGitHub(), max_calls=4)
    assert f.files_complete is False and f.calls == 4 and any("budget spent" in n for n in f.notes)
    clock = iter([0.0, 0.0, 50.0, 50.0, 50.0])
    assert _api(FakeGitHub(), clock=lambda: next(clock)).files_complete is False
    big = _api(FakeGitHub(files=MAX_FILES))
    assert big.files_complete is False and len(big.files) == MAX_FILES


def test_api_mode_not_on_main_and_unreadable_checks():
    gh = FakeGitHub(on_main=False)
    del gh.routes[f"/repos/o/app/commits/{TO}/check-runs?per_page=100"]
    f = _api(gh)
    assert f.on_main is False and f.checks == "unknown"


def test_git_mode_reads_the_latest_release_tag_on_main(repo):
    h.git(repo, "tag", "v0.0.9", "v0.1.0")
    h.git(repo, "tag", "not-a-release", "main")
    h.git(repo, "checkout", "-q", "-b", "side")
    h.write(repo, "s.txt", "s\n")
    h.git(repo, "add", "-A")
    h.git(repo, "commit", "-q", "-m", "side")
    h.git(repo, "tag", "v9.0.0")   # not on main
    h.git(repo, "checkout", "-q", "main")
    f = collect.collect_git(repo, repo="o/app", from_tag="v0.1.0", to_ref="main", version_file=VF)
    assert f.latest_tag == "v0.1.0"
    h.git(repo, "tag", "v0.1.1", "main")
    assert collect.collect_git(repo, repo="o/app", from_tag="v0.1.0", to_ref="main").latest_tag == "v0.1.1"


def test_api_mode_reads_the_latest_release_tag_on_main():
    assert _api(FakeGitHub()).latest_tag == "v0.1.0"   # v0.3.0 is higher but not on main


def test_git_review_counts_a_move_into_docs_releases_as_a_code_change(repo):
    reviewed = h.git(repo, "rev-parse", "HEAD")
    (repo / "docs" / "releases" / "v0.2.0").mkdir(parents=True)
    h.git(repo, "mv", "server/auth.ts", "docs/releases/v0.2.0/auth.ts")
    h.write(repo, "docs/releases/v0.2.0.md", h.evidence(reviewed).replace("v0.18.0", "v0.2.0").replace("v0.17.0", "v0.1.0"))
    h.git(repo, "add", "-A")
    h.git(repo, "commit", "-q", "-m", "evidence and a move")
    f = collect.collect_git(repo, repo="o/app", from_tag="v0.1.0", to_ref="main", version_file=VF)
    assert "server/auth.ts" in f.review["changed"]
    assert evidence.fresh(f.review, "docs/releases/") == (False, 1)


def test_api_review_counts_previous_names_and_a_capped_list_is_never_fresh():
    gh = FakeGitHub()
    moved = [{"filename": "docs/releases/v0.2.0/x.py", "previous_filename": "src/gate.py", "status": "renamed"}]
    gh.routes[f"/repos/o/app/compare/{'c' * 40}...{TO}"] = {"behind_by": 0, "files": moved}
    review = collect._api_review(collect._Budget(gh, 5, 45, lambda: 0.0), "o/app", "c" * 40, TO)
    assert "src/gate.py" in review["changed"] and evidence.fresh(review, "docs/releases/")[0] is False
    many = [{"filename": f"docs/releases/v0.2.0/p{n:03}.txt"} for n in range(MAX_FILES)]
    gh.routes[f"/repos/o/app/compare/{'c' * 40}...{TO}"] = {"behind_by": 0, "files": many}
    review = collect._api_review(collect._Budget(gh, 5, 45, lambda: 0.0), "o/app", "c" * 40, TO)
    assert evidence.fresh(review, "docs/releases/") == (False, -2)


def test_api_file_without_a_patch_makes_the_flags_unknown():
    gh = FakeGitHub()
    page = gh.routes[f"/repos/o/app/compare/{FROM}...{TO}?per_page=100&page=1"]
    page["files"] = [{"filename": "server/routes.ts", "status": "modified"},          # too large: no patch
                     {"filename": "docs/releases/v0.2.0/shot.png", "status": "added"}]   # binary: expected
    f = _api(gh)
    assert f.files_complete is False and any("without a patch" in n for n in f.notes)
    gh2 = FakeGitHub()
    gh2.routes[f"/repos/o/app/compare/{FROM}...{TO}?per_page=100&page=1"]["files"] = \
        [{"filename": "docs/releases/v0.2.0/shot.png", "status": "added"}]
    assert _api(gh2).files_complete is True


def test_the_releases_own_tag_at_the_release_commit_is_left_out_of_the_latest_tag_rule(repo):
    from dragonos.release import build as rbuild
    h.git(repo, "tag", "v0.2.0", "main")   # pushed before a deploy that then failed
    f = collect.collect_git(repo, repo="o/app", from_tag="v0.1.0", to_ref="main", version_file=VF)
    assert f.tag_at == f.to_sha and f.latest_tag == "v0.1.0"
    a = h.app(name="app", repo="o/app", version_file=VF)
    refusals = rbuild.build(f, a, enabled=True, now=h.NOW, owner="o").refusals
    assert not any("latest release tag" in r or "already exists" in r for r in refusals), refusals
    h.write(repo, "later.txt", "x\n")
    h.git(repo, "add", "-A")
    h.git(repo, "commit", "-q", "-m", "later")   # the tag is no longer at the release commit: it counts again
    f2 = collect.collect_git(repo, repo="o/app", from_tag="v0.1.0", to_ref="main", tag="v0.2.1")
    assert f2.latest_tag == "v0.2.0"


def test_api_own_tag_is_skipped_and_unreadable_tags_are_noted():
    gh = FakeGitHub()
    gh.routes["/repos/o/app/git/ref/tags/v0.2.0"] = {"object": {"type": "commit", "sha": TO}}
    gh.routes["/repos/o/app/tags?per_page=100"].append({"name": "v0.2.0", "commit": {"sha": TO}})
    gh.routes[f"/repos/o/app/compare/{TO}...main"] = {"behind_by": 0, "status": "identical"}
    assert _api(gh).latest_tag == "v0.1.0"
    gh2 = FakeGitHub()
    del gh2.routes["/repos/o/app/tags?per_page=100"]
    f = _api(gh2)
    assert f.latest_tag is None and "the release tags on main could not be read" in f.notes


def test_api_pure_rename_needs_no_patch():
    gh = FakeGitHub()
    gh.routes[f"/repos/o/app/compare/{FROM}...{TO}?per_page=100&page=1"]["files"] = \
        [{"filename": "misc/helpers.py", "previous_filename": "server/auth.ts", "status": "renamed", "changes": 0}]
    f = _api(gh)
    assert f.files_complete is True
    assert f.files == [{"path": "misc/helpers.py", "status": "R", "previous": "server/auth.ts"}]
