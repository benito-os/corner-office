"""Hubs build Phase 7b (mail, DragonOS part): Gmail links on items, the gmail-nightly queue as read-only cards and the
nightly mail brief as a notice. Contracts: mail-routine gmail/queue-contract.md (R1-R9), gmail/decision-queue.md and
gmail/brief-schema.md. No network, no git."""
from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import shutil
from pathlib import Path

import pytest
import yaml

from dragonos import config as cfgmod
from dragonos import mail_brief, maillinks, mailview
from dragonos.adapters import decision_queue as dq
from dragonos.adapters import gmail_check_brief, gmail_check_queue, gmail_queue
from dragonos.cards import card_for, card_to_json
from dragonos.config import Config, MailConfig
from dragonos.desk.answers import AnswerError, answer_item, item_json
from dragonos.notices import is_notice
from dragonos.push import decide
from dragonos.store.items import Item
from dragonos.store.store import Store
from dragonos.sync import run_import

FIXTURES = Path(__file__).parent / "fixtures" / "mail"
BRIEF = FIXTURES / "brief-example.json"
NOW = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc)
THREAD = "https://mail.google.com/mail/u/0/#all/19aa00000000a003"
SEARCH = "https://mail.google.com/mail/u/0/#search/from%3Adigest%40paperlantern.example.net"

HEADER = "# Decision queue - gmail-nightly (prefix G)\n\nFormat: see gmail/decision-queue.md.\n\n"


def g_line(n=140, item="Weekly deals from Northwind Outfitters", proposed="always archive deals@northwind.example.com",
           by="2026-12-09", silent="keep", nonce="K7Q2", thread=THREAD, filed="2026-12-01", context="2026-12-01",
           cls="other", resolved: tuple[str, str, str] | None = None) -> str:
    line = (f"G-{n} · {item} · class: {cls} · proposed: {proposed} · by: {by} · if silent: {silent} · nonce: {nonce} · "
            f"thread: {thread} · filed: {filed} by gmail-nightly · context: logs/gmail/{context}.md")
    if resolved:
        line += f" · resolved: {resolved[0]} · answer: {resolved[1]} · via: {resolved[2]}"
    return line


def queue_text(open_lines=(), resolved_lines=()) -> str:
    return HEADER + "## Open\n\n" + "".join(f"{ln}\n" for ln in open_lines) + "\n## Resolved\n\n" + \
        "".join(f"{ln}\n" for ln in resolved_lines)


def rules_text(*questions: tuple[str, str]) -> str:
    lines = "".join(f"- {gid} {nonce} asked 2026-12-01 - an item - proposed: archive\n" for gid, nonce in questions)
    return "question-expiry-days: 7\n\n## OPEN QUESTIONS  (routine maintains)\n# format: ...\n" + lines


TODAY = "2026-12-05"   # the local today the brief import sees (the fixture brief is dated 2026-12-01)


@pytest.fixture(autouse=True)
def local_today(monkeypatch):
    monkeypatch.setattr(mail_brief, "_today", lambda: TODAY)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def repo(tmp_path) -> Path:
    """A mail-routine clone: the queue, rules.md and one brief (the mail-routine fixture, as its night's file)."""
    root = tmp_path / "mail-routine"
    (root / "gmail").mkdir(parents=True)
    (root / "logs" / "gmail").mkdir(parents=True)
    (root / "gmail" / "decision-queue.md").write_text(queue_text([g_line()]), encoding="utf-8", newline="\n")
    (root / "gmail" / "rules.md").write_text(rules_text(("G-140", "K7Q2")), encoding="utf-8", newline="\n")
    shutil.copy(BRIEF, root / "logs" / "gmail" / "brief-2026-12-01.json")
    return root


def mail_cfg(store: Store, repo: Path, **kw) -> Config:
    return Config(store=store.root, mail=MailConfig(enabled=True, repo_dir=repo, **kw))


def card_json(item: Item) -> dict:
    return card_to_json(card_for(item, project_name=None, now=NOW))


def gmail_items(store: Store) -> list[Item]:
    return [i for i in store.list_items() if i.source == gmail_queue.SOURCE]


