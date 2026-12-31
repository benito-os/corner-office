"""A laptop permission question (source ``laptop``) carries the tool input (a Bash
command, a Write's whole file) and is the owner's alone. A token caller (a lane host, a box session host) never lists
it, reads it, or writes onto it, as the ledger route already refused (B-10); the owner's sessions still see it."""
from __future__ import annotations

import pytest

from dragonos.store.items import Item, Option
from tests.desk.test_mail_api import call, desk, ids  # noqa: F401  (desk is a fixture)

Q = "LQ-1"


@pytest.fixture
def laptop_desk(desk):  # noqa: F811
    server, store = desk
    store.save(Item(id=Q, kind="ask", state="needs-owner", title="Write: allow Write?", source="laptop",
                    options=[Option("allow", "Allow", True), Option("deny", "Deny")],
                    extra={"laptop_kind": "permission", "tool_name": "Write", "tool_input": {"file_path": "/x/.env", "content": "SECRET=abc"}}))
    return server, store


@pytest.mark.parametrize("kind,role", [("laptop", None), ("host", "box"), ("host", "laptop")])
def test_token_callers_never_list_or_read_laptop_questions(laptop_desk, kind, role):
    server, _ = laptop_desk
    token = server.devices.add(f"t-{kind}-{role}", kind, role=role) if role else server.devices.add("t", kind)
    assert Q not in ids(server, token=token)
    status, body = call(server, "GET", f"/api/items/{Q}", token=token)
    assert status == 404 and "SECRET" not in str(body)
    assert call(server, "POST", f"/api/items/{Q}/images", {"data": "x"}, token=token)[0] == 404


def test_the_owners_desk_still_sees_laptop_questions(laptop_desk, login):
    server, _ = laptop_desk
    desk_cookie = login(server, "desk")
    assert Q in ids(server, cookie=desk_cookie)
    assert call(server, "GET", f"/api/items/{Q}", cookie=desk_cookie)[0] == 200
