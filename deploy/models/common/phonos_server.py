"""Shared HTTP wrapper for Phonos self-hosted model containers.

Each model supplies ``load()`` and ``infer(body) -> dict``. The wrapper serves the
NVIDIA-cloud-compatible API Phonos already speaks, at the same path:

* ``GET /v1/health/ready`` -> 200 once weights are loaded, 503 while loading
* ``POST <path>``          -> ``infer(request_json)``; ValueError becomes HTTP 422
"""
import faulthandler
import json
import logging
import os
import subprocess
import sys
import threading
import traceback

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("phonos-model")

DEVICE = os.environ.get("PHONOS_DEVICE", "cpu")

# ---------------------------------------------------------------------------
# Hardware safety (CPU instruction sets, GPU presence and compute capability)
# ---------------------------------------------------------------------------
# A native library that runs an instruction the CPU does not have kills the whole process (SIGILL, container
# exit 132) in the middle of a request. CellGemma on a Xeon E5-2660 v2 (AVX only) died that way inside Intel MKL's
# AVX-512 ``sCos`` kernel. So the server (1) prints a Python traceback for native crashes, (2) caps MKL to what the
# CPU has, and (3) proves the math libraries work in a throw-away child process BEFORE loading gigabytes of
# weights. A failing check becomes a readable error on /v1/health/ready instead of a crashed container.
faulthandler.enable()

HARDWARE = {"device": DEVICE, "cpu": {}, "gpu": []}


def cpu_flags():
    """CPU feature flags of this machine (``flags`` on x86, ``Features`` on ARM); empty when unreadable."""
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as fh:
            for line in fh:
                key = line.split(":", 1)[0].strip().lower()
                if key in ("flags", "features") and ":" in line:
                    return set(line.split(":", 1)[1].split())
    except OSError:
        pass
    return set()


def cpu_isa(flags=None):
    """Highest x86 vector tier the CPU offers: avx512, avx2, avx, sse4_2, baseline; ``unknown`` when not x86."""
    flags = cpu_flags() if flags is None else flags
    if not ({"sse2", "lm"} & flags):
        return "unknown"
    if {"avx512f", "avx512bw", "avx512dq", "avx512vl", "avx512cd"} <= flags:
        return "avx512"
    if {"avx2", "fma"} <= flags:
        return "avx2"
    if "avx" in flags:
        return "avx"
    if "sse4_2" in flags:
        return "sse4_2"
    return "baseline"


def apply_cpu_safety(flags=None, environ=None):
    """Cap Intel MKL to the CPU's instruction set (before torch/numpy load it). Returns what was decided.

    MKL 2024+ dropped AVX-only CPUs and its automatic pick can land on a kernel the CPU lacks, so CPUs below
    AVX2 are pinned to SSE4.2. CPUs with AVX2 or AVX-512 keep MKL's own choice (full speed)."""
    environ = os.environ if environ is None else environ
    isa = cpu_isa(flags)
    cap = environ.get("MKL_ENABLE_INSTRUCTIONS", "")
    if not cap and isa in ("avx", "sse4_2"):
        cap = environ["MKL_ENABLE_INSTRUCTIONS"] = "SSE4_2"
    return {"isa": isa, "mkl_cap": cap, "avx2": isa in ("avx2", "avx512")}


HARDWARE["cpu"] = apply_cpu_safety()
HARDWARE["cpu"]["canary"] = "pending"

# Exercises the ops transformers/torch models use at inference (rotary cos/sin, softmax, norms, activations,
# bf16 and fp32 matmul, attention, sampling, FFT) at sizes below and above the vectorised-kernel thresholds.
CPU_CANARY = r"""
import sys
try:
    import torch
except ImportError:
    print("CANARY_SKIP no torch"); sys.exit(0)
torch.set_num_threads(2)
import torch.nn.functional as F
g = torch.Generator().manual_seed(1)
for dt in (torch.float32, torch.bfloat16):
    for n in (7, 4099, 300000):
        x = torch.randn(n, generator=g).to(dt)
        for fn in (torch.cos, torch.sin, torch.exp, torch.log1p, torch.tanh, torch.erf, torch.rsqrt, torch.sigmoid):
            fn(x.float()).sum().item(); fn(x).sum().item()
    a, b = torch.randn(96, 256, generator=g).to(dt), torch.randn(256, 96, generator=g).to(dt)
    (a @ b).float().sum().item()
    F.linear(a, torch.randn(64, 256, generator=g).to(dt)).float().sum().item()
    F.softmax(a.float(), -1).sum().item(); F.log_softmax(a, -1).float().sum().item()
    F.layer_norm(a, (256,)).float().sum().item(); F.gelu(a).float().sum().item(); F.silu(a).float().sum().item()
    q = torch.randn(1, 4, 16, 64, generator=g).to(dt)
    F.scaled_dot_product_attention(q, q, q, is_causal=True).float().sum().item()
    freqs = torch.outer(torch.arange(128.0), 1.0 / (10000 ** (torch.arange(0, 64, 2).float() / 64)))
    torch.cat([freqs, freqs], -1).cos().to(dt).float().sum().item()
    torch.topk(a.float(), 5).values.sum().item()
    torch.multinomial(F.softmax(a.float(), -1), 2, generator=g).sum().item()
    torch.cumsum(a.float(), -1).sum().item()
torch.fft.rfft(torch.randn(1024, generator=g)).abs().sum().item()
print("CANARY_OK")
"""

