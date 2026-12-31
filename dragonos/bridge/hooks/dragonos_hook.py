#!/usr/bin/env python3
"""Thin launcher so settings.json can point at one absolute path. Equivalent to `python -m dragonos.bridge.hook`."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
from dragonos.bridge.hook import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
