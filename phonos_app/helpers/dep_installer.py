"""In-app installer: install what Phonos needs on this machine and (re)launch it.

Used by Server Settings → Dependencies and the first-run setup wizard, so nobody has to run
``scripts/setup.sh`` in a terminal. :mod:`dependencies` says what is missing; this module fixes it:

* **Python packages** — ``pip install`` into the running interpreter (not for the standalone binary,
  which bundles Python and its packages).
* **Docker** — the distribution's package (apt, dnf, yum, pacman, zypper, apk), then the daemon is
  started (systemd, OpenRC, ``service``, or ``dockerd`` directly where there is no init, e.g. WSL).
* **Redis** — the Phonos-managed Redis (:mod:`redis_bootstrap`): a Docker container when Docker works,
  otherwise the distribution's ``redis-server`` is installed and started.
* **NVIDIA runtime** — ``nvidia-container-toolkit`` when an NVIDIA driver is present.
* **Relaunch** — starts the Docker daemon, the managed Redis and every stopped Phonos container
  (databases, model servers), and re-deploys model servers whose container is missing (pull/build).

System packages need root: Phonos uses root directly, passwordless ``sudo``, or ``sudo -S`` with a
password typed in the browser (kept in memory for that one job only, never logged or stored).
Work runs as a background job with a live log, like model deploys.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

PKG_MANAGERS = ("apt-get", "dnf", "yum", "pacman", "zypper", "apk", "brew")

# What to install per package manager; each entry is a list of alternatives tried in order.
SYSTEM_PACKAGES: Dict[str, Dict[str, List[List[str]]]] = {
    "docker": {
        "apt-get": [["docker.io"]],
        "dnf": [["moby-engine"], ["docker"]],
        "yum": [["docker"]],
        "pacman": [["docker"]],
        "zypper": [["docker"]],
        "apk": [["docker"]],
    },
    "docker-compose": {
        "apt-get": [["docker-compose-v2"], ["docker-compose-plugin"]],
        "dnf": [["docker-compose"]],
        "pacman": [["docker-compose"]],
        "apk": [["docker-cli-compose"]],
    },
    "redis": {
        "apt-get": [["redis-server"]],
        "dnf": [["redis"], ["valkey"]],
        "yum": [["redis"]],
        "pacman": [["valkey"], ["redis"]],
        "zypper": [["redis"]],
        "apk": [["redis"]],
        "brew": [["redis"]],
    },
    "nvidia": {
        "apt-get": [["nvidia-container-toolkit"]],
        "dnf": [["nvidia-container-toolkit"]],
        "yum": [["nvidia-container-toolkit"]],
        "pacman": [["nvidia-container-toolkit"]],
        "zypper": [["nvidia-container-toolkit"]],
    },
}

# Items the UI can ask to fix, in the order they run (Docker before Redis: Redis prefers a container).
FIXABLE = ("packages", "docker", "redis", "gpu", "relaunch")

# Optional Python packages installed automatically (Docker SDK powers notebook kernels;
# alphagenome powers the Google DeepMind AlphaGenome hosted API). The other extras
# (GeoIP, quantum) are large and opt-in: pip install -e '.[geoip]' / '.[quantum]'.
AUTO_OPTIONAL = ("docker", "alphagenome")

DOCKERD_LOG = "/var/log/phonos-dockerd.log"
SETTINGS_FILE = "auto-install.json"


class NeedsPassword(Exception):
    """Installing system packages needs root and no password was given."""


# --------------------------------------------------------------------------- environment
def is_frozen() -> bool:
    """True for the standalone binary (PyInstaller): Python and its packages are bundled."""
    return bool(getattr(sys, "frozen", False))


def package_manager() -> Optional[str]:
    for pm in PKG_MANAGERS:
        if shutil.which(pm):
            return pm
    return None


def privilege() -> Dict[str, Any]:
    """How this process can run root commands."""
    root = hasattr(os, "geteuid") and os.geteuid() == 0
    sudo = shutil.which("sudo")
    nopass = False
    if sudo and not root:
        try:
            nopass = subprocess.run([sudo, "-n", "true"], capture_output=True, timeout=5, check=False).returncode == 0
        except (OSError, subprocess.SubprocessError):
            nopass = False
    pm = package_manager()
    return {
        "root": bool(root),
        "sudo": bool(sudo),
        "sudo_nopass": nopass,
        "needs_password": bool(sudo) and not root and not nopass and pm != "brew",
        "can_install": bool(root or sudo or pm == "brew"),
        "package_manager": pm,
        "platform": sys.platform,
        "frozen": is_frozen(),
        "init": init_system(),
    }


def init_system() -> str:
    if os.path.isdir("/run/systemd/system") and shutil.which("systemctl"):
        return "systemd"
    if os.path.exists("/run/openrc/softlevel") and shutil.which("rc-service"):
        return "openrc"
    if shutil.which("service"):
        return "sysv"
    return "none"


def settings_path(base_dir: Path) -> Path:
    return Path(base_dir) / SETTINGS_FILE


def load_settings(base_dir: Path) -> Dict[str, Any]:
    try:
        data = json.loads(settings_path(base_dir).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(base_dir: Path, data: Dict[str, Any]) -> None:
    path = settings_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


def auto_on_launch_enabled(base_dir: Path) -> bool:
    env = os.environ.get("PHONOS_AUTO_INSTALL", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    if os.environ.get("PHONOS_IN_DOCKER") == "1":
        return False
    settings = load_settings(base_dir)
    if "auto_on_launch" in settings:
        return bool(settings["auto_on_launch"])
    return True


# --------------------------------------------------------------------------- jobs
_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    with _JOBS_LOCK:
        j = _JOBS.get(job_id)
        if not j:
            return None
        log = list(j["log"][-400:])
        return dict(j, log=log, log_start=j["log_total"] - len(log))


def active_job() -> Optional[str]:
    with _JOBS_LOCK:
        for jid, j in _JOBS.items():
            if j["state"] in ("queued", "running"):
                return jid
    return None


def _log(job_id: str, line: str = "", *, step: Optional[str] = None, state: Optional[str] = None) -> None:
    with _JOBS_LOCK:
        j = _JOBS[job_id]
        for part in (line or "").splitlines() or ([line] if line else []):
            j["log"].append(part.rstrip()[:500])
            j["log_total"] += 1
        if len(j["log"]) > 2000:
            del j["log"][:500]
        if step:
            j["step"] = step
        if state:
            j["state"] = state


def start_fix(base_dir: Path, items: Optional[List[str]] = None, *, password: Optional[str] = None,
              mode: Optional[str] = None, actor: str = "", app=None, restart_after: bool = False) -> str:
    """Start a background job that fixes ``items`` (default: everything that is missing)."""
    wanted = [i for i in (items or FIXABLE) if i in FIXABLE]
    if not wanted:
        raise ValueError("Nothing to fix.")
    if active_job():
        raise ValueError("An install job is already running.")
    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        _JOBS[job_id] = {"id": job_id, "items": wanted, "state": "queued", "step": "Queued", "log": [],
                         "log_total": 0, "started_at": _now(), "finished_at": None, "actor": actor,
                         "results": {}, "restart": False}
    th = threading.Thread(target=_run, args=(job_id, Path(base_dir), wanted, password, mode, app, restart_after),
                          name=f"dep-fix-{job_id}", daemon=True)
    th.start()
    return job_id


def _run(job_id: str, base_dir: Path, items: List[str], password: Optional[str], mode: Optional[str],
         app, restart_after: bool) -> None:
    say = lambda line="", **kw: _log(job_id, line, **kw)  # noqa: E731
    actor = str((get_job(job_id) or {}).get("actor") or "")
    priv = privilege()
    say(f"Platform {priv['platform']}, package manager {priv['package_manager'] or 'none'}, "
        f"init {priv['init']}, {'root' if priv['root'] else ('sudo' if priv['sudo'] else 'no root access')}",
        step="Starting", state="running")
    runner = _Privileged(priv, password, say)
    results: Dict[str, str] = {}
    steps: Dict[str, Callable[[], str]] = {
        "packages": lambda: fix_packages(say),
        "docker": lambda: fix_docker(runner, say),
        "redis": lambda: fix_redis(runner, base_dir, mode, say),
        "gpu": lambda: fix_gpu(runner, say),
        "relaunch": lambda: relaunch(runner, base_dir, mode, say, app, explicit=actor != "launcher"),
    }
    failed = False
    for item in items:
        try:
            results[item] = steps[item]()
        except NeedsPassword:
            results[item] = "needs password"
            failed = True
            say("Root access is needed: enter the sudo password and try again.", step="Needs password")
            break
        except Exception as exc:  # noqa: BLE001 - report and continue with the next item
            failed = True
            results[item] = f"failed: {exc}"
            say(f"{item}: failed — {exc}")
            logger.warning("Dependency fix %s failed: %s", item, exc)
    runner.forget()
    with _JOBS_LOCK:
        _JOBS[job_id]["results"] = results
        _JOBS[job_id]["finished_at"] = _now()
    if failed:
        say("Finished with problems: see the lines above.", step="Finished with problems", state="failed")
        return
    say("All done.", step="Done", state="done")
    if restart_after:
        try:
            from .updater import schedule_restart

            if schedule_restart(2.0):
                with _JOBS_LOCK:
                    _JOBS[job_id]["restart"] = True
                say("Restarting Phonos so every part uses the new services…")
        except Exception as exc:  # noqa: BLE001
            say(f"Could not restart Phonos automatically ({exc}); restart it to use the new services.")


# --------------------------------------------------------------------------- privileged commands
class _Privileged:
    """Run commands as root (directly, ``sudo -n`` or ``sudo -S`` with the given password) and stream output."""

    def __init__(self, priv: Dict[str, Any], password: Optional[str], say):
        self.priv = priv
        self._password = password or None
        self.say = say
        self._apt_updated = False

    def forget(self) -> None:
        self._password = None

    def prefix(self) -> List[str]:
        if self.priv["root"] or self.priv["package_manager"] == "brew":
            return []
        if not self.priv["sudo"]:
            raise RuntimeError("Phonos is not running as root and sudo is not installed.")
        if self.priv["sudo_nopass"]:
            return ["sudo", "-n"]
        if not self._password:
            raise NeedsPassword()
        return ["sudo", "-S", "-p", ""]

    def run(self, cmd: List[str], timeout: float = 1800, check: bool = True, root: bool = True) -> int:
        full = (self.prefix() if root else []) + cmd
        shown = " ".join(cmd)
        self.say(f"$ {shown}")
        stdin = subprocess.PIPE if full[:2] == ["sudo", "-S"] else subprocess.DEVNULL
        try:
            proc = subprocess.Popen(full, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, bufsize=1)
        except OSError as exc:
            raise RuntimeError(f"cannot run {cmd[0]}: {exc.strerror or exc}") from exc
        if stdin == subprocess.PIPE:
            try:
                proc.stdin.write(self._password + "\n")
                proc.stdin.close()
            except OSError:
                pass
        t0 = time.monotonic()
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            if line and "password for" not in line.lower():
                self.say("  " + line)
            if time.monotonic() - t0 > timeout:
                proc.kill()
                raise RuntimeError(f"{shown} took longer than {int(timeout)}s")
        rc = proc.wait()
        if rc != 0 and stdin == subprocess.PIPE and rc == 1 and time.monotonic() - t0 < 5:
            # sudo -S with a wrong password fails fast with status 1.
            self._password = None
        if check and rc != 0:
            raise RuntimeError(f"{shown} exited with status {rc}")
        return rc

    def install(self, what: str) -> str:
        pm = self.priv["package_manager"]
        if not pm:
            raise RuntimeError("No supported package manager found (apt, dnf, yum, pacman, zypper, apk, brew).")
        alternatives = SYSTEM_PACKAGES.get(what, {}).get(pm)
        if not alternatives:
            raise RuntimeError(f"Don't know how to install {what} with {pm}.")
        if pm == "apt-get" and not self._apt_updated:
            self.run(["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "update", "-qq"])
            self._apt_updated = True
        last = ""
        for pkgs in alternatives:
            cmd = {
                "apt-get": ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y",
                            "--no-install-recommends", *pkgs],
                "dnf": ["dnf", "install", "-y", *pkgs],
                "yum": ["yum", "install", "-y", *pkgs],
                "pacman": ["pacman", "-S", "--noconfirm", "--needed", *pkgs],
                "zypper": ["zypper", "--non-interactive", "install", *pkgs],
                "apk": ["apk", "add", "--no-cache", *pkgs],
                "brew": ["brew", "install", *pkgs],
            }[pm]
            try:
                self.run(cmd)
                return " ".join(pkgs)
            except NeedsPassword:
                raise
            except RuntimeError as exc:
                last = str(exc)
        raise RuntimeError(last or f"could not install {what}")


# --------------------------------------------------------------------------- fixes
def fix_packages(say) -> str:
    from . import dependencies as deps

    if is_frozen():
        say("Standalone binary: Python and its packages are bundled, nothing to install.", step="Python packages")
        return "bundled"
    missing = [(mod, req) for mod, req, required, _what in deps.PACKAGES
               if (required or mod in AUTO_OPTIONAL) and not __import__("importlib.util").util.find_spec(mod)]
    say(step="Python packages")
    if not missing:
        say("All Python packages are installed.")
        return "ok"
    reqs = [req for _mod, req in missing]
    say(f"Installing into {sys.prefix}: {', '.join(reqs)}")
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *reqs]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    assert proc.stdout is not None
    for line in proc.stdout:
        if line.strip():
            say("  " + line.rstrip())
    if proc.wait() != 0:
        raise RuntimeError("pip install failed")
    __import__("importlib").invalidate_caches()
    return "installed " + ", ".join(reqs)


def _docker_ok() -> bool:
    from . import container_manager as cm

    try:
        return bool(cm.status().get("available"))
    except Exception:  # noqa: BLE001
        return False


def _start_docker_daemon(runner: _Privileged, say) -> None:
    init = runner.priv["init"]
    if init == "systemd":
        runner.run(["systemctl", "enable", "--now", "docker"], check=False)
    elif init == "openrc":
        runner.run(["rc-update", "add", "docker", "default"], check=False)
        runner.run(["rc-service", "docker", "start"], check=False)
    elif init == "sysv":
        runner.run(["service", "docker", "start"], check=False)
    if init != "none" and _wait_for(_docker_ok, 20):
        return
    if shutil.which("dockerd"):
        # No init system (WSL, minimal containers): start the daemon directly in its own session so
        # restarting Phonos cannot kill dockerd or its docker-proxy port forwarders.
        say("Starting dockerd directly (no init system manages it here).")
        detach = "setsid dockerd" if shutil.which("setsid") else "nohup dockerd"
        runner.run(["sh", "-c", f"{detach} >{DOCKERD_LOG} 2>&1 </dev/null &"], check=False)
        if _wait_for(_docker_ok, 40):
            return
        say(f"dockerd did not come up; its log is in {DOCKERD_LOG}.")
    raise RuntimeError("The Docker daemon is installed but not reachable.")


def _wait_for(check: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(1.0)
    return check()


def _add_user_to_docker_group(runner: _Privileged, say) -> None:
    if runner.priv["root"]:
        return
    user = os.environ.get("USER") or os.environ.get("LOGNAME")
    if not user:
        return
    if shutil.which("usermod"):
        runner.run(["usermod", "-aG", "docker", user], check=False)
    elif shutil.which("addgroup"):
        runner.run(["addgroup", user, "docker"], check=False)
    say(f"Added {user} to the 'docker' group. Phonos uses it after the next login/restart of the session.")


def fix_docker(runner: _Privileged, say) -> str:
    say(step="Docker")
    if _docker_ok():
        say("Docker is installed and running.")
        return "ok"
    if sys.platform == "darwin":
        raise RuntimeError("On macOS install Docker Desktop (https://www.docker.com/products/docker-desktop/).")
    if not shutil.which("docker"):
        say("Installing Docker Engine…")
        runner.install("docker")
        try:
            runner.install("docker-compose")
        except NeedsPassword:
            raise
        except RuntimeError:
            say("  (docker compose plugin not available here; Phonos does not need it)")
        _add_user_to_docker_group(runner, say)
    say("Starting the Docker daemon…", step="Docker: starting daemon")
    _start_docker_daemon(runner, say)
    say("Docker is running.")
    return "installed and started"


def fix_redis(runner: _Privileged, base_dir: Path, mode: Optional[str], say) -> str:
    from . import redis_bootstrap as rb

    say(step="Redis")
    res = rb.ensure_redis(base_dir, mode)
    if res["backend"] not in ("memory",):
        say(f"Redis ready: {res['backend']} {res['detail']}")
        _rebind()
        return res["backend"]
    say(f"No Redis yet ({res['detail']}).")
    if not _docker_ok() and not (shutil.which("redis-server") or shutil.which("valkey-server")):
        say("Installing redis-server…")
        runner.install("redis")
    res = rb.ensure_redis(base_dir, mode)
    if res["backend"] == "memory":
        raise RuntimeError(f"Redis could not be started: {res['detail']}")
    say(f"Redis ready: {res['backend']} {res['detail']}")
    _rebind()
    return res["backend"]


def _rebind() -> None:
    """Point the running app's Redis pool at the (new) managed Redis."""
    try:
        from ..launcher import _rebind_redis

        if os.environ.get("REDIS_HOST"):
            _rebind_redis()
    except Exception as exc:  # noqa: BLE001
        logger.info("Redis rebind skipped: %s", exc)


