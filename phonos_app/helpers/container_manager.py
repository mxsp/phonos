"""Server Settings → Containers: manage database, notebook-runtime and model-server containers.

Talks to the Docker Engine API directly over the local socket (``/var/run/docker.sock``,
or ``DOCKER_HOST=unix://…`` / ``tcp://…``) with the standard library, so the optional
``docker`` Python package is not needed.

Safety rules:

* Containers are only ever created from the predefined :data:`TEMPLATES`. The admin picks a
  template and may set a short name, host port, LAN exposure, memory/CPU limit from the
  template's presets and (where the template allows it) GPU. Images, commands,
  environment variables and volumes come from the template only.
* Every action (start/stop/restart/remove/logs/inspect) first inspects the container and
  refuses anything without a ``phonos.managed=true`` label. Containers deployed by the
  Model Library (``phonos.model=<id>``) are listed under Models and can be started,
  stopped, restarted and inspected here, but are removed in the Model Library.
* Generated secrets (database passwords, Jupyter tokens) are returned once, in the result
  of the create job, and are not stored by Phonos.
"""
from __future__ import annotations

import http.client
import io
import json
import logging
import os
import re
import secrets
import socket
import tarfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode

from . import autostart, resource_guard

logger = logging.getLogger(__name__)

KINDS = ("database", "refdb", "notebook", "model")
KIND_PREFIX = {"database": "db", "refdb": "ref", "notebook": "nb", "model": "model"}
SETTING_LABEL = "phonos.setting."
CORE_LABEL = "phonos.core"  # infrastructure Phonos itself depends on (managed Redis)
MANAGED_LABEL = "phonos.managed"
MODEL_LIBRARY_LABEL = "phonos.model"
NOTEBOOK_SESSION_LABEL = "phonos.notebook.session"
NOTEBOOK_ID_LABEL = "phonos.notebook.id"
SANDBOX_LABEL = "phonos.sandbox"
_NOTEBOOK_NAME_PREFIXES = ("phonos-nb-", "phonos-notebook-", "phonos-wolfram-svc", "phonos-sbx-")
_NOTEBOOK_IMAGE_PREFIXES = (
    "phonos/notebook-kernel",
    "phonos-notebook-kernel",
    "phonos/wolfram-svc",
    "phonos-wolfram-svc",
    "phonos/sandbox",
    "quay.io/jupyter/",
    "jupyter/",
)

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
CPU_CHOICES = (0.5, 1.0, 2.0, 4.0, 8.0)
LOG_TAIL_MIN, LOG_TAIL_MAX = 10, 2000
API_TIMEOUT = 15.0
PULL_TIMEOUT = 900.0
BUILD_TIMEOUT = 4 * 3600.0
REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
# Host folders a template may bind-mount must sit below one of these (override with
# PHONOS_CONTAINER_MOUNT_ROOTS, comma separated). Hidden path parts (.ssh, .config) are never allowed.
DEFAULT_MOUNT_ROOTS = ("/srv", "/data", "/mnt", "/media", "/opt", "/home")
FORBIDDEN_MOUNTS = ("/", "/etc", "/proc", "/sys", "/dev", "/boot", "/root", "/run", "/var/run",
                    "/var/lib/docker", "/usr", "/bin", "/sbin", "/lib", "/lib64")


class DockerUnavailable(RuntimeError):
    """The Docker daemon cannot be reached (not installed, not running, no permission)."""


