"""Local Remote Workers: machines on the LAN that pair with Phonos and become Model Library deploy targets.

A worker (``phonos_local_worker.py``) finds this server, sends a pairing request with its own CA
certificate and gets this server's client CA certificate back. Both sides show the same 6-digit code
(a hash of both certificates and the request id); an admin approves the request in the Model Library.
From then on Phonos drives the worker's Docker through ``docker --tlsverify -H tcp://<ip>:<port>``
with a client certificate only that worker trusts, and the worker filters what Docker calls it allows.

Storage: pending requests and worker records are JSON lab settings (shared by every server process);
certificates live in ``<data_dir>/remote_workers`` (private keys 0600).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

SERVICE_ID = "phonos-remote-workers"
REQUESTS_KEY = "remote_worker_requests"
WORKERS_KEY = "remote_workers"
REQUEST_TTL = 600          # seconds a pairing request waits for approval
MAX_PENDING = 10
ONLINE_WINDOW = 90         # a worker is online when its last heartbeat is newer than this
MAX_PEM = 8192

_LOCK = threading.RLock()
_NAME_RE = re.compile(r"^[\w .()@+-]{1,80}$", re.UNICODE)


class PairingError(ValueError):
    """Bad pairing request / unknown request (message is safe to show)."""


class Revoked(Exception):
    """Heartbeat from a worker that is no longer paired."""


# --------------------------------------------------------------------------- shared helpers
def pairing_code(worker_ca_pem: str, server_ca_pem: str, request_id: str) -> str:
    """Same formula as ``phonos_local_worker.pairing_code``."""
    material = "\n".join([worker_ca_pem.strip(), server_ca_pem.strip(), request_id]).encode()
    return f"{int(hashlib.sha256(material).hexdigest()[:12], 16) % 1_000_000:06d}"


def _now() -> float:
    return time.time()


def _iso(ts: Optional[float]) -> str:
    if not ts:
        return ""
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).isoformat(timespec="seconds")


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def root_dir() -> Path:
    return Path(os.environ.get("PHONOS_DATA_DIR") or ".data") / "remote_workers"


def _get(db, key: str, default):
    from .lab_accounts import get_lab_setting

    try:
        raw = get_lab_setting(db, key, "")
        val = json.loads(raw) if raw else default
        return val if isinstance(val, type(default)) else default
    except (ValueError, TypeError):
        return default


def _set(db, key: str, value) -> None:
    from .lab_accounts import set_lab_setting

    set_lab_setting(db, key, json.dumps(value))
    db.commit()


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{uuid.uuid4().hex[:6]}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- this server's client identity
def client_paths() -> Dict[str, Path]:
    d = root_dir() / "client"
    return {"dir": d, "ca": d / "ca.pem", "ca_key": d / "ca.key", "cert": d / "cert.pem", "key": d / "key.pem"}


def ensure_client_identity() -> Dict[str, Path]:
    """Client CA + client certificate Phonos presents to workers. Created once, kept forever."""
    p = client_paths()
    if all(p[k].exists() for k in ("ca", "ca_key", "cert", "key")):
        return p
    with _LOCK:
        if all(p[k].exists() for k in ("ca", "ca_key", "cert", "key")):
            return p
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        now = _dt.datetime.now(_dt.timezone.utc)
        ca_key = ec.generate_private_key(ec.SECP256R1())
        prefix = "Phonos Remote Worker Client CA"
        ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,
                                                f"{prefix} ({socket.gethostname()[:64 - len(prefix) - 3]})")])
        ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
              .serial_number(x509.random_serial_number())
              .not_valid_before(now - _dt.timedelta(minutes=5)).not_valid_after(now + _dt.timedelta(days=3650))
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
              .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                           data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                           crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
              .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
              .sign(ca_key, hashes.SHA256()))
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (x509.CertificateBuilder()
                .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "phonos-model-library")]))
                .issuer_name(ca_name).public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - _dt.timedelta(minutes=5)).not_valid_after(now + _dt.timedelta(days=3650))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
                .sign(ca_key, hashes.SHA256()))
        pem = serialization.Encoding.PEM
        priv = (serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        _write_private(p["ca_key"], ca_key.private_bytes(pem, *priv))
        _write_private(p["key"], key.private_bytes(pem, *priv))
        _write_private(p["cert"], cert.public_bytes(pem))
        _write_private(p["ca"], ca.public_bytes(pem))  # written last: its presence marks a complete identity
        try:
            os.chmod(p["dir"], 0o700)
        except OSError:
            pass
    return p


def server_ca_pem() -> str:
    return ensure_client_identity()["ca"].read_text()


def server_id() -> str:
    """Stable identity of this Phonos server for workers: fingerprint of the client CA."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    cert = x509.load_pem_x509_certificate(server_ca_pem().encode())
    return cert.fingerprint(hashes.SHA256()).hex()[:24]


