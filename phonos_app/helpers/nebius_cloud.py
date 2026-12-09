"""Nebius AI Cloud for the FyreFly Cloud GPU pool: live spot prices and a VM driver.

Spot prices come from Nebius' public, unauthenticated billing endpoint (they change at most every
15 minutes). Regions are whatever that feed lists, minus the excluded prefixes (``us-`` by default)
and minus regions without a configured project + subnet (a Nebius project lives in one region).

Configuration (environment of the relay, never in git; on kali2 in ``/etc/fyrefly/cloud.env``):
  NEBIUS_SA_ID          service account id       (serviceaccount-e0…)
  NEBIUS_SA_KEY_ID      its authorized key id    (publickey-e0…)
  NEBIUS_SA_KEY_FILE    path to the private key PEM (0600; the public half is uploaded to Nebius)
  NEBIUS_PROJECTS       region=project-id pairs, e.g. "eu-north1=project-e00…,eu-south1=project-e05…"
  NEBIUS_SUBNETS        region=subnet-id pairs (same regions)
  NEBIUS_IMAGE_FAMILY   boot image family (default: Ubuntu 24.04 with the NVIDIA 580 driver)
  NEBIUS_SECURITY_GROUPS  optional region=vpcsecuritygroup-id pairs for pool VMs. Without one a VM gets the
                        region's default group, which allows ALL inbound traffic (the image listens on 22 and
                        rpcbind 111): give the pool a group that allows only TCP 22 from the relay.

Verified against a real VM on 2026-12-09 (uk-south2, RTX PRO 6000, image ubuntu24.04-kernel-7.0-nvidia580):
created in 45 s, RUNNING with a public IP at once, SSH after ~70 s, cloud-init user OK; the image already has
the driver (580, CUDA compute 12.0), Docker 29 with the nvidia runtime and the NVIDIA Container Toolkit; only
python3-venv and the docker group for the SSH user are missing. Deleting takes ~40 s and removes the boot disk.

The SDK (``pip install nebius``) is imported only when a VM call is made, so Phonos runs without it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import urllib.request
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

SPOT_PRICE_URL = "https://api.nebius.cloud/billing/v1alpha1/spot-price"
LABEL_KEY, LABEL_VALUE = "app", "phonos-cloud-pool"
OWNER_KEY = "pool-owner"  # this Phonos server's id: pools sharing one Nebius account never sweep each other's VMs
DEFAULT_IMAGE_FAMILY = "ubuntu24.04-kernel-7.0-nvidia580-x86_64"

# Single-GPU presets per platform (docs.nebius.com/compute/virtual-machines/types). Regions come from the
# live price feed; FALLBACK_REGIONS / FALLBACK_PRICES are used only when the feed is unreachable.
# "cc" = CUDA compute capability: 10+ is Blackwell, which needs CUDA 12.8 builds (see model_deploy.torch_cuda_for).
PLATFORMS: Dict[str, Dict[str, Any]] = {
    "gpu-l40s-a": {"preset": "1gpu-16vcpu-64gb", "gpu": "L40S", "vram_gb": 48, "cc": 8.9},
    "gpu-l40s-d": {"preset": "1gpu-16vcpu-96gb", "gpu": "L40S", "vram_gb": 48, "cc": 8.9},
    "gpu-rtx6000-a": {"preset": "1gpu-24vcpu-218gb", "gpu": "RTX PRO 6000", "vram_gb": 96, "cc": 12.0},
    "gpu-h100-sxm": {"preset": "1gpu-16vcpu-200gb", "gpu": "H100", "vram_gb": 80, "cc": 9.0},
    "gpu-h200-sxm": {"preset": "1gpu-16vcpu-200gb", "gpu": "H200", "vram_gb": 141, "cc": 9.0},
    "gpu-b200-sxm": {"preset": "1gpu-20vcpu-224gb", "gpu": "B200", "vram_gb": 180, "cc": 10.0},
    "gpu-b300-sxm": {"preset": "1gpu-24vcpu-346gb", "gpu": "B300", "vram_gb": 288, "cc": 10.3},
}
FALLBACK_REGIONS: Dict[str, List[str]] = {
    "gpu-l40s-a": ["eu-north1"], "gpu-l40s-d": ["eu-north1"], "gpu-rtx6000-a": ["eu-south1"],
    "gpu-h100-sxm": ["eu-north1"], "gpu-h200-sxm": ["eu-north1", "eu-north2", "eu-west1"],
    "gpu-b200-sxm": [], "gpu-b300-sxm": ["eu-west2"],
}
FALLBACK_PRICES: Dict[str, float] = {
    "gpu-l40s-a": 1.10, "gpu-l40s-d": 1.25, "gpu-rtx6000-a": 1.60, "gpu-h100-sxm": 2.00,
    "gpu-h200-sxm": 2.30, "gpu-b200-sxm": 3.00, "gpu-b300-sxm": 3.20,
}
_CAPACITY_HINTS = ("resource_exhausted", "quota", "capacity", "not enough", "no available", "unavailable")
_cache: Dict[str, Any] = {"at": 0.0, "prices": {}}


class CapacityError(RuntimeError):
    """No capacity / quota for this offer: the pool tries the next-cheapest one."""


# --------------------------------------------------------------------------- configuration
def _pairs(raw: str) -> Dict[str, str]:
    out = {}
    for part in (raw or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if re.match(r"^[a-z]{2,}-[a-z]+\d+$", k.strip()) and v.strip():
                out[k.strip()] = v.strip()
    return out


def config() -> Dict[str, Any]:
    return {"sa_id": os.environ.get("NEBIUS_SA_ID", "").strip(),
            "key_id": os.environ.get("NEBIUS_SA_KEY_ID", "").strip(),
            "key_file": os.environ.get("NEBIUS_SA_KEY_FILE", "").strip(),
            "projects": _pairs(os.environ.get("NEBIUS_PROJECTS", "")),
            "subnets": _pairs(os.environ.get("NEBIUS_SUBNETS", "")),
            "image_family": os.environ.get("NEBIUS_IMAGE_FAMILY", DEFAULT_IMAGE_FAMILY).strip() or DEFAULT_IMAGE_FAMILY,
            "security_groups": {r: g for r, g in _pairs(os.environ.get("NEBIUS_SECURITY_GROUPS", "")).items()
                                if g.startswith("vpcsecuritygroup-")}}


def configured_regions() -> List[str]:
    c = config()
    return sorted(r for r in c["projects"] if r in c["subnets"])


def config_problem() -> str:
    """'' when VMs can be created, else what is missing (no secrets)."""
    c = config()
    missing = [n for n, v in (("NEBIUS_SA_ID", c["sa_id"]), ("NEBIUS_SA_KEY_ID", c["key_id"]),
                              ("NEBIUS_SA_KEY_FILE", c["key_file"])) if not v]
    if missing:
        return "Nebius credentials missing: " + ", ".join(missing) + "."
    if not os.path.isfile(c["key_file"]):
        return "The Nebius private key file does not exist on this server."
    if not configured_regions():
        return "No Nebius region configured (NEBIUS_PROJECTS and NEBIUS_SUBNETS)."
    return ""


# --------------------------------------------------------------------------- offers
def fetch_spot_prices(timeout: float = 10.0) -> Dict[tuple, float]:
    """{(region, platform): USD per hour for the 1-GPU preset}. Cached 10 minutes; {} on failure."""
    now = time.time()
    if now - float(_cache["at"]) < 600 and _cache["prices"]:
        return dict(_cache["prices"])
    prices: Dict[tuple, float] = {}
    token = ""
    try:
        for _ in range(20):  # pagination guard
            url = SPOT_PRICE_URL + "?pageSize=500" + (f"&pageToken={token}" if token else "")
            req = urllib.request.Request(url, headers={"User-Agent": "phonos-cloud-pool"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.load(resp)
            for item in data.get("items") or data.get("spotPrices") or []:
                plat = ((item.get("computeInstance") or {}).get("platform") or "").strip()
                region = (item.get("region") or "").strip()
                price = item.get("price") or {}
                try:
                    value = float(price.get("value"))
                except (TypeError, ValueError):
                    continue
                if plat and region and (price.get("currency") or "usd").lower() == "usd":
                    prices[(region, plat)] = value
            token = data.get("nextPageToken") or ""
            if not token:
                break
    except Exception as exc:  # noqa: BLE001 - fall back to list prices
        logger.warning("Nebius spot price lookup failed, using list prices: %s", exc)
        return {}
    _cache.update(at=now, prices=prices)
    return prices


def region_allowed(region: str, excluded_prefixes: List[str]) -> bool:
    return bool(region) and not any(region.startswith(p) for p in excluded_prefixes if p)


def rank_offers(min_vram_gb: float, *, max_price: float, excluded_prefixes: List[str],
                regions: Optional[List[str]] = None, spot_prices: Optional[Dict[tuple, float]] = None,
                blackwell_ok: bool = True, min_cc: float = 0.0) -> List[Dict[str, Any]]:
    """Every (region, platform) with enough VRAM, at most ``max_price`` per hour, in an allowed and configured
    region; cheapest first (more VRAM wins a tie). ``blackwell_ok=False`` skips compute capability 10+."""
    if spot_prices is None:
        spot_prices = fetch_spot_prices()
    usable = set(configured_regions() if regions is None else regions)
    pairs = set(spot_prices)
    # Platforms the feed does not price at all (L40S is billed at a flat preemptible rate) use the list price
    # in their known regions; with no feed at all, every platform does.
    in_feed = {plat for _, plat in pairs}
    pairs |= {(r, p) for p, rs in FALLBACK_REGIONS.items() if p not in in_feed for r in rs}
    offers = []
    for region, plat in sorted(pairs):
        spec = PLATFORMS.get(plat)
        if not spec or spec["vram_gb"] < (min_vram_gb or 0):
            continue
        if not blackwell_ok and spec["cc"] >= 10:
            continue
        if spec["cc"] < (min_cc or 0):  # e.g. 9.0 = Hopper or newer only (no L40S)
            continue
        if region not in usable or not region_allowed(region, excluded_prefixes):
            continue
        live = spot_prices.get((region, plat))
        price = live if live else FALLBACK_PRICES.get(plat, 99.0)
        if price > max_price:
            continue
        offers.append({"region": region, "platform": plat, "preset": spec["preset"], "gpu": spec["gpu"],
                       "vram_gb": spec["vram_gb"], "cc": spec["cc"], "price_per_hour": round(price, 4),
                       "price_source": "spot" if live else "list"})
    offers.sort(key=lambda o: (o["price_per_hour"], -o["vram_gb"]))
    return offers


# --------------------------------------------------------------------------- driver
STARTING, RUNNING, STOPPED, ERROR, GONE = "starting", "running", "stopped", "error", "gone"


class NebiusDriver:
    """create / state / public IP / delete / list for the pool's spot VMs (Nebius Python SDK)."""

    name = "nebius"

    def __init__(self, cfg: Optional[Dict[str, Any]] = None, owner: str = ""):
        self.cfg = cfg or config()
        self._vm_project: Dict[str, str] = {}
        self.last_raw: Dict[str, str] = {}  # Nebius' own state word per VM, for the pool's log
        if not owner:
            try:
                from .remote_workers import server_id

                owner = server_id()
            except Exception:  # noqa: BLE001
                owner = "unknown"
        self.owner = re.sub(r"[^a-z0-9-]", "", owner.lower())[:40] or "unknown"

    def _sdk(self, project_id: str):
        from nebius.sdk import SDK

        return SDK(user_agent_prefix="phonos-cloud-pool/1.0", parent_id=project_id,
                   service_account_private_key_file_name=self.cfg["key_file"],
                   service_account_public_key_id=self.cfg["key_id"], service_account_id=self.cfg["sa_id"])

    def _run(self, coro_fn, project_id: str):
        async def _wrapped():
            sdk = self._sdk(project_id)
            async with sdk:
                return await coro_fn(sdk)

        return asyncio.run(_wrapped())

    def launch(self, offer: Dict[str, Any], name: str, disk_gb: int, user_data: str) -> str:
        region = offer["region"]
        project, subnet = self.cfg["projects"].get(region), self.cfg["subnets"].get(region)
        if not (project and subnet):
            raise CapacityError(f"No Nebius project/subnet configured for {region}.")

        sg = self.cfg.get("security_groups", {}).get(region)

        async def _create(sdk):
            from nebius.api.nebius.common.v1 import ResourceMetadata
            from nebius.api.nebius.compute.v1 import (
                AttachedDiskSpec, CreateInstanceRequest, DiskSpec, FollowsSpotPriceSpec, InstanceRecoveryPolicy,
                InstanceServiceClient, InstanceSpec, IPAddress, ManagedDisk, NetworkInterfaceSpec, PreemptibleSpec,
                PublicIPAddress, ReservationPolicy, ReservationPolicy__Policy, ResourcesSpec, SecurityGroup,
                SourceImageFamily,
            )

            nic = {"name": "eth0", "subnet_id": subnet, "ip_address": IPAddress(), "public_ip_address": PublicIPAddress()}
            if sg:
                nic["security_groups"] = [SecurityGroup(id=sg)]

            op = await InstanceServiceClient(sdk).create(CreateInstanceRequest(
                metadata=ResourceMetadata(parent_id=project, name=name,
                                          labels={LABEL_KEY: LABEL_VALUE, OWNER_KEY: self.owner}),
                spec=InstanceSpec(
                    resources=ResourcesSpec(platform=offer["platform"], preset=offer["preset"]),
                    boot_disk=AttachedDiskSpec(
                        attach_mode=AttachedDiskSpec.AttachMode.READ_WRITE,
                        managed_disk=ManagedDisk(name=name + "-boot", spec=DiskSpec(
                            type=DiskSpec.DiskType.NETWORK_SSD,
                            source_image_family=SourceImageFamily(image_family=self.cfg["image_family"]),
                            size_gibibytes=int(disk_gb),
                        )),
                    ),
                    network_interfaces=[NetworkInterfaceSpec(**nic)],
                    recovery_policy=InstanceRecoveryPolicy.FAIL,
                    preemptible=PreemptibleSpec(on_preemption=PreemptibleSpec.PreemptionPolicy.STOP),
                    follows_spot_price=FollowsSpotPriceSpec(),  # pay the live spot price the offers were ranked by
                    reservation_policy=ReservationPolicy(policy=ReservationPolicy__Policy.FORBID),
                    cloud_init_user_data=user_data,
                ),
            ))
            await op.wait()
            return op.resource_id

        try:
            vm_id = self._run(_create, project)
        except Exception as exc:  # noqa: BLE001
            if any(h in str(exc).lower() for h in _CAPACITY_HINTS):
                raise CapacityError(str(exc)) from exc
            raise
        self._vm_project[vm_id] = project
        return vm_id

    def _projects_for(self, vm_id: str) -> List[str]:
        p = self._vm_project.get(vm_id)
        return [p] if p else sorted(set(self.cfg["projects"].values()))

    def _get(self, vm_id: str):
        async def _g(sdk):
            from nebius.api.nebius.compute.v1 import GetInstanceRequest, InstanceServiceClient

            return await InstanceServiceClient(sdk).get(GetInstanceRequest(id=vm_id))

        for project in self._projects_for(vm_id):
            try:
                inst = self._run(_g, project)
                self._vm_project[vm_id] = project
                return inst
            except Exception as exc:  # noqa: BLE001
                if "not_found" in str(exc).lower() or "not found" in str(exc).lower():
                    continue
                raise
        return None

    def state(self, vm_id: str) -> str:
        try:
            inst = self._get(vm_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Nebius state(%s) failed: %s", vm_id, exc)
            return STARTING  # unknown: keep waiting, the pool's timeouts still apply
        if inst is None:
            return GONE
        st = getattr(getattr(inst, "status", None), "state", None)
        raw = str(getattr(st, "name", st) or "").lower()
        self.last_raw[vm_id] = raw
        if "running" in raw:
            return RUNNING
        if "stopp" in raw:  # STOPPED / STOPPING on a spot VM = preempted
            return STOPPED
        if "error" in raw or "delet" in raw:
            return ERROR
        return STARTING

    def public_ip(self, vm_id: str) -> str:
        try:
            inst = self._get(vm_id)
        except Exception:  # noqa: BLE001
            return ""
        for nic in getattr(getattr(inst, "status", None), "network_interfaces", None) or []:
            addr = getattr(getattr(nic, "public_ip_address", None), "address", "") or ""
            if addr:
                return addr.split("/")[0]
        return ""

    def delete(self, vm_id: str) -> None:
        async def _d(sdk):
            from nebius.api.nebius.compute.v1 import DeleteInstanceRequest, InstanceServiceClient

            op = await InstanceServiceClient(sdk).delete(DeleteInstanceRequest(id=vm_id))
            await op.wait()

        for project in self._projects_for(vm_id):
            try:
                self._run(_d, project)
                self._vm_project.pop(vm_id, None)
                return
            except Exception as exc:  # noqa: BLE001
                if "not_found" in str(exc).lower() or "not found" in str(exc).lower():
                    continue
                raise

    def list_vms(self) -> List[str]:
        ids: List[str] = []
        for project in sorted(set(self.cfg["projects"].values())):
            async def _list(sdk, project=project):
                from nebius.api.nebius.compute.v1 import InstanceServiceClient, ListInstancesRequest

                resp = await InstanceServiceClient(sdk).list(ListInstancesRequest(parent_id=project, page_size=200))
                return [i.metadata.id for i in resp.items if (i.metadata.labels or {}).get(LABEL_KEY) == LABEL_VALUE
                        and (i.metadata.labels or {}).get(OWNER_KEY) == self.owner]

            try:
                for vm_id in self._run(_list, project):
                    self._vm_project[vm_id] = project
                    ids.append(vm_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Nebius list in %s failed: %s", project, exc)
        return ids