# Settings tried in turn when the canary dies; each is added to the previous ones.
_CANARY_LADDER = (
    ("MKL cap SSE4.2", {"MKL_ENABLE_INSTRUCTIONS": "SSE4_2"}),
    ("oneDNN and ATen baseline", {"ONEDNN_MAX_CPU_ISA": "SSE41", "ATEN_CPU_CAPABILITY": "default",
                                  "MKL_ENABLE_INSTRUCTIONS": "SSE4_2"}),
)


def _signal_name(code):
    if code is not None and code < 0:
        try:
            import signal

            return signal.Signals(-code).name
        except (ValueError, ImportError):
            return f"signal {-code}"
    return ""


def run_cpu_canary(extra_env=None, timeout=240):
    """Run :data:`CPU_CANARY` in a child process. ``(ok, detail)``; a native crash only kills the child."""
    env = dict(os.environ)
    env.update(extra_env or {})
    try:
        proc = subprocess.run([sys.executable, "-X", "faulthandler", "-c", CPU_CANARY], capture_output=True,
                              text=True, timeout=timeout, env=env, check=False)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout} s"
    out = (proc.stdout or "").strip()
    if proc.returncode == 0 and ("CANARY_OK" in out or "CANARY_SKIP" in out):
        return True, out.splitlines()[-1]
    sig = _signal_name(proc.returncode)
    tail = " ".join((proc.stderr or "").strip().splitlines()[-3:])[:300]
    return False, (f"{sig or 'exit ' + str(proc.returncode)}" + (f": {tail}" if tail else ""))


def cpu_preflight():
    """Prove the CPU math libraries work, relaxing them stepwise when they crash; raise when nothing works."""
    cpu = HARDWARE["cpu"]
    ok, detail = run_cpu_canary()
    if ok:
        cpu["canary"] = "skipped (no torch)" if "SKIP" in detail else "ok"
        return
    log.warning("CPU self-test failed (%s) on a %s CPU; relaxing the math libraries.", detail, cpu.get("isa"))
    first = detail
    for label, env in _CANARY_LADDER:
        ok, detail = run_cpu_canary(env)
        if ok:
            os.environ.update(env)
            cpu.update({"canary": "ok (compatibility mode)", "mode": label, "first_failure": first,
                        "mkl_cap": os.environ.get("MKL_ENABLE_INSTRUCTIONS", "")})
            log.warning("CPU self-test passes with %s; the model runs in compatibility mode (slower).", label)
            return
    cpu["canary"] = "failed"
    raise RuntimeError(
        f"This CPU ({cpu.get('isa')}) crashes the math libraries of this container ({first}). It would stop the "
        "container in the middle of a request. Deploy the model on a machine with AVX2 or on an NVIDIA GPU.")


def _cc_tuple(text):
    parts = str(text or "").strip().split(".")
    try:
        return int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        return None


def gpu_info():
    """``[{"name", "compute_capability", "vram_gb"}]`` from nvidia-smi (torch as a fallback); empty without a GPU."""
    gpus = []
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,compute_cap,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=20, check=False)
        for line in (out.stdout or "").splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                gpus.append({"name": parts[0], "compute_capability": parts[1],
                             "vram_gb": round(float(parts[2]) / 1024, 1)})
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    if not gpus:
        try:
            import torch

            for i in range(torch.cuda.device_count() if torch.cuda.is_available() else 0):
                major, minor = torch.cuda.get_device_capability(i)
                gpus.append({"name": torch.cuda.get_device_name(i), "compute_capability": f"{major}.{minor}",
                             "vram_gb": round(torch.cuda.get_device_properties(i).total_memory / GIB, 1)})
        except Exception:  # noqa: BLE001 - no torch or no CUDA
            pass
    return gpus