class DockerError(RuntimeError):
    """The Docker daemon answered with an error."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class ContainerNotManaged(LookupError):
    """The container does not exist or is not managed by Phonos."""


# --------------------------------------------------------------------------- templates
def _secret() -> str:
    return secrets.token_urlsafe(18)


def _model_templates() -> List[Dict[str, Any]]:
    """One template per Model Library recipe (deployable, or set up here because it needs mounts)."""
    try:
        from .model_catalog import CATALOG, CONTAINER_PORT, HEALTH_PATH
    except Exception:  # noqa: BLE001 - catalog import must never break this module
        return []
    out = []
    for m in CATALOG:
        if not (m.get("deployable") or m.get("containers")):
            continue
        gpu = m.get("gpu", "optional")
        settings = [{
            "key": mt["key"], "label": mt["label"], "type": "path", "required": bool(mt.get("required")),
            "default": "", "apply": {"mount": mt["target"], "mode": mt.get("mode", "ro")},
            "help": f"Host folder, mounted {'read-only' if mt.get('mode', 'ro') == 'ro' else 'read-write'} at {mt['target']}.",
        } for mt in m.get("mounts") or []]
        out.append({
            "id": f"model-{m['id']}",
            "kind": "model",
            "name": m["name"],
            "description": m.get("task", ""),
            "image": f"phonos/model-{m['id']}",
            "tag": "latest",
            "pull": False,
            "recipe": {"context": "deploy/models", "dockerfile": f"{m['id']}/Dockerfile"},
            "build_hint": "Built from the Phonos recipe in deploy/models on first create (can take a long time).",
            "ports": [{"container": CONTAINER_PORT, "label": "HTTP API"}],
            "default_port": int(m.get("default_port") or 8100),
            "env": {"PHONOS_DEVICE": "cpu"},
            "gpu_env": {"PHONOS_DEVICE": "cuda"},
            "gpu": "required" if gpu == "required" else "optional",
            "volumes": {f"phonos-model-{m['id']}-cache": "/cache"},
            "memory_mb": [4096, 8192, 16384, 32768],
            # smallest preset that covers the model's CPU RAM need (presets are the only valid values)
            "default_memory_mb": next((mb for mb in (4096, 8192, 16384, 32768)
                                       if mb >= float(m.get("cpu_ram_gb") or m.get("min_ram_gb") or 4) * 1024), 32768),
            "healthcheck": None,  # readiness is the recipe server's HEALTH_PATH (see connect)
            "connect": "http://{host}:{port}" + HEALTH_PATH,
            "settings": settings,
            "catalog_id": m["id"],
            "license_note": m.get("weights", "") if m.get("containers") else "",
            "license": m.get("license", ""),
            "requires_acceptance": bool(m.get("requires_acceptance")),
            "terms_url": m.get("terms_url", ""),
        })
    return out


_STATIC_TEMPLATES: List[Dict[str, Any]] = [
    {
        "id": "postgres-16",
        "kind": "database",
        "name": "PostgreSQL 16",
        "description": "Relational database (Alpine image). Database and user: phonos.",
        "image": "postgres",
        "tag": "16-alpine",
        "pull": True,
        "ports": [{"container": 5432, "label": "PostgreSQL"}],
        "default_port": 5433,
        "env": {"POSTGRES_DB": "phonos", "POSTGRES_USER": "phonos"},
        "secrets": {"POSTGRES_PASSWORD": "password"},
        "volumes": {"{name}-data": "/var/lib/postgresql/data"},
        "memory_mb": [512, 1024, 2048, 4096, 8192],
        "default_memory_mb": 1024,
        "healthcheck": {"Test": ["CMD-SHELL", "pg_isready -U phonos -d phonos"], "Interval": 10_000_000_000,
                        "Timeout": 5_000_000_000, "Retries": 5},
        "connect": "postgresql://phonos:{password}@{host}:{port}/phonos",
        "cmd": ["postgres"],
        "settings": [
            {"key": "max_connections", "label": "Max connections", "type": "choice", "default": "100",
             "options": [{"value": v, "label": v} for v in ("50", "100", "200", "500")],
             "apply": {"cmd": ["-c", "max_connections={value}"]}},
            {"key": "shared_buffers", "label": "Shared buffers", "type": "choice", "default": "128MB",
             "options": [{"value": v, "label": v} for v in ("128MB", "256MB", "512MB", "1GB", "2GB")],
             "apply": {"cmd": ["-c", "shared_buffers={value}"]},
             "help": "Keep below about a quarter of the memory limit."},
        ],
    },
    {
        "id": "pgvector-16",
        "kind": "database",
        "name": "PostgreSQL 16 + pgvector",
        "description": "PostgreSQL with the pgvector extension for embedding / similarity search.",
        "image": "pgvector/pgvector",
        "tag": "pg16",
        "pull": True,
        "ports": [{"container": 5432, "label": "PostgreSQL"}],
        "default_port": 5434,
        "env": {"POSTGRES_DB": "phonos", "POSTGRES_USER": "phonos"},
        "secrets": {"POSTGRES_PASSWORD": "password"},
        "volumes": {"{name}-data": "/var/lib/postgresql/data"},
        "memory_mb": [512, 1024, 2048, 4096, 8192],
        "default_memory_mb": 1024,
        "healthcheck": {"Test": ["CMD-SHELL", "pg_isready -U phonos -d phonos"], "Interval": 10_000_000_000,
                        "Timeout": 5_000_000_000, "Retries": 5},
        "connect": "postgresql://phonos:{password}@{host}:{port}/phonos",
        "cmd": ["postgres"],
        "settings": [
            {"key": "max_connections", "label": "Max connections", "type": "choice", "default": "100",
             "options": [{"value": v, "label": v} for v in ("50", "100", "200", "500")],
             "apply": {"cmd": ["-c", "max_connections={value}"]}},
            {"key": "shared_buffers", "label": "Shared buffers", "type": "choice", "default": "128MB",
             "options": [{"value": v, "label": v} for v in ("128MB", "256MB", "512MB", "1GB", "2GB")],
             "apply": {"cmd": ["-c", "shared_buffers={value}"]},
             "help": "Keep below about a quarter of the memory limit."},
        ],
    },
    {
        "id": "redis-7",
        "kind": "database",
        "name": "Redis 7",
        "description": "In-memory key/value store and job queue, password protected, snapshots every minute.",
        "image": "redis",
        "tag": "7-alpine",
        "pull": True,
        "ports": [{"container": 6379, "label": "Redis"}],
        "default_port": 6380,
        "env": {},
        "secrets": {"REDIS_PASSWORD": "password"},
        "cmd": ["sh", "-c", 'exec redis-server --save 60 1 --loglevel warning --requirepass "$REDIS_PASSWORD" '
                '--maxmemory-policy "$REDIS_POLICY"'],
        "settings": [
            {"key": "maxmemory_policy", "label": "Eviction policy", "type": "choice", "default": "noeviction",
             "options": [{"value": "noeviction", "label": "noeviction (job queues)"},
                         {"value": "allkeys-lru", "label": "allkeys-lru (cache)"},
                         {"value": "volatile-lru", "label": "volatile-lru"}],
             "apply": {"env": "REDIS_POLICY"}},
        ],
        "volumes": {"{name}-data": "/data"},
        "memory_mb": [256, 512, 1024, 2048, 4096],
        "default_memory_mb": 512,
        "healthcheck": {"Test": ["CMD-SHELL", 'redis-cli -a "$REDIS_PASSWORD" --no-auth-warning ping | grep -q PONG'],
                        "Interval": 10_000_000_000, "Timeout": 3_000_000_000, "Retries": 5},
        "connect": "redis://:{password}@{host}:{port}/0",
    },
    {
        "id": "notebook-kernel",
        "kind": "notebook",
        "name": "Phonos notebook kernel",
        "description": "The Notebook IDE's Python kernel image (RDKit, Phonos SDK), ZeroMQ ports 5555–5559.",
        "image": "phonos/notebook-kernel",
        "tag": "latest",
        "pull": False,
        "build_hint": "Build it with: docker compose -f docker-compose.notebook.yml build",
        "ports": [{"container": 5555 + i, "label": lbl} for i, lbl in
                  enumerate(("shell", "iopub", "stdin", "control", "heartbeat"))],
        "default_port": 15555,
        "env": {},
        "volumes": {"{name}-work": "/home/notebook/work"},
        "settings": [
            {"key": "work_dir", "label": "Work folder on this server (optional)", "type": "path", "default": "",
             "apply": {"mount": "/home/notebook/work", "mode": "rw"},
             "help": "Empty: a Docker volume. Otherwise a host folder mounted read-write."},
        ],
        "memory_mb": [1024, 2048, 4096, 8192, 16384],
        "default_memory_mb": 2048,
        "gpu": "optional",
        "healthcheck": None,  # the image defines its own HEALTHCHECK
        "connect": "tcp://{host}:{port}",
    },
    {
        "id": "jupyter-scipy",
        "kind": "notebook",
        "name": "JupyterLab (SciPy stack)",
        "description": "Official Jupyter scipy-notebook image: JupyterLab with NumPy, SciPy, pandas, matplotlib.",
        "image": "quay.io/jupyter/scipy-notebook",
        "tag": "latest",
        "pull": True,
        "ports": [{"container": 8888, "label": "JupyterLab"}],
        "default_port": 8890,
        "env": {},
        "secrets": {"JUPYTER_TOKEN": "token"},
        "volumes": {"{name}-work": "/home/jovyan/work"},
        "settings": [
            {"key": "work_dir", "label": "Work folder on this server (optional)", "type": "path", "default": "",
             "apply": {"mount": "/home/jovyan/work", "mode": "rw"},
             "help": "Empty: a Docker volume. Otherwise a host folder mounted read-write (must be writable by uid 1000)."},
        ],
        "memory_mb": [1024, 2048, 4096, 8192, 16384],
        "default_memory_mb": 2048,
        "gpu": None,
        "healthcheck": None,  # the image defines its own HEALTHCHECK
        "connect": "http://{host}:{port}/lab?token={token}",
    },
    {
        "id": "colabfold-db",
        "kind": "refdb",
        "name": "ColabFold / MMseqs2 databases",
        "description": "UniRef30, ColabFoldDB environmental and PDB100 templates for local MSA search "
                       "(ColabFold, AlphaFold 2/3 inputs). Downloads start only when you click Initialise.",
        "image": "phonos/db-colabfold",
        "tag": "latest",
        "pull": False,
        "recipe": {"context": "deploy/databases", "dockerfile": "colabfold/Dockerfile"},
        "build_hint": "Built from the Phonos recipe in deploy/databases on first create.",
        "ports": [{"container": 8000, "label": "Status / MSA API"}],
        "default_port": 8120,
        "env": {"PHONOS_DEVICE": "cpu"},
        "gpu_env": {"PHONOS_DEVICE": "cuda"},
        "gpu": "optional",
        "volumes": {"{name}-data": "/data"},
        "memory_mb": [8192, 16384, 32768, 65536, 131072],
        "default_memory_mb": 32768,
        "healthcheck": None,  # the image defines its own HEALTHCHECK (liveness)
        "connect": "http://{host}:{port}/v1/status",
        "data_api": True,
        "settings": [
            {"key": "databases", "label": "Databases", "type": "multi", "required": True,
             "default": ["uniref30", "envdb", "pdb100"],
             "options": [{"value": "uniref30", "label": "UniRef30 2302 (~180 GB)"},
                         {"value": "envdb", "label": "ColabFoldDB environmental 202108 (~900 GB)"},
                         {"value": "pdb100", "label": "PDB100 templates 230517 (~30 GB)"},
                         {"value": "pdb_mmcif", "label": "PDB mmCIF mirror via rsync (~250 GB)"}],
             "apply": {"env": "PHONOS_DATABASES"}},
            {"key": "build_index", "label": "Build MMseqs2 indexes", "type": "bool", "default": True,
             "apply": {"env": "PHONOS_BUILD_INDEX"},
             "help": "Faster searches; roughly doubles the disk space."},
            {"key": "data_dir", "label": "Data folder on this server (optional)", "type": "path", "default": "",
             "apply": {"mount": "/data", "mode": "rw"},
             "help": "Empty: a Docker volume. A folder on a large SSD is recommended. An existing ColabFold "
                     "database folder is recognised (setup_databases.sh marker files)."},
        ],
    },
]


def templates() -> List[Dict[str, Any]]:
    return _STATIC_TEMPLATES + _library_templates() + _model_templates()


def _library_templates() -> List[Dict[str, Any]]:
    """The Ollama engine and the local databases: created in the Model Library, managed like any other container."""
    try:
        from .library_templates import library_templates

        return library_templates()
    except Exception:  # noqa: BLE001 - a broken recipe folder must never break this module
        logger.exception("Model Library container templates are unavailable")
        return []


def get_template(template_id: str) -> Optional[Dict[str, Any]]:
    return next((t for t in templates() if t["id"] == template_id), None)


def public_templates() -> List[Dict[str, Any]]:
    """Templates as shown to the admin UI (no internal fields such as commands)."""
    out = []
    for t in templates():
        out.append({
            "id": t["id"], "kind": t["kind"], "name": t["name"], "description": t["description"],
            "image": _image_ref(t), "pull": t["pull"], "build_hint": t.get("build_hint", ""),
            "ports": t["ports"], "default_port": t["default_port"],
            "memory_mb": t["memory_mb"], "default_memory_mb": t["default_memory_mb"],
            "cpus": list(CPU_CHOICES), "gpu": t.get("gpu"),
            "settings": [{k: v for k, v in st.items() if k != "apply"} for st in t.get("settings") or []],
            "recipe": bool(t.get("recipe")), "data_api": bool(t.get("data_api")),
            "registrable": bool(t.get("catalog_id")), "license_note": t.get("license_note", ""),
            # created from its own Model Library tab, not from the generic "New from template" form
            "library": bool(t.get("fixed_name")), "local_only": bool(t.get("local_only")),
        })
    return out


# --------------------------------------------------------------------------- Docker Engine API
class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


def _docker_endpoint() -> Tuple[str, str]:
    """('unix', path) or ('tcp', 'host:port') from DOCKER_HOST, defaulting to the local socket."""
    host = (os.environ.get("DOCKER_HOST") or "").strip()
    if host.startswith("tcp://"):
        return "tcp", host[len("tcp://"):].rstrip("/")
    if host.startswith("unix://"):
        return "unix", host[len("unix://"):]
    return "unix", "/var/run/docker.sock"


class DockerAPI:
    """Minimal Docker Engine API client (only the calls this module needs)."""

    def __init__(self, endpoint: Optional[Tuple[str, str]] = None):
        self.kind, self.address = endpoint or _docker_endpoint()

    def _conn(self, timeout: float) -> http.client.HTTPConnection:
        if self.kind == "tcp":
            h, _, p = self.address.rpartition(":")
            return http.client.HTTPConnection(h or self.address, int(p) if p.isdigit() else 2375, timeout=timeout)
        return _UnixHTTPConnection(self.address, timeout)

    def request(self, method: str, path: str, params: Optional[Dict[str, Any]] = None,
                body: Any = None, timeout: float = API_TIMEOUT) -> Tuple[int, bytes]:
        if params:
            path = f"{path}?{urlencode(params)}"
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if self.kind == "unix" and not os.path.exists(self.address):
            raise DockerUnavailable("Docker is not installed or not running on this server (no Docker socket).")
        try:
            conn = self._conn(timeout)
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            conn.close()
        except PermissionError as exc:
            raise DockerUnavailable(
                "Permission denied on the Docker socket. Add the user running Phonos to the 'docker' group "
                "and restart Phonos.") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise DockerUnavailable(f"Docker daemon not reachable: {exc}") from exc
        return resp.status, raw

    def stream(self, method: str, path: str, params: Optional[Dict[str, Any]] = None, data: Optional[bytes] = None,
               content_type: str = "application/json", timeout: float = PULL_TIMEOUT, on_line=None) -> int:
        """Send ``data`` and feed each JSON line of a streamed answer (pull/build progress) to ``on_line``.

        Raises :class:`DockerError` for HTTP errors and for in-band ``{"error": ...}`` lines.
        """
        if params:
            path = f"{path}?{urlencode(params)}"
        if self.kind == "unix" and not os.path.exists(self.address):
            raise DockerUnavailable("Docker is not installed or not running on this server (no Docker socket).")
        try:
            conn = self._conn(timeout)
            conn.request(method, path, body=data, headers={"Content-Type": content_type} if data is not None else {})
            resp = conn.getresponse()
            if resp.status != 200:
                raw = resp.read()
                conn.close()
                raise DockerError(resp.status, _error_message(raw, resp.status))
            for line in resp:
                _stream_line(line, on_line)
            conn.close()
        except PermissionError as exc:
            raise DockerUnavailable("Permission denied on the Docker socket.") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise DockerUnavailable(f"Docker daemon not reachable: {exc}") from exc
        return 200

    def json(self, method: str, path: str, params=None, body=None, timeout: float = API_TIMEOUT,
             ok=(200, 201, 204, 304)) -> Any:
        status, raw = self.request(method, path, params, body, timeout)
        if status not in ok:
            raise DockerError(status, _error_message(raw, status))
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return raw


def _stream_line(line: bytes, on_line=None) -> None:
    try:
        msg = json.loads(line)
    except ValueError:
        return
    if not isinstance(msg, dict):
        return
    if msg.get("error"):
        raise DockerError(500, str(msg["error"]).strip()[:600])
    if on_line:
        on_line(msg)


def _error_message(raw: bytes, status: int) -> str:
    try:
        msg = json.loads(raw).get("message") or ""
    except (ValueError, AttributeError):
        msg = raw.decode("utf-8", "replace")
    return (msg or f"Docker returned HTTP {status}").strip()[:400]


_client: Optional[DockerAPI] = None


def client() -> DockerAPI:
    """Shared client; tests replace it with :func:`set_client`."""
    global _client
    if _client is None:
        _client = DockerAPI()
    return _client


def set_client(c: Optional[DockerAPI]) -> None:
    global _client
    _client = c


def status() -> Dict[str, Any]:
    """``{"available": bool, "detail": str, ...}`` — never raises."""
    try:
        v = client().json("GET", "/version", timeout=5)
    except (DockerUnavailable, DockerError) as exc:
        return {"available": False, "detail": str(exc)}
    v = v if isinstance(v, dict) else {}
    return {"available": True, "detail": "OK", "version": v.get("Version"), "api_version": v.get("ApiVersion"),
            "os": v.get("Os"), "arch": v.get("Arch")}


# --------------------------------------------------------------------------- listing
def _short(cid: str) -> str:
    return (cid or "")[:12]


def _health_from_status(s: str) -> Optional[str]:
    s = (s or "").lower()
    if "(healthy)" in s:
        return "healthy"
    if "(unhealthy)" in s:
        return "unhealthy"
    if "health: starting" in s:
        return "starting"
    return None


def _is_notebook_sandbox(labels: Dict[str, str], name: str = "", image: str = "") -> bool:
    if labels.get(SANDBOX_LABEL) or labels.get("phonos.sandbox.image"):
        return True
    clean_name = (name or "").lstrip("/").lower()
    if clean_name.startswith("phonos-sbx-"):
        return True
    clean_img = (image or "").strip().lower()
    if clean_img.startswith("phonos/sandbox"):
        return True
    return False


def _is_notebook_kernel(labels: Dict[str, str], name: str = "", image: str = "") -> bool:
    if labels.get(NOTEBOOK_SESSION_LABEL) or labels.get(NOTEBOOK_ID_LABEL) or _is_notebook_sandbox(labels, name=name, image=image):
        return True
    if any(str(k).startswith("phonos.notebook.") for k in labels):
        return True
    clean_name = (name or "").lstrip("/").lower()
    if any(clean_name.startswith(p) for p in _NOTEBOOK_NAME_PREFIXES):
        return True
    clean_img = (image or "").strip().lower()
    if any(clean_img.startswith(p) for p in _NOTEBOOK_IMAGE_PREFIXES):
        return True
    return False


def _kind_of(labels: Dict[str, str], name: str = "", image: str = "") -> Optional[str]:
    if labels.get(MANAGED_LABEL) == "true" and labels.get("phonos.kind") in KINDS:
        return labels["phonos.kind"]
    if labels.get(MODEL_LIBRARY_LABEL):
        return "model"
    if labels.get("phonos.kind") == "notebook" or _is_notebook_kernel(labels, name=name, image=image):
        return "notebook"
    return None


def _managed_by(labels: Dict[str, str], name: str = "", image: str = "") -> str:
    if labels.get(MANAGED_LABEL) == "true":
        return "containers"
    if labels.get(MODEL_LIBRARY_LABEL):
        return "model_library"
    if _is_notebook_sandbox(labels, name=name, image=image):
        return "notebook_sandbox"
    if _is_notebook_kernel(labels, name=name, image=image) or labels.get("phonos.kind") == "notebook":
        return "notebook_kernel"
    return "other"


def _summary(c: Dict[str, Any], other: bool = False) -> Optional[Dict[str, Any]]:
    labels = c.get("Labels") or {}
    names = c.get("Names") or []
    name = (names[0] if names else "").lstrip("/")
    image = c.get("Image", "")
    kind = _kind_of(labels, name=name, image=image) or ("other" if other else None)
    if not kind:
        return None
    managed_by = _managed_by(labels, name=name, image=image)
    ports = []
    for p in c.get("Ports") or []:
        if p.get("PublicPort"):
            ports.append({"container": p.get("PrivatePort"), "host": p.get("PublicPort"),
                          "ip": p.get("IP") or "", "proto": p.get("Type") or "tcp"})
    # Docker lists IPv4 and IPv6 bindings separately; keep one row per host port.
    seen, uniq = set(), []
    for p in sorted(ports, key=lambda x: (x["host"], ":" in x["ip"])):
        if p["host"] not in seen:
            seen.add(p["host"])
            uniq.append(p)
    template = (
        labels.get("phonos.template")
        or (f"model-{labels[MODEL_LIBRARY_LABEL]}" if labels.get(MODEL_LIBRARY_LABEL) else "")
        or ("notebook-sandbox" if managed_by == "notebook_sandbox" else "")
        or ("notebook-kernel" if managed_by == "notebook_kernel" else "")
    )
    out = {
        "id": _short(c.get("Id", "")),
        "name": name,
        "kind": kind,
        "template": template,
        "managed_by": managed_by,
        "model_id": labels.get(MODEL_LIBRARY_LABEL, ""),
        "compose_project": labels.get("com.docker.compose.project", ""),
        "core": labels.get(CORE_LABEL) == "true",
        "image": image,
        "state": c.get("State", ""),
        "status": c.get("Status", ""),
        "health": _health_from_status(c.get("Status", "")),
        "ports": uniq,
        "created": c.get("Created"),
        "expose_lan": labels.get("phonos.expose_lan") == "true" or any(p["ip"] in ("0.0.0.0", "::") for p in uniq),
        "autostart": autostart.enabled(name) if autostart.is_own(labels) else None,
    }
    if kind == "notebook":
        out["notebook_id"] = labels.get(NOTEBOOK_ID_LABEL, "")
        out["notebook_session"] = labels.get(NOTEBOOK_SESSION_LABEL, "")
        out["notebook_user"] = labels.get("phonos.notebook.user", "")
        out["notebook_project"] = labels.get("phonos.notebook.project", "")
        out["notebook_runtime"] = (
            labels.get("phonos.notebook.runtime_level")
            or labels.get("phonos.notebook.language", "")
        )
    return out


def _list_raw(label: Optional[str]) -> List[Dict[str, Any]]:
    params = {"all": "1"}
    if label:
        params["filters"] = json.dumps({"label": [label]})
    return client().json("GET", "/containers/json", params=params) or []


def _cpu_mem(stats: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"cpu_percent": None, "mem_bytes": None, "mem_limit": None, "mem_percent": None}
    try:
        cpu, pre = stats.get("cpu_stats") or {}, stats.get("precpu_stats") or {}
        cpu_delta = cpu["cpu_usage"]["total_usage"] - (pre.get("cpu_usage") or {}).get("total_usage", 0)
        sys_delta = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
        ncpu = cpu.get("online_cpus") or len(cpu["cpu_usage"].get("percpu_usage") or []) or 1
        if sys_delta > 0 and cpu_delta >= 0:
            out["cpu_percent"] = round(cpu_delta / sys_delta * ncpu * 100.0, 1)
    except (KeyError, TypeError):
        pass
    mem = stats.get("memory_stats") or {}
    if mem.get("usage") is not None:
        st = mem.get("stats") or {}
        used = mem["usage"] - st.get("inactive_file", st.get("cache", 0))
        out["mem_bytes"] = max(0, used)
        out["mem_limit"] = mem.get("limit")
        if mem.get("limit"):
            out["mem_percent"] = round(out["mem_bytes"] / mem["limit"] * 100.0, 1)
    return out


def _stats_for(cid: str) -> Dict[str, Any]:
    try:
        s = client().json("GET", f"/containers/{quote(cid)}/stats", params={"stream": "false"}, timeout=8)
        return _cpu_mem(s if isinstance(s, dict) else {})
    except (DockerUnavailable, DockerError):
        return _cpu_mem({})


def list_containers(with_stats: bool = False) -> Dict[str, Any]:
    """Phonos-managed, Model Library and other Docker containers on this host, grouped by kind.

    Containers without Phonos labels (older installs, compose stacks, anything else) are listed
    under ``other``: admins can start, stop, read logs of and remove them, nothing more.
    Raises :class:`DockerUnavailable` when the daemon cannot be reached.
    """
    rows: Dict[str, Dict[str, Any]] = {}
    for c in _list_raw(None):
        s = _summary(c, other=True)
        if s and s["id"] not in rows:
            rows[s["id"]] = s
    items = sorted(rows.values(), key=lambda r: r["name"])
    if with_stats:
        running = [r for r in items if r["state"] == "running"]
        if running:
            with ThreadPoolExecutor(max_workers=min(8, len(running))) as pool:
                for r, st in zip(running, pool.map(lambda r: _stats_for(r["id"]), running)):
                    r.update(st)
    grouped = {k: [r for r in items if r["kind"] == k] for k in KINDS + ("other",)}
    return {"containers": grouped, "count": len(items)}


# --------------------------------------------------------------------------- single container
def validate_ref(ref: str) -> str:
    ref = (ref or "").strip()
    if not REF_RE.match(ref):
        raise ValueError("Invalid container id.")
    return ref


def _inspect_managed(ref: str, allow_other: bool = False) -> Dict[str, Any]:
    ref = validate_ref(ref)
    try:
        info = client().json("GET", f"/containers/{quote(ref)}/json")
    except DockerError as exc:
        if exc.status == 404:
            raise ContainerNotManaged("Container not found.") from exc
        raise
    cfg = (info or {}).get("Config") or {}
    labels = cfg.get("Labels") or {}
    cname = ((info or {}).get("Name") or "").lstrip("/")
    cimg = cfg.get("Image", "")
    if not _kind_of(labels, name=cname, image=cimg) and not allow_other:
        raise ContainerNotManaged("Container not found.")  # same answer: do not reveal foreign containers
    return info


def inspect(ref: str) -> Dict[str, Any]:
    info = _inspect_managed(ref, allow_other=True)
    cfg, st = info.get("Config") or {}, info.get("State") or {}
    labels = cfg.get("Labels") or {}
    health = st.get("Health") or {}
    host = info.get("HostConfig") or {}
    cname = (info.get("Name") or "").lstrip("/")
    cimg = cfg.get("Image", "")
    kind = _kind_of(labels, name=cname, image=cimg) or "other"
    managed_by = _managed_by(labels, name=cname, image=cimg)
    return {
        "id": _short(info.get("Id", "")),
        "name": cname,
        "kind": kind,
        "template": labels.get("phonos.template") or ("notebook-kernel" if managed_by == "notebook_kernel" else ""),
        "managed_by": managed_by,
        "image": cimg,
        "notebook_id": labels.get(NOTEBOOK_ID_LABEL, ""),
        "notebook_session": labels.get(NOTEBOOK_SESSION_LABEL, ""),
        "notebook_user": labels.get("phonos.notebook.user", ""),
        "notebook_project": labels.get("phonos.notebook.project", ""),
        "notebook_runtime": labels.get("phonos.notebook.runtime_level") or labels.get("phonos.notebook.language", ""),
        "state": st.get("Status", ""),
        "started_at": st.get("StartedAt"),
        "exit_code": st.get("ExitCode"),
        # Why it stopped, for crashes with a known meaning (132 = illegal CPU instruction, 137 = out of memory, ...)
        "exit_reason": (resource_guard.explain_exit_code(st.get("ExitCode") or 0)
                        if st.get("Status") in ("exited", "dead") else ""),
        "error": st.get("Error") or "",
        "restart_count": info.get("RestartCount", 0),
        "health": {
            "status": health.get("Status"),
            "failing_streak": health.get("FailingStreak"),
            "log": [{"exit": h.get("ExitCode"), "output": (h.get("Output") or "")[-300:], "end": h.get("End")}
                    for h in (health.get("Log") or [])[-3:]],
        } if health else None,
        "memory_limit": host.get("Memory") or None,
        "cpus": (host.get("NanoCpus") or 0) / 1e9 or None,
        "created_by": labels.get("phonos.created_by", ""),
        "created_at": labels.get("phonos.created_at", ""),
        "mounts": [{"type": m.get("Type"), "source": m.get("Name") or m.get("Source"), "target": m.get("Destination"),
                    "read_only": not m.get("RW", True)} for m in info.get("Mounts") or []],
        "data_api": bool((get_template(labels.get("phonos.template", "")) or {}).get("data_api")),
        "registrable": bool(labels.get(MODEL_LIBRARY_LABEL)) or labels.get("phonos.template", "").startswith("model-"),
    }


def action(ref: str, verb: str) -> Dict[str, Any]:
    if verb not in ("start", "stop", "restart"):
        raise ValueError("Unknown action.")
    info = _inspect_managed(ref, allow_other=True)
    cid = info["Id"]
    labels = (info.get("Config") or {}).get("Labels") or {}
    if verb == "start" and not (info.get("State") or {}).get("Running") and resource_guard._is_guarded(labels):
        memory = int((info.get("HostConfig") or {}).get("Memory") or 0)
        if memory:
            resource_guard.check_local(memory, name=(info.get("Name") or "").lstrip("/"))
    params = {"t": "10"} if verb in ("stop", "restart") else None
    # 304 = already started/stopped: report success, nothing to do.
    client().json("POST", f"/containers/{quote(cid)}/{verb}", params=params, timeout=40)
    return {"id": _short(cid), "action": verb}


def set_autostart(ref: str, on: bool, actor: str = "") -> Dict[str, Any]:
    """Put a Phonos container in (or take it out of) autostart: started when Phonos starts."""
    if not isinstance(on, bool):
        raise ValueError("autostart must be true or false.")
    info = _inspect_managed(ref, allow_other=True)
    labels = (info.get("Config") or {}).get("Labels") or {}
    if not autostart.is_own(labels):
        raise ValueError("Only containers created by Phonos can be put in autostart.")
    name = (info.get("Name") or "").lstrip("/")
    if on and resource_guard._is_guarded(labels):
        memory = int((info.get("HostConfig") or {}).get("Memory") or 0)
        if not memory:
            raise ValueError("This model container has no memory limit (older Phonos version); redeploy it first.")
    # Docker must not restart it by itself either way (older containers may still carry a policy).
    client().json("POST", f"/containers/{quote(info['Id'])}/update", body={"RestartPolicy": {"Name": "no"}})
    return dict(autostart.set_enabled(name, on, actor), id=_short(info["Id"]))


def remove(ref: str, delete_data: bool = False, confirm_core: bool = False) -> Dict[str, Any]:
    """Stop and delete a container listed in the panel.

    * Phonos containers: ``delete_data`` also deletes the named volumes this module created.
    * Model Library containers: removed here too; the route clears the Model Library record.
    * The core Redis: only with ``confirm_core`` (Phonos loses Redis until it is restarted,
      which creates it again from ``.data/redis.json``).
    * Other containers: deleted with their anonymous volumes; named volumes are always kept,
      since another program may still use them.
    """
    info = _inspect_managed(ref, allow_other=True)
    labels = (info.get("Config") or {}).get("Labels") or {}
    if labels.get(CORE_LABEL) == "true" and not confirm_core:
        raise ValueError("Phonos itself uses this Redis. Confirm to remove it anyway; it is created again when Phonos starts.")
    cid = info["Id"]
    volumes = [m.get("Name") for m in info.get("Mounts") or [] if m.get("Type") == "volume" and m.get("Name")]
    client().json("DELETE", f"/containers/{quote(cid)}", params={"force": "1", "v": "1"}, timeout=40)
    autostart.forget((info.get("Name") or "").lstrip("/"))
    removed = []
    if delete_data and labels.get(MANAGED_LABEL) == "true":
        for v in volumes:
            # Only volumes this module created carry the managed label.
            try:
                vi = client().json("GET", f"/volumes/{quote(v)}")
                if ((vi or {}).get("Labels") or {}).get(MANAGED_LABEL) == "true":
                    client().json("DELETE", f"/volumes/{quote(v)}")
                    removed.append(v)
            except DockerError as exc:
                logger.warning("Could not remove volume %s: %s", v, exc)
    managed_by = "containers" if labels.get(MANAGED_LABEL) == "true" else \
        ("model_library" if labels.get(MODEL_LIBRARY_LABEL) else "other")
    return {"id": _short(cid), "name": (info.get("Name") or "").lstrip("/"), "managed_by": managed_by,
            "model_id": labels.get(MODEL_LIBRARY_LABEL, ""), "core": labels.get(CORE_LABEL) == "true",
            "removed_volumes": removed, "kept_volumes": [v for v in volumes if v not in removed]}


def _demux(raw: bytes) -> str:
    """Docker multiplexes stdout/stderr with 8-byte frame headers when the container has no TTY."""
    out, i = [], 0
    while i + 8 <= len(raw) and raw[i] in (0, 1, 2) and raw[i + 1:i + 4] == b"\x00\x00\x00":
        size = int.from_bytes(raw[i + 4:i + 8], "big")
        out.append(raw[i + 8:i + 8 + size])
        i += 8 + size
    if i == 0:
        return raw.decode("utf-8", "replace")
    return b"".join(out).decode("utf-8", "replace")


def logs(ref: str, tail: int = 200) -> Dict[str, Any]:
    info = _inspect_managed(ref, allow_other=True)
    tail = max(LOG_TAIL_MIN, min(LOG_TAIL_MAX, int(tail)))
    status_code, raw = client().request(
        "GET", f"/containers/{quote(info['Id'])}/logs",
        params={"stdout": "1", "stderr": "1", "tail": str(tail), "timestamps": "1"}, timeout=20)
    if status_code != 200:
        raise DockerError(status_code, _error_message(raw, status_code))
    tty = bool((info.get("Config") or {}).get("Tty"))
    text = raw.decode("utf-8", "replace") if tty else _demux(raw)
    return {"id": _short(info["Id"]), "tail": tail, "logs": text[-200_000:]}


# --------------------------------------------------------------------------- create (validated)
def _published_host_ports(exclude_id: str = "") -> set:
    used = set()
    try:
        for c in client().json("GET", "/containers/json", params={"all": "1"}) or []:
            if exclude_id and c.get("Id", "").startswith(exclude_id):
                continue
            for p in c.get("Ports") or []:
                if p.get("PublicPort"):
                    used.add(int(p["PublicPort"]))
    except DockerError:
        pass
    return used


def mount_roots() -> List[str]:
    raw = os.environ.get("PHONOS_CONTAINER_MOUNT_ROOTS", "")
    roots = [r.strip() for r in raw.split(",") if r.strip()] if raw.strip() else list(DEFAULT_MOUNT_ROOTS)
    return [os.path.normpath(r) for r in roots if r.startswith("/")]


def validate_host_path(value: str, label: str = "Path") -> str:
    """A host folder that a template may bind-mount. Returns the normalised path or raises ValueError."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) > 400 or not raw.startswith("/") or "\x00" in raw or "\n" in raw:
        raise ValueError(f"{label}: use an absolute folder path.")
    if any(part in ("..", ".") for part in raw.split("/")):
        raise ValueError(f"{label}: '..' is not allowed.")
    path = os.path.normpath(raw)
    if any(part.startswith(".") for part in path.split("/") if part):
        raise ValueError(f"{label}: hidden folders are not allowed.")
    roots = mount_roots()

    def under_root(p: str) -> bool:
        return any(p != r and p.startswith(r.rstrip("/") + "/") for r in roots)

    if path in FORBIDDEN_MOUNTS or any(path == f or path.startswith(f + "/") for f in FORBIDDEN_MOUNTS[1:]) \
            or not under_root(path):
        raise ValueError(f"{label}: must be a folder below {', '.join(roots)} (set PHONOS_CONTAINER_MOUNT_ROOTS to change).")
    data_dir = os.path.normpath(os.path.join(REPO_ROOT, ".data"))
    if path == REPO_ROOT or path.startswith(REPO_ROOT + "/"):
        raise ValueError(f"{label}: the Phonos installation folder cannot be mounted.")
    if path.startswith(data_dir + "/") or path == data_dir:
        raise ValueError(f"{label}: the Phonos data folder cannot be mounted.")
    if client().kind == "unix":  # local daemon: the folder must exist on this machine
        real = os.path.realpath(path)
        if not os.path.isdir(real):
            raise ValueError(f"{label}: folder {path} does not exist on this server.")
        if real != path and not under_root(real):
            raise ValueError(f"{label}: {path} points outside the allowed folders.")
    return path


