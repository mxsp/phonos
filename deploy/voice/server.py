#!/usr/bin/env python3
"""Phonos Voice: local speech output for Copilot, behind a small HTTP API.

Runs in its own container (``phonos-voice``), never inside the Phonos web
process.  Phonos talks to it with a shared token (``X-Phonos-Voice-Token``).

Engines (weights baked into the image, nothing is downloaded at runtime):

* **Kokoro-82M** (Apache-2.0, ONNX int8 via ``kokoro-onnx``): natural voices
  for English, Spanish, French, Italian, Brazilian Portuguese and Hindi.
* **Piper** (VITS, much lighter): German (Thorsten high / medium, CC0 data)
  and an English stand-in (LJ Speech medium, public-domain data).

Each language has a chain of voices, best first.  The first time a voice is
needed its engine is timed on a test sentence; a voice that synthesises slower
than ``MAX_RTF`` x real time is skipped in favour of the next one, so a laptop
CPU gets the fast Piper voice and a desktop/server CPU the natural one, without
any setting.  ``prefer=quality`` / ``speed`` forces either end.

API:

    GET  /health      200 {"ok": true} once the engines are importable, 503 before
    GET  /v1/voices   voices, the voice chosen per language, measured speeds
    POST /v1/warm     {lang, prefer?}  pick and load that language's voice now (Phonos sends it
                      when someone opens voice, so the speed test overlaps their question)
    POST /v1/speech   {text, voice?, lang?, rate?, prefer?}  ->  audio/wav (16-bit mono)

``prefer`` (auto / quality / speed) is the admin's Copilot voice setting; it
overrides ``PHONOS_VOICE_PREFER`` per request.

Standard library plus the two engines.  One synthesis runs at a time (each
engine already uses every core it is given); other requests wait.
"""

from __future__ import annotations

import hmac
import io
import json
import os
import re
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get("PHONOS_VOICE_TOKEN", "")
PORT = int(os.environ.get("PHONOS_VOICE_PORT", "8791"))
MODELS = os.environ.get("PHONOS_VOICE_MODELS", "/opt/phonos/models")
PREFER = (os.environ.get("PHONOS_VOICE_PREFER") or "auto").strip().lower()
try:
    MAX_RTF = float(os.environ.get("PHONOS_VOICE_MAX_RTF") or 0.7)
except ValueError:
    MAX_RTF = 0.7
MAX_CHARS = 3000
MAX_BODY = 64 * 1024
RATE_MIN, RATE_MAX = 0.5, 2.0

KOKORO_MODEL = "kokoro-v1.0.int8.onnx"
KOKORO_VOICES = "voices-v1.0.bin"

