"""Answers on a release card (Hubs Phase 6, design sections 1 and 3), through ``answer_item`` with a real store and a
temporary confirmation folder."""
from __future__ import annotations

import dataclasses
import json
import os

import pytest

from dragonos import cards
from dragonos.desk.answers import AnswerError, answer_item
from dragonos.release import build as rbuild
from dragonos.release import confirm
from dragonos.store.items import Item, Option
from dragonos.store.store import Store
from tests.release import helpers as h

NOW = 1795089600.0   # 2026-11-17T12:00:00Z
# Writing a confirmation needs the box-only confirmation folder, whose owner and mode checks refuse any Windows folder.
POSIX = pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX owners and modes (box-only folder)")


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "store")
    rel = h.releases(tmp_path)
    (tmp_path / "releases" / "dragonos").mkdir(parents=True)
    draft = rbuild.build(h.facts(), h.app(), enabled=True, now=h.NOW, owner="acme-labs")
    store.save(rbuild.to_item(draft))
    yield store, rel, draft.id, tmp_path
    store.close()


def _digest(store, iid, option):
    item = store.get(iid)
    return cards.payload_digest(cards.confirm_text(item, option, now=cards._parse_stamp(h.NOW)))


def _answer(store, rel, iid, option, *, text="", via="desk", confirm_digest="auto"):
    digest = _digest(store, iid, option) if confirm_digest == "auto" else confirm_digest
    return answer_item(store, None, iid, option, text, via, now=NOW, confirm=digest, releases=rel)


def _files(tmp):
    return sorted(p.name for p in (tmp / "releases" / "dragonos").iterdir())


def test_tv_is_refused_card_only(env):
    store, rel, iid, tmp = env
    with pytest.raises(AnswerError) as e:
        _answer(store, rel, iid, "publish", via="tv")
    assert (e.value.status, e.value.body["error"]) == (409, "card-only")
    assert "release" not in cards.VOICE_OK and not cards.voice_class_ok("release")


def test_no_digest_is_409_confirm_and_writes_nothing(env):
    store, rel, iid, tmp = env
    with pytest.raises(AnswerError) as e:
        _answer(store, rel, iid, "publish", confirm_digest=None)
    assert e.value.status == 409 and e.value.body["error"] == "confirm"
    assert e.value.body["payload"].startswith("Publish: publish acme-labs/dragonos v0.18.0")
    assert store.get(iid).state == "needs-owner" and _files(tmp) == []


@POSIX
def test_right_digest_moves_to_in_progress_and_writes_the_file(env):
    store, rel, iid, tmp = env
    digest = _digest(store, iid, "publish")
    reply = _answer(store, rel, iid, "publish")
    item = store.get(iid)
    assert item.state == "in-progress" and reply["release"]["confirmed"] is True
    path = tmp / "releases" / "dragonos" / "v0.18.0.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert confirm.form_problem(data) is None
    assert data["payload_digest"] == digest and data["card_id"] == iid and data["hub"] == "owner"
    assert item.extra["release"]["confirm"] == {"digest": digest, "at": data["confirmed_at"],
                                                "expires": data["expires_at"], "via": "desk", "file": str(path)}
    notes = "\n".join(store.ledger_for(iid, 20))
    assert "desk: publish · confirm: " in notes and "release: confirmation written" in notes


def test_an_edited_block_is_409(env):
    store, rel, iid, tmp = env
    item = store.get(iid)
    item.extra["release"]["prs"][0]["title"] = "something else"
    store.save(item)
    with pytest.raises(AnswerError) as e:
        _answer(store, rel, iid, "publish")
    assert (e.value.status, e.value.body["error"]) == (409, "release card changed")
    assert store.get(iid).state == "needs-owner" and _files(tmp) == []


