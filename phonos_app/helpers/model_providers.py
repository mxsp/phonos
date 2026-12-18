"""Unified Encrypted API Key & Model Endpoint Provider Manager.

Provides Gimel-grade encrypted storage (via ``data_crypto``) for bio-model and AI
provider keys with clear precedence:
  1. Per-user BYOK override (when ``user_id`` has stored their own key)
  2. Environment variable (``NVIDIA_API_KEY``, ``HUGGINGFACE_API_KEY``, etc.)
  3. Instance-wide database key configured by an Administrator in the UI

Plaintext keys are NEVER returned by public/UI helper functions.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from production.vault_crypto import (  # noqa: F401 - re-exported for callers
    is_sealed,
    open_secret,
    read_instance_key_standalone,
    seal_secret,
)

from . import data_crypto
from .database import get_db

logger = logging.getLogger(__name__)

SEAL_LABEL = "phonos.model_provider_key"

BIO_PROVIDER_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "nvidia-nim",
        "label": "NVIDIA NIM / BioNeMo",
        "category": "bio_cloud",
        "base_url": "https://health.api.nvidia.com/v1",
        "test_url": "https://api.nvcf.nvidia.com/v2/nvcf/functions",
        "env_var": "NVIDIA_API_KEY",
        "key_label": "NVIDIA API Key",
        "key_placeholder": "nvapi-...",
        "url_label": "NVIDIA NIM Base URL",
        "auth_type": "bearer",
        "keyless": False,
        "key_url": "https://build.nvidia.com/",
        "docs_url": "https://docs.nvidia.com/nim/bionemo/",
        "description": "Powers Boltz-2, OpenFold3, DiffDock, RFdiffusion, ProteinMPNN, Evo 2, GenMol & MolMIM.",
    },
    {
        "id": "alphagenome",
        "label": "Google DeepMind AlphaGenome API",
        "category": "bio_cloud",
        "base_url": "https://gdmscience.googleapis.com",
        "test_url": "https://gdmscience.googleapis.com",
        "env_var": "ALPHAGENOME_API_KEY",
        "key_label": "AlphaGenome API Key",
        "key_placeholder": "Enter Google DeepMind AlphaGenome API key",
        "url_label": "AlphaGenome API Endpoint",
        "auth_type": "alphagenome",
        "keyless": False,
        "key_url": "https://deepmind.google.com/science/alphagenome",
        "docs_url": "https://www.alphagenomedocs.com/",
        "terms_url": "https://deepmind.google.com/science/alphagenome/model-terms",
        "description": "Powers hosted AlphaGenome regulatory genomics predictions (up to 1 Mb DNA, variant effects, RNA-seq, splicing, ATAC, CAGE, contact maps). Non-commercial research use only.",
    },
    {
        "id": "wolfram",
        "label": "Wolfram Engine / Cloud",
        "category": "compute",
        "base_url": "http://localhost:5100",
        "test_url": "http://localhost:5100/health",
        "env_var": "WOLFRAM_LICENSE",
        "key_label": "Wolfram License / API Key",
        "key_placeholder": "Enter Wolfram license or API key",
        "url_label": "Wolfram Service URL",
        "auth_type": "wolfram",
        "keyless": False,
        "description": "Powers Wolfram Language notebook cells, symbolic algebra, and scientific evaluation.",
    },
    {
        "id": "ibm-cloud",
        "label": "IBM Cloud / IBM Quantum",
        "category": "quantum",
        "base_url": "https://quantum.cloud.ibm.com",
        "test_url": "https://iam.cloud.ibm.com/identity/token",
        "env_var": "IBM_QUANTUM_API_KEY",
        "key_label": "IBM Cloud API Key",
        "key_placeholder": "Enter IBM Cloud API key",
        "url_label": "IBM Cloud Endpoint URL",
        "extra_field": "instance_crn",
        "extra_label": "IBM Instance CRN (Optional)",
        "extra_placeholder": "crn:v1:bluemix:public:quantum-computing:...",
        "auth_type": "ibm_iam",
        "keyless": False,
        "description": "Powers IBM Quantum Runtime hardware execution and platform-managed quantum sessions.",
    },
]

BIO_PROVIDER_PRESETS.append({
    "id": "huggingface",
    "label": "Hugging Face",
    "category": "models",
    "base_url": "https://huggingface.co",
    "test_url": "https://huggingface.co/api/whoami-v2",
    "env_var": "HF_TOKEN",
    "key_label": "Hugging Face access token (read)",
    "key_placeholder": "hf_...",
    "url_label": "Hugging Face URL",
    "auth_type": "bearer",
    "keyless": False,
    "key_url": "https://huggingface.co/settings/tokens",
    "description": "Downloads gated model weights (e.g. AlphaGenome, OpenFold3, ESM3) when you deploy them in Model Library. "
                   "Create a read token at huggingface.co/settings/tokens and accept each model's terms on its page.",
})

PRESET_BY_ID = {p["id"]: p for p in BIO_PROVIDER_PRESETS}
PROVIDER_ALIASES = {
    "nvidia": "nvidia-nim",
    "nvidia-nim": "nvidia-nim",
    "alphagenome": "alphagenome",
    "alpha-genome": "alphagenome",
    "deepmind-alphagenome": "alphagenome",
    "wolfram": "wolfram",
    "ibm": "ibm-cloud",
    "ibm-cloud": "ibm-cloud",
    "hf": "huggingface",
    "huggingface": "huggingface",
    "ibm-quantum": "ibm-cloud",
}
_SCHEMA_DONE_CONNS: set[int] = set()
_SYNCED_ENV_KEYS: set[str] = set()


def _rdict(row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    if hasattr(row, "keys"):
        return {k: row[k] for k in row.keys()}
    return {}


def ensure_provider_schema(db) -> None:
    conn_id = id(db)
    if conn_id in _SCHEMA_DONE_CONNS:
        try:
            db.execute("SELECT 1 FROM phonos_model_providers LIMIT 1")
            return
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
            _SCHEMA_DONE_CONNS.discard(conn_id)
    try:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS phonos_model_providers (
                provider_id TEXT PRIMARY KEY,
                base_url TEXT NOT NULL DEFAULT '',
                api_key_enc TEXT NOT NULL DEFAULT '',
                extra_json TEXT NOT NULL DEFAULT '{}',
                enabled INTEGER NOT NULL DEFAULT 1,
                updated_by INTEGER,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        try:
            db.execute("ALTER TABLE phonos_model_providers ADD COLUMN extra_json TEXT NOT NULL DEFAULT '{}'")
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS phonos_user_provider_keys (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL,
                provider_id TEXT NOT NULL,
                api_key_enc TEXT NOT NULL DEFAULT '',
                base_url_override TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, provider_id)
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS phonos_model_endpoint_overrides (
                model_id TEXT PRIMARY KEY,
                endpoint_url TEXT NOT NULL DEFAULT '',
                provider_id TEXT NOT NULL DEFAULT 'nvidia-nim',
                updated_by INTEGER,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        db.commit()
        _SCHEMA_DONE_CONNS.add(conn_id)
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        logger.debug("ensure_provider_schema note: %s", exc)


def key_hint(raw: str) -> str:
    """Masked hint showing at most the last 4 characters."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    return "\u2022\u2022\u2022\u2022" + raw[-4:] if len(raw) > 8 else "\u2022\u2022\u2022\u2022"