def _clean_setting(st: Dict[str, Any], value: Any) -> Any:
    label, kind = st["label"], st["type"]
    if value is None:
        value = st.get("default")
    if kind == "choice":
        allowed = [o["value"] for o in st["options"]]
        value = str(value)
        if value not in allowed:
            raise ValueError(f"{label}: choose one of {', '.join(allowed)}.")
        return value
    if kind == "multi":
        allowed = [o["value"] for o in st["options"]]
        if isinstance(value, str):
            value = [v for v in value.split(",") if v]
        if not isinstance(value, list) or not all(isinstance(v, str) and v in allowed for v in value):
            raise ValueError(f"{label}: unknown option.")
        value = [v for v in allowed if v in value]  # canonical order, no duplicates
        if st.get("required") and not value:
            raise ValueError(f"{label}: choose at least one.")
        return value
    if kind == "bool":
        if isinstance(value, str) and value in ("true", "false"):
            value = value == "true"
        if not isinstance(value, bool):
            raise ValueError(f"{label}: must be true or false.")
        return value
    if kind == "path":
        path = validate_host_path(value if isinstance(value, str) else "", label)
        if st.get("required") and not path:
            raise ValueError(f"{label} is required.")
        return path
    raise ValueError(f"{label}: unsupported setting type.")