def fix_gpu(runner: _Privileged, say) -> str:
    say(step="NVIDIA runtime")
    exe = shutil.which("nvidia-smi")
    if not exe:
        say("No NVIDIA driver on this machine: GPU support is not available (CPU models still work).")
        return "no gpu"
    from . import dependencies as deps

    if deps.check_gpu()["ok"]:
        say("The Docker NVIDIA runtime is already set up.")
        return "ok"
    if not _docker_ok():
        raise RuntimeError("Docker must be running first.")
    if not shutil.which("nvidia-ctk"):
        say("Installing nvidia-container-toolkit…")
        try:
            runner.install("nvidia")
        except NeedsPassword:
            raise
        except RuntimeError as exc:
            raise RuntimeError(f"{exc}. Add NVIDIA's package repository first: https://docs.nvidia.com/datacenter/"
                               "cloud-native/container-toolkit/latest/install-guide.html") from exc
    runner.run(["nvidia-ctk", "runtime", "configure", "--runtime=docker"])
    say("Restarting Docker to load the NVIDIA runtime…")
    if runner.priv["init"] == "systemd":
        runner.run(["systemctl", "restart", "docker"], check=False)
    elif runner.priv["init"] == "openrc":
        runner.run(["rc-service", "docker", "restart"], check=False)
    elif runner.priv["init"] == "sysv":
        runner.run(["service", "docker", "restart"], check=False)
    else:
        runner.run(["sh", "-c", "pkill dockerd; sleep 2"], check=False)
        _start_docker_daemon(runner, say)
    _wait_for(_docker_ok, 30)
    return "configured"