@POSIX
def test_write_failure_restores_needs_owner_and_leaves_no_file(env, monkeypatch):
    store, rel, iid, tmp = env

    def boom(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(confirm, "write", boom)
    with pytest.raises(AnswerError) as e:
        _answer(store, rel, iid, "publish")
    assert (e.value.status, e.value.body["error"]) == (409, "confirmation not written")
    item = store.get(iid)
    assert item.state == "needs-owner" and "confirm" not in item.extra["release"] and _files(tmp) == []


@POSIX
def test_missing_folder_is_409_before_any_write(env):
    store, rel, iid, tmp = env
    (tmp / "releases" / "dragonos").rmdir()
    with pytest.raises(AnswerError) as e:
        _answer(store, rel, iid, "publish")
    assert e.value.body["error"] == "confirmation folder not usable" and "release-setup.sh" in e.value.body["fix"]
    assert store.get(iid).state == "needs-owner"


@pytest.mark.parametrize("option, text", [("hold", ""), ("changes", "please split the migration")])
def test_hold_and_changes_close_and_write_nothing(env, option, text):
    store, rel, iid, tmp = env
    _answer(store, rel, iid, option, text=text)
    item = store.get(iid)
    assert item.state == "done" and item.answer == {"option_id": option, "text": text}
    assert _files(tmp) == [] and "confirm" not in item.extra["release"]


def test_changes_without_text_is_400(env):
    store, rel, iid, tmp = env
    with pytest.raises(AnswerError) as e:
        _answer(store, rel, iid, "changes", text="  ")
    assert (e.value.status, e.value.body) == (400, {"error": "text is required"})


def test_releases_off_is_409_for_every_option(env):
    store, rel, iid, tmp = env
    off = dataclasses.replace(rel, enabled=False)
    for option in ("publish", "hold"):
        with pytest.raises(AnswerError) as e:
            _answer(store, off, iid, option)
        assert (e.value.status, e.value.body["error"]) == (409, "releases are off")
    with pytest.raises(AnswerError):
        _answer(store, None, iid, "hold")   # no releases block at all: off
    assert store.get(iid).state == "needs-owner"


def test_a_queue_card_of_class_release_writes_nothing(env):
    store, rel, iid, tmp = env
    store.save(Item(id="Q-1", kind="ask", state="needs-owner", title="Ship it?", source="decision-queue",
                    klass="release", options=[Option("yes", "Approve", True), Option("no", "Reject")]))
    _answer(store, rel, "Q-1", "yes")
    assert store.get("Q-1").state == "done" and _files(tmp) == []


@POSIX
def test_a_second_release_in_progress_is_refused(env):
    store, rel, iid, tmp = env
    _answer(store, rel, iid, "publish")
    second = rbuild.build(h.facts(to_sha="d" * 40, tag="v0.18.1", version_text="0.18.1"), h.app(), enabled=True,
                          now=h.NOW, owner="acme-labs")
    store.save(rbuild.to_item(second))
    with pytest.raises(AnswerError) as e:
        _answer(store, rel, second.id, "publish")
    assert e.value.body["error"] == "release in progress"


def test_a_class_change_cannot_lift_the_confirm(env):
    store, rel, iid, tmp = env
    item = store.get(iid)
    item.klass = "code"     # would make the card voice-answerable; the handler refuses it
    store.save(item)
    with pytest.raises(AnswerError) as e:
        answer_item(store, None, iid, "publish", "", "desk", now=NOW, releases=rel)
    assert e.value.body["error"] == "release card not well formed"


def test_a_body_edit_without_touching_updated_is_refused(env):
    store, rel, iid, tmp = env
    seen = store.get(iid)
    digest = _digest(store, iid, "publish")
    edited = store.get(iid)
    edited.body += "\n  git push origin " + "0" * 40 + ":refs/tags/v0.18.0"
    store.save(edited, touch=False)          # the digest (question, why, payload) is unchanged
    assert _digest(store, iid, "publish") == digest
    with pytest.raises(AnswerError) as e:
        answer_item(store, None, iid, "publish", "", "desk", now=NOW, confirm=digest, expect_updated=seen.updated,
                    releases=rel)
    assert (e.value.status, e.value.body["error"]) == (409, "release card changed")
    assert store.get(iid).state == "needs-owner" and _files(tmp) == []


@pytest.mark.parametrize("field", ["title", "options"])
def test_a_title_or_option_edit_is_refused(env, field):
    store, rel, iid, tmp = env
    item = store.get(iid)
    if field == "title":
        item.title = "Publish dragonos v0.18.0 now?"
    else:
        item.options = [Option(o.id, "Wait" if o.id == "hold" else o.label, o.recommended) for o in item.options]
    store.save(item, touch=False)
    with pytest.raises(AnswerError) as e:
        _answer(store, rel, iid, "publish")
    assert e.value.body["error"] in ("release card changed", "confirm")
    assert store.get(iid).state == "needs-owner" and _files(tmp) == []


def test_an_edited_publish_payload_is_refused(env):
    store, rel, iid, tmp = env
    item = store.get(iid)
    item.extra["payloads"]["publish"] = item.extra["payloads"]["publish"].replace("4 hours", "24 hours")
    store.save(item)
    with pytest.raises(AnswerError) as e:
        _answer(store, rel, iid, "publish")
    assert e.value.body == {"error": "release card changed", "detail": "publish payload differs",
                            "fix": "file the card again with dragonos release card"}


def test_a_repo_outside_releases_owner_is_refused(env):
    store, rel, iid, tmp = env
    other = dataclasses.replace(rel, owner="someone-else")
    with pytest.raises(AnswerError) as e:
        _answer(store, other, iid, "publish")
    assert e.value.body["error"] == "release card not well formed" and "someone-else" in e.value.body["detail"]
    assert store.get(iid).state == "needs-owner" and _files(tmp) == []


def test_publish_commands_changed_since_the_build_are_refused(env):
    store, rel, iid, tmp = env
    changed = dataclasses.replace(rel, apps={"dragonos": h.app(publish_commands=("git-tag-push",))})
    with pytest.raises(AnswerError) as e:
        _answer(store, changed, iid, "publish")
    assert e.value.body["error"] == "release app settings changed" and _files(tmp) == []


@POSIX
def test_in_progress_is_checked_per_repo(env):
    store, rel, iid, tmp = env
    twin_app = h.app(name="dragonos-docs")
    rel2 = dataclasses.replace(rel, apps={"dragonos": h.app(), "dragonos-docs": twin_app})
    _answer(store, rel2, iid, "publish")
    twin = rbuild.build(h.facts(to_sha="d" * 40), twin_app, enabled=True, now=h.NOW, owner="acme-labs")
    store.save(rbuild.to_item(dataclasses.replace(twin, id="REL-twin")))
    with pytest.raises(AnswerError) as e:
        _answer(store, rel2, "REL-twin", "publish")
    assert e.value.body["error"] == "release in progress"