# Voice id -> (engine, engine language, readable name).  Kokoro's id prefix is its language
# (a/b = US/UK English, e = Spanish, f = French, h = Hindi, i = Italian, p = Brazilian Portuguese);
# Japanese and Mandarin need extra G2P packages and are left out.  Piper ids are the model file stems.
VOICES: dict[str, tuple[str, str, str]] = {
    "af_heart": ("kokoro", "en-us", "Heart (en-US, Kokoro)"),
    "af_bella": ("kokoro", "en-us", "Bella (en-US, Kokoro)"),
    "af_nicole": ("kokoro", "en-us", "Nicole (en-US, Kokoro)"),
    "am_michael": ("kokoro", "en-us", "Michael (en-US, Kokoro)"),
    "am_fenrir": ("kokoro", "en-us", "Fenrir (en-US, Kokoro)"),
    "bf_emma": ("kokoro", "en-gb", "Emma (en-GB, Kokoro)"),
    "bm_george": ("kokoro", "en-gb", "George (en-GB, Kokoro)"),
    "ef_dora": ("kokoro", "es", "Dora (es, Kokoro)"),
    "ff_siwis": ("kokoro", "fr-fr", "Siwis (fr, Kokoro)"),
    "if_sara": ("kokoro", "it", "Sara (it, Kokoro)"),
    "pf_dora": ("kokoro", "pt-br", "Dora (pt-BR, Kokoro)"),
    "hf_alpha": ("kokoro", "hi", "Alpha (hi, Kokoro)"),
    "en_US-ljspeech-medium": ("piper", "en", "LJ (en-US, Piper)"),
    "de_DE-thorsten-high": ("piper", "de", "Thorsten (de-DE, Piper high)"),
    "de_DE-thorsten-medium": ("piper", "de", "Thorsten (de-DE, Piper medium)"),
}
# Language key -> voices, best first; the last one is always acceptable.
CHAINS: dict[str, list[str]] = {
    "en-us": ["af_heart", "en_US-ljspeech-medium"],
    "en-gb": ["bf_emma", "en_US-ljspeech-medium"],
    "es": ["ef_dora"],
    "fr": ["ff_siwis"],
    "it": ["if_sara"],
    "pt": ["pf_dora"],
    "hi": ["hf_alpha"],
    "de": ["de_DE-thorsten-high", "de_DE-thorsten-medium"],
}
BRITISH = ("en-gb", "en-au", "en-nz", "en-ie", "en-za", "en-in")
SPEED_TEST = {  # about two seconds of speech: long enough to time, short enough not to delay the first answer
    "en": "This is a quick test of the speech output.",
    "de": "Dies ist ein kurzer Test der Sprachausgabe.",
}
# Languages prepared at start before /health turns ready (default none: Phonos asks for the user's
# language with /v1/warm when someone opens voice, so only the voice that is needed gets timed and loaded).
WARM = [k.strip() for k in (os.environ.get("PHONOS_VOICE_WARM") or "").split(",") if k.strip()]
_LANG_RE = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{2,8})*$")


class BadRequest(ValueError):
    pass


def language_key(lang: str = "") -> str:
    """BCP-47 tag (``de-DE``, ``en_GB``) -> a key of ``CHAINS``; anything unknown -> US English."""
    tag = (lang or "").strip().replace("_", "-").lower()
    if not tag or not _LANG_RE.match(tag):
        return "en-us"
    if tag.startswith(BRITISH):
        return "en-gb"
    base = tag.split("-")[0]
    if base == "en":
        return "en-us"
    return base if base in CHAINS else "en-us"


def clamp_rate(rate) -> float:
    try:
        value = float(rate if rate not in (None, "") else 1.0)
    except (TypeError, ValueError):
        return 1.0
    if value != value:  # NaN
        return 1.0
    return min(RATE_MAX, max(RATE_MIN, value))


def clean_text(text) -> str:
    clean = " ".join(str(text or "").split())
    if not clean:
        raise BadRequest("The text is empty.")
    return clean[:MAX_CHARS]


def wav_bytes(samples, sample_rate: int) -> bytes:
    """Float samples in [-1, 1] -> 16-bit mono WAV."""
    import numpy as np

    pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(int(sample_rate))
        out.writeframes(pcm.tobytes())
    return buf.getvalue()


def wav_seconds(data: bytes) -> float:
    with wave.open(io.BytesIO(data)) as r:
        return r.getnframes() / float(r.getframerate() or 1)


