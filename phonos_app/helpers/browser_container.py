"""Phonos Browser sidecar: one headless Chromium container shared by Pandora chats.

Pandora's ``browser_*`` tools talk to it over HTTP (``agent/browser.py``).  Each
chat gets its own browser *context* inside it (separate cookies and storage).

Two ways to run it:

* **External** – set ``PHONOS_BROWSER_URL`` (and ``PHONOS_BROWSER_TOKEN``), e.g. a
  ``browser`` service in docker-compose built from ``deploy/browser``.
* **Managed** (default) – Phonos builds ``deploy/browser`` and starts the
  container ``phonos-browser`` itself, on its own bridge network
  ``phonos-browser-net`` (never the host network), with the control port bound
  to 127.0.0.1 only, all capabilities dropped, ``no-new-privileges`` and memory
  and process limits.  The token is random per container.

Every request the page makes is checked inside the sidecar (``server.guard``):
public addresses on ports 80/443 only.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import secrets
import threading
import time
from typing import Any, Dict, Optional, Tuple

from . import container_manager as cm

logger = logging.getLogger(__name__)

RECIPE = "deploy/browser"
IMAGE_REPO = "phonos/browser"
NAME = "phonos-browser"
NETWORK = "phonos-browser-net"
LABEL = "phonos.browser"
INNER_PORT = 8790
MEMORY = 2 * 1024 * 1024 * 1024
SHM = 512 * 1024 * 1024
PIDS = 512

_build_lock = threading.Lock()
_building: Dict[str, Any] = {"thread": None, "error": "", "image": ""}
_warm_lock = threading.Lock()
_warming: Dict[str, Any] = {"thread": None}


class BrowserPreparing(Exception):
    """The browser image is still being built."""


class BrowserNotPrepared(BrowserPreparing):
    """The browser image does not exist and nobody asked to build it (no automatic builds)."""


def host_port() -> int:
    try:
        return int(os.environ.get("PHONOS_BROWSER_HOST_PORT", "18790"))
    except ValueError:
        return 18790


def external() -> Optional[Tuple[str, str]]:
    url = (os.environ.get("PHONOS_BROWSER_URL") or "").strip().rstrip("/")
    if url:
        return url, os.environ.get("PHONOS_BROWSER_TOKEN", "")
    return None


def recipe_digest() -> str:
    root = os.path.join(cm.REPO_ROOT, RECIPE)
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for f in sorted(filenames):
            full = os.path.join(dirpath, f)
            h.update(os.path.relpath(full, root).encode() + b"\0")
            with open(full, "rb") as fh:
                h.update(fh.read())
    return h.hexdigest()[:12]


def image_ref() -> str:
    return f"{IMAGE_REPO}:{recipe_digest()}"


def _build(image: str) -> None:
    try:
        with _build_lock:
            if cm._image_present(image):
                return
            logger.info("Building the Pandora browser image %s", image)
            cm.client().stream("POST", "/build", params={"t": image, "pull": "1", "rm": "1", "forcerm": "1"},
                               data=cm._recipe_tar(RECIPE), content_type="application/x-tar",
                               timeout=cm.BUILD_TIMEOUT, on_line=None)
        _building["error"] = ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("Building the browser image failed: %s", exc)
        _building["error"] = f"Building the browser image failed: {exc}"[:600]


def prepare() -> Dict[str, Any]:
    """Explicitly build the browser image (admin action) in the background."""
    if external():
        return {"state": "external"}
    _building["error"] = ""  # an explicit retry
    try:
        return {"image": ensure_image(build=True), "state": "ready"}
    except BrowserPreparing:
        return {"image": image_ref(), "state": "building"}


def ensure_image(*, build: bool = False) -> str:
    image = image_ref()
    if cm._image_present(image):
        return image
    thread = _building.get("thread")
    if not build and not (thread is not None and thread.is_alive()) and not _building.get("error"):
        raise BrowserNotPrepared(
            "The integrated browser is not set up on this server yet. An admin sets it up once in Pandora → "
            "Settings → Harness & tool calling → Prepare browser (builds a Chromium image of about 2 GB). "
            "Use fetch_url meanwhile.")
    if thread is not None and not thread.is_alive() and _building.get("image") == image and _building.get("error"):
        error, _building["error"], _building["thread"] = _building["error"], "", None
        raise cm.DockerError(500, error)
    if thread is None or not thread.is_alive():
        thread = threading.Thread(target=_build, args=(image,), daemon=True, name="phonos-browser-build")
        _building.update({"thread": thread, "image": image, "error": ""})
        thread.start()
    raise BrowserPreparing("The browser is being prepared (first use: the Chromium image is built, which takes a "
                           "few minutes). Use fetch_url meanwhile, or try again shortly.")


def create_body(image: str, token: str) -> Dict[str, Any]:
    return {
        "Image": image,
        "Env": [f"PHONOS_BROWSER_TOKEN={token}", f"PHONOS_BROWSER_PORT={INNER_PORT}"],
        "Labels": {LABEL: "1"},
        "ExposedPorts": {f"{INNER_PORT}/tcp": {}},
        "HostConfig": {
            "NetworkMode": NETWORK,
            "PortBindings": {f"{INNER_PORT}/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(host_port())}]},
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "Memory": MEMORY,
            "MemorySwap": MEMORY,
            "ShmSize": SHM,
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
        cm.client().json("POST", "/networks/create", body={"Name": NETWORK, "Driver": "bridge",
                                                            "Labels": {LABEL: "1"}}, ok=(201,))


def _token_of(info: Dict[str, Any]) -> str:
    for item in (info.get("Config") or {}).get("Env") or []:
        if str(item).startswith("PHONOS_BROWSER_TOKEN="):
            return str(item).split("=", 1)[1]
    return ""


def _wait_ready(port: int, timeout: float = 10.0) -> None:
    """Docker can accept connections before Chromium has finished launching."""
    deadline = time.monotonic() + timeout
    while True:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            conn.request("GET", "/health")
            response = conn.getresponse()
            if response.status == 200:
                body = json.loads(response.read(4096))
                if isinstance(body, dict) and body.get("ok") is True:
                    return
        except (OSError, http.client.HTTPException, ValueError):
            pass
        finally:
            conn.close()
        if time.monotonic() >= deadline:
            raise BrowserPreparing("Chromium did not become ready in time. Check the phonos-browser logs.")
        time.sleep(0.2)


def ensure() -> Tuple[str, str]:
    """``(base_url, token)`` of a running browser sidecar; builds/starts it when needed."""
    ext = external()
    if ext:
        return ext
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
    port = host_port()
    _wait_ready(port)
    return f"http://127.0.0.1:{port}", token


def warm(*, build: bool = True) -> Dict[str, Any]:
    """Deploy the browser sidecar in the background (e.g. when Baller mode is activated). Never raises."""
    if external():
        return {"state": "external"}
    with _warm_lock:
        thread = _warming.get("thread")
        if thread is not None and thread.is_alive():
            return {"state": "warming"}
        try:
            info = _inspect()
        except Exception:  # noqa: BLE001 - Docker missing
            return {"state": "unavailable"}
        if info is not None and (info.get("State") or {}).get("Running") \
                and (info.get("Config") or {}).get("Image") == image_ref():
            return {"state": "running"}

        def run() -> None:
            try:
                try:
                    ensure_image(build=build)
                except BrowserPreparing:
                    building = _building.get("thread")
                    if building is not None:
                        building.join(cm.BUILD_TIMEOUT)
                ensure()
            except Exception as exc:  # noqa: BLE001
                logger.info("Warming the browser sidecar failed: %s", exc)
            finally:
                with _warm_lock:
                    _warming["thread"] = None

        thread = threading.Thread(target=run, daemon=True, name="phonos-browser-warm")
        _warming["thread"] = thread
        thread.start()
    return {"state": "deploying"}


def stop() -> bool:
    info = _inspect()
    if info is None:
        return False
    cm.client().json("DELETE", f"/containers/{info['Id']}", params={"force": "1"}, ok=(204, 404))
    return True
