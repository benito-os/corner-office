"""The kind binding table: which device kind may call which ``/api`` route.

Every ``/api`` route but ``POST /api/hello`` needs a principal (a session cookie, or a laptop's
bearer token); ``allowed`` then says whether that principal's kind may call it. A path pattern's
``<id>`` is one non-empty segment. ``/v1`` is the bridge's own and never reaches this table.
"""
from __future__ import annotations

ID = "<id>"

# GET routes every page kind (tv, phone, desk) reads the desk bands with.
READ_ROUTES = (
    ("GET", "/api/projects"), ("GET", "/api/items"), ("GET", "/api/items/<id>"),
    ("GET", "/api/items/<id>/lane"), ("GET", "/api/status"), ("GET", "/api/orchestrator"),
    ("GET", "/api/brief"),
)
VOICE_ROUTES = tuple(("POST", f"/api/{name}")
                     for name in ("control", "seen", "choose", "utterance", "audio"))
# Plan 5b: the VAPID public key is a page read; subscribing is a phone write (desk too, never tv).
PUSH_KEY_ROUTE = ("GET", "/api/push/key")
PUSH_ROUTES = (("POST", "/api/push/subscribe"), ("POST", "/api/push/unsubscribe"))
# v0.16.0: a card's image file (every page kind); attaching one is a desk, laptop or host write (never tv or phone).
IMAGE_READ = ("GET", "/api/images/<id>")
IMAGE_ATTACH = ("POST", "/api/items/<id>/images")
_PAGE = (("GET", "/api/events"), *READ_ROUTES, PUSH_KEY_ROUTE, IMAGE_READ)
# Plan 5e: a handoff (stop here, start there) and a needs correction, like the lane actions.
MOVE_ROUTES = (("POST", "/api/items/<id>/handoff"), ("POST", "/api/items/<id>/needs"))
# v0.12.2 G1: a list answer held 20 s is taken back by the device that held it (phone and desk, never tv).
# v0.12.2 G2: Later per device and the bulk route (answer held, later, undo by group), same kinds.
LIST_ROUTES = (("POST", "/api/items/<id>/undo"), ("POST", "/api/items/<id>/later"), ("POST", "/api/bulk"))
# v0.13.0 G4: which session thread this page watches, and the thread's replay read (phone and desk, never tv).
THREAD_ROUTES = (("POST", "/api/sessions/<id>/watch"), ("POST", "/api/sessions/<id>/unwatch"),
                 ("GET", "/api/sessions/<id>"))
# v0.13.0 G4: a session host's delta batches (laptop and host kinds; the server checks the sid's host role).
STREAM_ROUTE = ("POST", "/api/sessions/<id>/stream")
# v0.13.0 G6: the sessions list, a new session and the owner's actions on one (phone and desk, never tv).
SESSION_ROUTES = (("GET", "/api/sessions"), ("POST", "/api/sessions"),
                  *(("POST", f"/api/sessions/<id>/{a}")
                    for a in ("send", "reply", "stop", "close", "reopen", "mode", "ring", "task")),
                  # v0.13.0 G9 (Task 11): Make it a task (above, ``task``) and Open a session on this.
                  ("POST", "/api/items/<id>/session"),
                  # Hook v3 H-R1: the owner-command card (cookie kinds only; never in _LANE_HOST or DRAGON_HOST_ROUTES)
                  ("POST", "/api/sessions/owner-command"))
# v0.14.0: the read-only live-session strip. The page kinds read it; a ``hook`` device (a Claude Code hook's
# bearer token, no role) posts to it and calls nothing else.
LIVE_READ = ("GET", "/api/live-sessions")
LIVE_POST = ("POST", "/api/live-sessions")
# v0.18.0: the planner (hubs spec §11) and the owner's pause toggle: owner surfaces only (phone and desk, never tv,
# hook, bridge, laptop or host).
PLANNER_ROUTES = (("GET", "/api/planner"), ("POST", "/api/projects/<id>/pause"))
# v0.13.0 G14: a task's lane mode chip, the same kinds as the lane actions (phone and desk, never tv).
_PHONE = (*_PAGE, ("POST", "/api/items/<id>/answer"),
          *(("POST", f"/api/items/<id>/lane/{a}") for a in ("start", "send", "reply", "stop")),
          ("POST", "/api/items/<id>/mode"),
          *MOVE_ROUTES, *PUSH_ROUTES, *LIST_ROUTES, *THREAD_ROUTES, *SESSION_ROUTES, LIVE_READ,
          *PLANNER_ROUTES)
# v0.13.0 Task 9 (G3, R13): the read routes behind every session's read tools (``dragon_read``) on a host
# token, and a session's proposals; reads only: no answer, no new item, no lane or session action.
HOST_READ_ROUTES = (("GET", "/api/items"), ("GET", "/api/items/<id>/ledger"),
                    ("GET", "/api/projects/<id>/ledger"), ("GET", "/api/brief"), ("GET", "/api/sessions"),
                    ("GET", "/api/sessions/<id>"), ("POST", "/api/sessions/<id>/proposals"))
