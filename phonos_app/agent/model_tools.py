"""Custom Models (BYOM), Model Library, and Fleet/Provider tools for Phonos Pandora.

Gives Pandora first-class visibility into:
- User-registered and shared Bring-Your-Own-Model (BYOM) endpoints in ``user_models``,
- The 27+ model Phonos Model Library (catalog, licenses, hardware fit, deploy status,
  container health, logs, and approval-gated admin deploy/lifecycle actions),
- Where every built-in and custom model actually runs (local container, GPU worker,
  LAN server, or NVIDIA cloud) and whether provider API keys are configured.

All database reads use ``ctx.db`` so tools stay safe inside SSE background streams,
subagent threads, and SQLite/PostgreSQL unit tests. Plaintext API keys and upstream
secrets are never returned.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from typing import Any

from . import boundary
from .db import as_dict, as_dicts, jsonable, load_json
from .tools import (
    ToolContext,
    ToolError,
    ToolSpec,
    _file_ref,
    _int,
    _job_artifacts,
    _job_ref,
    _ok,
    _project_id,
    _read_text,
    _require_file,
    _require_job,
    _require_project,
    _schema,
    _text,
)


def _norm_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _safe_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, type(default)):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, type(default)):
                return parsed
        except (TypeError, ValueError):
            pass
    return default


def _ensure_byom(db) -> None:
    try:
        from ..helpers.custom_endpoint_runner import ensure_byom_schema

        ensure_byom_schema(db)
    except Exception:  # noqa: BLE001
        pass


def _lab_json(db, key: str, default: Any) -> Any:
    try:
        from ..helpers.lab_accounts import get_lab_setting

        raw = get_lab_setting(db, key, "")
        return json.loads(raw) if raw else default
    except Exception:  # noqa: BLE001
        return default


def _library_custom_registry(db) -> tuple[dict[str, int], dict[int, str]]:
    """Return ``(catalog_id -> user_model_id, user_model_id -> catalog_id)``."""
    raw = _lab_json(db, "model_custom_ids", {})
    by_cat: dict[str, int] = {}
    by_um: dict[int, str] = {}
    if isinstance(raw, dict):
        for cat_id, info in raw.items():
            if isinstance(info, dict) and info.get("id") is not None:
                try:
                    um_id = int(info["id"])
                    by_cat[str(cat_id)] = um_id
                    by_um[um_id] = str(cat_id)
                except (TypeError, ValueError):
                    continue
    return by_cat, by_um


def effective_custom_cost(db, model_dict: dict) -> int:
    """Actual credit cost for a custom model (always 0 now that credits are disabled)."""
    return 0


def _hydrate_custom_row(row: dict, *, user_id: int, by_um: dict[int, str], db) -> dict:
    from ..helpers.model_location import resolve_custom_run_location

    endpoint_url = str(row.get("worker_endpoint_url") or "").strip()
    endpoint_mode = str(row.get("endpoint_mode") or ("direct_http" if endpoint_url else "webhook_bridge")).strip().lower()
    runs_on = resolve_custom_run_location(endpoint_url, endpoint_mode)
    schema = _safe_json(row.get("input_schema"), [])
    uid = int(row["id"])
    raw_name = str(row.get("model_name") or f"Custom Model #{uid}")
    loc_label = runs_on.get("label") if isinstance(runs_on, dict) else ""
    if loc_label in ("FyreFly Cloud GPU", "FyreFly Cloud CPU") and raw_name.endswith(" (self-hosted)"):
        raw_name = raw_name[:-len(" (self-hosted)")] + f" ({loc_label})"
    desc = str(row.get("model_description") or "")
    lib_id = by_um.get(uid)
    item = {
        "id": uid,
        "agent_model_id": f"user-model-{uid}",
        "model_id": str(row.get("model_id") or ""),
        "user_id": row.get("user_id"),
        "project_id": row.get("project_id"),
        "project_name": row.get("project_name"),
        "model_name": raw_name,
        "model_description": desc,
        "model_type": str(row.get("model_type") or "custom"),
        "is_library_managed": bool(lib_id or "Managed by Server Settings -> Model Library" in desc),
        "input_schema": schema,
        "output_format": str(row.get("output_format") or "json"),
        "credit_cost": int(row.get("credit_cost") or 0),
        "estimated_runtime_seconds": int(row.get("estimated_runtime_seconds") or 60),
        "endpoint_mode": endpoint_mode,
        "runs_on": runs_on,
        "auth_type": str(row.get("auth_type") or "none"),
        "has_endpoint_url": bool(endpoint_url),
        "has_upstream_key": bool(row.get("upstream_api_key_enc")),
        "response_output_path": str(row.get("response_output_path") or ""),
        "upstream_model_name": str(row.get("upstream_model_name") or ""),
        "is_active": bool(row.get("is_active")),
        "is_public": bool(row.get("is_public")),
        "created_at": jsonable(row.get("created_at")),
        "last_used_at": jsonable(row.get("last_used_at")),
        "total_jobs_run": int(row.get("total_jobs_run") or 0),
        "owner_username": row.get("owner_username"),
        "is_owned_by_user": row.get("user_id") == user_id,
        "library_id": by_um.get(uid),
        # Internal fields kept for server-side execution/probing, never exposed in public dicts:
        "_worker_endpoint_url": endpoint_url,
        "_auth_header_name": str(row.get("auth_header_name") or "Authorization"),
        "_upstream_api_key_enc": str(row.get("upstream_api_key_enc") or ""),
        "_custom_headers_json": str(row.get("custom_headers_json") or "{}"),
        "_request_template_json": str(row.get("request_template_json") or ""),
    }
    item["effective_credit_cost"] = effective_custom_cost(db, {**item, "worker_endpoint_url": endpoint_url})
    return item


def public_custom_model(item: dict) -> dict:
    """Return a safe public view of a hydrated custom model (strips secrets and raw URLs)."""
    return {k: v for k, v in item.items() if not k.startswith("_")}


def _runner_row(item: dict) -> dict:
    """Reconstruct the full row shape expected by ``custom_endpoint_runner``."""
    return {
        "id": item["id"],
        "model_id": item["model_id"],
        "user_id": item["user_id"],
        "project_id": item["project_id"],
        "model_name": item["model_name"],
        "model_description": item["model_description"],
        "input_schema": item["input_schema"],
        "output_format": item["output_format"],
        "credit_cost": item["credit_cost"],
        "estimated_runtime_seconds": item["estimated_runtime_seconds"],
        "worker_endpoint_url": item.get("_worker_endpoint_url") or "",
        "endpoint_mode": item["endpoint_mode"],
        "auth_type": item["auth_type"],
        "auth_header_name": item.get("_auth_header_name") or "Authorization",
        "upstream_api_key_enc": item.get("_upstream_api_key_enc") or "",
        "custom_headers_json": item.get("_custom_headers_json") or "{}",
        "request_template_json": item.get("_request_template_json") or "",
        "response_output_path": item["response_output_path"],
        "upstream_model_name": item["upstream_model_name"],
        "is_active": item["is_active"],
        "is_public": item["is_public"],
    }


def accessible_custom_models(
    ctx: ToolContext,
    *,
    project_id: int | None = None,
    include_inactive: bool = False,
) -> list[dict]:
    """Return all BYOM / custom models accessible to ``ctx.user_id`` using ``ctx.db``."""
    _ensure_byom(ctx.db)
    try:
        from ..helpers.model_deploy import sync_managed_custom_model_schemas

        sync_managed_custom_model_schemas(ctx.db)
    except Exception:  # noqa: BLE001
        pass

    _, by_um = _library_custom_registry(ctx.db)
    if ctx.is_admin:
        access_sql = "1=1"
        params: list[Any] = [ctx.user_id]
    else:
        access_sql = "(um.user_id = %s OR um.is_public = true OR (um.project_id IS NOT NULL AND pa.user_id IS NOT NULL))"
        params = [ctx.user_id, ctx.user_id]

    where = [access_sql]
    bound = boundary.bound_project(ctx)
    if bound is not None:
        project_id = bound  # endpoints another project registered belong to that project
    if project_id is not None:
        where.append("(um.project_id = %s OR um.project_id IS NULL)")
        params.append(project_id)
    if not include_inactive:
        where.append("COALESCE(um.is_active, 1) = 1")

    sql = (
        "SELECT DISTINCT um.id, um.model_id, um.user_id, um.project_id, um.model_name, "
        "um.model_description, um.model_type, um.input_schema, um.output_format, "
        "um.credit_cost, um.estimated_runtime_seconds, um.worker_endpoint_url, "
        "um.endpoint_mode, um.auth_type, um.auth_header_name, um.upstream_api_key_enc, "
        "um.custom_headers_json, um.request_template_json, um.response_output_path, "
        "um.upstream_model_name, um.is_active, um.is_public, um.created_at, "
        "um.last_used_at, um.total_jobs_run, u.username AS owner_username, p.name AS project_name "
        "FROM user_models um "
        "LEFT JOIN users u ON um.user_id = u.id "
        "LEFT JOIN projects p ON um.project_id = p.id "
        "LEFT JOIN project_assignments pa ON um.project_id = pa.project_id AND pa.user_id = %s "
        "WHERE " + " AND ".join(where) + " ORDER BY um.created_at DESC LIMIT 200"
    )
    try:
        rows = as_dicts(ctx.db.execute(sql, tuple(params)).fetchall())
    except Exception:  # noqa: BLE001 - user_models may not exist in minimal schemas
        try:
            ctx.db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return []

    from ..helpers.model_location import locality_rank

    items = [_hydrate_custom_row(row, user_id=ctx.user_id, by_um=by_um, db=ctx.db) for row in rows]
    from ..helpers.model_access import custom_id, filter_models, order_rank

    items = filter_models(ctx.db, ctx.user_id, items, custom_id)
    items.sort(key=lambda m: (0 if m["is_active"] else 1, order_rank(m), locality_rank(m),
                              -int(m.get("total_jobs_run") or 0)))
    return items


def resolve_custom_model(ctx: ToolContext, ref: Any, *, include_inactive: bool = True) -> dict | None:
    """Resolve an integer id, ``user-model-<id>``, ``custom-<id>``, 16-char slug,
    Model Library catalog key, or model name against accessible custom models.
    """
    if ref is None or isinstance(ref, bool):
        return None
    raw = str(ref).strip()
    if not raw:
        return None
    items = accessible_custom_models(ctx, include_inactive=include_inactive)
    if not items:
        return None
    by_id = {m["id"]: m for m in items}

    # 1. Numeric / prefixed id (12, user-model-12, user_model_12, custom-12)
    from ..helpers.models import parse_user_model_id

    if raw.isdigit():
        hit = by_id.get(int(raw))
        if hit:
            return hit
    parsed_id = parse_user_model_id(raw)
    if parsed_id is not None and parsed_id in by_id:
        return by_id[parsed_id]

    # 2. Exact slug / library id / name (case-insensitive)
    low = raw.lower()
    for m in items:
        if low in {
            str(m.get("model_id") or "").lower(),
            str(m.get("library_id") or "").lower(),
            str(m.get("model_name") or "").lower(),
            str(m.get("agent_model_id") or "").lower(),
        }:
            return m

    # 3. Loose normalized match (e.g. "omega fold" -> "OmegaFold (self-hosted)")
    loose = _norm_key(raw)
    if not loose:
        return None
    matches = []
    for m in items:
        keys = [
            _norm_key(m.get("library_id")),
            _norm_key(m.get("model_name")),
            _norm_key(re.sub(r"\s*\(self-hosted\)\s*", "", str(m.get("model_name") or ""), flags=re.I)),
        ]
        if loose in {k for k in keys if k}:
            matches.append(m)
    if matches:
        active = [m for m in matches if m.get("is_active")]
        return (active or matches)[0]
    return None


def unknown_custom_model(ctx: ToolContext, ref: Any) -> str:
    items = accessible_custom_models(ctx, include_inactive=True)
    if not items:
        return (
            f"Custom model '{ref}' not found. There are currently no custom BYOM models accessible to your account; "
            "check list_models or list_model_library."
        )
    loose = _norm_key(ref)
    scored = []
    for m in items:
        keys = [_norm_key(m.get("model_name")), _norm_key(m.get("library_id")), _norm_key(m.get("agent_model_id"))]
        best = max((difflib.SequenceMatcher(None, loose, k).ratio() for k in keys if k), default=0.0)
        if loose and any(loose in k or k in loose for k in keys if k):
            best = max(best, 0.85)
        scored.append((best, m))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    close = [f"{m['agent_model_id']} ({m['model_name']})" for score, m in scored[:4] if score >= 0.4]
    if not close:
        close = [f"{m['agent_model_id']} ({m['model_name']})" for m in items[:4]]
    return f"Custom model '{ref}' not found or access denied. Available custom models: {', '.join(close)}."


def resolve_library_model(ref: Any) -> dict | None:
    """Find a Model Library catalog entry by id or name (tolerant of dashes/spaces/case)."""
    from ..helpers import model_catalog as cat

    wanted = _text(ref, 120).lower()
    if not wanted:
        return None
    if wanted in cat.CATALOG_BY_ID:
        return dict(cat.CATALOG_BY_ID[wanted])
    for entry in cat.CATALOG:
        if wanted in {
            str(entry.get("id") or "").lower(),
            str(entry.get("name") or "").lower(),
            *(str(b).lower() for b in (entry.get("builtin_ids") or [])),
        }:
            return dict(entry)
    loose = _norm_key(wanted)
    if not loose:
        return None
    for entry in cat.CATALOG:
        if loose in {_norm_key(entry.get("id")), _norm_key(entry.get("name"))}:
            return dict(entry)
    return None


def unknown_library_model(ref: Any) -> str:
    from ..helpers import model_catalog as cat

    loose = _norm_key(ref)
    scored = []
    for entry in cat.CATALOG:
        keys = [_norm_key(entry.get("id")), _norm_key(entry.get("name"))]
        best = max((difflib.SequenceMatcher(None, loose, k).ratio() for k in keys if k), default=0.0)
        if loose and any(loose in k or k in loose for k in keys if k):
            best = max(best, 0.88)
        scored.append((best, entry))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    close = [f"{e['id']} ({e['name']})" for score, e in scored[:5] if score >= 0.4]
    hint = f" Closest library ids: {', '.join(close)}." if close else ""
    return f"Unknown Model Library entry '{ref}'.{hint} Use list_model_library to browse available models."


def _overrides_map(db) -> dict[str, str]:
    try:
        from ..helpers.model_providers import ensure_provider_schema

        ensure_provider_schema(db)
        rows = as_dicts(db.execute("SELECT model_id, endpoint_url FROM phonos_model_endpoint_overrides").fetchall())
        return {str(r["model_id"]): str(r["endpoint_url"]) for r in rows if r.get("model_id") and r.get("endpoint_url")}
    except Exception:  # noqa: BLE001
        return {}


def _runnable_id_for_library(
    entry: dict,
    *,
    by_cat: dict[str, int],
    active_custom_ids: set[int],
    overrides: dict[str, str],
) -> dict:
    """Tell Pandora exactly how a Model Library entry can be invoked right now (if at all)."""
    from ..helpers.model_deploy import has_live_builtin
    from production.config import Config

    cid = entry["id"]
    um_id = by_cat.get(cid)
    if um_id and um_id in active_custom_ids:
        return {"runnable_now": True, "model_id": f"user-model-{um_id}", "via": "custom_model"}
    if has_live_builtin(entry):
        live_bid = next(
            (
                bid for bid in (entry.get("builtin_ids") or [])
                if (Config.get_model_definition(bid) or {}).get("is_active") is not False
                and not (Config.get_model_definition(bid) or {}).get("retired")
                and bid not in getattr(Config, "UI_HIDDEN_MODEL_IDS", ())
            ),
            entry["builtin_ids"][0],
        )
        self_hosted = any(b in overrides for b in (entry.get("builtin_ids") or []))
        return {
            "runnable_now": True,
            "model_id": live_bid,
            "via": "builtin_self_hosted" if self_hosted else "builtin_default",
        }
    return {"runnable_now": False, "model_id": None, "via": "not_deployed"}


def _probe_library_health(db, model_id: str, deployment: dict | None) -> dict | None:
    if not deployment or deployment.get("status") != "running" or not deployment.get("port"):
        return None
    from ..helpers import model_deploy as dep

    target = dep.get_target(db, deployment.get("target") or "local")
    if not target:
        return None
    addr = target["address"]
    host = f"[{addr}]" if ":" in addr and not addr.startswith("[") else addr
    base = f"http://{host}:{deployment['port']}"
    status, body = dep.probe_status(base, timeout=2.0)
    if status is not None and 200 <= status < 300:
        return {"state": "ready", "device": body.get("device") or deployment.get("device") or ""}
    if status == 503:
        err = str(body.get("error") or "")[:300]
        out: dict[str, Any] = {"state": "error" if err else "loading", "error": err}
        if not err:
            prog = body.get("progress") if isinstance(body.get("progress"), dict) else dep.cache_download_progress(target, model_id)
            if prog:
                out["progress"] = prog
        return out
    return {"state": "down", "error": f"No answer on port {deployment['port']}" if status is None else f"HTTP {status}"}


# ---------------------------------------------------------------------------
# Custom model (BYOM) tools
# ---------------------------------------------------------------------------
def list_custom_models(ctx: ToolContext, args: dict) -> dict:
    """List user-registered and shared BYOM custom endpoints and deployed Model Library models."""
    project_id = _project_id(ctx, args, required=False)
    include_inactive = bool(args.get("include_inactive"))
    query = _text(args.get("query"), 120).lower()
    items = accessible_custom_models(ctx, project_id=project_id, include_inactive=include_inactive)
    if query:
        words = [w for w in re.findall(r"[a-z0-9]+", query) if w]
        filtered = []
        for m in items:
            hay = " ".join([
                str(m.get("model_name") or ""),
                str(m.get("model_description") or ""),
                str(m.get("library_id") or ""),
                str(m.get("endpoint_mode") or ""),
                str(m.get("output_format") or ""),
                str(m.get("agent_model_id") or ""),
            ]).lower()
            if all(w in hay for w in words) or any(w in hay for w in words):
                filtered.append(m)
        items = filtered
    out = [
        {
            "id": m["id"],
            "agent_model_id": m["agent_model_id"],
            "model_id": m["model_id"],
            "name": m["model_name"],
            "description": m["model_description"],
            "endpoint_mode": m["endpoint_mode"],
            "runs_on": m["runs_on"],
            "output_format": m["output_format"],
            "effective_credit_cost": m["effective_credit_cost"],
            "estimated_runtime_seconds": m["estimated_runtime_seconds"],
            "input_schema": m["input_schema"],
            "active": m["is_active"],
            "is_public": m["is_public"],
            "has_endpoint_url": m["has_endpoint_url"],
            "library_id": m["library_id"],
            "total_jobs_run": m["total_jobs_run"],
            "last_used_at": m["last_used_at"],
            "owner_username": m["owner_username"],
            "is_owned_by_user": m["is_owned_by_user"],
        }
        for m in items[:60]
    ]
    return _ok(f"{len(out)} custom/self-hosted model(s) available.", custom_models=out)


def get_custom_model(ctx: ToolContext, args: dict) -> dict:
    """Inspect one custom BYOM or self-hosted Model Library model in detail."""
    ref = args.get("model_id") or args.get("custom_model_id")
    if ref in (None, ""):
        raise ToolError('Parameter "model_id" (or "custom_model_id") is required.')
    item = resolve_custom_model(ctx, ref, include_inactive=True)
    if not item:
        raise ToolError(unknown_custom_model(ctx, ref))

    # Recent jobs run on this custom model within projects the user can read
    from .tools import _access

    access, params = _access(ctx, "p")
    canonical = item["agent_model_id"]
    aliases = [canonical, f"user_model_{item['id']}", f"custom-{item['id']}"]
    if item.get("model_id"):
        aliases.append(item["model_id"])
    placeholders = ", ".join(["%s"] * len(aliases))
    try:
        recent_jobs = [
            jsonable(r) for r in as_dicts(ctx.db.execute(
                f"SELECT j.job_id, j.name, j.status, j.project_id, p.name AS project_name, "
                f"j.execution_time, j.output_file, j.created_at "
                f"FROM jobs j JOIN projects p ON p.id = j.project_id "
                f"WHERE {access} AND j.model IN ({placeholders}) "
                f"ORDER BY j.created_at DESC LIMIT 8",
                (*params, *aliases),
            ).fetchall())
        ]
    except Exception:  # noqa: BLE001
        recent_jobs = []

    pub = public_custom_model(item)
    return _ok(
        f"Custom model {pub['model_name']} ({pub['agent_model_id']}, {pub['endpoint_mode']}, "
        f"{pub['runs_on'].get('label')}, {pub['effective_credit_cost']} credits).",
        model=pub,
        fields=pub["input_schema"],
        recent_jobs=recent_jobs,
    )


def test_custom_model_endpoint(ctx: ToolContext, args: dict) -> dict:
    """Probe reachability or run a dry-run test payload against an accessible custom BYOM endpoint."""
    from ..helpers.custom_endpoint_runner import probe_custom_endpoint

    ref = args.get("model_id") or args.get("custom_model_id")
    if ref in (None, ""):
        raise ToolError('Parameter "model_id" (or "custom_model_id") is required.')
    item = resolve_custom_model(ctx, ref, include_inactive=True)
    if not item:
        raise ToolError(unknown_custom_model(ctx, ref))
    if item["endpoint_mode"] == "webhook_bridge" and not item.get("_worker_endpoint_url"):
        return _ok(
            f"{item['model_name']} uses webhook_bridge (pull worker queue) with no HTTP endpoint URL to probe.",
            model_id=item["agent_model_id"],
            model_name=item["model_name"],
            endpoint_mode="webhook_bridge",
            reachable=None,
            note="Jobs are queued in external_job_queue and picked up by an authenticated wk_ worker.",
        )
    sample = args.get("sample_input") if isinstance(args.get("sample_input"), dict) else None
    result = probe_custom_endpoint(_runner_row(item), sample_input=sample, user_id=ctx.user_id)
    ok = bool(result.get("ok"))
    summary = (
        f"{item['model_name']} endpoint is reachable"
        + (f" ({result.get('latency_ms')} ms, HTTP {result.get('status_code')})." if result.get("latency_ms") is not None else ".")
        if ok else
        f"{item['model_name']} endpoint check failed: {result.get('error') or result.get('detail') or 'unreachable'}"
    )
    return _ok(
        summary,
        model_id=item["agent_model_id"],
        model_name=item["model_name"],
        endpoint_mode=item["endpoint_mode"],
        runs_on=item["runs_on"],
        reachable=ok,
        probe=result,
    )


def get_custom_model_job_result(ctx: ToolContext, args: dict) -> dict:
    """Inspect a custom BYOM or Model Library job's full result, queue status, inputs and output preview."""
    job = _require_job(ctx, _job_ref(ctx, args))
    project = _require_project(ctx, job.get("project_id"))

    queue_row = None
    try:
        queue_row = as_dict(ctx.db.execute(
            "SELECT eq.user_model_id, eq.status AS queue_status, eq.completed_at, "
            "um.model_name, um.output_format, um.endpoint_mode "
            "FROM external_job_queue eq LEFT JOIN user_models um ON um.id = eq.user_model_id "
            "WHERE eq.job_id = %s",
            (job["id"],),
        ).fetchone())
    except Exception:  # noqa: BLE001
        pass

    result_meta = None
    raw_msg = job.get("message")
    if raw_msg:
        try:
            result_meta = json.loads(raw_msg) if isinstance(raw_msg, str) else raw_msg
        except (TypeError, ValueError):
            result_meta = {"message": str(raw_msg)[:2000]}

    input_summary = None
    raw_jd = job.get("job_data")
    if raw_jd:
        decoded = None
        try:
            from encryption_util import decrypt

            data_bytes = raw_jd.encode("utf-8") if isinstance(raw_jd, str) else bytes(raw_jd)
            plain = decrypt(data_bytes)
            if plain:
                decoded = json.loads(plain.decode("utf-8"))
        except Exception:  # noqa: BLE001
            try:
                text_jd = bytes(raw_jd).decode("utf-8", "replace") if isinstance(raw_jd, (bytes, memoryview)) else str(raw_jd)
                decoded = json.loads(text_jd)
            except Exception:  # noqa: BLE001
                decoded = None
        if isinstance(decoded, dict):
            inp = decoded.get("input_data") if isinstance(decoded.get("input_data"), dict) else decoded
            input_summary = {
                k: (f"<{len(v)} chars>" if isinstance(v, str) and len(v) > 300 else v)
                for k, v in list(inp.items())[:25]
            }

    artifacts = _job_artifacts(project, job)
    preview = None
    preview_file = None
    if artifacts:
        try:
            text, truncated = _read_text(artifacts[0]["path"], 8000)
            preview = text
            preview_file = {"name": artifacts[0]["name"], "size": artifacts[0]["size"], "truncated": truncated}
        except ToolError:
            preview = None

    from ..helpers.models import get_supported_model_name

    model_name = (queue_row or {}).get("model_name") or get_supported_model_name(job.get("model"), db=ctx.db)
    return _ok(
        f"Job {job['job_id']} ({model_name}) is {job.get('status')}.",
        job={
            "job_id": job.get("job_id"),
            "name": job.get("name"),
            "model": job.get("model"),
            "model_name": model_name,
            "status": job.get("status"),
            "queue_status": (queue_row or {}).get("queue_status"),
            "execution_time": job.get("execution_time"),
            "output_file": job.get("output_file"),
            "output_file_size": job.get("output_file_size"),
            "created_at": jsonable(job.get("created_at")),
            "updated_at": jsonable(job.get("updated_at")),
        },
        inputs=input_summary,
        result_meta=result_meta,
        artifacts=[{"name": a["name"], "size": a["size"]} for a in artifacts[:20]],
        output_preview=preview,
        output_preview_file=preview_file,
    )


