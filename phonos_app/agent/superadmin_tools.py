"""Superadmin tools — deep infrastructure control (admin users with Superadmin enabled).

Every tool in this module is gated by BOTH ``admin_only=True`` AND
``superadmin_only=True``.  Non-admins can never enable Superadmin mode and are
rejected at the API, runner, and tool-execution layers.

Covers:
* Docker container lifecycle (start, stop, restart, autostart, deploy from template, remove)
* Bio-model library deployment, weight download, and removal
* Deep system / billing-hook overview (extensible for future billing & quota controls)
"""

from __future__ import annotations

from typing import Any

from .tools import ToolContext, ToolError, ToolSpec, _schema


def _require_superadmin(ctx: ToolContext) -> None:
    if not (ctx.is_admin and ctx.superadmin):
        raise ToolError(
            "Superadmin mode (administrators only) must be enabled to run this tool.",
            kind="permission",
        )


def _actor(ctx: ToolContext) -> str:
    return str((ctx.user or {}).get("username") or (ctx.extras or {}).get("username") or f"admin:{ctx.user_id}")


def superadmin_container_action(ctx: ToolContext, args: dict) -> dict:
    """Start, stop, restart, or toggle autostart on a managed container."""
    _require_superadmin(ctx)
    from ..helpers import container_manager as cm

    ref = str(args.get("container") or "").strip()
    action = str(args.get("action") or "").strip().lower()
    if not ref:
        raise ToolError('Parameter "container" (name or id) is required.')
    if action in ("start", "stop", "restart"):
        try:
            res = cm.action(ref, action)
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"Container {action} failed for {ref}: {exc}") from exc
        return {"ok": True, "summary": f"Container '{ref}': {action} completed.", "result": res}
    if action in ("autostart_on", "autostart_off"):
        on = action == "autostart_on"
        try:
            res = cm.set_autostart(ref, on, actor=_actor(ctx))
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"Setting autostart={on} failed for {ref}: {exc}") from exc
        return {"ok": True, "summary": f"Container '{ref}': autostart {'enabled' if on else 'disabled'}.", "result": res}
    raise ToolError('Parameter "action" must be one of: start, stop, restart, autostart_on, autostart_off.')


def superadmin_container_remove(ctx: ToolContext, args: dict) -> dict:
    """Remove a managed container (and optionally its data volume)."""
    _require_superadmin(ctx)
    from ..helpers import container_manager as cm

    ref = str(args.get("container") or "").strip()
    if not ref:
        raise ToolError('Parameter "container" (name or id) is required.')
    delete_data = bool(args.get("delete_data"))
    confirm_core = bool(args.get("confirm_core"))
    try:
        res = cm.remove(ref, delete_data=delete_data, confirm_core=confirm_core)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Failed to remove container '{ref}': {exc}") from exc
    return {
        "ok": True,
        "summary": f"Removed container '{ref}'" + (" (including data volume)." if delete_data else "."),
        "result": res,
    }


def superadmin_container_deploy(ctx: ToolContext, args: dict) -> dict:
    """List container templates, deploy a new container, or check deploy job status."""
    _require_superadmin(ctx)
    from ..helpers import container_manager as cm

    mode = str(args.get("mode") or "deploy").strip().lower()
    if mode == "templates":
        tpls = cm.public_templates()
        brief = [
            {"id": t.get("id"), "name": t.get("name"), "kind": t.get("kind"), "description": t.get("description")}
            for t in tpls
        ]
        return {"ok": True, "summary": f"{len(brief)} container template(s) available.", "templates": brief}
    if mode == "status":
        job_id = str(args.get("job_id") or "").strip()
        if job_id:
            job = cm.get_job(job_id)
            if not job:
                raise ToolError(f"Deploy job '{job_id}' not found.", kind="not_found")
            return {"ok": True, "summary": f"Deploy job {job_id}: {job.get('status')}.", "job": job}
        jobs = cm.active_jobs()
        return {"ok": True, "summary": f"{len(jobs)} active container deploy job(s).", "jobs": jobs}

    template_id = str(args.get("template_id") or "").strip()
    if not template_id:
        raise ToolError('Parameter "template_id" is required when mode="deploy".')
    payload: dict[str, Any] = {
        "template_id": template_id,
        "name": args.get("name") or "",
        "settings": args.get("settings") if isinstance(args.get("settings"), dict) else {},
        "gpu": bool(args.get("gpu", False)),
        "autostart": bool(args.get("autostart", False)),
    }
    if args.get("host_port") is not None:
        payload["host_port"] = args.get("host_port")
    try:
        spec = cm.validate_create(payload)
        job_id = cm.start_create_job(spec, actor=_actor(ctx))
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"Container deployment failed for '{template_id}': {exc}") from exc
    return {
        "ok": True,
        "summary": f"Started container deployment for template '{template_id}' (job_id={job_id}).",
        "job_id": job_id,
        "template_id": template_id,
    }


def superadmin_model_lifecycle(ctx: ToolContext, args: dict) -> dict:
    """Deploy/download a bio-model from the Model Library or start/stop/restart/remove it."""
    _require_superadmin(ctx)
    from .model_tools import deploy_library_model, manage_library_model

    action = str(args.get("action") or "").strip().lower()
    model_id = str(args.get("model_id") or "").strip()
    if not model_id:
        raise ToolError('Parameter "model_id" is required (e.g. "evo2", "boltz2", "proteinmpnn", "rfdiffusion").')
    if action in ("deploy", "download", "install"):
        deploy_args: dict[str, Any] = {"model_id": model_id}
        for key in ("device", "port", "autostart", "options", "hf_token_env"):
            if key in args and args[key] is not None:
                deploy_args[key] = args[key]
        return deploy_library_model(ctx, deploy_args)
    if action in ("start", "stop", "restart", "remove", "status", "logs"):
        return manage_library_model(ctx, {"model_id": model_id, "action": action})
    raise ToolError(
        'Parameter "action" must be one of: deploy, download, start, stop, restart, remove, status, logs.'
    )


