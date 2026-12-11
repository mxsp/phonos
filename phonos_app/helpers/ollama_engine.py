"""The Ollama engine of the Model Library: one container that runs open language models on this server.

``container_manager`` builds the image (``deploy/ollama``) and owns the container; this module adds what
is specific to Ollama: which models are installed, pulling them with progress, deleting them, a chat to
try one, and the address Copilot uses. Ollama has no accounts, so it is published on 127.0.0.1 only and
the browser always goes through the admin routes in ``routes/api_ollama.py``.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Iterator, List, Optional

from . import autostart, library_storage, library_templates, resource_guard
from . import container_manager as cm
from . import ollama_catalog as catalog

logger = logging.getLogger(__name__)

TEMPLATE = "ollama"
NAME = library_templates.OLLAMA_CONTAINER
INNER_PORT = 11434
PROFILE_ID = "phonos-ollama"
ENGINE_BYTES = {False: int(0.6e9), True: int(5.5e9)}   # image and build leftovers, without / with NVIDIA libraries
MAX_CHAT_MESSAGES, MAX_CHAT_CHARS = 40, 24_000

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 127.0.0.1 never goes through a proxy
_PULLS: Dict[str, Dict[str, Any]] = {}
_LOCK = threading.Lock()


class EngineError(RuntimeError):
    """Ollama did not answer or refused; the message is for the administrator."""


class EngineNotRunning(EngineError):
    """The engine is not installed or not running."""


# --------------------------------------------------------------------------- container
def _inspect() -> Optional[Dict[str, Any]]:
    try:
        return cm._inspect_managed(NAME)
    except cm.ContainerNotManaged:
        return None


def _running(info: Optional[Dict[str, Any]]) -> bool:
    return ((info or {}).get("State") or {}).get("Status") == "running"


def base_url(info: Optional[Dict[str, Any]] = None) -> str:
    info = info or _inspect()
    if not info:
        raise EngineNotRunning("Ollama is not installed yet. Install it in Model Library → Ollama.")
    if not _running(info):
        raise EngineNotRunning("Ollama is stopped. Start it in Model Library → Ollama.")
    return cm._host_url(info, INNER_PORT)


def _hardware() -> Dict[str, Any]:
    from .model_catalog import detect_gpus

    try:
        gpus = detect_gpus()
    except Exception:  # noqa: BLE001 - no driver, no GPU
        gpus = []
    host = resource_guard.host_memory()
    vram = max((float(g.get("vram_gb") or 0) for g in gpus), default=0.0)
    return {"gpus": gpus, "vram_bytes": int(vram * 1024 ** 3), "total": host["total"], "ncpu": host["ncpu"],
            "cap": resource_guard.safe_cap(host["total"]), "committed": resource_guard.committed_bytes(exclude=[NAME])}


def defaults(hw: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Sensible first-install values: the largest memory preset that fits next to what already runs, up to 16 GB."""
    hw = hw or _hardware()
    tpl = cm.get_template(TEMPLATE) or {}
    presets = tpl.get("memory_mb") or [4096]
    cap_mb = max(0, hw["cap"] - hw.get("committed", 0)) // 1024 ** 2 if hw["cap"] else 4096
    fitting = [mb for mb in presets if mb <= min(cap_mb, 16384)]
    memory = fitting[-1] if fitting else presets[0]
    cpus = [c for c in cm.CPU_CHOICES if c <= max(1, hw["ncpu"] or 1)]
    return {"memory_mb": memory, "cpus": cpus[-1] if cpus else 1.0, "gpu": bool(hw["gpus"]),
            "settings": {"context_length": "16384" if memory >= 4096 else "8192", "keep_alive": "10m", "models_dir": ""}}


def status() -> Dict[str, Any]:
    """Everything the tab shows about the engine; never raises because Docker is missing."""
    docker = cm.status()
    out: Dict[str, Any] = {"docker": docker, "installed": False, "running": False, "ready": False, "job": None,
                           "version": library_templates.OLLAMA_VERSION, "update_available": False, "error": ""}
    if not docker["available"]:
        return out
    hw = _hardware()
    out.update(defaults=defaults(hw), cap_bytes=hw["cap"], gpus=hw["gpus"], job=cm.newest_job(TEMPLATE))
    info = _inspect()
    if not info:
        return out
    config = cm.current_config(NAME)
    image = (info.get("Config") or {}).get("Image") or ""
    wanted = cm._image_ref(cm.get_template(TEMPLATE) or {}, config["gpu"])
    state = info.get("State") or {}
    out.update(installed=True, running=_running(info), id=config["id"], config=config, autostart=autostart.enabled(NAME),
               update_available=bool(image) and ":" in image and image != wanted)
    if not out["running"]:
        out["error"] = resource_guard.explain_exit_code(state.get("ExitCode") or 0) if state.get("ExitCode") else ""
        return out
    try:
        out["engine_version"] = str((_call("GET", "/api/version", timeout=3) or {}).get("version") or "")
        out["ready"] = True
    except EngineError as exc:
        out["error"] = str(exc)
    return out


