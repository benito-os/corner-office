"""Read to the end (ported from the option_locked / content_digest / question_frame cases of Dragon
tests/test_scroll.py, tests/test_final.py and tests/test_protocol.py; the websocket halves are dropped)."""
from __future__ import annotations

import dataclasses

from dragonos.voice.protocol import Artifact, Option, Question
from dragonos.voice.readend import NEVER_LOCKED, content_digest, option_locked, question_frame


def q_code(qid: str = "OPS-7") -> Question:
    return Question(
        id=qid, source="routine", title=f"Rename the digest {qid}", body="proposed: rename",
        options=[Option("approve", "Approve")], artifact=Artifact("none"),
        item_class="code", voice_approvable=True, nonce="K3QX",
    )


def q_laptop(qid: str = "lq_1", kind: str = "permission", title: str = "write dragon-test.txt") -> Question:
    return Question(
        id=qid, source="laptop", title=title, body="b",
        options=[Option("allow", "Allow"), Option("deny", "Deny")], artifact=Artifact("none"),
        item_class=None, voice_approvable=True, kind=kind,
    )


def test_never_locked_set():
    assert NEVER_LOCKED == frozenset({"deny", "skip", "hold", "cancel"})


def test_option_locked_is_the_single_rule():
    assert option_locked(q_code(), "approve") and not option_locked(q_code(), "hold")
    assert not option_locked(q_code(), None)
    assert option_locked(q_laptop(kind="ask"), "deny") and not option_locked(q_laptop(kind="permission"), "deny")


def test_option_ids_default_to_locked():
    """M1: anything not in NEVER_LOCKED needs seen_end, including ids a future adapter might add."""
    q = q_code()
    for oid in ("approve", "allow", "start", "accept", "ok", "yes", "Red", "NOVA_question_choice", "fix", "redraw",
                "done"):
        assert option_locked(q, oid), oid
    for oid in ("deny", "skip", "hold", "cancel", None):
        assert not option_locked(q, oid), oid
    for kind in ("ask", "continue"):  # R1-2: the poster chose these ids, so nothing is exempt by id
        lq = q_laptop(kind=kind)
        for oid in ("skip", "deny", "done", "cancel", "Red"):
            assert option_locked(lq, oid), (kind, oid)
        assert not option_locked(lq, None)  # free text is a message


def test_question_frame_carries_per_option_lock_flags():
    q = dataclasses.replace(q_code(), options=[Option("approve", "Approve"), Option("hold", "Hold"),
                                               Option("accept", "Accept")])
    frame = question_frame(q, 4, "abc")
    assert frame["type"] == "question" and frame["show_seq"] == 4 and frame["digest"] == "abc"
    assert [(o["id"], o["locked"]) for o in frame["question"]["options"]] == [
        ("approve", True), ("hold", False), ("accept", True)]


def test_question_frame_carries_meta_and_hint_not_label_or_origin():
    """Plan 5c B7: the frame-level label is gone (meta on the question replaces it); P3: the hint."""
    meta = {"project": "P", "kind": "task", "source_label": "orchestrator", "age": "now", "series": False}
    q = Question(id="ORC-1", source="routine", title="t", body="b", options=[Option("a", "A")],
                 artifact=Artifact("none"), item_class=None, voice_approvable=True,
                 origin="store", label="TASK", meta=meta)
    frame = question_frame(q, 1, None)
    assert "label" not in frame and "origin" not in frame
    assert "origin" not in frame["question"] and frame["question"]["meta"] == meta
    assert frame["question"]["hint"] == 'say "ship it" and the number · "later" puts it away · "help"'
    assert question_frame(q, 1, None, phrase="go")["question"]["hint"].startswith('say "go" and')
    plain = question_frame(q_code(), 1, None)
    assert "label" not in plain


def test_digest_ignores_meta_and_details():
    """B5: question + why + option labels + face artifact; meta (age) and details never re-show a card."""
    meta = {"project": "P", "kind": "task", "source_label": "decision queue", "age": "3 h", "series": False}
    a = dataclasses.replace(q_code(), why="by Friday", details="raw one", meta=meta)
    b = dataclasses.replace(a, details="raw two · re-import", meta={**meta, "age": "4 h"})
    assert content_digest(a) == content_digest(b)
    assert content_digest(dataclasses.replace(a, why="by Monday")) != content_digest(a)


def test_content_digest_follows_what_the_card_shows():
    q = q_code()
    d = content_digest(q)
    assert d == content_digest(q_code()) and len(d) == 64
    assert content_digest(dataclasses.replace(q, body="proposed: delete everything")) != d
    assert content_digest(dataclasses.replace(q, title="other")) != d
    assert content_digest(dataclasses.replace(q, options=[Option("approve", "Approve it")])) != d
    assert content_digest(dataclasses.replace(q, artifact=Artifact("code", text="x"))) != d
    assert content_digest(q, extra="mtime=1") != d  # M4: what the wire does not carry
    assert content_digest(dataclasses.replace(q, nonce="other")) == d  # not shown on the card