def _tcp_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return s.connect_ex((host, port)) == 0
    except OSError:
        return False


def relaunch(runner: _Privileged, base_dir: Path, mode: Optional[str], say, app=None, *, explicit: bool = True) -> str:
    """Start what should be running: Docker, Phonos' Redis, and Phonos containers.

    ``explicit`` (an admin pressed the button): stopped Phonos containers are started. At launch
    (``explicit=False``) only the containers in autostart start. Model servers start only when they are in
    autostart, either way: "Fix" and "Relaunch services" run this too, and must not bring back a model the
    admin stopped (each takes gigabytes of memory); Model Library starts them one by one. Missing model
    servers are never re-deployed here (that would build and download gigabytes without anyone asking).
    """
    say(step="Relaunching services")
    done: List[str] = []
    if shutil.which("docker") and not _docker_ok():
        say("Docker is installed but not running: starting it…")
        try:
            _start_docker_daemon(runner, say)
            done.append("docker")
        except (NeedsPassword, RuntimeError) as exc:
            say(f"Could not start Docker automatically ({exc}); continuing with local fallbacks.")
    from . import redis_bootstrap as rb

    res = rb.ensure_redis(base_dir, mode)
    say(f"Redis: {res['backend']} — {res['detail']}")
    if res["backend"] != "memory":
        _rebind()
    if not _docker_ok():
        say("Docker is not available: skipping containers.")
        return ", ".join(done) or "nothing to relaunch"
    from . import container_manager as cm

    try:
        listing = cm.list_containers()
    except Exception as exc:  # noqa: BLE001
        say(f"Could not list containers: {exc}")
        listing = {}
    grouped = listing.get("containers") or {}
    # Only Phonos' own containers: "other" holds containers Phonos did not create.
    own = [(kind, c) for kind, rows in grouped.items() if kind != "other" for c in rows or []]
    for kind, c in own:
        state = str(c.get("state") or "").lower()
        ref = c.get("name") or c.get("id")
        may_start = c.get("autostart") or c.get("core") or (explicit and kind != "model")
        if state in ("exited", "created", "stopped", "dead") and not may_start:
            continue  # not in autostart: it only runs when someone starts it
        if state in ("exited", "created", "stopped", "dead"):
            try:
                cm.action(ref, "start")
                say(f"Started container {ref}.")
                done.append(str(ref))
            except Exception as exc:  # noqa: BLE001
                say(f"Could not start {ref}: {exc}")
        elif state == "running":
            host_ports = [int(p["host"]) for p in (c.get("ports") or []) if p.get("host")]
            if host_ports and not any(_tcp_open("127.0.0.1", hp) for hp in host_ports):
                try:
                    cm.action(ref, "restart")
                    say(f"Restarted {ref} (host port {host_ports[0]} was not answering).")
                    done.append(str(ref))
                except Exception as exc:  # noqa: BLE001
                    say(f"Could not restart {ref}: {exc}")
    done += _relaunch_models(say, app, explicit=explicit)
    return ", ".join(done) or "everything was already running"