# --------------------------------------------------------------------------- validation
def _validate_ca_pem(pem: str) -> str:
    from cryptography import x509

    pem = (pem or "").strip()
    if not pem or len(pem) > MAX_PEM or "PRIVATE KEY" in pem:
        raise PairingError("Missing or invalid worker certificate.")
    try:
        cert = x509.load_pem_x509_certificate(pem.encode())
        bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    except Exception as exc:  # noqa: BLE001
        raise PairingError("Missing or invalid worker certificate.") from exc
    if not bc.ca:
        raise PairingError("The worker certificate must be a CA certificate.")
    if cert.not_valid_after_utc < _dt.datetime.now(_dt.timezone.utc):
        raise PairingError("The worker certificate has expired.")
    return pem + "\n"


def _clean_addresses(raw) -> List[str]:
    out: List[str] = []
    for a in (raw or [])[:16] if isinstance(raw, list) else []:
        try:
            ip = ipaddress.ip_address(str(a).strip())
        except ValueError:
            continue
        if ip.version == 4 and not ip.is_loopback and not ip.is_unspecified and str(ip) not in out:
            out.append(str(ip))
    return out


def _clean_text(v, limit: int = 80) -> str:
    return re.sub(r"[\x00-\x1f\x7f<>]", "", str(v or ""))[:limit].strip()


def _clean_docker(raw) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {"available": bool(raw.get("available"))}
    for k in ("version", "os", "detail"):
        if raw.get(k) is not None:
            out[k] = _clean_text(raw.get(k), 120)
    for k in ("cpus", "ram_gb"):
        try:
            out[k] = float(raw[k]) if k == "ram_gb" else int(raw[k])
        except (KeyError, TypeError, ValueError):
            pass
    out["gpu_runtime"] = bool(raw.get("gpu_runtime"))
    gpus = []
    for g in (raw.get("gpus") or [])[:8] if isinstance(raw.get("gpus"), list) else []:
        if isinstance(g, dict) and re.match(r"^\d{1,2}\.\d{1,2}$", str(g.get("cc") or "")):
            try:
                vram = float(g.get("vram_gb") or 0)
            except (TypeError, ValueError):
                vram = 0.0
            gpus.append({"name": _clean_text(g.get("name"), 80), "cc": str(g["cc"]), "vram_gb": vram})
    if gpus:
        out["gpus"] = gpus
    return out


def _port(raw) -> int:
    try:
        port = int(raw)
    except (TypeError, ValueError) as exc:
        raise PairingError("Invalid worker port.") from exc
    if not 1024 <= port <= 65535:
        raise PairingError("Invalid worker port.")
    return port


def pick_address(addresses: List[str], remote_addr: str) -> str:
    """Address Phonos uses to reach the worker: the one its request came from when the worker reports it."""
    remote = (remote_addr or "").strip()
    if remote.startswith("::ffff:"):
        remote = remote[7:]
    if remote in addresses:
        return remote
    try:
        if ipaddress.ip_address(remote).is_loopback:
            return "127.0.0.1"  # worker runs on the Phonos machine itself
    except ValueError:
        pass
    return addresses[0] if addresses else remote


_TUNNEL_URL_RE = re.compile(r"^https://[A-Za-z0-9.-]{1,253}(:\d{1,5})?/?$")
INTERNET_REFUSED = ("This Phonos server does not accept remote workers over the internet. An admin can allow it "
                    "in Model Library → Machines in your network (\"Allow remote workers over the internet\").")


def _clean_link(payload: Dict[str, Any]) -> Dict[str, Any]:
    """How the worker is reached: ``lan`` (Phonos dials its address) or ``tunnel`` (Cloudflare Tunnel)."""
    if payload.get("link") != "tunnel":
        return {"link": "lan", "tunnel_mode": "off", "tunnel_url": None, "lan": True}
    url = str(payload.get("tunnel_url") or "").strip()
    return {"link": "tunnel", "tunnel_mode": "named" if payload.get("tunnel_mode") == "named" else "quick",
            "tunnel_url": url.rstrip("/") if _TUNNEL_URL_RE.match(url) else None,
            "lan": payload.get("lan") is not False}


