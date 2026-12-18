"""Cloud GPUs as Remote Workers, reached and set up over SSH.

Flow (Model Library → Cloud GPUs → Add cloud GPU):

1. Phonos shows its own SSH public key and a user name (and a cloud-init snippet carrying both).
   The admin creates the VM at the cloud provider with them and enters the VM's address.
2. Phonos waits until SSH answers, pins the host key on first contact (fingerprint shown, strict
   afterwards), scans the machine and installs what is missing: NVIDIA driver (with one reboot),
   Docker, NVIDIA Container Toolkit, python3-venv, curl, an sshd keep-alive.
3. Phonos opens the SSH link, installs the worker (``phonos-worker.sh setup``) and pairs it with a
   one-time enrol token. No code has to be compared: the token travelled inside the SSH session
   Phonos opened itself to a host key it pinned. The worker then shows up in the deploy picker.

The SSH link (one ``ssh -N`` per cloud worker, supervised with backoff, one process per server):

  -L 127.0.0.1:<link port> → VM 127.0.0.1:2377          Docker mutual TLS and model traffic (CONNECT)
  -R VM 127.0.0.1:<api port> → Phonos worker-API filter  pairing and heartbeats, /api/remote-workers/v1/ only

The VM exposes only sshd; the worker listens on its loopback; TLS runs end to end inside SSH. Links
run only while an admin allows remote workers over the internet (the data leaves this network).

Storage: records in the lab setting ``cloud_workers`` (no secrets: the enrol token is kept as a hash),
setup logs in ``cloud_worker_log:<id>``, the SSH key and pinned host keys under
``<data_dir>/remote_workers/cloud`` (private key 0600).
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import os
import random
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:  # one link process per server, across gunicorn workers
    import fcntl
except ImportError:  # pragma: no cover - Windows servers keep it per process
    fcntl = None  # type: ignore

logger = logging.getLogger(__name__)

RECORDS_KEY = "cloud_workers"
LOG_KEY = "cloud_worker_log:"
DEFAULT_USER = "phonos"
WORKER_PORT = 2377
LINK_PORT_RANGE = (46100, 46999)     # Phonos side of -L (kept apart from remote_links' 47100-47999)
API_PORT_RANGE = (41000, 41999)      # VM side of -R
ENROL_TTL = 1800
LOG_LIMIT = 400
SSH_WAIT = 600                       # seconds to wait for a new VM's sshd
API_PREFIX = b"/api/remote-workers/v1/"
MAX_API_BODY = 1024 * 1024

_LOCK = threading.RLock()
_HOST_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,62})(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}))*$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_NAME_RE = re.compile(r"^[\w .()@+-]{1,80}$", re.UNICODE)
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa")

STATES = {
    "new": "Waiting to start",
    "waiting": "Waiting for the VM",
    "scanning": "Scanning",
    "installing": "Installing dependencies",
    "rebooting": "Rebooting after the driver install",
    "linking": "Opening the SSH link",
    "enrolling": "Installing the worker",
    "ready": "Ready",
    "error": "Needs attention",
}
BUSY = ("waiting", "scanning", "installing", "rebooting", "linking", "enrolling")


class CloudError(RuntimeError):
    """A setup step failed; the message is shown to the admin as is."""


# =========================================================================== storage
def _rw():
    from . import remote_workers as rw

    return rw


def cloud_dir() -> Path:
    return _rw().root_dir() / "cloud"


def _now() -> float:
    return time.time()


def records(db) -> Dict[str, Dict[str, Any]]:
    return {k: v for k, v in _rw()._get(db, RECORDS_KEY, {}).items() if isinstance(v, dict)}  # noqa: SLF001


def get_record(db, cid: str) -> Optional[Dict[str, Any]]:
    return records(db).get(cid)


def _update(db, cid: str, **fields) -> Optional[Dict[str, Any]]:
    with _LOCK:
        recs = records(db)
        rec = recs.get(cid)
        if rec is None:
            return None
        rec.update(fields)
        _rw()._set(db, RECORDS_KEY, recs)  # noqa: SLF001
        return rec


def _delete(db, cid: str) -> None:
    with _LOCK:
        recs = records(db)
        if recs.pop(cid, None) is not None:
            _rw()._set(db, RECORDS_KEY, recs)  # noqa: SLF001
    try:
        from .lab_accounts import set_lab_setting

        set_lab_setting(db, LOG_KEY + cid, "")
        db.commit()
    except Exception:  # noqa: BLE001
        pass
    shutil.rmtree(cloud_dir() / cid, ignore_errors=True)


def read_log(db, cid: str) -> List[Dict[str, Any]]:
    return [x for x in _rw()._get(db, LOG_KEY + cid, []) if isinstance(x, dict)]  # noqa: SLF001


def _append_log(db, cid: str, line: str, level: str = "info") -> None:
    line = _ANSI_RE.sub("", str(line)).replace("\r", "").rstrip()[:500]
    if not line:
        return
    with _LOCK:
        lines = read_log(db, cid)
        lines.append({"t": round(_now(), 1), "level": level, "line": line})
        _rw()._set(db, LOG_KEY + cid, lines[-LOG_LIMIT:])  # noqa: SLF001


# =========================================================================== this server's SSH identity
def key_paths() -> Dict[str, Path]:
    d = cloud_dir() / "ssh"
    return {"dir": d, "key": d / "id_ed25519", "pub": d / "id_ed25519.pub"}


def ensure_identity() -> Dict[str, Path]:
    """Phonos's own ed25519 key for cloud workers. Created once; the private half never leaves this server."""
    p = key_paths()
    with _LOCK:
        if p["key"].is_file() and p["pub"].is_file():
            return p
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.generate()
        priv = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                 serialization.NoEncryption())
        pub = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        host = re.sub(r"[^A-Za-z0-9.-]", "", socket.gethostname())[:40] or "server"
        _rw()._write_private(p["key"], priv)  # noqa: SLF001
        p["pub"].write_bytes(pub + f" phonos@{host}\n".encode())
        try:
            os.chmod(p["dir"], 0o700)
        except OSError:
            pass
    return p


def public_key() -> str:
    return ensure_identity()["pub"].read_text(encoding="utf-8").strip()


def key_fingerprint(key_b64: str) -> str:
    """OpenSSH-style SHA256 fingerprint of a base64 public key blob."""
    try:
        raw = base64.b64decode(key_b64.encode(), validate=True)
    except (ValueError, TypeError):
        return ""
    return "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")


def _ci_indent(text: str, spaces: int = 6) -> str:
    pad = " " * spaces
    return "\n".join(pad + ln for ln in text.splitlines())