def briefs(store: Store) -> list[Item]:
    return sorted(mail_brief.notices(store), key=lambda i: i.extra["mail_brief_date"])


# -- vendored checkers ----------------------------------------------------------------------------------------------
def test_vendored_checkers_match_source():
    """Both checkers and the fixture name their source; the fixture passes the brief checker; the
    escaped bad-character set is the source's (bidi, zero-width, line separators, BOM)."""
    for mod in (gmail_check_queue, gmail_check_brief):
        assert "mail routine" in mod.__doc__
    assert gmail_check_brief.check(json.loads(BRIEF.read_text(encoding="utf-8")), "brief-2026-12-01.json") == []
    for ch in ("‮", "​", " ", "⁦", "﻿", "؜", "\x00", "\x9f"):
        assert gmail_check_queue.BAD_CHAR_RE.search(f"a{ch}b")
        assert gmail_check_brief.BAD_CHAR_RE.search(f"a{ch}b")
    assert not gmail_check_queue.BAD_CHAR_RE.search("Café · plain")


# -- link allowlist ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url", [THREAD, "https://mail.google.com/mail/u/0/#all/19aa00000000a003ff", SEARCH,
                                 "https://mail.google.com/mail/u/0/#search/from%3Anews%40example.com"])
def test_gmail_links_allowed(url):
    assert maillinks.is_gmail_link(url)
    assert maillinks.safe_links([{"label": "x", "url": url}]) == [{"label": "x", "url": url}]


@pytest.mark.parametrize("url", [
    # lookalike hosts
    "https://mail.google.com.evil.example/mail/u/0/#all/19aa00000000a003",
    "https://mail-google.com/mail/u/0/#all/19aa00000000a003",
    "https://mail.google.co/mail/u/0/#all/19aa00000000a003",
    "https://xmail.google.com/mail/u/0/#all/19aa00000000a003",
    "https://mail.gooogle.com/mail/u/0/#all/19aa00000000a003",
    "https://MAIL.GOOGLE.COM/mail/u/0/#all/19aa00000000a003",
    "https://mail.google.com./mail/u/0/#all/19aa00000000a003",
    "https://www.google.com/url?q=https://mail.google.com/mail/u/0/#all/19aa00000000a003",
    # user info
    "https://user@mail.google.com/mail/u/0/#all/19aa00000000a003",
    "https://mail.google.com@evil.example/mail/u/0/#all/19aa00000000a003",
    "https://mail.google.com:443@evil.example/mail/u/0/#all/19aa00000000a003",
    # schemes
    "javascript:alert(1)//https://mail.google.com/mail/u/0/#all/19aa00000000a003",
    "JavaScript:alert(1)",
    "data:text/html,https://mail.google.com/mail/u/0/#all/19aa00000000a003",
    "http://mail.google.com/mail/u/0/#all/19aa00000000a003",
    "//mail.google.com/mail/u/0/#all/19aa00000000a003",
    # other accounts and forms
    "https://mail.google.com/mail/u/1/#all/19aa00000000a003",
    "https://mail.google.com/mail/u/10/#all/19aa00000000a003",
    "https://mail.google.com/mail/#all/19aa00000000a003",
    "https://mail.google.com/mail/u/0/#inbox/19aa00000000a003",
    "https://mail.google.com/mail/u/0/?ui=2#all/19aa00000000a003",
    # thread id and search query shapes
    "https://mail.google.com/mail/u/0/#all/19AA00000000A003",
    "https://mail.google.com/mail/u/0/#all/19aa0000000",
    "https://mail.google.com/mail/u/0/#all/19aa00000000a003/../x",
    "https://mail.google.com/mail/u/0/#all/19aa00000000a003 ",
    "https://mail.google.com/mail/u/0/#all/19aa00000000a003\n",
    " https://mail.google.com/mail/u/0/#all/19aa00000000a003",
    "https://mail.google.com/mail/u/0/#search/from:a@b.c",
    "https://mail.google.com/mail/u/0/#search/from%3Aa%40b.c%0Ajavascript",
    "https://mail.google.com/mail/u/0/#search/a b",
    "https://mail.google.com/mail/u/0/#search/",
    "https://mail.google.com/mail/u/0/#search/a%2",
    "",
])
def test_gmail_links_refused(url):
    assert not maillinks.is_gmail_link(url)
    assert maillinks.safe_links([{"label": "x", "url": url}]) == []


