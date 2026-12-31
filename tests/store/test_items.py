import pytest

from dragonos.store.items import Item, ItemParseError, Option, dumps, loads


def test_roundtrip_minimal():
    item = Item(id="OPS-1", kind="ask", state="needs-owner", title="Fix the shed", created="2026-10-28T00:00:00Z", updated="2026-10-28T00:00:00Z")
    assert loads(dumps(item)) == item


def test_roundtrip_options_and_class():
    item = Item(id="LIB-004", kind="approval", state="needs-owner", title="Poster contest submit", klass="listing",
                options=[Option("go", "Paint it", True), Option("hold", "Hold")], body="Blocked on the glue.",
                created="2026-10-28T00:00:00Z", updated="2026-10-28T00:00:00Z")
    text = dumps(item)
    assert "class: listing" in text and "klass" not in text
    assert loads(text) == item


@pytest.mark.parametrize("bad", ["no fence at all", "---\nid: X\n", "---\nid: X\nkind: nope\nstate: open\ntitle: t\n---\n"])
def test_bad_front_matter(bad):
    with pytest.raises(ItemParseError):
        loads(bad, path="items/X.md")


def _fm(**over):
    base = {"id": "X", "kind": "ask", "state": "open", "title": "t"}
    base.update(over)
    lines = [f"{k}: {v}" for k, v in base.items() if v is not None]
    return "---\n" + "\n".join(lines) + "\n---\n"


@pytest.mark.parametrize("key", ["id", "kind", "state", "title"])
def test_missing_required_key(key):
    with pytest.raises(ItemParseError):
        loads(_fm(**{key: None}))


def test_empty_title_is_missing():
    with pytest.raises(ItemParseError):
        loads(_fm(title='""'))


def test_unknown_state():
    with pytest.raises(ItemParseError):
        loads(_fm(state="nope"))


def test_invalid_yaml():
    with pytest.raises(ItemParseError):
        loads("---\nid: [unclosed\n---\n")


@pytest.mark.parametrize("over", [{"kind": "[a]"}, {"state": "{x: 1}"}, {"id": "123"}, {"title": "yes"}])
def test_non_string_required_values(over):
    with pytest.raises(ItemParseError):
        loads(_fm(**over))


def test_recommended_omitted_when_false():
    item = Item(id="A", kind="ask", state="open", title="t", options=[Option("a", "A"), Option("b", "B", True)])
    text = dumps(item)
    assert text.count("recommended") == 1
    assert loads(text) == item


def test_extra_answer_deliverables_roundtrip():
    item = Item(id="A", kind="task", state="done", title="t", deliverables=["a.md", "b.md"],
                answer={"choice": "go", "at": "2026-10-28T00:00:00Z"}, extra={"z": 1, "tags": ["x"]})
    assert loads(dumps(item)) == item


def test_unquoted_datetime_coerced_to_iso_z():
    item = loads(_fm(created="2026-10-28T01:02:03Z", updated="2026-10-28T01:02:03+02:00"))
    assert item.created == "2026-10-28T01:02:03Z"
    assert item.updated == "2026-10-28T01:02:03+02:00"
    assert isinstance(item.created, str)
