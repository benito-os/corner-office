"""Speech (ported from Dragon tests/test_speech.py) plus the 4b fallbacks (make_speaker, make_transcriber)."""
import io
import logging
import os
import subprocess
import sys
import wave
from pathlib import Path

import pytest

from dragonos.voice import speech


def test_fake_transcriber_returns_script_in_order():
    t = speech.FakeTranscriber(["one", "two"])
    assert t.transcribe(b"", 16000) == "one"
    assert t.transcribe(b"", 16000) == "two"


def test_fake_speaker_returns_wav():
    out = speech.FakeSpeaker().synthesize("hi")
    assert out.startswith(b"RIFF")
    assert len(out) == 44
    with wave.open(io.BytesIO(out)) as w:
        assert (w.getsampwidth(), w.getnframes()) == (2, 0)


def _wav_bytes(frames: bytes = b"\x0a\x00" * 2205, rate: int = 22050, width: int = 2) -> bytes:
    # 0x0a bytes on purpose: a text-mode stream would turn them into 0x0d 0x0a
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(frames)
    return buf.getvalue()


def _writes(payload: bytes, calls: dict | None = None):
    def fake_run(argv, **kw):
        if calls is not None:
            calls["argv"] = argv
            calls["kw"] = kw
        Path(argv[argv.index("--output_file") + 1]).write_bytes(payload)
        # stdout is ignored: on Windows it is text-mode and corrupts the PCM
        return subprocess.CompletedProcess(argv, 0, stdout=b"garbage\r\n", stderr=b"")
    return fake_run


def test_piper_argv_writes_temp_file_not_stdout(monkeypatch):
    calls: dict = {}
    wav = _wav_bytes()
    monkeypatch.setattr(subprocess, "run", _writes(wav, calls))
    out = speech.PiperSpeaker("piper.exe", "v.onnx").synthesize("hello there")
    argv = calls["argv"]
    assert argv[:4] == ["piper.exe", "--model", "v.onnx", "--output_file"]
    assert argv[4] != "-" and argv[4].endswith(".wav")
    assert calls["kw"]["input"] == b"hello there"
    assert out == wav
    assert not Path(argv[4]).exists()  # temp file cleaned up


def test_piper_output_parses_as_16bit_pcm_wav(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _writes(_wav_bytes()))
    out = speech.PiperSpeaker("p", "v").synthesize("x")
    with wave.open(io.BytesIO(out)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 22050)
        assert w.getnframes() == 2205


@pytest.mark.parametrize("payload", [b"", b"RIFFxxxx", b"not a wav at all" * 10,
                                     _wav_bytes(b"\x80" * 100, width=1)],
                         ids=["empty", "truncated", "not-riff", "8-bit"])
def test_piper_invalid_wav_raises_speech_error(monkeypatch, payload):
    monkeypatch.setattr(subprocess, "run", _writes(payload))
    with pytest.raises(speech.SpeechError):
        speech.PiperSpeaker("p", "v").synthesize("x")


def test_piper_inflated_data_size_raises(monkeypatch):
    # the Windows stdout bug: CR inserted before every LF, so bytes != declared sizes
    bad = _wav_bytes().replace(b"\n", b"\r\n")
    monkeypatch.setattr(subprocess, "run", _writes(bad))
    with pytest.raises(speech.SpeechError):
        speech.PiperSpeaker("p", "v").synthesize("x")


def test_real_piper_returns_valid_wav():
    exe, voice = os.environ.get("DRAGONOS_PIPER", ""), os.environ.get("DRAGONOS_PIPER_VOICE", "")
    if not exe or not voice or not Path(exe).exists() or not Path(voice).exists():
        pytest.skip("set DRAGONOS_PIPER and DRAGONOS_PIPER_VOICE to a piper binary and voice to run this")
    out = speech.PiperSpeaker(exe, voice).synthesize(
        "Dragon is ready. Which session should I answer?")
    with wave.open(io.BytesIO(out)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 22050)
        n = w.getnframes()
    assert n > 22050  # over a second of speech
    assert len(out) == 44 + n * 2  # declared sizes match the bytes: no CRLF inflation


