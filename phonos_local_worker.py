#!/usr/bin/env python3
"""
Phonos Local Remote Worker

Run this on any machine in your network that has Docker. It finds the Phonos server on
the LAN, pairs with it once (you compare a 6-digit code and approve it in Phonos →
Server Settings → Model Library → Machines in your network), and from then on Phonos's
Model Library can deploy models onto this machine.

Usage:
    pip install cryptography
    python phonos_local_worker.py                    # scan the LAN, pair, serve
    python phonos_local_worker.py --server http://192.168.1.10:5041
    python phonos_local_worker.py --scan-only        # just list Phonos servers found
    python phonos_local_worker.py --reset            # forget the pairing and pair again

Security:
    * Phonos reaches this machine over mutual TLS on --port (default 2377). Each side
      only trusts the other's certificate authority, exchanged during pairing.
    * The pairing code (shown here and in Phonos) is a hash of both certificates, so an
      attacker who intercepts the pairing over plain HTTP produces a different code.
    * Phonos does not get full Docker access: a filter lets through only what deploying a
      model needs (build, run model containers, logs, start/stop/remove them). Privileged
      containers, host mounts, host networking, exec and everything else are refused.
    * Model containers listen on this machine's 127.0.0.1 only; Phonos reaches them through
      the same encrypted link (CONNECT), never over plain network ports.

Internet link (optional, explicit opt-in):
    python phonos_local_worker.py --server https://phonos.example.org --tunnel quick --allow-internet
    Runs cloudflared and carries the mutual-TLS link through a Cloudflare Tunnel (Cloudflare only
    sees encrypted data). Needs a typed confirmation once, and Phonos must allow internet workers.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as _dt
import hashlib
import ipaddress
import json
import logging
import os
import platform
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

WORKER_VERSION = "1.2.0"
API = "/api/remote-workers/v1"
SERVICE_ID = "phonos-remote-workers"
DEFAULT_PORT = 2377
DISCOVERY_PORTS = (5041, 5000, 443, 80, 8080)
HEARTBEAT_INTERVAL = 30
REDISCOVER_AFTER_FAILURES = 4
PAIR_TIMEOUT = 600
MAX_HEAD = 64 * 1024
MAX_CREATE_BODY = 1024 * 1024

# Docker objects Phonos may manage on this machine.
MODEL_LABEL = "phonos.model"
NAME_PREFIX = "phonos-model-"
_VOLUME_RE = re.compile(r"^phonos-model-[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_CONTAINER_NAME_RE = re.compile(r"^/?phonos-model-[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")

log = logging.getLogger("phonos_local_worker")


def cert_cn(prefix: str, host: str) -> str:
    """Certificate common name "<prefix> (<host>)", cut to X.509's 64-character limit. Cloud VMs have long
    host names (computeinstance-e05…), which made the CA creation fail before pairing."""
    room = 64 - len(prefix) - 3
    return f"{prefix} ({host[:room]})" if room > 0 else prefix[:64]


# =========================================================================== pairing code
def pairing_code(worker_ca_pem: str, server_ca_pem: str, request_id: str) -> str:
    """6-digit code both sides display. Phonos computes it the same way (helpers/remote_workers.py)."""
    material = "\n".join([worker_ca_pem.strip(), server_ca_pem.strip(), request_id]).encode()
    return f"{int(hashlib.sha256(material).hexdigest()[:12], 16) % 1_000_000:06d}"


def format_code(code: str) -> str:
    return f"{code[:3]} {code[3:]}"


# =========================================================================== network helpers
def local_ipv4s() -> List[str]:
    """Non-loopback IPv4 addresses of this machine, primary (default route) first."""
    ips: List[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # no packet is sent; picks the default-route interface
            ips.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.append(info[4][0])
    except OSError:
        pass
    out = []
    for ip in ips:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.is_loopback or a.is_link_local or a.is_unspecified or ip in out:
            continue
        out.append(ip)
    return out


def extra_ips() -> List[str]:
    """Additional valid IP addresses from PHONOS_WORKER_EXTRA_IPS (e.g. 10.0.2.2 for a QEMU guest)."""
    raw = os.environ.get("PHONOS_WORKER_EXTRA_IPS", "").strip()
    if not raw:
        return []
    out: List[str] = []
    for tok in raw.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            a = ipaddress.ip_address(tok)
        except ValueError:
            continue
        if a.is_loopback or a.is_unspecified or str(a) in out:
            continue
        out.append(str(a))
    return out


def advertised_ipv4s() -> List[str]:
    """IPv4 addresses advertised during pairing/heartbeats and added to the TLS cert (extra IPs first)."""
    out: List[str] = []
    for ip in extra_ips() + local_ipv4s():
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.version == 4 and str(a) not in out:
            out.append(str(a))
    return out


def _insecure_ctx() -> ssl.SSLContext:
    # Phonos on HTTPS usually has a self-signed certificate. Pairing does not depend on this
    # channel being authentic: the code comparison binds both certificates.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def http_json(method: str, url: str, body: Optional[dict] = None, headers: Optional[Dict[str, str]] = None,
              timeout: float = 10.0) -> Tuple[int, Dict[str, Any]]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", f"phonos-local-worker/{WORKER_VERSION}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_insecure_ctx() if url.startswith("https") else None) as r:
            raw = r.read(1024 * 1024)
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read(1024 * 1024) if e.fp else b""
        status = e.code
    try:
        payload = json.loads(raw.decode() or "{}")
    except ValueError:
        payload = {}
    return status, payload if isinstance(payload, dict) else {}


def probe_server(base: str, timeout: float = 1.5) -> Optional[Dict[str, Any]]:
    try:
        status, info = http_json("GET", base + API + "/hello", timeout=timeout)
    except (OSError, ValueError):
        return None
    if status == 200 and info.get("service") == SERVICE_ID and info.get("server_id"):
        return dict(info, url=base)
    return None


def _port_open(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def discover(ports=DISCOVERY_PORTS, timeout: float = 0.4, extra_hosts: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Find Phonos servers: this machine first, then every host in the /24 of each local IPv4."""
    hosts: List[str] = ["127.0.0.1"] + list(extra_hosts or [])
    for ip in local_ipv4s():
        net = ipaddress.ip_network(f"{ip}/24", strict=False)
        hosts.extend(str(h) for h in net.hosts())
    hosts = list(dict.fromkeys(hosts))

    def check(hp):
        host, port = hp
        if not _port_open(host, port, timeout):
            return None
        schemes = ("https",) if port == 443 else ("http",) if port == 80 else ("http", "https")
        for scheme in schemes:
            info = probe_server(f"{scheme}://{host}:{port}")
            if info:
                return info
        return None

    with ThreadPoolExecutor(max_workers=128) as pool:
        results = [r for r in pool.map(check, [(h, p) for h in hosts for p in ports]) if r]
    by_id: Dict[str, Dict[str, Any]] = {}
    for r in results:  # one entry per server; this machine (127.0.0.1) wins, it is listed first
        by_id.setdefault(r["server_id"], r)
    return list(by_id.values())