def install(values: Dict[str, Any], actor: str = "") -> str:
    """Build the engine image if needed and start the container. Returns the container job id."""
    if _inspect():
        raise ValueError("Ollama is already installed.")
    base = defaults()
    settings = dict(base["settings"], **(values.get("settings") or {}))
    gpu = values.get("gpu")
    gpu = base["gpu"] if gpu is None else bool(gpu)
    spec = cm.validate_create({"template": TEMPLATE, "memory_mb": values.get("memory_mb") or base["memory_mb"],
                               "cpus": base["cpus"], "gpu": gpu, "settings": settings,
                               "autostart": bool(values.get("autostart"))})
    resource_guard.check_local(spec["memory_mb"] * 1024 ** 2, name=NAME)  # before a long download, not after it
    if not cm._image_present(cm._image_ref(spec["template"], gpu)):
        library_storage.require(ENGINE_BYTES[gpu], "the Ollama engine")
    return cm.start_create_job(spec, actor=actor)


def reconfigure(values: Dict[str, Any], actor: str = "") -> Dict[str, Any]:
    """Memory is changed in place; context length, folder or GPU recreate the container (models stay)."""
    allowed = {k: values[k] for k in ("memory_mb", "gpu", "settings") if values.get(k) is not None}
    _old, spec, mode = cm.plan_reconfigure(NAME, allowed)
    if mode == "recreate":
        _refuse_while_pulling()
        return {"mode": mode, "job_id": cm.start_recreate_job(NAME, spec, actor=actor)}
    if mode == "live":
        cm.apply_live(NAME, spec)
    return {"mode": mode}


def update(actor: str = "") -> str:
    """Recreate the container from the current recipe; models and settings stay."""
    _refuse_while_pulling()
    _old, spec, _mode = cm.plan_reconfigure(NAME, {})
    if not cm._image_present(cm._image_ref(spec["template"], spec["gpu"])):
        library_storage.require(ENGINE_BYTES[spec["gpu"]], "the new Ollama engine")
    return cm.start_recreate_job(NAME, spec, actor=actor)


def _refuse_while_pulling() -> None:
    if active_pulls():
        raise ValueError("A model is being downloaded. Wait for it or cancel it first.")


def remove(delete_models: bool) -> Dict[str, Any]:
    for pull in active_pulls():
        cancel_pull(pull["name"])
    result = cm.remove(NAME, delete_data=delete_models)
    with _LOCK:
        _PULLS.clear()
    return result


# --------------------------------------------------------------------------- Ollama API
def _open(method: str, path: str, body: Any = None, timeout: float = 10.0):
    request = urllib.request.Request(base_url() + path, method=method,
                                     data=json.dumps(body).encode("utf-8") if body is not None else None,
                                     headers={"Content-Type": "application/json", "User-Agent": "phonos-ollama"})
    try:
        return _OPENER.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raw = exc.read(4000).decode("utf-8", "replace")
        try:
            detail = str(json.loads(raw).get("error") or raw)
        except (ValueError, AttributeError):
            detail = raw
        raise EngineError(f"Ollama: {detail.strip()[:400] or f'HTTP {exc.code}'}") from exc
    except (OSError, ValueError) as exc:
        raise EngineError(f"Ollama does not answer yet ({getattr(exc, 'reason', None) or exc}).") from exc


def _call(method: str, path: str, body: Any = None, timeout: float = 10.0) -> Any:
    with _open(method, path, body, timeout) as response:
        raw = response.read(8 * 1024 * 1024)
    try:
        return json.loads(raw) if raw.strip() else None
    except ValueError as exc:
        raise EngineError("Ollama sent an answer Phonos cannot read.") from exc