def test_whisper_lazy_import():
    sys.modules.pop("faster_whisper", None)
    speech.WhisperTranscriber()
    assert "faster_whisper" not in sys.modules


def test_piper_failure_raises_speech_error(monkeypatch, caplog):
    def boom(argv, **kw):
        raise subprocess.CalledProcessError(1, argv, output=b"", stderr=b"model not found")

    monkeypatch.setattr(subprocess, "run", boom)
    with caplog.at_level("ERROR", logger="dragonos.voice.speech"):
        with pytest.raises(speech.SpeechError):
            speech.PiperSpeaker("p", "v").synthesize("x")
    assert "model not found" in caplog.text


def test_piper_timeout_raises_speech_error(monkeypatch):
    seen = {}

    def slow(argv, **kw):
        seen.update(kw)
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(speech.SpeechError):
        speech.PiperSpeaker("p", "v").synthesize("x")
    assert seen["timeout"] == 30


def test_speech_module_has_no_toplevel_faster_whisper_import():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(speech))
    for node in tree.body:
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("faster_whisper") for a in node.names)
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("faster_whisper")


def test_fake_transcriber_exhausted():
    t = speech.FakeTranscriber([])
    with pytest.raises(AssertionError, match="exhausted"):
        t.transcribe(b"", 16000)


# --- voice config: speaker, tempo, pitch ---------------------------------------


def test_piper_default_argv_has_no_voice_flags(monkeypatch):
    calls: dict = {}
    monkeypatch.setattr(subprocess, "run", _writes(_wav_bytes(), calls))
    speech.PiperSpeaker("p", "v").synthesize("x")
    assert "--speaker" not in calls["argv"] and "--length_scale" not in calls["argv"]


def test_piper_speaker_and_length_scale_argv(monkeypatch):
    calls: dict = {}
    monkeypatch.setattr(subprocess, "run", _writes(_wav_bytes(), calls))
    speech.PiperSpeaker("p", "v", speaker=3, pitch=0.84, tempo=0.9).synthesize("x")
    argv = calls["argv"]
    assert argv[:3] == ["p", "--model", "v"]
    assert argv[argv.index("--speaker") + 1] == "3"
    assert float(argv[argv.index("--length_scale") + 1]) == pytest.approx(0.9 * 0.84)
    assert argv[argv.index("--output_file") + 1].endswith(".wav")


def test_piper_tempo_only_sets_length_scale(monkeypatch):
    calls: dict = {}
    monkeypatch.setattr(subprocess, "run", _writes(_wav_bytes(), calls))
    out = speech.PiperSpeaker("p", "v", tempo=1.2).synthesize("x")
    assert float(calls["argv"][calls["argv"].index("--length_scale") + 1]) == pytest.approx(1.2)
    with wave.open(io.BytesIO(out)) as w:
        assert w.getframerate() == 22050  # no pitch: header untouched


def test_piper_pitch_rewrites_header_rate(monkeypatch):
    wav = _wav_bytes()
    monkeypatch.setattr(subprocess, "run", _writes(wav))
    out = speech.PiperSpeaker("p", "v", pitch=0.84).synthesize("x")
    with wave.open(io.BytesIO(out)) as w:
        assert w.getframerate() == int(22050 * 0.84)
        assert (w.getnchannels(), w.getsampwidth(), w.getnframes()) == (1, 2, 2205)
        assert w.readframes(2205) == b"\x0a\x00" * 2205  # samples unchanged
    import struct
    assert struct.unpack("<I", out[28:32])[0] == int(22050 * 0.84) * 2  # byte rate follows
    assert len(out) == len(wav)


@pytest.mark.parametrize("kw", [{"pitch": 0}, {"tempo": -1.0}, {"speaker": -1}])
def test_piper_rejects_bad_voice_settings(kw):
    with pytest.raises(ValueError):
        speech.PiperSpeaker("p", "v", **kw)


# --- 4b: silent fallbacks (no piper, no faster-whisper) -------------------------------------------


@pytest.fixture
def fresh_log(monkeypatch):
    monkeypatch.setattr(speech, "_LOGGED", set())


