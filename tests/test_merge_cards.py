"""The merge-card rule the brief runs first (dragonos.merge_cards).

The rule: "Before each brief, check every PR on an open merge card. Drop PRs that are merged or
closed; close the card when none is left. If a newer card names the same PR, keep it only on the newer card."
Fail safe: a PR whose state is unknown (GitHub not read) leaves its card as it is. A card closed this way is
recorded as closed because its PRs are done (by dragonos, no answer), never as an owner answer, and its action
never runs."""
from dragonos import merge_cards
from dragonos.brief import render_brief
from dragonos.lanes.records import LaneStore
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from dragonos.waker import SOURCE as WAKER

REPO = "acme/Web"
OTHER = "acme/gadgets"


def _gh_item(store: Store, repo: str, number: int, head: str, state: str = "dropped") -> str:
    """The GitHub adapter's item for one PR head (what a card's refs name)."""
    iid = f"GH-{repo.split('/', 1)[1]}-{number}@{head[:7]}"
    store.save(Item(id=iid, kind="task", state=state, title=f"Merge #{number}?", source="github", klass="pr",
                    extra={"github": {"repo": repo, "number": number, "head": head}}))
    return iid


def _card(store: Store, card_id: str, refs: list[str], *, created: str, title: str = "Merge them?",
          options=None, key: str | None = None) -> Item:
    item = Item(id=card_id, kind="approval", state="needs-owner", title=title, source=WAKER,
                options=options or [Option("merge-on-github", "I will merge on GitHub", recommended=True),
                                    Option("later", "Later")],
                extra={"waker_key": key or f"t:{card_id}", "tv_label": "DRAGON", **({"refs": refs} if refs else {})})
    store.save(item)
    store.conn.execute("UPDATE items SET created = ?, updated = ? WHERE id = ?", (created, created, card_id))
    return store.get(card_id)


def _reader(states: dict):
    calls = []

    def read(prs):
        calls.append(sorted(prs))
        return {pr: states.get(pr) for pr in prs}
    read.calls = calls
    return read


def _ledger(store: Store, iid: str) -> list[str]:
    return store.ledger_for(iid)


def test_all_merged_closes_the_card_as_done_not_as_an_owner_answer(store_root):
    s = Store(store_root)
    a, b = _gh_item(s, REPO, 2, "a" * 40), _gh_item(s, REPO, 101, "b" * 40)
    _card(s, "DW-1", [a, b], created="2026-12-20T10:00:00Z")
    out = merge_cards.sweep(s, _reader({(REPO, 2): "merged", (REPO, 101): "merged"}))
    card = s.get("DW-1")
    assert card.state == "done"
    assert card.answer is None                      # no option chosen: the card's action never runs
    assert card.extra[merge_cards.EXTRA_KEY]["closed"] == merge_cards.CLOSED_PRS_DONE
    lines = _ledger(s, "DW-1")
    closing = [ln for ln in lines if "needs-owner→done" in ln]
    assert len(closing) == 1 and "by: dragonos" in closing[0], lines
    assert "its PRs are done" in closing[0] and "not an owner answer" in closing[0], closing
    assert not any("by: owner" in ln for ln in lines), lines
    assert out == ["card DW-1 closed: its PRs are done (Web #2 merged, Web #101 merged)"]
    s.close()


def test_some_merged_drops_only_those_and_keeps_the_card_open(store_root):
    s = Store(store_root)
    a, b, c = (_gh_item(s, REPO, n, h * 40) for n, h in ((1, "a"), (2, "b"), (3, "c")))
    before = _card(s, "DW-1", [a, b, c], created="2026-12-20T10:00:00Z", title="Merge Web #1, #2 and #3?")
    merge_cards.sweep(s, _reader({(REPO, 1): "open", (REPO, 2): "merged", (REPO, 3): "open"}))
    card = s.get("DW-1")
    assert card.state == "needs-owner" and card.answer is None
    assert card.updated == before.updated           # the desk's expect_updated stays valid
    assert card.extra["refs"] == [a, c]
    mark = card.extra[merge_cards.EXTRA_KEY]
    assert mark["open"] == ["Web #1", "Web #3"] and mark["dropped"] == ["Web #2 merged"]
    brief = render_brief(s, LaneStore(s), "2026-12-29")
    line = next(ln for ln in brief.splitlines() if ln.startswith("- DW-1 "))
    assert line.endswith("· still open: Web #1, Web #3"), line
    s.close()


