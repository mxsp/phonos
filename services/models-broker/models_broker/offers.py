"""Pick the cheapest EU GPU that fits a model, from Nebius' live spot prices.

Spot prices come from the public, unauthenticated billing endpoint
``GET https://api.nebius.cloud/billing/v1alpha1/spot-price`` (they change at most every
15 minutes). Platforms without a live spot price (e.g. L40S, billed at a flat
preemptible rate) use the list price from ``FALLBACK_PRICES``.

Only ``eu-*`` regions are allowed. UK regions are not EU and are excluded on purpose.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

SPOT_PRICE_URL = "https://api.nebius.cloud/billing/v1alpha1/spot-price"

# Single-GPU presets per platform, from docs.nebius.com/compute/virtual-machines/types
# (checked 2026-12-02). Regions limited to EU.
PLATFORMS: List[Dict] = [
    {"platform": "gpu-l40s-a", "preset": "1gpu-16vcpu-64gb", "gpu": "L40S", "vram_gb": 48, "regions": ["eu-north1"]},
    {"platform": "gpu-l40s-d", "preset": "1gpu-16vcpu-96gb", "gpu": "L40S", "vram_gb": 48, "regions": ["eu-north1"]},
    {"platform": "gpu-rtx6000-a", "preset": "1gpu-24vcpu-218gb", "gpu": "RTX PRO 6000", "vram_gb": 96, "regions": ["eu-south1"]},
    {"platform": "gpu-h100-sxm", "preset": "1gpu-16vcpu-200gb", "gpu": "H100", "vram_gb": 80, "regions": ["eu-north1"]},
    {"platform": "gpu-h200-sxm", "preset": "1gpu-16vcpu-200gb", "gpu": "H200", "vram_gb": 141,
     "regions": ["eu-north1", "eu-north2", "eu-west1"]},
    {"platform": "gpu-b300-sxm", "preset": "1gpu-24vcpu-346gb", "gpu": "B300", "vram_gb": 288, "regions": ["eu-west2"]},
]

# USD per VM-hour for the 1-GPU preset when no live spot price exists. Rough list prices
# (L40S $0.65/GPU-h + vCPU/RAM); refresh from nebius.com/prices.
FALLBACK_PRICES: Dict[str, float] = {
    "gpu-l40s-a": 1.10, "gpu-l40s-d": 1.25, "gpu-rtx6000-a": 1.60,
    "gpu-h100-sxm": 2.00, "gpu-h200-sxm": 2.30, "gpu-b300-sxm": 3.20,
}

_cache: Dict[str, object] = {"at": 0.0, "prices": {}}


def allowed_regions() -> List[str]:
    raw = os.environ.get("BROKER_REGIONS", "eu-north1,eu-north2,eu-west1,eu-west2,eu-south1")
    return [r.strip() for r in raw.split(",") if r.strip().startswith("eu-")]


def fetch_spot_prices(timeout: float = 10.0) -> Dict[tuple, float]:
    """Return {(region, platform): price_per_hour}. Cached 10 min; {} on failure."""
    now = time.time()
    if now - float(_cache["at"]) < 600 and _cache["prices"]:
        return dict(_cache["prices"])  # type: ignore[arg-type]
    prices: Dict[tuple, float] = {}
    token = ""
    try:
        for _ in range(20):  # pagination guard
            url = SPOT_PRICE_URL + "?pageSize=500" + (f"&pageToken={token}" if token else "")
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "phonos-models-broker"}),
                                        timeout=timeout) as resp:
                data = json.load(resp)
            for item in data.get("items") or data.get("spotPrices") or []:
                plat = ((item.get("computeInstance") or {}).get("platform") or "").strip()
                region = (item.get("region") or "").strip()
                price = item.get("price") or {}
                try:
                    value = float(price.get("value"))
                except (TypeError, ValueError):
                    continue
                # One "GPU hour" SKU per (region, platform), e.g. gpu-h100-sxm eu-north1 0.85 usd
                # (verified 2026-12-02). vCPU/RAM are bundled for these 1-GPU presets.
                if plat and region and (price.get("currency") or "usd").lower() == "usd":
                    prices[(region, plat)] = value
            token = data.get("nextPageToken") or ""
            if not token:
                break
    except Exception as exc:  # noqa: BLE001 - fall back to list prices
        logger.warning("Spot price lookup failed, using list prices: %s", exc)
        return {}
    _cache.update(at=now, prices=prices)
    return prices


def rank_offers(min_vram_gb: int, spot_prices: Optional[Dict[tuple, float]] = None) -> List[Dict]:
    """All EU (region, platform) options with enough VRAM, cheapest first."""
    if spot_prices is None:
        spot_prices = fetch_spot_prices()
    regions = set(allowed_regions())
    offers = []
    for p in PLATFORMS:
        if p["vram_gb"] < (min_vram_gb or 0):
            continue
        for region in p["regions"]:
            if region not in regions:
                continue
            live = spot_prices.get((region, p["platform"]))
            price = live if live else FALLBACK_PRICES.get(p["platform"], 99.0)
            offers.append(dict(p, region=region, regions=None, price_per_hour=round(price, 4),
                               price_source="spot" if live else "list"))
    offers.sort(key=lambda o: (o["price_per_hour"], -o["vram_gb"]))
    return offers
