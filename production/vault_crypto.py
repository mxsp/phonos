"""Encryption for provider API keys, usable by the web app and standalone workers.

Imports nothing from ``phonos_app`` (that package boots the Flask application).
Prefers the ``PHONOS_DATA_KEYS`` ring (``data_crypto``), else AES-256-GCM with a key
derived from ``ENCRYPTION_KEY`` (auto-generated in ``.data/`` by the launcher).
"""
from __future__ import annotations

import base64
import importlib.util
import logging
import os
import sys
from typing import Optional

logger = logging.getLogger(__name__)

SEAL_LABEL = "phonos.model_provider_key"
VAULT_PREFIX = "pv1:"


def _data_crypto():
    mod = sys.modules.get("phonos_app.helpers.data_crypto") or sys.modules.get("phonos_data_crypto")
    if mod is None:
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.normpath(os.path.join(here, "..", "phonos_app", "helpers", "data_crypto.py"))
        spec = importlib.util.spec_from_file_location("phonos_data_crypto", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["phonos_data_crypto"] = mod
        spec.loader.exec_module(mod)
    return mod


def _aes_key() -> Optional[bytes]:
    master = (os.environ.get("ENCRYPTION_KEY") or "").strip()
    if not master:
        return None
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"phonos-provider-vault-v1", info=SEAL_LABEL.encode()).derive(
        master.encode("utf-8")
    )


def is_sealed(value: str) -> bool:
    return isinstance(value, str) and value.startswith((VAULT_PREFIX, "pd1:"))


def seal_secret(raw: str) -> str:
    """Encrypt a provider key."""
    val = (raw or "").strip()
    if not val:
        return ""
    sealed = _data_crypto().seal(SEAL_LABEL, val)
    if is_sealed(sealed):
        return sealed
    key = _aes_key()
    if key is None:
        logger.warning("No ENCRYPTION_KEY/PHONOS_DATA_KEYS configured - provider key stored unencrypted.")
        return sealed
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    blob = nonce + AESGCM(key).encrypt(nonce, val.encode("utf-8"), SEAL_LABEL.encode())
    return VAULT_PREFIX + base64.urlsafe_b64encode(blob).decode("ascii").rstrip("=")


def open_secret(sealed: str) -> str:
    if not sealed:
        return ""
    try:
        if sealed.startswith(VAULT_PREFIX):
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            key = _aes_key()
            if key is None:
                return ""
            raw = sealed[len(VAULT_PREFIX):]
            blob = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
            return AESGCM(key).decrypt(blob[:12], blob[12:], SEAL_LABEL.encode()).decode("utf-8")
        return _data_crypto().unseal(SEAL_LABEL, sealed) or ""
    except Exception:  # noqa: BLE001 - an unreadable key is treated as missing
        return ""


def read_instance_key_standalone(provider_id: str) -> str:
    """Read an instance key straight from ``DATABASE_URL`` (no Flask app context)."""
    url = (os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        return ""
    try:
        if url.startswith("sqlite:"):
            import sqlite3

            conn = sqlite3.connect(url.split("sqlite:///", 1)[-1], timeout=5)
            try:
                row = conn.execute(
                    "SELECT api_key_enc FROM phonos_model_providers WHERE provider_id = ?", (provider_id,)
                ).fetchone()
            finally:
                conn.close()
        else:
            import psycopg2

            conn = psycopg2.connect(url, connect_timeout=5)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT api_key_enc FROM phonos_model_providers WHERE provider_id = %s", (provider_id,))
                    row = cur.fetchone()
            finally:
                conn.close()
        return open_secret(row[0]) if row and row[0] else ""
    except Exception as exc:  # noqa: BLE001
        logger.debug("read_instance_key_standalone(%s) failed: %s", provider_id, exc)
        return ""
