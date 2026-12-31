"""Wire protocol (ported from Dragon tests/test_protocol.py and the protocol cases of tests/test_scroll.py)."""
import json
import subprocess
import sys

import pytest

from dragonos.voice.protocol import (
    Artifact,
    Option,
    ProtocolError,
    Question,
    decode,
    encode,
    queue_item_to_wire,
    question_from_wire,
    question_to_wire,
)


def _routine_question() -> Question:
    return Question(
        id="q1",
        source="routine",
        title="Merge BIK PR #42?",
        body="The nightly routine wants to merge the poster PR.",
        options=[Option(id="yes", label="Merge"), Option(id="no", label="Hold")],
        artifact=Artifact(kind="diff", ref="pr/42", text="+ added line"),
        item_class="merge",
        voice_approvable=False,
        nonce="4KPZ",
    )


SAMPLES = [
    # client -> server
    {"type": "hello", "device": "tv-livingroom", "mode": "tv"},
    {"type": "utterance", "text": "approve option one"},
    {"type": "audio", "pcm16_b64": "AAABAAIA", "rate": 16000},
    {"type": "choose", "item_id": "q1", "option_id": "yes"},
    {"type": "control", "action": "zoom"},
    # server -> client
    {"type": "question", "question": question_to_wire(_routine_question())},
    {"type": "say", "text": "Done.", "wav_b64": ""},
    {"type": "screen", "state": "pending"},
    {"type": "wipe"},
    {"type": "error", "reason": "bad token"},
    {"type": "queue", "items": [{"id": "q1", "source": "routine", "title": "Merge BIK PR #42?"}], "current": "q1"},
    {"type": "notice", "text": "LAPTOP · needs permission"},
    {"type": "view", "zoom": True},
]


def test_roundtrip_every_type():
    assert len({m["type"] for m in SAMPLES}) == 13
    for msg in SAMPLES:
        raw = encode(msg)
        assert isinstance(raw, str)
        assert decode(raw) == msg


def test_hello_token_optional_mode_closed_set():
    with_token = {"type": "hello", "token": "t0k", "device": "phone-1", "mode": "phone"}
    assert decode(encode(with_token)) == with_token
    for mode in ("tv", "phone", "desk"):
        assert decode(encode({"type": "hello", "device": "d", "mode": mode}))["mode"] == mode
    with pytest.raises(ProtocolError, match=r"hello\.mode"):
        encode({"type": "hello", "device": "d", "mode": "fridge"})
    with pytest.raises(ProtocolError, match="mode"):
        encode({"type": "hello", "device": "d"})


def test_choose_needs_item_id():
    with pytest.raises(ProtocolError, match="item_id"):
        encode({"type": "choose", "question_id": "q1", "option_id": "yes"})


def test_unknown_type_rejected():
    with pytest.raises(ProtocolError):
        decode('{"type":"nope"}')


def test_missing_field_rejected():
    with pytest.raises(ProtocolError):
        decode('{"type":"choose","item_id":"q1"}')


def test_encode_unknown_type_rejected():
    with pytest.raises(ProtocolError):
        encode({"type": "nope"})


def test_decode_non_json_or_non_object_rejected():
    with pytest.raises(ProtocolError):
        decode("not json")
    with pytest.raises(ProtocolError):
        decode("[1, 2]")


def test_closed_set_values_rejected():
    with pytest.raises(ProtocolError, match=r"control\.action"):
        decode('{"type":"control","action":"explode"}')
    with pytest.raises(ProtocolError, match=r"screen\.state"):
        encode({"type": "screen", "state": "purple"})


def test_screen_states_include_mark():
    for state in ("black", "pending", "talking", "thinking", "mark"):
        assert decode(encode({"type": "screen", "state": state}))["state"] == state


def test_closed_set_unhashable_value_rejected():
    with pytest.raises(ProtocolError, match=r"control\.action"):
        decode('{"type":"control","action":["zoom"]}')
    with pytest.raises(ProtocolError, match=r"screen\.state"):
        decode('{"type":"screen","state":{"x":1}}')


def test_malformed_question_rejected():
    wire = question_to_wire(_routine_question())
    del wire["options"]
    with pytest.raises(ProtocolError, match="options"):
        question_from_wire(wire)


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_voice_approvable_must_be_bool(value):
    wire = question_to_wire(_routine_question())
    wire["voice_approvable"] = value
    with pytest.raises(ProtocolError, match="voice_approvable"):
        question_from_wire(wire)


def test_question_roundtrip():
    q = _routine_question()
    assert question_from_wire(question_to_wire(q)) == q


def test_question_origin_label_default_none():
    q = _routine_question()
    assert q.origin is None and q.label is None


def test_queue_item_to_wire_has_no_body():
    item = queue_item_to_wire(_routine_question())
    assert item == {"id": "q1", "source": "routine", "title": "Merge BIK PR #42?"}