def _relaunch_models(say, app=None, *, explicit: bool = True) -> List[str]:
    """Start the stopped model servers that are in autostart (``explicit`` does not change that: a model
    the admin stopped stays stopped). Missing ones are reported, never re-deployed automatically."""
    if app is None:
        if "phonos_app.app" not in sys.modules:
            # Launcher stage: don't import the whole app early just for this.
            say("Model servers: start them from Model Library (or they are relaunched with the next fix).")
            return []
        try:
            from ..app import app as flask_app

            app = flask_app
        except Exception:  # noqa: BLE001
            return []
    out: List[str] = []
    try:
        from . import model_deploy as dep
        from .database import get_db

        with app.app_context():
            db = get_db()
            deployments = dep.reconcile_deployments(db)
            for model_id, d in deployments.items():
                status = str(d.get("status") or "").lower()
                if status == "stopped" and not d.get("autostart"):
                    continue
                if status == "stopped":
                    try:
                        dep.container_action(db, model_id, "start")
                        say(f"Started model server {model_id}.")
                        out.append(model_id)
                    except Exception as exc:  # noqa: BLE001
                        say(f"Could not start model server {model_id}: {exc}")
                elif status == "missing":
                    say(f"Model server {model_id}: its container is gone. Re-deploy it from Model Library "
                        "when you need it (Phonos never builds or downloads a model by itself).")
    except Exception as exc:  # noqa: BLE001
        say(f"Model servers skipped: {exc}")
    return out


