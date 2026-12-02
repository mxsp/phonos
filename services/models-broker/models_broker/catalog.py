"""Models the relay can run on a cloud GPU.

Mirrors the deployable entries of ``phonos_app/helpers/model_catalog.py`` (kept in sync
by ``tests/test_models_broker.py``). Every image serves the NVIDIA-compatible API on
port 8000 at ``api_path`` and ``/v1/health/ready``.
"""
from __future__ import annotations

import os
from typing import Dict, Optional

CONTAINER_PORT = 8000
HEALTH_PATH = "/v1/health/ready"

# min_vram_gb from model_catalog; disk_gb = image + weights + scratch
MODELS: Dict[str, Dict] = {
    "esmfold": {"api_path": "/biology/meta/esmfold", "min_vram_gb": 8, "disk_gb": 60},
    "proteinmpnn": {"api_path": "/biology/ipd/proteinmpnn/predict", "min_vram_gb": 0, "disk_gb": 40},
    "boltz2": {"api_path": "/biology/mit/boltz2/predict", "min_vram_gb": 16, "disk_gb": 80},
    "diffdock": {"api_path": "/biology/mit/diffdock", "min_vram_gb": 12, "disk_gb": 80},
    "evo2": {"api_path": "/biology/arc/evo2-40b/generate", "min_vram_gb": 24, "disk_gb": 120},
}

_BY_PATH = {m["api_path"]: mid for mid, m in MODELS.items()}


def image_for(model_id: str) -> str:
    registry = os.environ.get("BROKER_IMAGE_REGISTRY", "ghcr.io/mxsp").rstrip("/")
    tag = os.environ.get("BROKER_IMAGE_TAG", "latest-cuda")
    return f"{registry}/phonos-model-{model_id}:{tag}"


def model_for_path(path: str) -> Optional[str]:
    """``/v1/biology/mit/boltz2/predict`` or ``/biology/mit/boltz2/predict`` → ``boltz2``."""
    p = "/" + path.strip("/")
    if p.startswith("/v1/"):
        p = p[3:]
    return _BY_PATH.get(p)