def superadmin_system_overview(ctx: ToolContext, args: dict) -> dict:
    """Inspect deep platform infrastructure: Docker, active deploy jobs, user quotas & billing hooks."""
    _require_superadmin(ctx)
    from ..helpers import container_manager as cm

    docker_status: dict[str, Any] = {}
    active_jobs: list[dict] = []
    try:
        docker_status = cm.status()
        active_jobs = cm.active_jobs()
    except Exception as exc:  # noqa: BLE001
        docker_status = {"available": False, "error": str(exc)[:200]}

    user_summary: dict[str, Any] = {}
    try:
        row = ctx.db.execute(
            "SELECT COUNT(*) AS users, COALESCE(SUM(storage_used), 0) AS total_storage_used, "
            "COALESCE(SUM(storage_quota), 0) AS total_storage_quota FROM users"
        ).fetchone()
        if row:
            user_summary = dict(row)
    except Exception:  # noqa: BLE001
        pass

    return {
        "ok": True,
        "summary": (
            f"Docker {'available' if docker_status.get('available') else 'unavailable'}, "
            f"{len(active_jobs)} active deploy job(s), "
            f"{user_summary.get('users', '?')} user(s)."
        ),
        "docker": docker_status,
        "active_deploy_jobs": active_jobs,
        "users_and_storage": user_summary,
        "billing": {
            "enabled": False,
            "note": "Billing & quota enforcement hooks are reserved for future Phonos billing integration.",
        },
    }


SUPERADMIN_SPECS: list[ToolSpec] = [
    ToolSpec(
        "superadmin_container_action",
        "Superadmin (admin-only): start, stop, restart, or toggle autostart on a managed Phonos Docker container.",
        _schema({
            "container": {"type": "string", "description": "Container name or ID (from list_containers)."},
            "action": {"type": "string", "enum": ["start", "stop", "restart", "autostart_on", "autostart_off"]},
        }, ["container", "action"]),
        superadmin_container_action, "Superadmin", mutates=True, approval=True, admin_only=True, superadmin_only=True,
    ),
    ToolSpec(
        "superadmin_container_remove",
        "Superadmin (admin-only): remove a managed Phonos Docker container (optionally deleting its data volume).",
        _schema({
            "container": {"type": "string", "description": "Container name or ID."},
            "delete_data": {"type": "boolean", "description": "Also delete persistent data volume (default false)."},
            "confirm_core": {"type": "boolean", "description": "Required true only if removing a core service container."},
        }, ["container"]),
        superadmin_container_remove, "Superadmin", mutates=True, approval=True, admin_only=True, superadmin_only=True,
    ),
    ToolSpec(
        "superadmin_container_deploy",
        "Superadmin (admin-only): list deployable container templates (mode='templates'), deploy a new container "
        "(mode='deploy'), or check deployment job progress (mode='status').",
        _schema({
            "mode": {"type": "string", "enum": ["templates", "deploy", "status"], "description": "Default: deploy."},
            "template_id": {"type": "string", "description": "Template ID for mode='deploy'."},
            "name": {"type": "string", "description": "Optional custom container name."},
            "gpu": {"type": "boolean", "description": "Attach GPU if supported."},
            "autostart": {"type": "boolean", "description": "Start container on boot."},
            "host_port": {"type": "integer", "description": "Optional host port override."},
            "settings": {"type": "object", "description": "Template-specific key/value settings."},
            "job_id": {"type": "string", "description": "Deploy job ID when mode='status'."},
        }),
        superadmin_container_deploy, "Superadmin", mutates=True, approval=True, admin_only=True, superadmin_only=True,
    ),
    ToolSpec(
        "superadmin_model_lifecycle",
        "Superadmin (admin-only): download & deploy a bio-model from the Phonos Model Library, or start/stop/restart/"
        "remove/inspect an installed model container. Check get_library_model first for hardware fit and license terms.",
        _schema({
            "model_id": {"type": "string", "description": "Model Library ID (e.g. 'evo2', 'boltz2', 'proteinmpnn')."},
            "action": {"type": "string", "enum": ["deploy", "download", "start", "stop", "restart", "remove", "status", "logs"]},
            "device": {"type": "string", "description": "Optional device ('cuda' or 'cpu') for deploy."},
            "port": {"type": "integer", "description": "Optional host port for deploy."},
            "autostart": {"type": "boolean", "description": "Autostart on boot for deploy."},
            "options": {"type": "object", "description": "Model-specific deploy options (e.g. {'model': 'evo2_7b'})."},
        }, ["model_id", "action"]),
        superadmin_model_lifecycle, "Superadmin", mutates=True, approval=True, admin_only=True, superadmin_only=True,
    ),
    ToolSpec(
        "superadmin_system_overview",
        "Superadmin (admin-only): inspect deep infrastructure status — Docker daemon health, active deployment jobs, "
        "user/storage totals, and billing/quota hook status.",
        _schema({}),
        superadmin_system_overview, "Superadmin", admin_only=True, superadmin_only=True,
    ),
]
