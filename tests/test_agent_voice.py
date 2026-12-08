"""Copilot voice: local speech recognition / speech output ported from Gimel, and the
Phonos Voice sidecar (deploy/voice, helpers/voice_container.py)."""
from __future__ import annotations

import http.client
import importlib.util
import io
import json
import pathlib
import re
import threading
import types
import urllib.error
import urllib.request
import wave
from http.server import ThreadingHTTPServer

import numpy as np
import pytest

from phonos_app.agent import voice_stt, voice_tts
from phonos_app.helpers import voice_container as vc
from tests.test_agent_lab import agent_client  # noqa: F401 - fixture

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _no_sidecar(monkeypatch):
    """Tests never reach a real Phonos Voice container (Docker may be running here)."""
    monkeypatch.setattr(voice_tts, "sidecar_prepared", lambda: False)
    monkeypatch.delenv("PHONOS_VOICE_TTS_URL", raising=False)
    monkeypatch.delenv("PHONOS_VOICE_TTS_TOKEN", raising=False)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
    assert info["tts_available"] is False and info["voice_quality"] == "auto"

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


# ------------------------------------------------------- Phonos Voice sidecar
def _server():
    return _load("phonos_voice_server", ROOT / "deploy" / "voice" / "server.py")


def _fake_engines(mod, speeds, **kwargs):
    """Engines whose synthesis takes ``speeds[engine]`` x the audio length on a fake clock."""

    class Fake(mod.Engines):
        def __init__(self):
            super().__init__(folder="/nonexistent", **kwargs)
            self.clock = 0.0
            self.calls = []

        def _load(self, voice):
            speed = speeds.get(self.engine_key(voice), 0.1)
            if isinstance(speed, Exception):
                raise speed
            return object()

        def _raw(self, text, voice, rate):
            self._load(voice)
            seconds = 0.08 * len(text) / rate
            self.clock += seconds * speeds.get(self.engine_key(voice), 0.1)
            self.calls.append((text, voice, rate))
            return _wav_bytes(seconds)

    engines = Fake()
    mod.time = types.SimpleNamespace(monotonic=lambda: engines.clock)
    return engines


def test_sidecar_language_keys():
    mod = _server()
    assert mod.language_key("de-DE") == "de" and mod.language_key("de_AT") == "de"
    assert mod.language_key("en-GB") == "en-gb" and mod.language_key("en-AU") == "en-gb"
    assert mod.language_key("en") == "en-us" and mod.language_key("en-US") == "en-us"
    assert mod.language_key("pt-BR") == "pt" and mod.language_key("fr-CA") == "fr"
    assert mod.language_key("xx-YY") == "en-us" and mod.language_key("../../x") == "en-us"
    assert mod.language_key("") == "en-us"
    assert set(v for chain in mod.CHAINS.values() for v in chain) <= set(mod.VOICES)


def test_sidecar_picks_the_natural_voice_only_where_it_keeps_up():
    mod = _server()
    fast = _fake_engines(mod, {"kokoro": 0.3, "de_DE-thorsten-high": 0.4})
    assert fast.choose("en-US") == "af_heart" and fast.choose("en-GB") == "bf_emma"
    assert fast.choose("de-DE") == "de_DE-thorsten-high"
    measured = len(fast.calls)
    assert fast.choose("en-US") == "af_heart" and len(fast.calls) == measured  # timed once, then cached

    slow = _fake_engines(mod, {"kokoro": 1.4, "de_DE-thorsten-high": 0.9})
    assert slow.choose("en-US") == "en_US-ljspeech-medium"
    assert slow.choose("de-DE") == "de_DE-thorsten-medium"
    assert slow.choose("fr-FR") == "ff_siwis"                     # the only French voice, slow or not
    assert slow.choose("de-DE", voice="de_DE-thorsten-high") == "de_DE-thorsten-high"  # explicit wins
    assert slow.rtf["kokoro"] == pytest.approx(1.4, abs=0.01)

    # the admin setting overrides the measurement, without timing anything
    fresh = _fake_engines(mod, {"kokoro": 5.0})
    assert fresh.choose("en-US", prefer="quality") == "af_heart"
    assert fresh.choose("de-DE", prefer="speed") == "de_DE-thorsten-medium"
    assert fresh.calls == []

    broken = _fake_engines(mod, {"kokoro": RuntimeError("damaged model")})
    assert broken.choose("en-US") == "en_US-ljspeech-medium" and "kokoro" in broken.broken


