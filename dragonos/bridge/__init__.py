"""dragonos.bridge: laptop bridge between a live Claude Code session and the DragonOS desk.

stdlib only: nothing here imports dragonos.config or any third-party module (the hook runs under whatever Python
settings.json names). Three processes:
  * daemon  (dragonos.bridge.daemon)  - loopback HTTP; holds the bridge device token; posts Questions, waits for answers
  * hook    (dragonos.bridge.hook)    - Claude Code hook entrypoint; forwards stdin JSON to the daemon, prints its output
  * channel (dragonos.bridge.channel) - optional stdio MCP channel server for interactive sessions (research preview)
"""

from pathlib import Path

__all__ = ["__version__", "HOOK_SCRIPT"]
__version__ = "0.1.0"

HOOK_SCRIPT = Path(__file__).resolve().parent / "hooks" / "dragonos_hook.py"  # what settings.json points at