def _match_project_file_by_name(ctx: ToolContext, project_id: int, filename: str) -> dict | None:
    row = as_dict(ctx.db.execute(
        "SELECT id, name, size, path, project_id FROM files "
        "WHERE project_id = %s AND LOWER(name) = LOWER(%s) ORDER BY id DESC LIMIT 1",
        (project_id, filename.strip()),
    ).fetchone())
    return row


def build_custom_model_proposal(ctx: ToolContext, item: dict, args: dict) -> dict:
    """Validate inputs and construct a standard ``confirm_job`` client action for a custom BYOM model."""
    from ..helpers.paths import resolve_file_path

    if not item.get("is_active"):
        raise ToolError(
            f"Custom model '{item['model_name']}' ({item['agent_model_id']}) is currently inactive."
        )
    if item["endpoint_mode"] != "webhook_bridge" and not item.get("has_endpoint_url"):
        raise ToolError(
            f"Custom model '{item['model_name']}' has no endpoint URL configured. "
            "Set a worker_endpoint_url in Custom Models first."
        )

    project = _require_project(ctx, _project_id(ctx, args, required=True))
    schema = [f for f in (item.get("input_schema") or []) if isinstance(f, dict) and f.get("name")]

    raw_inputs = args.get("inputs") if isinstance(args.get("inputs"), dict) else None
    if raw_inputs is None and isinstance(args.get("custom_params"), dict):
        raw_inputs = args.get("custom_params")
    inputs: dict[str, Any] = {str(k): v for k, v in list((raw_inputs or {}).items())[:50]}

    # Map convenient top-level shorthands (sequence, ligand_smiles, smiles, file_id) onto schema fields
    seq_arg = str(args.get("sequence") or "").strip()
    if seq_arg:
        seq_field = next(
            (f["name"] for f in schema if f.get("type") == "sequence" or f["name"] in ("sequence", "prompt")),
            "sequence",
        )
        inputs.setdefault(seq_field, seq_arg)

    lig_arg = _text(args.get("ligand_smiles") or args.get("smiles"), 4000)
    if lig_arg:
        lig_field = next(
            (f["name"] for f in schema if f.get("type") == "smiles" or f["name"] in ("ligand_smiles", "smiles", "ligand")),
            None,
        )
        if lig_field:
            inputs.setdefault(lig_field, lig_arg)

    top_file_id = _file_ref(ctx, args, required=False)
    if top_file_id is not None:
        file_fields = [f["name"] for f in schema if f.get("type") == "file"]
        if len(file_fields) == 1 and file_fields[0] not in inputs:
            inputs[file_fields[0]] = top_file_id
        elif file_fields and file_fields[0] not in inputs:
            inputs[file_fields[0]] = top_file_id

    # Fill schema defaults and validate file fields & required parameters
    used_files: list[dict] = []
    seen_file_ids: set[int] = set()
    missing: list[str] = []
    for field in schema:
        fname = field["name"]
        ftype = str(field.get("type") or "text").lower()
        val = inputs.get(fname)
        if val in (None, ""):
            if field.get("default") is not None and field.get("default") != "":
                inputs[fname] = field["default"]
                val = inputs[fname]
            elif field.get("required"):
                label = field.get("label") or fname
                missing.append(f"{fname} ({label}, type={ftype})")
                continue
        if ftype == "file" and val not in (None, ""):
            fid = None
            try:
                fid = int(val)
            except (TypeError, ValueError):
                matched = _match_project_file_by_name(ctx, project["id"], str(val))
                if matched:
                    fid = int(matched["id"])
                    inputs[fname] = fid
            if fid is None:
                raise ToolError(
                    f"Field '{fname}' expects an integer project file_id (got {val!r}). "
                    "Use list_files to find a project file_id, or ws_import_job_output / database_import first."
                )
            frow = _require_file(ctx, fid)
            if int(frow["project_id"]) != int(project["id"]):
                raise ToolError(
                    f"File #{fid} ('{frow.get('name')}') belongs to another project; "
                    f"choose a file inside project #{project['id']} ('{project['name']}')."
                )
            resolved_path = resolve_file_path(frow.get("path") or "") or frow.get("path")
            if not resolved_path or not os.path.isfile(resolved_path):
                raise ToolError(f"File #{fid} ('{frow.get('name')}') is not available on disk.")
            exts = [str(e).lower() for e in (field.get("extensions") or []) if e]
            fext = os.path.splitext(str(frow.get("name") or ""))[1].lower()
            if exts and fext and fext not in exts:
                raise ToolError(
                    f"Field '{fname}' expects {', '.join(exts)} file(s), got '{frow.get('name')}' ({fext})."
                )
            if fid not in seen_file_ids:
                seen_file_ids.add(fid)
                used_files.append({
                    "id": fid,
                    "name": frow.get("name"),
                    "size": frow.get("size"),
                    "role": fname,
                })
        elif ftype == "select" and val not in (None, ""):
            opts = [
                o.get("value") if isinstance(o, dict) else o
                for o in (field.get("options") or [])
            ]
            if opts and str(val) not in {str(o) for o in opts}:
                raise ToolError(f"Field '{fname}' must be one of {opts} (got {val!r}).")

    if missing:
        raise ToolError(
            f"Missing required input field(s) for {item['model_name']}: " + ", ".join(missing) + "."
        )

    cost = effective_custom_cost(ctx.db, {**item, "worker_endpoint_url": item.get("_worker_endpoint_url") or ""})
    urow = as_dict(ctx.db.execute("SELECT credits FROM users WHERE id = %s", (ctx.user_id,)).fetchone()) or {}
    credits = int(urow.get("credits") or 0)

    # Check duplicates
    canonical_model = item["agent_model_id"]
    duplicates = []
    try:
        rows = as_dicts(ctx.db.execute(
            "SELECT job_id, name, status, created_at FROM jobs "
            "WHERE project_id = %s AND model = %s AND creator_id = %s "
            "ORDER BY created_at DESC LIMIT 10",
            (project["id"], canonical_model, ctx.user_id),
        ).fetchall())
        for r in rows:
            if str(r.get("status") or "").lower() in ("queued", "pending", "running", "processing"):
                duplicates.append({
                    "job_id": r.get("job_id"),
                    "name": r.get("name"),
                    "status": r.get("status"),
                    "created_at": jsonable(r.get("created_at")),
                })
            if len(duplicates) >= 3:
                break
    except Exception:  # noqa: BLE001
        duplicates = []

    name = _text(args.get("name"), 120) or f"{item['model_name']} run"
    seq_preview = str(inputs.get("sequence") or inputs.get("prompt") or "")
    draft: dict[str, Any] = {
        "model": canonical_model,
        "project_id": project["id"],
        "name": name,
        "sequence": seq_preview,
        "custom_params": inputs,
    }
    if len(used_files) == 1:
        draft["file_id"] = used_files[0]["id"]

    # Build clear human summary of inputs
    parts = []
    if seq_preview:
        parts.append(f"{len(seq_preview)} chars sequence")
    if used_files:
        parts.append(", ".join(f["name"] or f"file #{f['id']}" for f in used_files))
    other_keys = [
        f"{k}={str(v)[:32]}"
        for k, v in inputs.items()
        if k not in ("sequence", "prompt") and not any(f["role"] == k for f in used_files) and v not in (None, "")
    ]
    if other_keys:
        parts.append(", ".join(other_keys[:4]))
    input_summary = "; ".join(parts) or f"{len(inputs)} parameter(s)"

    action: dict[str, Any] = {
        "type": "confirm_job",
        "draft": draft,
        "model_name": item["model_name"],
        "project_name": project["name"],
        "cost": cost,
        "credits": credits,
        "input_summary": input_summary,
        "files": used_files,
        "duplicates": duplicates,
        "runs_on": item["runs_on"],
        "is_custom": True,
    }
    if duplicates:
        action["warning"] = "A job on this custom model is already running or queued in this project. Confirm only if you want another run."
    from . import autonomy

    if ctx.chat_id and not duplicates and autonomy.may_auto_submit(ctx, canonical_model, inputs, item["runs_on"]):
        from . import jobtokens

        action["auto"] = True
        action["auto_token"] = jobtokens.issue(ctx.user_id, ctx.chat_id, draft)

    loc_label = (item.get("runs_on") or {}).get("label") or item["endpoint_mode"]
    summary = (
        f"Ready to run {item['model_name']} ({loc_label}) with {input_summary} "
        f"in \"{project['name']}\" for {cost} credits. "
        + ("Auto-run is enabled; the job will be submitted now." if action.get("auto") else "The user must confirm.")
    )
    return _ok(
        summary,
        client_action=action,
        draft=draft,
        cost=cost,
        credits=credits,
        files=used_files,
        duplicates=duplicates,
        runs_on=item["runs_on"],
    )