def models() -> List[Dict[str, Any]]:
    """Installed models with their size and abilities, the loaded ones marked."""
    rows = (_call("GET", "/api/tags") or {}).get("models") or []
    try:
        loaded = {m.get("name"): m for m in (_call("GET", "/api/ps", timeout=5) or {}).get("models") or []}
    except EngineError:
        loaded = {}
    out = []
    for m in rows:
        name = str(m.get("name") or m.get("model") or "")
        if not name:
            continue
        known = catalog.entry(name) or {}
        details = m.get("details") or {}
        out.append({"name": name, "label": known.get("label") or name, "size_bytes": int(m.get("size") or 0),
                    "modified_at": m.get("modified_at"), "params": details.get("parameter_size") or known.get("params") or "",
                    "quantization": details.get("quantization_level") or "", "license": known.get("license") or "",
                    "loaded": name in loaded, "capabilities": capabilities(name, str(m.get("digest") or ""))})
    return sorted(out, key=lambda m: m["name"])


_CAPS: Dict[str, List[str]] = {}


def capabilities(name: str, digest: str = "") -> List[str]:
    """What the model itself says it can do ("completion", "tools", "vision", …); cached per digest."""
    key = f"{name}@{digest}"
    if key not in _CAPS:
        try:
            caps = (_call("POST", "/api/show", {"model": name}, timeout=5) or {}).get("capabilities")
        except EngineError:
            return []
        if len(_CAPS) > 500:
            _CAPS.clear()
        _CAPS[key] = [str(c) for c in caps or []]
    return _CAPS[key]


def delete(name: str) -> None:
    _call("DELETE", "/api/delete", {"model": catalog.clean_name(name)}, timeout=30)


def load(name: str, timeout: float = 240.0) -> None:
    """Read a model into memory, so that the first question does not run into a time limit."""
    _call("POST", "/api/generate", {"model": catalog.clean_name(name), "stream": False}, timeout=timeout)


# --------------------------------------------------------------------------- pulling
def _manifest_bytes(name: str) -> Optional[int]:
    """Download size from the registry, so a model that does not fit is refused before it starts."""
    path, _, tag = name.rpartition(":")
    if path.startswith("hf.co/"):
        url = f"https://hf.co/v2/{path[len('hf.co/'):]}/manifests/{tag}"
    else:
        url = f"https://registry.ollama.ai/v2/{path if '/' in path else 'library/' + path}/manifests/{tag}"
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json",
                                                   "User-Agent": "phonos-ollama"})
    try:
        with urllib.request.urlopen(request, timeout=12) as response:  # noqa: S310 - two fixed hosts
            layers = json.loads(response.read(1024 * 1024)).get("layers") or []
        return sum(int(layer.get("size") or 0) for layer in layers) or None
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 404):
            raise ValueError(f"The registry has no model named {name}. Check the spelling and the tag.") from exc
        return None
    except (OSError, ValueError):
        return None


def _models_folder() -> str:
    return str((cm.current_config(NAME).get("settings") or {}).get("models_dir") or "")


def _public_pull(p: Dict[str, Any]) -> Dict[str, Any]:
    return {k: p[k] for k in ("name", "label", "state", "phase", "downloaded_bytes", "total_bytes", "percent", "error")}


def pulls() -> List[Dict[str, Any]]:
    with _LOCK:
        return [_public_pull(p) for p in _PULLS.values()]


def active_pulls() -> List[Dict[str, Any]]:
    return [p for p in pulls() if p["state"] == "running"]


def start_pull(name: str) -> Dict[str, Any]:
    """Check that the model fits on the disk, then download it in the background."""
    name = catalog.clean_name(name)
    base_url()  # says what to do when the engine is not running
    size = _manifest_bytes(name) or (catalog.entry(name) or {}).get("size_bytes") or 0
    folder = _models_folder()
    budget = library_storage.require(size, name, folder)
    with _LOCK:
        if any(p["state"] == "running" for p in _PULLS.values()):
            if (_PULLS.get(name) or {}).get("state") == "running":
                raise ValueError(f"{name} is already being downloaded.")
            raise ValueError("Another model is being downloaded. One at a time, so that each gets the full speed.")
        pull = {"name": name, "label": (catalog.entry(name) or {}).get("label") or name, "state": "running",
                "phase": "Starting…", "downloaded_bytes": 0, "total_bytes": size, "percent": 0.0 if size else None,
                "error": "", "cancel": threading.Event(), "budget": budget, "started": time.time()}
        _PULLS[name] = pull
    threading.Thread(target=_pull, args=(pull,), daemon=True, name="phonos-ollama-pull").start()
    return _public_pull(pull)


def _phase(status: str) -> str:
    if status.startswith("pulling manifest"):
        return "Reading the model's file list"
    if status.startswith(("pulling", "downloading")):
        return "Downloading"
    if status.startswith("verifying"):
        return "Checking the files"
    if status.startswith(("writing", "removing")):
        return "Finishing"
    return status[:80]


