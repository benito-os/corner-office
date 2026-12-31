"""serve's answer hook for the waker's cards (only when ``waker.enabled``): touch the wake flag, so
``dragon-wake.path`` starts a wake within seconds instead of at the next 5-minute tick."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable

from dragonos.config import Config, waker_state_dir

from dragonos.waker import FLAG_NAME, SOURCE

log = logging.getLogger("dragonos.waker")


def flag_hook(state_dir: Path) -> Callable:
    def hook(store, item) -> None:
        try:
            Path(state_dir).mkdir(parents=True, exist_ok=True)
            (Path(state_dir) / FLAG_NAME).touch()
        except OSError as e:   # the timer still catches the answer within 5 minutes
            log.warning("waker: cannot write the wake flag: %s", e)
    return hook


def add_answer_hook(cfg: Config, hooks: dict) -> dict:
    """``hooks`` plus the waker's flag hook for its card source; ``hooks`` unchanged when the waker is off."""
    if not cfg.waker.enabled or SOURCE in hooks:
        return hooks
    return {**hooks, SOURCE: flag_hook(waker_state_dir(cfg.waker))}
