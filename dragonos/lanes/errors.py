"""Lane runner errors and the notes its refusals and denials show the owner."""
from __future__ import annotations

import logging

log = logging.getLogger("dragonos.lanes")


def errtext(e: BaseException) -> str:
    """An exception as the owner reads it (v0.13.1 L7-2): ``Type: text``, or the type alone when the text is
    empty (a bare ``TimeoutError()`` would otherwise read as nothing at all)."""
    text = str(e)
    return f"{type(e).__name__}: {text}" if text else type(e).__name__


def failtext(e: BaseException) -> str:
    """A failure's line for a log, an error ack or a note: a ``LaneError`` (a refusal, already written for the
    owner) as it is, anything else as ``errtext`` (v0.13.1 L7-2)."""
    return str(e) if isinstance(e, LaneError) else errtext(e)


class LaneError(Exception):
    """A lane request the runner refused; the message is shown to the owner."""


class LaneOffline(LaneError):
    pass


MAIL_NO_LANE = "a mail item never gets a lane: its text is untrusted mail"   # role items too (Hubs build Phase 8)


def refuse_mail(store, item_id: str) -> None:
    """Hubs build Phase 7b: a mail item (``maillinks.MAIL_SOURCES``) is never a lane's prompt, here or on a remote
    host: ``LaneError(MAIL_NO_LANE)``. An unknown id passes (the caller reports it)."""
    from dragonos.maillinks import is_mail_source
    try:
        item = store.get(item_id)
    except KeyError:
        return
    if is_mail_source(item.source):
        raise LaneError(MAIL_NO_LANE)


class LaneBudget(LaneError):
    pass


class LaneStartSlow(LaneError):
    """A sync start() gave up waiting while the start goes on in the loop; ``future`` is that start
    (a ``concurrent.futures.Future``): the lane record follows from it, not from the caller."""

    def __init__(self, message: str, future):
        super().__init__(message)
        self.future = future


class LaneNotFound(LaneError):
    """A host wrote to a lane whose item the store does not have (the desk's 404)."""


class LaneInvalid(LaneError):
    """A host sent a lane record or transcript entries the box cannot take (the desk's 400)."""


class LaneForbidden(LaneError):
    """A host wrote to a lane it may not create (the desk's 403; hook v3 R-S6, V-7)."""


OFFLINE_MESSAGE = "lane offline, answer queued"
LAPTOP_NO_LANE = "laptop questions have no lane"
# R16, harden S-5: every laptop session folder (a new one included) needs ``sessions.laptop_root``.
LAPTOP_ROOT_UNSET = "laptop_root is not set (set sessions.laptop_root)"
LIVE_LANE_STATES = frozenset({"requested", "running", "idle", "stop_requested"})
HOST_MISMATCH = "lane host mismatch"
# Hook v3 R-S6 (V-7): a lane record (or transcript) for an item with no lane, from a role not in remote_lane_hosts
NO_LANE_PLACED = "no lane placed here"
REQUEST_CANCELLED = "lane request cancelled"
REQUEST_STALE_NOTE = "lane request stale: the laptop did not pick it up in 24 h"
IDLE_DENY_NOTE = "idle stop: denied"   # D8: a permission prompt waiting at the idle stop
USAGE_DENY_NOTE = "usage stop: denied"   # D6: the same at a usage ceiling stop (no start can follow)
LANE_ENDED_DENY_NOTE = "lane ended: denied"   # v0.12.1 G4: a lane that ended without the owner's Stop
# v0.13.0 Task 11: the stop reason of a task made from a parked session (``lane stopped: session parked``):
# nothing ended, so the dead-prompt sweep keeps its card open, as a free session's (G13).
SESSION_PARKED_STOP = "session parked"