# --------------------------------------------------------------------------- engines
class Engines:
    """Loads engines on demand, times each once, and synthesises one request at a time."""

    def __init__(self, folder: str = MODELS, prefer: str = PREFER, max_rtf: float = MAX_RTF):
        self.folder = folder
        self.prefer = prefer if prefer in ("auto", "quality", "speed") else "auto"
        self.max_rtf = max_rtf
        self.kokoro = None
        self.piper: dict[str, object] = {}
        self.rtf: dict[str, float] = {}      # engine key ("kokoro" or a Piper voice id) -> real-time factor
        self.broken: dict[str, str] = {}     # engine key -> load error
        self.chosen: dict[str, str] = {}     # language key -> voice id
        self.ready = False
        self.error = ""
        self._lock = threading.RLock()

    # ---- loading and timing
    @staticmethod
    def engine_key(voice: str) -> str:
        return "kokoro" if VOICES[voice][0] == "kokoro" else voice

    def _load(self, voice: str):
        engine = VOICES[voice][0]
        if engine == "kokoro":
            if self.kokoro is None:
                from kokoro_onnx import Kokoro

                self.kokoro = Kokoro(os.path.join(self.folder, KOKORO_MODEL),
                                     os.path.join(self.folder, KOKORO_VOICES))
            return self.kokoro
        if voice not in self.piper:
            try:
                from piper_tts import PiperVoice
            except ImportError:  # piper-tts < 1.9
                from piper import PiperVoice
            self.piper[voice] = PiperVoice.load(os.path.join(self.folder, f"{voice}.onnx"))
        return self.piper[voice]

    def _unload(self, voice: str) -> None:
        if VOICES[voice][0] == "piper":
            self.piper.pop(voice, None)

    def _raw(self, text: str, voice: str, rate: float) -> bytes:
        engine, lang, _name = VOICES[voice]
        model = self._load(voice)
        if engine == "kokoro":
            samples, sample_rate = model.create(text, voice=voice, speed=rate, lang=lang)
            return wav_bytes(samples, sample_rate)
        try:
            from piper_tts import SynthesisConfig
        except ImportError:
            from piper import SynthesisConfig
        buf = io.BytesIO()
        with wave.open(buf, "wb") as out:
            # Piper stretches the sounds: smaller length_scale = faster, pitch stays.
            model.synthesize_wav(text, out, syn_config=SynthesisConfig(length_scale=1.0 / rate))
        return buf.getvalue()

    def measure(self, voice: str) -> float:
        """Real-time factor of ``voice``'s engine (seconds of work per second of audio), timed once."""
        key = self.engine_key(voice)
        with self._lock:
            if key in self.rtf:
                return self.rtf[key]
            if key in self.broken:
                return float("inf")
            sentence = SPEED_TEST["de" if VOICES[voice][1] == "de" else "en"]
            try:
                self._raw("Hello.", voice, 1.0)          # first run pays for graph setup
                started = time.monotonic()
                audio = self._raw(sentence, voice, 1.0)
                factor = (time.monotonic() - started) / max(wav_seconds(audio), 0.1)
            except Exception as exc:  # noqa: BLE001 - missing or damaged model
                self.broken[key] = str(exc)[:300]
                print(f"voice {voice}: unusable ({exc})", file=sys.stderr, flush=True)
                return float("inf")
            self.rtf[key] = round(factor, 3)
            print(f"voice {voice}: {factor:.2f} x real time", file=sys.stderr, flush=True)
            return self.rtf[key]

    def choose(self, lang: str = "", voice: str = "", prefer: str = "") -> str:
        """The requested voice if it exists, else from ``lang``'s chain: the best one (``quality``), the
        lightest (``speed``) or, for ``auto``, the best one this machine keeps up with."""
        if voice in VOICES:
            return voice
        key = language_key(lang)
        chain = CHAINS[key]
        prefer = prefer if prefer in ("auto", "quality", "speed") else self.prefer
        if prefer == "quality":
            return chain[0]
        if prefer == "speed":
            return chain[-1]
        with self._lock:
            if key in self.chosen:
                return self.chosen[key]
            pick = chain[-1]
            for candidate in chain[:-1]:
                if self.measure(candidate) <= self.max_rtf:
                    pick = candidate
                    break
                if self.engine_key(candidate) != "kokoro":
                    self._unload(candidate)  # too slow here: free its memory
            self.chosen[key] = pick
            return pick

    def warm(self, lang: str = "", prefer: str = "") -> str:
        """Pick and load ``lang``'s voice now, so its first sentence does not wait for the speed test."""
        voice = self.choose(lang, prefer=prefer)
        with self._lock:
            self._load(voice)
        return voice

    def start(self, languages: list[str] | None = None) -> None:
        """At container start: check the engines import, warm ``WARM``, then report ready."""
        try:
            import kokoro_onnx  # noqa: F401
            try:
                import piper_tts  # noqa: F401
            except ImportError:
                import piper  # noqa: F401
        except Exception as exc:  # noqa: BLE001 - reported by /health
            self.error = f"Speech engines are missing: {exc}"[:500]
            print(self.error, file=sys.stderr, flush=True)
            return
        for lang in WARM if languages is None else languages:
            try:
                self.warm(lang)
            except Exception as exc:  # noqa: BLE001 - that language falls back per request
                print(f"voice warm-up for {lang} failed: {exc}", file=sys.stderr, flush=True)
        self.ready = True

    def speak(self, text: str, voice: str, rate: float) -> bytes:
        with self._lock:
            return self._raw(text, voice, rate)

    def describe(self) -> dict:
        return {"prefer": self.prefer, "max_rtf": self.max_rtf, "chosen": dict(self.chosen),
                "rtf": dict(self.rtf), "broken": dict(self.broken),
                "voices": [{"id": k, "engine": v[0], "lang": v[1], "name": v[2]} for k, v in VOICES.items()]}