def _is_private(addr: str) -> bool:
    addr = (addr or "").strip()
    if addr.startswith("::ffff:"):
        addr = addr[7:]
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback


def _tunnel_host(url: Optional[str]) -> str:
    from urllib.parse import urlparse

    return (urlparse(url).hostname or "") if url else ""


# --------------------------------------------------------------------------- pairing requests
def _requests(db) -> Dict[str, Dict[str, Any]]:
    reqs = _get(db, REQUESTS_KEY, {})
    now = _now()
    # pending ones expire; answered ones are kept a while so the worker can still read the outcome
    return {k: v for k, v in reqs.items() if isinstance(v, dict) and v.get("expires", 0) > now}


def create_request(db, payload: Dict[str, Any], remote_addr: str) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise PairingError("Invalid request.")
    ca_pem = _validate_ca_pem(payload.get("ca_pem"))
    name = _clean_text(payload.get("name")) or _clean_text(payload.get("hostname")) or "worker"
    if not _NAME_RE.match(name):
        name = re.sub(r"[^\w .()@+-]", "", name)[:80] or "worker"
    port = _port(payload.get("port"))
    addresses = _clean_addresses(payload.get("addresses"))
    link = _clean_link(payload)
    cloud = None
    if payload.get("enrol_token"):
        from . import cloud_workers

        cloud = cloud_workers.take_enrol_token(db, payload.get("enrol_token"))
        if not cloud:
            raise PairingError("This enrol token is unknown, used or expired. Run the cloud GPU setup again in Phonos.")
        link = {"link": "ssh", "tunnel_mode": "off", "tunnel_url": None, "lan": False}
    if link["link"] in ("tunnel", "ssh") or not _is_private(remote_addr):
        from . import remote_links

        if not remote_links.allow_internet(db):  # Phonos-side opt-in for internet workers
            raise PairingError(INTERNET_REFUSED)
    with _LOCK:
        reqs = _requests(db)
        # a worker that restarts pairing replaces its earlier request
        reqs = {k: v for k, v in reqs.items() if not (v.get("state") == "pending" and v.get("ca_pem") == ca_pem)}
        if sum(1 for v in reqs.values() if v.get("state") == "pending") >= MAX_PENDING:
            raise PairingError("Too many pairing requests are waiting. Approve or reject some in the Model Library first.")
        rid = secrets.token_urlsafe(9)
        secret = secrets.token_urlsafe(24)
        sca = server_ca_pem()
        reqs[rid] = {
            "id": rid, "state": "pending", "secret_hash": _sha(secret), "name": name,
            "hostname": _clean_text(payload.get("hostname")), "os": _clean_text(payload.get("os")),
            "worker_version": _clean_text(payload.get("worker_version"), 20), "port": port,
            "addresses": addresses, "remote_addr": _clean_text(remote_addr, 64), "ca_pem": ca_pem,
            "docker": _clean_docker(payload.get("docker")), "code": pairing_code(ca_pem, sca, rid),
            "created": _now(), "expires": _now() + REQUEST_TTL, **link,
        }
        if cloud:
            reqs[rid]["cloud_id"] = cloud["id"]
        _set(db, REQUESTS_KEY, reqs)
    if cloud:
        # Phonos itself installed this worker over an SSH session to a host key it pinned, and handed it the
        # one-time token there: that authenticates the request, so it is approved without comparing a code.
        approve_request(db, rid, cloud.get("name"))
    return {"request_id": rid, "poll_secret": secret, "server_ca_pem": sca, "server_id": server_id(),
            "expires_in": REQUEST_TTL, "auto_approved": bool(cloud)}


def poll_request(db, rid: str, secret: str) -> Dict[str, Any]:
    with _LOCK:
        reqs = _requests(db)
        req = reqs.get(rid)
        if not req or not hmac.compare_digest(req.get("secret_hash", ""), _sha(secret or "")):
            raise PairingError("Unknown or expired pairing request.")
        out: Dict[str, Any] = {"state": req["state"]}
        if req["state"] == "approved":
            out["worker_id"] = req.get("target_id")
            if req.get("token"):
                out["token"] = req.pop("token")  # handed out once
                _set(db, REQUESTS_KEY, reqs)
        return out


