"""The voice package imports without the optional extra: no faster-whisper, no numpy."""
from __future__ import annotations

import subprocess
import sys

MODULES = ("protocol", "gate", "passcode", "say", "readend", "nav", "notes", "speech", "talk", "queue")

SCRIPT = (
    "import sys\n"
    "sys.modules['faster_whisper'] = None\n"
    "sys.modules['numpy'] = None\n"
    "import importlib\n"
    "for name in {mods!r}:\n"
    "    importlib.import_module('dragonos.voice.' + name)\n"
    "from dragonos.config import VoiceConfig\n"
    "from dragonos.voice import speech\n"
    "assert isinstance(speech.make_transcriber(VoiceConfig(whisper_model='small')), speech.NoTranscriber)\n"
    "assert isinstance(speech.make_speaker(VoiceConfig()), speech.SilentSpeaker)\n"
)


def test_every_voice_module_imports_without_the_extra():
    result = subprocess.run([sys.executable, "-c", SCRIPT.format(mods=MODULES)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
