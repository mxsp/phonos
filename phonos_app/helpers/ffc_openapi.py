"""OpenAPI 3.1 description of the FyreFly Cloud API v1 (roadmap task 57), served at /api/cloud/v1/openapi.json and
rendered by the docs page /api/cloud/docs. Keep it in step with routes/api_fyrefly_cloud.py."""
from __future__ import annotations

from typing import Any, Dict

ERROR_CODES = {
    "key_missing": (401, "No key, or not of the form ffc_<id>_<secret>."),
    "key_invalid": (401, "The key is not known."),
    "key_revoked": (401, "The key was revoked."),
    "key_expired": (401, "The key has expired."),
    "key_replaced": (401, "The key was rotated and its grace period is over; use the new key."),
    "ip_not_allowed": (403, "The key may only be used from certain networks."),
    "scope_missing": (403, "The key lacks the scope this call needs (run or read)."),
    "model_not_allowed": (403, "The key may not use this model."),
    "budget_exhausted": (402, "The key's total budget is used up."),
    "monthly_budget_exhausted": (402, "The key's budget for this month is used up (resets on the 1st, UTC)."),
    "account_budget_exhausted": (402, "The account's budget for this month is used up."),
    "rate_limited": (429, "Too many requests per minute; see Retry-After."),
    "too_many_parallel": (429, "Too many requests at the same time for this key; see Retry-After."),
    "pool_off": (503, "The GPU pool is switched off."),
    "model_starting": (503, "A GPU is being rented or the model loaded; retry after Retry-After seconds."),
    "queued": (503, "The model is busy; your request waits in a fair queue (position in the body). Retry with the same X-FFC-Ticket."),
    "model_unavailable": (409, "The model cannot run on the pool (or its last start failed)."),
    "gpu_not_running": (409, "Sent with X-FFC-No-Start: 1 and no GPU runs this model, so none was started."),
    "bad_request": (400, "Something in the request is not valid."),
    "not_found": (404, "Unknown model, request id or path."),
    "upstream_error": (502, "The model container did not answer."),
    "execution_time_exceeded": (504, "The request ran longer than the max execution time (see /account) and was stopped; the GPU time used is charged."),
}

_ERR = {"$ref": "#/components/schemas/Error"}


def _resp(desc: str, schema: Any = None, extra: Dict[str, Any] = None) -> Dict[str, Any]:
    r: Dict[str, Any] = {"description": desc}
    if schema:
        r["content"] = {"application/json": {"schema": schema}}
    if extra:
        r.update(extra)
    return r


def _errors(*codes: int) -> Dict[str, Any]:
    return {str(c): _resp("Error, see error.code", _ERR) for c in codes}