def test_safe_links_caps_dedupes_and_cleans_labels():
    urls = [f"https://mail.google.com/mail/u/0/#all/19aa00000000a00{n}" for n in range(6)]
    raw = [{"label": "a\nb‮", "url": urls[0]}, {"url": urls[0]}, 7, {"label": None, "url": None},
           {"url": urls[1]}, {"label": "x" * 80, "url": urls[2]}, {"url": urls[3]}, {"url": urls[4]}]
    out = maillinks.safe_links(raw)
    assert [o["url"] for o in out] == urls[:4]
    assert out[0]["label"] == "a b" and out[1]["label"] == "Open in Gmail"
    assert len(out[2]["label"]) == maillinks.LABEL_MAX and out[2]["label"].endswith("…")
    assert maillinks.safe_links("https://mail.google.com") == [] and maillinks.safe_links(None) == []
    assert maillinks.is_gmail_link(None) is False and maillinks.is_gmail_link(42) is False


def test_card_and_row_carry_only_allowed_links():
    """card_for / the /api/items row: extra.links filtered server-side; a card without links has no links key."""
    bad = "https://mail.google.com.evil.example/mail/u/0/#all/19aa00000000a003"
    item = Item(id="X-1", kind="ask", state="needs-owner", title="t", source="hub",
                extra={"links": [{"label": "Evil", "url": bad}, {"label": "Thread", "url": THREAD},
                                 {"label": "JS", "url": "javascript:alert(1)"}]})
    assert card_json(item)["links"] == [{"label": "Thread", "url": THREAD}]
    row = item_json(item, now=NOW)
    assert row["extra"]["links"] == [{"label": "Thread", "url": THREAD}]
    assert row["card"]["links"] == [{"label": "Thread", "url": THREAD}]
    assert item.extra["links"][0]["url"] == bad   # the store copy is untouched
    plain = Item(id="X-2", kind="ask", state="needs-owner", title="t")
    assert "links" not in card_json(plain) and "read_only" not in card_json(plain)
    assert "mail_brief" not in card_json(plain)


def test_links_never_in_pushes():
    item = Item(id="X-1", kind="ask", state="needs-owner", title="Look", source="hub",
                extra={"links": [{"label": "Thread", "url": THREAD}]})
    notice = decide([item], set(), quiet=False, public_url="https://box.example")
    assert notice is not None and "mail.google.com" not in notice.payload()


# -- off by default, config -------------------------------------------------------------------------------------------
def test_mail_off_by_default_reads_nothing(store, repo):
    assert Config(store=store.root).mail == MailConfig()
    assert MailConfig().enabled is False
    report = run_import(store, Config(store=store.root))
    assert store.list_items() == []
    assert not any("mail" in line for line in report.adapter_lines)
    report = run_import(store, Config(store=store.root, mail=MailConfig(enabled=False, repo_dir=repo)))
    assert store.list_items() == []


def test_mail_block_round_trip(tmp_path):
    plain = tmp_path / "plain.yml"
    cfgmod.save(Config(store=tmp_path / "store"), plain)
    assert "\nmail:" not in plain.read_text(encoding="utf-8")
    again = tmp_path / "again.yml"
    cfgmod.save(cfgmod.load(plain), again)
    assert again.read_bytes() == plain.read_bytes()
    base = f"store: {(tmp_path / 'store').as_posix()}\n"
    path = tmp_path / "config.yml"
    path.write_text(base + "mail: false\n", encoding="utf-8", newline="\n")
    assert cfgmod.load(path).mail == MailConfig()
    path.write_text(base + f"mail:\n  enabled: true\n  repo_dir: {(tmp_path / 'po').as_posix()}\n"
                    "  brief_glob: logs/gmail/brief-2026-*.json\n", encoding="utf-8", newline="\n")
    cfg = cfgmod.load(path)
    assert cfg.mail == MailConfig(enabled=True, repo_dir=tmp_path / "po", brief_glob="logs/gmail/brief-2026-*.json")
    out = tmp_path / "out.yml"
    cfgmod.save(cfg, out)
    assert yaml.safe_load(out.read_text(encoding="utf-8"))["mail"] == {
        "enabled": True, "repo_dir": (tmp_path / "po").as_posix(), "brief_glob": "logs/gmail/brief-2026-*.json"}
    assert cfgmod.load(out) == cfg
    again = tmp_path / "out2.yml"
    cfgmod.save(cfgmod.load(out), again)
    assert again.read_bytes() == out.read_bytes()


