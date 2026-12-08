"""Phonos Voice sidecar: local speech output for Copilot (Kokoro-82M, Piper for German).

``agent/voice_tts.py`` sends the answer text to it over HTTP and plays the WAV it
returns.  It runs in a container because the TTS runtimes (onnxruntime,
espeak-ng) publish no wheels for some platforms Phonos runs on (Alpine/musl,
very new Pythons), and so their GPL parts stay in their own process.

Two ways to run it:

* **External** – set ``PHONOS_VOICE_TTS_URL`` (and ``PHONOS_VOICE_TTS_TOKEN``),
  e.g. a container built from ``deploy/voice`` on another machine.
* **Managed** (default) – an admin presses *Prepare voice* once (Copilot →
  Settings), which builds ``deploy/voice`` with the weights baked in.  The
  container ``phonos-voice`` then starts on the first "Read aloud", on its own
  bridge network, port bound to 127.0.0.1, all capabilities dropped, read-only
  root file system, memory and process limits, and a random token.  It is
  stopped when Phonos exits.  Nothing is built automatically.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple

from . import container_manager as cm

logger = logging.getLogger(__name__)

RECIPE = "deploy/voice"
IMAGE_REPO = "phonos/voice"
NAME = "phonos-voice"
NETWORK = "phonos-voice-net"
LABEL = "phonos.voice"
INNER_PORT = 8791
MEMORY = 1536 * 1024 * 1024
PIDS = 256
READY_TIMEOUT_S = 60.0
SIZE_HINT = "about 1.2 GB"

_build_lock = threading.Lock()
_start_lock = threading.Lock()
_building: Dict[str, Any] = {"thread": None, "error": "", "image": ""}
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class VoicePreparing(Exception):
    """The voice image is still being built."""


class VoiceNotPrepared(VoicePreparing):
    """The voice image does not exist and nobody asked to build it (no automatic builds)."""


def host_port() -> int:
    try:
        return int(os.environ.get("PHONOS_VOICE_HOST_PORT", "18791"))
    except ValueError:
        return 18791


def external() -> Optional[Tuple[str, str]]:
    url = (os.environ.get("PHONOS_VOICE_TTS_URL") or "").strip().rstrip("/")
    if url:
        return url, os.environ.get("PHONOS_VOICE_TTS_TOKEN", "")
    return None


def recipe_digest() -> str:
    root = os.path.join(cm.REPO_ROOT, RECIPE)
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for f in sorted(filenames):
            if f.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(dirpath, f)
            h.update(os.path.relpath(full, root).encode() + b"\0")
            with open(full, "rb") as fh:
                h.update(fh.read())
    return h.hexdigest()[:12]


def image_ref() -> str:
    return f"{IMAGE_REPO}:{recipe_digest()}"


def _is_building() -> bool:
    thread = _building.get("thread")
    return bool(thread is not None and thread.is_alive())


def prepared() -> bool:
    """True when speech can be asked for: an external service, or the image is built (the container
    starts on first use).  Cheap enough for every page load; False when Docker is unreachable."""
    if external():
        return True
    try:
        return cm._image_present(image_ref())
    except Exception:  # noqa: BLE001 - Docker missing or not running
        return False


def status() -> Dict[str, Any]:
    """For Copilot → Settings: is the voice ready, being built, or not set up?"""
    ext = external()
    if ext:
        return {"external": True, "image_present": True, "building": False, "error": "", "running": None}
    out: Dict[str, Any] = {"external": False, "image": image_ref(), "building": _is_building(),
                           "error": _building.get("error") or "", "size": SIZE_HINT}
    try:
        out["image_present"] = cm._image_present(out["image"])
        info = _inspect()
        out["running"] = bool(info and (info.get("State") or {}).get("Running"))
    except Exception as exc:  # noqa: BLE001 - Docker missing
        out.update(image_present=False, running=False, error=out["error"] or f"Docker is not available: {exc}")
    return out


def _build(image: str) -> None:
    try:
        with _build_lock:
            if cm._image_present(image):
                return
            logger.info("Building the Copilot voice image %s", image)
            cm.client().stream("POST", "/build", params={"t": image, "pull": "1", "rm": "1", "forcerm": "1"},
                               data=cm._recipe_tar(RECIPE), content_type="application/x-tar",
                               timeout=cm.BUILD_TIMEOUT, on_line=None)
        _building["error"] = ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("Building the voice image failed: %s", exc)
        _building["error"] = f"Building the voice image failed: {exc}"[:600]


def prepare() -> Dict[str, Any]:
    """Explicitly build the voice image (admin action) in the background."""
    if external():
        return {"state": "external"}
    _building["error"] = ""  # an explicit retry
    try:
        return {"image": ensure_image(build=True), "state": "ready"}
    except VoicePreparing:
        return {"image": image_ref(), "state": "building"}


def ensure_image(*, build: bool = False) -> str:
    image = image_ref()
    if cm._image_present(image):
        return image
    thread = _building.get("thread")
    if not build and not _is_building() and not _building.get("error"):
        raise VoiceNotPrepared(
            "Local speech output is not set up on this server yet. An admin sets it up once in Copilot → "
            f"Settings → Harness & tool calling → Prepare voice (builds an image of {SIZE_HINT}).")
    if thread is not None and not thread.is_alive() and _building.get("image") == image and _building.get("error"):
        error, _building["error"], _building["thread"] = _building["error"], "", None
        raise cm.DockerError(500, error)
    if not _is_building():
        thread = threading.Thread(target=_build, args=(image,), daemon=True, name="phonos-voice-build")
        _building.update({"thread": thread, "image": image, "error": ""})
        thread.start()
    raise VoicePreparing("The voice is being prepared (the image is built once, which takes a few minutes).")


def create_body(image: str, token: str) -> Dict[str, Any]:
    return {
        "Image": image,
        "Env": [f"PHONOS_VOICE_TOKEN={token}", f"PHONOS_VOICE_PORT={INNER_PORT}"],
        "Labels": {LABEL: "1"},
        "ExposedPorts": {f"{INNER_PORT}/tcp": {}},
        "HostConfig": {
            "NetworkMode": NETWORK,
            "PortBindings": {f"{INNER_PORT}/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(host_port())}]},
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "ReadonlyRootfs": True,
            # exec (Docker's tmpfs default is noexec): phonemizer copies libespeak-ng.so to a temp
            # folder and loads it from there.  The root file system stays read-only.
            "Tmpfs": {"/tmp": "rw,exec,nosuid,nodev,size=64m"},
            "Memory": MEMORY,
            "MemorySwap": MEMORY,
            "PidsLimit": PIDS,
            "Privileged": False,
            "RestartPolicy": {"Name": "no"},  # started on demand; Docker never starts it by itself
            "LogConfig": {"Type": "json-file", "Config": {"max-size": "1m", "max-file": "1"}},
        },
    }


def _inspect() -> Optional[Dict[str, Any]]:
    try:
        return cm.client().json("GET", f"/containers/{NAME}/json")
    except cm.DockerError as exc:
        if exc.status == 404:
            return None
        raise


def _ensure_network() -> None:
    try:
        cm.client().json("GET", f"/networks/{NETWORK}")
    except cm.DockerError as exc:
        if exc.status != 404:
            raise
        body = {"Name": NETWORK, "Driver": "bridge", "Labels": {LABEL: "1"}}
        cm.client().json("POST", "/networks/create", body=body, ok=(201,))


def _token_of(info: Dict[str, Any]) -> str:
    for item in (info.get("Config") or {}).get("Env") or []:
        if str(item).startswith("PHONOS_VOICE_TOKEN="):
            return str(item).split("=", 1)[1]
    return ""


def healthy(base: str, timeout: float = 2.0) -> bool:
    try:
        with _NO_PROXY.open(f"{base}/health", timeout=timeout) as response:
            return response.status == 200 and bool(json.loads(response.read(4096) or b"{}").get("ok"))
    except (OSError, ValueError, urllib.error.URLError):
        return False


def wait_ready(base: str, seconds: float = READY_TIMEOUT_S) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if healthy(base):
            return True
        time.sleep(0.5)
    return healthy(base)


def ensure() -> Tuple[str, str]:
    """``(base_url, token)`` of a running, loaded voice sidecar; starts it when needed (never builds)."""
    ext = external()
    if ext:
        return ext
    with _start_lock:
        image = ensure_image()
        info = _inspect()
        api = cm.client()
        if info is not None and (info.get("Config") or {}).get("Image") != image:
            api.json("DELETE", f"/containers/{info['Id']}", params={"force": "1"}, ok=(204, 404))
            info = None
        if info is None:
            _ensure_network()
            token = secrets.token_urlsafe(24)
            created = api.json("POST", "/containers/create", params={"name": NAME}, body=create_body(image, token))
            api.json("POST", f"/containers/{created['Id']}/start", ok=(204, 304))
        else:
            token = _token_of(info)
            if not (info.get("State") or {}).get("Running"):
                api.json("POST", f"/containers/{info['Id']}/start", ok=(204, 304))
        base = f"http://127.0.0.1:{host_port()}"
        if not wait_ready(base):
            raise VoicePreparing("The voice is starting; try again in a moment.")
        return base, token


def running_endpoint() -> Optional[Tuple[str, str]]:
    """``(base_url, token)`` when the sidecar already runs (never starts it), else None."""
    ext = external()
    if ext:
        return ext
    try:
        info = _inspect()
    except Exception:  # noqa: BLE001 - Docker missing
        return None
    if not info or not (info.get("State") or {}).get("Running"):
        return None
    return f"http://127.0.0.1:{host_port()}", _token_of(info)


def describe(timeout: float = 1.5) -> Dict[str, Any]:
    """The running sidecar's voices, the voice it picked per language and its measured speeds; {} when it
    does not run (this never starts it)."""
    endpoint = running_endpoint()
    if not endpoint:
        return {}
    base, token = endpoint
    request = urllib.request.Request(f"{base}/v1/voices", headers={"X-Phonos-Voice-Token": token})
    try:
        with _NO_PROXY.open(request, timeout=timeout) as response:
            data = json.loads(response.read(256 * 1024) or b"{}")
    except (OSError, ValueError, urllib.error.URLError):
        return {}
    return data if isinstance(data, dict) else {}


_warmed: Dict[str, float] = {}


def warm_in_background(language: str = "", prefer: str = "auto") -> bool:
    """Someone is about to use voice: start the prepared sidecar and have it pick and load the voice for
    ``language`` (its speed test then overlaps the user's question).  Returns at once; False if not prepared."""
    if not prepared():
        return False
    lang = str(language or "")[:35]
    key = f"{lang.lower()}|{prefer}"
    if time.monotonic() - _warmed.get(key, -1e9) < 60:
        return True
    _warmed[key] = time.monotonic()

    def run() -> None:
        try:
            base, token = ensure()
            request = urllib.request.Request(
                f"{base}/v1/warm", data=json.dumps({"lang": lang, "prefer": prefer}).encode("utf-8"), method="POST",
                headers={"Content-Type": "application/json", "X-Phonos-Voice-Token": token})
            with _NO_PROXY.open(request, timeout=180) as response:
                response.read(4096)
        except Exception as exc:  # noqa: BLE001 - the speech request reports problems
            _warmed.pop(key, None)
            logger.info("Voice warm-up skipped: %s", exc)

    threading.Thread(target=run, daemon=True, name="phonos-voice-warm").start()
    return True


def stop() -> bool:
    info = _inspect()
    if info is None:
        return False
    cm.client().json("DELETE", f"/containers/{info['Id']}", params={"force": "1"}, ok=(204, 404))
    return True
