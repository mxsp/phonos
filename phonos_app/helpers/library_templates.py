"""Container templates of the Model Library's own services (used by ``container_manager``).

* ``ollama``: the Ollama engine (Model Library -> Ollama).
* ``localdb``: the downloaded databases (Model Library -> Database).

Both exist at most once per server (``fixed_name``), listen on 127.0.0.1 only (``local_only``) and run
without Linux capabilities on a read-only file system (``hardened``). The image tag contains a digest
of the recipe folder, so a changed recipe is offered as an update instead of being ignored.
"""
from __future__ import annotations

import hashlib
import os
from typing import Any, Dict, List

REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

OLLAMA_VERSION = "0.40.21"  # keep in step with deploy/ollama/Dockerfile (a test compares them)
OLLAMA_RECIPE = "deploy/ollama"
OLLAMA_CONTAINER = "phonos-model-ollama"
OLLAMA_VOLUME = "phonos-ollama-models"

LOCALDB_RECIPE = "deploy/databases/library"
LOCALDB_CONTAINER = "phonos-ref-library"
LOCALDB_VOLUME = "phonos-library-databases"
LOCALDB_TOKEN_ENV = "PHONOS_LOCALDB_TOKEN"

_GB = 1024


def _port(env: str, default: int) -> int:
    try:
        value = int(os.environ.get(env, "") or default)
    except ValueError:
        return default
    return value if 1024 <= value <= 65535 else default


def ollama_port() -> int:
    """Not Ollama's own 11434, so an Ollama that already runs on this machine is left alone."""
    return _port("PHONOS_OLLAMA_PORT", 18434)


def localdb_port() -> int:
    return _port("PHONOS_LOCALDB_PORT", 18436)


def recipe_digest(recipe: str) -> str:
    """Short digest over the files of a recipe folder ("missing" when the folder is not there)."""
    root = os.path.join(REPO_ROOT, recipe)
    h = hashlib.sha256()
    found = False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__" and not d.startswith("."))
        for name in sorted(filenames):
            if name.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(dirpath, name)
            h.update(os.path.relpath(full, root).replace(os.sep, "/").encode() + b"\0")
            with open(full, "rb") as fh:
                h.update(fh.read())
            found = True
    return h.hexdigest()[:8] if found else "missing"


def _ollama() -> Dict[str, Any]:
    return {
        "id": "ollama",
        "kind": "model",
        "name": "Ollama",
        "fixed_name": "ollama",
        "local_only": True,
        "hardened": True,
        "pids": 1024,
        "description": "Runs open language models on this server (Model Library → Ollama).",
        "image": "phonos/ollama",
        "tag": f"{OLLAMA_VERSION}-{recipe_digest(OLLAMA_RECIPE)}",
        "pull": False,
        "recipe": {"context": OLLAMA_RECIPE, "dockerfile": "Dockerfile"},
        "build_hint": "Built from the Phonos recipe in deploy/ollama on first install.",
        "ports": [{"container": 11434, "label": "Ollama API"}],
        "default_port": ollama_port(),
        "env": {
            "OLLAMA_HOST": "0.0.0.0:11434",   # inside the container; published on 127.0.0.1 only
            "OLLAMA_MODELS": "/models",
            "HOME": "/models",
            "OLLAMA_NO_CLOUD": "1",           # never hand a prompt to Ollama's cloud models
            "OLLAMA_MAX_LOADED_MODELS": "1",
            "OLLAMA_NUM_PARALLEL": "1",
            "OLLAMA_FLASH_ATTENTION": "1",    # needed for the smaller context cache below
            "OLLAMA_KV_CACHE_TYPE": "q8_0",   # halves the memory a long context takes
            "OLLAMA_NOHISTORY": "1",
        },
        "gpu": "optional",
        "volumes": {OLLAMA_VOLUME: "/models"},
        "memory_mb": [2 * _GB, 3 * _GB, 4 * _GB, 5 * _GB, 6 * _GB, 8 * _GB, 12 * _GB, 16 * _GB, 24 * _GB, 32 * _GB,
                      48 * _GB, 64 * _GB, 96 * _GB, 128 * _GB, 192 * _GB, 256 * _GB],
        "default_memory_mb": 4 * _GB,
        "healthcheck": None,  # the image defines its own
        "connect": "http://{host}:{port}",
        "settings": [
            {"key": "context_length", "label": "Context length", "type": "choice", "default": "16384",
             "options": [{"value": v, "label": label} for v, label in (
                 ("4096", "4K tokens (short questions)"), ("8192", "8K tokens"), ("16384", "16K tokens (Copilot)"),
                 ("32768", "32K tokens"), ("65536", "64K tokens"), ("131072", "128K tokens"))],
             "apply": {"env": "OLLAMA_CONTEXT_LENGTH"},
             "help": "How much text the model sees at once. Copilot needs at least 16K; more takes more memory."},
            {"key": "keep_alive", "label": "Keep a model in memory", "type": "choice", "default": "10m",
             "options": [{"value": "5m", "label": "5 minutes after the last answer"},
                         {"value": "10m", "label": "10 minutes"}, {"value": "1h", "label": "1 hour"},
                         {"value": "-1", "label": "Until Ollama stops"}],
             "apply": {"env": "OLLAMA_KEEP_ALIVE"}},
            {"key": "models_dir", "label": "Model folder on this server (optional)", "type": "path", "default": "",
             "apply": {"mount": "/models", "mode": "rw"},
             "help": "Empty: a Docker volume. Otherwise a folder that user id 10001 may write to."},
        ],
    }


def _localdb() -> Dict[str, Any]:
    return {
        "id": "localdb",
        "kind": "refdb",
        "name": "Local databases",
        "fixed_name": "library",
        "local_only": True,
        "hardened": True,
        "pids": 128,
        "description": "Databases downloaded in Model Library → Database, searchable without internet.",
        "image": "phonos/localdb",
        "tag": recipe_digest(LOCALDB_RECIPE),
        "pull": False,
        "recipe": {"context": LOCALDB_RECIPE, "dockerfile": "Dockerfile"},
        "build_hint": "Built from the Phonos recipe in deploy/databases/library on first use.",
        "ports": [{"container": 8000, "label": "Database API"}],
        "default_port": localdb_port(),
        "env": {"PHONOS_DATA": "/data"},
        "secrets": {LOCALDB_TOKEN_ENV: "token"},
        "gpu": None,
        "volumes": {LOCALDB_VOLUME: "/data"},
        "memory_mb": [512, 1 * _GB, 2 * _GB, 4 * _GB],
        "default_memory_mb": 1 * _GB,
        "healthcheck": None,  # the image defines its own
        "connect": "http://{host}:{port}",
        "settings": [
            {"key": "data_dir", "label": "Data folder on this server (optional)", "type": "path", "default": "",
             "apply": {"mount": "/data", "mode": "rw"},
             "help": "Empty: a Docker volume. Otherwise a folder that user id 10001 may write to."},
        ],
    }


def library_templates() -> List[Dict[str, Any]]:
    return [_ollama(), _localdb()]