def validate_endpoint_url(raw_url: str, *, allow_private: bool = True) -> str:
    url = (raw_url or "").strip().rstrip("/")
    if not url:
        raise ValueError("Endpoint URL cannot be empty.")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Endpoint URL must start with http:// or https://.")
    if parsed.username or parsed.password:
        raise ValueError("Endpoint URL must not embed credentials.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("Endpoint URL is missing a hostname.")
    # Block cloud metadata SSRF targets even when allow_private=True
    if host in ("169.254.169.254", "metadata.google.internal", "100.100.100.200"):
        raise ValueError("Cloud metadata addresses are blocked.")
    if not allow_private and host in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("Loopback addresses are not allowed for this endpoint.")
    return url


def resolve_provider_credentials(provider_id: str = "nvidia-nim", user_id: Optional[int] = None, db=None) -> Dict[str, Any]:
    """Resolve effective ``api_key``, ``key_source``, and ``base_url`` for ``provider_id``."""
    preset = PRESET_BY_ID.get(provider_id, {})
    env_name = preset.get("env_var") or ""
    env_val = os.environ.get(env_name, "").strip() if env_name else ""
    if not env_val and provider_id == "alphagenome":
        env_val = os.environ.get("ALPHA_GENOME_API_KEY", "").strip()
    if env_val == "nvapi-YOUR_API_KEY_HERE":
        env_val = ""
    base_url = preset.get("base_url") or ""

    own_db = db
    if own_db is None:
        try:
            own_db = get_db()
        except Exception:
            own_db = None

    user_key = ""
    user_url = ""
    inst_key = ""
    inst_url = ""

    if own_db is not None:
        ensure_provider_schema(own_db)
        if user_id:
            try:
                urow = own_db.execute(
                    "SELECT api_key_enc, base_url_override FROM phonos_user_provider_keys WHERE user_id = %s AND provider_id = %s",
                    (int(user_id), provider_id),
                ).fetchone()
                if urow:
                    ud = _rdict(urow)
                    user_key = open_secret(ud.get("api_key_enc") or "")
                    user_url = (ud.get("base_url_override") or "").strip()
            except Exception:
                pass
        try:
            prow = own_db.execute(
                "SELECT base_url, api_key_enc, extra_json FROM phonos_model_providers WHERE provider_id = %s",
                (provider_id,),
            ).fetchone()
            if prow:
                pd = _rdict(prow)
                inst_key = open_secret(pd.get("api_key_enc") or "")
                inst_url = (pd.get("base_url") or "").strip()
                try:
                    inst_extra = json.loads(pd.get("extra_json") or "{}")
                    if not isinstance(inst_extra, dict):
                        inst_extra = {}
                except Exception:
                    inst_extra = {}
            else:
                inst_extra = {}
        except Exception:
            inst_extra = {}
    else:
        inst_extra = {}

    effective_url = user_url or inst_url or base_url
    env_is_external = bool(env_val) and (env_name not in _SYNCED_ENV_KEYS)
    if user_key:
        return {"api_key": user_key, "key_source": "user", "has_key": True, "base_url": effective_url, "extra": inst_extra}
    if env_is_external:
        return {"api_key": env_val, "key_source": "environment", "has_key": True, "base_url": effective_url, "extra": inst_extra}
    if inst_key:
        return {"api_key": inst_key, "key_source": "instance", "has_key": True, "base_url": effective_url, "extra": inst_extra}
    if env_val:
        return {"api_key": env_val, "key_source": "environment", "has_key": True, "base_url": effective_url, "extra": inst_extra}
    return {"api_key": "", "key_source": "none", "has_key": bool(preset.get("keyless")), "base_url": effective_url, "extra": inst_extra}


def resolve_nvidia_api_key(user_id: Optional[int] = None, db=None) -> str:
    """Drop-in runtime helper for all NVIDIA NIM routes & workers."""
    creds = resolve_provider_credentials("nvidia-nim", user_id=user_id, db=db)
    return creds["api_key"]


def resolve_alphagenome_api_key(user_id: Optional[int] = None, db=None) -> str:
    """Drop-in runtime helper for Google DeepMind AlphaGenome API routes & workers."""
    creds = resolve_provider_credentials("alphagenome", user_id=user_id, db=db)
    return creds["api_key"]


def resolve_wolfram_api_key(db=None) -> str:
    """Drop-in runtime helper for Wolfram license / API key."""
    creds = resolve_provider_credentials("wolfram", db=db)
    return creds["api_key"]


def resolve_ibm_cloud_credentials(db=None) -> Dict[str, Any]:
    """Drop-in runtime helper for IBM Cloud / IBM Quantum platform credentials."""
    creds = resolve_provider_credentials("ibm-cloud", db=db)
    extra = creds.get("extra") or {}
    return {
        "api_key": creds["api_key"],
        "instance_crn": (extra.get("instance_crn") or os.environ.get("IBM_QUANTUM_INSTANCE") or "").strip() or None,
        "base_url": creds["base_url"],
        "key_source": creds["key_source"],
    }


def resolve_builtin_model_endpoint(model_id: str, default_url: str, db=None) -> str:
    """Return admin-configured endpoint URL override for a built-in model, else ``default_url``."""
    own_db = db
    if own_db is None:
        try:
            own_db = get_db()
        except Exception:
            return default_url
    ensure_provider_schema(own_db)
    try:
        row = own_db.execute(
            "SELECT endpoint_url FROM phonos_model_endpoint_overrides WHERE model_id = %s",
            (model_id,),
        ).fetchone()
        if row:
            url = (_rdict(row).get("endpoint_url") or "").strip()
            if url:
                return url
    except Exception:
        pass
    return default_url


def list_providers_public(db, user_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Return safe provider cards for UI (never includes plaintext keys)."""
    ensure_provider_schema(db)
    out: List[Dict[str, Any]] = []
    for preset in BIO_PROVIDER_PRESETS:
        pid = preset["id"]
        resolved = resolve_provider_credentials(pid, user_id=user_id, db=db)
        out.append({
            "id": pid,
            "label": preset["label"],
            "category": preset["category"],
            "base_url": resolved["base_url"],
            "default_base_url": preset["base_url"],
            "env_var": preset["env_var"],
            "key_label": preset.get("key_label", "API Key"),
            "key_placeholder": preset.get("key_placeholder", "Paste API key"),
            "url_label": preset.get("url_label", "Base URL"),
            "extra_field": preset.get("extra_field", ""),
            "extra_label": preset.get("extra_label", ""),
            "extra_placeholder": preset.get("extra_placeholder", ""),
            "extra": resolved.get("extra") or {},
            "keyless": bool(preset.get("keyless")),
            "has_key": bool(resolved["api_key"]) or bool(preset.get("keyless")),
            "key_source": resolved["key_source"],
            "key_hint": key_hint(resolved["api_key"]),
            "last_test": get_last_test(db, pid),
            "key_url": preset.get("key_url", ""),
            "docs_url": preset.get("docs_url", ""),
            "terms_url": preset.get("terms_url", ""),
            "description": preset["description"],
        })
    return out


def _test_setting_key(provider_id: str) -> str:
    return f"provider_test:{provider_id}"


def get_last_test(db, provider_id: str) -> Dict[str, Any]:
    try:
        from .lab_accounts import get_lab_setting

        raw = get_lab_setting(db, _test_setting_key(provider_id), "")
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def provider_key_status(db, provider_id: str, user_id: Optional[int] = None) -> Dict[str, Any]:
    """Safe key visibility for models: presence, source, masked hint and last-test health.

    Key values are never included. ``working`` is ``True``/``False`` when a connection test has been
    recorded, else ``None`` (untested). ``status`` is one of missing / keyless / working / failing /
    configured_untested.
    """
    preset = PRESET_BY_ID.get(provider_id, {})
    keyless = bool(preset.get("keyless"))
    try:
        resolved = resolve_provider_credentials(provider_id, user_id=user_id, db=db)
    except Exception:  # noqa: BLE001
        resolved = {"api_key": "", "key_source": "none"}
    key = str(resolved.get("api_key") or "")
    has_key = bool(key) or keyless
    last = get_last_test(db, provider_id)
    if not isinstance(last, dict):
        last = {}
    working = bool(last.get("ok")) if (has_key and "ok" in last) else None
    if keyless:
        status = "keyless"
    elif not key:
        status = "missing"
    elif working is True:
        status = "working"
    elif working is False:
        status = "failing"
    else:
        status = "configured_untested"
    return {
        "provider_id": provider_id,
        "label": preset.get("label") or provider_id,
        "has_key": has_key,
        "key_source": resolved.get("key_source") or ("keyless" if keyless else "none"),
        "key_hint": key_hint(key),
        "keyless": keyless,
        "working": working,
        "status": status,
        "last_test": {
            "ok": bool(last.get("ok")) if "ok" in last else None,
            "at": last.get("at"),
            "latency_ms": last.get("latency_ms"),
            "detail": str(last.get("detail") or "")[:240],
        } if last else {},
    }


def record_test_result(db, provider_id: str, result: Dict[str, Any]) -> None:
    """Remember the last connection test per provider (Server Settings: API Keys / Health)."""
    try:
        from datetime import datetime, timezone

        from .lab_accounts import set_lab_setting

        payload = {
            "ok": bool(result.get("ok")),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "latency_ms": result.get("latency_ms"),
            "detail": str(result.get("detail") or result.get("error") or "")[:300],
        }
        set_lab_setting(db, _test_setting_key(provider_id), json.dumps(payload))
        db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.debug("record_test_result skipped: %s", exc)


_ENV_FOR_PROVIDER = {
    "nvidia-nim": "NVIDIA_API_KEY",
    "alphagenome": "ALPHAGENOME_API_KEY",
    "wolfram": "WOLFRAM_LICENSE",
    "ibm-cloud": "IBM_QUANTUM_API_KEY",
}


def _export_env(env_name: str, value: str) -> bool:
    if value and (not os.environ.get(env_name) or env_name in _SYNCED_ENV_KEYS):
        os.environ[env_name] = value
        _SYNCED_ENV_KEYS.add(env_name)
        return True
    return False


def sync_vault_to_env(db) -> Dict[str, str]:
    """Startup hook: encrypt legacy plaintext rows and export instance keys to the process env.

    Env vars set externally (shell / .env / systemd) always win and are never overwritten.
    Child processes (notebook kernels, worker subprocesses) inherit the exported values.
    """
    ensure_provider_schema(db)
    exported: Dict[str, str] = {}
    try:
        rows = db.execute("SELECT provider_id, base_url, api_key_enc, extra_json FROM phonos_model_providers").fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("sync_vault_to_env skipped: %s", exc)
        return exported
    changed = False
    for row in rows or []:
        d = _rdict(row)
        pid = d.get("provider_id") or ""
        enc = d.get("api_key_enc") or ""
        if enc and not is_sealed(enc):
            legacy = enc[len(data_crypto.ESCAPE):] if enc.startswith(data_crypto.ESCAPE) else enc
            resealed = seal_secret(legacy)
            if is_sealed(resealed):
                db.execute("UPDATE phonos_model_providers SET api_key_enc = %s WHERE provider_id = %s", (resealed, pid))
                enc = resealed
                changed = True
        env_name = _ENV_FOR_PROVIDER.get(pid)
        if env_name and _export_env(env_name, open_secret(enc)):
            exported[env_name] = "vault"
        if pid == "wolfram":
            _export_env("WOLFRAM_SERVICE_URL", (d.get("base_url") or "").strip())
        if pid == "ibm-cloud":
            try:
                crn = str((json.loads(d.get("extra_json") or "{}") or {}).get("instance_crn", "")).strip()
            except Exception:
                crn = ""
            _export_env("IBM_QUANTUM_INSTANCE", crn)
    if changed:
        db.commit()
        logger.info("Provider vault: migrated plaintext keys to encrypted storage.")
    return exported


def save_instance_provider(
    db,
    provider_id: str,
    *,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    extra_config: Optional[Dict[str, Any]] = None,
    clear_key: bool = False,
    actor_id: Optional[int] = None,
) -> None:
    ensure_provider_schema(db)
    existing = db.execute("SELECT base_url, api_key_enc, extra_json FROM phonos_model_providers WHERE provider_id = %s", (provider_id,)).fetchone()
    ed = _rdict(existing)
    preset = PRESET_BY_ID.get(provider_id, {})

    new_url = ed.get("base_url") or preset.get("base_url") or ""
    if base_url is not None and str(base_url).strip():
        new_url = validate_endpoint_url(base_url)

    new_enc = ed.get("api_key_enc") or ""
    if clear_key:
        new_enc = ""
    elif api_key is not None and str(api_key).strip():
        new_enc = seal_secret(api_key)

    try:
        cur_extra = json.loads(ed.get("extra_json") or "{}")
        if not isinstance(cur_extra, dict):
            cur_extra = {}
    except Exception:
        cur_extra = {}
    if isinstance(extra_config, dict):
        for k, v in extra_config.items():
            if v is None:
                continue
            cur_extra[str(k)] = str(v).strip()
    new_extra_json = json.dumps(cur_extra)

    if existing:
        db.execute(
            "UPDATE phonos_model_providers SET base_url = %s, api_key_enc = %s, extra_json = %s, updated_by = %s, updated_at = CURRENT_TIMESTAMP WHERE provider_id = %s",
            (new_url, new_enc, new_extra_json, actor_id, provider_id),
        )
    else:
        db.execute(
            "INSERT INTO phonos_model_providers (provider_id, base_url, api_key_enc, extra_json, updated_by) VALUES (%s, %s, %s, %s, %s)",
            (provider_id, new_url, new_enc, new_extra_json, actor_id),
        )
    # Sync key into process env so background workers & services pick it up immediately
    # without shadowing the DB "instance" source badge or preventing Clear from working.
    def _sync_env(env_name: str, value: str, *, clearing: bool) -> None:
        if value:
            if not os.environ.get(env_name) or env_name in _SYNCED_ENV_KEYS:
                os.environ[env_name] = value
                _SYNCED_ENV_KEYS.add(env_name)
        elif clearing and env_name in _SYNCED_ENV_KEYS:
            os.environ.pop(env_name, None)
            _SYNCED_ENV_KEYS.discard(env_name)

    plain = open_secret(new_enc)
    if provider_id == "nvidia-nim":
        _sync_env("NVIDIA_API_KEY", plain, clearing=clear_key)
    elif provider_id == "alphagenome":
        _sync_env("ALPHAGENOME_API_KEY", plain, clearing=clear_key)
    elif provider_id == "wolfram":
        _sync_env("WOLFRAM_LICENSE", plain, clearing=clear_key)
        if new_url:
            _sync_env("WOLFRAM_SERVICE_URL", new_url, clearing=False)
    elif provider_id == "ibm-cloud":
        _sync_env("IBM_QUANTUM_API_KEY", plain, clearing=clear_key)
        crn = (cur_extra.get("instance_crn") or "").strip()
        _sync_env("IBM_QUANTUM_INSTANCE", crn, clearing=("instance_crn" in cur_extra and not crn))
    db.commit()


def save_user_provider_key(db, user_id: int, provider_id: str, *, api_key: Optional[str] = None, base_url_override: Optional[str] = None, clear_key: bool = False) -> None:
    ensure_provider_schema(db)
    existing = db.execute(
        "SELECT id, api_key_enc, base_url_override FROM phonos_user_provider_keys WHERE user_id = %s AND provider_id = %s",
        (user_id, provider_id),
    ).fetchone()
    ed = _rdict(existing)
    new_url = ed.get("base_url_override") or ""
    if base_url_override is not None:
        new_url = validate_endpoint_url(base_url_override) if str(base_url_override).strip() else ""

    new_enc = ed.get("api_key_enc") or ""
    if clear_key:
        new_enc = ""
    elif api_key is not None and str(api_key).strip():
        new_enc = seal_secret(api_key)

    if not new_enc and not new_url:
        if existing:
            db.execute("DELETE FROM phonos_user_provider_keys WHERE user_id = %s AND provider_id = %s", (user_id, provider_id))
        db.commit()
        return

    if existing:
        db.execute(
            "UPDATE phonos_user_provider_keys SET api_key_enc = %s, base_url_override = %s, updated_at = CURRENT_TIMESTAMP WHERE user_id = %s AND provider_id = %s",
            (new_enc, new_url, user_id, provider_id),
        )
    else:
        db.execute(
            "INSERT INTO phonos_user_provider_keys (user_id, provider_id, api_key_enc, base_url_override) VALUES (%s, %s, %s, %s)",
            (user_id, provider_id, new_enc, new_url),
        )
    db.commit()


def test_provider_connection(provider_id: str, user_id: Optional[int] = None, db=None, custom_url: Optional[str] = None, raw_key: Optional[str] = None) -> Dict[str, Any]:
    provider_id = PROVIDER_ALIASES.get(provider_id, provider_id)
    preset = PRESET_BY_ID.get(provider_id, {})
    creds = resolve_provider_credentials(provider_id, user_id=user_id, db=db)
    api_key = (raw_key or "").strip() or creds["api_key"]
    auth_type = preset.get("auth_type", "bearer")

    if not api_key and not preset.get("keyless"):
        return {"ok": False, "error": "No API key configured for this provider."}

    t0 = time.monotonic()
    if auth_type == "alphagenome":
        base = (custom_url or "").strip() or creds["base_url"] or preset.get("base_url") or "https://gdmscience.googleapis.com"
        try:
            clean_base = validate_endpoint_url(base)
        except ValueError as ve:
            return {"ok": False, "error": str(ve)}
        parsed = urllib.parse.urlparse(clean_base)
        host = (parsed.hostname or "").lower()
        is_google = host == "gdmscience.googleapis.com" or host.endswith(".googleapis.com")
        if not is_google:
            # Self-hosted AlphaGenome container: probe health endpoint without sending the DeepMind API key.
            for probe_path in ("/v1/health/ready", "/health"):
                probe_url = clean_base.rstrip("/") + probe_path
                req = urllib.request.Request(
                    probe_url,
                    headers={"Accept": "application/json", "User-Agent": "phonos-provider-probe/1.0"},
                    method="GET",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310
                        ms = int((time.monotonic() - t0) * 1000)
                        return {
                            "ok": True,
                            "status_code": resp.status,
                            "latency_ms": ms,
                            "key_source": creds["key_source"],
                            "detail": f"Self-hosted AlphaGenome server reachable at {clean_base}.",
                        }
                except Exception:
                    continue
            ms = int((time.monotonic() - t0) * 1000)
            return {"ok": False, "latency_ms": ms, "error": f"AlphaGenome server at {clean_base} is unreachable."}

        # Hosted Google DeepMind AlphaGenome 2 API (gRPC over TLS on gdmscience.googleapis.com:443).
        try:
            from production.alphagenome_worker import ensure_alphagenome_client

            dna_client, _genome = ensure_alphagenome_client(api_version="v2")
        except Exception:
            try:
                from alphagenome.models.v2 import dna_client  # type: ignore
            except ImportError:
                try:
                    from alphagenome.models.v1 import dna_client  # type: ignore
                except ImportError:
                    try:
                        from alphagenome.models import dna_client  # type: ignore
                    except ImportError:
                        dna_client = None

        if dna_client is None:
            import socket
            import ssl

            port = parsed.port or 443
            try:
                ctx = ssl.create_default_context()
                with socket.create_connection((host, port), timeout=8) as sock:
                    with ctx.wrap_socket(sock, server_hostname=host):
                        pass
                ms = int((time.monotonic() - t0) * 1000)
                return {
                    "ok": True,
                    "status_code": 200,
                    "latency_ms": ms,
                    "key_source": creds["key_source"],
                    "detail": (
                        f"API key stored and {host}:{port} is reachable over TLS. "
                        "Install `pip install alphagenome` on the Phonos server to enable live hosted API inference "
                        "and full key verification."
                    ),
                }
            except Exception as exc:
                ms = int((time.monotonic() - t0) * 1000)
                return {"ok": False, "latency_ms": ms, "error": f"Could not reach {host}:{port}: {exc}"}

        try:
            port = parsed.port or 443
            address = f"dns:///{host}:{port}"
            client = dna_client.create(api_key=api_key, address=address)
            if hasattr(client, "supported_conditions"):
                client.supported_conditions(dna_client.Organism.HOMO_SAPIENS)
            elif hasattr(client, "observed_metadata"):
                client.observed_metadata(dna_client.Organism.HOMO_SAPIENS)
            elif hasattr(client, "output_metadata"):
                client.output_metadata(dna_client.Organism.HOMO_SAPIENS)
            ms = int((time.monotonic() - t0) * 1000)
            return {
                "ok": True,
                "status_code": 200,
                "latency_ms": ms,
                "key_source": creds["key_source"],
                "detail": f"Google DeepMind AlphaGenome 2 API key verified ({host}).",
            }
        except Exception as exc:
            ms = int((time.monotonic() - t0) * 1000)
            return {"ok": False, "latency_ms": ms, "error": f"AlphaGenome 2 API verification failed: {exc}"}

    if auth_type == "ibm_iam":
        # Validate IBM Cloud API key via IBM Cloud IAM OAuth token exchange
        iam_url = "https://iam.cloud.ibm.com/identity/token"
        body = urllib.parse.urlencode({
            "grant_type": "urn:ibm:params:oauth:grant-type:apikey",
            "apikey": api_key,
        }).encode("utf-8")
        req = urllib.request.Request(
            iam_url,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": "phonos-provider-probe/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310
                ms = int((time.monotonic() - t0) * 1000)
                return {"ok": True, "status_code": resp.status, "latency_ms": ms, "key_source": creds["key_source"], "detail": "IBM Cloud IAM token verified."}
        except urllib.error.HTTPError as he:
            ms = int((time.monotonic() - t0) * 1000)
            return {"ok": False, "status_code": he.code, "latency_ms": ms, "error": f"IBM Cloud IAM rejected key (HTTP {he.code})."}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    if auth_type == "wolfram":
        base = (custom_url or "").strip() or creds["base_url"] or preset.get("base_url") or "http://localhost:5100"
        target_url = base.rstrip("/") + "/health"
        try:
            validate_endpoint_url(target_url)
        except ValueError as ve:
            return {"ok": False, "error": str(ve)}
        req = urllib.request.Request(target_url, headers={"Accept": "application/json", "User-Agent": "phonos-provider-probe/1.0"}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310
                ms = int((time.monotonic() - t0) * 1000)
                return {"ok": True, "status_code": resp.status, "latency_ms": ms, "key_source": creds["key_source"], "detail": "Wolfram service reachable."}
        except Exception as exc:
            return {"ok": False, "error": f"Wolfram service at {target_url} unreachable: {exc}"}

    if provider_id == "huggingface":
        if not api_key:
            return {"ok": False, "error": "No Hugging Face token configured."}
        base = (custom_url or "").strip() or creds["base_url"] or preset.get("base_url") or "https://huggingface.co"
        target_url = base.rstrip("/") + "/api/whoami-v2"
    else:
        default_base = (preset.get("base_url") or "").strip().rstrip("/")
        clean_custom = (custom_url or "").strip()
        if clean_custom and clean_custom.rstrip("/") != default_base:
            target_url = clean_custom
        else:
            target_url = preset.get("test_url") or clean_custom or creds["base_url"]
    if not target_url:
        return {"ok": False, "error": "No test URL configured for this provider."}
    try:
        validate_endpoint_url(target_url)
    except ValueError as ve:
        return {"ok": False, "error": str(ve)}

    headers = {"Accept": "application/json", "User-Agent": "phonos-provider-probe/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(target_url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310
            ms = int((time.monotonic() - t0) * 1000)
            return {"ok": True, "status_code": resp.status, "latency_ms": ms, "key_source": creds["key_source"]}
    except urllib.error.HTTPError as he:
        ms = int((time.monotonic() - t0) * 1000)
        if he.code == 405:
            return {"ok": True, "status_code": 405, "latency_ms": ms, "detail": "Endpoint reachable (POST-only)."}
        return {"ok": False, "status_code": he.code, "latency_ms": ms, "error": f"HTTP {he.code}: {he.reason}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