def test_closed_without_merging_counts_as_done(store_root):
    s = Store(store_root)
    a, b = _gh_item(s, REPO, 80, "a" * 40), _gh_item(s, REPO, 83, "b" * 40)
    _card(s, "DW-1", [a, b], created="2026-12-20T10:00:00Z")
    out = merge_cards.sweep(s, _reader({(REPO, 80): "closed", (REPO, 83): "merged"}))
    assert s.get("DW-1").state == "done" and s.get("DW-1").answer is None
    assert out == ["card DW-1 closed: its PRs are done (Web #80 closed unmerged, Web #83 merged)"]
    s.close()


def test_a_pr_state_github_could_not_give_leaves_the_card_as_it_is(store_root):
    s = Store(store_root)
    a, b = _gh_item(s, REPO, 2, "a" * 40), _gh_item(s, REPO, 3, "b" * 40)
    before = _card(s, "DW-1", [a, b], created="2026-12-20T10:00:00Z")
    assert merge_cards.sweep(s, _reader({(REPO, 2): "merged", (REPO, 3): None})) == []
    card = s.get("DW-1")
    assert (card.state, card.extra, card.updated) == (before.state, before.extra, before.updated)
    s.close()


def test_a_reader_that_fails_changes_nothing(store_root):
    s = Store(store_root)
    a = _gh_item(s, REPO, 2, "a" * 40)
    before = _card(s, "DW-1", [a], created="2026-12-20T10:00:00Z")

    def broken(prs):
        raise OSError("network down")
    assert merge_cards.sweep(s, broken) == []
    card = s.get("DW-1")
    assert (card.state, card.extra) == (before.state, before.extra)
    s.close()


def test_a_ref_that_names_no_known_repo_leaves_the_card_as_it_is(store_root):
    s = Store(store_root)
    a = _gh_item(s, REPO, 2, "a" * 40)
    before = _card(s, "DW-1", [a, "GH-Elsewhere-9@abcdef0"], created="2026-12-20T10:00:00Z")
    read = _reader({(REPO, 2): "merged"})
    assert merge_cards.sweep(s, read) == []
    assert s.get("DW-1").extra == before.extra and s.get("DW-1").state == "needs-owner"
    s.close()


def test_same_pr_on_two_cards_stays_only_on_the_newer_one(store_root):
    s = Store(store_root)
    old71, new71 = _gh_item(s, REPO, 1, "a" * 40), _gh_item(s, REPO, 1, "b" * 40)   # two heads, one PR
    p78 = _gh_item(s, REPO, 3, "c" * 40)
    _card(s, "DW-1", [old71], created="2026-12-20T10:00:00Z")            # only #1: nothing left after the move
    _card(s, "DW-2", [old71, p78], created="2026-12-21T10:00:00Z")       # #1 and #3: keeps #3
    _card(s, "DW-3", [new71], created="2026-12-28T10:00:00Z")            # newest: keeps #1
    out = merge_cards.sweep(s, _reader({(REPO, 1): "open", (REPO, 3): "open"}))
    one, two, three = s.get("DW-1"), s.get("DW-2"), s.get("DW-3")
    assert one.state == "done" and one.answer is None
    assert one.extra[merge_cards.EXTRA_KEY]["closed"] == merge_cards.CLOSED_PRS_DONE
    assert one.extra[merge_cards.EXTRA_KEY]["dropped"] == ["Web #1 on newer card DW-3"]
    assert two.state == "needs-owner" and two.extra["refs"] == [p78]
    assert three.state == "needs-owner" and three.extra["refs"] == [new71]
    assert merge_cards.EXTRA_KEY not in three.extra
    assert "card DW-1 closed: its PRs are done or on a newer card (Web #1 on newer card DW-3)" in out
    assert any("by: dragonos" in ln and "not an owner answer" in ln for ln in s.ledger_for("DW-1"))
    brief = render_brief(s, LaneStore(s), "2026-12-29")
    assert next(ln for ln in brief.splitlines() if ln.startswith("- DW-1 ")).endswith(f"· {merge_cards.BRIEF_MOVED}")
    s.close()


