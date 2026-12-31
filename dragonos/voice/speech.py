"""Speech-to-text and text-to-speech behind small interfaces (stdlib-only import).

DragonOS 4b: ``make_speaker`` / ``make_transcriber`` build the backends from ``VoiceConfig`` and fall back
to ``SilentSpeaker`` / ``NoTranscriber`` when piper or faster-whisper (the ``voice`` extra) is not there.
"""
from __future__ import annotations

import importlib.util
import io
import logging
import os
import struct
import subprocess
import tempfile
import wave
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from dragonos.config import VoiceConfig

log = logging.getLogger("dragonos.voice.speech")


class SpeechError(RuntimeError):
    """Speech backend failure."""


class Transcriber(Protocol):
    def transcribe(self, pcm16: bytes, rate: int) -> str: ...


class Speaker(Protocol):
    def synthesize(self, text: str) -> bytes: ...


def _silent_wav_header() -> bytes:
    return (
        b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
        + b"data" + struct.pack("<I", 0)
    )


class FakeTranscriber:
    def __init__(self, script: list[str]):
        self._script = list(script)
        self._i = 0

    def transcribe(self, pcm16: bytes, rate: int) -> str:
        if self._i >= len(self._script):
            raise AssertionError("FakeTranscriber script exhausted")
        text = self._script[self._i]
        self._i += 1
        return text


class FakeSpeaker:
    def synthesize(self, text: str) -> bytes:
        return _silent_wav_header()


class SilentSpeaker:
    """No TTS: every line is shown as a caption only (``say.wav_b64`` is "")."""

    def synthesize(self, text: str) -> bytes:
        return b""


class NoTranscriber:
    """No STT: audio frames hear nothing (typed utterances still work)."""

    def transcribe(self, pcm16: bytes, rate: int) -> str:
        return ""


class WhisperTranscriber:
    def __init__(self, model: str = "small", compute_type: str = "int8"):
        self._model_name = model
        self._compute_type = compute_type
        self._model = None

    def transcribe(self, pcm16: bytes, rate: int) -> str:
        if rate != 16000:
            raise ValueError(f"WhisperTranscriber needs 16000 Hz audio, got {rate}")
        import numpy as np

        if self._model is None:
            from faster_whisper import WhisperModel

            log.info("loading whisper model %s (%s)", self._model_name, self._compute_type)
            self._model = WhisperModel(self._model_name, device="cpu", compute_type=self._compute_type)
        audio = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        segments, _info = self._model.transcribe(audio, language="en", beam_size=1)
        return " ".join(s.text.strip() for s in segments).strip()


class PiperSpeaker:
    """Piper TTS. ``speaker`` picks a voice in a multi-speaker model.

    ``tempo`` and ``pitch`` are factors (1.0 = the voice as trained). ``tempo``
    scales duration the way piper's ``length_scale`` does (<1 is faster).
    Piper is run with ``--length_scale tempo * pitch`` and the WAV header's
    sample rate is then rewritten to ``rate * pitch``: playback at that rate
    lowers (or raises) the pitch and undoes the pitch part of the length
    scale, so the overall duration factor is ``tempo``.
    """

    def __init__(self, binary: str, voice_path: str, speaker: int | None = None,
                 pitch: float = 1.0, tempo: float = 1.0):
        if speaker is not None and (not isinstance(speaker, int) or isinstance(speaker, bool) or speaker < 0):
            raise ValueError(f"piper speaker must be a non-negative integer, got {speaker!r}")
        for name, v in (("pitch", pitch), ("tempo", tempo)):
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not v > 0:
                raise ValueError(f"voice {name} must be a positive number, got {v!r}")
        self._binary = binary
        self._voice = voice_path
        self._speaker = speaker
        self._pitch = float(pitch)
        self._length_scale = float(tempo) * float(pitch)

    def _argv(self, out: str) -> list[str]:
        argv = [self._binary, "--model", self._voice]
        if self._speaker is not None:
            argv += ["--speaker", str(self._speaker)]
        if self._length_scale != 1.0:
            argv += ["--length_scale", f"{self._length_scale:.6g}"]
        return argv + ["--output_file", out]

    def synthesize(self, text: str) -> bytes:
        """Return a 16-bit PCM WAV.

        Piper writes to a temp file, never stdout: on Windows piper's stdout is
        text-mode, so every 0x0A byte in the PCM gained a 0x0D (heard as heavy
        static, and the bytes no longer match the header's sizes).
        """
        fd, tmp = tempfile.mkstemp(prefix="dragon-tts-", suffix=".wav")
        os.close(fd)
        argv = self._argv(tmp)
        try:
            try:
                subprocess.run(
                    argv, input=text.encode("utf-8"), capture_output=True, check=True, timeout=30
                )
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
                err = (e.stderr or b"").decode("utf-8", "replace")[:500]
                log.error("piper failed (%s): %s", type(e).__name__, err)
                raise SpeechError(f"piper failed: {type(e).__name__}: {err}") from e
            except OSError as e:
                raise SpeechError(f"could not start piper: {e.strerror or type(e).__name__}") from e
            with open(tmp, "rb") as f:
                data = f.read()
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        _check_wav(data)
        if self._pitch != 1.0:
            data = _scale_rate(data, self._pitch)
            _check_wav(data)
        return data