def propose_custom_model_job(ctx: ToolContext, args: dict) -> dict:
    """Prepare a user-confirmed run against a custom BYOM or self-hosted Model Library endpoint."""
    ref = args.get("custom_model_id") if args.get("custom_model_id") not in (None, "") else args.get("model_id")
    if ref in (None, ""):
        raise ToolError('Parameter "custom_model_id" (id, user-model-<id>, slug, library id or name) is required.')
    item = resolve_custom_model(ctx, ref, include_inactive=True)
    if not item:
        raise ToolError(unknown_custom_model(ctx, ref))
    return build_custom_model_proposal(ctx, item, args)


# ---------------------------------------------------------------------------
# Model Library & Fleet/Provider tools
# ---------------------------------------------------------------------------
def list_model_library(ctx: ToolContext, args: dict) -> dict:
    """Browse the Phonos Model Library (open-source self-hosted bio-AI models)."""
    from ..helpers import model_catalog as cat
    from ..helpers import model_deploy as dep

    category = _text(args.get("category"), 40).lower()
    query = _text(args.get("query"), 120).lower()
    deployed_only = bool(args.get("deployed_only"))
    deployable_only = bool(args.get("deployable_only"))
    commercial_only = bool(args.get("commercial_only"))

    deployments = dep.list_deployments(ctx.db)
    overrides = _overrides_map(ctx.db)
    by_cat, _ = _library_custom_registry(ctx.db)
    active_customs = {m["id"] for m in accessible_custom_models(ctx, include_inactive=False)}
    active_jobs = {j["model_id"]: j for j in dep.list_active_jobs()}

    words = [w for w in re.findall(r"[a-z0-9]+", query) if w]
    rows = []
    for entry in cat.public_catalog():
        if category and str(entry.get("category") or "").lower() != category:
            continue
        if deployable_only and not entry.get("deployable"):
            continue
        if commercial_only and str(entry.get("commercial_use") or "") != "yes":
            continue
        dep_rec = deployments.get(entry["id"])
        is_deployed = bool(dep_rec and dep_rec.get("status") not in ("failed", "missing"))
        if deployed_only and not is_deployed:
            continue
        if words:
            hay = " ".join([
                str(entry.get("id") or ""),
                str(entry.get("name") or ""),
                str(entry.get("task") or ""),
                str(entry.get("category") or ""),
                str(entry.get("status_note") or ""),
            ]).lower()
            if not any(w in hay for w in words):
                continue
        runnable = _runnable_id_for_library(
            entry, by_cat=by_cat, active_custom_ids=active_customs, overrides=overrides,
        )
        spec = cat.RUN_SPECS.get(entry["id"]) or {}
        job = active_jobs.get(entry["id"])
        rows.append({
            "id": entry["id"],
            "name": entry["name"],
            "category": entry.get("category"),
            "task": entry.get("task"),
            "deployable": bool(entry.get("deployable")),
            "deployed": is_deployed,
            "deployment_status": (dep_rec or {}).get("status"),
            "active_deploy_job": (
                {"job_id": job["id"], "step": job.get("step"), "percent": job.get("percent")}
                if job else None
            ),
            "runnable_now": runnable["runnable_now"],
            "runnable_as": runnable["model_id"],
            "runnable_via": runnable["via"],
            "builtin_ids": entry.get("builtin_ids") or [],
            "output_format": spec.get("output"),
            "gpu": entry.get("gpu"),
            "min_vram_gb": entry.get("min_vram_gb"),
            "min_ram_gb": entry.get("min_ram_gb"),
            "disk_gb": entry.get("disk_gb"),
            "license": entry.get("license"),
            "commercial_use": entry.get("commercial_use"),
            "requires_acceptance": bool(entry.get("requires_acceptance")),
            "hf_gated": bool(entry.get("hf_gated")),
            "status_note": entry.get("status_note"),
        })

    deployed_cnt = sum(1 for r in rows if r["deployed"])
    return _ok(
        f"{len(rows)} Model Library model(s) ({deployed_cnt} deployed).",
        categories=cat.CATEGORIES,
        models=rows,
    )


