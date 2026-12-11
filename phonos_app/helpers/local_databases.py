"""The local databases of the Model Library: one container that downloads, indexes and searches them.

``container_manager`` builds the image (``deploy/databases/library``) and owns the container; this module
knows the catalog, starts the container with the first download, hands every download a disk budget and is
the only client of the container's API. The token of that API stays on the server.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

from . import autostart, library_storage, library_templates
from . import container_manager as cm

logger = logging.getLogger(__name__)

TEMPLATE = "localdb"
NAME = library_templates.LOCALDB_CONTAINER
INNER_PORT = 8000
IMAGE_BYTES = int(0.2e9)
READY_TIMEOUT_S = 60.0
CACHE_S = 5.0
BUSY = ("queued", "downloading", "indexing")
# Larger search databases for structure prediction: set up through their own container form.
OTHER_TEMPLATES = ("colabfold-db",)

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 127.0.0.1 never goes through a proxy
_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[float, Any]] = {}


class LocalUnavailable(RuntimeError):
    """The local databases are not installed, not running or not answering."""


# --------------------------------------------------------------------------- catalog
@lru_cache(maxsize=1)
def catalog() -> Dict[str, Any]:
    path = os.path.join(library_templates.REPO_ROOT, library_templates.LOCALDB_RECIPE, "catalog.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        logger.error("The database catalog is missing: %s", exc)
        return {"packs": [], "allowed_hosts": []}


def pack(pack_id: str) -> Dict[str, Any]:
    found = next((p for p in catalog()["packs"] if p["id"] == pack_id), None)
    if not found:
        raise ValueError("Unknown database.")
    return found


# --------------------------------------------------------------------------- container
def _inspect() -> Optional[Dict[str, Any]]:
    try:
        return cm._inspect_managed(NAME)
    except cm.ContainerNotManaged:
        return None


def _running(info: Optional[Dict[str, Any]]) -> bool:
    return ((info or {}).get("State") or {}).get("Status") == "running"


def _outdated(info: Dict[str, Any]) -> bool:
    image = (info.get("Config") or {}).get("Image") or ""
    return ":" in image and image != cm._image_ref(cm.get_template(TEMPLATE) or {})


def forget_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def _cached(name: str, make):
    now = time.monotonic()
    with _LOCK:
        hit = _CACHE.get(name)
    if hit and now - hit[0] < CACHE_S:
        return hit[1]
    value = make()
    with _LOCK:
        _CACHE[name] = (now, value)
    return value


def _endpoint() -> Tuple[str, str]:
    """``(base url, token)`` of the running container."""
    def find():
        try:
            info = _inspect()
        except (cm.DockerError, cm.DockerUnavailable) as exc:
            raise LocalUnavailable(f"The local databases cannot be reached: {exc}") from exc
        if not info:
            raise LocalUnavailable("No database is installed on this server yet. An administrator can download some in "
                                   "Model Library → Database.")
        if not _running(info):
            raise LocalUnavailable("The local databases are stopped. An administrator can start them in Model Library → Database.")
        env = dict(item.partition("=")[::2] for item in (info.get("Config") or {}).get("Env") or [])
        return cm._host_url(info, INNER_PORT), env.get(library_templates.LOCALDB_TOKEN_ENV, "")

    return _cached("endpoint", find)


def call(method: str, path: str, params: Optional[Dict[str, Any]] = None, body: Any = None, *, raw: bool = False,
         timeout: float = 30.0) -> Any:
    """One request to the container. ``raw``: return ``(bytes, file name)`` instead of JSON.

    Raises LookupError (404), ValueError (400) or LocalUnavailable.
    """
    base, token = _endpoint()
    url = base + path + ("?" + urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")}) if params else "")
    data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method, headers={
        "X-Phonos-Token": token, "Content-Type": "application/octet-stream" if isinstance(body, bytes) else "application/json"})
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            content, name = response.read(), response.headers.get("X-Filename") or ""
    except urllib.error.HTTPError as exc:
        try:
            message = str(json.loads(exc.read(4000)).get("error") or "")
        except (ValueError, AttributeError):
            message = ""
        message = message[:1].upper() + message[1:]
        if exc.code == 404:
            raise LookupError(message or "Not found in the local databases.") from exc
        if exc.code == 400:
            raise ValueError(message or "The local databases refused the request.") from exc
        forget_cache()
        raise LocalUnavailable(message or f"The local databases answered HTTP {exc.code}.") from exc
    except (OSError, ValueError) as exc:
        forget_cache()
        raise LocalUnavailable("The local databases do not answer yet. Try again in a moment.") from exc
    return (content, name) if raw else json.loads(content or b"null")


def _quote(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


# --------------------------------------------------------------------------- state
def _container_status() -> Dict[str, Any]:
    return call("GET", "/v1/status", timeout=15)


def installed() -> Dict[str, List[Dict[str, Any]]]:
    """``{database: [finished packs]}``; raises LocalUnavailable when the container does not answer."""
    state = _cached("status", _container_status)
    rows = {p["id"]: p for p in state["packs"]}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for p in catalog()["packs"]:
        row = rows.get(p["id"]) or {}
        if row.get("installed"):
            out.setdefault(p["database"], []).append(dict(row, name=p["name"]))
    return out


def installed_quiet() -> Dict[str, List[Dict[str, Any]]]:
    """Like :func:`installed`, but empty when nothing is installed or the container is down."""
    try:
        return installed()
    except (LocalUnavailable, LookupError, ValueError):
        return {}


def _folder(info: Optional[Dict[str, Any]]) -> str:
    return str((cm.current_config(NAME).get("settings") or {}).get("data_dir") or "") if info else ""


def status() -> Dict[str, Any]:
    """Everything the Database tab shows; never raises because Docker is missing."""
    docker = cm.status()
    packs = [{k: v for k, v in p.items() if k not in ("files", "indexer")} for p in catalog()["packs"]]
    out: Dict[str, Any] = {"docker": docker, "installed": False, "running": False, "ready": False, "job": None, "error": "",
                           "update_available": False, "packs": packs, "kept_structures": 0, "kept_bytes": 0, "data_dir": "",
                           "disk": None, "others": []}
    if not docker["available"]:
        return out
    out["job"] = cm.newest_job(TEMPLATE)
    out["others"] = _others()
    info = _inspect()
    out["data_dir"] = _folder(info)
    out["disk"] = library_storage.usage(out["data_dir"])
    if not info:
        return out
    out.update(installed=True, running=_running(info), id=cm._short(info["Id"]), update_available=_outdated(info),
               autostart=autostart.enabled(NAME))
    if not out["running"]:
        return out
    try:
        state = _container_status()
    except (LocalUnavailable, LookupError, ValueError) as exc:
        out["error"] = str(exc)
        return out
    out.update(ready=True, kept_structures=state["kept_structures"], kept_bytes=state["kept_bytes"])
    rows = {p["id"]: p for p in state["packs"]}
    for p in packs:
        p.update({k: v for k, v in (rows.get(p["id"]) or {}).items() if k != "id"})
    return out


def _others() -> List[Dict[str, Any]]:
    """The large MSA databases, which have their own container template and set-up form."""
    existing: Dict[str, str] = {}
    try:
        for c in cm.list_containers()["containers"].get("refdb") or []:
            existing[c["template"]] = c["state"]
    except (cm.DockerError, cm.DockerUnavailable):
        pass
    out = []
    for template_id in OTHER_TEMPLATES:
        tpl = cm.get_template(template_id)
        if tpl:
            out.append({"template": template_id, "name": tpl["name"], "description": tpl["description"], "state": existing.get(template_id, "")})
    return out


# --------------------------------------------------------------------------- changes
def _wait_ready(say) -> None:
    say("Waiting for the database service")
    deadline = time.monotonic() + READY_TIMEOUT_S
    while True:
        forget_cache()
        try:
            _container_status()
            return
        except LocalUnavailable as exc:
            if time.monotonic() > deadline:
                raise ValueError(f"The database container started but does not answer: {exc}") from exc
        time.sleep(0.5)


def _spec(data_dir: str) -> Dict[str, Any]:
    return cm.validate_create({"template": TEMPLATE, "settings": {"data_dir": data_dir}, "autostart": True})


def install(pack_id: str, actor: str = "", data_dir: str = "") -> Dict[str, Any]:
    """Download (or update, or continue) one database. Sets the container up on first use."""
    wanted = pack(pack_id)
    info = _inspect()
    if info and data_dir and data_dir != _folder(info):
        raise ValueError("The data folder can only be chosen before the first download. Remove the local databases first to change it.")
    folder = _folder(info) if info else data_dir
    spec = None if info else _spec(data_dir)  # refuses a bad folder before anything starts
    need = int(wanted["peak_bytes"]) + (0 if info else IMAGE_BYTES)
    budget = library_storage.require(need, wanted["name"], folder)

    def begin() -> None:
        call("POST", f"/v1/packs/{_quote(pack_id)}/install", body={"budget": budget})
        forget_cache()

    if info and _running(info) and not _outdated(info):
        begin()
        return {"job_id": None}

    def work(say) -> Dict[str, Any]:
        if spec:
            cm.create(spec, actor, progress=say)
        elif _outdated(info):
            _old, new, _mode = cm.plan_reconfigure(NAME, {})
            cm.recreate(NAME, new, actor, progress=say)
            if not _running(_inspect()):
                cm.action(NAME, "start")
        else:
            say("Starting the database service")
            cm.action(NAME, "start")
        _wait_ready(say)
        begin()
        return {"name": NAME}

    return {"job_id": cm._start_job(NAME, TEMPLATE, work)}


def update_service(actor: str = "") -> str:
    """Replace the container by one built from the current recipe; the databases stay."""
    if any((p.get("job") or {}).get("state") in BUSY for p in status()["packs"]):
        raise ValueError("A database is being installed. Wait for it or cancel it first.")
    _old, spec, _mode = cm.plan_reconfigure(NAME, {})

    def work(say) -> Dict[str, Any]:
        result = cm.recreate(NAME, spec, actor, progress=say)
        _wait_ready(say)
        return result

    return cm._start_job(NAME, TEMPLATE, work)


def service_action(verb: str) -> Dict[str, Any]:
    result = cm.action(NAME, verb)
    forget_cache()
    return result


def cancel(pack_id: str) -> bool:
    pack(pack_id)
    done = bool(call("POST", f"/v1/packs/{_quote(pack_id)}/cancel", body={}).get("cancelled"))
    forget_cache()
    return done


def remove(pack_id: str) -> None:
    pack(pack_id)
    call("DELETE", f"/v1/packs/{_quote(pack_id)}", timeout=120)
    forget_cache()


def remove_all() -> Dict[str, Any]:
    """Delete the container and every downloaded database (a folder the admin chose keeps its files)."""
    result = cm.remove(NAME, delete_data=True)
    forget_cache()
    return result


def downloads() -> List[Dict[str, Any]]:
    """Running installs for the shared progress strip of the Model Library."""
    try:
        rows = {p["id"]: p for p in _cached("status", _container_status)["packs"]}
    except (LocalUnavailable, LookupError, ValueError):
        return []
    out = []
    for p in catalog()["packs"]:
        job = (rows.get(p["id"]) or {}).get("job") or {}
        if job.get("state") in BUSY:
            out.append(dict(job, id=p["id"], name=p["name"]))
    return out


# --------------------------------------------------------------------------- reading
def search(database: str, query: str, limit: int, offset: int, organism: str = "") -> Dict[str, Any]:
    return call("GET", f"/v1/db/{_quote(database)}/search", {"q": query, "limit": limit, "offset": offset, "organism": organism})


def entry(database: str, identifier: str) -> Dict[str, Any]:
    return call("GET", f"/v1/db/{_quote(database)}/entry/{_quote(identifier)}")


def file(database: str, identifier: str, kind: str) -> Tuple[bytes, str]:
    return call("GET", f"/v1/db/{_quote(database)}/file/{_quote(identifier)}", {"format": kind}, raw=True, timeout=60)


def keep_structure(pdb_id: str, kind: str, content: bytes) -> None:
    library_storage.require(len(content), f"the structure {pdb_id}", _folder(_inspect()))
    call("PUT", f"/v1/db/pdb/file/{_quote(pdb_id)}?format={_quote(kind)}", body=content, timeout=60)
    forget_cache()


def unkeep_structure(pdb_id: str) -> None:
    call("DELETE", f"/v1/db/pdb/file/{_quote(pdb_id)}")
    forget_cache()
