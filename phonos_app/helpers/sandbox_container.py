"""Phonos Sandbox: one light container per project for the code Pandora writes.

A project has exactly one container (``phonos-sbx-p<id>``), started when code runs there and removed with its
storage when idle; nothing of it is ever shared with another project.  Chats without a project use the
user's personal one (``phonos-sbx-u<id>``).  The image is shared, so a further container costs no disk and
starts in about a second.

The Phonos Shell (``shell_container.py``) is the administrator's own terminal:
host network and a Phonos API token, because a human types there.  Code written
by a model is different: a prompt injection in a web page or file could steer
it.  So Pandora's ``run_python`` / ``run_command`` / ``python_session`` run here:

* image ``phonos/sandbox:<recipe digest>`` from ``deploy/sandbox`` (Debian,
  Python 3.12 with numpy, pandas, scipy, matplotlib, biopython, rdkit and the
  simulation stack OpenMM, MDAnalysis, ASE, xTB, ParmEd, Qiskit/Aer …),
* ``NetworkMode: none`` by default; with the *sandbox network* setting a plain
  bridge network (internet only, never the host network),
* no Phonos credentials in the environment,
* read-only root filesystem; writable are only ``/home/phonos`` (the container's
  own volume holding the synced workspace) and a small ``/tmp`` tmpfs,
* all capabilities dropped, ``no-new-privileges``, user 1000, memory, CPU,
  process and file-size limits, no restart policy.

The container is kept warm between runs (a Python session lives in it) and
removed when it was idle for the operator's idle time (``sandbox_idle_minutes``, default
``IDLE_SECONDS``), when its image is outdated or when the network setting changed.

**Lifecycle set by the operator** (Pandora → Settings → Harness, see ``configure``):

* ``sandbox_deploy = "session"`` (default): the container is deployed when a chat session starts
  (chat opened or a message sent), whether or not code runs; a missing image is downloaded
  (``sandbox_image``) or built automatically in the background.  ``"on_demand"`` is the old
  behaviour: the container starts with the first code run, and only an admin's *Prepare sandbox*
  builds the image.
* ``sandbox_idle_minutes``: idle time after which the container and its storage are deleted.  Last
  use is shared through Redis, so every Gunicorn worker (and a restarted server) reaps the same way.
* ``sandbox_idle_image = "remove"`` also deletes the image once no sandbox is left; the next session
  downloads (or builds) it again.  ``"keep"`` (default) leaves it for a one-second start.
* ``sandbox_image``: a registry image to download instead of building ``deploy/sandbox``.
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
OWNER_LABEL = "phonos.sandbox.owner"
MEMORY = 2 * 1024 * 1024 * 1024
NANO_CPUS = 2_000_000_000
PIDS = 256
TMP_SIZE = "512m"
MAX_FILE_BYTES = 1024 * 1024 * 1024
MAX_RUN_SECONDS = 960        # a run's busy marker outlives the longest command (shell_exec.MAX_TIMEOUT + margin)
IDLE_SECONDS = 30 * 60
DEPLOY_MODES = ("session", "on_demand")
IDLE_IMAGE_MODES = ("keep", "remove")
SHARED_PREFIX = "phonos_agent:sbx:"   # Redis: last use (epoch) and busy markers shared by all workers
MAX_WARM = 6                 # containers kept at the same time; the longest idle one goes first
REAP_EVERY_S = 300

_build_lock = threading.Lock()
_building: Dict[str, Any] = {"thread": None, "error": "", "image": ""}
_last_used: Dict[Any, float] = {}     # owner -> time of the last run
_running: Dict[Any, int] = {}         # owner -> runs in progress (such a container is never removed or cleaned)
_lock = threading.RLock()
_reaper: Dict[str, Any] = {"thread": None}
_warming: Dict[Any, threading.Thread] = {}
_config: Dict[str, Any] = {"deploy": "session", "idle_seconds": IDLE_SECONDS, "idle_image": "keep", "image": ""}


# --------------------------------------------------------------------------- operator settings
def configure(settings: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Apply the operator's lifecycle settings (read from Pandora's settings on every use)."""
    settings = settings or {}
    deploy = str(settings.get("sandbox_deploy") or "session").strip().lower()
    idle_image = str(settings.get("sandbox_idle_image") or "keep").strip().lower()
    try:
        minutes = int(settings.get("sandbox_idle_minutes") or IDLE_SECONDS // 60)
    except (TypeError, ValueError):
        minutes = IDLE_SECONDS // 60
    _config.update({
        "deploy": deploy if deploy in DEPLOY_MODES else "session",
        "idle_seconds": max(1, min(minutes, 24 * 60)) * 60,
        "idle_image": idle_image if idle_image in IDLE_IMAGE_MODES else "keep",
        "image": str(settings.get("sandbox_image") or "").strip(),
    })
    return dict(_config)


def config() -> Dict[str, Any]:
    return dict(_config)


def idle_seconds() -> int:
    return int(_config.get("idle_seconds") or IDLE_SECONDS)


def auto_deploy() -> bool:
    """Whether a missing image is downloaded/built and the container started without an admin's click."""
    return _config.get("deploy") == "session"


def _shared():
    try:
        from ..agent.locks import redis_client  # late import: helpers must not import the agent at load time

        return redis_client()
    except Exception:  # noqa: BLE001
        return None


def _share_use(owner: Any, *, busy: Optional[bool] = None) -> None:
    client = _shared()
    if client is None:
        return
    name = container_name(owner)
    try:
        client.set(SHARED_PREFIX + "last:" + name, str(int(time.time())), ex=7 * 24 * 3600)
        if busy is True:
            client.set(SHARED_PREFIX + "busy:" + name, "1", ex=MAX_RUN_SECONDS)
        elif busy is False:
            client.delete(SHARED_PREFIX + "busy:" + name)
    except Exception:  # noqa: BLE001
        pass


def _shared_state(name: str) -> tuple:
    """``(last use epoch or None, busy)`` as any worker recorded it."""
    client = _shared()
    if client is None:
        return None, False
    try:
        raw = client.get(SHARED_PREFIX + "last:" + name)
        busy = bool(client.get(SHARED_PREFIX + "busy:" + name))
        last = int(raw.decode() if isinstance(raw, bytes) else raw) if raw else None
        return last, busy
    except Exception:  # noqa: BLE001
        return None, False


# --------------------------------------------------------------------------- names
# An *owner* is ``("project", id)`` or the user id of somebody's personal sandbox.
def owner_of(user_id: int, project_id: Optional[int] = None) -> Any:
    return ("project", int(project_id)) if project_id is not None else int(user_id)


def container_name(owner: Any) -> str:
    return f"phonos-sbx-p{owner[1]}" if isinstance(owner, tuple) else f"phonos-sbx-u{int(owner)}"


def volume_name(owner: Any) -> str:
    # The old per-user volume ("…-work") was shared by all projects of a user and is never mounted again.
    return container_name(owner) + "-files"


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
    """The operator's registry image when set (downloaded), else the image built from ``deploy/sandbox``."""
    return _config.get("image") or f"{IMAGE_REPO}:{recipe_digest()}"


def _split_ref(image: str) -> tuple:
    head, _, tail = image.rpartition(":")
    if head and "/" not in tail:
        return head, tail
    return image, "latest"


# --------------------------------------------------------------------------- image
class SandboxPreparing(Exception):
    """The sandbox image is still being built."""


class SandboxNotPrepared(SandboxPreparing):
    """The sandbox image does not exist and nobody asked to build it (explicit start: no automatic builds)."""


NOT_PREPARED = ("The code sandbox is not set up on this server yet. An admin sets it up once in Pandora → Settings → "
                "Harness & tool calling → Prepare sandbox (builds a scientific Python image of about 1.5 GB). "
                "Until then, say so to the user instead of running code.")


def _build(image: str) -> None:
    try:
        with _build_lock:
            if cm._image_present(image):
                return
            if _config.get("image") and image == _config["image"]:
                logger.info("Downloading the Pandora sandbox image %s", image)
                repo, tag = _split_ref(image)
                cm._pull(repo, tag)
            else:
                logger.info("Building the Pandora sandbox image %s", image)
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
    build = build or auto_deploy()  # session deploy: download/build without waiting for an admin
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
        "The code sandbox is being prepared (the sandbox image is being downloaded or built, which takes a few "
        "minutes). Try again shortly.")