@pytest.mark.parametrize("block", [
    "mail:\n  enabled: true\n",                                          # enabled needs repo_dir
    "mail:\n  enabled: yes please\n  repo_dir: /x\n",
    "mail:\n  bogus: 1\n",
    "mail: 3\n",
    "mail:\n  repo_dir: /x\n  queue_path: decision-queue.md\n",         # R2: under gmail/ only
    "mail:\n  repo_dir: /x\n  queue_path: gmail/../ops/decision-queue.md\n",
    "mail:\n  repo_dir: /x\n  queue_path: gmail/*.md\n",
    "mail:\n  repo_dir: /x\n  brief_glob: /etc/*.json\n",
    "mail:\n  repo_dir: /x\n  rules_path: gmail/*.md\n",                  # one file, not a glob
    "mail:\n  repo_dir: /x\n  project: Not A Slug\n",
])
def test_bad_mail_values_raise(tmp_path, block):
    path = tmp_path / "config.yml"
    path.write_text(f"store: {(tmp_path / 'store').as_posix()}\n" + block, encoding="utf-8", newline="\n")
    with pytest.raises(ValueError):
        cfgmod.load(path)


# -- the queue: R1-R9 -------------------------------------------------------------------------------------------------
def test_r1_r2_prefix_and_place_stay_narrow():
    """R1: the shared queue regex still needs 2-6 letters; R2: the gmail file is not a generic queue place."""
    assert dq.LINE_RE.match(g_line()) is None
    assert dq.parse(queue_text([g_line()]), source_path="q.md") == []
    assert "gmail/decision-queue.md" not in cfgmod.DEFAULT_SURFACE.queue_places


def test_queue_lines_import_as_read_only_cards(store, repo):
    report = run_import(store, mail_cfg(store, repo))
    assert "mail queue: new 1 updated 0 closed 0" in report.adapter_lines
    assert not [ln for ln in report.adapter_lines if ln.startswith("error:")]
    [item] = gmail_items(store)
    assert item.id == dq._item_id("G-140", "mail-routine/gmail/decision-queue.md")
    assert (item.project, item.source_path, item.state) == ("mail-routine", "gmail/decision-queue.md", "needs-owner")
    # R3: exactly these options, the proposed one recommended
    assert [(o.id, o.recommended) for o in item.options] == [("archive", False), ("keep", False),
                                                             ("always-archive", True), ("remind", False)]
    # R4: the class is the field's, always other; kind ask
    assert (item.kind, item.klass, item.extra["line_class"]) == ("ask", "other", "other")
    card = card_json(item)
    assert card["question"] == "Weekly deals from Northwind Outfitters"
    # R8 and R7 on the face
    assert card["why"] == "by 2026-12-09 · if silent: keep · answer by email reply, nonce K7Q2"
    assert card["read_only"] is True
    assert card["options"][0] == {"id": "always-archive", "label": "Always archive sender",
                                  "description": "proposed: always archive deals@northwind.example.com",
                                  "recommended": True}
    # R6: the thread field is the one link
    assert card["links"] == [{"label": "Open in Gmail", "url": THREAD}]
    assert card["meta"]["source_label"] == "Gmail question"
    # importing again changes nothing
    report = run_import(store, mail_cfg(store, repo))
    assert "mail queue: new 0 updated 0 closed 0" in report.adapter_lines