def get_library_model(ctx: ToolContext, args: dict) -> dict:
    """Read full details for one Model Library model: schema, license, hardware fit, deploy status and live health."""
    from ..helpers import model_catalog as cat
    from ..helpers import model_deploy as dep
    from ..helpers import model_licenses as lic

    ref = args.get("model_id")
    if not ref:
        raise ToolError('Parameter "model_id" is required.')
    entry = resolve_library_model(ref)
    if not entry:
        raise ToolError(unknown_library_model(ref))

    deployments = dep.list_deployments(ctx.db)
    dep_rec = deployments.get(entry["id"])
    overrides = _overrides_map(ctx.db)
    by_cat, _ = _library_custom_registry(ctx.db)
    active_customs = {m["id"] for m in accessible_custom_models(ctx, include_inactive=False)}
    runnable = _runnable_id_for_library(
        entry, by_cat=by_cat, active_custom_ids=active_customs, overrides=overrides,
    )
    accepted = lic.acceptances(ctx.db).get(entry["id"])
    spec = cat.RUN_SPECS.get(entry["id"]) or {}
    active_job_id = dep.active_job_for(entry["id"])
    active_job = dep.get_job(active_job_id) if active_job_id else None
    if active_job:
        active_job = {k: v for k, v in active_job.items() if k != "log"} | {"log_tail": (active_job.get("log") or [])[-12:]}

    check_health = args.get("check_health", True) is not False
    health = _probe_library_health(ctx.db, entry["id"], dep_rec) if (check_health and dep_rec) else None

    fit = None
    if ctx.is_admin or args.get("include_hardware"):
        try:
            hw = cat.detect_local_hardware()
            fit = cat.fit_for(entry, hw)
        except Exception:  # noqa: BLE001
            fit = None

    dep_public = None
    if dep_rec:
        dep_public = {
            "status": dep_rec.get("status"),
            "device": dep_rec.get("device"),
            "target": dep_rec.get("target"),
            "port": dep_rec.get("port") if ctx.is_admin else None,
            "error": dep_rec.get("error") or "",
            "updated_at": dep_rec.get("updated_at"),
        }

    return _ok(
        f"Model Library: {entry['name']} ({entry['id']}) — "
        + (f"deployed ({dep_rec.get('status')})" if dep_rec else ("deployable" if entry.get("deployable") else "catalog-only"))
        + (f", runnable as {runnable['model_id']}." if runnable["runnable_now"] else "."),
        model={
            "id": entry["id"],
            "name": entry["name"],
            "category": entry.get("category"),
            "task": entry.get("task"),
            "deployable": bool(entry.get("deployable")),
            "builtin_ids": entry.get("builtin_ids") or [],
            "gpu": entry.get("gpu"),
            "min_vram_gb": entry.get("min_vram_gb"),
            "min_ram_gb": entry.get("min_ram_gb"),
            "disk_gb": entry.get("disk_gb"),
            "cpu_note": entry.get("cpu_note"),
            "weights": entry.get("weights"),
            "code": entry.get("code"),
            "hf_url": entry.get("hf_url"),
            "hf_gated": entry.get("hf_gated"),
            "status_note": entry.get("status_note"),
        },
        runnable=runnable,
        input_schema=spec.get("schema") or [],
        output_format=spec.get("output"),
        deploy_options=entry.get("options") or [],
        license={
            "summary": entry.get("license"),
            "code": entry.get("license_code"),
            "weights": entry.get("license_weights"),
            "commercial_use": entry.get("commercial_use"),
            "requires_acceptance": bool(entry.get("requires_acceptance")),
            "accepted": bool(accepted),
            "terms_url": entry.get("terms_url"),
            "citation": entry.get("citation"),
            "notes": entry.get("notes"),
        },
        fit_local=fit,
        deployment=dep_public,
        health=health,
        active_deploy_job=active_job,
    )


