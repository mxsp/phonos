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
import urllib.parse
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
# On-demand (non-preemptible) GPUs, for platforms listed in FFC_ON_DEMAND_PLATFORMS (comma-separated, e.g.
# "gpu-rtx6000-a"). Spot VMs were preempted within minutes on 2026-12-18 and a tester's jobs never ran; on-demand
# VMs are never taken back. Prices are conservative estimates for budgeting (Nebius bills the real rate).
ON_DEMAND_PRICES: Dict[str, float] = {
    "gpu-l40s-a": 1.80, "gpu-l40s-d": 2.00, "gpu-rtx6000-a": 3.00, "gpu-h100-sxm": 3.00,
    "gpu-h200-sxm": 3.60, "gpu-b200-sxm": 5.50, "gpu-b300-sxm": 6.50,
}


def on_demand_platforms() -> set:
    raw = os.environ.get("FFC_ON_DEMAND_PLATFORMS", "")
    return {p.strip() for p in raw.split(",") if p.strip() in PLATFORMS}


# Nebius block storage list rates (USD per GiB / month, 730 h/month) for parked-disk cost accounting.
DISK_PRICE_PER_GIB_MONTH: Dict[str, float] = {
    "NETWORK_SSD_NON_REPLICATED": 0.053,
    "NETWORK_SSD": 0.071,
    "NETWORK_SSD_IO_M3": 0.118,
    "NETWORK_HDD": 0.028,
}
DEFAULT_DISK_TYPE = "NETWORK_SSD_NON_REPLICATED"
# Nebius requires non-replicated and IO-M3 disks to be sized in exact multiples of 93 GiB (99,857,989,632 B).
DISK_SIZE_STEP_GIB: Dict[str, int] = {
    "NETWORK_SSD_NON_REPLICATED": 93,
    "NETWORK_SSD_IO_M3": 93,
}
_CAPACITY_HINTS = (
    "resource_exhausted", "quota", "capacity", "not enough", "no available",
    "unavailable", "exhausted", "code=8", "code=14",
)
_cache: Dict[str, Any] = {"at": 0.0, "prices": {}}