def test_import_stdlib_only():
    result = subprocess.run(
        [sys.executable, "-c", "import sys; import dragonos.voice.protocol; "
         "assert 'yaml' not in sys.modules, 'protocol pulled in yaml'"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("action", ["blank", "later", "zoom", "star", "previous", "next", "goto", "wiped"])
def test_control_actions(action):
    msg = {"type": "control", "action": action}
    if action == "goto":
        msg["index"] = 3
    assert decode(encode(msg)) == msg


def test_control_regular_quiet():
    for action in ("regular", "quiet"):
        msg = {"type": "control", "action": action}
        assert decode(encode(msg)) == msg


def test_held_frame_and_undo_control():
    """Hearth B3 (ledger R4): the held frame (start and end) and the undo control are on the wire."""
    for msg in ({"type": "held", "label": "Merge", "title": "PR #212", "ms": 20000},
                {"type": "held", "label": None}, {"type": "control", "action": "undo"}):
        assert decode(encode(msg)) == msg
    with pytest.raises(ProtocolError):
        encode({"type": "held"})


def test_control_unknown_action_rejected():
    with pytest.raises(ProtocolError):
        encode({"type": "control", "action": "dance"})


def test_queue_items_and_current_required():
    with pytest.raises(ProtocolError):
        encode({"type": "queue", "items": []})
    with pytest.raises(ProtocolError):
        encode({"type": "queue", "current": None})
    assert decode(encode({"type": "queue", "items": [], "current": None}))["current"] is None


def test_view_zoom_must_be_bool():
    with pytest.raises(ProtocolError):
        encode({"type": "view", "zoom": "yes"})
    with pytest.raises(ProtocolError):
        encode({"type": "view"})


def test_layout_frame():
    for name in ("quiet", "regular"):
        msg = {"type": "layout", "name": name}
        assert decode(encode(msg)) == msg
    with pytest.raises(ProtocolError, match=r"layout\.name"):
        encode({"type": "layout", "name": "loud"})
    with pytest.raises(ProtocolError):
        encode({"type": "layout"})


def test_change_frame():
    from types import SimpleNamespace

    from dragonos.desk.events import change_frame
    frame = change_frame(SimpleNamespace(kind="item", key="OPS-1", payload={"state": "done"}))
    assert decode(encode(frame)) == frame
    with pytest.raises(ProtocolError, match="key"):
        encode({"type": "change", "kind": "item"})


# --- from Dragon tests/test_clear_relay.py and tests/test_bridge_api.py --------------------------------------


def test_protocol_accepts_screen_clear():
    assert '"clear"' in encode({"type": "screen", "state": "clear"})


def test_wire_kind_is_optional_and_roundtrips():
    q = Question(id="x", source="routine", title="t", body="b", options=[Option("a", "A")],
                 artifact=Artifact("none"), item_class="code", voice_approvable=True)
    assert "kind" not in question_to_wire(q)
    lap = Question(id="lq_1", source="laptop", title="t", body="b", options=[Option("allow", "Allow")],
                   artifact=Artifact("code", text="ls"), item_class=None, voice_approvable=True, kind="permission")
    w = question_to_wire(lap)
    assert w["kind"] == "permission"
    assert question_from_wire(w) == lap


# --- from Dragon tests/test_scroll.py ------------------------------------------------------------------


def test_protocol_frames():
    assert decode(json.dumps({"type": "seen_end", "shown_id": "OPS-7", "show_seq": 3}))["show_seq"] == 3
    with pytest.raises(ProtocolError):
        decode(json.dumps({"type": "seen_end", "shown_id": "OPS-7"}))
    assert '"down"' in encode({"type": "scroll", "dir": "down"})
    with pytest.raises(ProtocolError):
        encode({"type": "scroll", "dir": "sideways"})


# --- Plan 5c Task 4: the wire carries the card -----------------------------------------------------------

_META = {"project": "Ops", "kind": "decision", "source_label": "decision queue", "age": "3 h",
         "series": False}


def test_option_recommended_on_wire():
    import dataclasses
    q = dataclasses.replace(_routine_question(),
                            options=[Option("yes", "Merge", recommended=True), Option("no", "Hold")])
    wire = question_to_wire(q)
    assert wire["options"] == [{"id": "yes", "label": "Merge", "recommended": True},
                               {"id": "no", "label": "Hold"}]          # False is omitted
    back = question_from_wire(json.loads(json.dumps(wire)))
    assert back.options == q.options and back.options[0].recommended is True
    assert Option("a", "A") == Option("a", "A", False)


def test_question_wire_has_why_meta_no_details():
    import dataclasses

    from dragonos.voice.readend import question_frame
    from dragonos.voice.say import hint_for
    q = dataclasses.replace(_routine_question(), why="by Friday", details="raw line · msgid m-99",
                            meta=dict(_META), origin="store", label="DECISION")
    wire = question_to_wire(q)
    assert wire["why"] == "by Friday" and wire["meta"] == _META
    assert "details" not in wire and "msgid m-99" not in json.dumps(wire)
    back = question_from_wire(json.loads(json.dumps(wire)))
    assert back.why == "by Friday" and back.meta == _META and back.details == ""
    frame = question_frame(q, 1, "d", phrase="make it so")
    assert "label" not in frame                                       # B7: meta replaces the label
    assert frame["question"]["hint"] == hint_for(q, "make it so")
    assert frame["question"]["meta"] == _META and frame["question"]["why"] == "by Friday"
    assert "details" not in frame["question"] and "origin" not in frame["question"]
    assert "msgid m-99" not in encode(frame)
    plain = question_to_wire(Question(id="x", source="routine", title="t", body="b", options=[],
                                      artifact=Artifact("none"), item_class=None, voice_approvable=True))
    assert plain["why"] == "" and plain["meta"] is None
