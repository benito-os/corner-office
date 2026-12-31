"""Hubs build Phase 7b: the mail brief notice and a gmail-nightly card through card.js (node, tree-shaped fake DOM;
skips without node). The card JSON is the server's (``item_json``) for the mail-routine fixture brief."""
from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from dragonos import mail_brief
from dragonos.config import Config, MailConfig
from dragonos.desk.answers import item_json
from dragonos.store.store import Store
from dragonos.sync import run_import

HERE = Path(__file__).parent
WEB = HERE.parents[1] / "dragonos" / "desk" / "web"
FIXTURE = HERE.parent / "fixtures" / "mail" / "brief-example.json"
NODE = shutil.which("node")
THREAD = "https://mail.google.com/mail/u/0/#all/19aa00000000a003"
QUEUE = ("# Decision queue - gmail-nightly (prefix G)\n\n## Open\n\n"
         "G-140 · Weekly deals from Northwind Outfitters · class: other · proposed: archive · by: 2026-12-09 · "
         f"if silent: keep · nonce: K7Q2 · thread: {THREAD} · filed: 2026-12-01 by gmail-nightly · "
         "context: logs/gmail/2026-12-01.md\n\n## Resolved\n")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


@pytest.fixture(scope="module")
def facts(tmp_path_factory) -> dict:
    tmp = tmp_path_factory.mktemp("mail")
    repo = tmp / "mail-routine"
    (repo / "gmail").mkdir(parents=True)
    (repo / "logs" / "gmail").mkdir(parents=True)
    (repo / "gmail" / "decision-queue.md").write_text(QUEUE, encoding="utf-8")
    rules = "mode: report-only\n\n## OPEN QUESTIONS\n- G-140 K7Q2 asked 2026-12-01 - x - proposed: archive\n"
    (repo / "gmail" / "rules.md").write_text(rules, encoding="utf-8")
    shutil.copy(FIXTURE, repo / "logs" / "gmail" / "brief-2026-12-01.json")
    store = Store(tmp / "store")
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(mail_brief, "_today", lambda: "2026-12-05")   # the fixture brief is dated 2026-12-01
            run_import(store, Config(store=store.root, mail=MailConfig(enabled=True, repo_dir=repo)))
        now = dt.datetime(2026, 12, 1, 9, tzinfo=dt.timezone.utc)
        rows = {("brief" if i.source == "mail-brief" else "gmail"): item_json(i, now=now) for i in store.list_items()}
    finally:
        store.close()
    data = tmp / "rows.json"
    data.write_text(json.dumps(rows), encoding="utf-8")
    out = subprocess.run([NODE, str(HERE / "js" / "mail_card.mjs"), str(WEB / "card.js"), str(data)],
                         capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_brief_renders_sections_fold_and_links(facts):
    b = facts["brief"]
    assert b["title"] == "Mail brief 2026-12-01 · 3 need you · 6 stories · 7 offers"
    assert b["faceHidden"] is False and b["linksHidden"] is True
    by = {s["key"]: s for s in b["sections"]}
    assert [s["title"] for s in b["sections"]] == ["Needs you", "News", "Offers", "Receipts / orders / travel",
                                                  "Archived unread"]
    assert by["needs_you"]["shown"] == 3 and by["needs_you"]["folded"] == []
    assert by["news"]["shown"] == 5 and by["news"]["folded"] == [{"open": False, "summary": "1 more", "rows": 1}]
    assert by["news"]["groups"][:5] == ["Science", "Technology", "City", "Books", "Food"]
    assert by["offers"]["shown"] == 5 and by["offers"]["folded"] == [{"open": False, "summary": "2 more", "rows": 2}]
    assert by["receipts"]["shown"] == 3 and by["archived_unread"]["shown"] == 2
    assert by["needs_you"]["ids"] == ["48e5289cda7f", "961f16dbc7fe", "4c1f86dd1e5c"]
    assert b["firstRow"].startswith("Saturday hike planSam Rivera")
    hrefs = [a["href"] for a in b["anchors"]]
    assert len(hrefs) == 3 + 7 + 7 + 3 + 2   # news[0] has two sources
    assert all(a["target"] == "_blank" and a["rel"] == "noopener noreferrer" for a in b["anchors"])
    assert all(h.startswith("https://mail.google.com/mail/u/0/#") for h in hrefs)
    assert "https://mail.google.com/mail/u/0/#search/from%3Adigest%40paperlantern.example.net" in hrefs


def test_gmail_card_has_its_thread_link(facts):
    g = facts["gmail"]
    assert g["links"] == [{"href": THREAD, "text": "Open in Gmail", "target": "_blank", "rel": "noopener noreferrer",
                           "cls": "mail-link"}]
    assert g["linksHidden"] is False and g["faceHidden"] is True
    assert g["why"] == "by 2026-12-09 · if silent: keep · answer by email reply, nonce K7Q2"


def test_client_allowlist_renders_nothing_else(facts):
    c = facts["client"]
    assert c == {"links": 0, "face": 0, "linksHidden": True, "refused": 0, "capped": 4}
    assert facts["rowLinks"] == 0
    assert facts["plain"] == {"linksHidden": True, "links": 0, "faceHidden": True}


def test_tv_never_renders_links():
    tv = (WEB / "tv.js").read_text(encoding="utf-8")
    assert "mail.google.com" not in tv and ".links" not in tv and "mail_brief" not in tv


@pytest.mark.parametrize("mode", ["desk", "phone"])
def test_desk_panel_read_only_card(mode):
    """desk.js renderPanel: a read_only card shows its options disabled, says how to answer, shows no confirm hint
    and posts nothing on a tap; the next ordinary card is answerable."""
    out = subprocess.run([NODE, str(HERE / "js" / "desk_readonly.mjs"), str(WEB / "desk.js"), mode],
                         capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout.strip().splitlines()[-1])
    g = r["gmail"]
    assert g["options"] == 4 and g["disabled"] == [True] * 4
    assert g["fieldsetDisabled"] is True and g["fieldsetHidden"] is False
    assert g["result"].startswith("Read-only here: answer by replying to the decision email")
    assert g["hintHidden"] is True and g["posts"] == []
    assert g["links"] == [THREAD]
    o = r["ordinary"]
    assert o["disabled"] == [False, False] and o["fieldsetDisabled"] is False and o["result"] == ""
