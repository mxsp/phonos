"""Live Google DeepMind AlphaGenome API key for standalone worker processes.

Workers resolve ``ALPHAGENOME_API_KEY`` on every call: process environment first
(``ALPHAGENOME_API_KEY`` or ``ALPHA_GENOME_API_KEY``), then the encrypted instance
vault stored via Server Settings -> API Keys (cached for 60 s).
"""
from __future__ import annotations

import os
import time

_CACHE = {"val": "", "at": 0.0}
_TTL = 60.0
_PLACEHOLDER = "YOUR_ALPHAGENOME_API_KEY_HERE"


def reset_cache() -> None:
    _CACHE.update(val="", at=0.0)


def get_alphagenome_key() -> str:
    env_val = (
        os.environ.get("ALPHAGENOME_API_KEY")
        or os.environ.get("ALPHA_GENOME_API_KEY")
        or ""
    ).strip()
    if env_val and env_val != _PLACEHOLDER:
        return env_val
    now = time.monotonic()
    if now - _CACHE["at"] < _TTL:
        return _CACHE["val"]
    val = ""
    try:
        try:
            from vault_crypto import read_instance_key_standalone
        except ImportError:
            from production.vault_crypto import read_instance_key_standalone

        val = read_instance_key_standalone("alphagenome")
    except Exception:  # noqa: BLE001 - workers must never crash on key lookup
        val = ""
    _CACHE.update(val=val, at=now)
    return val


class _LiveAlphaGenomeKey:
    """String-like object: ``bool()``, ``str()`` and f-strings resolve the current key."""

    def _val(self) -> str:
        return get_alphagenome_key()

    def __bool__(self) -> bool:
        return bool(self._val())

    def __str__(self) -> str:
        return self._val()

    def __format__(self, spec: str) -> str:
        return format(self._val(), spec)

    def __len__(self) -> int:
        return len(self._val())

    def __eq__(self, other) -> bool:
        return self._val() == (str(other) if isinstance(other, _LiveAlphaGenomeKey) else other)

    def __hash__(self) -> int:
        return hash(self._val())

    def strip(self, *args, **kwargs) -> str:
        return self._val().strip(*args, **kwargs)

    def __repr__(self) -> str:
        return "<ALPHAGENOME_API_KEY (live)>"


ALPHAGENOME_API_KEY = _LiveAlphaGenomeKey()