def check_model_providers(ctx: ToolContext, args: dict) -> dict:
    """Report provider API key readiness and where every built-in and custom model runs."""
    from production.config import Config
    from ..helpers import model_catalog as cat
    from ..helpers import model_deploy as dep
    from ..helpers import model_location as loc
    from ..helpers import model_providers as mp
    from ..helpers.worker_runtime import apply_runtime_status_to_models

    providers = []
    try:
        for p in mp.list_providers_public(ctx.db, user_id=ctx.user_id):
            status = mp.provider_key_status(ctx.db, p["id"], user_id=ctx.user_id)
            providers.append({
                "id": p["id"],
                "label": p["label"],
                "category": p["category"],
                "has_key": bool(p.get("has_key")),
                "key_source": p.get("key_source") or "none",
                "key_hint": p.get("key_hint") or status.get("key_hint") or "",
                "working": status.get("working"),
                "key_status": status.get("status"),
                "last_test": p.get("last_test") or {},
            })
    except Exception:  # noqa: BLE001
        pass

    overrides = _overrides_map(ctx.db)
    nim_base = ""
    try:
        row = as_dict(ctx.db.execute(
            "SELECT base_url FROM phonos_model_providers WHERE provider_id = %s", ("nvidia-nim",)
        ).fetchone())
        nim_base = str((row or {}).get("base_url") or "").strip().rstrip("/")
    except Exception:  # noqa: BLE001
        pass

    builtin_models = [dict(m) for m in Config.SUPPORTED_MODELS if m.get("id") and not m.get("retired")]
    try:
        builtin_models = apply_runtime_status_to_models(builtin_models)
    except Exception:  # noqa: BLE001
        pass

    deployments = dep.list_deployments(ctx.db)
    table = loc.endpoint_table(builtin_models, cat.CATALOG, deployments, overrides=overrides, base=nim_base)
    rows = []
    for r in table.get("rows") or []:
        entry = {
            "id": r["id"],
            "name": r["name"],
            "active": r["active"],
            "workers": r["workers"],
            "location": (r.get("location") or {}).get("label"),
            "location_kind": (r.get("location") or {}).get("kind"),
            "data_leaves": bool((r.get("location") or {}).get("data_leaves")),
            "needs_nvidia_key": bool(r.get("needs_key")),
            "library_deployed": bool((r.get("library") or {}).get("deployed")),
        }
        if ctx.is_admin and r.get("display"):
            entry["host"] = r["display"].get("origin")
            entry["source"] = r.get("source")
        rows.append(entry)

    custom_count = len(accessible_custom_models(ctx, include_inactive=False))
    nvidia_ready = any(p["id"] == "nvidia-nim" and p["has_key"] for p in providers)
    deployed_ids = [mid for mid, d in deployments.items() if d.get("status") == "running"]
    return _ok(
        f"NVIDIA NIM key: {'configured' if nvidia_ready else 'missing'}; "
        f"{len(deployed_ids)} self-hosted library deployment(s); {custom_count} active custom model(s).",
        nvidia_key_configured=nvidia_ready,
        providers=providers,
        routing_summary=table.get("summary") or {},
        builtin_models=rows,
        deployed_library_ids=deployed_ids,
        active_custom_model_count=custom_count,
    )


