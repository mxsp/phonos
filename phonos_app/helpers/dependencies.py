"""What Phonos needs on this machine, and what is missing (``phonos deps``).

Checks Python, the Python packages (core and the optional extras), Redis, Docker and the
NVIDIA GPU runtime. ``ensure=True`` also starts the Phonos-managed Redis (see
:mod:`redis_bootstrap`). It never installs system packages: that needs root and is done by
``scripts/setup.sh`` / ``deploy/install-server.sh``, and the report says which command to run.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# import name -> (pip requirement, required?, what it is for)
PACKAGES = [
    ("flask", "flask", True, "web server"),
    ("rdkit", "rdkit", True, "chemistry (molecules, SMILES, 2D/3D)"),
    ("Bio", "biopython", True, "sequences and structures"),
    ("redis", "redis", True, "Redis client (job queue, live updates)"),
    ("alphagenome", "alphagenome", False, "Google DeepMind AlphaGenome hosted API client"),
    ("docker", "docker", False, "Docker SDK: notebook kernel containers (extra: .[docker])"),
    ("geoip2", "geoip2", False, "GeoIP lookups (extra: .[geoip])"),
    ("qiskit", "qiskit", False, "quantum chemistry jobs (extra: .[quantum])"),
]
MIN_PYTHON = (3, 11)


def _item(name: str, ok: bool, detail: str, required: bool = True, fix: str = "") -> Dict[str, Any]:
    return {"name": name, "ok": ok, "required": required, "detail": detail, "fix": fix}


def check_python() -> Dict[str, Any]:
    v = sys.version_info
    ok = (v.major, v.minor) >= MIN_PYTHON
    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    return _item("Python", ok, f"{v.major}.{v.minor}.{v.micro} ({'virtualenv ' + sys.prefix if in_venv else sys.executable})",
                 fix="" if ok else "Install Python 3.11+ (scripts/setup.sh does this with your package manager).")


def check_packages() -> List[Dict[str, Any]]:
    out = []
    pip = f"{sys.executable} -m pip install"
    for mod, req, required, what in PACKAGES:
        ok = importlib.util.find_spec(mod) is not None
        extra = {"docker": ".[docker]", "geoip2": ".[geoip]", "qiskit": ".[quantum]"}.get(req)
        fix = "" if ok else (f"{pip} -e '{extra}'" if extra else f"{pip} -e .")
        out.append(_item(f"Python package {req}", ok, what if ok else f"missing — {what}", required, fix))
    return out


def check_redis(base_dir: Path, ensure: bool) -> Dict[str, Any]:
    from . import redis_bootstrap as rb

    if ensure:
        res = rb.ensure_redis(base_dir, None)
        ok = res["backend"] not in ("memory",)
        detail = {"configured": "configured server", "docker": "Phonos-managed (Docker container phonos-db-core)",
                  "binary": "Phonos-managed (local redis-server)", "managed": "Phonos-managed",
                  "skipped": "managed Redis disabled (PHONOS_REDIS_MODE / PHONOS_MANAGED_REDIS)"}.get(res["backend"], res["backend"])
        return _item("Redis", ok, f"{detail}: {res['detail']}", True,
                     "" if ok else "Install Docker or redis-server (scripts/setup.sh), or set REDIS_HOST/REDIS_PASSWORD.")
    state = rb.state_path(base_dir)
    cfg = rb._configured()
    if cfg and rb._ping(cfg["host"], cfg["port"], cfg["password"])[0]:
        return _item("Redis", True, f"configured server {cfg['host']}:{cfg['port']}")
    if state.is_file():
        st = rb.load_state(base_dir)
        if rb._ping("127.0.0.1", st["port"], st["password"])[0]:
            return _item("Redis", True, f"Phonos-managed on 127.0.0.1:{st['port']}")
    return _item("Redis", False, "not running (Phonos starts its own on launch when Docker or redis-server is available)",
                 True, "phonos deps --ensure")


def check_docker() -> Dict[str, Any]:
    from . import container_manager as cm

    st = cm.status()
    if st.get("available"):
        return _item("Docker", True, f"Engine {st.get('version')} reachable", False)
    fix = "Run scripts/setup.sh (installs Docker Engine and adds you to the 'docker' group)."
    if shutil.which("docker"):
        fix = "Start the Docker daemon, or log out and in again after being added to the 'docker' group."
    return _item("Docker", False, st.get("detail", "not available"), False, fix)


def check_gpu() -> Dict[str, Any]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return _item("NVIDIA GPU", False, "no NVIDIA driver found (CPU-only models still work)", False)
    try:
        proc = subprocess.run([exe, "--query-gpu=name", "--format=csv,noheader"], capture_output=True, text=True,
                              timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return _item("NVIDIA GPU", False, f"nvidia-smi failed: {exc}", False)
    text = (proc.stdout + proc.stderr).strip()
    if proc.returncode != 0 or "Failed to initialize NVML" in text:
        if "mismatch" in text.lower():
            return _item("NVIDIA GPU", False, "driver/library version mismatch (the NVIDIA driver was updated)", False,
                         "Reboot the machine so the new NVIDIA kernel driver is loaded.")
        return _item("NVIDIA GPU", False, f"nvidia-smi error: {text.splitlines()[0][:160] if text else proc.returncode}", False,
                     "Check the NVIDIA driver installation (nvidia-smi must work).")
    out = proc.stdout.strip().splitlines()
    runtime = False
    try:
        from . import container_manager as cm

        info = cm.client().json("GET", "/info", timeout=5) or {}
        runtime = "nvidia" in {str(k).lower() for k in (info.get("Runtimes") or {})}
    except Exception:  # noqa: BLE001
        pass
    name = ", ".join(out) or "GPU"
    if runtime:
        return _item("NVIDIA GPU", True, f"{name}; Docker NVIDIA runtime present", False)
    return _item("NVIDIA GPU", False, f"{name}; Docker NVIDIA runtime missing (GPU containers cannot start)", False,
                 "scripts/setup.sh --with-gpu (installs nvidia-container-toolkit)")


def report(base_dir: Optional[Path] = None, ensure: bool = False) -> Dict[str, Any]:
    if base_dir is None:
        from ..launcher import _default_base_dir

        base_dir = _default_base_dir()
    items = [check_python()] + check_packages() + [check_redis(Path(base_dir), ensure), check_docker(), check_gpu()]
    try:
        from .disk_space import disk_usage

        du = disk_usage(base_dir if Path(base_dir).exists() else Path.home())
        free = du.free
        where = f"on Windows drive {du.limited_by} (WSL disk)" if du.limited_by else f"in {base_dir}"
        items.append(_item("Disk space", free > 5 * 1024 ** 3, f"{free / 1024 ** 3:.1f} GB free {where}", False,
                           "" if free > 5 * 1024 ** 3 else "Free some disk space (models and databases need a lot)."))
    except OSError:
        pass
    return {"ok": all(i["ok"] for i in items if i["required"]), "items": items}


def print_report(rep: Dict[str, Any], stream=None) -> None:
    stream = stream or sys.stdout
    for i in rep["items"]:
        mark = "OK  " if i["ok"] else ("MISS" if i["required"] else "--  ")
        print(f"  [{mark}] {i['name']:<26} {i['detail']}", file=stream)
        if not i["ok"] and i["fix"]:
            print(f"         -> {i['fix']}", file=stream)
    print("", file=stream)
    print("  All required pieces are in place." if rep["ok"] else
          "  Something required is missing: see the -> lines above.", file=stream)


def main(argv: Optional[List[str]] = None) -> int:  # pragma: no cover - thin CLI wrapper
    import argparse
    import json

    p = argparse.ArgumentParser(prog="phonos deps")
    p.add_argument("--ensure", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--data-dir", default=os.environ.get("PHONOS_BASE_DATA", ""))
    a = p.parse_args(argv)
    rep = report(Path(a.data_dir).expanduser().resolve() if a.data_dir else None, ensure=a.ensure)
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        print_report(rep)
    return 0 if rep["ok"] else 1