def cloud_init(username: str = DEFAULT_USER, *, shared_fs_mount_tag: str = "") -> str:
    """cloud-config for the provider's "user data" field: creates the user with Phonos's key, sudo, docker group,
    sshd keep-alive, and helper scripts for Nebius Container Registry IAM login and regional weights cache."""
    user = username if _USER_RE.match(username or "") else DEFAULT_USER
    cr_login = """#!/bin/sh
set -e
REG="$1"
[ -n "$REG" ] || exit 0
case "$REG" in
  cr.*.nebius.cloud*|*.nebius.cloud*)
    HOST=$(printf '%s' "$REG" | cut -d/ -f1)
    TOK=$(curl -fsS -H "Metadata-Flavor: Google" \
      "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token" \
      | python3 -c "import json,sys; print(json.load(sys.stdin).get('access_token',''))" 2>/dev/null || true)
    if [ -n "$TOK" ]; then
      printf '%s' "$TOK" | docker login --username iam --password-stdin "$HOST" >/dev/null
    fi
    ;;
esac
"""
    runcmd = [
        "mkdir -p /var/lib/phonos-cache /mnt/phonos-cache",
        f"chown -R {user}:{user} /var/lib/phonos-cache",
        "systemctl disable --now unattended-upgrades.service apt-daily-upgrade.timer apt-daily.timer 2>/dev/null || true",
        "systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true",
    ]
    if shared_fs_mount_tag:
        tag = re.sub(r"[^A-Za-z0-9._-]", "", shared_fs_mount_tag)[:32]
        if tag:
            runcmd.insert(
                1,
                f"grep -q '{tag} /mnt/phonos-cache' /etc/fstab || echo '{tag} /mnt/phonos-cache virtiofs ro,nofail 0 0' >> /etc/fstab",
            )
            runcmd.insert(2, "mount /mnt/phonos-cache || true")
    lines = [
        "#cloud-config",
        "users:",
        "  - default",
        f"  - name: {user}",
        "    shell: /bin/bash",
        "    groups: [sudo, docker]",
        '    sudo: "ALL=(ALL) NOPASSWD:ALL"',
        "    ssh_authorized_keys:",
        f"      - {public_key()}",
        "write_files:",
        "  - path: /etc/ssh/sshd_config.d/60-phonos-worker.conf",
        "    permissions: '0644'",
        "    content: |",
        "      ClientAliveInterval 15",
        "      ClientAliveCountMax 4",
        "  - path: /etc/apt/apt.conf.d/99phonos-no-auto-reboot",
        "    permissions: '0644'",
        "    content: |",
        '      APT::Periodic::Unattended-Upgrade "0";',
        '      Unattended-Upgrade::Automatic-Reboot "false";',
        "  - path: /usr/local/bin/phonos-registry-login",
        "    permissions: '0755'",
        "    content: |",
        _ci_indent(cr_login),
        "runcmd:",
    ]
    for cmd in runcmd:
        lines.append(f"  - [sh, -c, {json.dumps(cmd)}]")
    lines.append("")
    return "\n".join(lines)


def identity_info() -> Dict[str, Any]:
    pub = public_key()
    parts = pub.split()
    return {"public_key": pub, "fingerprint": key_fingerprint(parts[1]) if len(parts) > 1 else "",
            "username": DEFAULT_USER, "cloud_init": cloud_init(DEFAULT_USER),
            "ssh_available": bool(shutil.which("ssh") and shutil.which("ssh-keyscan"))}


# =========================================================================== validation
def clean_host(raw: Any) -> str:
    host = str(raw or "").strip().strip("[]")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if not _HOST_RE.match(host):
            raise CloudError("Enter the VM's public IP address or host name.")
        return host.lower()
    if ip.is_unspecified or ip.is_multicast:
        raise CloudError("That address cannot be a VM.")
    return str(ip)


def clean_user(raw: Any) -> str:
    user = str(raw or DEFAULT_USER).strip()
    if not _USER_RE.match(user):
        raise CloudError("The SSH user name may use lower-case letters, digits, '-' and '_' (max. 32).")
    return user


def clean_port(raw: Any) -> int:
    try:
        port = int(raw or 22)
    except (TypeError, ValueError):
        raise CloudError("The SSH port must be a number.") from None
    if not 1 <= port <= 65535:
        raise CloudError("The SSH port must be between 1 and 65535.")
    return port


def clean_name(raw: Any, host: str) -> str:
    name = str(raw or "").strip()[:80] or f"Cloud GPU {host}"
    if not _NAME_RE.match(name) or "'" in name:
        name = re.sub(r"[^\w .()@+-]", "", name, flags=re.UNICODE)[:80] or f"Cloud GPU {host}"
    return name


def _pick(rng: Tuple[int, int], taken: set) -> int:
    for _ in range(200):
        p = random.randint(*rng)
        if p in taken:
            continue
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    raise CloudError("No free local port for the SSH link.")


def create_record(db, payload: Dict[str, Any]) -> Dict[str, Any]:
    host = clean_host(payload.get("host"))
    port = clean_port(payload.get("port"))
    user = clean_user(payload.get("user"))
    name = clean_name(payload.get("name"), host)
    with _LOCK:
        recs = records(db)
        for r in recs.values():
            if not r.get("host"):
                continue
            if r.get("pool_vm") and not r.get("link_wanted") and r.get("state") == "ready":
                # Hibernated pool VM whose ephemeral public IP was released by Nebius.
                if r.get("host") == host:
                    r["host"] = ""
                continue
            if r.get("host") == host and int(r.get("port") or 22) == port:
                raise CloudError(f"{host} is already added as '{r.get('name')}'.")
        cid = "c-" + uuid.uuid4().hex[:8]
        taken_link = {int(r.get("link_port") or 0) for r in recs.values()}
        taken_api = {int(r.get("api_port") or 0) for r in recs.values()}
        rec = {"id": cid, "name": name, "host": host, "port": port, "user": user, "state": "new",
               "step": STATES["new"], "error": "", "created": _now(), "host_keys": [], "fingerprint": "",
               "scan": {}, "target_id": None, "link_port": _pick(LINK_PORT_RANGE, taken_link),
               "api_port": random.choice([p for p in range(*API_PORT_RANGE) if p not in taken_api]),
               "enrol_hash": "", "enrol_expires": 0, "busy_until": 0, "link_wanted": False}
        recs[cid] = rec
        _rw()._set(db, RECORDS_KEY, recs)  # noqa: SLF001
    return rec