# --------------------------------------------------------------------------- report for the UI
def plan(base_dir: Path) -> Dict[str, Any]:
    """The dependency report plus which items Phonos can fix itself, and how."""
    from . import dependencies as deps

    rep = deps.report(Path(base_dir), ensure=False)
    priv = privilege()
    pm = priv["package_manager"]
    can_root = priv["can_install"]
    fix_for: Dict[str, Dict[str, Any]] = {}
    for item in rep["items"]:
        name = item["name"]
        key, auto, how = None, False, ""
        if name.startswith("Python package"):
            req = name.replace("Python package", "").strip()
            if item["required"] or req in AUTO_OPTIONAL:
                key, auto = "packages", not is_frozen()
                how = "pip install into this Phonos environment"
            else:
                how = "optional extra, install on demand: " + (item.get("fix") or "pip install")
        elif name == "Redis":
            key, auto = "redis", True
            how = "Phonos-managed Redis (Docker container, or the system redis-server)"
        elif name == "Docker":
            installed = bool(shutil.which("docker"))
            can_pkg = bool(SYSTEM_PACKAGES["docker"].get(pm or ""))
            key, auto = "docker", can_root and sys.platform != "darwin" and (installed or can_pkg)
            how = ("start the Docker daemon" if installed else f"install with {pm} and start the daemon") if auto else "install Docker manually"
        elif name == "NVIDIA GPU":
            key = "gpu"
            auto = bool(shutil.which("nvidia-smi")) and can_root and bool(SYSTEM_PACKAGES["nvidia"].get(pm or ""))
            how = "install nvidia-container-toolkit and configure Docker" if auto else ""
        elif name == "Python":
            how = ("Python is bundled with the standalone binary" if is_frozen()
                   else "Python must exist before Phonos starts: use the standalone binary or installer")
        item = dict(item, fix_key=key, auto_fix=bool(auto and not item["ok"]), fix_how=how)
        fix_for[name] = item
    items = list(fix_for.values())
    return {
        "ok": rep["ok"],
        "items": items,
        "privilege": priv,
        "fixable": sorted({i["fix_key"] for i in items if i["auto_fix"]}),
        "auto_on_launch": auto_on_launch_enabled(Path(base_dir)),
        "active_job": active_job(),
    }


def autofix_on_launch(base_dir: Path, mode: Optional[str] = None) -> None:
    """Called by the launcher when auto-install is on: fix what is missing without asking (root/sudo -n only)."""
    if os.environ.get("PHONOS_AUTOFIX_DONE") == "1" or not auto_on_launch_enabled(base_dir):
        return
    try:
        p = plan(base_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"[Phonos] Dependency check failed: {exc}", file=sys.stderr)
        return
    items = [k for k in FIXABLE if k in p["fixable"]] + ["relaunch"]
    if p["privilege"]["needs_password"]:
        if any(i in ("docker", "gpu") for i in items):
            print("[Phonos] Auto-install is on but root needs a password: open Server Settings → Dependencies.",
                  file=sys.stderr)
        items = [i for i in items if i in ("packages", "redis", "relaunch")]
    print(f"[Phonos] Auto-install: fixing {', '.join(items)} …", file=sys.stderr)
    job_id = start_fix(base_dir, items, mode=mode, actor="launcher")
    while True:
        job = get_job(job_id) or {}
        if job.get("state") in ("done", "failed"):
            break
        time.sleep(0.25)
    for line in (job.get("log") or [])[-40:]:
        print(f"[Phonos]   {line}", file=sys.stderr)