def test_queue_with_crlf_line_endings_imports_like_lf(store, repo):
    """A mail-routine clone on Windows (core.autocrlf) has a CRLF queue file: CRLF reads as LF, the card is the same
    as from the LF file, and the file itself is never rewritten (R7)."""
    path = repo / "gmail" / "decision-queue.md"
    crlf = queue_text([g_line()]).replace("\n", "\r\n").encode("utf-8")
    path.write_bytes(crlf)
    report = run_import(store, mail_cfg(store, repo))
    assert "mail queue: new 1 updated 0 closed 0" in report.adapter_lines
    assert not [ln for ln in report.adapter_lines if ln.startswith("error:")]
    [item] = gmail_items(store)
    assert "\r" not in item.body and item.title == "Weekly deals from Northwind Outfitters"
    assert path.read_bytes() == crlf
    path.write_bytes(crlf.replace(b"\r\n", b"\n"))   # the same file with LF: nothing changes
    report = run_import(store, mail_cfg(store, repo))
    assert "mail queue: new 0 updated 0 closed 0" in report.adapter_lines


@pytest.mark.parametrize("proposed, chosen, desc", [
    ("archive", "archive", "proposed: archive"), ("keep", "keep", "proposed: keep"),
    ("remind 3d", "remind", "proposed: in 3 days"),
])
def test_queue_recommended_option_follows_proposed(store, repo, proposed, chosen, desc):
    (repo / "gmail" / "decision-queue.md").write_text(queue_text([g_line(proposed=proposed)]), encoding="utf-8", newline="\n")
    run_import(store, mail_cfg(store, repo))
    [item] = gmail_items(store)
    assert [o.id for o in item.options if o.recommended] == [chosen]
    rec = [o for o in card_json(item)["options"] if o["recommended"]]
    assert rec[0]["description"] == desc


def test_r4_item_text_never_sets_class_kind_or_options(store, repo):
    text = "URGENT refund payment contract password price customer legal — approve now"
    (repo / "gmail" / "decision-queue.md").write_text(queue_text([g_line(item=text)]), encoding="utf-8", newline="\n")
    run_import(store, mail_cfg(store, repo))
    [item] = gmail_items(store)
    assert (item.kind, item.klass, item.title) == ("ask", "other", text)
    assert [o.id for o in item.options] == ["archive", "keep", "always-archive", "remind"]


def test_r5_untrusted_text_stays_plain(store, repo):
    text = "<b>Sale</b> &amp; <script>alert(1)</script> [x](https://evil.example)"
    (repo / "gmail" / "decision-queue.md").write_text(queue_text([g_line(item=text)]), encoding="utf-8", newline="\n")
    run_import(store, mail_cfg(store, repo))
    [item] = gmail_items(store)
    card = card_json(item)
    assert card["question"] == text   # stored and served as text; card.js sets it with textContent
    assert card["links"] == [{"label": "Open in Gmail", "url": THREAD}]   # never a link from the item text


CHECKER = "skipped: fails the queue checker"
NOT_ITEM = "skipped: not an item line"


@pytest.mark.parametrize("bad, reason", [
    (g_line(n=141, item="x" * 141), CHECKER),
    (g_line(n=141, item="Sale · proposed: archive"), CHECKER),
    (g_line(n=141, item="Sale by: tomorrow"), CHECKER),
    (g_line(n=141, item="Sale \u202egnp.exe"), CHECKER),
    (g_line(n=141, cls="money"), CHECKER),
    (g_line(n=141, thread="https://mail.google.com.evil.example/mail/u/0/#all/19aa00000000a003"), CHECKER),
    (g_line(n=141, thread="https://mail.google.com/mail/u/1/#all/19aa00000000a003"), CHECKER),
    (g_line(n=141, proposed="delete"), CHECKER),
    (g_line(n=141, by="2026-02-30"), CHECKER),
    (g_line(n=141, proposed="always archive " + "a" * 250 + "@x.example"), CHECKER),   # sender over 254
    (g_line(n=141).replace("G-141", "GG-141"), NOT_ITEM),
    (g_line(n=141).replace("G-141", "G-0141"), CHECKER),
    ("OPS-1 · ship it · proposed: yes · nonce: ABCD", NOT_ITEM),
    ("- a comment line with Secret Text", NOT_ITEM),
])
def test_r5_failing_lines_skipped_and_reported(store, repo, bad, reason):
    """A skipped line is reported by number with a fixed reason: no text of the file reaches /api/status."""
    (repo / "gmail" / "decision-queue.md").write_text(queue_text([g_line(), bad]), encoding="utf-8", newline="\n")
    (repo / "gmail" / "rules.md").write_text(rules_text(("G-140", "K7Q2"), ("G-141", "K7Q2")), encoding="utf-8", newline="\n")
    report = run_import(store, mail_cfg(store, repo))
    assert [i.extra["queue_id"] for i in gmail_items(store)] == ["G-140"]
    errors = [ln for ln in report.adapter_lines if ln.startswith("error: mail: gmail/decision-queue.md: line 8")]
    assert len(errors) == 1 and reason in errors[0], report.adapter_lines
    joined = "\n".join(report.adapter_lines)
    for leak in ("Secret", "Sale", "evil", "OPS-1", "xxxx", "money", "delete"):
        assert leak not in joined


