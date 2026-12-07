"""Speech recognition on this server (faster-whisper, CPU).

Ported from Gimel's ``agentlab/transcribe.py``.  The microphone audio never
leaves the machine: no browser speech service, no cloud provider.  The model is
loaded on first use (one-time download to the Hugging Face cache) and shared by
all requests.

The one process is protected on purpose:

- **Container from the first bytes**, not the Content-Type: WebM/Matroska, OGG,
  MP4, WAV, MP3.  Only these demuxers and the codecs in ``CODECS`` reach FFmpeg,
  exactly one audio track, one decoder thread.
- **Bounded decoding**: a tiny file can hold hours of audio (1.5 MB of Opus
  silence is 6000 s).  The decoder stops at ``MAX_SECONDS`` and answers 413.
- **One recognition at a time, no queue**: :func:`try_begin` takes the gate
  without blocking (else 409); the worker releases it only when it is really
  done, even if the client is long gone.

The packages are optional (``pip install -e ".[voice]"``).  Without them
:func:`available` is False and the endpoint answers 503, so the browser falls
back to its own speech recognition.
"""

from __future__ import annotations

import io
import math
import os
import threading
import time

MODEL_NAME = os.environ.get("PHONOS_VOICE_STT_MODEL", "small")
CPU_THREADS = int(os.environ.get("PHONOS_VOICE_STT_THREADS", "4") or 4)
MAX_BYTES = 10 * 1024 * 1024
MAX_SECONDS = 120.0
RATE = 16000
LANGUAGES = {"de", "en", "auto"}
CODECS = {"opus", "vorbis", "aac", "mp3", "mp3float", "pcm_s16le", "pcm_f32le"}

# Quiet recordings are lifted (Whisper copes with -50 dBFS but is better at full
# level): never lowered, at most +40 dB, target peak -6 dBFS.
NORM_TARGET_PEAK = 0.5
NORM_MAX_GAIN = 100.0

_model = None
_model_lock = threading.Lock()
_gate = threading.Lock()


class TranscribeError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def available() -> bool:
    try:
        import av  # noqa: F401
        import faster_whisper  # noqa: F401
    except ImportError:
        return False
    return True


def loaded() -> bool:
    return _model is not None


def try_begin() -> bool:
    """Reserve the single recognition slot; False means busy (HTTP 409)."""
    return _gate.acquire(blocking=False)


def end() -> None:
    _gate.release()


def _get_model():
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise TranscribeError(
                    503, 'Speech recognition is not installed. Run `pip install -e ".[voice]"`.'
                ) from exc
            _model = WhisperModel(MODEL_NAME, device="cpu", compute_type="int8", cpu_threads=CPU_THREADS)
    return _model


def warm_up() -> None:
    """Load the model in the background so the first question does not wait."""
    if not available():
        return

    def _load() -> None:
        try:
            _get_model()
        except Exception:  # noqa: BLE001 - retried by the first real request
            pass

    threading.Thread(target=_load, name="voice-stt-warmup", daemon=True).start()


def sniff(data: bytes) -> str:
    """Container from the first bytes; empty means not an allowed format."""
    head = data[:16]
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "matroska"  # WebM too
    if head.startswith(b"OggS"):
        return "ogg"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "wav"
    if head[4:8] == b"ftyp":
        return "mp4"
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "mp3"
    return ""