def align_disk_gb(disk_gb: int, disk_type: str = DEFAULT_DISK_TYPE) -> int:
    """Round disk size up to Nebius's required block granularity (93 GiB for non-replicated / IO-M3 SSDs)."""
    step = DISK_SIZE_STEP_GIB.get(str(disk_type or "").upper(), 1)
    size = max(1, int(disk_gb or 0))
    return size if step <= 1 else ((size + step - 1) // step) * step


def disk_hourly_cost(disk_gb: int, disk_type: str = DEFAULT_DISK_TYPE) -> float:
    """Estimated hourly USD cost of a Nebius boot disk (billed whether running or stopped)."""
    rate = DISK_PRICE_PER_GIB_MONTH.get(str(disk_type or "").upper(), 0.071)
    return max(0, int(disk_gb or 0)) * rate / 730.0


class CapacityError(RuntimeError):
    """No capacity / quota for this offer: the pool tries the next-cheapest one."""


class InstanceNotFound(RuntimeError):
    """The referenced VM instance no longer exists in any configured Nebius project."""


def _is_not_found(exc: Exception) -> bool:
    low = str(exc).lower()
    return "not_found" in low or "not found" in low or "code=5" in low


# --------------------------------------------------------------------------- configuration
def _pairs(raw: str) -> Dict[str, str]:
    out = {}
    for part in (raw or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if re.match(r"^[a-z]{2,}-[a-z]+\d+$", k.strip()) and v.strip():
                out[k.strip()] = v.strip()
    return out


def _fs_pairs(raw: str) -> Dict[str, Dict[str, str]]:
    """Parse ``region=computefilesystem-id[:mount_tag]`` pairs for read-only Nebius Shared Filesystems."""
    out: Dict[str, Dict[str, str]] = {}
    for region, val in _pairs(raw).items():
        fs_id, _, tag = val.partition(":")
        fs_id = fs_id.strip()
        tag = (tag.strip() or "phonos-cache")[:32]
        if fs_id:
            out[region] = {"filesystem_id": fs_id, "mount_tag": tag}
    return out


def config() -> Dict[str, Any]:
    dtype = os.environ.get("NEBIUS_DISK_TYPE", DEFAULT_DISK_TYPE).strip().upper() or DEFAULT_DISK_TYPE
    if dtype not in DISK_PRICE_PER_GIB_MONTH:
        dtype = DEFAULT_DISK_TYPE
    return {"sa_id": os.environ.get("NEBIUS_SA_ID", "").strip(),
            "key_id": os.environ.get("NEBIUS_SA_KEY_ID", "").strip(),
            "key_file": os.environ.get("NEBIUS_SA_KEY_FILE", "").strip(),
            "projects": _pairs(os.environ.get("NEBIUS_PROJECTS", "")),
            "subnets": _pairs(os.environ.get("NEBIUS_SUBNETS", "")),
            "image_family": os.environ.get("NEBIUS_IMAGE_FAMILY", DEFAULT_IMAGE_FAMILY).strip() or DEFAULT_IMAGE_FAMILY,
            "golden_image_ids": _pairs(os.environ.get("NEBIUS_GOLDEN_IMAGES", "")),
            "disk_type": dtype,
            "shared_filesystems": _fs_pairs(os.environ.get("NEBIUS_SHARED_FS", "")),
            "vm_service_account_id": os.environ.get("NEBIUS_VM_SA_ID", "").strip(),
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
            url = SPOT_PRICE_URL + "?pageSize=500" + (
                f"&pageToken={urllib.parse.quote(token, safe='')}" if token else ""
            )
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
    except Exception as exc:  # noqa: BLE001 - fall back to stale cache or list prices
        if _cache.get("prices"):
            logger.warning("Nebius spot price lookup failed (%s); keeping %d cached prices", exc, len(_cache["prices"]))
            return dict(_cache["prices"])
        logger.warning("Nebius spot price lookup failed, using list prices: %s", exc)
        return {}
    _cache.update(at=now, prices=prices)
    return prices


def region_allowed(region: str, excluded_prefixes: List[str]) -> bool:
    return bool(region) and not any(region.startswith(p) for p in excluded_prefixes if p)


def current_price(region: str, platform: str, spot_prices: Optional[Dict[tuple, float]] = None) -> float:
    """Live spot price (or fallback list price) for one (region, platform) pair."""
    if spot_prices is None:
        spot_prices = fetch_spot_prices()
    live = spot_prices.get((region, platform))
    return float(live) if live else float(FALLBACK_PRICES.get(platform, 99.0))


def rank_offers(min_vram_gb: float, *, max_price: float, excluded_prefixes: List[str],
                regions: Optional[List[str]] = None, spot_prices: Optional[Dict[tuple, float]] = None,
                blackwell_ok: bool = True, min_cc: float = 0.0,
                platforms: Optional[List[str]] = None,
                price_caps: Optional[Dict[str, float]] = None,
                skip_pairs: Optional[set] = None) -> List[Dict[str, Any]]:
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
    demand_plats = on_demand_platforms()
    pairs |= {(r, p) for p in demand_plats for r in FALLBACK_REGIONS.get(p, [])}
    offers = []
    for region, plat in sorted(pairs):
        if skip_pairs and (region, plat) in skip_pairs:
            continue
        spec = PLATFORMS.get(plat)
        if not spec or spec["vram_gb"] < (min_vram_gb or 0):
            continue
        if platforms and plat not in platforms:  # admin allow-list (task 57); empty = every known platform
            continue
        if not blackwell_ok and spec["cc"] >= 10:
            continue
        if spec["cc"] < (min_cc or 0):  # e.g. 9.0 = Hopper or newer only (no L40S)
            continue
        if region not in usable or not region_allowed(region, excluded_prefixes):
            continue
        live = spot_prices.get((region, plat))
        on_demand = plat in demand_plats
        price = ON_DEMAND_PRICES.get(plat, 99.0) if on_demand else (live if live else FALLBACK_PRICES.get(plat, 99.0))
        if price > float((price_caps or {}).get(plat) or max_price):
            continue
        offers.append({"region": region, "platform": plat, "preset": spec["preset"], "gpu": spec["gpu"],
                       "vram_gb": spec["vram_gb"], "cc": spec["cc"], "price_per_hour": round(price, 4),
                       "price_source": "on-demand" if on_demand else ("spot" if live else "list"),
                       "on_demand": on_demand})
    # on-demand first (it is never preempted), then cheapest
    offers.sort(key=lambda o: (not o.get("on_demand"), o["price_per_hour"], -o["vram_gb"]))
    return offers


def market(*, max_price: float, excluded_prefixes: List[str], min_cc: float = 0.0,
           platforms: Optional[List[str]] = None, allowed_regions: Optional[List[str]] = None,
           spot_prices: Optional[Dict[tuple, float]] = None,
           price_caps: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    """Every (region, GPU) Nebius prices, with whether the pool may rent it and why not (console Market view)."""
    if spot_prices is None:
        spot_prices = fetch_spot_prices()
    configured = set(configured_regions())
    pairs = set(spot_prices)
    in_feed = {plat for _, plat in pairs}
    pairs |= {(r, p) for p, rs in FALLBACK_REGIONS.items() if p not in in_feed for r in rs}
    rows = []
    for region, plat in sorted(pairs):
        spec = PLATFORMS.get(plat)
        if not spec:
            continue
        live = spot_prices.get((region, plat))
        price = live if live else FALLBACK_PRICES.get(plat, 99.0)
        why = []
        if not region_allowed(region, excluded_prefixes):
            why.append("region excluded")
        elif region not in configured:
            why.append("no project/subnet configured")
        elif allowed_regions and region not in allowed_regions:
            why.append("region switched off")
        if platforms and plat not in platforms:
            why.append("GPU switched off")
        if spec["cc"] < (min_cc or 0):
            why.append(f"older than min. generation {min_cc:g}")
        cap = float((price_caps or {}).get(plat) or max_price)
        if price > cap:
            why.append(f"above max ${cap:g}/h")
        rows.append({"region": region, "platform": plat, "gpu": spec["gpu"], "vram_gb": spec["vram_gb"], "cc": spec["cc"],
                     "preset": spec["preset"], "price_per_hour": round(price, 4), "price_source": "spot" if live else "list",
                     "usable": not why, "why_not": ", ".join(why)})
    regions = sorted({r["region"] for r in rows} | configured)
    return {"rows": rows, "fetched_at": _cache.get("at") or None, "live": bool(spot_prices),
            "regions": [{"region": r, "configured": r in configured, "excluded": not region_allowed(r, excluded_prefixes),
                         "enabled": (not allowed_regions or r in allowed_regions)} for r in regions],
            "platforms": [{"platform": k, **v, "enabled": (not platforms or k in platforms),
                           "max_price": float((price_caps or {}).get(k) or max_price),
                           "own_cap": k in (price_caps or {})} for k, v in PLATFORMS.items()]}


# --------------------------------------------------------------------------- driver
STARTING, RUNNING, STOPPING, STOPPED, ERROR, GONE = "starting", "running", "stopping", "stopped", "error", "gone"


class NebiusDriver:
    """create / start / stop / state / public IP / delete / list for the pool's spot VMs (Nebius Python SDK)."""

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

    def shared_fs_for(self, region: str) -> Optional[Dict[str, str]]:
        return (self.cfg.get("shared_filesystems") or {}).get(region)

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

    def launch(self, offer: Dict[str, Any], name: str, disk_gb: int, user_data: str,
               *, disk_type: str = "") -> str:
        region = offer["region"]
        project, subnet = self.cfg["projects"].get(region), self.cfg["subnets"].get(region)
        if not (project and subnet):
            raise CapacityError(f"No Nebius project/subnet configured for {region}.")

        sg = self.cfg.get("security_groups", {}).get(region)
        golden_id = (self.cfg.get("golden_image_ids") or {}).get(region)
        shared_fs = self.shared_fs_for(region)
        vm_sa = self.cfg.get("vm_service_account_id") or ""
        dtype_name = (disk_type or self.cfg.get("disk_type") or DEFAULT_DISK_TYPE).upper()

        async def _create(sdk):
            from nebius.api.nebius.common.v1 import ResourceMetadata
            from nebius.api.nebius.compute.v1 import (
                AttachedDiskSpec, AttachedFilesystemSpec, CreateInstanceRequest, DiskSpec, ExistingFilesystem,
                FollowsSpotPriceSpec, InstanceRecoveryPolicy, InstanceServiceClient, InstanceSpec, IPAddress,
                ManagedDisk, NetworkInterfaceSpec, PreemptibleSpec, PublicIPAddress, ReservationPolicy,
                ReservationPolicy__Policy, ResourcesSpec, SecurityGroup, SourceImageFamily,
            )

            nic = {"name": "eth0", "subnet_id": subnet, "ip_address": IPAddress(), "public_ip_address": PublicIPAddress()}
            if sg:
                nic["security_groups"] = [SecurityGroup(id=sg)]

            dtype = getattr(DiskSpec.DiskType, dtype_name, DiskSpec.DiskType.NETWORK_SSD)
            aligned_gb = align_disk_gb(disk_gb, dtype_name)
            disk_kwargs: Dict[str, Any] = {"type": dtype, "size_gibibytes": int(aligned_gb)}
            if golden_id:
                disk_kwargs["source_image_id"] = golden_id
            else:
                disk_kwargs["source_image_family"] = SourceImageFamily(image_family=self.cfg["image_family"])

            spec_kwargs: Dict[str, Any] = {
                "resources": ResourcesSpec(platform=offer["platform"], preset=offer["preset"]),
                "boot_disk": AttachedDiskSpec(
                    attach_mode=AttachedDiskSpec.AttachMode.READ_WRITE,
                    managed_disk=ManagedDisk(name=name + "-boot", spec=DiskSpec(**disk_kwargs)),
                ),
                "network_interfaces": [NetworkInterfaceSpec(**nic)],
                "recovery_policy": InstanceRecoveryPolicy.FAIL,
                "preemptible": PreemptibleSpec(on_preemption=PreemptibleSpec.PreemptionPolicy.STOP),
                "follows_spot_price": FollowsSpotPriceSpec(),  # pay the live spot price the offers were ranked by
                "reservation_policy": ReservationPolicy(policy=ReservationPolicy__Policy.FORBID),
                "cloud_init_user_data": user_data,
            }
            if offer.get("on_demand"):  # a regular VM: never preempted, billed at the on-demand rate
                spec_kwargs.pop("preemptible", None)
                spec_kwargs.pop("follows_spot_price", None)
            if shared_fs:
                spec_kwargs["filesystems"] = [
                    AttachedFilesystemSpec(
                        attach_mode=AttachedFilesystemSpec.AttachMode.READ_ONLY,
                        mount_tag=shared_fs["mount_tag"],
                        existing_filesystem=ExistingFilesystem(id=shared_fs["filesystem_id"]),
                    )
                ]
            if vm_sa:
                spec_kwargs["service_account_id"] = vm_sa

            service = InstanceServiceClient(sdk)
            op = await service.create(CreateInstanceRequest(
                metadata=ResourceMetadata(parent_id=project, name=name,
                                          labels={LABEL_KEY: LABEL_VALUE, OWNER_KEY: self.owner}),
                spec=InstanceSpec(**spec_kwargs),
            ))
            # The create operation can take several minutes to finish although the VM already has an id and
            # is booting; waiting for the whole operation here blocked the pool tick and timed out after 240 s,
            # making it rent another VM while the first one came up. Return the id as soon as it is known and
            # let the pool's normal "booting" state poll the VM until it runs.
            rid = str(getattr(op, "resource_id", "") or "")
            if rid:
                return rid
            try:
                await asyncio.wait_for(op.wait(), timeout=60)
            except asyncio.TimeoutError:
                pass
            rid = str(getattr(op, "resource_id", "") or "")
            if rid:
                return rid
            # The operation object did not expose it: look the VM up by its unique name before giving up,
            # so a slow operation can never make the pool create a second VM for the same demand.
            from nebius.api.nebius.compute.v1 import ListInstancesRequest

            resp = await service.list(ListInstancesRequest(parent_id=project, page_size=200))
            for item in list(getattr(resp, "items", None) or []):
                if getattr(getattr(item, "metadata", None), "name", "") == name:
                    return str(item.metadata.id)
            raise RuntimeError(f"Nebius did not return an instance for {name!r} (create operation still pending).")

        try:
            vm_id = self._run(_create, project)
        except Exception as exc:  # noqa: BLE001
            if any(h in str(exc).lower() for h in _CAPACITY_HINTS):
                raise CapacityError(str(exc)) from exc
            raise
        self._vm_project[vm_id] = project
        return vm_id

    def start(self, vm_id: str) -> None:
        """Wake a stopped (hibernated) Nebius VM. Raises CapacityError when spot capacity is unavailable,
        or InstanceNotFound when the VM no longer exists at Nebius."""
        async def _s(sdk):
            from nebius.api.nebius.compute.v1 import InstanceServiceClient, StartInstanceRequest

            op = await InstanceServiceClient(sdk).start(StartInstanceRequest(id=vm_id))
            await asyncio.wait_for(op.wait(), timeout=180)

        last_exc: Optional[Exception] = None
        for project in self._projects_for(vm_id):
            try:
                self._run(_s, project)
                self._vm_project[vm_id] = project
                return
            except Exception as exc:  # noqa: BLE001
                low = str(exc).lower()
                if _is_not_found(exc):
                    last_exc = exc
                    continue
                if any(h in low for h in _CAPACITY_HINTS):
                    raise CapacityError(str(exc)) from exc
                raise
        if last_exc is not None:
            raise InstanceNotFound(f"Parked VM {vm_id} not found at Nebius.") from last_exc

    def stop(self, vm_id: str) -> None:
        """Stop a running VM via Nebius API: stops 100% of GPU/vCPU/RAM billing while keeping its boot disk."""
        async def _st(sdk):
            from nebius.api.nebius.compute.v1 import InstanceServiceClient, StopInstanceRequest

            op = await InstanceServiceClient(sdk).stop(StopInstanceRequest(id=vm_id))
            await asyncio.wait_for(op.wait(), timeout=180)

        for project in self._projects_for(vm_id):
            try:
                self._run(_st, project)
                self._vm_project[vm_id] = project
                return
            except Exception as exc:  # noqa: BLE001
                if _is_not_found(exc):
                    continue
                raise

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
                if _is_not_found(exc):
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
        if "stopping" in raw:
            return STOPPING
        if "stopped" in raw:  # STOPPED on a spot VM = hibernated or preempted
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
            await asyncio.wait_for(op.wait(), timeout=180)

        for project in self._projects_for(vm_id):
            try:
                self._run(_d, project)
                self._vm_project.pop(vm_id, None)
                return
            except Exception as exc:  # noqa: BLE001
                if _is_not_found(exc):
                    continue
                raise

    def describe_vms(self) -> List[Dict[str, Any]]:
        """Every VM in the configured projects (pool-made or not), for the console's Machines view."""
        out: List[Dict[str, Any]] = []
        for region, project in sorted(self.cfg["projects"].items()):
            async def _list(sdk, project=project):
                from nebius.api.nebius.compute.v1 import InstanceServiceClient, ListInstancesRequest

                resp = await InstanceServiceClient(sdk).list(ListInstancesRequest(parent_id=project, page_size=200))
                return list(resp.items)

            try:
                items = self._run(_list, project)
            except Exception as exc:  # noqa: BLE001
                out.append({"region": region, "error": f"listing failed: {exc}"[:200]})
                continue
            for i in items:
                md, spec, stt = i.metadata, getattr(i, "spec", None), getattr(i, "status", None)
                labels = dict(md.labels or {})
                res = getattr(spec, "resources", None)
                st = getattr(stt, "state", None)
                created = getattr(md, "created_at", None)
                ip = ""
                for nic in getattr(stt, "network_interfaces", None) or []:
                    ip = (getattr(getattr(nic, "public_ip_address", None), "address", "") or "").split("/")[0] or ip
                out.append({"id": md.id, "name": md.name, "region": region, "platform": getattr(res, "platform", ""),
                            "preset": getattr(res, "preset", ""), "state": str(getattr(st, "name", st) or "").lower(),
                            "created": created.timestamp() if hasattr(created, "timestamp") else None,
                            "public_ip": ip, "pool": labels.get(LABEL_KEY) == LABEL_VALUE,
                            "mine": labels.get(OWNER_KEY) == self.owner,
                            "preemptible": bool(spec.HasField("preemptible")) if (spec is not None and hasattr(spec, "HasField"))
                            else bool(getattr(getattr(spec, "preemptible", None), "priority", None) or
                                      getattr(spec, "preemptible", None))})
        return out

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