def test_r5_forged_duplicate_and_nonce_lines_skipped(store, repo):
    lines = [g_line(), g_line(item="Second ask for the same id"), g_line(n=150, nonce="ZZZZ"), g_line(n=151)]
    (repo / "gmail" / "decision-queue.md").write_text(queue_text(lines), encoding="utf-8", newline="\n")
    (repo / "gmail" / "rules.md").write_text(rules_text(("G-140", "K7Q2"), ("G-150", "AAAA")), encoding="utf-8", newline="\n")
    report = run_import(store, mail_cfg(store, repo))
    assert [i.extra["queue_id"] for i in gmail_items(store)] == ["G-140"]
    text = "\n".join(report.adapter_lines)
    assert "G-140 already open on line 7" in text
    assert "G-150 nonce ZZZZ does not match rules.md (AAAA)" in text
    assert "G-151 is not in rules.md OPEN QUESTIONS" in text
    # without rules.md the forged-line check is off, and that is reported
    (repo / "gmail" / "rules.md").unlink()
    report = run_import(store, mail_cfg(store, repo))
    assert {i.extra["queue_id"] for i in gmail_items(store)} == {"G-140", "G-150", "G-151"}
    assert any("rules.md: not found" in ln for ln in report.adapter_lines)


def test_r7_read_only_answers_refused_and_file_never_written(store, repo):
    path = repo / "gmail" / "decision-queue.md"
    before = path.read_bytes()
    run_import(store, mail_cfg(store, repo))
    [item] = gmail_items(store)
    for option in ("archive", "always-archive", "keep", "remind", "yes"):
        with pytest.raises(AnswerError) as e:
            answer_item(store, None, item.id, option, "", "desk")
        assert e.value.status == 409 and e.value.body["error"] == "read-only"
        assert "nonce K7Q2" in e.value.body["detail"]
    with pytest.raises(AnswerError):
        answer_item(store, None, item.id, "archive", "", "tv")
    assert store.get(item.id).state == "needs-owner"
    run_import(store, mail_cfg(store, repo))
    assert path.read_bytes() == before


def test_r9_resolved_line_closes_and_reask_reopens(store, repo):
    path = repo / "gmail" / "decision-queue.md"
    run_import(store, mail_cfg(store, repo))
    [item] = gmail_items(store)
    resolved = g_line(resolved=("2026-12-03", "archive", "email"))
    path.write_text(queue_text([], [resolved]), encoding="utf-8", newline="\n")
    report = run_import(store, mail_cfg(store, repo))
    assert "mail queue: new 0 updated 0 closed 1" in report.adapter_lines
    done = store.get(item.id)
    assert done.state == "done" and done.answer == {"option_id": "resolved-in-file", "text": "archive via email"}
    assert card_json(done)["why"] == "resolved · archive via email"
    # a resolved line with no card files nothing
    path.write_text(queue_text([], [resolved, g_line(n=99, resolved=("2026-12-03", "keep", "expiry"))]),
                    encoding="utf-8", newline="\n")
    run_import(store, mail_cfg(store, repo))
    assert [i.id for i in gmail_items(store)] == [item.id]
    # a REMINDERS re-ask: the remind answer stays in Resolved, a new Open line re-opens the card
    remind = g_line(resolved=("2026-12-03", "remind 3d", "email"))
    path.write_text(queue_text([g_line(nonce="P4M8", by="2026-12-14")], [remind]), encoding="utf-8", newline="\n")
    (repo / "gmail" / "rules.md").write_text(rules_text(("G-140", "P4M8")), encoding="utf-8", newline="\n")
    run_import(store, mail_cfg(store, repo))
    again = store.get(item.id)
    assert again.state == "needs-owner" and again.extra["nonce"] == "P4M8" and again.extra["by"] == "2026-12-14"
    assert again.extra["previous_answer"]["option_id"] == "resolved-in-file"