# =========================================================================== certificates
def _crypto():
    try:
        from cryptography import x509
    except ImportError:
        sys.exit("This worker needs the 'cryptography' package:  pip install cryptography")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    return x509, hashes, serialization, ec, ExtendedKeyUsageOID, NameOID


def _write_private(path: Path, data: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def ensure_ca(state_dir: Path) -> str:
    """This worker's own certificate authority (signs its TLS server certificate). Returns the CA PEM."""
    x509, hashes, serialization, ec, _eku, NameOID = _crypto()
    ca_pem, ca_key = state_dir / "worker-ca.pem", state_dir / "worker-ca.key"
    if ca_pem.exists() and ca_key.exists():
        return ca_pem.read_text()
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cert_cn("Phonos Local Remote Worker CA", socket.gethostname()))])
    now = _dt.datetime.now(_dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - _dt.timedelta(minutes=5)).not_valid_after(now + _dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                         crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    _write_private(ca_key, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption()))
    _write_private(ca_pem, cert.public_bytes(serialization.Encoding.PEM))
    return ca_pem.read_text()


def ensure_server_cert(state_dir: Path, ips: List[str]) -> Tuple[Path, Path]:
    """TLS server certificate for the Docker proxy, valid for every current IP. Re-issued when they change."""
    x509, hashes, serialization, ec, ExtendedKeyUsageOID, NameOID = _crypto()
    cert_path, key_path = state_dir / "server.pem", state_dir / "server.key"
    want = sorted(set(["127.0.0.1"] + list(ips) + extra_ips()))
    if cert_path.exists() and key_path.exists():
        try:
            cur = x509.load_pem_x509_certificate(cert_path.read_bytes())
            san = cur.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            have = {str(a) for a in san.get_values_for_type(x509.IPAddress)}
            fresh = cur.not_valid_after_utc > _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=14)
            if fresh and set(want) <= have:
                return cert_path, key_path
        except Exception:  # noqa: BLE001 - re-issue on any parse problem
            pass
    ensure_ca(state_dir)
    ca_cert = x509.load_pem_x509_certificate((state_dir / "worker-ca.pem").read_bytes())
    ca_key = serialization.load_pem_private_key((state_dir / "worker-ca.key").read_bytes(), password=None)
    key = ec.generate_private_key(ec.SECP256R1())
    host = socket.gethostname()[:60] or "phonos-worker"
    sans: List[Any] = [x509.DNSName("localhost")]
    if re.match(r"^[A-Za-z0-9.-]+$", host):
        sans.append(x509.DNSName(host))
    sans += [x509.IPAddress(ipaddress.ip_address(ip)) for ip in want]
    now = _dt.datetime.now(_dt.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
            .issuer_name(ca_cert.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - _dt.timedelta(minutes=5)).not_valid_after(now + _dt.timedelta(days=730))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    _write_private(key_path, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
    _write_private(cert_path, cert.public_bytes(serialization.Encoding.PEM))
    log.info("TLS certificate issued for %s", ", ".join(want))
    return cert_path, key_path


# =========================================================================== local Docker
def default_docker_host() -> str:
    env = os.environ.get("DOCKER_HOST", "").strip()
    if env:
        return env
    if os.name == "nt":
        return "npipe:////./pipe/docker_engine"
    candidates = ["/var/run/docker.sock", os.path.expanduser("~/.docker/run/docker.sock")]  # Linux, Docker Desktop
    if os.environ.get("XDG_RUNTIME_DIR"):
        candidates.append(os.path.join(os.environ["XDG_RUNTIME_DIR"], "docker.sock"))  # rootless Docker
    return "unix://" + next((p for p in candidates if os.path.exists(p)), candidates[0])


async def open_docker(docker_host: str) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Raw stream to the local Docker daemon (unix socket, Windows named pipe or plain tcp)."""
    if docker_host.startswith("unix://"):
        return await asyncio.open_unix_connection(docker_host[len("unix://"):], limit=2 ** 20)
    if docker_host.startswith("npipe://"):
        path = docker_host[len("npipe://"):].replace("/", "\\")
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=2 ** 20)
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await loop.create_pipe_connection(lambda: protocol, path)  # type: ignore[attr-defined]
        return reader, asyncio.StreamWriter(transport, protocol, reader, loop)
    if docker_host.startswith("tcp://"):
        hostport = docker_host[len("tcp://"):].rstrip("/")
        host, _, port = hostport.rpartition(":")
        return await asyncio.open_connection(host.strip("[]"), int(port), limit=2 ** 20)
    raise ValueError(f"Unsupported Docker host {docker_host!r} (use unix://, npipe:// or tcp://).")


def _dechunk(body: bytes) -> bytes:
    out, i = bytearray(), 0
    while i < len(body):
        j = body.find(b"\r\n", i)
        if j < 0:
            break
        size = int(body[i:j].split(b";")[0] or b"0", 16)
        if size == 0:
            break
        out += body[j + 2:j + 2 + size]
        i = j + 2 + size + 2
    return bytes(out)


async def _read_http_response(reader: asyncio.StreamReader) -> bytes:
    """Read one HTTP response without depending on the server closing the connection.

    Docker usually honours ``Connection: close``, but waiting for EOF on a keep-alive response
    made the container-label lookup hang until its timeout and closed the client with a bare EOF.
    """
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = await reader.read(4096)
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        if len(buf) > MAX_HEAD + 2 ** 20:
            raise ValueError("Docker response head too large")
    head, sep, rest = bytes(buf).partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split() if lines else []
    method = parts[0].upper() if parts else ""
    try:
        status = int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        status = 0
    headers = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        headers[k.strip().lower()] = v.strip()
    body = bytearray(rest)
    if method != "HEAD" and status not in (204, 304):
        clen = headers.get("content-length", "")
        if clen.isdigit():
            need = int(clen)
            while len(body) < need:
                chunk = await reader.read(min(65536, need - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
            body = body[:need]
        else:
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                body.extend(chunk)
    return head + sep + bytes(body)


async def docker_call(docker_host: str, method: str, path: str, timeout: float = 10.0) -> Tuple[int, Any]:
    """One small JSON request to local Docker (used for info and the label check)."""
    async def run():
        reader, writer = await open_docker(docker_host)
        try:
            writer.write(f"{method} {path} HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n".encode())
            await writer.drain()
            raw = await _read_http_response(reader)
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except (OSError, RuntimeError, asyncio.TimeoutError, ConnectionError):
                pass
        head, _, body = raw.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        status = int(lines[0].split()[1]) if lines and len(lines[0].split()) > 1 else 0
        if any(ln.lower().startswith("transfer-encoding:") and "chunked" in ln.lower() for ln in lines[1:]):
            body = _dechunk(body)
        try:
            return status, json.loads(body.decode() or "null")
        except ValueError:
            return status, None
    return await asyncio.wait_for(run(), timeout)


def docker_summary(docker_host: str) -> Dict[str, Any]:
    try:
        status, info = asyncio.run(docker_call(docker_host, "GET", "/info"))
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "detail": str(exc)[:200]}
    if status != 200 or not isinstance(info, dict):
        return {"available": False, "detail": f"Docker answered HTTP {status}"}
    runtimes = info.get("Runtimes") or {}
    gpu = "nvidia" in {str(k).lower() for k in runtimes} or "nvidia" in str(info.get("DefaultRuntime", "")).lower()
    return {"available": True, "version": info.get("ServerVersion"), "cpus": info.get("NCPU"),
            "ram_gb": round((info.get("MemTotal") or 0) / 1024 ** 3, 1), "gpu_runtime": gpu,
            "os": info.get("OperatingSystem"), "gpus": local_gpus() if gpu else []}


def local_gpus() -> List[Dict[str, Any]]:
    """NVIDIA GPUs of this machine (name, compute capability, memory), so Phonos builds the right CUDA images."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,compute_cap,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    gpus = []
    for line in (out.stdout or "").splitlines()[:8]:
        parts = [x.strip() for x in line.split(",")]
        if len(parts) >= 3:
            try:
                gpus.append({"name": parts[0][:80], "cc": parts[1][:8], "vram_gb": round(float(parts[2]) / 1024, 1)})
            except ValueError:
                continue
    return gpus


# =========================================================================== Docker API policy
class Decision:
    __slots__ = ("allowed", "reason", "container", "check_create")

    def __init__(self, allowed: bool, reason: str = "", container: Optional[str] = None, check_create: bool = False):
        self.allowed, self.reason, self.container, self.check_create = allowed, reason, container, check_create


_VERSION_PREFIX = re.compile(r"^/v\d+(\.\d+)?(?=/)")
_CONTAINER_OP = re.compile(r"^/containers/([^/]+)(?:/(json|logs|start|stop|restart|kill|update|wait|top|stats))?$")


def normalize_path(target: str) -> Tuple[str, Dict[str, List[str]]]:
    path, _, query = target.partition("?")
    path = _VERSION_PREFIX.sub("", urllib.parse.unquote(path))
    path = re.sub(r"/{2,}", "/", path)
    if "/../" in path + "/" or "/./" in path + "/":
        path = "/__invalid__"
    return path.rstrip("/") or "/", urllib.parse.parse_qs(query)


def check_request(method: str, target: str) -> Decision:
    """First pass on method + path. Container ops and creates need a second look (labels / body)."""
    method = method.upper()
    path, query = normalize_path(target)
    if method in ("GET", "HEAD") and path in ("/_ping", "/version", "/info"):
        return Decision(True)
    if method == "POST" and path in ("/build", "/session", "/grpc"):
        return Decision(True)  # build streams the recipe; BuildKit upgrades /session and /grpc
    if method == "GET" and (path == "/images/json" or re.match(r"^/images/.+/json$", path)
                            or re.match(r"^/distribution/.+/json$", path)):
        return Decision(True)
    if method == "POST" and path == "/images/create":
        return Decision(True)  # docker pull of base images
    if method == "GET" and path == "/containers/json":
        return Decision(True)
    if method == "POST" and path == "/containers/create":
        name = (query.get("name") or [""])[0]
        if not _CONTAINER_NAME_RE.match(name):
            return Decision(False, f"Container name must start with {NAME_PREFIX}.")
        return Decision(True, check_create=True)
    m = _CONTAINER_OP.match(path)
    if m:
        op = m.group(2)
        if (method == "DELETE" and op is None) or (method == "GET" and op in ("json", "logs", "top", "stats")) \
                or (method == "POST" and op in ("start", "stop", "restart", "kill", "update", "wait")):
            return Decision(True, container=m.group(1))
        return Decision(False, "This container operation is not allowed.")
    vm = re.match(r"^/volumes/([^/]+)$", path)
    if vm and method in ("GET", "DELETE"):
        if _VOLUME_RE.match(vm.group(1)):
            return Decision(True)
        return Decision(False, f"Only {NAME_PREFIX}* volumes may be touched.")
    if method == "GET" and path == "/volumes":
        return Decision(True)
    if method == "POST" and path == "/volumes/create":
        return Decision(True, check_create=True)
    return Decision(False, f"{method} {path} is not allowed on a Phonos Local Remote Worker.")


def check_volume_create(body: Dict[str, Any]) -> Optional[str]:
    name = str(body.get("Name") or "")
    if not _VOLUME_RE.match(name):
        return f"Only {NAME_PREFIX}* volumes may be created."
    if body.get("Driver") not in (None, "", "local") or body.get("DriverOpts"):
        return "Only plain local volumes may be created."
    return None


def check_container_create(body: Dict[str, Any]) -> Optional[str]:
    """Returns why a ``POST /containers/create`` body is refused, or None when it is allowed."""
    if not isinstance(body, dict):
        return "Invalid container definition."
    labels = body.get("Labels") or {}
    if not isinstance(labels, dict) or not labels.get(MODEL_LABEL):
        return f"Containers must carry the {MODEL_LABEL} label."
    hc = body.get("HostConfig") or {}
    if not isinstance(hc, dict):
        return "Invalid HostConfig."
    if hc.get("Privileged"):
        return "Privileged containers are not allowed."
    for b in hc.get("Binds") or []:
        src = str(b).split(":", 1)[0]
        if not _VOLUME_RE.match(src):
            return f"Only {NAME_PREFIX}* named volumes may be mounted (got {src!r})."
    for m in hc.get("Mounts") or []:
        if not isinstance(m, dict) or m.get("Type") not in ("volume", "tmpfs"):
            return "Only named volume and tmpfs mounts are allowed."
        if m.get("Type") == "volume" and not _VOLUME_RE.match(str(m.get("Source") or "")):
            return f"Only {NAME_PREFIX}* named volumes may be mounted."
        if (m.get("VolumeOptions") or {}).get("DriverConfig"):
            return "Volume driver options are not allowed."
    if hc.get("VolumesFrom"):
        return "volumes-from is not allowed."
    if str(hc.get("NetworkMode") or "default") not in ("default", "bridge"):
        return "Only the default bridge network is allowed."
    for key in ("PidMode", "IpcMode", "UTSMode", "UsernsMode", "CgroupnsMode", "Cgroup"):
        val = str(hc.get(key) or "")
        if val in ("host",) or val.startswith("container:"):
            return f"{key}={val} is not allowed."
    if hc.get("CapAdd"):
        return "Extra capabilities are not allowed."
    if hc.get("Devices") or hc.get("DeviceCgroupRules"):
        return "Device access is not allowed (GPUs go through --gpus)."
    for dr in hc.get("DeviceRequests") or []:
        caps = [c for group in (dr.get("Capabilities") or []) for c in (group or [])]
        if str(dr.get("Driver") or "") not in ("", "nvidia") or "gpu" not in caps:
            return "Only GPU device requests are allowed."
    for opt in hc.get("SecurityOpt") or []:
        if not str(opt).startswith("no-new-privileges"):
            return f"Security option {opt!r} is not allowed."
    if hc.get("Sysctls"):
        return "Sysctls are not allowed."
    if str(hc.get("Runtime") or "") not in ("", "runc", "nvidia"):
        return "Only the runc or nvidia runtime is allowed."
    if hc.get("Isolation") not in (None, "", "default"):
        return "Custom isolation is not allowed."
    # Model ports stay private to this machine: Phonos reaches them through the encrypted link (CONNECT).
    if hc.get("PublishAllPorts"):
        return "Publishing all ports is not allowed."
    for bindings in (hc.get("PortBindings") or {}).values():
        for b in bindings or []:
            if str((b or {}).get("HostIp") or "") != "127.0.0.1":
                return ("Model ports must be published on 127.0.0.1 only; Phonos reaches them through the "
                        "encrypted link.")
    return None


# =========================================================================== mTLS proxy
async def _read_head(reader: asyncio.StreamReader) -> bytes:
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = await reader.read(4096)
        if not chunk:
            return bytes(data)
        data += chunk
        if len(data) > MAX_HEAD:
            raise ValueError("request head too large")
    return bytes(data)


def _parse_head(head: bytes) -> Tuple[str, str, str, List[Tuple[str, str]]]:
    lines = head.decode("latin-1").split("\r\n")
    method, target, version = lines[0].split(" ", 2)
    headers = []
    for ln in lines[1:]:
        if not ln:
            continue
        k, _, v = ln.partition(":")
        headers.append((k.strip(), v.strip()))
    return method, target, version, headers


def _header(headers: List[Tuple[str, str]], name: str) -> str:
    return next((v for k, v in headers if k.lower() == name.lower()), "")


async def _send_error(writer: asyncio.StreamWriter, status: int, message: str) -> None:
    body = json.dumps({"message": f"Phonos Local Remote Worker: {message}"}).encode()
    reason = {400: "Bad Request", 403: "Forbidden", 502: "Bad Gateway"}.get(status, "Error")
    writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                 f"Connection: close\r\n\r\n".encode() + body)
    try:
        await writer.drain()
    except (ConnectionError, OSError):
        pass


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, half_close: bool) -> None:
    try:
        while True:
            chunk = await src.read(65536)
            if not chunk:
                break
            dst.write(chunk)
            await dst.drain()
    except (ConnectionError, OSError, asyncio.IncompleteReadError):
        pass
    finally:
        if half_close and dst.can_write_eof():
            try:
                dst.write_eof()
            except (OSError, RuntimeError):
                pass