def _scale_rate(data: bytes, factor: float) -> bytes:
    """Rewrite the fmt chunk's sample rate to ``int(rate * factor)`` (byte rate follows)."""
    pos = 12
    while pos + 8 <= len(data):
        cid, size = data[pos:pos + 4], struct.unpack("<I", data[pos + 4:pos + 8])[0]
        if cid == b"fmt ":
            if size < 16:
                break
            body = pos + 8
            rate = struct.unpack("<I", data[body + 4:body + 8])[0]
            block_align = struct.unpack("<H", data[body + 12:body + 14])[0]
            new_rate = int(rate * factor)
            if new_rate <= 0:
                raise SpeechError(f"pitch {factor} gives a sample rate of {new_rate}")
            out = bytearray(data)
            out[body + 4:body + 12] = struct.pack("<II", new_rate, new_rate * block_align)
            return bytes(out)
        pos += 8 + size + (size & 1)
    raise SpeechError("piper output has no fmt chunk")


def _check_wav(data: bytes) -> None:
    """Raise SpeechError unless ``data`` is exactly one 16-bit PCM WAV."""
    try:
        with wave.open(io.BytesIO(data)) as w:
            width, channels, frames = w.getsampwidth(), w.getnchannels(), w.getnframes()
    except (wave.Error, EOFError, struct.error) as e:
        raise SpeechError(f"piper output is not a valid WAV: {e}") from e
    if width != 2:
        raise SpeechError(f"piper output is {8 * width}-bit, expected 16-bit PCM")
    if frames == 0:
        raise SpeechError("piper output has no audio")
    riff_size = struct.unpack("<I", data[4:8])[0]
    if riff_size + 8 != len(data) or len(data) < 44 + frames * width * channels:
        raise SpeechError("piper output sizes do not match its header")


# Reasons already logged: a fallback is said once per process, not once per session.
_LOGGED: set[str] = set()


def _once(reason: str) -> None:
    if reason not in _LOGGED:
        _LOGGED.add(reason)
        log.info("%s", reason)


def silent_reason(v: VoiceConfig) -> str | None:
    """Why ``make_speaker(v)`` would be silent ("tts off", "piper_voice not set", ...), or None for piper."""
    if not v.tts:
        return "tts off"
    missing = [k for k in ("piper_binary", "piper_voice") if not getattr(v, k)]
    if missing:
        return f"{' and '.join(missing)} not set"
    for key in ("piper_binary", "piper_voice"):
        if not os.path.isfile(getattr(v, key)):
            return f"{key} {getattr(v, key)} not found"
    return None


def make_speaker(v: VoiceConfig) -> Speaker:
    """Piper when ``v.tts`` is on and both ``piper_binary`` and ``piper_voice`` are set and exist, else a
    SilentSpeaker (the reason is logged once)."""
    reason = silent_reason(v)
    if reason is not None:
        _once(f"voice: {reason}; speech is silent (captions only)")
        return SilentSpeaker()
    return PiperSpeaker(v.piper_binary, v.piper_voice, speaker=v.piper_speaker, pitch=v.voice_pitch,
                        tempo=v.voice_tempo)


def audio_enabled(v: VoiceConfig) -> bool:
    """False when ``voice.whisper_model`` is "none" (any case): the audio route is off."""
    return v.whisper_model.lower() != "none"


def make_transcriber(v: VoiceConfig) -> Transcriber:
    """WhisperTranscriber when ``v.whisper_model`` is set and faster-whisper is installed (the model loads
    on the first audio frame), else a NoTranscriber (the reason is logged once)."""
    if not audio_enabled(v):
        _once("voice: whisper_model none; the audio route is off")
        return NoTranscriber()
    if not v.whisper_model:
        _once("voice: whisper_model not set; audio is not transcribed")
        return NoTranscriber()
    try:
        found = importlib.util.find_spec("faster_whisper") is not None
    except (ImportError, ValueError):
        found = False
    if not found:
        _once("voice: faster-whisper not installed (pip install dragonos[voice]); audio is not transcribed")
        return NoTranscriber()
    return WhisperTranscriber(v.whisper_model)