def edit_record(db, cid: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Change name, address, SSH port or user (e.g. a spot VM that came back on a new public IP).
    The pinned host key stays: the VM must still prove it is the same machine."""
    rec = get_record(db, cid)
    if not rec:
        raise CloudError("Unknown cloud GPU.")
    if rec.get("state") in BUSY and float(rec.get("busy_until") or 0) > _now():
        raise CloudError("Wait until the running setup has finished.")
    fields: Dict[str, Any] = {}
    if "host" in payload:
        fields["host"] = clean_host(payload.get("host"))
    if "port" in payload:
        fields["port"] = clean_port(payload.get("port"))
    if "user" in payload:
        fields["user"] = clean_user(payload.get("user"))
    if "name" in payload:
        fields["name"] = clean_name(payload.get("name"), fields.get("host") or rec["host"])
    host, port = fields.get("host", rec["host"]), fields.get("port", rec["port"])
    for other in records(db).values():
        if other["id"] != cid and other.get("host") == host and int(other.get("port") or 22) == int(port):
            raise CloudError(f"{host} is already added as '{other.get('name')}'.")
    rec = _update(db, cid, **fields) or rec
    if rec.get("target_id") and ("host" in fields or "name" in fields):
        from . import model_deploy as dep

        with dep._STORE_LOCK:  # noqa: SLF001
            targets = [t for t in dep._get_json(db, "model_targets", []) if isinstance(t, dict)]  # noqa: SLF001
            for t in targets:
                if t.get("id") == rec["target_id"]:
                    t.update(address=f"{rec['host']} (SSH)", name=rec["name"])
            dep._set_json(db, "model_targets", targets)  # noqa: SLF001
    _stop_link(cid)
    sync(db)  # restarts the link with the new address
    return rec


def public_view(db, rec: Dict[str, Any]) -> Dict[str, Any]:
    """What the admin UI gets (no ports of the link internals beyond what helps, no hashes)."""
    from . import remote_links

    st = link_state(rec["id"])
    worker = None
    if rec.get("target_id"):
        worker = _rw().worker_status(db).get(rec["target_id"])
    busy = rec.get("state") in BUSY and float(rec.get("busy_until") or 0) > _now()
    state = rec.get("state") or "new"
    error = rec.get("error") or ""
    if state in BUSY and not busy:  # the setup thread died with its process
        state, error = "error", error or "The setup stopped (Phonos restarted). Run it again."
    return {"id": rec["id"], "name": rec.get("name"), "host": rec.get("host"), "port": rec.get("port"),
            "user": rec.get("user"), "state": state, "state_label": STATES.get(state, state),
            "step": rec.get("step") or "", "error": error,
            "fingerprint": rec.get("fingerprint") or "", "scan": rec.get("scan") or {},
            "target_id": rec.get("target_id"), "busy": busy, "link": st, "pool": bool(rec.get("pool_vm")),
            "allow_internet": remote_links.allow_internet(db),
            "worker": worker, "created": rec.get("created")}


# =========================================================================== ssh plumbing
def _known_hosts(cid: str) -> Path:
    return cloud_dir() / cid / "known_hosts"


def host_alias(cid: str) -> str:
    return f"phonos-cloud-{cid}"


def known_hosts_text(cid: str) -> str:
    try:
        return _known_hosts(cid).read_text(encoding="utf-8")
    except OSError:
        return ""


def write_known_hosts(cid: str, keys: List[str]) -> None:
    """keys: "type base64" pairs, written under this cloud GPU's alias."""
    lines = [f"{host_alias(cid)} {k}" for k in keys]
    _rw()._write_private(_known_hosts(cid), ("\n".join(lines) + "\n").encode())  # noqa: SLF001


def ssh_argv(rec: Dict[str, Any], *extra: str) -> List[str]:
    ssh = shutil.which("ssh")
    if not ssh:
        raise CloudError("The OpenSSH client (ssh) is not installed on the Phonos server.")
    p = ensure_identity()
    return [ssh, "-F", "/dev/null", "-i", str(p["key"]), "-p", str(int(rec["port"])),
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "PasswordAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no", "-o", f"UserKnownHostsFile={_known_hosts(rec['id'])}",
            # pinned per cloud GPU, not per address: a spot VM that comes back on a new IP keeps its host key
            "-o", f"HostKeyAlias={host_alias(rec['id'])}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
            "-o", "LogLevel=ERROR", *extra, f"{rec['user']}@{rec['host']}"]


def run_remote(rec: Dict[str, Any], script: str, on_line: Callable[[str], None], timeout: float = 1800) -> int:
    """Run ``script`` with bash on the VM (fed on stdin, so nothing secret shows up in ``ps``)."""
    argv = ssh_argv(rec) + ["bash", "-s"]
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", bufsize=1)
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(script)
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        for line in proc.stdout:
            on_line(line)
        return proc.wait()
    finally:
        timer.cancel()
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass


def capture_remote(rec: Dict[str, Any], script: str, timeout: float = 120) -> Tuple[int, List[str]]:
    out: List[str] = []
    rc = run_remote(rec, script, lambda ln: out.append(ln.rstrip("\n")), timeout=timeout)
    return rc, out


def keyscan(host: str, port: int) -> List[str]:
    """Host keys as the VM offers them now, as "type base64" pairs."""
    tool = shutil.which("ssh-keyscan")
    if not tool:
        raise CloudError("ssh-keyscan is not installed on the Phonos server (package openssh-client).")
    res = subprocess.run([tool, "-T", "8", "-p", str(port), "-t", "ed25519,ecdsa,rsa", host],
                         capture_output=True, text=True, timeout=30)
    lines = []
    for ln in res.stdout.splitlines():
        parts = ln.split()
        if len(parts) >= 3 and not ln.startswith("#") and parts[1] in _KEY_TYPES:
            lines.append(f"{parts[1]} {parts[2]}")
    return sorted(set(lines))


def preferred_fingerprint(keys: List[str]) -> str:
    by_type = {k.split()[0]: k.split()[1] for k in keys if len(k.split()) >= 2}
    for t in _KEY_TYPES:
        if t in by_type:
            return f"{t.replace('ssh-', '').split('-')[0].upper()} {key_fingerprint(by_type[t])}"
    return ""


def tcp_open(host: str, port: int, timeout: float = 5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# =========================================================================== scan
SCAN_SCRIPT = r"""
set +e
export LC_ALL=C
. /etc/os-release 2>/dev/null
echo "os=${PRETTY_NAME:-unknown}"
echo "os_id=${ID:-}"
echo "os_like=${ID_LIKE:-}"
echo "os_version=${VERSION_ID:-}"
echo "arch=$(uname -m)"
echo "user=$(id -un)"
if [ "$(id -u)" = 0 ]; then echo sudo=root; elif sudo -n true 2>/dev/null; then echo sudo=yes; else echo sudo=no; fi
echo "cpus=$(nproc 2>/dev/null)"
echo "ram_kb=$(awk '/MemTotal/{print $2}' /proc/meminfo 2>/dev/null)"
echo "disk_free_kb=$(df -Pk "$HOME" 2>/dev/null | awk 'NR==2{print $4}')"
for d in /sys/bus/pci/devices/*; do
  [ "$(cat "$d/vendor" 2>/dev/null)" = 0x10de ] || continue
  case "$(cat "$d/class" 2>/dev/null)" in 0x03*) echo "nvidia_pci=${d##*/}" ;; esac
done
if command -v nvidia-smi >/dev/null 2>&1; then
  nv_ok=0
  for _try in 1 2 3; do
    if nvidia-smi --query-gpu=name,memory.total,driver_version,compute_cap --format=csv,noheader,nounits 2>/dev/null | sed 's/^/gpu=/' | grep .; then
      nv_ok=1
      break
    fi
    sleep 3
  done
  if [ "$nv_ok" = 1 ]; then
    echo driver=ok
  else
    echo driver=broken
  fi
else
  echo driver=missing
fi
if command -v docker >/dev/null 2>&1; then
  echo "docker=$(docker --version 2>/dev/null | head -n 1)"
  if docker info >/dev/null 2>&1; then echo docker_access=yes; DK=docker
  elif sudo -n docker info >/dev/null 2>&1; then echo docker_access=sudo; DK="sudo -n docker"
  else echo docker_access=no; DK=""; fi
  [ -n "$DK" ] && echo "docker_runtimes=$($DK info --format '{{range $k, $v := .Runtimes}}{{$k}} {{end}}' 2>/dev/null)"
else
  echo docker=missing
fi
if getent group docker >/dev/null 2>&1 && id -nG "$(id -un)" 2>/dev/null | tr ' ' '\n' | grep -qx docker; then
  echo docker_group=yes
else
  echo docker_group=no
fi
if command -v nvidia-ctk >/dev/null 2>&1; then echo "toolkit=$(nvidia-ctk --version 2>/dev/null | head -n 1)"; else echo toolkit=missing; fi
if command -v python3 >/dev/null 2>&1; then
  echo "python=$(python3 -c 'import platform; print(platform.python_version())' 2>/dev/null)"
  if python3 -c 'import ensurepip, venv' >/dev/null 2>&1; then echo venv=yes; else echo venv=no; fi
else
  echo python=missing
fi
if command -v curl >/dev/null 2>&1; then echo curl=yes; else echo curl=no; fi
if command -v apt-get >/dev/null 2>&1; then echo apt=yes; else echo apt=no; fi
if [ -f "$HOME/.phonos-worker/state.json" ]; then echo worker=installed; else echo worker=none; fi
echo scan_done=1
"""


def parse_scan(lines: List[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"gpus": [], "nvidia_pci": []}
    for ln in lines:
        if "=" not in ln:
            continue
        k, v = ln.split("=", 1)
        k, v = k.strip(), v.strip()
        if k == "gpu":
            parts = [p.strip() for p in v.split(",")]
            gpu: Dict[str, Any] = {"name": parts[0] if parts else v}
            if len(parts) > 1:
                try:
                    gpu["vram_gb"] = round(float(parts[1]) / 1024, 1)
                except ValueError:
                    pass
            if len(parts) > 2:
                gpu["driver"] = parts[2]
            if len(parts) > 3 and re.match(r"^\d{1,2}\.\d{1,2}$", parts[3]):
                gpu["cc"] = parts[3]
            out["gpus"].append(gpu)
        elif k == "nvidia_pci":
            out["nvidia_pci"].append(v)
        elif re.match(r"^[a-z_]{1,24}$", k):
            out[k] = v[:200]
    for k in ("cpus",):
        try:
            out[k] = int(out.get(k) or 0)
        except ValueError:
            out[k] = 0
    for k, gb in (("ram_kb", "ram_gb"), ("disk_free_kb", "disk_free_gb")):
        try:
            out[gb] = round(int(out.pop(k, 0) or 0) / 1024 / 1024, 1)
        except ValueError:
            out[gb] = 0
    out["needs"] = needs(out)
    return out


def needs(scan: Dict[str, Any]) -> List[str]:
    """What has to be installed before the worker can run GPU models (ordered)."""
    has_gpu_hw = bool(scan.get("nvidia_pci") or scan.get("gpus"))
    out = []
    if has_gpu_hw and scan.get("driver") != "ok":
        out.append("driver")
    if scan.get("python") == "missing" or scan.get("venv") == "no":
        out.append("python")
    if scan.get("curl") == "no":
        out.append("curl")
    if scan.get("docker") == "missing":
        out.append("docker")
    if scan.get("user") != "root" and scan.get("docker_group") != "yes":
        out.append("docker_group")
    if has_gpu_hw and "nvidia" not in str(scan.get("docker_runtimes") or "").split():
        out.append("toolkit")
    return out


NEED_LABELS = {
    "driver": "NVIDIA driver",
    "python": "Python 3 with venv",
    "curl": "curl",
    "docker": "Docker Engine",
    "docker_group": "Docker access for the SSH user",
    "toolkit": "NVIDIA Container Toolkit (GPUs in Docker)",
}

_INSTALL_HEAD = r"""
set -e
S="sudo -n"; [ "$(id -u)" = 0 ] && S=""
apt_get() { $S env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 apt-get -o DPkg::Lock::Timeout=120 -o Dpkg::Use-Pty=0 -o Dpkg::Options::=--force-confold -qq "$@"; }
apt_update() {
  i=1
  while [ "$i" -le 5 ]; do
    if apt_get update; then return 0; fi
    echo "Package list update failed (attempt $i/5); retrying in $((i * 10))s..."
    sleep $((i * 10))
    i=$((i + 1))
  done
  echo "Package list update still failing after 5 attempts; continuing with the existing package lists"
  return 0
}
"""
_INSTALL_PARTS = {
    "python": r"""
echo "Installing Python 3 with venv"
apt_get install -y python3 python3-venv ca-certificates
""",
    "curl": r"""
echo "Installing curl"
apt_get install -y curl ca-certificates
""",
    "docker": r"""
echo "Installing Docker Engine"
apt_get install -y docker.io
$S systemctl enable --now docker
""",
    "docker_group": r"""
echo "Giving $(id -un) access to Docker"
getent group docker >/dev/null || $S groupadd docker
$S usermod -aG docker "$(id -un)"
""",
    "toolkit": r"""
echo "Installing the NVIDIA Container Toolkit"
apt_get install -y curl gnupg ca-certificates
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | $S gpg --dearmor --yes -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
  | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
  | $S tee /etc/apt/sources.list.d/nvidia-container-toolkit.list >/dev/null
apt_update
apt_get install -y nvidia-container-toolkit
$S nvidia-ctk runtime configure --runtime=docker
$S systemctl restart docker
""",
    "driver": r"""
echo "Installing the NVIDIA driver (this takes a few minutes)"
apt_get install -y ubuntu-drivers-common
$S env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 ubuntu-drivers install
""",
}
_KEEPALIVE = r"""
echo "Setting an SSH keep-alive, so a dropped link frees its ports within a minute"
printf 'ClientAliveInterval 15\nClientAliveCountMax 4\n' | $S tee /etc/ssh/sshd_config.d/60-phonos-worker.conf >/dev/null
$S systemctl reload ssh 2>/dev/null || $S systemctl reload sshd 2>/dev/null || true
"""


def install_script(items: List[str]) -> str:
    parts = [_INSTALL_PARTS[i] for i in ("python", "curl", "driver", "docker", "docker_group", "toolkit") if i in items]
    needs_apt = any(i in items for i in ("python", "curl", "driver", "docker", "toolkit"))
    update = 'echo "Updating the package lists"\napt_update\n' if needs_apt else ""
    return _INSTALL_HEAD + update + "".join(parts) + _KEEPALIVE + 'echo "install_done=1"\n'


def worker_script(rec: Dict[str, Any], token: str) -> str:
    api = int(rec["api_port"])
    name = rec["name"].replace("'", "")
    return rf"""
set -e
cd "$HOME"
ok=0
for i in 1 2 3 4 5 6 7 8 9 10; do
  if curl -fsS -o /dev/null "http://127.0.0.1:{api}/api/remote-workers/v1/hello"; then ok=1; break; fi
  sleep 2
done
[ "$ok" = 1 ] || {{ echo "Phonos is not reachable through the SSH link (port {api} on the VM)."; exit 3; }}
echo "Phonos reachable through the SSH link"
S="sudo -n"; [ "$(id -u)" = 0 ] && S=""
# Stop any prior worker service/process so a retry after an SSH drop never hits Address already in use on :2377.
$S systemctl stop phonos-worker.service 2>/dev/null || true
curl -fsS "http://127.0.0.1:{api}/api/remote-workers/v1/setup.sh" -o "$HOME/phonos-worker.sh"
PHONOS_WORKER_ENROL_TOKEN='{token}' sh "$HOME/phonos-worker.sh" setup --server "http://127.0.0.1:{api}" --no-lan --name '{name}' --yes
# Start with the machine as a system service running as this user (no user systemd / D-Bus / linger needed,
# and systemd sets the docker group freshly). The background copy that setup started is replaced by it.
S="sudo -n"; [ "$(id -u)" = 0 ] && S=""
WH="$HOME/.phonos-worker"
sh "$WH/phonos-worker.sh" stop >/dev/null 2>&1 || true
printf '%s\n' "[Unit]" "Description=Phonos Local Remote Worker (cloud GPU)" "After=network-online.target docker.service" \
  "Wants=network-online.target" "" "[Service]" "User=$(id -un)" "WorkingDirectory=$HOME" \
  "ExecStart=/bin/sh $WH/phonos-worker.sh run" "Restart=always" "RestartSec=10" "" "[Install]" "WantedBy=multi-user.target" \
  | $S tee /etc/systemd/system/phonos-worker.service >/dev/null
$S systemctl daemon-reload
$S systemctl enable --now phonos-worker.service
sleep 3
$S systemctl is-active --quiet phonos-worker.service || {{ echo "The worker service did not start:"; $S journalctl -u phonos-worker -n 30 --no-pager; exit 4; }}
echo "Worker service running (starts with the machine)"
echo "worker_done=1"
"""


def deadman_script(no_contact_s: int, max_uptime_s: int) -> str:
    """Pool VMs only: a root timer powers the VM off when the worker has not reached Phonos (the relay) for
    ``no_contact_s`` or the VM has been up longer than ``max_uptime_s``. Stops the GPU bill even when the relay
    itself is down; the relay deletes/stops the VM when it is back. Guards with ``up > no_contact_s`` so a
    hibernated VM woken hours later is never killed by a pre-sleep ``last_ok`` timestamp."""
    nc_s, mu_s = int(no_contact_s), int(max_uptime_s)
    return rf"""
set -e
S="sudo -n"; [ "$(id -u)" = 0 ] && S=""
F="$HOME/.phonos-worker/last_ok"
$S tee /usr/local/sbin/phonos-deadman >/dev/null <<DEADMAN
#!/bin/sh
# Phonos cloud pool VM: power off when the relay has been out of reach too long, or the VM is too old.
F="$F"
up=\$(cut -d. -f1 /proc/uptime)
if [ "\$up" -gt {mu_s} ]; then logger -t phonos-deadman "uptime \${{up}}s over the limit: power off"; systemctl poweroff; exit 0; fi
[ "\$up" -gt {nc_s} ] || exit 0
[ -f "\$F" ] || exit 0
age=\$(( \$(date +%s) - \$(stat -c %Y "\$F") ))
if [ "\$age" -gt {nc_s} ]; then
  if ss -tnH state established '( sport = :22 )' 2>/dev/null | grep -q .; then
    logger -t phonos-deadman "relay heartbeat stale (\${{age}}s) but SSH link is active; deferring poweroff"
    exit 0
  fi
  logger -t phonos-deadman "no relay contact for \${{age}}s: power off"
  systemctl poweroff
fi
DEADMAN
$S chmod 755 /usr/local/sbin/phonos-deadman
printf '%s\n' "[Unit]" "Description=Phonos pool VM dead man's switch" "" "[Service]" "Type=oneshot" \
  "ExecStart=/usr/local/sbin/phonos-deadman" | $S tee /etc/systemd/system/phonos-deadman.service >/dev/null
printf '%s\n' "[Unit]" "Description=Phonos pool VM dead man's switch (every minute)" "" "[Timer]" "OnBootSec=3min" \
  "OnUnitActiveSec=1min" "AccuracySec=10s" "" "[Install]" "WantedBy=timers.target" \
  | $S tee /etc/systemd/system/phonos-deadman.timer >/dev/null
$S systemctl daemon-reload
$S systemctl enable --now phonos-deadman.timer
echo "Dead man's switch on: power off after {nc_s // 60} min without the relay or {mu_s // 3600} h uptime"
echo "deadman_done=1"
"""


WORKER_DIAG_SCRIPT = r"""
set +e
echo "--- worker log (last 30 lines)"
tail -n 30 "$HOME/.phonos-worker/worker.log" 2>&1
echo "--- worker status"
sh "$HOME/.phonos-worker/phonos-worker.sh" status 2>&1 | tail -n 10
echo "--- service"
sudo -n systemctl status phonos-worker --no-pager -n 15 2>&1 | tail -n 20
"""


UNINSTALL_SCRIPT = r"""
set +e
S="sudo -n"; [ "$(id -u)" = 0 ] && S=""
if [ -f /etc/systemd/system/phonos-worker.service ]; then
  $S systemctl disable --now phonos-worker.service
  $S rm -f /etc/systemd/system/phonos-worker.service
  $S systemctl daemon-reload
fi
if [ -f "$HOME/.phonos-worker/phonos-worker.sh" ]; then
  [ "$(id -u)" != 0 ] && export XDG_RUNTIME_DIR="/run/user/$(id -u)"
  sh "$HOME/.phonos-worker/phonos-worker.sh" uninstall --yes
fi
rm -f "$HOME/phonos-worker.sh"
echo uninstall_done=1
"""


# =========================================================================== enrolment (called by remote_workers)
def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def issue_enrol_token(db, cid: str) -> str:
    token = secrets.token_urlsafe(32)
    _update(db, cid, enrol_hash=_sha(token), enrol_expires=_now() + ENROL_TTL)
    return token


def take_enrol_token(db, token: Any) -> Optional[Dict[str, Any]]:
    """The cloud record a worker's enrol token belongs to; the token works once."""
    import hmac

    if not isinstance(token, str) or not 20 <= len(token) <= 100:
        return None
    th = _sha(token)
    with _LOCK:
        recs = records(db)
        for cid, rec in recs.items():
            if rec.get("enrol_hash") and hmac.compare_digest(rec["enrol_hash"], th):
                if float(rec.get("enrol_expires") or 0) < _now():
                    return None
                rec["enrol_hash"], rec["enrol_expires"] = "", 0
                _rw()._set(db, RECORDS_KEY, recs)  # noqa: SLF001
                return dict(rec)
    return None


def attach_target(db, cid: str, tid: str) -> None:
    _update(db, cid, target_id=tid)


def record_for_target(db, tid: str) -> Optional[Dict[str, Any]]:
    return next((r for r in records(db).values() if r.get("target_id") == tid), None)


def on_worker_removed(db, tid: str) -> None:
    """The machine was removed in the Model Library: forget the cloud record and close its link."""
    rec = record_for_target(db, tid)
    if rec:
        _stop_link(rec["id"])
        _delete(db, rec["id"])


# =========================================================================== worker-API filter (Phonos side of -R)
def _upstream() -> Tuple[str, int, bool]:
    """Where this Phonos server listens, as seen from this machine."""
    host = os.environ.get("PHONOS_BIND_HOST_EFFECTIVE", "")
    if host in ("", "0.0.0.0", "::", "*"):
        host = "127.0.0.1"
    port = 0
    try:
        port = int(os.environ.get("PHONOS_PORT_EFFECTIVE") or 0)
    except ValueError:
        port = 0
    if not port:
        bind = os.environ.get("GUNICORN_BIND", "")
        try:
            port = int(bind.rsplit(":", 1)[1]) if ":" in bind else 0
        except ValueError:
            port = 0
    try:
        from .tls import https_enabled

        tls = bool(https_enabled())
    except Exception:  # noqa: BLE001
        tls = False
    return host, port or 5041, tls


def _read_head(conn: socket.socket, limit: int = 16384) -> Tuple[bytes, bytes]:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            raise ConnectionError("closed before the request head")
        buf += chunk
        if len(buf) > limit:
            raise ConnectionError("request head too large")
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head, rest


def filter_request(head: bytes) -> Tuple[Optional[bytes], int, str]:
    """(rewritten head | None, content length, refusal reason). Only the worker API passes, one request per
    connection (``Connection: close``), so a client cannot smuggle a second request past the path check."""
    lines = head.split(b"\r\n")
    try:
        method, target, version = lines[0].split(b" ")
    except ValueError:
        return None, 0, "bad request line"
    if method not in (b"GET", b"POST") or not version.startswith(b"HTTP/1."):
        return None, 0, "method not allowed"
    if not target.startswith(API_PREFIX) or b".." in target or b"\\" in target or b"%2e" in target.lower():
        return None, 0, "only the remote worker API is reachable over the SSH link"
    length = 0
    out = [lines[0]]
    for ln in lines[1:]:
        name, _, value = ln.partition(b":")
        key = name.strip().lower()
        if key in (b"connection", b"keep-alive", b"proxy-connection", b"upgrade", b"te", b"trailer"):
            continue
        if key == b"transfer-encoding":
            return None, 0, "chunked bodies are not accepted"
        if key == b"content-length":
            try:
                length = int(value.strip())
            except ValueError:
                return None, 0, "bad content length"
            if not 0 <= length <= MAX_API_BODY:
                return None, 0, "body too large"
        out.append(ln)
    out.append(b"Connection: close")
    return b"\r\n".join(out) + b"\r\n\r\n", length, ""


def _api_filter_handler(conn: socket.socket) -> None:
    conn.settimeout(30)
    head, rest = _read_head(conn)
    new_head, length, reason = filter_request(head)
    if new_head is None:
        body = reason.encode()
        conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\nContent-Length: "
                     + str(len(body)).encode() + b"\r\n\r\n" + body)
        return
    body = rest[:length]
    while len(body) < length:
        chunk = conn.recv(min(65536, length - len(body)))
        if not chunk:
            raise ConnectionError("closed during the body")
        body += chunk
    host, port, tls = _upstream()
    up = socket.create_connection((host, port), timeout=30)
    if tls:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # this server's own self-signed certificate, on this machine
        up = ctx.wrap_socket(up, server_hostname=host)
    try:
        up.sendall(new_head + body)
        while True:
            data = up.recv(65536)
            if not data:
                break
            conn.sendall(data)
    finally:
        try:
            up.close()
        except OSError:
            pass


_FILTER: Dict[str, Any] = {}


def api_filter_port() -> int:
    """Port of this process's worker-API filter on 127.0.0.1 (started on first use)."""
    from . import remote_links

    with _LOCK:
        lst = _FILTER.get("listener")
        if lst is not None and not lst.closed:
            return lst.port
        lst = remote_links._Listener("cloud-api-filter", 0, _api_filter_handler)  # noqa: SLF001
        lst.start()
        _FILTER["listener"] = lst
        return lst.port


# =========================================================================== link supervisor
class _Link(threading.Thread):
    """Keeps ``ssh -N -L … -R …`` running for one cloud worker; restarts it with backoff."""

    def __init__(self, cid: str, argv: List[str]):
        super().__init__(daemon=True, name=f"cloud-link {cid}")
        self.cid, self.argv = cid, argv
        self.stop_event = threading.Event()
        self.proc: Optional[subprocess.Popen] = None
        self.state = "connecting"
        self.since = _now()
        self.last_error = ""
        self._lock_fh = None

    def _acquire(self) -> bool:
        if fcntl is None:
            return True
        path = cloud_dir() / self.cid / "link.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._lock_fh = fh
        return True

    def _set(self, state: str, err: str = "") -> None:
        if state != self.state:
            self.state, self.since = state, _now()
        if err:
            self.last_error = err[:300]

    def run(self) -> None:
        backoff = 2.0
        while not self.stop_event.is_set():
            if self._lock_fh is None and not self._acquire():
                self._set("elsewhere")  # another server process keeps this link
                self.stop_event.wait(15)
                continue
            started = time.monotonic()
            try:
                self.proc = subprocess.Popen(self.argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.PIPE, text=True, errors="replace")
            except OSError as exc:
                self._set("down", f"cannot start ssh: {exc}")
                self.stop_event.wait(30)
                continue
            self._set("connecting")
            errs: List[str] = []
            reader = threading.Thread(target=self._read_err, args=(self.proc, errs), daemon=True)
            reader.start()
            while self.proc.poll() is None and not self.stop_event.is_set():
                if self.state == "connecting" and time.monotonic() - started > 4:
                    self._set("up")
                    backoff = 2.0
                self.stop_event.wait(1)
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            reader.join(timeout=2)
            if self.stop_event.is_set():
                break
            self._set("down", errs[-1] if errs else f"ssh exited with code {self.proc.returncode}")
            if time.monotonic() - started > 120:
                backoff = 2.0
            self.stop_event.wait(backoff)
            backoff = min(backoff * 2, 60.0)
        self._set("stopped")
        if self._lock_fh is not None:
            try:
                self._lock_fh.close()
            except OSError:
                pass

    @staticmethod
    def _read_err(proc: subprocess.Popen, errs: List[str]) -> None:
        try:
            assert proc.stderr is not None
            for ln in proc.stderr:
                ln = ln.strip()
                if ln:
                    errs.append(ln[:300])
                    del errs[:-5]
        except (OSError, ValueError):
            pass

    def stop(self) -> None:
        self.stop_event.set()
        p = self.proc
        if p and p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass


_LINKS: Dict[str, _Link] = {}


def link_argv(rec: Dict[str, Any]) -> List[str]:
    return ssh_argv(rec, "-N", "-o", "ExitOnForwardFailure=yes",
                    "-L", f"127.0.0.1:{int(rec['link_port'])}:127.0.0.1:{WORKER_PORT}",
                    "-R", f"127.0.0.1:{int(rec['api_port'])}:127.0.0.1:{api_filter_port()}")


def _start_link(rec: Dict[str, Any]) -> _Link:
    with _LOCK:
        cur = _LINKS.get(rec["id"])
        argv = link_argv(rec)
        if cur and cur.is_alive() and cur.argv == argv:
            return cur
        if cur:
            cur.stop()
        lk = _Link(rec["id"], argv)
        _LINKS[rec["id"]] = lk
        lk.start()
        return lk


def _stop_link(cid: str) -> None:
    with _LOCK:
        cur = _LINKS.pop(cid, None)
    if cur:
        cur.stop()
        if cur is not threading.current_thread():
            cur.join(timeout=6)


def restart_link(db, cid: str) -> None:
    _stop_link(cid)
    sync(db)


def pause_link(db, cid: str) -> None:
    """Stop the SSH link while a pool VM is hibernated (stopped at Nebius), keeping its record and pinned host key."""
    rec = get_record(db, cid)
    fields: Dict[str, Any] = {"link_wanted": False}
    if rec and rec.get("pool_vm"):
        # Ephemeral public IPs are released on stop; clear host so a recycled IP never blocks a new pool VM.
        fields["host"] = ""
    _update(db, cid, **fields)
    _stop_link(cid)


def resume_on_new_ip(db, cid: str, new_host: str) -> Optional[Dict[str, Any]]:
    """Reconnect a hibernated pool VM after Nebius start() assigns a fresh ephemeral public IP.

    Keeps the pinned ``HostKeyAlias`` and existing enrolled worker so ``phonos-worker.service`` (which
    starts on boot) comes back online without re-running apt, venv, or pairing.
    """
    rec = get_record(db, cid)
    if not rec:
        return None
    host = clean_host(new_host)
    rec = _update(db, cid, host=host, link_wanted=True, state="ready", error="", busy_until=0) or rec
    if rec.get("target_id"):
        from . import model_deploy as dep

        with _rw()._LOCK, dep._STORE_LOCK:  # noqa: SLF001
            workers = _rw()._get(db, _rw().WORKERS_KEY, {})  # noqa: SLF001
            if rec["target_id"] in workers and isinstance(workers[rec["target_id"]], dict):
                workers[rec["target_id"]]["cloud_host"] = host
                _rw()._set(db, _rw().WORKERS_KEY, workers)  # noqa: SLF001
            targets = [t for t in dep._get_json(db, "model_targets", []) if isinstance(t, dict)]  # noqa: SLF001
            for t in targets:
                if t.get("id") == rec["target_id"]:
                    t.update(address=f"{host} (SSH)")
            dep._set_json(db, "model_targets", targets)  # noqa: SLF001
    _stop_link(cid)
    sync(db)
    return rec


def link_state(cid: str) -> Dict[str, Any]:
    lk = _LINKS.get(cid)
    if not lk or not lk.is_alive():
        return {"state": "off", "since": None, "error": ""}
    return {"state": lk.state, "since": lk.since, "error": lk.last_error}


def sync(db, allowed: Optional[bool] = None) -> None:
    """Start/stop SSH links so they match the records and the internet opt-in. Safe to call often."""
    from . import remote_links

    if allowed is None:
        allowed = remote_links.allow_internet(db)
    recs = records(db) if allowed else {}
    want = {cid: r for cid, r in recs.items() if r.get("link_wanted") and r.get("host_keys")}
    for cid in [c for c in list(_LINKS) if c not in want]:
        _stop_link(cid)
    for rec in want.values():
        try:
            _start_link(rec)
        except CloudError as exc:
            logger.warning("Cloud worker %s: %s", rec.get("id"), exc)


def shutdown() -> None:
    for cid in list(_LINKS):
        _stop_link(cid)
    lst = _FILTER.pop("listener", None)
    if lst is not None:
        lst.close()


def tick(app) -> None:
    """Periodic job (and at start-up): bring links back after a restart."""
    try:
        with app.app_context():
            from .database import get_db

            db = get_db()
            if records(db):
                sync(db)
    except Exception as exc:  # noqa: BLE001 - a background job must not die
        logger.warning("Cloud worker links: %s", exc)


# =========================================================================== setup job
_JOBS: Dict[str, threading.Thread] = {}


def start_setup(app, db, cid: str, *, reset_host_key: bool = False) -> None:
    from . import remote_links

    rec = get_record(db, cid)
    if not rec:
        raise CloudError("Unknown cloud GPU.")
    if not remote_links.allow_internet(db):
        raise CloudError("Cloud GPUs are reached over the internet. Turn on \"Allow remote workers over the "
                         "internet\" first.")
    if rec.get("state") in BUSY and float(rec.get("busy_until") or 0) > _now():
        raise CloudError("The setup is already running.")
    with _LOCK:
        th = _JOBS.get(cid)
        if th and th.is_alive():
            raise CloudError("The setup is already running.")
        fields: Dict[str, Any] = {"state": "waiting", "step": STATES["waiting"], "error": "",
                                  "busy_until": _now() + 120}
        if reset_host_key:
            fields.update(host_keys=[], fingerprint="")
            try:
                _known_hosts(cid).unlink()
            except OSError:
                pass
        _update(db, cid, **fields)
        th = threading.Thread(target=_run_setup, args=(app, cid), daemon=True, name=f"cloud-setup {cid}")
        _JOBS[cid] = th
        th.start()


class _Job:
    def __init__(self, app, cid: str):
        self.app, self.cid = app, cid

    def db(self):
        from .database import get_db

        return get_db()

    def rec(self) -> Dict[str, Any]:
        with self.app.app_context():
            rec = get_record(self.db(), self.cid)
        if not rec:
            raise CloudError("The cloud GPU was removed.")
        return rec

    def update(self, **fields) -> None:
        fields.setdefault("busy_until", _now() + 120)  # proves the job is alive; 0 when it ends
        with self.app.app_context():
            _update(self.db(), self.cid, **fields)

    def state(self, state: str, step: Optional[str] = None) -> None:
        self.update(state=state, step=step or STATES.get(state, state))
        self.log(f"— {step or STATES.get(state, state)}", "step")

    def log(self, line: str, level: str = "info") -> None:
        with self.app.app_context():
            _append_log(self.db(), self.cid, line, level)
            _update(self.db(), self.cid, busy_until=_now() + 120)


def _run_setup(app, cid: str) -> None:
    job = _Job(app, cid)
    try:
        _setup_steps(job)
    except CloudError as exc:
        job.log(str(exc), "error")
        job.update(state="error", error=str(exc), busy_until=0)
    except Exception as exc:  # noqa: BLE001 - report, never crash the server
        logger.exception("Cloud worker setup %s failed", cid)
        job.log(f"Unexpected error: {exc}", "error")
        job.update(state="error", error=f"Unexpected error: {exc}", busy_until=0)


def _wait_ssh(job: _Job, rec: Dict[str, Any], timeout: float = SSH_WAIT) -> None:
    deadline = time.monotonic() + timeout
    said = False
    while time.monotonic() < deadline:
        if tcp_open(rec["host"], int(rec["port"])):
            return
        if not said:
            job.log(f"Waiting for SSH on {rec['host']}:{rec['port']} (a new VM needs a minute or two)…")
            said = True
        time.sleep(5)
        job.update()
    raise CloudError(f"No SSH answer from {rec['host']}:{rec['port']} after {int(timeout / 60)} minutes. Is the VM "
                     "running, and does its firewall / security group allow SSH from this network?")


def _pin_host_key(job: _Job, rec: Dict[str, Any]) -> Dict[str, Any]:
    offered = keyscan(rec["host"], int(rec["port"]))
    if not offered:
        raise CloudError("The VM did not offer an SSH host key.")
    fp = preferred_fingerprint(offered)
    if rec.get("host_keys"):
        if not set(offered) & set(rec["host_keys"]):
            raise CloudError("The VM's SSH host key changed since it was first pinned (now " + fp + "). If you "
                             "recreated the VM, run the setup again with \"Trust the new host key\"; otherwise "
                             "someone may be intercepting the connection.")
        job.log(f"Host key matches the pinned one ({rec.get('fingerprint')})")
        return rec
    write_known_hosts(rec["id"], offered)
    job.update(host_keys=offered, fingerprint=fp)
    job.log(f"Host key pinned on first contact: {fp}")
    job.log("Compare it with the VM's console output at your provider if you want to be sure.")
    return job.rec()


def _sign_in(job: _Job, rec: Dict[str, Any]) -> None:
    rc, out = capture_remote(rec, "echo signed_in=1\n", timeout=60)
    if rc == 0 and any("signed_in=1" in ln for ln in out):
        job.log(f"Signed in as {rec['user']}")
        return
    detail = next((ln for ln in reversed(out) if ln.strip()), f"exit code {rc}")
    if "Permission denied" in detail or "publickey" in detail:
        raise CloudError(f"SSH refused the key for user '{rec['user']}'. Add Phonos's public key to that user on "
                         "the VM (cloud console → SSH key, or ~/.ssh/authorized_keys) and run the setup again.")
    raise CloudError(f"SSH sign-in failed: {detail}")


def _scan(job: _Job, rec: Dict[str, Any]) -> Dict[str, Any]:
    rc, out = capture_remote(rec, SCAN_SCRIPT, timeout=120)
    if not any(ln.startswith("scan_done=") for ln in out):
        raise CloudError("The scan did not complete: " + (out[-1] if out else f"exit code {rc}"))
    scan = parse_scan(out)
    job.update(scan=scan)
    job.log(f"{scan.get('os')} · {scan.get('arch')} · {scan.get('cpus')} CPUs · {scan.get('ram_gb')} GB RAM · "
            f"{scan.get('disk_free_gb')} GB free")
    if scan["gpus"]:
        for g in scan["gpus"]:
            job.log(f"GPU: {g.get('name')} · {g.get('vram_gb', '?')} GB · driver {g.get('driver', '?')}")
    elif scan["nvidia_pci"]:
        job.log(f"NVIDIA GPU found ({len(scan['nvidia_pci'])}), no working driver yet")
    else:
        job.log("No NVIDIA GPU found: the worker will run CPU models only.", "warn")
    job.log(f"Docker: {scan.get('docker') or '-'} · runtimes: {scan.get('docker_runtimes') or '-'}")
    if scan["needs"]:
        job.log("Missing: " + ", ".join(NEED_LABELS.get(n, n) for n in scan["needs"]))
    else:
        job.log("Nothing missing")
    return scan


def _install(job: _Job, rec: Dict[str, Any], scan: Dict[str, Any]) -> None:
    items = list(scan["needs"])
    if scan.get("sudo") not in ("yes", "root"):
        if items:
            raise CloudError(f"User '{rec['user']}' cannot use sudo without a password, so Phonos cannot install: "
                             + ", ".join(NEED_LABELS.get(n, n) for n in items) + ".")
        job.log("No password-less sudo: skipping the SSH keep-alive and start-at-boot setup.", "warn")
        return
    if items and scan.get("apt") != "yes":
        raise CloudError("Automatic installs need a Debian/Ubuntu image (apt). Install by hand: "
                         + ", ".join(NEED_LABELS.get(n, n) for n in items) + ", or use an Ubuntu GPU image.")
    if "driver" in items and "ubuntu" not in f"{scan.get('os_id')} {scan.get('os_like')}":
        raise CloudError("The NVIDIA driver can be installed automatically on Ubuntu only. Use the provider's GPU "
                         "image (driver included) or install the driver by hand.")
    job.state("installing")
    rc = run_remote(rec, install_script(items), lambda ln: job.log(ln), timeout=2700)
    if rc != 0:
        raise CloudError(f"Installing failed (exit code {rc}); see the log above.")
    if "driver" in items:
        job.state("rebooting")
        run_remote(rec, "(sleep 2; sudo -n systemctl reboot || systemctl reboot) >/dev/null 2>&1 &\necho rebooting\n",
                   lambda ln: None, timeout=30)
        time.sleep(20)
        _wait_ssh(job, rec, timeout=900)
        time.sleep(5)
        _pin_host_key(job, job.rec())


def _setup_steps(job: _Job) -> None:
    rec = job.rec()
    job.log(f"Setting up {rec['name']} ({rec['user']}@{rec['host']}:{rec['port']})", "step")
    job.state("waiting")
    _wait_ssh(job, rec)
    rec = _pin_host_key(job, rec)
    _sign_in(job, rec)

    job.state("scanning")
    scan = _scan(job, rec)
    _install(job, rec, scan)
    if scan["needs"]:
        job.state("scanning", "Checking again")
        scan = _scan(job, job.rec())
        left = [n for n in scan["needs"] if n != "docker_group" or scan.get("docker_access") != "yes"]
        if left:
            raise CloudError("Still missing after the install: " + ", ".join(NEED_LABELS.get(n, n) for n in left) + ".")

    job.state("linking")
    job.update(link_wanted=True)
    with job.app.app_context():
        sync(job.db())
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        st = link_state(job.cid)
        if st["state"] in ("up", "elsewhere"):
            break
        time.sleep(1)
    st = link_state(job.cid)
    if st["state"] not in ("up", "elsewhere"):
        raise CloudError("The SSH link did not come up: " + (st.get("error") or st["state"]))
    job.log("SSH link up")

    job.state("enrolling")
    rec = job.rec()
    with job.app.app_context():
        token = issue_enrol_token(job.db(), job.cid)
    rc = run_remote(rec, worker_script(rec, token), lambda ln: job.log(ln), timeout=900)
    if rc == 255:
        job.log("SSH connection dropped during worker install (exit 255); waiting 10 s and retrying once…", "warn")
        time.sleep(10)
        if tcp_open(rec["host"], int(rec["port"]), timeout=10):
            with job.app.app_context():
                restart_link(job.db(), job.cid)
                token = issue_enrol_token(job.db(), job.cid)
            r_deadline = time.monotonic() + 30
            while time.monotonic() < r_deadline:
                if link_state(job.cid)["state"] in ("up", "elsewhere"):
                    break
                time.sleep(1)
            rc = run_remote(job.rec(), worker_script(job.rec(), token), lambda ln: job.log(ln), timeout=900)
    if rc != 0:
        try:  # what the worker itself said, before the VM may be deleted
            run_remote(rec, WORKER_DIAG_SCRIPT, lambda ln: job.log(ln, "warn"), timeout=60)
        except Exception:  # noqa: BLE001
            pass
        raise CloudError(f"Installing the worker failed (exit code {rc}); see the log above.")

    dm = rec.get("deadman") if isinstance(rec.get("deadman"), dict) else None
    if dm:  # rented by the FyreFly Cloud pool: the VM must stop by itself if the relay disappears
        dm_script = deadman_script(int(dm.get("no_contact_s") or 900), int(dm.get("max_uptime_s") or 45000))
        rc = run_remote(rec, dm_script, lambda ln: job.log(ln), timeout=120)
        if rc == 255:
            job.log("SSH connection dropped installing dead man's switch (exit 255); retrying once…", "warn")
            time.sleep(8)
            if tcp_open(rec["host"], int(rec["port"]), timeout=10):
                rc = run_remote(job.rec(), dm_script, lambda ln: job.log(ln), timeout=120)
        if rc != 0:
            raise CloudError(f"Installing the dead man's switch failed (exit code {rc}).")
    job.log("Waiting for the worker's first heartbeat…")
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        rec = job.rec()
        if rec.get("target_id"):
            with job.app.app_context():
                ws = _rw().worker_status(job.db()).get(rec["target_id"]) or {}
            if ws.get("online"):
                docker = ws.get("docker") or {}
                gpu = "with NVIDIA GPU runtime" if docker.get("gpu_runtime") else "CPU only"
                job.log(f"Worker online ({gpu}). '{rec['name']}' is now a deploy target in the Model Library.")
                job.update(state="ready", step=STATES["ready"], error="", busy_until=0)
                return
        time.sleep(3)
        job.update()
    raise CloudError("The worker was installed but sent no heartbeat within 2 minutes. Check the log on the VM: "
                     "sh ~/.phonos-worker/phonos-worker.sh logs")


# =========================================================================== removal
def remove(db, cid: str, *, uninstall: bool = True) -> Dict[str, Any]:
    """Uninstall the worker on the VM (best effort), remove the deploy target, close the link, forget it."""
    from . import model_deploy as dep

    rec = get_record(db, cid)
    if not rec:
        raise CloudError("Unknown cloud GPU.")
    if rec.get("target_id") and any(d.get("target") == rec["target_id"] for d in dep.list_deployments(db).values()):
        raise CloudError("Remove the models deployed on this cloud GPU first (Model Library).")
    note = ""
    if uninstall and rec.get("host_keys"):
        try:
            rc, out = capture_remote(rec, UNINSTALL_SCRIPT, timeout=120)
            note = "worker uninstalled on the VM" if any("uninstall_done=1" in ln for ln in out) else \
                f"could not uninstall on the VM ({out[-1] if out else rc})"
        except (CloudError, OSError, subprocess.SubprocessError) as exc:
            note = f"could not uninstall on the VM ({exc})"
    _stop_link(cid)
    if rec.get("target_id"):
        try:
            dep.delete_target(db, rec["target_id"])
        except Exception as exc:  # noqa: BLE001 - the record goes anyway
            logger.warning("Cloud worker %s: removing target %s failed: %s", cid, rec.get("target_id"), exc)
    _delete(db, cid)
    return {"note": note}