def validate_settings(tpl: Dict[str, Any], values: Any) -> Dict[str, Any]:
    values = values if values is not None else {}
    if not isinstance(values, dict):
        raise ValueError("settings must be an object.")
    schema = {st["key"]: st for st in tpl.get("settings") or []}
    extra = set(values) - set(schema)
    if extra:
        raise ValueError(f"Unknown setting(s): {', '.join(sorted(extra))}.")
    return {key: _clean_setting(st, values.get(key)) for key, st in schema.items()}


def validate_create(data: Dict[str, Any]) -> Dict[str, Any]:
    """Validate a create request against its template. Returns a normalized spec or raises ValueError."""
    if not isinstance(data, dict):
        raise ValueError("Invalid request.")
    allowed = {"template", "name", "host_port", "expose_lan", "memory_mb", "cpus", "gpu", "settings", "autostart"}
    extra = set(data) - allowed
    if extra:
        raise ValueError(f"Unknown field(s): {', '.join(sorted(extra))}.")
    tpl = get_template(str(data.get("template") or ""))
    if not tpl:
        raise ValueError("Unknown template.")
    # One-per-server services (Ollama engine, local databases) always use their own name.
    name = tpl.get("fixed_name") or str(data.get("name") or "").strip().lower()
    if not NAME_RE.match(name):
        raise ValueError("Name: 2–31 characters, lowercase letters, digits and dashes, starting with a letter or digit.")
    nports = len(tpl["ports"])
    try:
        port = int(data.get("host_port") or tpl["default_port"])
    except (TypeError, ValueError):
        raise ValueError("Host port must be a number.") from None
    if port < 1024 or port + nports - 1 > 65535:
        raise ValueError("Host port must be between 1024 and 65535.")
    try:
        mem = int(data.get("memory_mb") or tpl["default_memory_mb"])
    except (TypeError, ValueError):
        raise ValueError("Invalid memory limit.") from None
    if mem not in tpl["memory_mb"]:
        raise ValueError("Memory limit must be one of the template's presets.")
    try:
        cpus = float(data.get("cpus") or 1.0)
    except (TypeError, ValueError):
        raise ValueError("Invalid CPU limit.") from None
    if cpus not in CPU_CHOICES:
        raise ValueError("CPU limit must be one of the presets.")
    gpu_mode = tpl.get("gpu")
    gpu = bool(data.get("gpu")) or gpu_mode == "required"
    if gpu and not gpu_mode:
        raise ValueError("This template does not support GPUs.")
    expose = data.get("expose_lan", False)
    if not isinstance(expose, bool):
        raise ValueError("expose_lan must be true or false.")
    if expose and tpl.get("local_only"):
        raise ValueError(f"{tpl['name']} has no user accounts of its own, so Phonos keeps it on this server only.")
    settings = validate_settings(tpl, data.get("settings"))
    autostart_on = data.get("autostart", False)
    if not isinstance(autostart_on, bool):
        raise ValueError("autostart must be true or false.")
    return {"template": tpl, "name": name, "container_name": f"phonos-{KIND_PREFIX[tpl['kind']]}-{name}",
            "host_port": port, "memory_mb": mem, "cpus": cpus, "gpu": gpu, "expose_lan": expose,
            "settings": settings, "autostart": autostart_on}