ENGINES = Engines()


# --------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "PhonosVoice/1"
    engines = ENGINES
    token = TOKEN

    def log_message(self, fmt, *args):  # one short line per request, never the text
        sys.stderr.write("%s\n" % (fmt % args))

    def _send(self, status: int, body: bytes, ctype: str = "application/json", extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: dict) -> None:
        self._send(status, json.dumps(data).encode("utf-8"))

    def _authorised(self) -> bool:
        given = self.headers.get("X-Phonos-Voice-Token", "")
        if self.token and hmac.compare_digest(given.encode(), self.token.encode()):
            return True
        self._json(401, {"ok": False, "error": "unauthorised"})
        return False

    def do_GET(self):  # noqa: N802 - http.server API
        if self.path == "/health":
            if self.engines.ready:
                self._json(200, {"ok": True})
            else:
                self._json(503, {"ok": False, "error": self.engines.error or "loading"})
            return
        if not self._authorised():
            return
        if self.path == "/v1/voices":
            self._json(200, {"ok": True, **self.engines.describe()})
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):  # noqa: N802 - http.server API
        if not self._authorised():
            return
        if self.path not in ("/v1/speech", "/v1/warm"):
            self._json(404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self._json(413, {"ok": False, "error": "request too large"})
            return
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise BadRequest("Send a JSON object.")
        except (ValueError, BadRequest) as exc:
            self._json(400, {"ok": False, "error": str(exc)[:300] or "bad request"})
            return
        if self.path == "/v1/warm":
            try:
                voice = self.engines.warm(str(payload.get("lang") or ""), str(payload.get("prefer") or ""))
            except Exception as exc:  # noqa: BLE001 - damaged model
                self._json(500, {"ok": False, "error": f"Warm-up failed: {exc}"[:500]})
                return
            self._json(200, {"ok": True, "voice": voice, "rtf": self.engines.rtf.get(Engines.engine_key(voice))})
            return
        try:
            text = clean_text(payload.get("text"))
            rate = clamp_rate(payload.get("rate"))
            voice = self.engines.choose(str(payload.get("lang") or ""), str(payload.get("voice") or ""),
                                        str(payload.get("prefer") or ""))
        except (ValueError, BadRequest) as exc:
            self._json(400, {"ok": False, "error": str(exc)[:300] or "bad request"})
            return
        try:
            audio = self.engines.speak(text, voice, rate)
        except Exception as exc:  # noqa: BLE001 - damaged model, memory
            self._json(500, {"ok": False, "error": f"Speech output failed: {exc}"[:500]})
            return
        if len(audio) <= 44:
            self._json(500, {"ok": False, "error": "Speech output produced no audio."})
            return
        self._send(200, audio, "audio/wav", {"X-Phonos-Voice": voice})


def main() -> None:
    if not TOKEN:
        print("PHONOS_VOICE_TOKEN is not set; refusing to start.", file=sys.stderr)
        sys.exit(2)
    threading.Thread(target=ENGINES.start, daemon=True, name="voice-start").start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print(f"Phonos Voice listening on :{PORT}", file=sys.stderr, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