def test_a_newer_card_keeps_the_pr_even_when_the_older_one_is_unreadable(store_root):
    """The move needs no GitHub answer for the newer card, but an unknown PR on the older card keeps it as it is."""
    s = Store(store_root)
    p71, p78 = _gh_item(s, REPO, 1, "a" * 40), _gh_item(s, REPO, 3, "b" * 40)
    before = _card(s, "DW-1", [p71, p78], created="2026-12-20T10:00:00Z")
    _card(s, "DW-2", [p71], created="2026-12-28T10:00:00Z")
    merge_cards.sweep(s, _reader({(REPO, 1): "open", (REPO, 3): None}))
    assert s.get("DW-1").extra == before.extra and s.get("DW-1").state == "needs-owner"
    s.close()


def test_only_open_waker_merge_cards_are_touched(store_root):
    s = Store(store_root)
    a = _gh_item(s, REPO, 2, "a" * 40)
    _card(s, "DW-1", [a], created="2026-12-20T10:00:00Z",
          options=[Option("yes", "Yes", recommended=True), Option("later", "Later")])   # not a merge card
    answered = _card(s, "DW-2", [a], created="2026-12-21T10:00:00Z")
    s.transition("DW-2", "done", by="owner", answer={"option_id": "later"})
    s.save(Item(id="Q-1", kind="approval", state="needs-owner", title="Merge?", source="decision-queue",
                options=[Option("merge-on-github", "Merge", recommended=True)], extra={"refs": [a]}))
    assert merge_cards.sweep(s, _reader({(REPO, 2): "merged"})) == []
    assert s.get("DW-1").state == "needs-owner" and s.get("Q-1").state == "needs-owner"
    assert s.get("DW-2").answer == {"option_id": "later"} and answered.id == "DW-2"
    s.close()


def test_a_work_run_pr_card_is_read_from_its_key(store_root):
    s = Store(store_root)
    url = f"https://github.com/{OTHER}/pull/114"
    _card(s, "DW-1", [], created="2026-12-20T10:00:00Z", key=f"pr:{url}",
          options=[Option("merge-on-github", "Merge on GitHub", recommended=True), Option("later", "Later")])
    read = _reader({(OTHER, 114): "merged"})
    merge_cards.sweep(s, read)
    assert read.calls == [[(OTHER, 114)]]
    assert s.get("DW-1").state == "done" and s.get("DW-1").answer is None
    s.close()


def test_an_answer_that_lands_during_the_read_wins(store_root):
    s = Store(store_root)
    a = _gh_item(s, REPO, 2, "a" * 40)
    _card(s, "DW-1", [a], created="2026-12-20T10:00:00Z")

    def read(prs):
        s.transition("DW-1", "done", by="owner", answer={"option_id": "merge-on-github"})   # the owner, meanwhile
        return {pr: "merged" for pr in prs}
    assert merge_cards.sweep(s, read) == []
    assert s.get("DW-1").answer == {"option_id": "merge-on-github"}
    assert not any("PRs are done" in ln for ln in _ledger(s, "DW-1"))
    s.close()


def test_the_brief_marks_a_card_closed_this_way_in_done(store_root):
    s = Store(store_root)
    a = _gh_item(s, REPO, 2, "a" * 40)
    _card(s, "DW-1", [a], created="2026-12-20T10:00:00Z", title="Merge Web #2?")
    merge_cards.sweep(s, _reader({(REPO, 2): "merged"}))
    brief = render_brief(s, LaneStore(s), "2026-12-29")
    line = next(ln for ln in brief.splitlines() if ln.startswith("- DW-1 "))
    assert line.endswith(f"· {merge_cards.BRIEF_CLOSED}"), line
    assert "NEEDS YOU" in brief and "- DW-1 " not in brief.split("## DONE")[0]
    s.close()