def _image_ref(tpl: Dict[str, Any], gpu: bool = False) -> str:
    tag = tpl["tag"]
    if tpl.get("recipe") and tpl.get("gpu") == "optional" and not tpl.get("catalog_id"):
        device = "cuda" if gpu else "cpu"  # one image per device for Phonos-built database recipes
        tag = device if tag == "latest" else f"{tag}-{device}"
    return f"{tpl['image']}:{tag}"


def _image_present(image: str) -> bool:
    status_code, _ = client().request("GET", f"/images/{quote(image, safe='/:')}/json")
    return status_code == 200


def _pull(image: str, tag: str, progress=None) -> None:
    def line(msg):
        if progress and msg.get("status"):
            progress(f"Pulling {image}:{tag}: {msg['status']} {msg.get('progress', '')}".strip()[:160])

    try:
        client().stream("POST", "/images/create", params={"fromImage": image, "tag": tag}, timeout=PULL_TIMEOUT,
                        on_line=line)
    except DockerError as exc:
        raise DockerError(exc.status, f"Pull failed: {exc}"[:400]) from exc


def _recipe_tar(context: str) -> bytes:
    """The recipe folder as an uncompressed tar (Docker build context), without caches."""
    root = os.path.normpath(os.path.join(REPO_ROOT, context))
    if not root.startswith(os.path.join(REPO_ROOT, "deploy") + os.sep) or not os.path.isdir(root):
        raise ValueError(f"Recipe folder {context} is missing.")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__" and not d.startswith("."))
            for f in sorted(filenames):
                if f.endswith((".pyc", ".pyo")):
                    continue
                full = os.path.join(dirpath, f)
                tar.add(full, arcname=os.path.relpath(full, root), recursive=False)
    return buf.getvalue()


