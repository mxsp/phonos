"""Speech output for Copilot — local Piper, nothing leaves the machine.

Ported from Gimel's ``agentlab/speech.py`` (local backend only; Gimel's opt-in
Microsoft ``edge-tts`` path is left out because it sends the answer text to a
third party).  Voices are ``<name>.onnx`` + ``<name>.onnx.json`` files in
``PHONOS_VOICE_PIPER_DIR`` (default ``~/.local/share/phonos/piper-voices``).
When Piper or a voice is missing, the endpoint answers 503 and the browser
speaks with its own local voice instead.
"""

from __future__ import annotations

import io
import os
import re
import threading
import wave
from pathlib import Path

PIPER_DEFAULT = os.environ.get("PHONOS_VOICE_PIPER_VOICE", "en_US-lessac-medium")
MAX_CHARS = 3000
RATE_MIN, RATE_MAX = 0.8, 1.4
_VOICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,80}$")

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


def available() -> bool:
    return _piper_installed() and bool(voices())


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


def synthesize(text: str, voice: str = "", rate: float = 1.0, language: str = "") -> bytes:
    """Speak ``text`` as WAV.  ``voice`` is checked against the installed list and
    ``rate`` (1 = normal) is limited to 0.8-1.4."""
    clean = _clean(text)
    try:
        rate = min(RATE_MAX, max(RATE_MIN, float(rate or 1.0)))
    except (TypeError, ValueError):
        rate = 1.0
    if not _piper_installed():
        raise SpeechUnavailable('Local speech output is not installed. Run `pip install -e ".[voice]"`.')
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
