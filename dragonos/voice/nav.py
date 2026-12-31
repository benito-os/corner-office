"""Queue stepping for the remote's keys and their spoken forms, as pure index arithmetic.

Dragon's ``_advance`` / ``_goto`` rules (an earlier version's dragon/server.py), without the screen side effects.
"""
from __future__ import annotations


def step_index(ids: list[str], current: str | None, step: int) -> int | None:
    """DOWN/``next`` (+1) or UP/``previous`` (-1): the index to show, wrapping.

    ``current`` in ``ids`` -> ``(i + step) % n``; otherwise the first (+1) or the last (-1). None when no id
    other than ``current`` is left (the caller says "That's everything for now" or goes black)."""
    if not any(i != current for i in ids):
        return None
    n = len(ids)
    if current in ids:
        return (ids.index(current) + step) % n
    return 0 if step > 0 else n - 1


def goto_index(n: int, count: int) -> int | None:
    """Queue position ``n`` (1-based, as numbered in the strip) as an index, or None when out of range."""
    return n - 1 if 1 <= n <= count else None