# v0.13.0 Task 13 (B-27): a session host's record and transcript mirror (the server checks the sid's host role).
SESSION_MIRROR_ROUTES = (("PUT", "/api/sessions/<id>"), ("POST", "/api/sessions/<id>/transcript"))
# Hook v3 I-1: serve's accepted home changes, read by the laptop's Claude home sync (laptop and host tokens; not
# in DRAGON_HOST_ROUTES: the Dragon host holds no laptop copy-out).
ACCEPTED_ROUTE = ("GET", "/api/claude-home/accepted")
# A lane host's routes (bearer token). The server scopes each call to the caller's role (devices.role_of).
_LANE_HOST = (("GET", "/api/host/work"), ("GET", "/api/items/<id>"), ("GET", "/api/projects"),
              ("GET", "/api/backups/latest"), ("PUT", "/api/lanes/<id>"),
              ("POST", "/api/lanes/<id>/transcript"), *MOVE_ROUTES, STREAM_ROUTE, *SESSION_MIRROR_ROUTES,
              *HOST_READ_ROUTES, ACCEPTED_ROUTE, IMAGE_ATTACH)

# v0.13.0 Task 10 (G8): the pinned Dragon's store tools. Kind ``host`` only; the route itself asks role ``box``,
# Dragon's sid, an open owner turn and its nonce (``session_routes._dragon_turn``).
DRAGON_ROUTES = tuple(("POST", f"/api/dragon/{name}")
                      for name in ("file_task", "note", "start_session", "open_session_on_item",
                                   "attach_session", "answer_card"))

# Hook v3 R-S5: the Dragon host's token (kind host, role box, the dragon flag) calls only these: its poll, the session
# routes (``session_routes._dragon_gate`` keeps its writes to Dragon's sid), its read tools' reads (``dragon_read``,
# ``lanehost.client``: items, an item, projects, ledgers, the brief, the sessions list) and ``/api/dragon/*``. A lane
# record or transcript, a handoff, needs or a backup is 403 for it, lease or not.
DRAGON_HOST_ROUTES = (("GET", "/api/host/work"), *HOST_READ_ROUTES, ("GET", "/api/items/<id>"),
                      ("GET", "/api/projects"), *SESSION_MIRROR_ROUTES, STREAM_ROUTE, *DRAGON_ROUTES)
# Of those, the routes that check the poll lease themselves (the poll claims it; a session route's gate and the
# Dragon tools write their refusal's ledger line); every other Dragon call's lease is checked at auth.
DRAGON_SELF_LEASED = (("GET", "/api/host/work"), ("GET", "/api/sessions/<id>"),
                      ("POST", "/api/sessions/<id>/proposals"), *SESSION_MIRROR_ROUTES, STREAM_ROUTE,
                      *DRAGON_ROUTES)

# Hubs Phase 9 (offload design §1.1): a hub's own cards. A ``hub`` device (bound to one hub slug at mint) posts its
# strip events and files, lists and withdraws its own cards; it reads no item, answers nothing and reaches no session.
HUB_ROUTES = (("POST", "/api/hub/cards"), ("GET", "/api/hub/cards"), ("POST", "/api/hub/cards/<id>/withdraw"))

TABLE: dict[str, tuple[tuple[str, str], ...]] = {
    "tv": (*_PAGE, *VOICE_ROUTES, ("POST", "/api/items/<id>/answer"),
           ("POST", "/api/items/<id>/lane/reply"), LIVE_READ),
    "phone": _PHONE,
    "desk": (*_PHONE, ("POST", "/api/orchestrator/tick"), IMAGE_ATTACH),
    "laptop": _LANE_HOST,
    # v0.13.0: a host device (role box or laptop); the session routes of Tasks 7-10 join it there.
    "host": (*_LANE_HOST, *DRAGON_ROUTES),
    "bridge": (),
    "hook": (LIVE_POST,),   # v0.14.0: the live-session hook posts its events and nothing else
    "hub": (LIVE_POST, *HUB_ROUTES),   # Hubs Phase 9: exactly four routes (design §1.1)
}
BADGE_KINDS = ("tv", "phone", "desk")   # GET /badge?token=: the token's kind, not a session's


def _matches(pattern: str, path: str) -> bool:
    want, got = pattern.split("/"), path.split("/")
    return len(want) == len(got) and all(
        (w == ID and g != "") or w == g for w, g in zip(want, got))


def allowed(kind: str, method: str, path: str) -> bool:
    """True when a principal of ``kind`` may call ``method path``."""
    return any(m == method and _matches(p, path) for m, p in TABLE.get(kind, ()))


def dragon_allowed(method: str, path: str) -> bool:
    """Hook v3 R-S5: True when the Dragon host's token may call ``method path`` (``DRAGON_HOST_ROUTES``)."""
    return any(m == method and _matches(p, path) for m, p in DRAGON_HOST_ROUTES)


def dragon_self_leased(method: str, path: str) -> bool:
    """Hook v3 R-S5: True when the route checks the Dragon host's poll lease itself (``DRAGON_SELF_LEASED``)."""
    return any(m == method and _matches(p, path) for m, p in DRAGON_SELF_LEASED)


def known(method: str, path: str) -> bool:
    """True when some kind may call ``method path`` (else the route does not exist: 404)."""
    return any(allowed(kind, method, path) for kind in TABLE)


def public(method: str, path: str) -> bool:
    """The routes that need no principal (R1): the page, its files, hello and the badge."""
    if method == "GET":
        return path == "/" or path.startswith("/static/") or path == "/badge"
    return method == "POST" and path == "/api/hello"


def guarded(method: str, path: str) -> bool:
    """True when ``method path`` needs a principal: every ``/api`` route but hello. Any other path
    outside ``/api`` is the page, its files, the badge or a 404."""
    return (path == "/api" or path.startswith("/api/")) and not public(method, path)