def gpu_preflight():
    """For a container started with the GPU: a GPU must be visible and meet ``PHONOS_MIN_COMPUTE_CAPABILITY``."""
    gpus = gpu_info()
    HARDWARE["gpu"] = gpus
    if not gpus:
        raise RuntimeError("The container was started for the GPU, but no NVIDIA GPU is visible inside it. Check "
                           "the NVIDIA driver and Container Toolkit on the host (nvidia-smi, docker --gpus all), "
                           "or deploy the model on CPU if it supports that.")
    need = _cc_tuple(os.environ.get("PHONOS_MIN_COMPUTE_CAPABILITY"))
    if need:
        best = max((_cc_tuple(g["compute_capability"]) or (0, 0) for g in gpus), default=(0, 0))
        if best < need:
            raise RuntimeError(
                f"This model needs an NVIDIA GPU with compute capability {need[0]}.{need[1]} or higher; the best GPU "
                f"here is {gpus[0]['name']} ({best[0]}.{best[1]}). Use a newer GPU (Ampere or later for 8.0).")


def hardware_preflight():
    """Run before the model loads: GPU checks for CUDA containers, the CPU self-test for CPU containers."""
    if DEVICE == "cuda":
        gpu_preflight()
    else:
        cpu_preflight()


_PROGRESS = {"phase": "", "downloaded_bytes": 0, "total_bytes": 0, "percent": None, "detail": ""}


def set_progress(*, phase="", downloaded_bytes=0, total_bytes=0, percent=None, detail="", downloading=None, **_extra):
    """Update startup / weight-download progress surfaced by ``GET /v1/health/ready``."""
    pct = percent
    if pct is None and total_bytes and total_bytes > 0:
        pct = min(100.0, round(downloaded_bytes * 100.0 / total_bytes, 1))
    update = {
        "phase": str(phase or ""),
        "downloaded_bytes": int(downloaded_bytes or 0),
        "total_bytes": int(total_bytes or 0),
        "percent": pct,
        "detail": str(detail or ""),
    }
    if downloading is not None:
        update["downloading"] = bool(downloading)
    _PROGRESS.update(update)


GIB = 1024 ** 3


def memory_limit_bytes():
    """The memory this container may use: its cgroup limit, else the machine's RAM (None if unknown)."""
    limits = []
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path, encoding="utf-8") as fh:
                raw = fh.read().strip()
        except OSError:
            continue
        if raw.isdigit() and int(raw) < (1 << 60):
            limits.append(int(raw))
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    limits.append(int(line.split()[1]) * 1024)
                    break
    except (OSError, ValueError, IndexError):
        pass
    return min(limits) if limits else None


def require_memory(need_bytes, what):
    """Refuse to load ``what`` when it would not fit: a clear error instead of an out-of-memory crash."""
    limit = memory_limit_bytes()
    if limit is not None and limit < need_bytes:
        raise MemoryError(
            f"{what} needs about {need_bytes / GIB:.0f} GB of RAM, but this container may use only "
            f"{limit / GIB:.1f} GB. Use a GPU, a larger machine or a higher memory limit.")


def require_disk(path, need_bytes, what):
    """Refuse to download ``what`` when the cache disk is too full (a full Docker disk can hang the host)."""
    import shutil

    try:
        free = shutil.disk_usage(path).free
    except OSError:
        return
    if free < need_bytes:
        raise OSError(f"{what} needs about {need_bytes / GIB:.0f} GB of free disk in {path}, but only "
                      f"{free / GIB:.1f} GB are free. Free space (docker system prune) or move the cache.")


def create_app(name, path, load, infer):
    app = FastAPI(title=f"Phonos {name}")
    state = {"ready": False, "error": None}
    one_at_a_time = threading.Lock()

    def _load():
        try:
            hardware_preflight()
            load()
            state["ready"] = True
            log.info("%s ready on %s", name, DEVICE)
        except Exception as exc:  # noqa: BLE001
            state["error"] = f"{type(exc).__name__}: {exc}"
            log.error("Model load failed:\n%s", traceback.format_exc())

    @app.on_event("startup")
    def _startup():
        threading.Thread(target=_load, daemon=True).start()

    @app.get("/v1/health/ready")
    def ready():
        if state["ready"]:
            return {"status": "ready", "model": name, "device": DEVICE, "hardware": HARDWARE}
        payload = {"status": "loading", "model": name, "error": state["error"], "hardware": HARDWARE}
        if _PROGRESS.get("phase") or _PROGRESS.get("total_bytes") or _PROGRESS.get("downloaded_bytes"):
            payload["progress"] = dict(_PROGRESS)
        return JSONResponse(payload, status_code=503)

    @app.get("/v1/health/live")
    def live():
        return {"status": "live", "model": name}

    # A plain ``def`` runs in a worker thread, so health checks stay responsive during inference.
    @app.post(path)
    def predict(body: dict = Body(...)):
        if not state["ready"]:
            raise HTTPException(503, state["error"] or "Model is still loading.")
        try:
            with one_at_a_time:
                return infer(body)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        except Exception as exc:  # noqa: BLE001
            log.error("Inference failed:\n%s", traceback.format_exc())
            raise HTTPException(500, f"{type(exc).__name__}: {exc}")

    return app