# -- the GitHub read and the brief's hook ----------------------------------------------------------------------------

class _Cfg:
    def __init__(self, adapters):
        self.adapters = adapters


class _Spec:
    def __init__(self, module, options):
        self.module, self.path, self.options = module, None, options


def test_check_before_brief_without_a_github_adapter_or_token_changes_nothing(store_root, tmp_path):
    s = Store(store_root)
    a = _gh_item(s, REPO, 2, "a" * 40)
    _card(s, "DW-1", [a], created="2026-12-20T10:00:00Z")
    assert merge_cards.check_before_brief(s, _Cfg([])) == []
    missing = _Spec("dragonos.adapters.github", {"repos": [REPO], "token_file": str(tmp_path / "none")})
    assert merge_cards.check_before_brief(s, _Cfg([missing])) == []
    assert s.get("DW-1").state == "needs-owner"
    s.close()


def test_pr_state_reads_merged_closed_open_and_unknown():
    class GH:
        def __init__(self, answers):
            self.answers, self.paths = answers, []

        def get(self, path):
            self.paths.append(path)
            value = self.answers[path]
            if isinstance(value, Exception):
                raise value
            return value
    gh = GH({"/repos/acme/Web/pulls/1": {"state": "closed", "merged": True, "merged_at": "2026-12-23T05:01:10Z"},
             "/repos/acme/Web/pulls/2": {"state": "closed", "merged": False, "merged_at": None},
             "/repos/acme/Web/pulls/3": {"state": "open", "merged": False},
             "/repos/acme/Web/pulls/4": {"state": "weird"},
             "/repos/acme/Web/pulls/5": OSError("reset"),
             "/repos/acme/Web/pulls/6": ["not", "a", "pr"]})
    got = [merge_cards.pr_state(gh, REPO, n) for n in range(1, 7)]
    assert got == ["merged", "closed", "open", None, None, None]


def test_check_before_brief_reads_github_with_the_adapter_token(store_root, tmp_path, monkeypatch):
    s = Store(store_root)
    a = _gh_item(s, REPO, 2, "a" * 40)
    _card(s, "DW-1", [a], created="2026-12-20T10:00:00Z")
    token = tmp_path / "pr-token"
    token.write_text("t0ken\n")
    seen = {}

    def fake_parallel(api, tok, calls, *, budget):
        seen.update(api=api, token=tok, keys=sorted(calls), budget=budget)
        return {k: "merged" for k in calls}
    monkeypatch.setattr(merge_cards, "read_parallel", fake_parallel)
    spec = _Spec("dragonos.adapters.github", {"repos": [REPO], "token_file": str(token)})
    out = merge_cards.check_before_brief(s, _Cfg([spec]))
    assert seen == {"api": "https://api.github.com", "token": "t0ken", "keys": [(REPO, 2)],
                    "budget": merge_cards.READ_BUDGET_S}
    assert out and s.get("DW-1").state == "done"
    s.close()


def test_check_before_brief_never_raises(store_root, monkeypatch, tmp_path):
    s = Store(store_root)
    token = tmp_path / "pr-token"
    token.write_text("t0ken\n")
    monkeypatch.setattr(merge_cards, "sweep", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    spec = _Spec("dragonos.adapters.github", {"repos": [REPO], "token_file": str(token)})
    assert merge_cards.check_before_brief(s, _Cfg([spec])) == []
    s.close()


def test_write_brief_callers_run_the_rule_first():
    """The CLI, the orchestrator's render_brief tool and the fallback brief each call check_before_brief."""
    import inspect

    from dragonos import cli
    from dragonos.lanes import orchestrator
    from dragonos.orchestrator import tools
    for fn in (cli.cmd_brief, tools.plain_handlers, orchestrator.OrchestratorMixin._orch_fallback_brief):
        src = inspect.getsource(fn)
        assert "check_before_brief(" in src and src.index("check_before_brief(") < src.index("write_brief("), fn


def test_brief_texts_match_the_rule_module():
    from dragonos import brief
    assert (brief.MERGE_DONE, brief.MERGE_MOVED) == (merge_cards.BRIEF_CLOSED, merge_cards.BRIEF_MOVED)