def _decode(data: bytes):
    """Browser audio -> 16 kHz mono float32, at most ``MAX_SECONDS``."""
    import av
    import numpy as np
    from av.audio.resampler import AudioResampler

    fmt = sniff(data)
    if not fmt:
        raise TranscribeError(422, "The recording could not be read (unknown format).")
    limit = int(MAX_SECONDS * RATE)
    too_long = TranscribeError(413, f"The recording is longer than {int(MAX_SECONDS)} seconds.")
    try:
        container = av.open(io.BytesIO(data), mode="r", format=fmt, metadata_errors="ignore")
    except Exception as exc:  # noqa: BLE001 - broken file
        raise TranscribeError(422, "The recording could not be read.") from exc
    try:
        audio_streams = list(container.streams.audio)
        if len(audio_streams) != 1 or len(container.streams) != 1:
            raise TranscribeError(422, "The recording must hold exactly one audio track and nothing else.")
        stream = audio_streams[0]
        if stream.codec_context.name not in CODECS:
            raise TranscribeError(422, "This audio format is not accepted.")
        stream.codec_context.thread_count = 1
        if container.duration and container.duration / 1_000_000 > MAX_SECONDS + 1:
            raise too_long
        resampler = AudioResampler(format="s16", layout="mono", rate=RATE)
        parts: list = []
        total = 0

        def take(frames) -> None:
            nonlocal total
            for out in frames:
                arr = out.to_ndarray().reshape(-1)
                total += arr.shape[0]
                if total > limit:
                    raise too_long
                parts.append(arr)

        try:
            for frame in container.decode(stream):
                take(resampler.resample(frame))
            take(resampler.resample(None))
        except TranscribeError:
            raise
        except Exception as exc:  # noqa: BLE001 - error mid-stream
            if not parts:
                raise TranscribeError(422, "The recording could not be read.") from exc
            # Truncated tail (recording cut off): what was read is enough.
    finally:
        container.close()

    audio = (np.concatenate(parts).astype(np.float32) / 32768.0) if parts else np.zeros(0, np.float32)
    seconds = len(audio) / RATE
    if seconds < 0.2:
        raise TranscribeError(422, "The recording is too short.")
    return audio, seconds


def _db(x: float) -> float | None:
    return round(20 * math.log10(x), 1) if x > 0 else None


def levels(audio) -> dict:
    """Peak and RMS of the recording in dBFS (``None`` = digital silence)."""
    import numpy as np

    if audio.size == 0:
        return {"peak_dbfs": None, "rms_dbfs": None}
    peak = float(np.max(np.abs(audio)))
    rms = float(np.sqrt(np.mean(np.square(audio, dtype=np.float64))))
    return {"peak_dbfs": _db(peak), "rms_dbfs": _db(rms)}


def normalise(audio):
    """Lift to ``NORM_TARGET_PEAK``; never lower, at most ``NORM_MAX_GAIN``."""
    import numpy as np

    if audio.size == 0:
        return audio, 1.0
    peak = float(np.max(np.abs(audio)))
    if peak <= 0 or peak >= NORM_TARGET_PEAK:
        return audio, 1.0
    gain = min(NORM_TARGET_PEAK / peak, NORM_MAX_GAIN)
    return (audio * gain).astype(np.float32), gain


def _run(data: bytes, language: str) -> dict:
    started = time.monotonic()
    audio, seconds = _decode(data)
    measured = levels(audio)
    audio, gain = normalise(audio)
    model = _get_model()
    segments, info = model.transcribe(
        audio,
        language=None if language == "auto" else language,
        beam_size=1,
        vad_filter=True,
        condition_on_previous_text=False,
    )
    parts = [seg.text.strip() for seg in segments if seg.text.strip()]
    after_vad = getattr(info, "duration_after_vad", None)
    return {
        "text": " ".join(parts).strip(),
        "language": info.language,
        "audio_seconds": round(seconds, 2),
        # What the server's VAD saw as speech and how loud it arrived, so the
        # browser can tell "too quiet" from "not understood".
        "speech_seconds": round(after_vad, 2) if isinstance(after_vad, (int, float)) else None,
        "peak_dbfs": measured["peak_dbfs"],
        "rms_dbfs": measured["rms_dbfs"],
        "gain_db": _db(gain),
        "processing_seconds": round(time.monotonic() - started, 2),
        "model": MODEL_NAME,
    }


def transcribe_held(data: bytes, language: str = "de") -> dict:
    """Recognise; the caller holds the gate from :func:`try_begin`, released here."""
    try:
        if not data:
            raise TranscribeError(422, "The recording is empty.")
        if len(data) > MAX_BYTES:
            raise TranscribeError(413, f"The recording is larger than {MAX_BYTES // (1024 * 1024)} MB.")
        lang = language if language in LANGUAGES else "de"
        return _run(data, lang)
    finally:
        end()
