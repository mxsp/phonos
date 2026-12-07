"""Voice routes of Copilot: local speech recognition and speech output.

Registered on the Copilot blueprint, so the same opt-in gate, session login and
CSRF rules apply.  Recognition (faster-whisper) and speech output (Piper) run on
this server; without the optional ``[voice]`` extra the endpoints answer 503 and
the page falls back to the browser's own speech services.
"""

from __future__ import annotations

from flask import Response, request

from ..helpers import login_required
from ..helpers.security import csrf_protect
from . import voice_stt, voice_tts
from .concurrency import offload
from .router import _error, _json, agent_bp

_AUDIO_TYPES = ("audio/webm", "audio/ogg", "audio/wav", "audio/x-wav", "audio/wave",
                "audio/mp4", "audio/mpeg", "audio/aac", "video/webm")


@agent_bp.route("/api/agent/voice", methods=["GET"])
@login_required
def voice_info():
    return _json({
        "status": "success",
        "stt_available": voice_stt.available(),
        "stt_loaded": voice_stt.loaded(),
        "stt_model": voice_stt.MODEL_NAME,
        "max_seconds": int(voice_stt.MAX_SECONDS),
        "tts_available": voice_tts.available(),
        "default_voice": voice_tts.default_voice(request.args.get("lang", "")),
        "voices": [{"id": k, "name": v} for k, v in voice_tts.voices().items()],
    })


@agent_bp.route("/api/agent/transcribe", methods=["POST"])
@login_required
@csrf_protect
def voice_transcribe():
    """The recording is the raw request body (no form, no file on disk)."""
    ctype = (request.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype not in _AUDIO_TYPES:
        return _error("Please send an audio recording.", 415)
    if not voice_stt.available():
        return _error('Speech recognition is not installed. Run `pip install -e ".[voice]"`.', 503)
    limit = voice_stt.MAX_BYTES
    if (request.content_length or 0) > limit:
        return _error("The recording is too large.", 413)
    # Gate first, then the body: waiting requests hold neither memory nor a thread.
    if not voice_stt.try_begin():
        resp = _error("Speech recognition is busy. Try again in a moment.", 409)
        resp.headers["Retry-After"] = "3"
        return resp
    try:
        data = request.stream.read(limit + 1)
    except Exception:  # noqa: BLE001 - client went away
        voice_stt.end()
        return _error("The recording could not be received.", 400)
    language = request.args.get("language", "de")
    try:
        result = offload(voice_stt.transcribe_held, data, language)  # releases the gate
    except voice_stt.TranscribeError as exc:
        return _error(exc.detail, exc.status)
    result["status"] = "success"
    return _json(result)


@agent_bp.route("/api/agent/speech", methods=["POST"])
@login_required
@csrf_protect
def voice_speech():
    payload = request.get_json(silent=True) or {}
    text = str(payload.get("text") or "")
    try:
        audio = offload(voice_tts.synthesize, text, str(payload.get("voice") or ""),
                        payload.get("rate") or 1.0, str(payload.get("lang") or ""))
    except voice_tts.SpeechUnavailable as exc:
        return _error(str(exc), 503)
    response = Response(audio, mimetype="audio/wav")
    response.headers["Cache-Control"] = "no-store"
    return response