def pending_requests(db) -> List[Dict[str, Any]]:
    now = _now()
    out = []
    for r in _requests(db).values():
        if r.get("state") != "pending":
            continue
        out.append({k: r.get(k) for k in ("id", "name", "hostname", "os", "port", "addresses", "remote_addr",
                                          "docker", "code", "worker_version", "link", "tunnel_mode")}
                   | {"address": pick_address(r.get("addresses") or [], r.get("remote_addr") or ""),
                      "created_at": _iso(r.get("created")), "expires_in": max(0, int(r["expires"] - now))})
    return sorted(out, key=lambda r: r["created_at"])


def reject_request(db, rid: str) -> None:
    with _LOCK:
        reqs = _requests(db)
        req = reqs.get(rid)
        if not req or req.get("state") != "pending":
            raise PairingError("Unknown or expired pairing request.")
        req["state"] = "rejected"
        req["expires"] = _now() + 120
        _set(db, REQUESTS_KEY, reqs)


def worker_ca_path(target_id: str) -> Path:
    if not re.match(r"^w-[0-9a-f]{8}$", target_id or ""):
        raise ValueError("Invalid worker id.")
    return root_dir() / target_id / "ca.pem"


def approve_request(db, rid: str, name: Optional[str] = None) -> Dict[str, Any]:
    from . import model_deploy as dep

    with _LOCK, dep._STORE_LOCK:  # noqa: SLF001 - same lock as every model_targets write
        reqs = _requests(db)
        req = reqs.get(rid)
        if not req or req.get("state") != "pending":
            raise PairingError("Unknown or expired pairing request.")
        tid = "w-" + uuid.uuid4().hex[:8]
        tunnel = req.get("link") == "tunnel"
        ssh_link = req.get("link") == "ssh"
        cloud = None
        address = pick_address(req.get("addresses") or [], req.get("remote_addr") or "")
        if not address and not tunnel and not ssh_link:
            raise PairingError("The worker did not report an address Phonos can reach.")
        if ssh_link:
            from . import cloud_workers

            cloud = cloud_workers.get_record(db, req.get("cloud_id") or "")
            if not cloud:
                raise PairingError("The cloud GPU this worker belongs to was removed.")
            link_port = int(cloud["link_port"])
            docker_host = f"tcp://127.0.0.1:{link_port}"  # the SSH link's local end (-L) carries it to the VM
            shown = f"{cloud['host']} (SSH)"
        elif tunnel:
            from . import remote_links

            if not remote_links.allow_internet(db):
                raise PairingError(INTERNET_REFUSED)
            link_port = remote_links.free_port()
            docker_host = f"tcp://127.0.0.1:{link_port}"  # the local link listener carries it into the tunnel
            shown = _tunnel_host(req.get("tunnel_url")) or "Cloudflare Tunnel"
        else:
            link_port = None
            docker_host = f"tcp://{dep._url_host(address)}:{req['port']}"  # noqa: SLF001
            shown = address
        ca_path = worker_ca_path(tid)
        _write_private(ca_path, req["ca_pem"].encode())
        token = secrets.token_urlsafe(32)
        label = _clean_text(name) or req["name"]
        target = {"id": tid, "name": label, "docker_host": docker_host, "address": shown, "kind": "worker"}
        targets = [t for t in dep._get_json(db, "model_targets", []) if isinstance(t, dict)]  # noqa: SLF001
        targets.append(target)
        dep._set_json(db, "model_targets", targets)  # noqa: SLF001
        workers = _get(db, WORKERS_KEY, {})
        workers[tid] = {"token_hash": _sha(token), "hostname": req.get("hostname"), "os": req.get("os"),
                        "port": req["port"], "addresses": req.get("addresses") or [], "docker": req.get("docker") or {},
                        "worker_version": req.get("worker_version"), "paired_at": _now(), "last_seen": _now(),
                        "remote_addr": req.get("remote_addr"), "lan_address": address,
                        "link": req.get("link") or "lan", "tunnel_mode": req.get("tunnel_mode") or "off",
                        "tunnel_url": req.get("tunnel_url"), "link_port": link_port}
        if cloud:
            workers[tid].update(cloud_id=cloud["id"], cloud_host=cloud["host"])
        _set(db, WORKERS_KEY, workers)
        req.update(state="approved", target_id=tid, token=token, expires=_now() + REQUEST_TTL)
        _set(db, REQUESTS_KEY, reqs)
    if cloud:
        from . import cloud_workers

        cloud_workers.attach_target(db, cloud["id"], tid)
    return target


