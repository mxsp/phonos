"""Phonos Sandbox: an isolated container per user for the code Copilot writes.

The Phonos Shell (``shell_container.py``) is the administrator's own terminal:
host network and a Phonos API token, because a human types there.  Code written
by a model is different: a prompt injection in a web page or file could steer
it.  So Copilot's ``run_python`` / ``run_command`` / ``python_session`` run here:

* image ``phonos/sandbox:<recipe digest>`` from ``deploy/sandbox`` (Debian,
  Python 3.12 with numpy, pandas, scipy, matplotlib, biopython, rdkit …),
* ``NetworkMode: none`` by default; with the *sandbox network* setting a plain
  bridge network (internet only, never the host network),
* no Phonos credentials in the environment,
* read-only root filesystem; writable are only ``/home/phonos`` (a per-user
  volume holding the synced workspace) and a small ``/tmp`` tmpfs,
* all capabilities dropped, ``no-new-privileges``, user 1000, memory, CPU,
  process and file-size limits, no restart policy.

The container is kept warm between runs (a Python session lives in it) and
removed when it was idle for ``IDLE_SECONDS``, when its image is outdated or
when the network setting changed.  The first use builds the image in a
background thread; until it is ready, runs report that it is being prepared.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from typing import Any, Dict, Optional

from . import container_manager as cm

logger = logging.getLogger(__name__)

RECIPE = "deploy/sandbox"
IMAGE_REPO = "phonos/sandbox"
LABEL = "phonos.sandbox"
NETWORK_LABEL = "phonos.sandbox.network"
MEMORY = 2 * 1024 * 1024 * 1024
NANO_CPUS = 2_000_000_000
PIDS = 256
TMP_SIZE = "512m"
MAX_FILE_BYTES = 1024 * 1024 * 1024
IDLE_SECONDS = 30 * 60

_build_lock = threading.Lock()
_building: Dict[str, Any] = {"thread": None, "error": "", "image": ""}
_last_used: Dict[int, float] = {}


# --------------------------------------------------------------------------- names
def container_name(user_id: int) -> str:
    return f"phonos-sbx-u{int(user_id)}"


def volume_name(user_id: int) -> str:
    return f"phonos-sbx-u{int(user_id)}-work"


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


# --------------------------------------------------------------------------- image
class SandboxPreparing(Exception):
    """The sandbox image is still being built."""


class SandboxNotPrepared(SandboxPreparing):
    """The sandbox image does not exist and nobody asked to build it (explicit start: no automatic builds)."""


NOT_PREPARED = ("The code sandbox is not set up on this server yet. An admin sets it up once in Copilot → Settings → "
                "Harness & tool calling → Prepare sandbox (builds a scientific Python image of about 1.5 GB). "
                "Until then, say so to the user instead of running code.")


def _build(image: str) -> None:
    try:
        with _build_lock:
            if cm._image_present(image):
                return
            logger.info("Building the Copilot sandbox image %s", image)
            cm.client().stream("POST", "/build", params={"t": image, "pull": "1", "rm": "1", "forcerm": "1"},
                               data=cm._recipe_tar(RECIPE), content_type="application/x-tar",
                               timeout=cm.BUILD_TIMEOUT, on_line=None)
        _building["error"] = ""
    except Exception as exc:  # noqa: BLE001 - reported on the next run
        logger.warning("Building the sandbox image failed: %s", exc)
        _building["error"] = f"Building the sandbox image failed: {exc}"[:600]


def prepare() -> Dict[str, Any]:
    """Explicitly build the sandbox image (admin action) in the background."""
    image = image_ref()
    if cm._image_present(image):
        return {"image": image, "state": "ready"}
    _building["error"] = ""  # an explicit retry
    try:
        ensure_image(build=True)
    except SandboxPreparing:
        pass
    return {"image": image, "state": "building"}


def ensure_image(*, wait: bool = False, build: bool = False) -> str:
    """The image ref once it exists. A missing image is built only when ``build`` / ``wait`` asks for it
    (``prepare``); otherwise ``SandboxNotPrepared`` (or ``SandboxPreparing`` while a build runs)."""
    image = image_ref()
    if cm._image_present(image):
        return image
    thread = _building.get("thread")
    if not (wait or build):
        if thread is not None and thread.is_alive() and _building.get("image") == image:
            raise SandboxPreparing("The code sandbox is being prepared (the image is building). Try again shortly.")
        if _building.get("error") and _building.get("image") == image:
            raise cm.DockerError(500, _building["error"] + " An admin can retry with Prepare sandbox.")
        raise SandboxNotPrepared(NOT_PREPARED)
    if wait:
        _build(image)
        if cm._image_present(image):
            return image
        raise cm.DockerError(500, _building["error"] or "The sandbox image could not be built.")
    thread = _building.get("thread")
    if thread is None or not thread.is_alive() or _building.get("image") != image:
        if _building.get("error") and _building.get("image") == image and thread is not None:
            error, _building["error"] = _building["error"], ""
            _building["thread"] = None
            raise cm.DockerError(500, error)
        thread = threading.Thread(target=_build, args=(image,), daemon=True, name="phonos-sandbox-build")
        _building.update({"thread": thread, "image": image, "error": ""})
        thread.start()
    raise SandboxPreparing(
        "The code sandbox is being prepared (first use: the scientific Python image is built, which takes a few "
        "minutes). Try again shortly.")


# --------------------------------------------------------------------------- container
def create_body(user_id: int, image: str, *, network: bool = False) -> Dict[str, Any]:
    return {
        "Image": image,
        "User": "1000:1000",
        "WorkingDir": "/home/phonos/copilot",
        "Env": ["HOME=/home/phonos", "MPLBACKEND=Agg", "MPLCONFIGDIR=/tmp/matplotlib", "PHONOS_SANDBOX=1"],
        "Labels": {LABEL: str(int(user_id)), NETWORK_LABEL: "1" if network else "0"},
        "NetworkDisabled": not network,
        "HostConfig": {
            # No network unless the administrator enabled it; never the host network.
            "NetworkMode": "bridge" if network else "none",
            "ReadonlyRootfs": True,
            "Tmpfs": {"/tmp": f"rw,nosuid,nodev,size={TMP_SIZE}"},
            "Mounts": [{"Type": "volume", "Source": volume_name(user_id), "Target": "/home/phonos"}],
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "Memory": MEMORY,
            "MemorySwap": MEMORY,
            "NanoCpus": NANO_CPUS,
            "PidsLimit": PIDS,
            "Ulimits": [{"Name": "nofile", "Soft": 1024, "Hard": 2048},
                        {"Name": "fsize", "Soft": MAX_FILE_BYTES, "Hard": MAX_FILE_BYTES}],
            "Privileged": False,
            "RestartPolicy": {"Name": "no"},
            "LogConfig": {"Type": "json-file", "Config": {"max-size": "1m", "max-file": "1"}},
        },
    }


def _inspect(user_id: int) -> Optional[Dict[str, Any]]:
    try:
        return cm.client().json("GET", f"/containers/{container_name(user_id)}/json")
    except cm.DockerError as exc:
        if exc.status == 404:
            return None
        raise


def remove(user_id: int, *, volume: bool = False) -> bool:
    api = cm.client()
    info = _inspect(user_id)
    if info is not None:
        api.json("DELETE", f"/containers/{info['Id']}", params={"force": "1"}, ok=(204, 404))
    if volume:
        api.json("DELETE", f"/volumes/{volume_name(user_id)}", params={"force": "1"}, ok=(204, 404))
    _last_used.pop(int(user_id), None)
    return info is not None


def ensure(user_id: int, *, network: bool = False) -> str:
    """Start (creating or recreating if needed) the user's sandbox and return its id."""
    reap_idle()
    image = ensure_image()
    info = _inspect(user_id)
    if info is not None:
        config = info.get("Config") or {}
        labels = config.get("Labels") or {}
        stale = config.get("Image") != image or labels.get(NETWORK_LABEL) != ("1" if network else "0")
        if stale:
            remove(user_id)
            info = None
    api = cm.client()
    if info is None:
        created = api.json("POST", "/containers/create", params={"name": container_name(user_id)},
                           body=create_body(user_id, image, network=network))
        cid = created["Id"]
    else:
        cid = info["Id"]
    if info is None or not (info.get("State") or {}).get("Running"):
        api.json("POST", f"/containers/{cid}/start", ok=(204, 304))
    _last_used[int(user_id)] = time.monotonic()
    return cid


def touch(user_id: int) -> None:
    _last_used[int(user_id)] = time.monotonic()


def reap_idle(now: Optional[float] = None) -> list[int]:
    """Remove sandboxes this process started that were idle for ``IDLE_SECONDS``."""
    now = time.monotonic() if now is None else now
    reaped = []
    for user_id, last in list(_last_used.items()):
        if now - last > IDLE_SECONDS:
            try:
                remove(user_id)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Reaping sandbox of user %s failed: %s", user_id, exc)
            _last_used.pop(user_id, None)
            reaped.append(user_id)
    return reaped


def status(user_id: int) -> Dict[str, Any]:
    docker = cm.status()
    out: Dict[str, Any] = {"docker": docker, "image": image_ref(), "image_present": False, "state": "missing",
                           "building": bool(_building.get("thread") and _building["thread"].is_alive()),
                           "error": _building.get("error") or ""}
    if not docker.get("available"):
        return out
    out["image_present"] = cm._image_present(out["image"])
    info = _inspect(user_id)
    if info:
        out["state"] = (info.get("State") or {}).get("Status", "unknown")
        out["network"] = ((info.get("Config") or {}).get("Labels") or {}).get(NETWORK_LABEL) == "1"
    return out
