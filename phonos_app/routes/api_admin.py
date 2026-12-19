"""Admin API routes for workers, dashboard stats, and user management."""
from __future__ import annotations

import gzip
import json
import math
import os
import secrets
import shlex
import shutil
import psycopg2
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

import bcrypt
import redis
from flask import (
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask_socketio import join_room
from werkzeug.utils import secure_filename

from config import Config

# Import encryption for secure job payloads
try:
    from encryption_util import encrypt
except ImportError:
    encrypt = None

TEAM_MUTABLE_ROLES = Config.TEAM_MUTABLE_ROLES
TEAM_ROLE_ADMIN = Config.TEAM_ROLE_ADMIN
TEAM_ROLE_BILLING = Config.TEAM_ROLE_BILLING
TEAM_ROLE_MEMBER = Config.TEAM_ROLE_MEMBER
TEAM_ROLE_OWNER = Config.TEAM_ROLE_OWNER
PROJECT_MUTABLE_ROLES = Config.PROJECT_MUTABLE_ROLES
PROJECT_ROLE_CONTRIBUTOR = Config.PROJECT_ROLE_CONTRIBUTOR
PROJECT_ROLE_MANAGER = Config.PROJECT_ROLE_MANAGER
PROJECT_ROLE_VIEWER = Config.PROJECT_ROLE_VIEWER
from plan_service import DEFAULT_PLAN, get_plan_definition, is_valid_plan, normalize_plan
from model_overrides import apply_overrides_to_models, fetch_model_overrides, get_model_state

from ..app import NODE_ID_PATTERN, SUPPORTED_MODEL_IDS, app, get_redis_connection, logger, socketio
from ..api_cache import api_cache, invalidate_api_cache
from .api import _delete_project_logic
from ..helpers import (
    admin_required,
    allowed_file,
    apply_plan_to_user,
    build_plan_catalog,
    create_user_notification,
    delete_job_file_and_update_storage,
    determine_job_target_queue,
    ensure_notifications_table,
    ensure_personal_team,
    ensure_user_layout_columns,
    externalize_project_role,
    format_storage_bytes,
    generate_unique_team_slug,
    get_db,
    get_job_status_counts, # NEW: Import get_job_status_counts
    get_team_membership,
    get_team_node_rows,
    get_project_assignment,
    get_project_storage_roots,
    get_safe_project_path,
    get_user_storage_state,
    is_valid_public_key,
    login_required,
    normalize_project_role,
    normalize_worker_types,
    team_has_team_plan,
    team_is_enterprise,
    team_role_required,
    parse_sqlite_timestamp,
    parse_worker_types,
    project_role_required,
    record_job_notification,
    send_email,
    serialize_datetime,
    serialize_team,
    serialize_team_member,
    serialize_team_node,
    user_has_team_plan,
    tags as tags_helper,
)

# Import security decorators
from ..helpers.security import csrf_protect, rate_limit, sanitize_json_inputs, sanitize_html, sanitize_input, validate_sql_identifier
from ..helpers.file_scanner import scan_upload
from ..helpers.worker_runtime import collect_model_runtime_status

IMAGE_ALLOWED_EXTENSIONS = Config.IMAGE_ALLOWED_EXTENSIONS
PROJECT_ALLOWED_EXTENSIONS = Config.PROJECT_ALLOWED_EXTENSIONS


JOB_SUBMISSION_ALLOWED_ROLES = {PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR}


def _row_to_dict(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    try:
        return dict(row)
    except Exception:
        return {}


def _normalize_utc(value: Any) -> Optional[datetime]:
    if not value:
        return None
    parsed = parse_sqlite_timestamp(value)
    if not parsed:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _collect_processing_job_metrics(db, stuck_threshold_seconds: int) -> dict[str, dict[str, float | int]]:
    now_utc = datetime.utcnow()
    metrics_by_model: dict[str, dict[str, float | int]] = {}

    try:
        processing_rows = db.execute(
            """
            SELECT
                j.job_id,
                j.model,
                j.created_at,
                j.updated_at,
                (
                    SELECT MAX(jl.timestamp)
                    FROM job_logs jl
                    WHERE jl.job_id = j.job_id AND jl.status = 'processing'
                ) AS processing_started_at
            FROM jobs j
            WHERE j.status = 'processing'
            """
        ).fetchall()
    except Exception as exc:
        logger.warning("Failed to fetch processing job metrics: %s", exc)
        return metrics_by_model

    for row in processing_rows:
        rd = _row_to_dict(row)
        model_id = str(rd.get("model") or "").strip()
        if not model_id:
            continue

        started_at = (
            _normalize_utc(rd.get("processing_started_at"))
            or _normalize_utc(rd.get("updated_at"))
            or _normalize_utc(rd.get("created_at"))
        )

        age_seconds = max(0.0, (now_utc - started_at).total_seconds()) if started_at else 0.0
        model_metrics = metrics_by_model.setdefault(
            model_id,
            {
                "processing_jobs": 0,
                "stuck_processing_jobs": 0,
                "oldest_processing_age_seconds": 0.0,
                "oldest_stuck_age_seconds": 0.0,
            },
        )
        model_metrics["processing_jobs"] = int(model_metrics["processing_jobs"]) + 1
        model_metrics["oldest_processing_age_seconds"] = max(
            float(model_metrics["oldest_processing_age_seconds"]),
            age_seconds,
        )
        if age_seconds >= float(stuck_threshold_seconds):
            model_metrics["stuck_processing_jobs"] = int(model_metrics["stuck_processing_jobs"]) + 1
            model_metrics["oldest_stuck_age_seconds"] = max(
                float(model_metrics["oldest_stuck_age_seconds"]),
                age_seconds,
            )

    return metrics_by_model


def _load_execution_context(db, supported_models: list[dict[str, Any]], runtime: dict[str, Any], user_id: Optional[int] = None) -> dict[str, Any]:
    """Load endpoint overrides, NVIDIA provider credentials, and container deployments."""
    overrides: dict[str, str] = {}
    nim_base = ""
    nim_has_key = False
    nim_key_source = "none"
    provider_keys: dict[str, dict[str, Any]] = {}
    deployments: dict[str, dict[str, Any]] = {}
    ep_rows: dict[str, dict[str, Any]] = {}

    try:
        from ..helpers.model_providers import ensure_provider_schema, resolve_provider_credentials

        ensure_provider_schema(db)
        for row in db.execute("SELECT model_id, endpoint_url FROM phonos_model_endpoint_overrides").fetchall():
            rd = _row_to_dict(row)
            if rd.get("model_id") and rd.get("endpoint_url"):
                overrides[str(rd["model_id"])] = str(rd["endpoint_url"])
        prow = db.execute("SELECT base_url FROM phonos_model_providers WHERE provider_id = %s", ("nvidia-nim",)).fetchone()
        nim_base = str(_row_to_dict(prow).get("base_url") or "").strip().rstrip("/")
        for pid in ("nvidia-nim", "alphagenome"):
            pcreds = resolve_provider_credentials(pid, user_id=user_id, db=db) or {}
            provider_keys[pid] = {
                "has_key": bool(pcreds.get("has_key")),
                "key_source": str(pcreds.get("key_source") or "none"),
            }
        nim_has_key = provider_keys["nvidia-nim"]["has_key"]
        nim_key_source = provider_keys["nvidia-nim"]["key_source"]
    except Exception as exc:
        logger.debug("Provider/override inspection fell back cleanly: %s", exc)

    try:
        from ..helpers import model_catalog as cat
        from ..helpers import model_deploy as dep
        from ..helpers.model_location import endpoint_table

        deployments = dep.list_deployments(db) or {}
        models_with_counts = [
            dict(m, worker_count=int((runtime.get(m.get("id")) or {}).get("worker_count", 0)))
            for m in supported_models
            if m.get("id") and not m.get("retired")
        ]
        table = endpoint_table(models_with_counts, cat.CATALOG, deployments, overrides=overrides, base=nim_base)
        ep_rows = {str(r["id"]): r for r in (table.get("rows") or []) if r.get("id")}
    except Exception as exc:
        logger.debug("Endpoint table resolution fell back cleanly: %s", exc)

    return {
        "overrides": overrides,
        "nim_base": nim_base,
        "nim_has_key": nim_has_key,
        "nim_key_source": nim_key_source,
        "provider_keys": provider_keys,
        "deployments": deployments,
        "ep_rows": ep_rows,
    }


def _find_deployment_for_model(model_id: str, deployments: dict[str, Any], ep_row: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Find matching deployment metadata by catalog id or direct model id."""
    lib = ep_row.get("library") or {}
    lib_id = lib.get("id")
    if lib_id and isinstance(deployments.get(lib_id), dict):
        return deployments[lib_id]
    if isinstance(deployments.get(model_id), dict):
        return deployments[model_id]
    return None


def _build_worker_model_entries(
    db,
    supported_models: list[dict[str, Any]],
    user_id: Optional[int] = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build enriched execution/worker readiness entries for all SUPPORTED_MODELS."""
    runtime = collect_model_runtime_status(supported_models)
    stuck_threshold_seconds = int(getattr(Config, "MODEL_STATUS_STUCK_THRESHOLD_SECONDS", 3600) or 3600)
    processing_metrics = _collect_processing_job_metrics(db, stuck_threshold_seconds)
    ctx = _load_execution_context(db, supported_models, runtime, user_id=user_id)
    overrides = ctx["overrides"]
    nim_base = ctx["nim_base"]
    nim_has_key = ctx["nim_has_key"]
    nim_key_source = ctx["nim_key_source"]
    provider_keys = ctx.get("provider_keys") or {}
    deployments = ctx["deployments"]
    ep_rows = ctx["ep_rows"]

    try:
        from ..helpers.model_location import resolve_run_location
    except Exception:
        resolve_run_location = None
    try:
        from ..helpers.model_deploy import deployment_for_builtin, deployment_running
    except Exception:  # pragma: no cover - Model Library helpers always import in the app
        deployment_for_builtin = None
        deployment_running = lambda _dep: False
    try:
        from ..helpers.model_location import has_configured_endpoint
    except Exception:  # pragma: no cover
        has_configured_endpoint = lambda *_a, **_k: False

    entries: list[dict[str, Any]] = []
    for model in supported_models:
        model_id = model.get("id")
        if not model_id:
            continue

        entry = runtime.get(model_id, {})
        processing_entry = processing_metrics.get(model_id, {})
        count = int(entry.get("worker_count", 0))
        active_jobs = int(entry.get("active_jobs", 0))
        queue_depth = int(entry.get("queue_depth", 0))
        processing_jobs = int(processing_entry.get("processing_jobs", 0))
        stuck_processing_jobs = int(processing_entry.get("stuck_processing_jobs", 0))

        is_retired = bool(model.get("retired"))
        is_active = bool(model.get("is_active", True)) and not is_retired
        status_override = model.get("status_override")

        ep_row = ep_rows.get(model_id) or {}
        loc = ep_row.get("location")
        if not loc and resolve_run_location is not None:
            loc = resolve_run_location(dict(model, worker_count=count), overrides=overrides, nim_base=nim_base)
        loc = loc or {"kind": "cloud", "label": "NVIDIA cloud", "detail": "", "data_leaves": True}

        endpoint_kind = str(loc.get("kind") or "cloud")
        data_leaves = bool(loc.get("data_leaves", endpoint_kind in ("cloud", "self-hosted")))
        dep_info = _find_deployment_for_model(model_id, deployments, ep_row)
        if dep_info is None and deployment_for_builtin is not None:
            try:
                dep_info = deployment_for_builtin(db, model_id)
            except Exception:  # noqa: BLE001 - a status probe must not break /api/workers
                dep_info = None
        dep_status = str((dep_info or {}).get("status") or "").lower()
        deployment_up = bool(deployment_running(dep_info))
        configured_endpoint = bool(has_configured_endpoint(model_id, overrides=overrides, nim_base=nim_base))
        lib = ep_row.get("library") or {}
        needs_key = bool(ep_row.get("needs_key")) or (endpoint_kind == "cloud" and is_active)
        key_provider = str(ep_row.get("key_provider") or ("alphagenome" if model_id == "alphagenome" else "nvidia-nim"))
        pinfo = provider_keys.get(key_provider) or {"has_key": nim_has_key, "key_source": nim_key_source}
        has_key = bool(pinfo.get("has_key")) if needs_key else True
        effective_key_source = str(pinfo.get("key_source") or "none") if needs_key else "none"

        if is_retired:
            execution_mode = "retired"
            location_label = "Retired"
            ready = False
            status = "retired"
            runtime_status = "retired"
        elif not is_active:
            execution_mode = "redis_worker" if count > 0 else ("local_container" if endpoint_kind == "local-container" else ("lan_server" if endpoint_kind == "lan" else "inactive"))
            location_label = loc.get("label") or "Inactive alias"
            ready = bool(count > 0)
            status = "online" if count > 0 else "inactive"
            runtime_status = "online" if count > 0 else "inactive"
        elif count > 0:
            execution_mode = "redis_worker"
            location_label = loc.get("label") or "Local GPU worker"
            ready = status_override != "offline"
            if status_override:
                status = status_override
                runtime_status = status_override
            elif active_jobs > 0 or queue_depth > 0 or processing_jobs > 0:
                status = "online"
                runtime_status = "busy"
            else:
                status = "online"
                runtime_status = "online"
        elif endpoint_kind in ("local-container", "lan", "self-hosted", "custom"):
            mode_map = {
                "local-container": "local_container",
                "lan": "lan_server",
                "self-hosted": "remote_endpoint",
                "custom": "remote_endpoint",
            }
            execution_mode = mode_map.get(endpoint_kind, "self_hosted")
            location_label = loc.get("label") or "Self-hosted"
            # Any deployment state other than "running" means the container is down.
            # An explicit env URL is operator-configured and wins over a stale record.
            container_down = bool(dep_info and not deployment_up and ep_row.get("source") != "env")
            backend_configured = bool(deployment_up or configured_endpoint)
            if status_override:
                status = status_override
                runtime_status = status_override
                ready = status_override != "offline" and not container_down and backend_configured
            elif container_down or not backend_configured:
                ready = False
                status = "offline"
                runtime_status = "offline"
            else:
                ready = True
                status = "online"
                runtime_status = "busy" if (processing_jobs > 0 or queue_depth > 0) else "ready"
        else:
            # Default: NVIDIA Cloud NIM (or multi-stage cloud pipeline such as Fold+Dock)
            if has_key:
                execution_mode = "cloud_nim"
                location_label = loc.get("label") or "NVIDIA cloud"
                if status_override:
                    status = status_override
                    runtime_status = status_override
                    ready = status_override != "offline"
                else:
                    ready = True
                    status = "online"
                    runtime_status = "busy" if (processing_jobs > 0 or queue_depth > 0) else "ready"
            else:
                execution_mode = "needs_api_key"
                location_label = loc.get("label") or "NVIDIA cloud"
                ready = False
                status = "offline"
                runtime_status = status_override or "needs_key"

        entries.append(
            {
                "model_id": model_id,
                "model_name": model.get("name") or str(model_id).upper(),
                "count": count,
                "status": status,
                "runtime_status": runtime_status,
                "active_jobs": active_jobs,
                "queue_depth": queue_depth,
                "uptime_seconds_avg": float(entry.get("avg_uptime_seconds", 0.0)),
                "uptime_seconds_max": float(entry.get("uptime_seconds_max", 0.0)),
                "usage_ratio": entry.get("usage_ratio"),
                "processing_jobs": processing_jobs,
                "stuck_processing_jobs": stuck_processing_jobs,
                "oldest_processing_age_seconds": float(processing_entry.get("oldest_processing_age_seconds", 0.0)),
                "oldest_stuck_age_seconds": float(processing_entry.get("oldest_stuck_age_seconds", 0.0)),
                "stuck_threshold_seconds": stuck_threshold_seconds,
                "has_stuck_processing_jobs": bool(stuck_processing_jobs > 0),
                # Enriched execution & readiness metadata (kept credential-free for /api/workers)
                "retired": is_retired,
                "is_active": is_active,
                "ready": ready,
                "execution_mode": execution_mode,
                "endpoint_kind": endpoint_kind,
                "location_label": location_label,
                "location_detail": str(loc.get("detail") or ""),
                "data_leaves": data_leaves,
                "needs_key": needs_key,
                "has_key": has_key,
                "key_provider": key_provider if needs_key else "",
                "key_source": effective_key_source,
                "endpoint_source": str(ep_row.get("source") or "default"),
                "library_deployed": bool(lib.get("deployed")),
                "library_deployable": bool(lib.get("deployable")),
                "library_name": lib.get("name") if lib else None,
                "deployment_status": dep_status or None,
                "restart_pending": bool(ep_row.get("restart_pending")),
            }
        )

    mode_priority = {
        "local_container": 0,
        "lan_server": 0,
        "redis_worker": 0,
        "remote_endpoint": 1,
        "cloud_nim": 2,
        "needs_api_key": 3,
        "inactive": 4,
        "retired": 5,
    }
    entries.sort(key=lambda item: (0 if (item.get("is_active") and not item.get("retired")) else 1, mode_priority.get(str(item.get("execution_mode") or ""), 3)))
    return entries, ctx


@app.route('/api/workers', methods=['GET'])
@login_required
@api_cache(ttl=30, make_key=lambda: f"workers:{session.get('user_id', 'anon')}")
def get_worker_status():
    """Return dynamic execution readiness, worker counts, and queue metrics for each model."""
    db = get_db()
    entries, _ctx = _build_worker_model_entries(db, Config.SUPPORTED_MODELS, user_id=session.get('user_id'))
    return jsonify(entries)

@app.route('/api/dashboard_stats', methods=['GET'])
@login_required
@api_cache(ttl=30, make_key=lambda: f"dashboard:{session.get('user_id', 'anon')}")
def get_dashboard_stats():
    db = get_db()
    user_id = session['user_id']

    # Get all project IDs the user is assigned to
    assigned_projects_q = db.execute('SELECT project_id FROM project_assignments WHERE user_id = %s', (user_id,)).fetchall()
    project_ids = [row['project_id'] for row in assigned_projects_q]

    # Get job status counts (newly added)
    job_status_counts = get_job_status_counts(db)
    processing_jobs = job_status_counts.get('processing', 0)
    running_jobs = job_status_counts.get('running', 0)
    queued_jobs = job_status_counts.get('queued', 0)
    submitted_jobs = job_status_counts.get('submitted', 0)
    total_active_jobs_system_wide = processing_jobs + running_jobs + queued_jobs + submitted_jobs

    if not project_ids:
        # Even if no projects, still get user's activity log
        recent_activities = []
        try:
            activities_q = db.execute('''
                SELECT activity_type, activity_description, created_at, resource_type, resource_id
                FROM activity_log
                WHERE user_id = %s
                ORDER BY created_at DESC
                LIMIT 5
            ''', (user_id,)).fetchall()
            recent_activities = [dict(row) for row in activities_q]
        except Exception:
            pass

        # IoT summary even when no projects
        iot_summary_early = {'total_devices': 0, 'online_devices': 0, 'device_types': 0}
        try:
            iot_t = db.execute('SELECT COUNT(*) as count FROM iot_devices WHERE user_id = %s', (user_id,)).fetchone()
            iot_o = db.execute("SELECT COUNT(*) as count FROM iot_devices WHERE user_id = %s AND status = 'online'", (user_id,)).fetchone()
            iot_dt = db.execute('SELECT COUNT(DISTINCT device_type) as count FROM iot_devices WHERE user_id = %s', (user_id,)).fetchone()
            iot_summary_early = {
                'total_devices': iot_t['count'] if iot_t else 0,
                'online_devices': iot_o['count'] if iot_o else 0,
                'device_types': iot_dt['count'] if iot_dt else 0
            }
        except Exception:
            pass

        # Get user's storage info
        user_info = db.execute('SELECT storage_used, storage_quota FROM users WHERE id = %s', (user_id,)).fetchone()
        storage_used = user_info['storage_used'] if user_info else 0
        storage_quota = user_info['storage_quota'] if user_info else 0
        storage_used_gb = round(storage_used / (1024 * 1024 * 1024), 2)
        storage_quota_gb = round(storage_quota / (1024 * 1024 * 1024), 2)

        return jsonify({
            'total_projects': 0,
            'total_jobs': 0,
            'running_jobs': 0,
            'storage_used_gb': storage_used_gb,
            'storage_quota_gb': storage_quota_gb,
            'model_usage': [],
            'jobs_per_project': [],
            'recent_jobs': [],
            'recent_activities': recent_activities,
            'iot_summary': iot_summary_early,
            'system_wide_job_counts': {
                'processing': processing_jobs,
                'running': running_jobs,
                'queued': queued_jobs,
                'submitted': submitted_jobs,
                'total_active': total_active_jobs_system_wide
            }
        })

    placeholders = ','.join('%s' for _ in project_ids)

    # Get total projects count
    total_projects = len(project_ids)

    # Get total jobs count
    total_jobs_q = db.execute(f'SELECT COUNT(id) as count FROM jobs WHERE project_id IN ({placeholders})', tuple(project_ids)).fetchone()
    total_jobs = total_jobs_q['count'] if total_jobs_q else 0

    # Get running jobs count (pending, running, processing)
    running_jobs_q = db.execute(f'''
        SELECT COUNT(id) as count FROM jobs
        WHERE project_id IN ({placeholders})
        AND status IN ('pending', 'running', 'processing')
    ''', tuple(project_ids)).fetchone()
    running_jobs = running_jobs_q['count'] if running_jobs_q else 0

    # Aggregate stats from all accessible projects
    model_usage_q = db.execute(f'SELECT model, COUNT(id) as count FROM jobs WHERE project_id IN ({placeholders}) GROUP BY model', tuple(project_ids)).fetchall()
    model_usage = [dict(row) for row in model_usage_q]

    jobs_per_project_q = db.execute(f'''
        SELECT p.name, COUNT(j.id) as count
        FROM projects p
        LEFT JOIN jobs j ON p.id = j.project_id
        WHERE p.id IN ({placeholders})
        GROUP BY p.id, p.name
        ORDER BY count DESC
        LIMIT 7
    ''', tuple(project_ids)).fetchall()
    jobs_per_project = [dict(row) for row in jobs_per_project_q]

    recent_jobs_q = db.execute(f'''
        SELECT j.job_id, j.model as model_name, j.status, j.created_at, j.name, p.name as project_name
        FROM jobs j
        JOIN projects p ON j.project_id = p.id
        WHERE j.project_id IN ({placeholders})
        ORDER BY j.created_at DESC
        LIMIT 5
    ''', tuple(project_ids)).fetchall()
    recent_jobs = [dict(row) for row in recent_jobs_q]

    # Get recent activities for this user
    recent_activities = []
    try:
        activities_q = db.execute('''
            SELECT activity_type, activity_description, created_at, resource_type, resource_id
            FROM activity_log
            WHERE user_id = %s
            ORDER BY created_at DESC
            LIMIT 10
        ''', (user_id,)).fetchall()
        recent_activities = [dict(row) for row in activities_q]
    except Exception:
        pass

    # Get IoT device summary for dashboard widget
    iot_summary = {'total_devices': 0, 'online_devices': 0, 'device_types': 0}
    try:
        iot_total = db.execute(
            'SELECT COUNT(*) as count FROM iot_devices WHERE user_id = %s', (user_id,)
        ).fetchone()
        iot_online = db.execute(
            "SELECT COUNT(*) as count FROM iot_devices WHERE user_id = %s AND status = 'online'", (user_id,)
        ).fetchone()
        iot_types = db.execute(
            'SELECT COUNT(DISTINCT device_type) as count FROM iot_devices WHERE user_id = %s', (user_id,)
        ).fetchone()
        iot_summary = {
            'total_devices': iot_total['count'] if iot_total else 0,
            'online_devices': iot_online['count'] if iot_online else 0,
            'device_types': iot_types['count'] if iot_types else 0
        }
    except Exception:
        pass  # IoT table may not exist for all users

    # Get user's storage info
    user_info = db.execute('SELECT storage_used, storage_quota FROM users WHERE id = %s', (user_id,)).fetchone()
    storage_used = user_info['storage_used'] if user_info else 0
    storage_quota = user_info['storage_quota'] if user_info else 0
    storage_used_gb = round(storage_used / (1024 * 1024 * 1024), 2)
    storage_quota_gb = round(storage_quota / (1024 * 1024 * 1024), 2)

    return jsonify({
        'total_projects': total_projects,
        'total_jobs': total_jobs,
        'running_jobs': running_jobs,
        'storage_used_gb': storage_used_gb,
        'storage_quota_gb': storage_quota_gb,
        'model_usage': model_usage,
        'jobs_per_project': jobs_per_project,
        'recent_jobs': recent_jobs,
        'recent_activities': recent_activities,
        'iot_summary': iot_summary,
        'system_wide_job_counts': {
            'processing': processing_jobs,
            'running': running_jobs,
            'queued': queued_jobs,
            'submitted': submitted_jobs,
            'total_active': total_active_jobs_system_wide
        }
    })

def _collect_external_worker_summary(db) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Inspect external worker (`wk_`) API keys and custom model bridge queue counts."""
    external_workers: list[dict[str, Any]] = []
    queue_counts = {"pending": 0, "assigned": 0, "processing": 0, "completed": 0, "failed": 0}

    try:
        rows = db.execute(
            """
            SELECT ak.id, ak.key_prefix, ak.name, ak.scope_model_type, ak.is_active,
                   ak.total_requests, ak.last_used_at, ak.created_at, u.username
            FROM api_keys ak
            LEFT JOIN users u ON ak.user_id = u.id
            WHERE ak.key_type = 'worker'
            ORDER BY ak.last_used_at DESC, ak.created_at DESC
            LIMIT 50
            """
        ).fetchall()
        for row in rows:
            rd = _row_to_dict(row)
            external_workers.append(
                {
                    "id": rd.get("id"),
                    "key_prefix": rd.get("key_prefix") or "wk_…",
                    "name": rd.get("name") or "External Worker",
                    "owner_username": rd.get("username") or "unknown",
                    "scope_model_type": rd.get("scope_model_type") or "all",
                    "is_active": bool(rd.get("is_active")),
                    "total_requests": int(rd.get("total_requests") or 0),
                    "last_used_at": serialize_datetime(rd.get("last_used_at")),
                    "created_at": serialize_datetime(rd.get("created_at")),
                }
            )
    except Exception:
        pass

    try:
        qrows = db.execute(
            """
            SELECT effective_status AS status, COUNT(*) AS cnt
            FROM (
                SELECT CASE
                    WHEN LOWER(q.status) IN ('pending', 'assigned', 'processing')
                     AND LOWER(j.status) IN ('completed', 'failed', 'cancelled')
                    THEN LOWER(j.status)
                    ELSE LOWER(q.status)
                END AS effective_status
                FROM external_job_queue q
                LEFT JOIN jobs j ON j.id = q.job_id
            ) queue_summary
            GROUP BY effective_status
            """
        ).fetchall()
        for row in qrows:
            rd = _row_to_dict(row)
            st = str(rd.get("status") or "").lower()
            if st:
                queue_counts[st] = int(rd.get("cnt") or 0)
    except Exception:
        pass

    return external_workers, queue_counts


def _summarize_deployments(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Build sanitized deployment rows from Model Library state."""
    out: list[dict[str, Any]] = []
    deployments = ctx.get("deployments") or {}
    if not isinstance(deployments, dict):
        return out
    for model_id, info in deployments.items():
        if not isinstance(info, dict):
            continue
        out.append(
            {
                "model_id": model_id,
                "status": str(info.get("status") or "unknown"),
                "target": str(info.get("target") or "local"),
                "port": info.get("port"),
                "container_name": info.get("container_name") or info.get("name") or "",
                "adopted": bool(info.get("adopted")),
                "updated_at": info.get("updated_at") or "",
            }
        )
    return sorted(out, key=lambda d: str(d.get("model_id") or ""))


@app.route('/api/admin/stats', methods=['GET'])
@admin_required
def get_admin_stats():
    """Fetches system-wide statistics and worker oversight data for admins."""
    db = get_db()
    r = get_redis_connection()

    def _decode_str(val: Any) -> str:
        if isinstance(val, bytes):
            return val.decode('utf-8', errors='replace')
        return '' if val is None else str(val)

    def _safe_float_ts(val: Any, default: float) -> float:
        if val is None:
            return default
        if isinstance(val, (int, float)):
            return float(val)
        try:
            return float(val)
        except (TypeError, ValueError):
            parsed = parse_sqlite_timestamp(str(val))
            if parsed:
                return parsed.timestamp()
            return default

    # --- Database Stats ---
    total_users = db.execute('SELECT COUNT(id) as count FROM users').fetchone()['count']
    total_projects = db.execute('SELECT COUNT(id) as count FROM projects').fetchone()['count']
    total_jobs = db.execute('SELECT COUNT(id) as count FROM jobs').fetchone()['count']
    total_files = db.execute('SELECT COUNT(id) as count FROM files').fetchone()['count']
    total_storage_used = db.execute('SELECT SUM(storage_used) as total FROM users').fetchone()['total'] or 0
    job_status_counts = db.execute('SELECT status, COUNT(id) as count FROM jobs GROUP BY status').fetchall()
    jobs_by_status = {row['status']: row['count'] for row in job_status_counts}
    today_utc_start = datetime.utcnow().strftime('%Y-%m-%d 00:00:00')
    try:
        jobs_today = db.execute(
            'SELECT COUNT(id) as count FROM jobs WHERE created_at >= %s',
            (today_utc_start,),
        ).fetchone()['count']
    except Exception:
        jobs_today = 0

    # --- User Data for Management ---
    users_q = db.execute('''
        SELECT u.id, u.username, uc.email, u.plan,
               u.system_role AS role, u.is_admin, u.is_active,
               u.storage_used, u.created_at, u.last_login_at
        FROM users u
        LEFT JOIN user_credentials uc ON u.user_credential_id = uc.id
        ORDER BY u.id
    ''').fetchall()
    users = []
    for row in users_q:
        item = dict(row)
        if not item.get('role'):
            item['role'] = 'admin' if item.get('is_admin') else 'scientist'
        item['created_at'] = serialize_datetime(item.get('created_at'))
        item['last_login_at'] = serialize_datetime(item.get('last_login_at'))
        users.append(item)

    # --- Stuck Processing Jobs Check (DB-backed so visible even without Redis) ---
    stuck_threshold_seconds = int(getattr(Config, "MODEL_STATUS_STUCK_THRESHOLD_SECONDS", 3600) or 3600)
    stuck_jobs = []
    try:
        processing_rows = db.execute('''
            SELECT j.job_id, j.name, j.model, j.status, j.created_at, j.updated_at,
                   p.name AS project_name, u.username
            FROM jobs j
            LEFT JOIN projects p ON j.project_id = p.id
            LEFT JOIN users u ON j.creator_id = u.id
            WHERE j.status = 'processing'
            ORDER BY j.created_at ASC
        ''').fetchall()
        now_utc = datetime.utcnow()
        for row in processing_rows:
            d = dict(row)
            started = parse_sqlite_timestamp(d.get('updated_at')) or parse_sqlite_timestamp(d.get('created_at'))
            if started and started.tzinfo is not None:
                started = started.astimezone(timezone.utc).replace(tzinfo=None)
            age_s = max(0.0, (now_utc - started).total_seconds()) if started else 0.0
            if age_s >= stuck_threshold_seconds:
                stuck_jobs.append({
                    'job_id': d.get('job_id'),
                    'name': d.get('name'),
                    'model': d.get('model'),
                    'project_name': d.get('project_name'),
                    'username': d.get('username'),
                    'age_seconds': round(age_s, 1),
                    'created_at': serialize_datetime(d.get('created_at')),
                })
    except Exception as exc:
        logger.warning("Failed to inspect stuck processing jobs: %s", exc)

    # --- Redis Stats for System Health & Workers ---
    worker_stats = []
    health_issues = []
    active_workers_count: int | str = 0
    heartbeat_timeout = int(getattr(Config, "WORKER_HEARTBEAT_TIMEOUT", 120) or 120)
    redis_mode = 'in-memory' if type(r).__name__ == '_InMemoryRedis' else 'connected'
    queue_status: dict[str, int] = {}
    model_queue_depths: dict[str, int] = {}

    try:
        worker_health_data = r.hgetall("hash:worker_health") or {}
        now = time.time()
        for worker_id_raw, worker_info_raw in worker_health_data.items():
            worker_id = _decode_str(worker_id_raw)
            raw_json = _decode_str(worker_info_raw)
            try:
                info = json.loads(raw_json)
                if not isinstance(info, dict):
                    raise ValueError("Worker health payload must be an object")
                last_seen_ts = _safe_float_ts(info.get('last_seen', info.get('timestamp')), now)
                last_seen_ago = max(0.0, now - last_seen_ts)
                first_seen_ts = _safe_float_ts(info.get('first_seen'), last_seen_ts)
                status = 'active'
                if last_seen_ago > heartbeat_timeout:
                    status = 'disconnected'
                    health_issues.append(
                        f"Worker {info.get('type', 'Unknown')} ({worker_id[:12]}) has not sent a heartbeat for {int(last_seen_ago)}s."
                    )

                if status == 'active':
                    active_workers_count += 1

                worker_stats.append({
                    'worker_id': worker_id,
                    'worker_type': str(info.get('type') or 'N/A'),
                    'status': status,
                    'jobs_completed': int(info.get('completed', 0) or 0),
                    'jobs_failed': int(info.get('failed', 0) or 0),
                    'last_seen': last_seen_ts,
                    'last_seen_ago_seconds': round(last_seen_ago, 1),
                    'uptime_seconds': round(max(0.0, now - first_seen_ts), 1),
                })
            except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError):
                health_issues.append(f"Could not parse health data for worker {worker_id[:12]}.")

        queue_status = {q: int(r.llen(f"queue:{q}") or 0) for q in ('new_jobs', 'completed_jobs')}
        for key_raw in r.scan_iter(match="queue:job:*"):
            qkey = _decode_str(key_raw)
            if not qkey.startswith("queue:job:"):
                continue
            model_key = qkey[len("queue:job:"):].split(":", 1)[0]
            depth = int(r.llen(key_raw) or 0)
            model_queue_depths[model_key] = model_queue_depths.get(model_key, 0) + depth
    except (redis.RedisError, OSError, TypeError, AttributeError) as e:
        redis_mode = 'error'
        health_issues.append(f"Could not connect to Redis: {str(e)}")
        queue_status = {}
        active_workers_count = 'N/A'

    for sj in stuck_jobs:
        health_issues.append(
            f"Job {str(sj.get('job_id') or '')[:12]} ({sj.get('model') or 'model'}) has been processing for {int((sj.get('age_seconds') or 0) // 60)}m."
        )

    # --- Model Execution Readiness, Self-Hosted Deployments & External Bridge ---
    model_pools, exec_ctx = _build_worker_model_entries(
        db, Config.SUPPORTED_MODELS, user_id=session.get('user_id')
    )
    external_workers, external_queue = _collect_external_worker_summary(db)
    deployments_summary = _summarize_deployments(exec_ctx)

    active_pools = [m for m in model_pools if m.get("is_active") and not m.get("retired")]
    ready_models = [m for m in active_pools if m.get("ready")]
    needs_key_models = [m for m in active_pools if m.get("runtime_status") == "needs_key"]
    offline_active_models = [m for m in active_pools if not m.get("ready") and m.get("runtime_status") != "needs_key"]
    self_hosted_models = [
        m for m in active_pools
        if m.get("execution_mode") in ("local_container", "lan_server", "remote_endpoint")
    ]
    cloud_nim_models = [
        m for m in active_pools
        if m.get("execution_mode") in ("cloud_nim", "needs_api_key")
    ]
    redis_worker_models = [m for m in active_pools if int(m.get("count") or 0) > 0]
    retired_models = [m for m in model_pools if m.get("retired")]
    inactive_aliases = [m for m in model_pools if not m.get("retired") and not m.get("is_active")]
    deployments_running = sum(1 for d in deployments_summary if str(d.get("status")).lower() == "running")
    external_keys_active = sum(1 for k in external_workers if k.get("is_active"))

    for dep_item in deployments_summary:
        if str(dep_item.get("status")).lower() not in ("running", "unknown", ""):
            health_issues.append(
                f"Self-hosted container for {dep_item.get('model_id')} is {dep_item.get('status')}."
            )

    if active_pools and not ready_models and (not isinstance(active_workers_count, int) or active_workers_count == 0):
        health_issues.append(
            "No active model execution backend is ready: configure an NVIDIA API key, deploy a self-hosted container in Model Library, or start GPU workers."
        )

    # --- Local Remote Workers (paired machines the Model Library deploys to) ---
    try:
        from ..helpers.remote_workers import remote_machines as _remote_machines

        remote_machines = _remote_machines(db)
    except Exception as exc:  # noqa: BLE001 - never break the oversight page
        logger.warning("Could not list remote workers: %s", exc)
        remote_machines = {"machines": [], "pending": []}
    for m in remote_machines["machines"]:
        if not m.get("online") and m.get("models"):
            health_issues.append(
                f"Remote worker {m.get('name')} ({m.get('address')}) is offline; {len(m['models'])} model(s) deployed there are unreachable."
            )
    if remote_machines["pending"]:
        health_issues.append(
            f"{len(remote_machines['pending'])} remote worker pairing request(s) waiting for approval in Model Library."
        )

    ext_backlog = int(external_queue.get("pending", 0)) + int(external_queue.get("assigned", 0))
    if ext_backlog > 0 and external_keys_active == 0:
        health_issues.append(
            f"{ext_backlog} external bridge job(s) waiting, but no active worker API keys (wk_) exist."
        )

    execution_summary = {
        'active_models': len(active_pools),
        'ready_models': len(ready_models),
        'needs_key_models': len(needs_key_models),
        'offline_models': len(offline_active_models),
        'retired_models': len(retired_models),
        'inactive_aliases': len(inactive_aliases),
        'self_hosted_models': len(self_hosted_models),
        'cloud_nim_models': len(cloud_nim_models),
        'redis_worker_models': len(redis_worker_models),
        'nvidia_key_configured': bool(exec_ctx.get('nim_has_key')),
        'nvidia_key_source': str(exec_ctx.get('nim_key_source') or 'none'),
        'deployments_running': deployments_running,
        'deployments_total': len(deployments_summary),
        'external_worker_keys_total': len(external_workers),
        'external_worker_keys_active': external_keys_active,
        'external_queue': external_queue,
        'remote_workers_total': len(remote_machines['machines']),
        'remote_workers_online': sum(1 for m in remote_machines['machines'] if m.get('online')),
        'remote_worker_requests': len(remote_machines['pending']),
    }

    # --- System-level Stats ---
    total_jobs_processed = db.execute("SELECT COUNT(id) as count FROM jobs WHERE status IN ('completed', 'failed')").fetchone()['count']
    failed_jobs = jobs_by_status.get('failed', 0)
    error_rate = failed_jobs / total_jobs_processed if total_jobs_processed > 0 else 0
    app_start = getattr(app, 'start_time', None)
    system_uptime = max(0.0, (datetime.utcnow() - app_start).total_seconds()) if app_start else 0.0

    # Simplified throughput calculation
    uptime_minutes = system_uptime / 60
    throughput = total_jobs_processed / uptime_minutes if uptime_minutes > 0 else 0
    total_queued = int(queue_status.get('new_jobs', 0) or 0) + sum(model_queue_depths.values())
    db_queued = int(jobs_by_status.get('queued', 0) or 0) + int(jobs_by_status.get('pending', 0) or 0)
    queued_display: int | str = total_queued if queue_status else 'N/A'

    return jsonify({
        # Top-level convenience fields for legacy /admin view
        'total_users': total_users,
        'active_workers': active_workers_count,
        'jobs_today': jobs_today,
        'total_projects': total_projects,
        'database_stats': {
            'total_users': total_users,
            'total_projects': total_projects,
            'total_jobs': total_jobs,
            'jobs_today': jobs_today,
            'jobs_by_status': jobs_by_status,
            'total_files': total_files,
            'total_storage_used_bytes': total_storage_used,
            'total_storage_used_formatted': format_storage_bytes(total_storage_used),
        },
        'system_stats': {
            'system_uptime': system_uptime,
            'jobs_queued': queued_display,
            'db_queued': db_queued,
            'jobs_processing': jobs_by_status.get('processing', 0),
            'active_workers': active_workers_count,
            'throughput': throughput,
            'error_rate': error_rate,
            'redis_mode': redis_mode,
            'heartbeat_timeout_seconds': heartbeat_timeout,
        },
        'execution_summary': execution_summary,
        'model_pools': model_pools,
        'external_workers': external_workers,
        'external_queue': external_queue,
        'deployments': deployments_summary,
        'remote_machines': remote_machines,
        'worker_stats': sorted(worker_stats, key=lambda x: (x['worker_type'], x['worker_id'])),
        'stuck_jobs': stuck_jobs,
        'queue_status': queue_status,
        'model_queue_depths': model_queue_depths,
        'health_issues': health_issues,
        'users': users
    })


@app.route('/api/admin/workers/prune-stale', methods=['POST'])
@admin_required
@csrf_protect
def prune_stale_workers():
    """Remove disconnected/stale worker heartbeats (or a targeted worker_id) from Redis."""
    data = request.get_json(silent=True) or {}
    target_id = str(data.get('worker_id') or '').strip()
    r = get_redis_connection()
    heartbeat_timeout = int(getattr(Config, "WORKER_HEARTBEAT_TIMEOUT", 120) or 120)
    now = time.time()
    removed: list[str] = []
    try:
        if target_id:
            if r.hdel("hash:worker_health", target_id):
                removed.append(target_id)
        else:
            raw_map = r.hgetall("hash:worker_health") or {}
            for wid_raw, info_raw in raw_map.items():
                wid = wid_raw.decode('utf-8', errors='replace') if isinstance(wid_raw, bytes) else str(wid_raw)
                text = info_raw.decode('utf-8', errors='replace') if isinstance(info_raw, bytes) else str(info_raw)
                stale = False
                try:
                    info = json.loads(text)
                    ts = float(info.get('last_seen', info.get('timestamp', 0.0)))
                    stale = (now - ts) > heartbeat_timeout
                except Exception:
                    stale = True
                if stale:
                    r.hdel("hash:worker_health", wid)
                    removed.append(wid)
    except (redis.RedisError, OSError, TypeError, AttributeError) as exc:
        return jsonify({'status': 'error', 'message': f'Could not prune workers: {exc}'}), 500
    invalidate_api_cache('workers:*')
    invalidate_api_cache('dashboard:*')
    return jsonify({'status': 'success', 'removed': removed, 'count': len(removed)})


@app.route('/api/admin/jobs/<job_id>/fail-stuck', methods=['POST'])
@admin_required
@csrf_protect
def admin_fail_stuck_job(job_id: str):
    """Mark a stuck processing/queued job as failed so it stops blocking worker queues."""
    db = get_db()
    row = db.execute('SELECT job_id, status FROM jobs WHERE job_id = %s', (job_id,)).fetchone()
    if not row:
        return jsonify({'status': 'error', 'message': 'Job not found.'}), 404
    cur_status = dict(row).get('status')
    if cur_status not in ('processing', 'queued', 'pending'):
        return jsonify({'status': 'error', 'message': f'Job is already {cur_status}.'}), 409
    note = 'Marked failed by administrator in Worker Oversight.'
    db.execute(
        'UPDATE jobs SET status = %s, message = %s, updated_at = CURRENT_TIMESTAMP WHERE job_id = %s',
        ('failed', note, job_id),
    )
    try:
        db.execute(
            'INSERT INTO job_logs (job_id, status, message) VALUES (%s, %s, %s)',
            (job_id, 'failed', note),
        )
    except Exception:
        pass
    db.commit()
    r = get_redis_connection()
    try:
        r.hdel('hash:active_jobs', job_id)
    except Exception:
        pass
    invalidate_api_cache('workers:*')
    invalidate_api_cache('dashboard:*')
    return jsonify({'status': 'success', 'job_id': job_id})

@app.route('/api/admin/user/<int:user_id>', methods=['PATCH'])
@admin_required
@csrf_protect
@rate_limit(limit=30, window=3600, action='admin_user_update')
def admin_update_user(user_id):
    """Updates a user's details from the admin panel."""
    data = request.json
    db = get_db()

    # Validate plan
    plan = data.get('plan')
    if not is_valid_plan(plan):
        return jsonify({'status': 'error', 'message': 'Invalid plan specified.'}), 400
    normalized_plan = normalize_plan(plan)

    # Validate storage
    try:
        storage_quota_gb = int(data.get('storage_quota'))
        storage_quota_bytes = storage_quota_gb * 1024 * 1024 * 1024
    except (ValueError, TypeError):
        return jsonify({'status': 'error', 'message': 'Storage quota must be a valid integer.'}), 400

    db.execute(
        'UPDATE users SET plan = %s, storage_quota = %s WHERE id = %s',
        (normalized_plan, storage_quota_bytes, user_id)
    )
    db.commit()

    # It's good practice to emit an update to the user whose data was changed
    socketio.emit('user_info_update', room=f"user_{user_id}")

    return jsonify({'status': 'success', 'message': f'User {user_id} updated successfully.'})


@app.route('/api/admin/user/<int:user_id>', methods=['DELETE'])
@admin_required
@csrf_protect
@rate_limit(limit=10, window=3600, action='admin_user_delete')
def admin_delete_user(user_id):
    """Deletes a user and all their associated data from the system."""
    db = get_db()

    # Prevent admin from deleting their own account via this endpoint
    if user_id == session['user_id']:
        return jsonify({'status': 'error', 'message': 'You cannot delete your own account via the admin panel.'}), 400

    user_exists = db.execute('SELECT 1 FROM users WHERE id = %s', (user_id,)).fetchone()
    if not user_exists:
        return jsonify({'status': 'error', 'message': 'User not found.'}), 404

    db.execute('BEGIN')
    try:
        # 1. Delete all projects owned/managed by the user
        projects_to_delete = db.execute(
            'SELECT p.id, p.team_id FROM projects p JOIN project_assignments pa ON p.id = pa.project_id WHERE pa.user_id = %s AND pa.role = %s',
            (user_id, PROJECT_ROLE_MANAGER)
        ).fetchall()

        for project in projects_to_delete:
            # Check if there are other managers for the project
            other_managers = db.execute(
                "SELECT 1 FROM project_assignments WHERE project_id = %s AND role = %s AND user_id != %s",
                (project['id'], PROJECT_ROLE_MANAGER, user_id)
            ).fetchone()

            # Only delete the project if the user is the sole manager
            if not other_managers:
                _delete_project_logic(db, project['id'], project['team_id'])
            else:
                # If there are other managers, just remove the user's assignment
                db.execute('DELETE FROM project_assignments WHERE project_id = %s AND user_id = %s', (project['id'], user_id))


        # 2. Remove user from all team memberships
        db.execute('DELETE FROM team_members WHERE user_id = %s', (user_id,))

        # 3. Delete any pending team invitations sent by or to this user
        db.execute('DELETE FROM team_invitations WHERE inviter_id = %s OR invitee_email IN (SELECT email FROM user_credentials WHERE user_id = %s)', (user_id, user_id))

        # 4. Delete any pending project invitations sent by or to this user
        db.execute('DELETE FROM invitations WHERE inviter_id = %s OR invitee_email IN (SELECT email FROM user_credentials WHERE user_id = %s)', (user_id, user_id))

        # 5. Delete user's credentials (email, password hash)
        db.execute('DELETE FROM user_credentials WHERE user_id = %s', (user_id,))

        # 6. Delete user's notifications
        db.execute('DELETE FROM notifications WHERE user_id = %s', (user_id,))

        # 7. Finally, delete the user record itself
        db.execute('DELETE FROM users WHERE id = %s', (user_id,))

        db.commit()
        socketio.emit('user_info_update', room=f"user_{user_id}") # Notify the deleted user's client to log out
        return jsonify({'status': 'success', 'message': f'User {user_id} and all associated data deleted successfully.'}), 200
    except Exception as e:
        db.rollback()
        logger.error(f"Error deleting user {user_id} by admin: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred while deleting the user.'}), 500


@app.route('/api/failed_jobs', methods=['GET'])
@login_required
def get_failed_jobs():
    """
    Returns a list of all failed jobs for projects the current user is assigned to.
    """
    db = get_db()
    user_id = session['user_id']

    assigned_projects_q = db.execute('SELECT project_id FROM project_assignments WHERE user_id = %s', (user_id,)).fetchall()
    project_ids = [row['project_id'] for row in assigned_projects_q]

    if not project_ids:
        return jsonify([])

    placeholders = ','.join('%s' for _ in project_ids)
    failed_jobs_q = db.execute(f'''
        SELECT j.job_id, j.model as model_name, j.name, j.status, j.created_at, p.name as project_name, j.message
        FROM jobs j JOIN projects p ON j.project_id = p.id
        WHERE j.project_id IN ({placeholders}) AND j.status = 'failed'
        ORDER BY j.created_at DESC
    ''', tuple(project_ids)).fetchall()

    failed_jobs = [dict(row) for row in failed_jobs_q]
    return jsonify(failed_jobs)


@app.route('/api/admin/warnings', methods=['GET'])
@admin_required
def get_admin_warnings():
    """Get all system warnings."""
    db = get_db()
    warnings = db.execute('SELECT * FROM system_warnings ORDER BY created_at DESC').fetchall()
    return jsonify([dict(w) for w in warnings])


@app.route('/api/admin/warnings', methods=['POST'])
@admin_required
@csrf_protect
def create_system_warning():
    """Create a new system warning."""
    data = request.json or {}
    message = (data.get('message') or '').strip()
    level = str(data.get('level', 'warning') or 'warning').strip().lower()
    if level not in ('info', 'warning', 'error'):
        return jsonify({'status': 'error', 'message': 'Invalid warning level'}), 400
    is_active = int(data.get('is_active', 1))

    if not message:
        return jsonify({'status': 'error', 'message': 'Message is required'}), 400

    db = get_db()
    db.execute(
        'INSERT INTO system_warnings (message, level, is_active) VALUES (%s, %s, %s)',
        (message, level, is_active)
    )
    db.commit()
    return jsonify({'status': 'success', 'message': 'Warning created'})


@app.route('/api/admin/warnings/<int:warning_id>', methods=['PUT'])
@admin_required
@csrf_protect
def update_system_warning(warning_id):
    """Update a system warning."""
    data = request.json or {}
    db = get_db()
    
    # Build update query dynamically based on provided fields
    fields = []
    values = []
    if 'message' in data:
        fields.append('message = %s')
        values.append(data['message'])
    if 'level' in data:
        lvl = str(data['level'] or '').strip().lower()
        if lvl not in ('info', 'warning', 'error'):
            return jsonify({'status': 'error', 'message': 'Invalid warning level'}), 400
        fields.append('level = %s')
        values.append(lvl)
    if 'is_active' in data:
        fields.append('is_active = %s')
        values.append(int(data['is_active']))
        
    if not fields:
        return jsonify({'status': 'error', 'message': 'No fields to update'}), 400
        
    values.append(warning_id)
    query = f"UPDATE system_warnings SET {', '.join(fields)}, updated_at = CURRENT_TIMESTAMP WHERE id = %s"
    
    db.execute(query, tuple(values))
    db.commit()
    return jsonify({'status': 'success', 'message': 'Warning updated'})


@app.route('/api/admin/warnings/<int:warning_id>', methods=['DELETE'])
@admin_required
@csrf_protect
def delete_system_warning(warning_id):
    """Delete a system warning."""
    db = get_db()
    db.execute('DELETE FROM system_warnings WHERE id = %s', (warning_id,))
    db.commit()
    return jsonify({'status': 'success', 'message': 'Warning deleted'})


@app.route('/api/admin/model-overrides', methods=['GET'])
@admin_required
def get_model_overrides():
    """Get all model overrides."""
    db = get_db()
    overrides = fetch_model_overrides(db)
    return jsonify({'status': 'success', 'overrides': overrides})


@app.route('/api/admin/model-overrides/<model_id>', methods=['PUT'])
@admin_required
@csrf_protect
def update_model_override(model_id):
    """Update a model override."""
    data = request.get_json()
    is_active = data.get('is_active', True)
    is_visible = data.get('is_visible', True)

    db = get_db()
    db.execute(
        """
        INSERT INTO model_overrides (model_id, is_active, is_visible, updated_at)
        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT(model_id) DO UPDATE SET
            is_active = excluded.is_active,
            is_visible = excluded.is_visible,
            updated_at = CURRENT_TIMESTAMP
        """,
        (model_id, int(bool(is_active)), int(bool(is_visible)))
    )
    db.commit()
    return jsonify({'status': 'success', 'message': f'Model override for {model_id} updated'})


@app.route('/api/admin/model-overrides/<model_id>', methods=['DELETE'])
@admin_required
@csrf_protect
def delete_model_override(model_id):
    """Delete a model override."""
    db = get_db()
    db.execute('DELETE FROM model_overrides WHERE model_id = %s', (model_id,))
    db.commit()
    return jsonify({'status': 'success', 'message': f'Model override for {model_id} deleted'})
