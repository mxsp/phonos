"""Copilot voice: local speech recognition / speech output ported from Gimel."""
from __future__ import annotations

import io
import wave

import numpy as np
import pytest

from phonos_app.agent import voice_stt, voice_tts
from tests.test_agent_lab import agent_client  # noqa: F401 - fixture


def _wav_bytes(seconds=0.5, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(b"\x00\x00" * int(seconds * rate))
    return buf.getvalue()


# ---------------------------------------------------------------- recognition
def test_sniff_accepts_only_known_containers():
    assert voice_stt.sniff(b"\x1a\x45\xdf\xa3rest") == "matroska"
    assert voice_stt.sniff(b"OggSxxxx") == "ogg"
    assert voice_stt.sniff(_wav_bytes()) == "wav"
    assert voice_stt.sniff(b"\x00\x00\x00\x18ftypisom") == "mp4"
    assert voice_stt.sniff(b"ID3\x04") == "mp3"
    assert voice_stt.sniff(b"MZ\x90\x00 not audio") == ""
    assert voice_stt.sniff(b"") == ""


def test_normalise_lifts_quiet_audio_but_never_lowers():
    quiet = np.full(1000, 0.01, dtype=np.float32)
    lifted, gain = voice_stt.normalise(quiet)
    assert gain > 1 and abs(float(np.max(lifted)) - voice_stt.NORM_TARGET_PEAK) < 1e-3
    loud = np.full(1000, 0.9, dtype=np.float32)
    same, gain = voice_stt.normalise(loud)
    assert gain == 1.0 and same is loud
    silence = np.zeros(1000, dtype=np.float32)
    assert voice_stt.normalise(silence)[1] == 1.0
    assert voice_stt.levels(silence)["peak_dbfs"] is None


def test_gate_is_single_and_released_by_transcribe_held():
    assert voice_stt.try_begin()
    assert not voice_stt.try_begin()          # busy -> HTTP 409
    with pytest.raises(voice_stt.TranscribeError) as err:
        voice_stt.transcribe_held(b"", "de")  # empty recording, gate released
    assert err.value.status == 422
    assert voice_stt.try_begin()
    voice_stt.end()


def test_oversized_recording_is_refused_and_gate_released():
    assert voice_stt.try_begin()
    with pytest.raises(voice_stt.TranscribeError) as err:
        voice_stt.transcribe_held(b"x" * (voice_stt.MAX_BYTES + 1), "de")
    assert err.value.status == 413
    assert voice_stt.try_begin()
    voice_stt.end()


# -------------------------------------------------------------- speech output
def _fake_voices(tmp_path, *names):
    for name in names:
        (tmp_path / f"{name}.onnx").write_bytes(b"x")
        (tmp_path / f"{name}.onnx.json").write_text("{}")


def test_voice_listing_and_default(tmp_path, monkeypatch):
    monkeypatch.setenv("PHONOS_VOICE_PIPER_DIR", str(tmp_path))
    monkeypatch.setattr(voice_tts, "PIPER_DEFAULT", "en_US-lessac-medium")
    assert voice_tts.voices() == {}
    _fake_voices(tmp_path, "de_DE-thorsten-medium", "en_US-lessac-medium")
    (tmp_path / "orphan.onnx").write_bytes(b"x")  # no .json -> ignored
    found = voice_tts.voices()
    assert set(found) == {"de_DE-thorsten-medium", "en_US-lessac-medium"}
    assert voice_tts.default_voice() == "en_US-lessac-medium"
    assert voice_tts.default_voice("en-GB") == "en_US-lessac-medium"
    assert voice_tts.default_voice("de-DE") == "de_DE-thorsten-medium"   # language beats the default
    assert voice_tts.default_voice("fr-FR") == "en_US-lessac-medium"     # no match -> configured default
    monkeypatch.setattr(voice_tts, "PIPER_DEFAULT", "missing")
    assert voice_tts.default_voice("de-DE") == "de_DE-thorsten-medium"


def test_synthesize_without_piper_or_voice_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("PHONOS_VOICE_PIPER_DIR", str(tmp_path))
    with pytest.raises(voice_tts.SpeechUnavailable):
        voice_tts.synthesize("   ")
    monkeypatch.setattr(voice_tts, "_piper_installed", lambda: False)
    with pytest.raises(voice_tts.SpeechUnavailable):
        voice_tts.synthesize("hello")
    monkeypatch.setattr(voice_tts, "_piper_installed", lambda: True)
    with pytest.raises(voice_tts.SpeechUnavailable):  # installed but no voice file
        voice_tts.synthesize("hello")


def test_synthesize_clamps_rate_and_rejects_unknown_voice(tmp_path, monkeypatch):
    monkeypatch.setenv("PHONOS_VOICE_PIPER_DIR", str(tmp_path))
    _fake_voices(tmp_path, "en_US-lessac-medium")
    monkeypatch.setattr(voice_tts, "_piper_installed", lambda: True)
    seen = {}

    def fake_wav(text, name, rate):
        seen.update(text=text, name=name, rate=rate)
        return b"R" * 100

    monkeypatch.setattr(voice_tts, "_wav", fake_wav)
    assert voice_tts.synthesize("a  b\n c", voice="../../etc/passwd", rate=9) == b"R" * 100
    assert seen == {"text": "a b c", "name": "en_US-lessac-medium", "rate": voice_tts.RATE_MAX}
    voice_tts.synthesize("x", rate="junk")
    assert seen["rate"] == 1.0


# --------------------------------------------------------------------- routes
def test_voice_routes(agent_client, monkeypatch, tmp_path):  # noqa: F811
    client, _, _ = agent_client
    monkeypatch.setenv("PHONOS_VOICE_PIPER_DIR", str(tmp_path))

    info = client.get("/api/agent/voice").get_json()
    assert info["status"] == "success" and "stt_available" in info and info["voices"] == []

    # wrong type
    assert client.post("/api/agent/transcribe", data=b"x", content_type="text/plain").status_code == 415
    # no faster-whisper in this environment -> 503 and the page falls back to the browser
    monkeypatch.setattr(voice_stt, "available", lambda: False)
    assert client.post("/api/agent/transcribe", data=_wav_bytes(), content_type="audio/wav").status_code == 503

    # available + fake engine
    monkeypatch.setattr(voice_stt, "available", lambda: True)
    monkeypatch.setattr(voice_stt, "_run", lambda data, lang: {"text": "hello phonos", "language": lang})
    ok = client.post("/api/agent/transcribe?language=en", data=_wav_bytes(), content_type="audio/wav")
    assert ok.status_code == 200 and ok.get_json()["text"] == "hello phonos"
    assert voice_stt.try_begin()  # gate was released after the request
    voice_stt.end()

    # busy -> 409 with Retry-After
    assert voice_stt.try_begin()
    busy = client.post("/api/agent/transcribe", data=_wav_bytes(), content_type="audio/wav")
    voice_stt.end()
    assert busy.status_code == 409 and busy.headers["Retry-After"] == "3"

    # speech: unavailable -> 503, then fake audio -> WAV
    assert client.post("/api/agent/speech", json={"text": "hi"}).status_code == 503
    monkeypatch.setattr(voice_tts, "synthesize", lambda *a, **k: _wav_bytes(0.1))
    spoken = client.post("/api/agent/speech", json={"text": "hi"})
    assert spoken.status_code == 200 and spoken.mimetype == "audio/wav" and spoken.data[:4] == b"RIFF"