def get_model_deploy_status(ctx: ToolContext, args: dict) -> dict:
    """Inspect Model Library deployments, live health, active downloads/builds, and (for admins) local hardware."""
    from ..helpers import model_catalog as cat
    from ..helpers import model_deploy as dep

    deployments = dep.list_deployments(ctx.db)
    active_jobs = dep.list_active_jobs()
    targets = dep.list_targets(ctx.db)

    dep_list = []
    for mid, rec in sorted(deployments.items()):
        entry = cat.CATALOG_BY_ID.get(mid) or {}
        health = _probe_library_health(ctx.db, mid, rec) if args.get("check_health", True) is not False else None
        dep_list.append({
            "model_id": mid,
            "name": entry.get("name") or mid,
            "status": rec.get("status"),
            "device": rec.get("device"),
            "target": rec.get("target"),
            "port": rec.get("port") if ctx.is_admin else None,
            "error": rec.get("error") or "",
            "health": health,
            "updated_at": rec.get("updated_at"),
        })

    hw = None
    if ctx.is_admin:
        try:
            hw = cat.detect_local_hardware()
        except Exception:  # noqa: BLE001
            hw = None

    return _ok(
        f"{len(dep_list)} Model Library deployment(s), {len(active_jobs)} active deploy job(s).",
        deployments=dep_list,
        active_jobs=active_jobs,
        targets=[{"id": t["id"], "name": t["name"]} for t in targets],
        hardware=hw,
    )