def _pull(pull: Dict[str, Any]) -> None:
    """Follow ``/api/pull``. Closing the connection makes Ollama stop; what it has is kept for a resume."""
    layers: Dict[str, List[int]] = {}
    done = False
    try:
        with _open("POST", "/api/pull", {"model": pull["name"], "stream": True}, timeout=300) as response:
            for raw in response:
                if pull["cancel"].is_set():
                    break
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if event.get("error"):
                    raise EngineError(str(event["error"])[:400])
                text = str(event.get("status") or "")
                done = done or text == "success"
                if event.get("digest") and event.get("total"):
                    layers[str(event["digest"])] = [int(event.get("completed") or 0), int(event["total"])]
                have = sum(v[0] for v in layers.values())
                total = max(sum(v[1] for v in layers.values()), pull["total_bytes"])
                if pull["budget"] is not None and total > pull["budget"]:
                    raise EngineError(f"Stopped: the model is {library_storage.gb(total)}, which would fill the disk.")
                with _LOCK:
                    pull.update(phase=_phase(text), downloaded_bytes=have, total_bytes=total,
                                percent=round(min(100.0, have * 100.0 / total), 1) if total else None)
        with _LOCK:
            if pull["cancel"].is_set():
                pull.update(state="cancelled", phase="Cancelled")
            elif done:
                pull.update(state="done", phase="Installed", percent=100.0)
            else:
                pull.update(state="failed", error="The download ended early. Start it again to continue where it stopped.")
    except EngineError as exc:
        with _LOCK:
            pull.update(state="cancelled" if pull["cancel"].is_set() else "failed", error=str(exc))
    except Exception as exc:  # noqa: BLE001 - a lost connection, a full disk, a stopped container
        logger.warning("Pulling %s failed: %s", pull["name"], exc)
        with _LOCK:
            pull.update(state="cancelled" if pull["cancel"].is_set() else "failed",
                        error=f"The download was interrupted ({exc}). Start it again to continue where it stopped.")


def cancel_pull(name: str) -> bool:
    with _LOCK:
        pull = _PULLS.get(catalog.clean_name(name))
        if not pull or pull["state"] != "running":
            return False
        pull["cancel"].set()
        pull["phase"] = "Cancelling…"
    return True


def dismiss_pull(name: str) -> None:
    """Forget a finished, failed or cancelled download."""
    with _LOCK:
        key = catalog.clean_name(name)
        if key in _PULLS and _PULLS[key]["state"] != "running":
            _PULLS.pop(key)


# --------------------------------------------------------------------------- try it
def clean_messages(value: Any) -> List[Dict[str, str]]:
    if not isinstance(value, list) or not value:
        raise ValueError("Write a message first.")
    out = []
    for m in value[-MAX_CHAT_MESSAGES:]:
        role, content = (m.get("role"), m.get("content")) if isinstance(m, dict) else (None, None)
        if role not in ("user", "assistant") or not isinstance(content, str) or not content.strip():
            raise ValueError("Invalid message.")
        out.append({"role": role, "content": content})
    if sum(len(m["content"]) for m in out) > MAX_CHAT_CHARS:
        raise ValueError("This chat is for short tests. Start a new one, or use Copilot for longer work.")
    if out[-1]["role"] != "user":
        raise ValueError("The last message must be yours.")
    return out


def chat(name: str, messages: List[Dict[str, str]]) -> Iterator[Dict[str, Any]]:
    """Events ``{text}``, ``{thinking}``, ``{done, tokens, tokens_per_s}`` or ``{error}``."""
    response = _open("POST", "/api/chat", {"model": catalog.clean_name(name), "messages": messages, "stream": True}, timeout=300)

    def events() -> Iterator[Dict[str, Any]]:
        try:
            with response:
                for raw in response:
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        continue
                    if event.get("error"):
                        yield {"error": str(event["error"])[:400]}
                        return
                    message = event.get("message") or {}
                    if message.get("thinking"):
                        yield {"thinking": message["thinking"]}
                    if message.get("content"):
                        yield {"text": message["content"]}
                    if event.get("done"):
                        seconds = (event.get("eval_duration") or 0) / 1e9
                        tokens = int(event.get("eval_count") or 0)
                        yield {"done": True, "tokens": tokens, "tokens_per_s": round(tokens / seconds, 1) if seconds else None}
                        return
        except (OSError, ValueError) as exc:
            yield {"error": f"The connection to Ollama was lost ({exc})."}

    return events()