def _build(tpl: Dict[str, Any], image: str, gpu: bool, progress=None) -> None:
    recipe = tpl["recipe"]
    dockerfile_path = os.path.join(REPO_ROOT, recipe["context"], recipe["dockerfile"])
    if not os.path.isfile(dockerfile_path):
        raise ValueError(f"Recipe {recipe['context']}/{recipe['dockerfile']} is missing.")
    buildargs: Dict[str, str] = {"DEVICE": "cuda" if gpu else "cpu"}
    if gpu and tpl.get("kind") == "model":
        try:
            if "TORCH_CUDA" in open(dockerfile_path, encoding="utf-8").read():
                from .model_catalog import detect_gpus
                from .model_deploy import _cc_value, torch_cuda_for

                ccs = [c for c in (_cc_value(g.get("compute_capability")) for g in detect_gpus()) if c]
                torch_cuda = torch_cuda_for(max(ccs) if ccs else None)
                if torch_cuda != "cu124":
                    buildargs["TORCH_CUDA"] = torch_cuda
        except Exception:  # noqa: BLE001 - fall back to recipe default
            pass
    params = {"t": image, "dockerfile": recipe["dockerfile"], "pull": "1", "rm": "1", "forcerm": "1",
              "buildargs": json.dumps(buildargs)}
    build_cap = min(8 * 1024 ** 3, resource_guard.safe_cap(resource_guard.host_memory()["total"]) or 8 * 1024 ** 3)
    params.update(memory=str(build_cap), memswap=str(build_cap))  # build steps (pip, compilers) stay bounded too

    recent_lines: List[str] = []

    def line(msg):
        text = (msg.get("stream") or msg.get("status") or "").strip()
        if text:
            recent_lines.append(text[:400])
            if len(recent_lines) > 120:
                del recent_lines[:40]
        if progress and text:
            progress(f"Building {image}: {text}"[:160])

    try:
        client().stream("POST", "/build", params=params, data=_recipe_tar(recipe["context"]),
                        content_type="application/x-tar", timeout=BUILD_TIMEOUT, on_line=line)
    except DockerError as exc:
        detail = ""
        if recent_lines:
            try:
                from .model_deploy import summarize_deploy_error

                detail = summarize_deploy_error(recent_lines)
            except Exception:  # noqa: BLE001
                detail = ""
        msg = f"Build failed: {exc}"
        if detail and detail.lower() not in msg.lower():
            msg = f"{msg} — {detail}"
        raise DockerError(exc.status, msg[:600]) from exc