# --------------------------------------------------------------------------- paired workers
def heartbeat(db, token: str, payload: Dict[str, Any], remote_addr: str) -> Dict[str, Any]:
    from . import model_deploy as dep

    if not token:
        raise Revoked("Missing token.")
    th = _sha(token)
    payload = payload if isinstance(payload, dict) else {}
    with _LOCK, dep._STORE_LOCK:  # noqa: SLF001
        workers = _get(db, WORKERS_KEY, {})
        tid = next((k for k, w in workers.items() if hmac.compare_digest(str(w.get("token_hash") or ""), th)), None)
        if not tid:
            raise Revoked("This worker is not paired with this Phonos server.")
        targets = [t for t in dep._get_json(db, "model_targets", []) if isinstance(t, dict)]  # noqa: SLF001
        target = next((t for t in targets if t.get("id") == tid), None)
        if not target:
            workers.pop(tid, None)
            _set(db, WORKERS_KEY, workers)
            raise Revoked("This worker was removed in Phonos.")
        w = workers[tid]
        addresses = _clean_addresses(payload.get("addresses")) or w.get("addresses") or []
        try:
            port = _port(payload.get("port", w.get("port")))
        except PairingError:
            port = int(w.get("port") or 2377)
        link = _clean_link(payload)
        if w.get("link") == "ssh":  # set up by Phonos over SSH; the worker itself only sees loopback
            link = {"link": "ssh", "tunnel_mode": "off", "tunnel_url": None, "lan": False}
        address = str(w.get("pinned_address") or "").strip() or pick_address(addresses, remote_addr)
        w.update(addresses=addresses, port=port, last_seen=_now(), remote_addr=_clean_text(remote_addr, 64),
                 docker=_clean_docker(payload.get("docker")) or w.get("docker") or {},
                 worker_version=_clean_text(payload.get("worker_version"), 20) or w.get("worker_version"),
                 os=_clean_text(payload.get("os")) or w.get("os"), lan_address=address or w.get("lan_address"),
                 **link)
        if link["link"] == "ssh":
            docker_host = f"tcp://127.0.0.1:{int(w.get('link_port') or 0)}"
            shown = target.get("address") or f"{w.get('cloud_host') or 'cloud'} (SSH)"
        elif link["link"] == "tunnel":
            from . import remote_links

            if not w.get("link_port"):
                w["link_port"] = remote_links.free_port()
            docker_host = f"tcp://127.0.0.1:{w['link_port']}"
            shown = _tunnel_host(link["tunnel_url"]) or target.get("address") or "Cloudflare Tunnel"
        else:
            docker_host = f"tcp://{dep._url_host(address)}:{port}"  # noqa: SLF001
            shown = address
        _set(db, WORKERS_KEY, workers)
        changed = bool(shown) and (target.get("address") != shown or target.get("docker_host") != docker_host)
        if changed:
            target.update(address=shown, docker_host=docker_host)
            dep._set_json(db, "model_targets", targets)  # noqa: SLF001
    return {"ok": True, "worker_id": tid, "address_changed": bool(changed), "link": link["link"]}


def forget_worker(db, target_id: str) -> None:
    """Drop a worker's record and certificate (its target is removed by ``model_deploy.delete_target``)."""
    with _LOCK:
        workers = _get(db, WORKERS_KEY, {})
        if workers.pop(target_id, None) is not None:
            _set(db, WORKERS_KEY, workers)
    try:
        from . import cloud_workers

        cloud_workers.on_worker_removed(db, target_id)
    except Exception:  # noqa: BLE001 - removing the worker must not fail on the cloud record
        pass
    try:
        shutil.rmtree(worker_ca_path(target_id).parent, ignore_errors=True)
    except ValueError:
        pass


def is_worker(target: Optional[Dict[str, Any]]) -> bool:
    return bool(target) and target.get("kind") == "worker"