def get_library_model_logs(ctx: ToolContext, args: dict) -> dict:
    """Read recent logs of a Model Library deploy job or running container (administrators only)."""
    from ..helpers import model_deploy as dep

    ref = args.get("model_id")
    job_id = _text(args.get("deploy_job_id"), 64)
    if job_id:
        job = dep.get_job(job_id)
        if not job:
            raise ToolError(f"Deploy job '{job_id}' not found (the server may have restarted).")
        return _ok(
            f"Deploy job {job_id} ({job.get('model_id')}): {job.get('state')} — {job.get('step')}.",
            deploy_job={k: v for k, v in job.items() if k != "log"},
            logs="\n".join((job.get("log") or [])[-120:]),
        )
    if not ref:
        raise ToolError('Pass "model_id" or "deploy_job_id".')
    entry = resolve_library_model(ref)
    if not entry:
        raise ToolError(unknown_library_model(ref))
    active_jid = dep.active_job_for(entry["id"])
    if active_jid:
        job = dep.get_job(active_jid) or {}
        return _ok(
            f"Active deploy job {active_jid} for {entry['name']}: {job.get('step')}.",
            deploy_job={k: v for k, v in job.items() if k != "log"},
            logs="\n".join((job.get("log") or [])[-120:]),
        )
    try:
        logs = dep.container_action(ctx.db, entry["id"], "logs")
    except (ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc
    return _ok(f"Container logs for {entry['name']}.", model_id=entry["id"], logs=logs[-16000:])


def deploy_library_model(ctx: ToolContext, args: dict) -> dict:
    """Build and start a self-hosted Model Library container (admin-only, approval-gated)."""
    from flask import current_app
    from ..helpers import model_deploy as dep
    from ..helpers import model_licenses as lic

    ref = args.get("model_id")
    if not ref:
        raise ToolError('Parameter "model_id" is required.')
    entry = resolve_library_model(ref)
    if not entry:
        raise ToolError(unknown_library_model(ref))
    if not entry.get("deployable"):
        raise ToolError(
            f"{entry['name']} is not auto-deployable ({entry.get('status_note') or 'catalog-only'}). "
            "Use Server Settings → Containers or connect an existing server."
        )
    username = str((ctx.user or {}).get("username") or (ctx.extras or {}).get("username") or "")
    try:
        lic.require_acceptance(ctx.db, entry, bool(args.get("accept_license")), ctx.user_id, username)
    except lic.LicenseNotAccepted as exc:
        raise ToolError(
            f"{entry['name']} requires accepting its upstream license terms before deploying "
            f"({entry.get('license')}; terms: {entry.get('terms_url') or 'see model card'}). "
            "Explain the terms to the administrator and re-run with accept_license=true once they agree."
        ) from exc

    target_id = _text(args.get("target"), 60) or "local"
    expose_lan = bool(args.get("expose_lan"))
    gpu_raw = args.get("use_gpu")
    use_gpu = None if gpu_raw in (None, "", "auto") else bool(gpu_raw)
    port = _int(args.get("port"), default=None)
    options = args.get("options") if isinstance(args.get("options"), dict) else None

    try:
        app_obj = current_app._get_current_object()
        job_id = dep.start_deploy(
            app_obj, ctx.db, entry["id"], target_id,
            expose_lan=expose_lan, use_gpu=use_gpu, port=port,
            actor_id=ctx.user_id, options=options,
        )
    except (ValueError, KeyError) as exc:
        raise ToolError(str(exc)) from exc

    return _ok(
        f"Started deployment of {entry['name']} (deploy_job_id={job_id}) on target '{target_id}'. "
        "Track progress with get_model_deploy_status or get_library_model_logs.",
        model_id=entry["id"],
        model_name=entry["name"],
        deploy_job_id=job_id,
        target=target_id,
    )


def manage_library_model(ctx: ToolContext, args: dict) -> dict:
    """Start, stop, restart or remove a deployed Model Library container (admin-only, approval-gated)."""
    from ..helpers import model_deploy as dep

    ref = args.get("model_id")
    action = _text(args.get("action"), 20).lower()
    if not ref:
        raise ToolError('Parameter "model_id" is required.')
    if action not in ("start", "stop", "restart", "remove"):
        raise ToolError('Parameter "action" must be one of: start, stop, restart, remove.')
    entry = resolve_library_model(ref)
    if not entry:
        raise ToolError(unknown_library_model(ref))
    try:
        detail = dep.container_action(ctx.db, entry["id"], action, keep_cache=bool(args.get("keep_cache")))
    except (ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc
    return _ok(
        f"{action.capitalize()} on {entry['name']}: {detail}",
        model_id=entry["id"],
        action=action,
        detail=detail,
    )


# ---------------------------------------------------------------------------
# Tool catalog entries
# ---------------------------------------------------------------------------
MODEL_LIBRARY_SPECS: list[ToolSpec] = [
    ToolSpec(
        "list_custom_models",
        "List accessible Bring-Your-Own-Model (BYOM) custom endpoints and deployed Model Library self-hosted models, "
        "including their agent_model_id (user-model-<id>), run location, credit cost, and input schemas.",
        _schema({
            "project_id": {"type": "integer", "description": "Optional project id filter."},
            "query": {"type": "string", "description": "Optional keyword filter across name, description, mode or format."},
            "include_inactive": {"type": "boolean", "description": "Include inactive custom models (default false)."},
        }),
        list_custom_models,
        "Models",
    ),
    ToolSpec(
        "get_custom_model",
        "Inspect one custom BYOM or self-hosted Model Library model: full input schema, protocol, run location, "
        "effective credit cost, and recent jobs. Accepts numeric id, user-model-<id>, 16-char slug, library id or name.",
        _schema({
            "model_id": {"type": "string", "description": "Custom model id, user-model-<id>, slug, library key or name."},
        }, ["model_id"]),
        get_custom_model,
        "Models",
    ),
    ToolSpec(
        "test_custom_model_endpoint",
        "Check whether an accessible custom BYOM endpoint is reachable right now, or run a small sample_input dry-run "
        "to verify response format and latency before proposing a job.",
        _schema({
            "model_id": {"type": "string", "description": "Custom model id, user-model-<id>, slug, library key or name."},
            "sample_input": {"type": "object", "description": "Optional small JSON input to run a live probe."},
        }, ["model_id"]),
        test_custom_model_endpoint,
        "Models",
    ),
    ToolSpec(
        "get_custom_model_job_result",
        "Inspect a custom BYOM or self-hosted Model Library job's full result: queue status, submitted inputs, "
        "metadata JSON, output files and text preview.",
        _schema({"job_id": {"type": "string", "description": "Job id; defaults to the open job."}}),
        get_custom_model_job_result,
        "Jobs",
    ),
    ToolSpec(
        "propose_custom_model_job",
        "Prepare a UI confirmation card for a custom BYOM or deployed Model Library self-hosted model. "
        "Prefer run_model / run_models (which validate and submit directly and return a job_id for wait_for_job) "
        "when running inside an agent workflow; use propose_custom_model_job only when you want a UI draft card.",
        _schema({
            "custom_model_id": {"type": "string", "description": "Custom model id, user-model-<id>, slug, library id or name."},
            "project_id": {"type": "integer", "description": "Project id; defaults to the open project."},
            "name": {"type": "string", "description": "Descriptive job name."},
            "inputs": {"type": "object", "description": "Key-value map matching the model's input_schema."},
            "sequence": {"type": "string", "description": "Optional shorthand mapped onto the sequence/prompt field."},
            "ligand_smiles": {"type": "string", "description": "Optional shorthand mapped onto the smiles/ligand field."},
            "file_id": {"type": "integer", "description": "Optional shorthand mapped onto a file input field."},
        }, ["custom_model_id"]),
        propose_custom_model_job,
        "Run",
        action=True,
    ),
    ToolSpec(
        "list_model_library",
        "Browse the Phonos Model Library (27+ open-source bio-AI models: ESMFold, Boltz-2, Chai-1, OmegaFold, "
        "AlphaFold2/3, LigandMPNN, ProteinMPNN, RFdiffusion, ProtGPT2, DiffDock, GNINA, P2Rank, Foldseek, ESM-2, "
        "ProtT5, ProstT5, ChemBERTa-2, Evo 2, DNABERT-2, Nucleotide Transformer). Shows deploy status, licenses, "
        "GPU/VRAM needs, and the exact runnable_as id.",
        _schema({
            "category": {
                "type": "string",
                "enum": ["structure", "complex", "design", "docking", "molecules", "genomics", "embeddings"],
            },
            "query": {"type": "string", "description": "Keyword search across id, name and task."},
            "deployed_only": {"type": "boolean"},
            "deployable_only": {"type": "boolean"},
            "commercial_only": {"type": "boolean"},
        }),
        list_model_library,
        "Models",
    ),
    ToolSpec(
        "get_library_model",
        "Read detailed info for one Model Library entry: input schema, deploy options, code/weights licenses, "
        "commercial-use status, hardware fit, deployment status, live container health, and runnable_as id.",
        _schema({
            "model_id": {"type": "string", "description": "Library model id or name, e.g. omegafold, chai1, p2rank, boltz2."},
            "check_health": {"type": "boolean", "description": "Probe live container /v1/health/ready if deployed (default true)."},
        }, ["model_id"]),
        get_library_model,
        "Models",
    ),
    ToolSpec(
        "check_model_providers",
        "Check bio-model provider API key readiness (NVIDIA NIM, Hugging Face, Wolfram, IBM) and see where every "
        "built-in model actually runs (local container, GPU worker, LAN, or NVIDIA cloud).",
        _schema(),
        check_model_providers,
        "Models",
    ),
    ToolSpec(
        "get_model_deploy_status",
        "Inspect all Model Library deployments, live container health (ready/loading/error/down), active build/download "
        "jobs with progress, deploy targets, and (for admins) local GPU/RAM/Docker hardware.",
        _schema({
            "check_health": {"type": "boolean", "description": "Probe live /v1/health/ready for running deployments (default true)."},
        }),
        get_model_deploy_status,
        "Models",
    ),
    ToolSpec(
        "get_library_model_logs",
        "Read recent build or container logs for a Model Library model or active deploy_job_id (administrators only).",
        _schema({
            "model_id": {"type": "string", "description": "Model Library id, e.g. boltz2 or omegafold."},
            "deploy_job_id": {"type": "string", "description": "Optional deploy job id returned by deploy_library_model."},
        }),
        get_library_model_logs,
        "Models",
        admin_only=True,
    ),
    ToolSpec(
        "deploy_library_model",
        "Build and start a self-hosted Model Library Docker container (administrators only, requires approval). "
        "Check get_library_model first for GPU/VRAM fit and license acceptance requirements.",
        _schema({
            "model_id": {"type": "string", "description": "Deployable Model Library id, e.g. p2rank, ligandmpnn, omegafold."},
            "target": {"type": "string", "description": "Deploy target id (default 'local')."},
            "use_gpu": {"type": "boolean", "description": "Force GPU (true) or CPU (false); omit for auto."},
            "port": {"type": "integer", "description": "Optional host port override (1024-65535)."},
            "expose_lan": {"type": "boolean", "description": "Bind to 0.0.0.0 instead of 127.0.0.1."},
            "options": {"type": "object", "description": "Optional model-specific deploy options from get_library_model."},
            "accept_license": {"type": "boolean", "description": "Set true only after informing the admin of gated license terms."},
        }, ["model_id"]),
        deploy_library_model,
        "Models",
        admin_only=True,
        approval=True,
        mutates=True,
    ),
    ToolSpec(
        "manage_library_model",
        "Start, stop, restart or remove a deployed Model Library container (administrators only, requires approval).",
        _schema({
            "model_id": {"type": "string"},
            "action": {"type": "string", "enum": ["start", "stop", "restart", "remove"]},
            "keep_cache": {"type": "boolean", "description": "For action='remove', keep downloaded weights volume."},
        }, ["model_id", "action"]),
        manage_library_model,
        "Models",
        admin_only=True,
        approval=True,
        mutates=True,
    ),
]
