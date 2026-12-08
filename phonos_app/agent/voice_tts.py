"""Speech output for Copilot — open-source voice models on this server, nothing leaves the machine.

Two backends, tried in this order:

* **Phonos Voice** (``helpers/voice_container.py``, ``deploy/voice``): Kokoro-82M
  and Piper in a sidecar container that an admin prepares once (Copilot →
  Settings → Prepare voice).  Works wherever Docker does, including Alpine/musl
  and very new Pythons, for which onnxruntime publishes no wheels.  It picks
  the natural Kokoro voice only where the CPU keeps up, else a Piper voice.
* **Piper in this process** (optional ``[voice]`` extra): voices are
  ``<name>.onnx`` + ``<name>.onnx.json`` files in ``PHONOS_VOICE_PIPER_DIR``
  (default ``~/.local/share/phonos/piper-voices``).

Ported from Gimel's ``agentlab/speech.py`` (local backends only; Gimel's opt-in
Microsoft ``edge-tts`` path is left out because it sends the answer text to a
third party).  When neither backend is there, the endpoint answers 503 and the
browser speaks with its own voice instead.
"""

from __future__ import annotations

import io
import json
import os
import re
import threading
import urllib.error
import urllib.request
import wave
from pathlib import Path

PIPER_DEFAULT = os.environ.get("PHONOS_VOICE_PIPER_VOICE", "en_US-lessac-medium")
MAX_CHARS = 3000
RATE_MIN, RATE_MAX = 0.8, 1.4
SIDECAR_TIMEOUT_S = 180
MAX_AUDIO_BYTES = 32 * 1024 * 1024
NOT_SET_UP = ("Local speech output is not set up. An admin prepares it once in Copilot → Settings → "
              "Harness & tool calling → Prepare voice.")
_VOICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,80}$")
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_cache: dict[str, object] = {}
_cache_lock = threading.Lock()
# At most two syntheses at once; waiters hold no more than a green thread.
_slots = threading.BoundedSemaphore(2)


class SpeechUnavailable(RuntimeError):
    """No server TTS; the caller falls back to the browser voice."""


def piper_dir() -> Path:
    raw = os.environ.get("PHONOS_VOICE_PIPER_DIR", "")
    return Path(raw).expanduser() if raw else Path.home() / ".local/share/phonos/piper-voices"


def _piper_installed() -> bool:
    try:
        import piper  # noqa: F401
    except ImportError:
        return False
    return True


def voices() -> dict[str, str]:
    """Installed voices: file stem -> readable name."""
    folder = piper_dir()
    if not folder.is_dir():
        return {}
    out: dict[str, str] = {}
    for model in sorted(folder.glob("*.onnx")):
        if not model.with_suffix(".onnx.json").exists():
            continue
        name = model.stem  # e.g. de_DE-thorsten-medium
        parts = name.split("-")
        speaker = parts[1].replace("_", " ").title() if len(parts) > 1 else name
        quality = parts[2] if len(parts) > 2 else ""
        out[name] = f"{speaker} ({parts[0]}, {quality}, local)" if quality else f"{speaker} (local)"
    return out


def default_voice(language: str = "") -> str:
    """Voice for ``language`` (e.g. ``de-DE``): the configured one if it matches,
    else any installed voice of that language, else the configured one, else any."""
    found = voices()
    prefix = (language or "").split("-")[0].split("_")[0].lower()
    if prefix:
        if PIPER_DEFAULT in found and PIPER_DEFAULT.lower().startswith(prefix + "_"):
            return PIPER_DEFAULT
        for name in found:
            if name.lower().startswith(prefix + "_"):
                return name
    if PIPER_DEFAULT in found:
        return PIPER_DEFAULT
    return next(iter(found), "")


def sidecar_prepared() -> bool:
    """The Phonos Voice sidecar is external or its image is built (it starts on first use)."""
    try:
        from ..helpers import voice_container as vc

        return vc.prepared()
    except Exception:  # noqa: BLE001 - Docker missing
        return False


def local_available() -> bool:
    return _piper_installed() and bool(voices())


def available() -> bool:
    return sidecar_prepared() or local_available()