def docker_tls_args(target: Optional[Dict[str, Any]]) -> List[str]:
    """Docker CLI flags for mutual TLS to a paired worker; [] for every other target."""
    if not is_worker(target):
        return []
    p = ensure_client_identity()
    return ["--tlsverify", "--tlscacert", str(worker_ca_path(target["id"])),
            "--tlscert", str(p["cert"]), "--tlskey", str(p["key"])]


def worker_status(db) -> Dict[str, Dict[str, Any]]:
    """Per worker target: online flag, last heartbeat and what it reported (no secrets)."""
    from . import remote_links

    now = _now()
    allowed = remote_links.allow_internet(db)
    links = remote_links.status()["listeners"]
    out = {}
    for tid, w in _get(db, WORKERS_KEY, {}).items():
        last = float(w.get("last_seen") or 0)
        tunnel = w.get("link") == "tunnel"
        ssh_link = w.get("link") == "ssh"
        if ssh_link:
            from . import cloud_workers

            st = cloud_workers.link_state(w.get("cloud_id") or "")["state"]
            link_state = "blocked" if not allowed else ("up" if st in ("up", "elsewhere") else "down")
        elif not tunnel:
            link_state = "lan"
        elif not allowed:
            link_state = "blocked"  # the worker offers a tunnel; Phonos has not allowed internet workers
        elif not w.get("tunnel_url"):
            link_state = "waiting"
        else:
            link_state = "up" if f"link:{tid}" in links else "down"
        out[tid] = {"online": now - last < ONLINE_WINDOW, "last_seen": _iso(last),
                    "last_seen_ago": int(now - last) if last else None, "paired_at": _iso(w.get("paired_at")),
                    "hostname": w.get("hostname") or "", "os": w.get("os") or "", "port": w.get("port"),
                    "addresses": w.get("addresses") or [], "docker": w.get("docker") or {},
                    "worker_version": w.get("worker_version") or "",
                    "link": "ssh" if ssh_link else ("tunnel" if tunnel else "lan"),
                    "cloud_id": w.get("cloud_id") or None, "tunnel_mode": w.get("tunnel_mode") or "off",
                    "tunnel_host": _tunnel_host(w.get("tunnel_url")), "link_state": link_state}
    return out


def annotate_targets(db, targets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    status = worker_status(db)
    return [dict(t, worker=status.get(t["id"], {"online": False})) if is_worker(t) else t for t in targets]


def remote_machines(db) -> Dict[str, Any]:
    """Worker Oversight: paired workers (with the models deployed on each) and waiting pairing requests."""
    from . import model_deploy as dep

    deps = dep.list_deployments(db)
    status = worker_status(db)
    machines = []
    for t in dep.list_targets(db):
        if not is_worker(t):
            continue
        st = status.get(t["id"], {"online": False})
        models = [{"model_id": mid, "status": d.get("status") or "", "port": d.get("port"), "url": d.get("url") or ""}
                  for mid, d in sorted(deps.items()) if d.get("target") == t["id"]]
        machines.append({"id": t["id"], "name": t["name"], "address": t["address"], "docker_host": t["docker_host"],
                         **st, "models": models})
    from . import remote_links

    return {"machines": machines, "pending": pending_requests(db), "allow_internet": remote_links.allow_internet(db)}


def script_path() -> Path:
    return Path(__file__).resolve().parents[2] / "phonos_local_worker.py"


SETUP_SCRIPTS = {"setup.sh": "phonos-worker.sh", "setup.ps1": "phonos-worker.ps1"}
_URL_SAFE = re.compile(r"^https?://[A-Za-z0-9.\-]+(:\d{1,5})?$|^https?://\[[0-9A-Fa-f:.]+\](:\d{1,5})?$")


def setup_script(kind: str, server_url: str) -> Optional[str]:
    """The setup/control script for ``kind`` (setup.sh | setup.ps1) with this server's URL filled in."""
    name = SETUP_SCRIPTS.get(kind)
    if not name:
        return None
    path = Path(__file__).resolve().parents[2] / "deploy" / "remote-worker" / name
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    url = (server_url or "").rstrip("/")
    # the URL lands inside a script the user runs: only a plain scheme://host[:port] is written in
    return text.replace("__PHONOS_URL__", url) if _URL_SAFE.match(url) else text


def hello() -> Dict[str, Any]:
    from ..version import APP_NAME, APP_VERSION

    return {"service": SERVICE_ID, "api": 1, "name": APP_NAME, "version": APP_VERSION, "server_id": server_id(),
            "hostname": socket.gethostname()[:80]}