def test_silent_speaker_and_no_transcriber():
    assert speech.SilentSpeaker().synthesize("hello") == b""
    assert speech.NoTranscriber().transcribe(b"\x00\x00", 16000) == ""


def test_make_speaker_silent_when_unset(fresh_log, caplog):
    from dragonos.config import VoiceConfig
    with caplog.at_level(logging.INFO, logger="dragonos.voice.speech"):
        s = speech.make_speaker(VoiceConfig())
        speech.make_speaker(VoiceConfig())
    assert isinstance(s, speech.SilentSpeaker)
    notes = [r for r in caplog.records if "silent" in r.getMessage()]
    assert len(notes) == 1 and "piper_binary" in notes[0].getMessage()  # the reason, logged once


def test_make_speaker_silent_when_binary_missing(fresh_log, tmp_path, caplog):
    from dragonos.config import VoiceConfig
    voice = tmp_path / "v.onnx"
    voice.write_bytes(b"x")
    with caplog.at_level(logging.INFO, logger="dragonos.voice.speech"):
        s = speech.make_speaker(VoiceConfig(piper_binary=str(tmp_path / "nope.exe"), piper_voice=str(voice)))
    assert isinstance(s, speech.SilentSpeaker)
    assert "not found" in caplog.text


def test_make_speaker_silent_when_tts_off(fresh_log, tmp_path):
    from dragonos.config import VoiceConfig
    exe, voice = tmp_path / "piper.exe", tmp_path / "v.onnx"
    exe.write_bytes(b"x")
    voice.write_bytes(b"x")
    assert isinstance(speech.make_speaker(VoiceConfig(tts=False, piper_binary=str(exe), piper_voice=str(voice))),
                      speech.SilentSpeaker)


def test_make_speaker_piper_when_both_exist(fresh_log, tmp_path):
    from dragonos.config import VoiceConfig
    exe, voice = tmp_path / "piper.exe", tmp_path / "v.onnx"
    exe.write_bytes(b"x")
    voice.write_bytes(b"x")
    s = speech.make_speaker(VoiceConfig(piper_binary=str(exe), piper_voice=str(voice), piper_speaker=2,
                                        voice_pitch=0.9, voice_tempo=1.1))
    assert isinstance(s, speech.PiperSpeaker)
    assert s._argv("o.wav")[:5] == [str(exe), "--model", str(voice), "--speaker", "2"]


def test_make_transcriber_none_without_faster_whisper(monkeypatch):
    from dragonos.config import VoiceConfig
    monkeypatch.setattr(speech.importlib.util, "find_spec", lambda name: None)
    assert isinstance(speech.make_transcriber(VoiceConfig(whisper_model="small")), speech.NoTranscriber)


def test_make_transcriber_none_without_a_model():
    from dragonos.config import VoiceConfig
    assert isinstance(speech.make_transcriber(VoiceConfig()), speech.NoTranscriber)


def test_make_transcriber_whisper_when_available(monkeypatch):
    from dragonos.config import VoiceConfig
    monkeypatch.setattr(speech.importlib.util, "find_spec", lambda name: object())
    sys.modules.pop("faster_whisper", None)
    t = speech.make_transcriber(VoiceConfig(whisper_model="small"))
    assert isinstance(t, speech.WhisperTranscriber) and t._model_name == "small"
    assert "faster_whisper" not in sys.modules  # still lazy


def test_whisper_none_is_no_transcriber(monkeypatch):
    from dragonos.config import VoiceConfig, _load_voice
    monkeypatch.setattr(speech.importlib.util, "find_spec", lambda name: object())   # installed: still off
    for model in ("none", "None", "NONE"):
        v = VoiceConfig(whisper_model=model)
        assert speech.audio_enabled(v) is False
        assert isinstance(speech.make_transcriber(v), speech.NoTranscriber)
    for model in ("", "small", "/models/whisper-small"):
        assert speech.audio_enabled(VoiceConfig(whisper_model=model)) is True
    assert _load_voice({"whisper_model": "None"}).whisper_model == "none"