def build_create_body(spec: Dict[str, Any], actor: str = "", keep_secrets: Optional[Dict[str, str]] = None,
                      extra_labels: Optional[Dict[str, str]] = None) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Docker ``POST /containers/create`` body from a validated spec, plus generated secrets."""
    tpl = spec["template"]
    settings = spec.get("settings") or {}
    bind_ip = "0.0.0.0" if spec["expose_lan"] else "127.0.0.1"
    env = dict(tpl.get("env") or {})
    if spec["gpu"]:
        env.update(tpl.get("gpu_env") or {})
    keep = keep_secrets or {}
    generated = {k: keep.get(k) or _secret() for k in (tpl.get("secrets") or {})}
    env.update(generated)
    exposed, bindings = {}, {}
    for i, p in enumerate(tpl["ports"]):
        key = f"{p['container']}/tcp"
        exposed[key] = {}
        bindings[key] = [{"HostIp": bind_ip, "HostPort": str(spec["host_port"] + i)}]
    cmd = list(tpl.get("cmd") or [])
    bind_targets: Dict[str, Dict[str, Any]] = {}
    labels = {
        MANAGED_LABEL: "true",
        "phonos.kind": tpl["kind"],
        "phonos.template": tpl["id"],
        "phonos.expose_lan": "true" if spec["expose_lan"] else "false",
        "phonos.created_by": str(actor or "")[:80],
        "phonos.created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    labels.update({k: v for k, v in (extra_labels or {}).items() if k.startswith("phonos.")})
    for st in tpl.get("settings") or []:
        value = settings.get(st["key"], st.get("default"))
        apply = st.get("apply") or {}
        text = ",".join(value) if isinstance(value, list) else ("1" if value is True else "0" if value is False else str(value or ""))
        labels[SETTING_LABEL + st["key"]] = ",".join(value) if isinstance(value, list) else \
            ("true" if value is True else "false" if value is False else str(value or ""))
        if "env" in apply:
            env[apply["env"]] = text
        if "cmd" in apply:
            cmd += [a.replace("{value}", text) for a in apply["cmd"]]
        if "mount" in apply and value:
            bind_targets[apply["mount"]] = {"Type": "bind", "Source": value, "Target": apply["mount"],
                                            "ReadOnly": apply.get("mode", "ro") == "ro"}
    mounts = []
    for vol, target in (tpl.get("volumes") or {}).items():
        if target in bind_targets:
            continue  # a host folder replaces the default volume
        mounts.append({"Type": "volume", "Source": vol.replace("{name}", spec["container_name"]), "Target": target})
    mounts += list(bind_targets.values())
    host_config: Dict[str, Any] = {
        "PortBindings": bindings,
        "Mounts": mounts,
        "NanoCpus": int(spec["cpus"] * 1e9),
        "SecurityOpt": ["no-new-privileges:true"],
        "LogConfig": {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}},
    }
    # Hard limit without extra swap and restart policy "no": Docker never starts a Phonos container by
    # itself; Phonos starts the ones in autostart when Phonos starts (helpers/autostart.py). Model servers are
    # also the first the kernel kills when memory runs out (helpers/resource_guard.py).
    host_config.update(resource_guard.host_config(spec["memory_mb"] * 1024 * 1024, model=tpl["kind"] == "model"))
    if tpl.get("hardened"):  # nothing but its data volume is writable, and it holds no Linux capabilities
        host_config.update(CapDrop=["ALL"], ReadonlyRootfs=True, PidsLimit=int(tpl.get("pids") or 512),
                           Tmpfs={"/tmp": f"rw,nosuid,nodev,size={int(tpl.get('tmp_mb') or 256)}m,mode=1777"})
    if spec["gpu"]:
        host_config["DeviceRequests"] = [{"Driver": "nvidia", "Count": -1, "Capabilities": [["gpu"]]}]
        labels["phonos.gpu"] = "true"
    if tpl.get("kind") == "model":
        # Match model_deploy so local MSA/database URLs via host.docker.internal resolve on Linux Docker.
        host_config["ExtraHosts"] = ["host.docker.internal:host-gateway"]
    body: Dict[str, Any] = {
        "Image": _image_ref(tpl, spec["gpu"]),
        "Env": [f"{k}={v}" for k, v in env.items()],
        "ExposedPorts": exposed,
        "Labels": labels,
        "HostConfig": host_config,
    }
    if cmd:
        body["Cmd"] = cmd
    if tpl.get("healthcheck"):
        body["Healthcheck"] = dict(tpl["healthcheck"])
    return body, generated


def _connection_info(spec: Dict[str, Any], generated: Dict[str, str]) -> Dict[str, Any]:
    tpl = spec["template"]
    fmt = {"host": "<this-server>" if spec["expose_lan"] else "127.0.0.1", "port": spec["host_port"]}
    for env_name, role in (tpl.get("secrets") or {}).items():
        fmt[role] = quote(generated[env_name], safe="")
    try:
        url = tpl.get("connect", "").format(**fmt)
    except (KeyError, IndexError):
        url = ""
    return {"url": url, "secrets": {role: generated[k] for k, role in (tpl.get("secrets") or {}).items()}}


def _ensure_image(spec: Dict[str, Any], say) -> None:
    tpl = spec["template"]
    image = _image_ref(tpl, spec["gpu"])
    if _image_present(image):
        return
    if tpl.get("recipe"):
        say(f"Building {image} from the Phonos recipe (can take a long time)")
        _build(tpl, image, spec["gpu"], progress=say)
    elif tpl["pull"]:
        say(f"Pulling {image} (can take a few minutes)")
        name, _, tag = image.rpartition(":")
        _pull(name, tag, progress=say)
    else:
        raise ValueError(f"Image {image} is not on this server. {tpl.get('build_hint', '')}".strip())


def _create_and_start(spec: Dict[str, Any], actor: str, say, keep_secrets=None, name: Optional[str] = None,
                      extra_labels: Optional[Dict[str, str]] = None):
    tpl = spec["template"]
    for vol, target in (tpl.get("volumes") or {}).items():
        if any((st.get("apply") or {}).get("mount") == target and spec["settings"].get(st["key"])
               for st in tpl.get("settings") or []):
            continue
        # Label new volumes so "delete data" may remove them later; existing ones are reused as-is.
        client().json("POST", "/volumes/create",
                      body={"Name": vol.replace("{name}", spec["container_name"]), "Labels": {MANAGED_LABEL: "true"}})
    say("Creating container")
    body, generated = build_create_body(spec, actor, keep_secrets, extra_labels)
    try:
        created = client().json("POST", "/containers/create", params={"name": name or spec["container_name"]}, body=body)
    except DockerError as exc:
        if exc.status == 409:
            raise ValueError(f"A container named {spec['container_name']} already exists.") from exc
        raise
    cid = created["Id"]
    say("Starting container")
    try:
        client().json("POST", f"/containers/{quote(cid)}/start", timeout=40)
    except DockerError as exc:
        # Leave nothing half-made behind (e.g. "port is already allocated").
        try:
            client().json("DELETE", f"/containers/{quote(cid)}", params={"force": "1"})
        except (DockerError, DockerUnavailable):
            pass
        raise DockerError(exc.status, f"Container could not start: {exc}") from exc
    return cid, generated


def create(spec: Dict[str, Any], actor: str = "", progress=None) -> Dict[str, Any]:
    """Pull or build (if needed), create and start a container from a validated spec."""
    say = progress or (lambda msg: None)
    tpl = spec["template"]
    wanted = {spec["host_port"] + i for i in range(len(tpl["ports"]))}
    clash = sorted(wanted & _published_host_ports())
    if clash:
        raise ValueError(f"Host port {clash[0]} is already used by another container.")
    resource_guard.check_local(spec["memory_mb"] * 1024 * 1024, name=spec["container_name"],
                               model=tpl["kind"] == "model")
    _ensure_image(spec, say)
    cid, generated = _create_and_start(spec, actor, say)
    autostart.set_enabled(spec["container_name"], bool(spec.get("autostart")), actor=actor)
    return {"id": _short(cid), "name": spec["container_name"], "connection": _connection_info(spec, generated)}


# --------------------------------------------------------------------------- settings / reconfigure
def _settings_from_labels(tpl: Dict[str, Any], labels: Dict[str, str]) -> Dict[str, Any]:
    out = {}
    for st in tpl.get("settings") or []:
        raw = labels.get(SETTING_LABEL + st["key"])
        if raw is None:
            out[st["key"]] = st.get("default")
        elif st["type"] == "multi":
            out[st["key"]] = [v for v in raw.split(",") if v]
        elif st["type"] == "bool":
            out[st["key"]] = raw == "true"
        else:
            out[st["key"]] = raw
    return out


def current_config(ref: str) -> Dict[str, Any]:
    """The editable configuration of a Phonos-created container (for the settings form)."""
    info = _inspect_managed(ref)
    labels = (info.get("Config") or {}).get("Labels") or {}
    if labels.get(MANAGED_LABEL) != "true":
        raise ValueError("This container belongs to the Model Library. Change it there.")
    if labels.get(CORE_LABEL) == "true":
        raise ValueError("Phonos manages this Redis itself; its settings cannot be changed here.")
    tpl = get_template(labels.get("phonos.template", ""))
    if not tpl:
        raise ValueError("The template of this container no longer exists.")
    host = info.get("HostConfig") or {}
    first = f"{tpl['ports'][0]['container']}/tcp"
    binding = ((host.get("PortBindings") or {}).get(first) or [{}])[0]
    name = (info.get("Name") or "").lstrip("/")
    return {
        "id": _short(info["Id"]), "container_name": name, "template": tpl["id"],
        "name": name.split("-", 2)[-1] if name.count("-") >= 2 else name,
        "host_port": int(binding.get("HostPort") or tpl["default_port"]),
        "expose_lan": binding.get("HostIp") in ("0.0.0.0", "::", ""),
        "memory_mb": int((host.get("Memory") or 0) / 1024 / 1024) or tpl["default_memory_mb"],
        "cpus": (host.get("NanoCpus") or 1e9) / 1e9,
        "gpu": bool(host.get("DeviceRequests")),
        "settings": _settings_from_labels(tpl, labels),
    }


def plan_reconfigure(ref: str, data: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
    """Validate new settings for an existing container. Returns (old config, new spec, mode).

    mode is "none", "live" (memory/CPU only: applied in place) or "recreate".
    """
    old = current_config(ref)
    if not isinstance(data, dict):
        raise ValueError("Invalid request.")
    extra = set(data) - {"host_port", "expose_lan", "memory_mb", "cpus", "gpu", "settings"}
    if extra:
        raise ValueError(f"Unknown field(s): {', '.join(sorted(extra))}.")
    merged = {k: old[k] for k in ("host_port", "expose_lan", "memory_mb", "cpus", "gpu")}
    merged.update({k: v for k, v in data.items() if k != "settings"})
    settings = dict(old["settings"])
    settings.update(data.get("settings") or {})
    spec = validate_create(dict(merged, template=old["template"], name=old["name"], settings=settings))
    if spec["container_name"] != old["container_name"]:
        raise ValueError("This container's name does not follow the Phonos naming scheme; recreate it instead.")
    changed = {k for k in ("host_port", "expose_lan", "gpu") if spec[k] != old[k]}
    if spec["settings"] != old["settings"]:
        changed.add("settings")
    resources = spec["memory_mb"] != old["memory_mb"] or spec["cpus"] != old["cpus"]
    mode = "recreate" if changed else ("live" if resources else "none")
    return old, spec, mode


def apply_live(ref: str, spec: Dict[str, Any]) -> Dict[str, Any]:
    info = _inspect_managed(ref)
    mem = spec["memory_mb"] * 1024 * 1024
    name = (info.get("Name") or "").lstrip("/")
    resource_guard.check_local(mem, name=name, model=spec["template"]["kind"] == "model")
    client().json("POST", f"/containers/{quote(info['Id'])}/update",
                  body={"Memory": mem, "MemorySwap": mem, "NanoCpus": int(spec["cpus"] * 1e9)})
    return {"id": _short(info["Id"]), "mode": "live"}


def recreate(ref: str, spec: Dict[str, Any], actor: str = "", progress=None) -> Dict[str, Any]:
    """Replace the container with one built from ``spec``; volumes and generated secrets are kept.

    The old container is renamed and stopped first and only removed once the new one runs,
    so a failure puts the old one back.
    """
    say = progress or (lambda msg: None)
    info = _inspect_managed(ref)
    old_id, name = info["Id"], (info.get("Name") or "").lstrip("/")
    was_running = (info.get("State") or {}).get("Status") == "running"
    tpl = spec["template"]
    clash = sorted({spec["host_port"] + i for i in range(len(tpl["ports"]))} & _published_host_ports(exclude_id=old_id))
    if clash:
        raise ValueError(f"Host port {clash[0]} is already used by another container.")
    resource_guard.check_local(spec["memory_mb"] * 1024 * 1024, name=name, model=tpl["kind"] == "model")
    keep = {}
    for item in (info.get("Config") or {}).get("Env") or []:
        k, _, v = item.partition("=")
        if k in (tpl.get("secrets") or {}):
            keep[k] = v
    _ensure_image(spec, say)
    backup = f"{name}-old-{uuid.uuid4().hex[:6]}"
    say("Stopping the current container")
    client().json("POST", f"/containers/{quote(old_id)}/rename", params={"name": backup})
    client().json("POST", f"/containers/{quote(old_id)}/stop", params={"t": "20"}, timeout=60)
    try:
        cid, _ = _create_and_start(spec, actor, say, keep_secrets=keep, name=name)
    except Exception:
        say("Restoring the previous container")
        try:
            client().json("POST", f"/containers/{quote(old_id)}/rename", params={"name": name})
            if was_running:
                client().json("POST", f"/containers/{quote(old_id)}/start", timeout=40)
        except (DockerError, DockerUnavailable) as exc:
            logger.error("Could not restore %s after a failed reconfigure: %s", name, exc)
        raise
    client().json("DELETE", f"/containers/{quote(old_id)}", params={"force": "1"}, timeout=40)
    return {"id": _short(cid), "name": name, "mode": "recreate"}


# --------------------------------------------------------------------------- data API / model registration
def _host_url(info: Dict[str, Any], container_port: int) -> str:
    """http://127.0.0.1:<host port> for a published container port (works for LAN-exposed ones too)."""
    ports = ((info.get("NetworkSettings") or {}).get("Ports") or {}).get(f"{container_port}/tcp") or []
    for b in ports:
        if b.get("HostPort"):
            return f"http://127.0.0.1:{int(b['HostPort'])}"
    raise ValueError("The container's API port is not published (is it running?).")


