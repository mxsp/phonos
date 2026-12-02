"""Nebius AI Cloud driver: preemptible (spot) GPU VMs in EU regions.

Written against docs.nebius.com (Python SDK ``nebius``, checked 2026-12-02).
NOT YET RUN AGAINST A REAL ACCOUNT: verify each call with a single test VM first.

Configuration (environment, never in git):
  NEBIUS_SA_ID              service account id (serviceaccount-e00…)
  NEBIUS_SA_KEY_ID          public key id (publickey-e00…)
  NEBIUS_SA_KEY_FILE        path to the private key PEM (chmod 600)
  BROKER_NEBIUS_PROJECTS    region=project-id pairs, e.g. "eu-north1=project-e00…,eu-west1=project-e01…"
  BROKER_NEBIUS_SUBNETS     region=subnet-id pairs (same regions)
  BROKER_NEBIUS_IMAGE_FAMILY  default ubuntu24.04-cuda13.0

Nebius projects are bound to one region, so each EU region you want to use needs its
own project + subnet; offers in regions without one are skipped.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Dict, List

from .. import cloud_init
from ..catalog import MODELS, image_for
from .base import ERROR, GONE, RUNNING, STARTING, STOPPED, CapacityError, Driver

logger = logging.getLogger(__name__)

LABEL_KEY, LABEL_VALUE = "app", "phonos-models-broker"
_CAPACITY_HINTS = ("resource_exhausted", "quota", "capacity", "not enough", "no available")


def _pairs(raw: str) -> Dict[str, str]:
    out = {}
    for part in (raw or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip().startswith("eu-") and v.strip():
                out[k.strip()] = v.strip()
    return out


class NebiusDriver(Driver):
    name = "nebius"

    def __init__(self, sa_id: str, key_id: str, key_file: str, projects: Dict[str, str], subnets: Dict[str, str],
                 image_family: str = "ubuntu24.04-cuda13.0"):
        if not (sa_id and key_id and key_file and os.path.isfile(key_file)):
            raise RuntimeError("Nebius credentials missing: set NEBIUS_SA_ID, NEBIUS_SA_KEY_ID, NEBIUS_SA_KEY_FILE.")
        if not projects:
            raise RuntimeError("Set BROKER_NEBIUS_PROJECTS (region=project-id, EU regions only).")
        self.sa_id, self.key_id, self.key_file = sa_id, key_id, key_file
        self.projects, self.subnets = projects, subnets
        self.image_family = image_family
        self._vm_project: Dict[str, str] = {}

    @classmethod
    def from_env(cls) -> "NebiusDriver":
        return cls(os.environ.get("NEBIUS_SA_ID", ""), os.environ.get("NEBIUS_SA_KEY_ID", ""),
                   os.environ.get("NEBIUS_SA_KEY_FILE", ""),
                   _pairs(os.environ.get("BROKER_NEBIUS_PROJECTS", "")),
                   _pairs(os.environ.get("BROKER_NEBIUS_SUBNETS", "")),
                   os.environ.get("BROKER_NEBIUS_IMAGE_FAMILY", "ubuntu24.04-cuda13.0"))

    def supports_region(self, region: str) -> bool:
        return region in self.projects and region in self.subnets

    # ------------------------------------------------------------------ SDK plumbing
    def _sdk(self, project_id: str):
        from nebius.sdk import SDK

        return SDK(user_agent_prefix="phonos-models-broker/0.1", parent_id=project_id,
                   service_account_private_key_file_name=self.key_file,
                   service_account_public_key_id=self.key_id, service_account_id=self.sa_id)

    def _run(self, coro_fn, project_id: str):
        async def _wrapped():
            sdk = self._sdk(project_id)
            async with sdk:
                return await coro_fn(sdk)

        return asyncio.run(_wrapped())

    # ------------------------------------------------------------------ Driver API
    def launch(self, job: Dict, offer: Dict, agent_env: Dict[str, str]) -> str:
        region = offer["region"]
        if not self.supports_region(region):
            raise CapacityError(f"No Nebius project/subnet configured for {region}.")
        project, subnet = self.projects[region], self.subnets[region]
        user_data = cloud_init.render(image_for(job["model"]), agent_env)
        disk_gb = MODELS[job["model"]]["disk_gb"]
        name = f"phonos-job-{job['id'][:12]}"

        async def _create(sdk):
            from nebius.api.nebius.common.v1 import ResourceMetadata
            from nebius.api.nebius.compute.v1 import (
                AttachedDiskSpec, CreateInstanceRequest, DiskSpec, FollowsSpotPriceSpec, InstanceRecoveryPolicy,
                InstanceServiceClient, InstanceSpec, IPAddress, ManagedDisk, NetworkInterfaceSpec,
                PreemptibleSpec, PublicIPAddress, ResourcesSpec, SourceImageFamily,
            )

            op = await InstanceServiceClient(sdk).create(CreateInstanceRequest(
                metadata=ResourceMetadata(parent_id=project, name=name, labels={LABEL_KEY: LABEL_VALUE,
                                                                                 "job": job["id"][:32]}),
                spec=InstanceSpec(
                    resources=ResourcesSpec(platform=offer["platform"], preset=offer["preset"]),
                    boot_disk=AttachedDiskSpec(
                        attach_mode=AttachedDiskSpec.AttachMode.READ_WRITE,
                        managed_disk=ManagedDisk(name=name + "-boot", spec=DiskSpec(
                            type=DiskSpec.DiskType.NETWORK_SSD,
                            source_image_family=SourceImageFamily(image_family=self.image_family),
                            size_gibibytes=disk_gb,
                        )),
                    ),
                    network_interfaces=[NetworkInterfaceSpec(name="eth0", subnet_id=subnet, ip_address=IPAddress(),
                                                             public_ip_address=PublicIPAddress())],
                    recovery_policy=InstanceRecoveryPolicy.FAIL,
                    preemptible=PreemptibleSpec(on_preemption=PreemptibleSpec.PreemptionPolicy.STOP),
                    follows_spot_price=FollowsSpotPriceSpec(),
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

    def _project_of(self, vm_id: str) -> List[str]:
        p = self._vm_project.get(vm_id)
        return [p] if p else list(self.projects.values())

    def state(self, vm_id: str) -> str:
        async def _get(sdk):
            from nebius.api.nebius.compute.v1 import GetInstanceRequest, InstanceServiceClient

            inst = await InstanceServiceClient(sdk).get(GetInstanceRequest(id=vm_id))
            st = getattr(getattr(inst, "status", None), "state", None)
            return str(getattr(st, "name", st) or "").lower()

        for project in self._project_of(vm_id):
            try:
                raw = self._run(_get, project)
            except Exception as exc:  # noqa: BLE001
                if "not_found" in str(exc).lower() or "not found" in str(exc).lower():
                    continue
                logger.warning("Nebius state(%s) failed: %s", vm_id, exc)
                return STARTING  # unknown: keep waiting, the timeouts still apply
            if re.search(r"running", raw):
                return RUNNING
            if re.search(r"stopp", raw):  # STOPPED/STOPPING on a spot VM = preempted
                return STOPPED
            if re.search(r"error|delet", raw):
                return ERROR
            return STARTING
        return GONE

    def delete(self, vm_id: str) -> None:
        async def _delete(sdk):
            from nebius.api.nebius.compute.v1 import DeleteInstanceRequest, InstanceServiceClient

            op = await InstanceServiceClient(sdk).delete(DeleteInstanceRequest(id=vm_id))
            await op.wait()

        for project in self._project_of(vm_id):
            try:
                self._run(_delete, project)
                self._vm_project.pop(vm_id, None)
                return
            except Exception as exc:  # noqa: BLE001
                if "not_found" in str(exc).lower() or "not found" in str(exc).lower():
                    continue
                raise

    def list_vms(self) -> List[str]:
        ids: List[str] = []
        for project in set(self.projects.values()):
            async def _list(sdk, project=project):
                from nebius.api.nebius.compute.v1 import InstanceServiceClient, ListInstancesRequest

                resp = await InstanceServiceClient(sdk).list(ListInstancesRequest(parent_id=project, page_size=200))
                return [i.metadata.id for i in resp.items
                        if (i.metadata.labels or {}).get(LABEL_KEY) == LABEL_VALUE]

            try:
                for vm_id in self._run(_list, project):
                    self._vm_project[vm_id] = project
                    ids.append(vm_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Nebius list in %s failed: %s", project, exc)
        return ids