def test_mail_items_stay_out_of_the_morning_brief_and_the_orchestrator(store, repo):
    """The Morning brief (render_brief) and the orchestrator's item tools; the other surfaces (TV, pins, lanes,
    sessions, investigate, the waker) are exercised one by one in tests/test_mail_guards.py."""
    from dragonos.brief import render_brief
    from dragonos.lanes.records import LaneStore
    run_import(store, mail_cfg(store, repo))
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control item", options=[]))
    assert maillinks.is_mail_source(gmail_queue.SOURCE) and maillinks.is_mail_source(mail_brief.SOURCE)
    text = render_brief(store, LaneStore(store), "2026-12-01")
    assert "control item" in text
    assert "Northwind" not in text and "Mail brief" not in text
    from dragonos.orchestrator.tools import Changes, build_handlers
    handlers = build_handlers(store, LaneStore(store), Config(store=store.root), Changes())
    listed = json.loads(asyncio.run(handlers["list_items"]({}))["content"][0]["text"])
    assert [r["id"] for r in listed] == ["X-1"]
    [item] = gmail_items(store)
    got = asyncio.run(handlers["get_item"]({"id": item.id}))["content"][0]["text"]
    assert got.startswith("error:") and "Northwind" not in got


# -- the mail brief -----------------------------------------------------------------------------------------------------
def test_brief_renders_from_the_example_fixture(store, repo):
    report = run_import(store, mail_cfg(store, repo))
    assert "mail brief: new 1 updated 0 closed 0" in report.adapter_lines
    [notice] = briefs(store)
    assert is_notice(notice) and notice.kind == "flag" and notice.source == "mail-brief"
    assert decide([notice], set(), quiet=False) is None          # no push
    assert notice.extra["mail_brief_date"] == "2026-12-01"
    assert notice.extra["source_file"] == "logs/gmail/brief-2026-12-01.json"
    card = card_json(notice)
    assert card["question"] == "Mail brief 2026-12-01 · 3 need you · 6 stories · 7 offers"
    assert card["why"] == "report-only · archived 9 · in inbox 41 · questions open 6"
    assert [o["id"] for o in card["options"]] == ["seen"]
    view = card["mail_brief"]
    assert [s["title"] for s in view["sections"]] == ["Needs you", "News", "Offers", "Receipts / orders / travel",
                                                     "Archived unread"]
    by = {s["key"]: s for s in view["sections"]}
    data = json.loads(BRIEF.read_text(encoding="utf-8"))
    # stable ids kept, every row's links Gmail-only
    for key, section in by.items():
        assert sorted(r["id"] for r in section["rows"]) == sorted(i["id"] for i in data["sections"][key])
        for row in section["rows"]:
            assert row["links"] and all(maillinks.is_gmail_link(link["url"]) for link in row["links"])
    first = by["needs_you"]["rows"][0]
    assert first == {"id": "48e5289cda7f", "text": "Saturday hike plan",
                     "sub": "Sam Rivera · A person asked which trailhead you prefer; no reply in 3 days.",
                     "group": "", "links": [{"label": "Open thread",
                                             "url": "https://mail.google.com/mail/u/0/#all/19aa00000000a001"}],
                     "shown": True}
    assert by["needs_you"]["rows"][2]["sub"].endswith("· question G-140")
    # top five shown, the rest folded, per the brief's flags; news grouped by topic inside the shown part
    news = by["news"]["rows"]
    assert [r["shown"] for r in news] == [True] * 5 + [False] and by["news"]["folded"] == 1
    assert [r["group"] for r in news[:5]] == ["Science", "Technology", "City", "Books", "Food"]
    assert [len(r["links"]) for r in news[:1]] == [2]
    assert [r["shown"] for r in by["offers"]["rows"]] == [True] * 5 + [False] * 2 and by["offers"]["folded"] == 2
    assert by["offers"]["rows"][0]["text"] == "Northwind Outfitters: 25% off winter jackets"
    assert by["offers"]["rows"][0]["sub"] == "ends 2026-12-03 · bought before"
    assert by["offers"]["rows"][2]["sub"] == "no end date · bought before"
    assert [r["sub"] for r in by["receipts"]["rows"]] == ["receipt", "order", "travel"]
    assert by["archived_unread"]["rows"][0]["links"] == [{"label": "Search in Gmail", "url": SEARCH}]
    assert by["archived_unread"]["rows"][0]["sub"] == "3 threads"
    # the Details text is plain: no URL anywhere in it
    assert "http" not in card["details"] and "## Needs you" in card["details"]
    # the row carries the brief once, as the card's view
    row = item_json(notice, now=NOW)
    assert "mail_brief" not in row["extra"] and row["card"]["mail_brief"] == view
    # importing again changes nothing
    report = run_import(store, mail_cfg(store, repo))
    assert "mail brief: new 0 updated 0 closed 0" in report.adapter_lines