def _serve(mod, engines, token="tok"):
    handler = type("H", (mod.Handler,), {"engines": engines, "token": token})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _call(url, body=None, token="tok", raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    request = urllib.request.Request(url, data=data, headers={"X-Phonos-Voice-Token": token} if token else {})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_sidecar_http_api_and_phonos_client(monkeypatch):
    mod = _server()
    engines = _fake_engines(mod, {"kokoro": 0.2, "de_DE-thorsten-high": 0.3})
    server, base = _serve(mod, engines)
    try:
        assert _call(base + "/health", token="")[0] == 503            # engines not checked yet
        engines.ready = True
        assert _call(base + "/health", token="")[0] == 200
        assert _call(base + "/v1/voices", token="")[0] == 401
        assert _call(base + "/v1/voices", token="wrong")[0] == 401
        assert _call(base + "/v1/speech", {"text": "   "})[0] == 400
        assert _call(base + "/v1/speech", raw=b"[1, 2]")[0] == 400
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        conn.putrequest("POST", "/v1/speech")
        conn.putheader("X-Phonos-Voice-Token", "tok")
        conn.putheader("Content-Length", str(mod.MAX_BODY + 1))   # refused before any body is read
        conn.endheaders()
        assert conn.getresponse().status == 413
        conn.close()
        assert _call(base + "/v1/nothing", {})[0] == 404
        status, body = _call(base + "/v1/warm", {"lang": "de-DE"})
        assert status == 200 and json.loads(body)["voice"] == "de_DE-thorsten-high"

        # Phonos -> sidecar, as configured for an external service
        monkeypatch.setenv("PHONOS_VOICE_TTS_URL", base)
        monkeypatch.setenv("PHONOS_VOICE_TTS_TOKEN", "tok")
        monkeypatch.setattr(voice_tts, "sidecar_prepared", lambda: True)
        audio = voice_tts.synthesize("Hallo \n Welt", language="de-DE", prefer="speed")
        assert audio[:4] == b"RIFF" and engines.calls[-1] == ("Hallo Welt", "de_DE-thorsten-medium", 1.0)
        voice_tts.synthesize("Hello", rate=9, language="en-US")
        assert engines.calls[-1] == ("Hello", "af_heart", voice_tts.RATE_MAX)
        voice_tts.synthesize("Hello", voice="../../etc/passwd")      # unsafe name never reaches the sidecar
        assert engines.calls[-1][1] == "af_heart"

        warmed = []
        monkeypatch.setattr(vc, "warm_in_background", lambda lang, prefer="auto": warmed.append((lang, prefer)))
        info = voice_tts.info("de-DE", "quality")
        assert info["tts_available"] and info["tts_engine"] == "phonos-voice"
        assert {"id": "af_heart", "name": "Heart (en-US, Kokoro)"} in info["voices"]
        assert info["tts_chosen"]["de"] == "de_DE-thorsten-high" and warmed == [("de-DE", "quality")]

        monkeypatch.setenv("PHONOS_VOICE_TTS_TOKEN", "wrong")
        with pytest.raises(voice_tts.SpeechUnavailable, match="401"):
            voice_tts.synthesize("Hello")
    finally:
        server.shutdown()
        server.server_close()


def test_sidecar_failure_falls_back_to_piper_in_process(monkeypatch, tmp_path):
    monkeypatch.setattr(voice_tts, "sidecar_prepared", lambda: True)

    def down(*_a, **_k):
        raise voice_tts.SpeechUnavailable("The voice service is not reachable")

    monkeypatch.setattr(voice_tts, "_sidecar_wav", down)
    monkeypatch.setenv("PHONOS_VOICE_PIPER_DIR", str(tmp_path))
    with pytest.raises(voice_tts.SpeechUnavailable, match="not reachable"):
        voice_tts.synthesize("hello")                     # nothing local either: the sidecar's reason
    _fake_voices(tmp_path, "en_US-lessac-medium")
    monkeypatch.setattr(voice_tts, "_piper_installed", lambda: True)
    monkeypatch.setattr(voice_tts, "_wav", lambda text, name, rate: b"L" * 100)
    assert voice_tts.synthesize("hello") == b"L" * 100


def test_managed_voice_container_is_locked_down():
    body = vc.create_body("phonos/voice:x", "tok")
    hc = body["HostConfig"]
    assert hc["NetworkMode"] == vc.NETWORK != "host"
    assert hc["PortBindings"][f"{vc.INNER_PORT}/tcp"][0]["HostIp"] == "127.0.0.1"
    assert hc["CapDrop"] == ["ALL"] and "no-new-privileges:true" in hc["SecurityOpt"]
    assert hc["ReadonlyRootfs"] is True and hc["Privileged"] is False
    assert hc["Memory"] == hc["MemorySwap"] > 0 and hc["PidsLimit"] > 0
    assert hc["RestartPolicy"] == {"Name": "no"}
    assert "exec" in hc["Tmpfs"]["/tmp"].split(",")       # phonemizer loads espeak-ng from a temp copy
    assert body["Labels"] == {vc.LABEL: "1"} and "PHONOS_VOICE_TOKEN=tok" in body["Env"]


def test_voice_image_is_built_only_when_an_admin_asks(monkeypatch):
    monkeypatch.setattr(vc.cm, "_image_present", lambda image: False)
    monkeypatch.setattr(vc, "_building", {"thread": None, "error": "", "image": ""})
    built = []
    monkeypatch.setattr(vc, "_build", lambda image: built.append(image))
    with pytest.raises(vc.VoiceNotPrepared, match="Prepare voice"):
        vc.ensure_image()
    with pytest.raises(vc.VoiceNotPrepared):
        vc.ensure()
    assert vc.prepared() is False and built == []
    assert vc.prepare()["state"] == "building"
    vc._building["thread"].join(5)
    assert built == [vc.image_ref()]
    monkeypatch.setenv("PHONOS_VOICE_TTS_URL", "http://voice.lan:8791/")
    assert vc.prepared() is True and vc.prepare() == {"state": "external"}
    assert vc.ensure() == ("http://voice.lan:8791", "")


def test_voice_recipe_pins_packages_and_model_checksums():
    fetch = _load("phonos_voice_fetch", ROOT / "deploy" / "voice" / "fetch_models.py")
    mod = _server()
    names = set()
    for url, sha in fetch.FILES:
        assert url.startswith("https://") and re.fullmatch(r"[0-9a-f]{64}", sha), url
        names.add(url.rsplit("/", 1)[-1])
    assert {mod.KOKORO_MODEL, mod.KOKORO_VOICES} <= names
    for voice, (engine, _lang, _name) in mod.VOICES.items():
        if engine == "piper":
            assert {f"{voice}.onnx", f"{voice}.onnx.json"} <= names, voice
    dockerfile = (ROOT / "deploy" / "voice" / "Dockerfile").read_text()
    for package in ("kokoro-onnx==", "piper-tts==", "onnxruntime=="):
        assert package in dockerfile
    assert "USER " in dockerfile and "USER root" not in dockerfile


def test_voice_setting_runtime_and_routes(agent_client, monkeypatch):  # noqa: F811
    client, _, _ = agent_client
    status = client.get("/api/agent/runtime/status").get_json()
    assert "voice" in status
    monkeypatch.setattr(vc, "prepare", lambda: {"state": "building", "image": "phonos/voice:x"})
    prepared = client.post("/api/agent/runtime/voice/prepare", json={})
    assert prepared.status_code == 200 and prepared.get_json()["state"] == "building"

    assert client.put("/api/agent/settings", json={"voice_quality": "loud"}).status_code >= 400
    saved = client.put("/api/agent/settings", json={"voice_quality": "quality"})
    assert saved.status_code == 200 and saved.get_json()["settings"]["voice_quality"] == "quality"
    seen = {}

    def fake(text, voice, rate, lang, prefer):
        seen.update(text=text, lang=lang, prefer=prefer)
        return _wav_bytes(0.1)

    monkeypatch.setattr(voice_tts, "synthesize", fake)
    spoken = client.post("/api/agent/speech", json={"text": "hi", "lang": "de-DE"})
    assert spoken.status_code == 200 and seen == {"text": "hi", "lang": "de-DE", "prefer": "quality"}
    assert client.get("/api/agent/voice").get_json()["voice_quality"] == "quality"
