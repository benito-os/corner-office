"""v0.13.1 Task 2 (L7-2): an exception as the owner reads it."""
from types import SimpleNamespace

from dragonos.lanes.errors import LaneError, errtext, failtext
from dragonos.lanes.sdkopts import StderrRing
from dragonos.lanes.sessions import start_failure_note


def test_errtext_empty_message():
    assert errtext(TimeoutError()) == "TimeoutError"


def test_failtext_keeps_a_lane_error_as_written():
    # A refusal is already the owner's line; anything else names its type.
    assert failtext(LaneError("no pending prompt")) == "no pending prompt"
    assert failtext(TimeoutError()) == "TimeoutError"
    assert failtext(OSError("disk full")) == "OSError: disk full"


def test_start_failure_note_is_one_line():
    # A ProcessError's text carries newlines (exit code, then the CLI's stderr): the thread note is one line.
    ring = StderrRing()
    ring("first\n")
    ring("  second  ")
    e = Exception("Command failed with exit code 1\nError output:   check stderr\r\n")
    note = start_failure_note(e, SimpleNamespace(stderr_ring=ring))
    assert note == ("session failed to start: Exception: Command failed with exit code 1 Error output: check stderr; "
                    "CLI said: first | second")
    assert "\n" not in note and "\r" not in note