# --------------------------------------------------------------------------- container
def create_body(owner: Any, image: str, *, network: bool = False) -> Dict[str, Any]:
    return {
        "Image": image,
        "User": "1000:1000",
        "WorkingDir": "/home/phonos/copilot",
        "Env": ["HOME=/home/phonos", "MPLBACKEND=Agg", "MPLCONFIGDIR=/tmp/matplotlib", "PHONOS_SANDBOX=1"],
        "Labels": {LABEL: "1", OWNER_LABEL: container_name(owner), NETWORK_LABEL: "1" if network else "0"},
        "NetworkDisabled": not network,
        "HostConfig": {
            # No network unless the administrator enabled it; never the host network.
            "NetworkMode": "bridge" if network else "none",
            "ReadonlyRootfs": True,
            "Tmpfs": {"/tmp": f"rw,nosuid,nodev,size={TMP_SIZE}"},
            "Mounts": [{"Type": "volume", "Source": volume_name(owner), "Target": "/home/phonos"}],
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


def _inspect(owner: Any) -> Optional[Dict[str, Any]]:
    try:
        return cm.client().json("GET", f"/containers/{container_name(owner)}/json")
    except cm.DockerError as exc:
        if exc.status == 404:
            return None
        raise


def remove(owner: Any, *, volume: bool = True) -> bool:
    """Remove the container and its storage. Nothing is lost: each run starts from the workspace and ends there."""
    api = cm.client()
    info = _inspect(owner)
    if info is not None:
        api.json("DELETE", f"/containers/{info['Id']}", params={"force": "1"}, ok=(204, 404))
    if volume:
        api.json("DELETE", f"/volumes/{volume_name(owner)}", params={"force": "1"}, ok=(204, 404))
    _last_used.pop(owner, None)
    return info is not None


def ensure(user_id: int, *, network: bool = False, project_id: Optional[int] = None) -> str:
    """Start (creating or recreating if needed) the project's container, else the user's personal one; returns its id."""
    owner = owner_of(user_id, project_id)
    with _lock:
        return _ensure(owner, network)


def _ensure(owner: Any, network: bool) -> str:
    reap_idle()
    image = ensure_image()
    info = _inspect(owner)
    if info is not None:
        config = info.get("Config") or {}
        labels = config.get("Labels") or {}
        stale = (config.get("Image") != image or labels.get(NETWORK_LABEL) != ("1" if network else "0")
                 or labels.get(OWNER_LABEL) != container_name(owner))
        if stale and _running.get(owner):
            # Never run under a previous caller's network policy. A warmup can
            # replace the container once all active executions finish.
            raise SandboxPreparing("Sandbox settings changed. Wait for active runs to finish and reopen the chat.")
        if stale:
            remove(owner)
            info = None
    api = cm.client()
    if info is None:
        _make_room()
        created = api.json("POST", "/containers/create", params={"name": container_name(owner)},
                           body=create_body(owner, image, network=network), timeout=90)
        cid = created["Id"]
    else:
        cid = info["Id"]
    if info is None or not (info.get("State") or {}).get("Running"):
        api.json("POST", f"/containers/{cid}/start", ok=(204, 304), timeout=40)
    _last_used[owner] = time.monotonic()
    _share_use(owner)
    _start_reaper()
    return cid


def touch(user_id: int, project_id: Optional[int] = None) -> None:
    owner = owner_of(user_id, project_id)
    _last_used[owner] = time.monotonic()
    _share_use(owner)


def warm(user_id: int, *, network: bool = False, project_id: Optional[int] = None,
         force: bool = False) -> Dict[str, Any]:
    """A chat session started (or Baller mode was activated): deploy its container in the background
    (download/build the image first if it is missing).  Does nothing in ``on_demand`` mode unless
    ``force=True`` (e.g. Baller mode).  Never raises; returns what it started."""
    if not force and not auto_deploy():
        return {"state": "on_demand"}
    owner = owner_of(user_id, project_id)
    with _lock:
        thread = _warming.get(owner)
        if thread is not None and thread.is_alive():
            return {"state": "warming"}
        info = None
        try:
            info = _inspect(owner)
        except Exception:  # noqa: BLE001 - Docker missing: nothing to warm
            return {"state": "unavailable"}
        if info is not None and (info.get("State") or {}).get("Running") \
                and (info.get("Config") or {}).get("Image") == image_ref() \
                and ((info.get("Config") or {}).get("Labels") or {}).get(NETWORK_LABEL) == ("1" if network else "0"):
            _last_used[owner] = time.monotonic()
            _share_use(owner)
            _start_reaper()
            return {"state": "running"}

        def run() -> None:
            try:
                try:
                    ensure_image(build=True)
                except SandboxPreparing:
                    building = _building.get("thread")
                    if building is not None:
                        building.join(cm.BUILD_TIMEOUT)
                with _lock:
                    _ensure(owner, network)
            except Exception as exc:  # noqa: BLE001 - the next code run reports it
                logger.info("Warming the sandbox %s failed: %s", container_name(owner), exc)
            finally:
                _warming.pop(owner, None)

        thread = threading.Thread(target=run, daemon=True, name=f"phonos-sandbox-warm-{container_name(owner)}")
        _warming[owner] = thread
        thread.start()
    return {"state": "deploying"}


class running:
    """``with running(owner) as alone``: marks a run, so the container is neither removed nor cleaned under it.

    ``alone`` is False while another chat of the same project is running code there.
    """

    def __init__(self, owner: Any):
        self.owner = owner

    def __enter__(self) -> bool:
        with _lock:
            before = _running.get(self.owner, 0)
            _running[self.owner] = before + 1
        if not (isinstance(self.owner, tuple) and self.owner[0] == "shell"):
            _share_use(self.owner, busy=True)
        return before == 0

    def __exit__(self, *_exc) -> None:
        with _lock:
            left = _running.get(self.owner, 1) - 1
            if left > 0:
                _running[self.owner] = left
            else:
                _running.pop(self.owner, None)
            if self.owner in _last_used:
                _last_used[self.owner] = time.monotonic()
        if not (isinstance(self.owner, tuple) and self.owner[0] == "shell"):
            _share_use(self.owner, busy=False if left <= 0 else None)


def _make_room() -> None:
    idle = sorted((o for o in _last_used if not _running.get(o)), key=_last_used.get)
    for owner in idle[:max(0, len(_last_used) - MAX_WARM + 1)]:
        try:
            remove(owner)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Removing the idle sandbox %s failed: %s", container_name(owner), exc)


def _start_reaper() -> None:
    """Idle containers also go when nobody runs code any more; the thread ends with the last one."""
    thread = _reaper.get("thread")
    if thread is not None and thread.is_alive():
        return

    def loop() -> None:
        while True:
            time.sleep(min(REAP_EVERY_S, max(30, idle_seconds() // 4)))
            reap_idle()
            try:
                left = reap_orphans()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Reaping orphaned sandboxes failed: %s", exc)
                left = len(_last_used)
            if not _last_used and not left:
                break

    _reaper["thread"] = threading.Thread(target=loop, daemon=True, name="phonos-sandbox-reaper")
    _reaper["thread"].start()


def reap_idle(now: Optional[float] = None) -> list:
    """Remove sandboxes this process started that were idle for the operator's idle time."""
    now = time.monotonic() if now is None else now
    limit = idle_seconds()
    reaped = []
    for owner, last in list(_last_used.items()):
        if now - last > limit and not _running.get(owner):
            last_shared, busy = _shared_state(container_name(owner))
            if busy or (last_shared is not None and time.time() - last_shared <= limit):
                continue  # another worker used it since
            try:
                remove(owner)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Reaping sandbox %s failed: %s", container_name(owner), exc)
            _last_used.pop(owner, None)
            reaped.append(owner)
    if reaped:
        _maybe_remove_image()
    return reaped


def _labelled() -> list:
    raw = cm.client().json("GET", "/containers/json", params={"all": "1", "filters": '{"label":["%s=1"]}' % LABEL})
    return raw if isinstance(raw, list) else []


def reap_orphans(now: Optional[float] = None) -> int:
    """Remove idle sandboxes this process does not track (another worker's, or left by a restart).

    Their last use comes from Redis; without Redis the container's creation time counts, so a server
    restart still cleans up.  Returns how many sandboxes are left."""
    now = time.time() if now is None else now
    limit = idle_seconds()
    left = 0
    removed = False
    local = {container_name(o) for o in list(_last_used) + list(_running)
             if not (isinstance(o, tuple) and o[0] == "shell")}
    for item in _labelled():
        names = [n.lstrip("/") for n in item.get("Names") or []]
        name = names[0] if names else ""
        if not name.startswith("phonos-sbx-") or name in local:
            left += 1
            continue
        last, busy = _shared_state(name)
        if last is None:
            if _shared() is not None:
                last = int(item.get("Created") or now)
            elif _last_used or _running:
                left += 1   # no shared clock and this process is serving sandboxes: leave others alone
                continue
            else:
                last = int(item.get("Created") or now)
        if busy or now - last <= limit:
            left += 1
            continue
        try:
            api = cm.client()
            api.json("DELETE", f"/containers/{item['Id']}", params={"force": "1"}, ok=(204, 404))
            api.json("DELETE", f"/volumes/{name}-files", params={"force": "1"}, ok=(204, 404))
            removed = True
            logger.info("Removed the idle sandbox %s", name)
        except Exception as exc:  # noqa: BLE001
            left += 1
            logger.debug("Removing the idle sandbox %s failed: %s", name, exc)
    if removed:
        _maybe_remove_image()
    return left


def _maybe_remove_image() -> bool:
    """``sandbox_idle_image = remove``: delete the image when no sandbox is left (the next session downloads it)."""
    if _config.get("idle_image") != "remove" or _last_used or _running or _warming:
        return False
    try:
        if any((c.get("Names") or [""])[0].lstrip("/").startswith("phonos-sbx-") for c in _labelled()):
            return False
        cm.client().json("DELETE", f"/images/{image_ref()}", params={"force": "0"}, ok=(200, 404, 409))
        logger.info("Removed the idle sandbox image %s", image_ref())
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("Removing the sandbox image failed: %s", exc)
        return False


def status(user_id: int, project_id: Optional[int] = None) -> Dict[str, Any]:
    docker = cm.status()
    out: Dict[str, Any] = {"docker": docker, "image": image_ref(), "image_present": False, "state": "missing",
                           "lifecycle": {"deploy": _config["deploy"], "idle_minutes": idle_seconds() // 60,
                                         "idle_image": _config["idle_image"], "registry_image": _config["image"]},
                           "warming": bool(_warming.get(owner_of(user_id, project_id))),
                           "building": bool(_building.get("thread") and _building["thread"].is_alive()),
                           "error": _building.get("error") or ""}
    if not docker.get("available"):
        return out
    out["image_present"] = cm._image_present(out["image"])
    info = _inspect(owner_of(user_id, project_id))
    if info:
        out["state"] = (info.get("State") or {}).get("Status", "unknown")
        out["network"] = ((info.get("Config") or {}).get("Labels") or {}).get(NETWORK_LABEL) == "1"
    return out
