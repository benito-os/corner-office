"""Hubs build Phase 9 (offload design §1, §2): the hub device kind and its card routes. A hub token posts strip events
and files, lists and withdraws its own cards, and reaches nothing else; a card is filed only for the hub's own
projects; text is checked, never cut; the class table and the word raise; caps; the answer is recorded only; hub text
is untrusted like role text. Each guard has a test that fails when it is removed. Loopback desk only; no network."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from dragonos import hubcards
from dragonos.cards import card_for, confirm_text, payload_digest
from dragonos.config import (DEFAULT_SURFACE, Config, HubCardsConfig, HubMap, HubsConfig, LiveSessionsConfig,
                             ProactiveConfig, WakerConfig, queue_surface)
from dragonos.desk import hub_routes
from dragonos.desk.answers import AnswerError, answer_item
from dragonos.desk.server import make_server
from dragonos.maillinks import UNTRUSTED_SOURCES, is_mail_source
from dragonos.store.items import Item, Option
from dragonos.store.projects import Project
from dragonos.store.store import ROW_ONLY_SOURCES, Store

T = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc)
MAP = {"nova": HubMap(("nova", "nova-site"), ("o/nova-app",)), "ops": HubMap(("ops",), ()),
       "repo-only": HubMap((), ("o/lonely",)), "nova-site": HubMap(("site2",), ())}


def card(**kw) -> dict:
    base = {"question": "Which layout for the landing page?", "why": "Two drafts are ready; the hub needs one.",
            "body": "Draft A keeps the table.\nDraft B uses cards.", "class": "design",
            "options": [{"id": "a", "label": "Draft A", "description": "the table"},
                        {"id": "b", "label": "Draft B"}],
            "recommended": "a", "project": "nova", "key": "layout-1"}
    base.update(kw)
    return {k: v for k, v in base.items() if v is not ...}


# -- the served desk -------------------------------------------------------------------------------------------------
class Desk:
    def __init__(self, server, base: str, store: Store):
        self.server, self.base, self.store = server, base, store
        self.tokens: dict[str, str] = {}

    def token(self, name: str, kind: str = "hub", hub: str = "") -> str:
        if name not in self.tokens:
            self.tokens[name] = self.server.devices.add(name, kind, hub=hub)
        return self.tokens[name]

    def call(self, method: str, path: str, body=None, *, token: str | None = None, raw: bytes | None = None,
             headers: dict | None = None) -> tuple[int, object]:
        data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        hdrs = {"Content-Type": "application/json"} if data is not None else {}
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        hdrs.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=hdrs)
        opener = urllib.request.build_opener()
        try:
            with opener.open(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def file(self, body: dict, hub: str = "nova") -> tuple[int, object]:
        return self.call("POST", "/api/hub/cards", body, token=self.token(f"{hub}-hub", hub=hub))

    def list(self, hub: str = "nova") -> tuple[int, object]:
        return self.call("GET", "/api/hub/cards", token=self.token(f"{hub}-hub", hub=hub))


def _serve(tmp_path: Path, cfg_kw: dict, monkeypatch, now=T):
    # audit fix 10: never the real ~/.dragonos (the live-session strip keeps live-sessions.json beside the config)
    monkeypatch.setenv("DRAGONOS_CONFIG", str(tmp_path / "cfg" / "config.yml"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    store = Store(tmp_path / "store")
    for slug in ("nova", "nova-site", "ops", "other", "site2"):
        store.save_project(Project(slug=slug, path=(tmp_path / slug).as_posix(), name=slug))
    cfg = Config(store=store.root, port=0, timezone="UTC", **cfg_kw)
    if now is not None:
        monkeypatch.setattr(hub_routes.HubRoutesMixin, "_hub_now", lambda self: now)
    server = make_server(store, cfg)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, thread, Desk(server, f"http://{host}:{port}", store)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    server, thread, d = _serve(tmp_path, {"hubs": HubsConfig(map=dict(MAP), cards=HubCardsConfig(enabled=True)),
                                          "live_sessions": LiveSessionsConfig(enabled=True)},
                               monkeypatch)
    try:
        yield d
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        d.store.close()


@pytest.fixture
def desk_off(tmp_path, monkeypatch):
    server, thread, d = _serve(tmp_path, {"hubs": HubsConfig(map=dict(MAP))}, monkeypatch=monkeypatch)
    try:
        yield d
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        d.store.close()


def seed(store: Store, n: int, *, hub: str = "nova", minutes_ago: float = 10, state: str = "needs-owner",
         start: int = 0) -> list[str]:
    ids = []
    for i in range(start, start + n):
        when = (T - dt.timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        it = Item(id=f"HUB-{hub}.seed-{i}", kind="ask", state=state, title=f"seed {i}", source="hub",
                  project="nova" if hub == "nova" else "ops", created=when,
                  options=[Option("a", "A"), Option("b", "B")],
                  extra={"hub": {"hub": hub, "device": f"{hub}-hub", "key": f"seed-{i}", "asked_class": None,
                                 "raised": False}})
        store.save(it)
        ids.append(it.id)
    return ids


# -- the token -------------------------------------------------------------------------------------------------------
OTHER_ROUTES = [("GET", "/api/items"), ("GET", "/api/items/X-1"), ("POST", "/api/items/X-1/answer"),
                ("GET", "/api/images/" + "a" * 64 + ".png"), ("POST", "/api/items/X-1/images"),
                ("GET", "/api/events"), ("GET", "/api/sessions"), ("POST", "/api/sessions/S-1/send"),
                ("POST", "/api/items/X-1/lane/start"), ("GET", "/api/planner"), ("POST", "/api/push/subscribe"),
                ("POST", "/api/dragon/answer_card"), ("GET", "/api/host/work"), ("GET", "/api/live-sessions"),
                ("GET", "/api/status"), ("GET", "/api/projects")]


@pytest.mark.parametrize("method,path", OTHER_ROUTES)
def test_hub_token_is_403_off_its_four_routes(desk, method, path):
    status, body = desk.call(method, path, {} if method == "POST" else None, token=desk.token("nova-hub", hub="nova"))
    assert (status, body) == (403, {"error": "not allowed for hub"})


def test_hub_token_may_not_hello_and_v1_does_not_know_it(desk):
    token = desk.token("nova-hub", hub="nova")
    status, _ = desk.call("POST", "/api/hello", {"token": token, "device": "nova-hub", "mode": "desk"})
    assert status == 403
    status, _ = desk.call("GET", "/v1/health", token=token)
    assert status in (401, 403, 404)


def test_hub_token_posts_strip_events_for_its_own_rows(desk):
    hub = desk.token("nova-hub", hub="nova")
    ev = {"host": "box", "session_id": "s1", "event": "start", "project": "nova"}
    assert desk.call("POST", "/api/live-sessions", ev, token=hub)[0] == 200
    rows = desk.server.live.view()
    assert [r["session_id"] for r in rows] == ["s1"]
    other = desk.token("ops-hub", hub="ops")   # the p2 rule: a row changes only for the device that set it
    desk.call("POST", "/api/live-sessions", {**ev, "event": "end"}, token=other)
    assert desk.server.live.view()[0]["status"] != "ended"


def test_cookie_kinds_and_other_tokens_get_403_on_hub_routes(desk, login):
    cookie = {"Cookie": login(desk.server, kind="desk")}
    for method, path in (("GET", "/api/hub/cards"), ("POST", "/api/hub/cards"),
                         ("POST", "/api/hub/cards/HUB-nova.x/withdraw")):
        body = {} if method == "POST" else None
        assert desk.call(method, path, body, headers=cookie) == (403, {"error": "not allowed for desk"})
        hook = desk.token("box-hook", kind="hook")
        assert desk.call(method, path, body, token=hook) == (403, {"error": "not allowed for hook"})


# -- off, mapping, project -------------------------------------------------------------------------------------------
def test_off_is_404_on_all_three_routes(desk_off):
    d = desk_off
    assert d.file(card()) == (404, {"error": "not found"})
    assert d.list() == (404, {"error": "not found"})
    assert d.call("POST", "/api/hub/cards/HUB-nova.x/withdraw", {}, token=d.token("nova-hub", hub="nova")) == \
        (404, {"error": "not found"})
    assert d.store.list_items(source="hub") == []


def test_unmapped_hub_and_repo_only_hub_are_403(desk):
    for hub in ("ghost", "repo-only"):
        status, body = desk.file(card(project="nova"), hub=hub)
        assert status == 403 and body["error"] == "hub not mapped"
        assert desk.list(hub)[0] == 403
    bound_to_nothing = desk.server.devices.add("nohub", "hub", hub="x")   # then the map has no x
    assert desk.call("GET", "/api/hub/cards", token=bound_to_nothing)[0] == 403


def test_another_hubs_project_is_403(desk):
    for project in ("ops", "other", "nope"):
        status, body = desk.file(card(project=project))
        assert status == 403 and body["field"] == "project"
    assert desk.store.list_items(source="hub") == []


def test_project_may_be_left_out_only_with_one_project(desk):
    status, body = desk.file(card(project=..., key="k1"), hub="ops")
    assert status == 201 and desk.store.get(body["id"]).project == "ops"
    status, body = desk.file(card(project=..., key="k2"))
    assert status == 400 and body["field"] == "project"


# -- the filed item --------------------------------------------------------------------------------------------------
def test_filed_item_fields_and_tag(desk):
    status, body = desk.file(card(extra=..., key="layout-1"))
    assert (status, body) == (201, {"id": "HUB-nova.layout-1"})
    it = desk.store.get("HUB-nova.layout-1")
    assert (it.source, it.state, it.kind, it.klass, it.project, it.major) == \
        ("hub", "needs-owner", "ask", "design", "nova", False)
    assert it.title == "Which layout for the landing page?"
    assert it.body == ("Two drafts are ready; the hub needs one.\n\nDraft A keeps the table.\nDraft B uses cards."
                       "\n\nDraft A: the table")
    assert [(o.id, o.label, o.recommended) for o in it.options] == [("a", "Draft A", True), ("b", "Draft B", False)]
    assert it.extra == {"hub": {"hub": "nova", "device": "nova-hub", "key": "layout-1", "asked_class": "design",
                                "raised": False}}
    c = card_for(it, project_name="nova", now=T)
    assert c.meta["source_label"] == "hub nova"
    assert desk.store.ledger_for(it.id)[-1].endswith("filed by hub nova (device nova-hub): class design")
    assert not (desk.store.items_dir / f"{it.id}.md").exists()   # row-only: never a file in items/


@pytest.mark.parametrize("extra_key", ["extra", "major", "kind", "images", "links", "payloads", "card", "source",
                                       "state", "id", "release"])
def test_a_field_the_server_did_not_build_is_refused(desk, extra_key):
    status, body = desk.file({**card(), extra_key: {"x": 1}})
    assert status == 400 and body["field"] == extra_key
    assert desk.store.list_items(source="hub") == []


def test_duplicate_key_is_200_existing(desk):
    assert desk.file(card())[0] == 201
    assert desk.file(card(question="A different question?")) == (200, {"id": "HUB-nova.layout-1", "existing": True})
    assert desk.store.get("HUB-nova.layout-1").title == "Which layout for the landing page?"
    assert len(desk.store.list_items(source="hub")) == 1


def test_default_key_is_stable_for_the_same_card():
    a = hubcards.check(card(key=...), "nova", "nova-hub", ("nova",), DEFAULT_SURFACE)
    b = hubcards.check(card(key=...), "nova", "nova-hub", ("nova",), DEFAULT_SURFACE)
    assert a.key == b.key and hubcards.KEY_RE.fullmatch(a.key)


# -- classes ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("asked,klass,kind,only", [
    (..., None, "ask", False), (None, None, "ask", False),
    *[(c, c, "ask", False) for c in ("code", "pr", "design", "mockup", "docs", "discussion")],
    ("other", "other", "ask", True),
    *[(c, c, "approval", True) for c in ("listing", "pricing", "money", "customer", "customer-text", "legal",
                                         "identity", "config")],
])
def test_class_table_row_by_row(asked, klass, kind, only):
    from dragonos.cards import card_only
    c = hubcards.check(card(**{"class": asked}, question="Which one?", why="Pick.", body=""), "nova", "d", ("nova",),
                       DEFAULT_SURFACE)
    it = hubcards.to_item(c)
    assert (it.klass, it.kind, card_only(it)) == (klass, kind, only)


@pytest.mark.parametrize("asked", ["release", "Release", "voice", "code ", "major", "", 3])
def test_release_and_unknown_classes_are_refused(asked):
    if asked == "":
        return   # "" is "no class"
    with pytest.raises(hubcards.CardRefused) as e:
        hubcards.check(card(**{"class": asked}), "nova", "d", ("nova",), DEFAULT_SURFACE)
    assert e.value.status == 400 and e.value.body["field"] == "class"
    if asked == "release":
        assert "dragonos release card" in e.value.body["error"]


def test_release_class_refused_over_http(desk):
    status, body = desk.file(card(**{"class": "release"}))
    assert status == 400 and "dragonos release card" in body["error"]


def test_word_table_raises_a_class_and_never_lowers_it():
    cfg = Config(store=Path("s"), waker=WakerConfig(proactive=ProactiveConfig(enabled=True)))
    surface = queue_surface(cfg)   # the queue import's table with the release words merged
    def klass(asked, question="Pick one?", why="Pick.", body=""):
        return hubcards.check(card(**{"class": asked}, question=question, why=why, body=body), "nova", "d",
                              ("nova",), surface).klass
    assert klass("design", body="Then submit the listing.") == "listing"        # held word: raised
    assert klass(None, why="Refund the order?") == "money"
    assert klass("code", question="Deploy it now?") == "other"                  # release words: raised to other
    assert klass("other", question="Roll out to all?") == "other"
    assert klass("money", question="Deploy the invoice fix?") == "money"        # never lowered
    assert klass("legal", body="customer contract") == "legal"                  # a held class stays as sent
    assert klass("docs") == "docs"
    it = hubcards.to_item(hubcards.check(card(**{"class": "code"}, question="Deploy?"), "nova", "d", ("nova",),
                                         surface))
    assert it.extra["hub"]["asked_class"] == "code" and it.extra["hub"]["raised"] is True
    # the default table (proactive off) has no release words: a held word still raises
    assert hubcards.check(card(**{"class": "pr"}, why="Change the password rule?"), "nova", "d", ("nova",),
                          DEFAULT_SURFACE).klass == "identity"


def test_word_raise_over_http_uses_the_queue_surface(tmp_path, monkeypatch):
    server, thread, d = _serve(tmp_path, {"hubs": HubsConfig(map=dict(MAP), cards=HubCardsConfig(enabled=True)),
                                          "waker": WakerConfig(proactive=ProactiveConfig(enabled=True))},
                               monkeypatch)
    try:
        status, body = d.file(card(**{"class": "design"}, body="Then deploy to the store."))
        assert status == 201 and d.store.get(body["id"]).klass == "other"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        d.store.close()


# -- text ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("field,limit", [("question", 90), ("why", 140), ("body", 2000)])
def test_each_length_limit_is_refused_never_cut(desk, field, limit):
    assert desk.file(card(**{field: "x" * limit}, key="at-limit"))[0] == 201
    status, body = desk.file(card(**{field: "x" * (limit + 1)}, key="over"))
    assert status == 400 and body["field"] == field and body["limit"] == limit and str(limit) in body["error"]


@pytest.mark.parametrize("opts,field", [
    ([{"id": "a", "label": "A"}], "options"),
    ([{"id": f"o{i}", "label": "x"} for i in range(5)], "options"),
    ([{"id": "A", "label": "x"}, {"id": "b", "label": "y"}], "options[0].id"),
    ([{"id": "a", "label": "x" * 25}, {"id": "b", "label": "y"}], "label"),
    ([{"id": "a", "label": "x", "description": "d" * 101}, {"id": "b", "label": "y"}], "description"),
    ([{"id": "a", "label": "x", "recommended": True}, {"id": "b", "label": "y"}], "options[0]"),
    ([{"id": "a", "label": "x"}, {"id": "a", "label": "y"}], "options[1].id"),
])
def test_option_rules(opts, field):
    with pytest.raises(hubcards.CardRefused) as e:
        hubcards.check(card(options=opts, recommended=None), "nova", "d", ("nova",), DEFAULT_SURFACE)
    assert e.value.status == 400 and e.value.body["field"] == field


def test_recommended_must_be_one_option_and_key_must_match():
    for rec in ("c", ["a"], True):
        with pytest.raises(hubcards.CardRefused, match="recommended"):
            hubcards.check(card(recommended=rec), "nova", "d", ("nova",), DEFAULT_SURFACE)
    for key in ("Bad", "-x", "x" * 41, "a_b", 7):
        with pytest.raises(hubcards.CardRefused, match="key"):
            hubcards.check(card(key=key), "nova", "d", ("nova",), DEFAULT_SURFACE)


@pytest.mark.parametrize("field,text", [
    ("question", "Use token: abc123def?"), ("why", "the key is ghp_" + "a" * 30), ("body", "Bearer abcdefghijk"),
    ("body", "see /home/dragonos-sessions/.dragonos/hubs/nova/hub-token"), ("why", r"read C:\Users\x\secret.txt"),
    ("question", "password=hunter2?"),
])
def test_secret_and_path_are_refused_naming_the_field(desk, field, text):
    status, body = desk.file(card(**{field: text}))
    assert status == 400 and body["field"] == field
    assert desk.store.list_items(source="hub") == []


def test_secret_in_an_option_label_or_description_is_refused():
    opts = [{"id": "a", "label": "A", "description": "token: abcd1234"}, {"id": "b", "label": "B"}]
    with pytest.raises(hubcards.CardRefused, match="secret"):
        hubcards.check(card(options=opts), "nova", "d", ("nova",), DEFAULT_SURFACE)


def test_text_is_made_plain_newlines_only_in_body():
    c = hubcards.check(card(question="Pick\u202e one\u200b?\nnow", why="a\u2028b\x07c",
                            body="line 1\u2029\n\n\n\nline\t2\ue000"), "nova", "d", ("nova",), DEFAULT_SURFACE)
    assert c.question == "Pick one? now" and c.why == "abc"   # separators and controls are dropped
    assert c.body == "line 1\n\nline 2"


def test_body_over_8_kib_is_413(desk):
    big = json.dumps(card(body="x" * 1000, pad="y" * 9000)).encode("utf-8")
    status, body = desk.call("POST", "/api/hub/cards", raw=big, token=desk.token("nova-hub", hub="nova"))
    assert status == 413 and body["limit"] == 8192


# -- caps ------------------------------------------------------------------------------------------------------------
def test_hour_cap_counts_withdrawn_cards(desk):
    seed(desk.store, 5, minutes_ago=30)
    seed(desk.store, 1, minutes_ago=20, state="dropped", start=5)   # withdrawn: still counts
    status, body = desk.file(card())
    assert status == 429 and 0 < body["retry_after_s"] <= 3600 and "6 an hour" in body["error"]
    assert desk.store.list_items(source="hub", state="needs-owner").__len__() == 5


def test_hour_cap_frees_after_an_hour_and_day_cap_holds(desk):
    seed(desk.store, 6, minutes_ago=70, state="done")       # an hour ago: not in the rolling hour
    assert desk.file(card(key="k1"))[0] == 201
    seed(desk.store, 13, minutes_ago=90, state="done", start=6)   # 6 + 13 + 1 = 20 today
    status, body = desk.file(card(key="k2"))
    assert status == 429 and "20 a day" in body["error"]
    assert body["retry_after_s"] == 12 * 3600 + 1   # until local midnight (UTC here)


def test_filed_card_is_stamped_on_the_hub_clock(desk):
    # Phase 9 re-audit N1: the caps count ``created`` against ``_hub_now``, so filing stamps it from the same clock
    status, body = desk.file(card(key="clock"))
    assert status == 201
    assert desk.store.get(body["id"]).created == T.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_open_cap_is_409(desk):
    seed(desk.store, 10, minutes_ago=24 * 60 + 5)   # yesterday: no hour or day count, all still open
    status, body = desk.file(card())
    assert (status, body["error"]) == (409, "too many open")


def test_another_hubs_cards_do_not_count(desk):
    seed(desk.store, 10, hub="ops", minutes_ago=5)
    assert desk.file(card())[0] == 201


def test_sixty_calls_a_minute_per_token(desk):
    hub = desk.token("nova-hub", hub="nova")
    for _ in range(60):
        assert desk.call("GET", "/api/hub/cards", token=hub)[0] == 200
    status, body = desk.call("GET", "/api/hub/cards", token=hub)
    assert status == 429 and body["retry_after_s"] >= 1
    assert desk.list("ops")[0] == 200   # per token


def test_call_window_forgets_after_a_minute():
    now = [0.0]
    w = hub_routes.CallWindow(limit=2, clock=lambda: now[0])
    assert w.take("a") is None and w.take("a") is None and w.take("a") is not None
    now[0] = 60.0
    assert w.take("a") is None


# -- GET -------------------------------------------------------------------------------------------------------------
def test_get_shows_only_its_own_cards_and_counts_the_rest(desk):
    desk.file(card(key="mine-open"))
    desk.file(card(key="held", **{"class": "money"}, question="Refund?"))
    desk.file(card(key="plain", project="nova-site"))
    desk.file(card(key="theirs", project="ops"), hub="ops")
    for iid, opt in (("HUB-nova.held", "a"), ("HUB-nova.plain", "b")):
        it = desk.store.get(iid)
        desk.store.transition(iid, "done", by="owner", note="desk: x", answer={"option_id": opt, "text": "secret why"})
    desk.store.save(Item(id="GH-nova-1@abc1234", kind="task", state="needs-owner", title="Merge #1? stranger text",
                         project="nova", source="github"))
    desk.store.save(Item(id="Q-1", kind="ask", state="needs-owner", title="queue line text", project="nova-site",
                         source="decision-queue"))
    desk.store.save(Item(id="Q-2", kind="ask", state="needs-owner", title="ops queue", project="ops",
                         source="decision-queue"))
    status, got = desk.list()
    assert status == 200
    assert [r["id"] for r in got["open"]] == ["HUB-nova.mine-open"]
    assert got["open"][0] == {"id": "HUB-nova.mine-open", "class": "design",
                              "title": "Which layout for the landing page?", "age_days": 0, "key": "mine-open"}
    rows = {r["id"]: r for r in got["answered"]}
    assert rows["HUB-nova.held"]["option"] is None and rows["HUB-nova.held"]["class"] == "money"
    assert rows["HUB-nova.plain"]["option"] == "b"
    assert set(rows["HUB-nova.plain"]) == {"id", "class", "answered_at", "option"}
    assert got["other_open"] == {"decision-queue": 1, "github": 1}
    text = json.dumps(got)
    for leak in ("stranger text", "queue line text", "secret why", "Draft A keeps", "HUB-ops"):
        assert leak not in text


def test_get_caps_rows_and_drops_old_answers(desk):
    seed(desk.store, 12, minutes_ago=60 * 30)
    old = seed(desk.store, 1, state="needs-owner", start=20)[0]
    desk.store.transition(old, "done", by="owner", note="desk: a", answer={"option_id": "a", "text": ""})
    got = desk.list()[1]
    assert len(got["open"]) == 10 and got["open"][0]["age_days"] >= 1
    assert [r["id"] for r in got["answered"]] == [old]
    answered_at = dt.datetime.fromisoformat(got["answered"][0]["answered_at"].replace("Z", "+00:00"))
    later = answered_at + dt.timedelta(days=8)   # the store stamps the answer with the real clock
    assert hubcards.rows(desk.store.list_items(source="hub"), "nova", ("nova",), later)["answered"] == []


# -- withdraw --------------------------------------------------------------------------------------------------------
def test_withdraw_only_its_own_and_only_while_waiting(desk):
    desk.file(card())
    desk.file(card(project="ops"), hub="ops")
    ops = desk.token("ops-hub", hub="ops")
    nova = desk.token("nova-hub", hub="nova")
    assert desk.call("POST", "/api/hub/cards/HUB-nova.layout-1/withdraw", {}, token=ops) == \
        (404, {"error": "not found"})
    desk.store.save(Item(id="X-1", kind="ask", state="needs-owner", title="t", project="nova"))
    assert desk.call("POST", "/api/hub/cards/X-1/withdraw", {}, token=nova) == (404, {"error": "not found"})
    assert desk.call("POST", "/api/hub/cards/HUB-nova.nope/withdraw", {}, token=nova)[0] == 404
    assert desk.call("POST", "/api/hub/cards/HUB-nova.layout-1/withdraw", {}, token=nova) == \
        (200, {"id": "HUB-nova.layout-1", "state": "dropped"})
    assert desk.store.ledger_for("HUB-nova.layout-1")[-1].endswith(
        "needs-owner→dropped · by: adapter:hub-nova · withdrawn by the hub")
    assert desk.call("POST", "/api/hub/cards/HUB-nova.layout-1/withdraw", {}, token=nova) == \
        (409, {"error": "not waiting", "state": "dropped"})
    assert desk.store.get("X-1").state == "needs-owner"


def test_withdraw_needs_post_and_one_segment(desk):
    nova = desk.token("nova-hub", hub="nova")
    assert desk.call("GET", "/api/hub/cards/HUB-nova.x/withdraw", token=nova)[0] == 404   # no such route
    assert desk.call("POST", "/api/hub/cards/a/b/withdraw", {}, token=nova)[0] in (403, 404)


# -- the answer ------------------------------------------------------------------------------------------------------
class Spy:
    def __init__(self):
        self.calls: list[str] = []

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        self.calls.append(name)
        return lambda *a, **k: self.calls.append(f"{name}()")


def _filed(store: Store, **kw) -> Item:
    c = hubcards.check(card(**kw), "nova", "nova-hub", ("nova",), DEFAULT_SURFACE)
    it = hubcards.to_item(c)
    store.save(it)
    return store.get(it.id)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "store")
    yield s
    s.close()


def test_answer_writes_the_transition_and_nothing_else(store):
    it = _filed(store)
    runner, hooks = Spy(), Spy()
    reply = answer_item(store, runner, it.id, "b", "free text is dropped", "desk",
                        hooks={"hub": lambda s, i: hooks.calls.append("hook")})
    assert reply["state"] == "done" and runner.calls == [] and hooks.calls == []
    got = store.get(it.id)
    assert got.answer == {"option_id": "b", "text": ""}
    assert store.ledger_for(it.id)[-1].endswith("needs-owner→done · by: owner · desk: b")
    assert "lane_stopped" not in reply and "adapter" not in reply and "queue_file" not in reply


def test_answer_takes_only_its_own_options_and_never_the_tv(store):
    it = _filed(store)
    with pytest.raises(AnswerError) as e:
        answer_item(store, None, it.id, "_text", "x", "desk")
    assert e.value.status == 400
    with pytest.raises(AnswerError) as e:
        answer_item(store, None, it.id, "a", "", "tv")
    assert e.value.status == 409 and e.value.body["error"] == "card-only"
    assert store.get(it.id).state == "needs-owner"


@pytest.mark.parametrize("klass", ["other", "money"])
def test_answer_of_a_gated_class_needs_the_confirm(store, klass):
    it = _filed(store, **{"class": klass})
    with pytest.raises(AnswerError) as e:
        answer_item(store, None, it.id, "a", "", "desk")
    assert e.value.body["error"] == "confirm"
    digest = payload_digest(confirm_text(it, "a", now=dt.datetime.now(dt.timezone.utc)))
    reply = answer_item(store, Spy(), it.id, "a", "", "phone", confirm=digest)
    assert reply["state"] == "done"


def test_hub_cards_are_never_auto_answered_or_pinned(store):
    from dragonos.waker import proactive
    _filed(store, **{"class": "other"})
    cfg = Config(store=store.root, waker=WakerConfig(enabled=True, proactive=ProactiveConfig(enabled=True,
                                                                                           auto_answer=True)))
    p = proactive.Plan()
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)
    proactive._plan_cards(cfg, store, store.root / "store.db", later, {}, p)
    assert p.pin == [] and p.auto == [] and p.hold == []
    assert "hub" in proactive.NO_PIN_SOURCES


# -- untrusted text: every guard -------------------------------------------------------------------------------------
SECRET_TITLE = "Pick the hub's own layout please?"


def _hub_item(store: Store) -> Item:
    return _filed(store, question=SECRET_TITLE)


def test_hub_is_untrusted_row_only_and_reserved():
    assert "hub" in UNTRUSTED_SOURCES and is_mail_source("hub") and "hub" in ROW_ONLY_SOURCES
    from dragonos.adapters.plugin import RESERVED_SOURCES
    from dragonos.investigate.tools import PRIVATE_SOURCES
    from dragonos.waker import precheck
    assert "hub" in RESERVED_SOURCES and "hub" in PRIVATE_SOURCES and precheck.UNTRUSTED == UNTRUSTED_SOURCES


def test_hub_source_is_reserved_for_adapters(tmp_path):
    from dragonos.adapters.plugin import AdapterError, load_adapter
    from dragonos.config import AdapterSpec
    (tmp_path / "hubclaim.py").write_text("SOURCE = 'hub'\ndef import_items(store, options, *, by):\n"
                                          "    return {}\n", encoding="utf-8")
    with pytest.raises(AdapterError, match="reserved"):
        load_adapter(AdapterSpec("hubclaim", tmp_path.as_posix(), {}))


def test_orchestrator_lanes_and_investigate_never_see_hub_cards(store):
    from dragonos.investigate.tools import Tools
    from dragonos.lanes.errors import LaneError, refuse_mail
    from dragonos.lanes.records import LaneStore
    from dragonos.lanes.storetools import LocalAccess
    from dragonos.orchestrator.tools import Changes, build_handlers
    it = _hub_item(store)
    local = LocalAccess(store, None)
    assert local.list_items() == []
    with pytest.raises(ValueError, match="no item"):
        local.get_item(it.id)
    handlers = build_handlers(store, LaneStore(store), Config(store=store.root), Changes())
    assert json.loads(asyncio.run(handlers["list_items"]({}))["content"][0]["text"]) == []
    got = asyncio.run(handlers["get_item"]({"id": it.id}))["content"][0]["text"]
    assert got.startswith("error:") and SECRET_TITLE not in got
    with pytest.raises(LaneError):
        refuse_mail(store, it.id)
    assert Tools(Config(store=store.root), store).store_item(it.id) == "no such item"


def test_dragon_answer_card_and_placement_never_take_a_hub_card(store):
    from dragonos.desk.dragon_routes import DragonRoutesMixin
    from dragonos.placement import effective_needs
    it = _hub_item(store)

    class Host(DragonRoutesMixin):
        def __init__(self, s):
            self.store = s
            self.session_records = type("R", (), {"list": lambda self: []})()

    assert Host(store)._dragon_cards() == []
    assert effective_needs(Item(id="H", kind="ask", state="needs-owner", title="needs a browser", source="hub"),
                           DEFAULT_SURFACE) == []


def test_tv_and_brief_never_hold_a_hub_card_and_push_fires_once(store):
    from dragonos.brief import render_brief
    from dragonos.desk.events import EventHub
    from dragonos.lanes.records import LaneStore
    from dragonos.push import decide
    from dragonos.voice.engine import VoiceEngine
    from tests.voice.test_engine_screen import FakeClock
    it = _hub_item(store)
    store.save(Item(id="X-1", kind="ask", state="needs-owner", title="control", klass="other", source="ops",
                    options=[Option("yes", "Yes", True), Option("no", "No")]))
    hub = EventHub()
    engine = VoiceEngine(store, hub, Config(store=store.root).voice, desk_lock=threading.Lock(), clock=FakeClock(),
                         state_dir=store.root.parent / "state")
    try:
        engine.refresh()
        ids = [q.id for q in engine.visible("tv-1")]
        assert "X-1" in ids and it.id not in ids
    finally:
        engine.close()
        hub.close()
    text = render_brief(store, LaneStore(store), "2026-11-28")
    assert "control" in text and SECRET_TITLE not in text
    store.transition("X-1", "done", by="owner", note="x")
    got = decide(store.list_items(state="needs-owner"), set(), quiet=False)
    assert got is not None and got.item_id == it.id            # a hub card pushes (unlike a role card) ...
    assert decide(store.list_items(state="needs-owner"), {it.id}, quiet=False) is None   # ... once


def test_triage_scan_skips_hub_cards_proactive_keeps_them(store):
    from dragonos.waker import precheck
    from dragonos.waker.wake import _oldest_text
    it = _hub_item(store)
    store.transition(it.id, "done", by="owner", note="desk: a", answer={"option_id": "a", "text": ""})
    now = dt.datetime.now(dt.timezone.utc)
    triage = precheck.scan(store.root / "store.db", {}, ledger_dir=None, now=now)
    assert not [c for c in triage.changes if c.get("item") == it.id]
    assert SECRET_TITLE not in json.dumps(triage.changes)
    hubs = precheck.scan(store.root / "store.db", {}, ledger_dir=None, now=now, hub_cards=True)
    assert ("owner", it.id) in [(c["why"], c.get("item")) for c in hubs.changes]
    assert _oldest_text(it) == it.id


def test_card_answered_reaches_the_filing_hub_even_without_a_project_mapping(store, tmp_path):
    from dragonos.waker import proactive
    it = _hub_item(store)
    store.transition(it.id, "done", by="owner", note="desk: a", answer={"option_id": "a", "text": ""})
    cfg = Config(store=store.root, waker=WakerConfig(enabled=True, proactive=ProactiveConfig(enabled=True)),
                 hubs=HubsConfig(map={"nova": HubMap((), ("o/nova-app",))}, inbox_dir=tmp_path / "inbox"))
    sd = tmp_path / "state"
    sd.mkdir()
    p = proactive.Plan()
    proactive._plan_hubs(cfg, sd, store, store.root / "store.db", {}, dt.datetime.now(dt.timezone.utc), {}, p)
    assert [(e["kind"], e["item"]) for e in p.events.get("nova", [])] == [("card-answered", it.id)]
    cfg.hubs = HubsConfig(map={"ops": HubMap(("nova",), ())}, inbox_dir=tmp_path / "inbox")   # not the filer
    p = proactive.Plan()
    proactive._plan_hubs(cfg, sd, store, store.root / "store.db", {}, dt.datetime.now(dt.timezone.utc), {}, p)
    assert p.events == {}


def test_withdraw_is_not_an_owner_answer(store, tmp_path):
    from dragonos.waker import proactive
    it = _hub_item(store)
    store.transition(it.id, "dropped", by=hubcards.by("nova"), note=hubcards.WITHDRAWN_NOTE)
    cfg = Config(store=store.root, waker=WakerConfig(enabled=True, proactive=ProactiveConfig(enabled=True)),
                 hubs=HubsConfig(map={"nova": HubMap(("nova",), ())}, inbox_dir=tmp_path / "inbox"))
    sd = tmp_path / "state"
    sd.mkdir()
    p = proactive.Plan()
    proactive._plan_hubs(cfg, sd, store, store.root / "store.db", {}, dt.datetime.now(dt.timezone.utc), {}, p)
    assert p.events == {}



# -- audit fixes ---------------------------------------------------------------------------------------------------
def test_live_sessions_file_stays_in_the_test_config_dir(desk, tmp_path):
    from dragonos.config import config_dir
    assert config_dir() == tmp_path / "cfg"
    desk.call("POST", "/api/live-sessions", {"host": "box", "session_id": "s1", "event": "start", "project": "nova"},
              token=desk.token("nova-hub", hub="nova"))
    assert (tmp_path / "cfg" / "live-sessions.json").exists()


def test_a_stalled_hub_body_never_holds_the_desk(desk, monkeypatch):
    """Audit fix 4: the body is read outside the desk lock, within a socket timeout (408)."""
    import socket
    import time as _time
    monkeypatch.setattr(hub_routes, "READ_TIMEOUT_S", 1.0)
    host, port = desk.server.server_address[:2]
    token = desk.token("nova-hub", hub="nova")
    stalled = socket.create_connection((host, port), timeout=10)
    try:
        stalled.sendall((f"POST /api/hub/cards HTTP/1.1\r\nHost: {host}:{port}\r\nContent-Type: application/json\r\n"
                         f"Authorization: Bearer {token}\r\nContent-Length: 500\r\n\r\n{{\"question\"").encode())
        _time.sleep(0.3)   # the stalled request is in its body read now
        start = _time.monotonic()
        status, body = desk.file(card(project="ops", key="other-hub"), hub="ops")
        assert status == 201 and _time.monotonic() - start < 0.9   # not held up by the stalled hub
        assert desk.call("GET", "/api/hub/cards", token=desk.token("ops-hub", hub="ops"))[0] == 200
        reply = b""
        while b"\r\n\r\n" not in reply:
            chunk = stalled.recv(4096)
            if not chunk:
                break
            reply += chunk
        assert reply.startswith(b"HTTP/1.0 408") or reply.startswith(b"HTTP/1.1 408"), reply[:40]
    finally:
        stalled.close()
    assert [it.id for it in desk.store.list_items(source="hub")] == ["HUB-ops.other-hub"]


def test_card_ids_of_two_hubs_never_collide(desk):
    """Audit fix 5: hub nova + key site-x and hub nova-site + key x are two cards."""
    a = desk.file(card(key="site-x"))
    b = desk.file(card(project="site2", key="x"), hub="nova-site")
    assert a == (201, {"id": "HUB-nova.site-x"}) and b == (201, {"id": "HUB-nova-site.x"})
    assert {hubcards.hub_of_item(desk.store.get(i)) for i in ("HUB-nova.site-x", "HUB-nova-site.x")} == \
        {"nova", "nova-site"}
    assert hubcards.item_id("nova", "site-x") != hubcards.item_id("nova-site", "x")


@pytest.mark.parametrize("extra,source", [({}, "decision-queue"), ({}, "hub"),
                                          ({"hub": {"hub": "ops", "key": "taken"}}, "hub")])
def test_an_id_that_is_not_this_hubs_card_is_409(desk, extra, source):
    desk.store.save(Item(id="HUB-nova.taken", kind="ask", state="needs-owner", title="not nova's", source=source,
                         project="nova", extra=extra))
    status, body = desk.file(card(key="taken"))
    assert (status, body["error"]) == (409, "id taken")
    assert desk.store.get("HUB-nova.taken").title == "not nova's"


def test_option_text_raises_the_class():
    """Audit fix 6: option labels and descriptions are on the card too, so the word table reads them."""
    opts = [{"id": "raise", "label": "Raise pricing now", "description": "refund the customer money…"},
            {"id": "wait", "label": "Wait"}]
    c = hubcards.check(card(question="Which way?", why="Pick.", body="", options=opts, recommended=None),
                       "nova", "d", ("nova",), DEFAULT_SURFACE)
    assert c.klass in hubcards.HELD_CLASSES and hubcards.to_item(c).kind == "approval"
    opts = [{"id": "a", "label": "A", "description": "then deploy it"}, {"id": "b", "label": "B"}]
    cfg = Config(store=Path("s"), waker=WakerConfig(proactive=ProactiveConfig(enabled=True)))
    assert hubcards.check(card(question="Which?", why="Pick.", body="", options=opts), "nova", "d", ("nova",),
                          queue_surface(cfg)).klass == "other"