def spec(version: str = "") -> Dict[str, Any]:
    cost_headers = {
        "X-FFC-Request-Id": {"schema": {"type": "string"}, "description": "Request id (also for /result)."},
        "X-FFC-Cost-USD": {"schema": {"type": "string"}, "description": "GPU time of this call × price per GPU hour (with your rate). Billing is by GPU time only; a GPU's start-up and idle time is shared by GPU seconds when it is deleted."},
        "X-FFC-GPU-Seconds": {"schema": {"type": "string"}, "description": "GPU seconds of this request."},
        "X-FFC-Region": {"schema": {"type": "string"}, "description": "Nebius region of the GPU that ran it."},
    }
    model_param = {"name": "model", "in": "path", "required": True, "schema": {"type": "string"}, "example": "boltz2"}
    month_q = [{"name": "from", "in": "query", "schema": {"type": "string", "format": "date"}, "description": "First day (UTC), default the 1st of this month."},
               {"name": "to", "in": "query", "schema": {"type": "string", "format": "date"}, "description": "Last day (UTC), default today."}]
    return {
        "openapi": "3.1.0",
        "info": {"title": "FyreFly Cloud API", "version": f"1 ({version})" if version else "1",
                 "description": "Run Phonos models on on-demand spot GPUs rented by FyreFly. Every call except /hello needs "
                                "`Authorization: Bearer ffc_…`. Billing is by GPU time only (never per job): prices are per GPU hour, "
                                "a call adds the GPU seconds it used, and each GPU's start-up and idle time is shared among "
                                "the keys that used it, by their GPU seconds, when the GPU is deleted."},
        "servers": [{"url": "/api/cloud/v1"}],
        "components": {
            "securitySchemes": {"key": {"type": "http", "scheme": "bearer", "bearerFormat": "ffc_<id>_<secret>"}},
            "schemas": {
                "Error": {"type": "object", "required": ["error"], "properties": {
                    "status": {"const": "error"}, "message": {"type": "string"},
                    "error": {"type": "object", "properties": {
                        "code": {"type": "string", "enum": sorted(ERROR_CODES)}, "message": {"type": "string"}}}}},
                "Usage": {"type": "object", "properties": {
                    "requests": {"type": "integer"}, "gpu_seconds": {"type": "number"},
                    "cost_usd": {"type": "number", "description": "charged (with markup)"}}},
            },
        },
        "security": [{"key": []}],
        "paths": {
            "/hello": {"get": {"summary": "Service check", "security": [], "responses": {"200": _resp("Service info")}}},
            "/account": {"get": {"summary": "This key: limits, spend, scopes", "responses": {"200": _resp("Key and account"), **_errors(401, 403)}}},
            "/models": {"get": {"summary": "Models this key may run, with their state (cold, starting, ready)",
                                "responses": {"200": _resp("Model list"), **_errors(401, 403)}}},
            "/models/{model}": {"get": {"summary": "State of one model; keeps it wanted (rents a GPU if needed)",
                                        "parameters": [model_param], "responses": {"200": _resp("ready or starting"), **_errors(401, 402, 403, 409, 503)}}},
            "/models/{model}/warm": {"post": {"summary": "Start a GPU for this model now", "parameters": [model_param],
                                              "responses": {"200": _resp("ready or starting"), **_errors(401, 402, 403, 409, 503)}}},
            "/models/{model}/hold": {"put": {"summary": "Keep this model's GPU N minutes after its last use (body {\"keep_minutes\": N}, capped by the relay); never starts a GPU", "parameters": [model_param],
                                             "responses": {"200": _resp("Hold set"), **_errors(400, 401, 403)}},
                                     "delete": {"summary": "End the hold", "parameters": [model_param], "responses": {"200": _resp("Released")}}},
            "/models/{model}/price": {"get": {"summary": "Current price per GPU hour and expected cold start",
                                              "parameters": [model_param], "responses": {"200": _resp("Price"), **_errors(401, 403, 404)}}},
            "/run/{model}/{path}": {"post": {
                "summary": "Call the model's own API (same paths as the NVIDIA NIM / Phonos container)",
                "parameters": [model_param, {"name": "path", "in": "path", "required": True, "schema": {"type": "string"}, "example": "biology/mit/boltz2/predict"},
                               {"name": "Idempotency-Key", "in": "header", "schema": {"type": "string", "maxLength": 128},
                                "description": "Same key within 24 h returns the first request's result instead of running again."},
                               {"name": "X-FFC-Client-Tag", "in": "header", "schema": {"type": "string", "maxLength": 64},
                                "description": "Your own label (user, project); shown in /usage?group_by=tag."},
                               {"name": "X-FFC-No-Start", "in": "header", "schema": {"type": "string", "enum": ["1"]},
                                "description": "Use a GPU only if one already runs (or is starting) for this model; never start one."}],
                "responses": {"200": _resp("The model's answer", None, {"headers": cost_headers}),
                              "202": _resp("Still running; poll /result/{id}", None, {"headers": {"X-FFC-Request-Id": cost_headers["X-FFC-Request-Id"]}}),
                              **_errors(400, 401, 402, 403, 409, 413, 429, 502, 503)}}},
            "/result/{id}": {"get": {"summary": "Result of a long request (202 again while it runs)",
                                     "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                                     "responses": {"200": _resp("The model's answer", None, {"headers": cost_headers}), "202": _resp("Still running"), **_errors(401, 404)}}},
            "/usage": {"get": {"summary": "Usage of this key, grouped", "parameters": month_q + [
                {"name": "group_by", "in": "query", "schema": {"type": "string", "enum": ["day", "model", "tag", "kind"]}}],
                "responses": {"200": _resp("Totals and groups"), **_errors(400, 401, 403)}}},
            "/requests": {"get": {"summary": "Latest requests and overhead shares of this key", "parameters": [
                {"name": "limit", "in": "query", "schema": {"type": "integer", "maximum": 500}},
                {"name": "before", "in": "query", "schema": {"type": "number"}, "description": "Unix time; for paging."}],
                "responses": {"200": _resp("Request list"), **_errors(401, 403)}}},
            "/openapi.json": {"get": {"summary": "This description", "security": [], "responses": {"200": _resp("OpenAPI 3.1")}}},
        },
        "x-error-codes": {k: {"http": v[0], "meaning": v[1]} for k, v in ERROR_CODES.items()},
    }