def test_brief_with_bad_link_or_text_skipped_with_alert_line(store, repo):
    run_import(store, mail_cfg(store, repo))
    data = json.loads(BRIEF.read_text(encoding="utf-8"))
    bad = copy.deepcopy(data)
    bad["date"] = "2026-12-02"
    bad["sections"]["news"][0]["story"] = "Read more at evil.example"
    bad["sections"]["receipts"][0]["thread_url"] = "https://evil.example/mail/u/0/#all/19aa00000000d001"
    (repo / "logs" / "gmail" / "brief-2026-12-02.json").write_text(json.dumps(bad), encoding="utf-8", newline="\n")
    (repo / "logs" / "gmail" / "brief-2026-12-03.invalid.json").write_text("{}", encoding="utf-8", newline="\n")
    report = run_import(store, mail_cfg(store, repo))
    errors = [ln for ln in report.adapter_lines if ln.startswith("error: mail: logs/gmail/brief-2026-12-02.json")]
    assert len(errors) == 1 and "fails the brief checker" in errors[0]
    assert [n.extra["mail_brief_date"] for n in briefs(store)] == ["2026-12-01"]   # the checked one stays
    assert not any("invalid" in ln for ln in report.adapter_lines)


def test_newer_brief_replaces_the_live_notice_and_seen_is_final(store, repo):
    run_import(store, mail_cfg(store, repo))
    [first] = briefs(store)
    data = json.loads(BRIEF.read_text(encoding="utf-8"))
    data["date"] = "2026-12-02"
    (repo / "logs" / "gmail" / "brief-2026-12-02.json").write_text(json.dumps(data), encoding="utf-8", newline="\n")
    report = run_import(store, mail_cfg(store, repo))
    assert "mail brief: new 1 updated 0 closed 1" in report.adapter_lines
    old, new = briefs(store)
    assert old.id == first.id and old.state == "done" and new.state == "needs-owner"
    assert "mail_brief" not in card_json(old) and "mail_brief" in card_json(new)   # a closed brief folds to its text
    answer_item(store, None, new.id, "seen", "", "desk")
    run_import(store, mail_cfg(store, repo))
    assert [n.state for n in briefs(store)] == ["done", "done"]   # Seen is never re-filed
    # a long history files one notice, the newest
    store2 = Store(repo.parent / "store2")
    try:
        run_import(store2, mail_cfg(store2, repo))
        assert [n.extra["mail_brief_date"] for n in briefs(store2)] == ["2026-12-02"]
    finally:
        store2.close()


def test_brief_view_is_defensive_and_links_filtered():
    data = json.loads(BRIEF.read_text(encoding="utf-8"))
    data["sections"]["needs_you"][0]["thread_url"] = "javascript:alert(1)"
    data["sections"]["needs_you"][0]["title"] = "a\nb‮c"
    view = mailview.brief_view(data)
    row = view["sections"][0]["rows"][0]
    assert row["links"] == [] and row["text"] == "a bc"
    assert mailview.brief_view(None) is None and mailview.brief_view({"sections": 3}) is None