class DockerProxy:
    def __init__(self, docker_host: str):
        self.docker_host = docker_host

    async def _is_model_container(self, ident: str) -> Optional[bool]:
        """True if labelled phonos.model, False if not, None if it does not exist."""
        status, info = await docker_call(self.docker_host, "GET", f"/containers/{urllib.parse.quote(ident, safe='')}/json")
        if status == 404:
            return None
        labels = ((info or {}).get("Config") or {}).get("Labels") or {}
        return bool(labels.get(MODEL_LABEL))

    async def model_ports(self) -> set:
        """Host ports published by running Phonos model containers (the only CONNECT targets)."""
        flt = urllib.parse.quote(json.dumps({"label": [MODEL_LABEL], "status": ["running"]}))
        status, rows = await docker_call(self.docker_host, "GET", f"/containers/json?filters={flt}")
        ports = set()
        for c in rows if status == 200 and isinstance(rows, list) else []:
            for p in c.get("Ports") or []:
                if p.get("PublicPort"):
                    ports.add(int(p["PublicPort"]))
        return ports

    async def _connect(self, target: str, rest: bytes, creader, cwriter) -> None:
        """``CONNECT 127.0.0.1:<port>``: Phonos's model traffic, tunnelled inside the mutual-TLS session."""
        m = re.match(r"^(?:127\.0\.0\.1|localhost):(\d{1,5})$", target)
        if not m:
            await _send_error(cwriter, 403, "CONNECT only to 127.0.0.1:<model port>.")
            return
        port = int(m.group(1))
        if port not in await self.model_ports():
            log.warning("Refused CONNECT to port %s: not a running Phonos model container", port)
            await _send_error(cwriter, 403, "Only ports of running Phonos model containers can be reached.")
            return
        try:
            mreader, mwriter = await asyncio.open_connection("127.0.0.1", port)
        except OSError as exc:
            await _send_error(cwriter, 502, f"model port {port} is not answering ({exc}).")
            return
        cwriter.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await cwriter.drain()
        if rest:
            mwriter.write(rest)
        up = asyncio.ensure_future(_pipe(creader, mwriter, half_close=True))
        await _pipe(mreader, cwriter, half_close=False)
        up.cancel()
        mwriter.close()

    async def handle(self, creader: asyncio.StreamReader, cwriter: asyncio.StreamWriter) -> None:
        peer = cwriter.get_extra_info("peername")
        label = ""
        forwarded = False
        try:
            head = await _read_head(creader)
            if not head:
                return
            head_part, _, rest = head.partition(b"\r\n\r\n")
            method, target, version, headers = _parse_head(head_part)
            label = f"{method} {target.split('?')[0]}"
            if method.upper() == "CONNECT":
                await self._connect(target, rest, creader, cwriter)
                return
            decision = check_request(method, target)
            if decision.allowed and decision.container:
                try:
                    ok = await self._is_model_container(decision.container)
                except (asyncio.TimeoutError, OSError, ValueError) as exc:
                    log.warning("Container check for %s failed: %s: %s", decision.container, type(exc).__name__, exc)
                    await _send_error(cwriter, 502, f"local Docker did not answer the container check ({type(exc).__name__}: {exc}).")
                    return
                if ok is False:
                    decision = Decision(False, "Only Phonos model containers may be managed.")
            if decision.allowed and decision.check_create:
                if "chunked" in _header(headers, "Transfer-Encoding").lower():
                    decision = Decision(False, "Chunked create requests are not supported.")
                else:
                    length = int(_header(headers, "Content-Length") or 0)
                    if length > MAX_CREATE_BODY:
                        decision = Decision(False, "Create request too large.")
                    else:
                        while len(rest) < length:
                            chunk = await creader.read(length - len(rest))
                            if not chunk:
                                break
                            rest += chunk
                        try:
                            body = json.loads(rest[:length].decode() or "{}")
                        except ValueError:
                            body = None
                        path, _ = normalize_path(target)
                        why = check_volume_create(body or {}) if path == "/volumes/create" else check_container_create(body)
                        if why:
                            decision = Decision(False, why)
            if not decision.allowed:
                log.warning("Refused %s %s from %s: %s", method, target.split("?")[0], peer, decision.reason)
                await _send_error(cwriter, 403, decision.reason)
                return
            log.info("%s %s", method, target.split("?")[0])
            upgrade = "upgrade" in _header(headers, "Connection").lower()
            out_headers = [(k, v) for k, v in headers if upgrade or k.lower() not in ("connection", "keep-alive")]
            if not upgrade:
                out_headers.append(("Connection", "close"))  # one request per connection keeps the filter simple
            try:
                dreader, dwriter = await open_docker(self.docker_host)
            except OSError as exc:
                await _send_error(cwriter, 502, f"local Docker is not reachable ({exc}).")
                return
            new_head = f"{method} {target} {version}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in out_headers) + "\r\n"
            dwriter.write(new_head.encode("latin-1") + rest)
            await dwriter.drain()
            forwarded = True
            up = asyncio.ensure_future(_pipe(creader, dwriter, half_close=True))
            await _pipe(dreader, cwriter, half_close=False)
            up.cancel()
            dwriter.close()
            try:
                await asyncio.wait_for(dwriter.wait_closed(), timeout=1.0)
            except (OSError, RuntimeError, asyncio.TimeoutError, ConnectionError):
                pass
        except (ValueError, IndexError) as exc:
            await _send_error(cwriter, 400, f"bad request ({exc}).")
        except (ConnectionError, OSError, asyncio.TimeoutError, ssl.SSLError) as exc:
            log.warning("Docker proxy request %s failed: %s: %s", label or "request", type(exc).__name__, exc)
            if not forwarded:
                try:
                    await _send_error(cwriter, 502, f"local Docker request failed ({type(exc).__name__}: {exc}).")
                except Exception:  # noqa: BLE001 - the client may already be gone
                    pass
        finally:
            try:
                cwriter.close()
                await asyncio.wait_for(cwriter.wait_closed(), timeout=1.0)
            except (OSError, RuntimeError, asyncio.TimeoutError, ConnectionError, ssl.SSLError):
                pass