def _http_json(method: str, url: str, body: Any = None, timeout: float = 5.0) -> Tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "User-Agent": "phonos-containers/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed 127.0.0.1 URL
            raw = resp.read()
            status_code = resp.status
    except urllib.error.HTTPError as exc:
        raw, status_code = exc.read(), exc.code
    except (OSError, ValueError) as exc:
        raise ValueError(f"The container API is not answering yet: {exc}") from exc
    try:
        return status_code, json.loads(raw or b"null")
    except ValueError:
        return status_code, {"detail": raw.decode("utf-8", "replace")[:300]}


def _data_container(ref: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    info = _inspect_managed(ref)
    labels = (info.get("Config") or {}).get("Labels") or {}
    tpl = get_template(labels.get("phonos.template", ""))
    if not tpl or not tpl.get("data_api"):
        raise ValueError("This container has no database status API.")
    return info, tpl


def data_status(ref: str) -> Dict[str, Any]:
    info, tpl = _data_container(ref)
    if (info.get("State") or {}).get("Status") != "running":
        return {"available": False, "detail": "Start the container to see the database status."}
    code, body = _http_json("GET", _host_url(info, tpl["ports"][0]["container"]) + "/v1/status")
    if code != 200 or not isinstance(body, dict):
        return {"available": False, "detail": f"Status API answered HTTP {code}."}
    return dict(body, available=True)


def data_initialise(ref: str) -> Dict[str, Any]:
    info, tpl = _data_container(ref)
    if (info.get("State") or {}).get("Status") != "running":
        raise ValueError("Start the container first.")
    code, body = _http_json("POST", _host_url(info, tpl["ports"][0]["container"]) + "/v1/init", body={})
    if code != 200:
        raise ValueError(f"Initialise was refused: {(body or {}).get('detail') or code}")
    return body if isinstance(body, dict) else {"started": True}


def register_model(ref: str, db, actor_id: Optional[int]) -> Dict[str, Any]:
    """Register a healthy model container as a runnable Phonos custom model (Custom Models)."""
    info = _inspect_managed(ref)
    labels = (info.get("Config") or {}).get("Labels") or {}
    catalog_id = labels.get(MODEL_LIBRARY_LABEL) or (labels.get("phonos.template", "")[len("model-"):]
                                                     if labels.get("phonos.template", "").startswith("model-") else "")
    from .model_catalog import CATALOG_BY_ID, CONTAINER_PORT, HEALTH_PATH, RUN_SPECS

    model = CATALOG_BY_ID.get(catalog_id)
    if not model or catalog_id not in RUN_SPECS:
        raise ValueError("Only model-server containers can be registered.")
    if not actor_id:
        raise ValueError("Sign in again to register models.")
    base = _host_url(info, CONTAINER_PORT)
    code, body = _http_json("GET", base + HEALTH_PATH)
    if code != 200:
        detail = (body or {}).get("error") or (body or {}).get("status") or f"HTTP {code}"
        raise ValueError(f"{model['name']} is not ready yet: {detail}")
    from .model_deploy import _register_custom_model, _set_override, has_live_builtin

    url = base + model["api_path"]
    if has_live_builtin(model):
        # The built-in card runs this model; point it at this container instead of making a
        # duplicate "(self-hosted)" custom card (helpers/model_deploy.has_live_builtin).
        _set_override(db, model, url, actor_id)
        _register_custom_model(db, model, url, actor_id)  # retires any stale duplicate
        return {"model": model["name"], "custom_model_id": None, "url": url,
                "message": f"The built-in {model['name']} card now uses this container."}
    model_id = _register_custom_model(db, model, url, actor_id)
    if not model_id:
        raise ValueError("Registering the custom model failed; see the server log.")
    return {"model": model["name"], "custom_model_id": model_id, "url": url}


# --------------------------------------------------------------------------- background jobs
_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def _start_job(container_name: str, template_id: str, work) -> str:
    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        # Drop finished jobs older than an hour.
        cutoff = time.time() - 3600
        for k in [k for k, j in _JOBS.items() if j["status"] != "running" and j["started"] < cutoff]:
            _JOBS.pop(k, None)
        if any(j["status"] == "running" and j["container_name"] == container_name for j in _JOBS.values()):
            raise ValueError("This container is already being created or changed.")
        _JOBS[job_id] = {"id": job_id, "status": "running", "step": "Queued", "error": "", "result": None,
                         "container_name": container_name, "template": template_id, "started": time.time()}

    def step(msg: str) -> None:
        with _JOBS_LOCK:
            _JOBS[job_id]["step"] = msg

    def run() -> None:
        try:
            result = work(step)
            with _JOBS_LOCK:
                _JOBS[job_id].update(status="done", step="Running", result=result)
        except (ValueError, DockerError, DockerUnavailable) as exc:
            with _JOBS_LOCK:
                _JOBS[job_id].update(status="failed", error=str(exc))
        except Exception as exc:  # noqa: BLE001 - surface any failure to the admin
            logger.exception("Container job %s failed", job_id)
            with _JOBS_LOCK:
                _JOBS[job_id].update(status="failed", error=f"Unexpected error: {exc}")

    threading.Thread(target=run, name=f"container-job-{job_id}", daemon=True).start()
    return job_id


def start_create_job(spec: Dict[str, Any], actor: str = "") -> str:
    return _start_job(spec["container_name"], spec["template"]["id"], lambda step: create(spec, actor, progress=step))


def start_recreate_job(ref: str, spec: Dict[str, Any], actor: str = "") -> str:
    return _start_job(spec["container_name"], spec["template"]["id"],
                      lambda step: recreate(ref, spec, actor, progress=step))


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    """Job state. Generated secrets are handed out once, then removed from memory."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return None
        out = {k: v for k, v in job.items() if k != "started"}
        if job["status"] == "done" and job.get("result"):
            out["result"] = json.loads(json.dumps(job["result"]))
            conn = job["result"].get("connection") or {}
            if conn.get("secrets"):
                conn["secrets"] = {k: "(shown once)" for k in conn["secrets"]}
                conn["url"] = ""
        return out


def newest_job(template_id: str) -> Optional[Dict[str, Any]]:
    """The latest job of a template while it runs or when it failed (so its reason stays visible), else None."""
    with _JOBS_LOCK:
        jobs = [j for j in _JOBS.values() if j["template"] == template_id]
        job = max(jobs, key=lambda j: j["started"], default=None)
        return None if job is None or job["status"] == "done" else {k: job[k] for k in ("id", "status", "step", "error")}


def active_jobs() -> List[Dict[str, Any]]:
    with _JOBS_LOCK:
        return [{"id": j["id"], "container_name": j["container_name"], "template": j["template"], "step": j["step"]}
                for j in _JOBS.values() if j["status"] == "running"]