def info(language: str = "", prefer: str = "auto") -> dict:
    """Speech-output part of ``GET /api/agent/voice``.  Asking means someone is about to use voice, so a
    prepared sidecar is started in the background (its model load then overlaps the user's question)."""
    if sidecar_prepared():
        from ..helpers import voice_container as vc

        vc.warm_in_background(language, prefer)
        desc = vc.describe()
        return {"tts_available": True, "tts_engine": "phonos-voice", "default_voice": "",
                "voices": [{"id": v.get("id"), "name": v.get("name")} for v in desc.get("voices") or []],
                "tts_chosen": desc.get("chosen") or {}, "tts_speed": desc.get("rtf") or {}}
    local = local_available()
    return {"tts_available": local, "tts_engine": "piper" if local else "",
            "default_voice": default_voice(language),
            "voices": [{"id": k, "name": v} for k, v in voices().items()]}


def _clean(text: str) -> str:
    clean = " ".join(text.split())
    if not clean:
        raise SpeechUnavailable("The text is empty.")
    return clean[:MAX_CHARS]


def _voice(name: str):
    with _cache_lock:
        voice = _cache.get(name)
        if voice is None:
            from piper import PiperVoice

            voice = PiperVoice.load(str(piper_dir() / f"{name}.onnx"))
            _cache[name] = voice
        return voice


def _wav(text: str, name: str, rate: float) -> bytes:
    voice = _voice(name)
    buf = io.BytesIO()
    config = None
    if abs(rate - 1.0) > 0.01:
        from piper import SynthesisConfig

        # Piper stretches the sounds: smaller length_scale = faster, pitch stays.
        config = SynthesisConfig(length_scale=1.0 / rate)
    with wave.open(buf, "wb") as out:
        voice.synthesize_wav(text, out, syn_config=config)  # type: ignore[attr-defined]
    return buf.getvalue()


def _sidecar_wav(text: str, voice: str, rate: float, language: str, prefer: str = "auto") -> bytes:
    from ..helpers import voice_container as vc

    try:
        base, token = vc.ensure()
    except vc.VoicePreparing as exc:
        raise SpeechUnavailable(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - Docker down, port taken
        raise SpeechUnavailable(f"The voice service could not be started: {exc}") from exc
    body = {"text": text, "rate": rate, "lang": language, "prefer": prefer}
    if voice and _VOICE_RE.match(voice):
        body["voice"] = voice
    request = urllib.request.Request(
        f"{base}/v1/speech", data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "X-Phonos-Voice-Token": token})
    try:
        with _NO_PROXY.open(request, timeout=SIDECAR_TIMEOUT_S) as response:
            audio = response.read(MAX_AUDIO_BYTES + 1)
    except urllib.error.HTTPError as exc:
        try:
            detail = str(json.loads(exc.read(65536) or b"{}").get("error") or "")
        except ValueError:
            detail = ""
        raise SpeechUnavailable(f"The voice service answered HTTP {exc.code}. {detail}".strip()) from exc
    except (OSError, ValueError) as exc:
        raise SpeechUnavailable(f"The voice service is not reachable: {exc}") from exc
    if len(audio) > MAX_AUDIO_BYTES or audio[:4] != b"RIFF" or len(audio) <= 44:
        raise SpeechUnavailable("The voice service sent no usable audio.")
    return audio


def synthesize(text: str, voice: str = "", rate: float = 1.0, language: str = "", prefer: str = "auto") -> bytes:
    """Speak ``text`` as WAV, with the Phonos Voice sidecar if it is prepared, else Piper in this process.
    ``voice`` is checked against the installed list, ``rate`` (1 = normal) is limited to 0.8-1.4 and
    ``prefer`` is the Copilot voice setting (auto / quality / speed) for the sidecar."""
    clean = _clean(text)
    try:
        rate = min(RATE_MAX, max(RATE_MIN, float(rate or 1.0)))
    except (TypeError, ValueError):
        rate = 1.0
    if sidecar_prepared():
        try:
            with _slots:
                return _sidecar_wav(clean, voice, rate, language, prefer)
        except SpeechUnavailable:
            if not local_available():
                raise
    if not _piper_installed():
        raise SpeechUnavailable(NOT_SET_UP)
    found = voices()
    chosen = voice if voice in found else default_voice(language)
    if not chosen:
        raise SpeechUnavailable(
            f"No Piper voice in {piper_dir()}. Add one with "
            "`python -m piper.download_voices --download-dir <folder> en_US-lessac-medium`."
        )
    with _slots:
        try:
            audio = _wav(clean, chosen, rate)
        except Exception as exc:  # noqa: BLE001 - damaged voice, memory
            raise SpeechUnavailable(f"Local speech output failed: {exc}") from exc
    if len(audio) <= 44:
        raise SpeechUnavailable("Speech output produced no audio.")
    return audio