def make_server_ssl(cert: Path, key: Path, client_ca_pem: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(cert), str(key))
    ctx.verify_mode = ssl.CERT_REQUIRED  # only Phonos's client certificate gets in
    ctx.load_verify_locations(cadata=client_ca_pem)
    return ctx


# =========================================================================== tunnel: WebSocket bridge
WS_PATH = "/phonos-link"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_FRAME = 16 * 1024 * 1024


def _ws_mask(data: bytes, key: bytes) -> bytes:
    if not data:
        return data
    k = (key * (len(data) // 4 + 1))[:len(data)]
    return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(len(data), "big")


def ws_frame(payload: bytes, opcode: int = 2, mask: bool = False) -> bytes:
    """One final WebSocket frame (servers send unmasked, clients masked)."""
    head = bytearray([0x80 | opcode])
    n, mbit = len(payload), (0x80 if mask else 0)
    if n < 126:
        head.append(mbit | n)
    elif n < 65536:
        head += bytes([mbit | 126]) + n.to_bytes(2, "big")
    else:
        head += bytes([mbit | 127]) + n.to_bytes(8, "big")
    if mask:
        key = os.urandom(4)
        return bytes(head) + key + _ws_mask(payload, key)
    return bytes(head) + payload


class _Buffered:
    def __init__(self, reader: asyncio.StreamReader, initial: bytes = b""):
        self.reader, self.buf = reader, bytearray(initial)

    async def readexactly(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = await self.reader.read(max(65536, n - len(self.buf)))
            if not chunk:
                raise asyncio.IncompleteReadError(bytes(self.buf), n)
            self.buf += chunk
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


async def ws_read_frame(src: "_Buffered") -> Tuple[int, bytes]:
    b0, b1 = await src.readexactly(2)
    opcode, masked, n = b0 & 0x0F, b1 & 0x80, b1 & 0x7F
    if n == 126:
        n = int.from_bytes(await src.readexactly(2), "big")
    elif n == 127:
        n = int.from_bytes(await src.readexactly(8), "big")
    if n > MAX_WS_FRAME:
        raise ValueError("WebSocket frame too large")
    key = await src.readexactly(4) if masked else b""
    payload = await src.readexactly(n) if n else b""
    return opcode, (_ws_mask(payload, key) if masked else payload)


class WSBridge:
    """``GET /phonos-link`` (WebSocket) on 127.0.0.1 → the local mutual-TLS port.

    cloudflared forwards the tunnel here. The bridge only moves bytes: the TLS session inside runs end to end
    between Phonos and the worker, so neither Cloudflare nor this bridge can read or change it.
    """

    def __init__(self, tls_port: int):
        self.tls_port = tls_port

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await _read_head(reader)
            head_part, _, rest = head.partition(b"\r\n\r\n")
            method, target, _version, headers = _parse_head(head_part)
            key = _header(headers, "Sec-WebSocket-Key")
            if (method != "GET" or target.split("?")[0] != WS_PATH or not key
                    or "websocket" not in _header(headers, "Upgrade").lower()):
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
            writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            await writer.drain()
            treader, twriter = await asyncio.open_connection("127.0.0.1", self.tls_port)
            src = _Buffered(reader, rest)

            async def ws_to_tcp():
                try:
                    while True:
                        opcode, payload = await ws_read_frame(src)
                        if opcode in (0, 1, 2):
                            twriter.write(payload)
                            await twriter.drain()
                        elif opcode == 8:
                            writer.write(ws_frame(b"", 8))
                            break
                        elif opcode == 9:
                            writer.write(ws_frame(payload, 10))
                except (asyncio.IncompleteReadError, ConnectionError, OSError, ValueError):
                    pass
                finally:
                    if twriter.can_write_eof():
                        try:
                            twriter.write_eof()
                        except (OSError, RuntimeError):
                            pass

            async def tcp_to_ws():
                try:
                    while True:
                        chunk = await treader.read(65536)
                        if not chunk:
                            break
                        writer.write(ws_frame(chunk))
                        await writer.drain()
                    writer.write(ws_frame(b"", 8))
                    await writer.drain()
                except (ConnectionError, OSError):
                    pass

            down = asyncio.ensure_future(ws_to_tcp())
            await tcp_to_ws()
            down.cancel()
            twriter.close()
        except (ValueError, IndexError, ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            try:
                writer.close()
            except (OSError, RuntimeError):
                pass


# =========================================================================== tunnel: cloudflared + opt-in
CONSENT_FILE = "internet-consent.json"
_QUICK_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def find_cloudflared(state_dir: Path) -> Optional[str]:
    import shutil

    exe = "cloudflared.exe" if os.name == "nt" else "cloudflared"
    local = state_dir / "bin" / exe
    return str(local) if local.exists() else shutil.which("cloudflared")


def ensure_internet_consent(args, state_dir: Path) -> None:
    """Explicit, recorded opt-in before this machine is opened to the internet through a tunnel."""
    if args.tunnel == "off":
        return
    if not args.allow_internet:
        sys.exit("A tunnel makes this machine reachable from the internet. Add --allow-internet to confirm you want that.")
    if args.tunnel == "named" and not (args.tunnel_hostname and args.tunnel_token):
        sys.exit("--tunnel named needs --tunnel-hostname and --tunnel-token (or PHONOS_TUNNEL_TOKEN).")
    want = {"mode": args.tunnel, "hostname": args.tunnel_hostname or ""}
    f = state_dir / CONSENT_FILE
    try:
        have = json.loads(f.read_text())
        if {k: have.get(k) for k in want} == want:
            return
    except (OSError, ValueError):
        pass
    if not sys.stdin or not sys.stdin.isatty():
        sys.exit("The internet link needs a one-time confirmation in a terminal "
                 "(phonos-worker.sh tunnel on / setup --tunnel …); no tunnel opened.")
    where = "a random https://….trycloudflare.com address" if args.tunnel == "quick" else f"https://{args.tunnel_hostname}"
    print("\n" + "!" * 64)
    print("  Internet link through a Cloudflare Tunnel")
    print(f"  cloudflared will open an OUTGOING connection to Cloudflare and publish this worker at {where}.")
    print("  Anyone who learns that address can try to connect; only this Phonos server's client")
    print("  certificate gets in (mutual TLS end to end; Cloudflare only sees encrypted data).")
    print("  Phonos can then build and run model containers on this machine over the internet, and")
    print("  Phonos itself must allow internet workers (admin setting, off by default).")
    print("!" * 64)
    if input("  Type ALLOW to open the tunnel: ").strip() != "ALLOW":
        sys.exit("Not confirmed; no tunnel opened.")
    _write_private(f, json.dumps(dict(want, at=_dt.datetime.now(_dt.timezone.utc).isoformat())).encode())
    print("Recorded. Remove it with: phonos-worker.sh tunnel off\n")


class Tunnel(threading.Thread):
    """Runs and supervises cloudflared; reports the public URL (quick tunnels get a new one each start)."""

    def __init__(self, args, state_dir: Path, on_url, stop: threading.Event):
        super().__init__(daemon=True, name="tunnel")
        self.args, self.state_dir, self.on_url, self.stop_event = args, state_dir, on_url, stop
        self.proc: Optional[subprocess.Popen] = None
        self.url: Optional[str] = None

    def _set_url(self, url: Optional[str]) -> None:
        if url != self.url:
            self.url = url
            self.on_url(url)

    def run(self) -> None:
        exe = find_cloudflared(self.state_dir)
        if not exe:
            log.error("cloudflared not found (PATH or %s/bin). Install it or run: phonos-worker.sh tunnel on", self.state_dir)
            return
        backoff = 5
        while not self.stop_event.is_set():
            env = dict(os.environ)
            origin = f"http://127.0.0.1:{self.args.bridge_port}"
            if self.args.tunnel == "quick":
                cmd = [exe, "tunnel", "--no-autoupdate", "--url", origin]
            else:
                cmd = [exe, "tunnel", "--no-autoupdate", "run"]
                env["TUNNEL_TOKEN"] = self.args.tunnel_token  # env, not argv: stays out of the process list
            log.info("Starting cloudflared (%s tunnel → %s)", self.args.tunnel, origin)
            started = time.monotonic()
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                             env=env, errors="replace")
            except OSError as exc:
                log.error("cloudflared could not start: %s", exc)
                return
            if self.args.tunnel == "named":
                self._set_url(f"https://{self.args.tunnel_hostname}")
            for line in self.proc.stdout:  # type: ignore[union-attr]
                if self.args.tunnel == "quick":
                    m = _QUICK_URL_RE.search(line)
                    if m:
                        log.info("Tunnel address: %s", m.group(0))
                        self._set_url(m.group(0))
                if " ERR " in line or "error=" in line:
                    log.warning("cloudflared: %s", line.strip()[:240])
            self.proc.wait()
            self._set_url(None)
            if self.stop_event.is_set():
                break
            if time.monotonic() - started > 300:
                backoff = 5
            log.warning("cloudflared exited (code %s); restarting in %s s", self.proc.returncode, backoff)
            self.stop_event.wait(backoff)
            backoff = min(backoff * 2, 120)

    def terminate(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


def link_info(args, tunnel_url: Optional[str] = None) -> Dict[str, Any]:
    return {"link": "tunnel" if args.tunnel != "off" else "lan", "tunnel_mode": args.tunnel,
            "tunnel_url": tunnel_url, "lan": not args.no_lan}


# =========================================================================== state
class State:
    def __init__(self, state_dir: Path):
        self.dir = state_dir
        self.path = state_dir / "state.json"
        self.data: Dict[str, Any] = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except ValueError:
                self.data = {}

    def save(self) -> None:
        _write_private(self.path, json.dumps(self.data, indent=2).encode())

    @property
    def paired(self) -> bool:
        return bool(self.data.get("token") and self.data.get("server_ca_pem") and self.data.get("server_url"))

    def forget(self) -> None:
        self.data = {}
        if self.path.exists():
            self.path.unlink()


def status_info(state_dir: Path) -> Dict[str, Any]:
    """Pairing state for scripts and humans. Never includes the token or private keys."""
    st = State(state_dir) if state_dir.exists() else None
    data = st.data if st else {}
    info: Dict[str, Any] = {"paired": bool(st and st.paired), "state_dir": str(state_dir)}
    for k in ("server_url", "server_name", "server_id", "worker_id", "name", "port", "paired_at"):
        if data.get(k) is not None:
            info[k] = data[k]
    try:
        consent = json.loads((state_dir / CONSENT_FILE).read_text())
        info["internet_link"] = {"mode": consent.get("mode"), "hostname": consent.get("hostname"),
                                 "confirmed_at": consent.get("at")}
    except (OSError, ValueError):
        info["internet_link"] = None
    cert = state_dir / "server.pem"
    if cert.exists():
        try:
            from cryptography import x509

            c = x509.load_pem_x509_certificate(cert.read_bytes())
            info["cert_valid_until"] = c.not_valid_after_utc.date().isoformat()
            san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            info["cert_ips"] = [str(a) for a in san.get_values_for_type(x509.IPAddress)]
        except Exception:  # noqa: BLE001 - status must not fail on a bad file
            pass
    return info


# =========================================================================== flows
def choose_server(found: List[Dict[str, Any]]) -> Dict[str, Any]:
    if len(found) == 1:
        return found[0]
    print("\nSeveral Phonos servers found:")
    for i, s in enumerate(found, 1):
        print(f"  {i}) {s.get('name') or 'Phonos'} {s.get('version') or ''} at {s['url']}")
    while True:
        pick = input(f"Which one? [1-{len(found)}] ").strip()
        if pick.isdigit() and 1 <= int(pick) <= len(found):
            return found[int(pick) - 1]


def pair(state: State, server: Dict[str, Any], args, worker_ca_pem: str) -> None:
    """Ask Phonos to pair until an admin approves (or rejects) it. Each request lives 10 minutes on the
    server; when one expires unanswered the worker posts a new one, with a new code, and keeps waiting."""
    while not _pair_attempt(state, server, args, worker_ca_pem):
        print("Nobody approved the pairing request within 10 minutes. Asking again with a new code "
              "(Ctrl-C to stop)…")


def _pair_attempt(state: State, server: Dict[str, Any], args, worker_ca_pem: str) -> bool:
    """One pairing request. True when approved; False when it expired; exits when rejected/refused."""
    base = server["url"]
    payload = {
        "name": args.name, "hostname": socket.gethostname()[:80], "os": f"{platform.system()} {platform.release()}"[:80],
        "port": args.port, "addresses": advertised_ipv4s(), "ca_pem": worker_ca_pem,
        "docker": docker_summary(args.docker_host), "worker_version": WORKER_VERSION, **link_info(args),
    }
    enrol = os.environ.get("PHONOS_WORKER_ENROL_TOKEN", "").strip()
    if enrol:  # set by Phonos when it installs this worker over SSH (cloud GPU): approved without a code
        payload["enrol_token"] = enrol
    status, res = http_json("POST", base + API + "/pair", payload)
    if status not in (200, 201):
        sys.exit(f"Phonos refused the pairing request: {res.get('message') or 'HTTP %s' % status}")
    rid, secret, server_ca = res["request_id"], res["poll_secret"], res["server_ca_pem"]
    if res.get("server_id") != server.get("server_id"):
        sys.exit("The server answered with a different identity than during the scan; not pairing.")
    code = format_code(pairing_code(worker_ca_pem, server_ca, rid))
    if res.get("auto_approved"):
        print(f"Enrolled by Phonos (set up over SSH), pairing code {code}.")
    else:
        print("\n" + "=" * 60)
        print(f"  Pairing code:  {code}")
        print("  Open Phonos → Server Settings → Model Library → Machines in your network")
        print(f"  and approve '{args.name}' only if it shows the same code.")
        print("=" * 60 + "\n")
    deadline = time.monotonic() + min(PAIR_TIMEOUT, int(res.get("expires_in") or PAIR_TIMEOUT))
    while time.monotonic() < deadline:
        time.sleep(2)
        try:
            st, poll = http_json("GET", f"{base}{API}/pair/{urllib.parse.quote(rid)}", headers={"X-Pair-Secret": secret})
        except OSError:
            continue
        s = poll.get("state")
        if s == "approved" and poll.get("token"):
            state.data = {"server_url": base, "server_id": server["server_id"], "server_name": server.get("name"),
                          "server_ca_pem": server_ca, "worker_id": poll.get("worker_id"), "token": poll["token"],
                          "name": args.name, "port": args.port, "paired_at": _dt.datetime.now(_dt.timezone.utc).isoformat()}
            state.save()
            print(f"Paired with Phonos at {base}. This machine is now a deploy target in the Model Library.")
            return True
        if s == "rejected":
            sys.exit("An admin rejected the pairing request in Phonos. Run the worker again to ask anew.")
        if s == "expired" or st == 404:  # Phonos drops a request 10 minutes after it was made
            return False
    return False


class Heartbeat(threading.Thread):
    def __init__(self, state: State, args, on_ips_changed, stop: threading.Event):
        super().__init__(daemon=True, name="heartbeat")
        self.state, self.args, self.on_ips_changed, self.stop_event = state, args, on_ips_changed, stop
        self.failures = 0
        self.revoked = False
        self.last_ips = advertised_ipv4s()
        self.tunnel_url: Optional[str] = None
        self.wake = threading.Event()  # set to send a heartbeat now (tunnel address changed, stopping)

    def beat(self) -> None:
        ips = advertised_ipv4s()
        if ips != self.last_ips:
            self.last_ips = ips
            self.on_ips_changed(ips)
        body = {"addresses": ips, "port": self.args.port, "docker": docker_summary(self.args.docker_host),
                "worker_version": WORKER_VERSION, "os": f"{platform.system()} {platform.release()}"[:80],
                **link_info(self.args, self.tunnel_url)}
        try:
            status, res = http_json("POST", self.state.data["server_url"] + API + "/heartbeat", body,
                                    headers={"Authorization": "Bearer " + self.state.data["token"]})
        except OSError as exc:
            status, res = 0, {"message": str(exc)}
        if status == 200:
            if self.failures:
                log.info("Phonos reachable again.")
            self.failures = 0
            try:  # read by a cloud pool VM's dead man's switch (powers off after long silence)
                (self.state.dir / "last_ok").write_text(str(int(time.time())))
            except OSError:
                pass
            return
        if status in (401, 410):
            log.error("Phonos removed this worker (%s). Stopping; run again to pair anew.", res.get("message") or status)
            self.revoked = True
            self.state.forget()
            self.stop_event.set()
            return
        self.failures += 1
        log.warning("Heartbeat failed (%s).", res.get("message") or f"HTTP {status}")
        if self.failures >= REDISCOVER_AFTER_FAILURES:
            self.rediscover()

    def rediscover(self) -> None:
        host = (urllib.parse.urlparse(self.state.data.get("server_url") or "").hostname or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            # Phonos on this machine, or reached through an SSH link Phonos keeps up: nothing to scan for
            self.failures = 0
            return
        log.info("Looking for the Phonos server again (its address may have changed)…")
        for s in discover():
            if s["server_id"] == self.state.data.get("server_id"):
                if s["url"] != self.state.data["server_url"]:
                    log.info("Phonos moved to %s", s["url"])
                    self.state.data["server_url"] = s["url"]
                    self.state.save()
                self.failures = 0
                return

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.beat()
            except Exception:  # noqa: BLE001 - keep beating
                log.exception("Heartbeat error")
            self.wake.wait(HEARTBEAT_INTERVAL)
            self.wake.clear()


async def serve(args, state: State, stop: threading.Event) -> None:
    cert, key = ensure_server_cert(state.dir, advertised_ipv4s())
    ctx = make_server_ssl(cert, key, state.data["server_ca_pem"])

    def ips_changed(ips: List[str]) -> None:
        c, k = ensure_server_cert(state.dir, ips)
        ctx.load_cert_chain(str(c), str(k))  # new connections use the re-issued certificate

    proxy = DockerProxy(args.docker_host)
    bind = "127.0.0.1" if args.no_lan else args.bind
    try:
        server = await asyncio.start_server(proxy.handle, host=bind, port=args.port, ssl=ctx)
    except OSError as exc:
        sys.exit(f"Cannot listen on {bind}:{args.port}: {exc}. Is another worker running? Try --port.")
    bridge = tunnel = None
    if args.tunnel != "off":
        try:
            bridge = await asyncio.start_server(WSBridge(args.port).handle, host="127.0.0.1", port=args.bridge_port)
        except OSError as exc:
            sys.exit(f"Cannot listen on 127.0.0.1:{args.bridge_port} for the tunnel: {exc}. Try --bridge-port.")
    hb = Heartbeat(state, args, ips_changed, stop)

    def tunnel_url_changed(url: Optional[str]) -> None:
        hb.tunnel_url = url
        hb.wake.set()  # tell Phonos the new address right away
        if url:
            print(f"Reachable through the Cloudflare Tunnel at {url}")

    hb.start()
    if bridge is not None:
        tunnel = Tunnel(args, state.dir, tunnel_url_changed, stop)
        tunnel.start()
    where = "localhost only" if args.no_lan else (", ".join(local_ipv4s()) or "this machine")
    print(f"Local Remote Worker '{state.data.get('name')}' ready on {where}:{args.port} (mutual TLS)"
          + (f", tunnel: {args.tunnel}" if tunnel else "") + f". Phonos: {state.data['server_url']}. Ctrl-C to stop.")
    async with server:
        while not stop.is_set():
            await asyncio.sleep(0.5)
    server.close()
    if bridge is not None:
        bridge.close()
    if tunnel is not None:
        tunnel.terminate()
    hb.wake.set()
    if hb.revoked:
        sys.exit(3)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Phonos Local Remote Worker: lets the Phonos Model Library deploy models onto this machine.")
    p.add_argument("--server", help="Phonos URL, e.g. http://192.168.1.10:5041 (default: scan the LAN)")
    p.add_argument("--name", default=socket.gethostname()[:80] or "worker", help="Name shown in Phonos")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"TLS port Phonos connects to (default {DEFAULT_PORT})")
    p.add_argument("--bind", default="0.0.0.0", help="Interface to listen on (default all)")
    p.add_argument("--docker-host", default=None, help="Local Docker (default: DOCKER_HOST or the standard socket/pipe)")
    p.add_argument("--state-dir", default=os.path.join(os.path.expanduser("~"), ".phonos-worker"))
    p.add_argument("--reset", action="store_true", help="Forget the pairing and pair again")
    p.add_argument("--scan-only", action="store_true", help="List Phonos servers on the LAN and exit")
    p.add_argument("--status", action="store_true", help="Show the pairing state (no secrets) and exit; exit code 1 when not paired")
    p.add_argument("--json", action="store_true", help="With --status: print JSON")
    p.add_argument("--pair-only", action="store_true", help="Pair if not paired yet, then exit (used by the setup script)")
    p.add_argument("--log-file", help="Write all output to this file (for running in the background)")
    t = p.add_argument_group("internet link (Cloudflare Tunnel, explicit opt-in)")
    t.add_argument("--tunnel", choices=("off", "quick", "named"), default="off",
                   help="quick: random trycloudflare.com address, no account; named: your own tunnel/hostname")
    t.add_argument("--tunnel-hostname", help="named tunnel: public hostname routed to http://localhost:<bridge port>")
    t.add_argument("--tunnel-token", default=os.environ.get("PHONOS_TUNNEL_TOKEN"),
                   help="named tunnel: token from the Cloudflare dashboard (or PHONOS_TUNNEL_TOKEN)")
    t.add_argument("--allow-internet", action="store_true", help="Required for any tunnel (plus a one-time typed confirmation)")
    t.add_argument("--bridge-port", type=int, default=0, help="Local port cloudflared forwards to (default: --port + 1)")
    t.add_argument("--no-lan", action="store_true", help="Do not listen on the network, only through the tunnel")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    args.bridge_port = args.bridge_port or args.port + 1
    if args.log_file:
        # Background mode: prints and log records both go to the file, line by line.
        log_fh = open(args.log_file, "a", buffering=1, encoding="utf-8", errors="replace")
        sys.stdout = sys.stderr = log_fh
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    if not 1024 <= args.port <= 65535:
        p.error("--port must be between 1024 and 65535")
    args.docker_host = args.docker_host or default_docker_host()

    if args.scan_only:
        print("Scanning for Phonos servers…")
        found = discover()
        for s in found:
            print(f"  {s.get('name') or 'Phonos'} {s.get('version') or ''} at {s['url']}  (id {s['server_id']})")
        if not found:
            print("  none found")
        return 0 if found else 1

    if args.status:
        info = status_info(Path(args.state_dir))
        if args.json:
            print(json.dumps(info, indent=2))
        elif info["paired"]:
            print(f"Paired with {info.get('server_name') or 'Phonos'} at {info['server_url']} as '{info.get('name')}'"
                  f" (worker {info.get('worker_id')}, since {info.get('paired_at', '')[:19]})")
            print(f"Listens on port {info.get('port')} · TLS certificate valid until {info.get('cert_valid_until') or 'not issued yet'}"
                  f" for {', '.join(info.get('cert_ips') or []) or '-'}")
        else:
            print("Not paired. Run setup (or the worker without --status) to pair with Phonos.")
        if not args.json and info.get("internet_link"):
            il = info["internet_link"]
            print(f"Internet link allowed: {il['mode']} tunnel{' ' + il['hostname'] if il.get('hostname') else ''}"
                  f" (confirmed {str(il.get('confirmed_at') or '')[:19]})")
        return 0 if info["paired"] else 1

    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(state_dir, 0o700)
    except OSError:
        pass
    state = State(state_dir)
    if args.reset:
        state.forget()
    ensure_internet_consent(args, state_dir)
    if args.tunnel != "off" and not find_cloudflared(state_dir):
        print("cloudflared is not installed (needed for --tunnel). Get it with: phonos-worker.sh tunnel on, or from "
              "https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/")
        return 2

    docker = docker_summary(args.docker_host)
    if not docker.get("available"):
        print(f"Docker is not reachable at {args.docker_host}: {docker.get('detail')}\nStart Docker and run again.")
        return 2
    print(f"Docker {docker.get('version')} · {docker.get('cpus')} CPUs · {docker.get('ram_gb')} GB RAM · "
          f"{'NVIDIA GPU runtime' if docker.get('gpu_runtime') else 'CPU only'}")

    worker_ca = ensure_ca(state_dir)
    if not state.paired:
        if args.server:
            server = probe_server(args.server.rstrip("/"), timeout=5)
            if not server:
                print(f"No Phonos server answering at {args.server}.")
                return 1
        else:
            print("Scanning the network for a Phonos server…")
            found = discover()
            if not found:
                print("No Phonos server found. Pass --server http://<ip>:<port> if it is on another subnet.")
                return 1
            server = choose_server(found)
        print(f"Found {server.get('name') or 'Phonos'} {server.get('version') or ''} at {server['url']}")
        state.data["port"] = args.port
        pair(state, server, args, worker_ca)
    elif args.server:
        state.data["server_url"] = args.server.rstrip("/")
        state.save()
    if args.pair_only:
        print(f"Paired with {state.data.get('server_url')}.")
        return 0

    stop = threading.Event()
    try:
        import signal

        signal.signal(signal.SIGTERM, lambda *_: stop.set())  # `phonos-worker stop` / systemd stop: clean exit
    except (ValueError, OSError, AttributeError):
        pass
    try:
        asyncio.run(serve(args, state, stop))
    except KeyboardInterrupt:
        stop.set()
        print("\nStopped. Phonos keeps this machine; start the worker again to bring it back online.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
