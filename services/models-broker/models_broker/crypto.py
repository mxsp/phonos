"""End-to-end result encryption: the relay only ever stores ciphertext.

The Phonos instance creates an X25519 key pair per job and sends the public key with
the request. The GPU VM encrypts the model output to that key (ephemeral X25519 →
HKDF-SHA256 → AES-256-GCM, the job id bound as associated data). Only the instance
holding the private key can decrypt it.

This module only depends on ``cryptography`` so the same file can be vendored into
Phonos (the client) and the VM agent.
"""
from __future__ import annotations

import base64
import json
import os
from typing import Any, Dict, Tuple

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ALG = "X25519-HKDF-SHA256-AES256GCM"
_INFO = b"phonos-models-broker/v1"


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def generate_keypair() -> Tuple[str, str]:
    """Return (private_key_b64, public_key_b64), both raw 32-byte keys."""
    priv = X25519PrivateKey.generate()
    raw_priv = priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                  serialization.NoEncryption())
    raw_pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return _b64e(raw_priv), _b64e(raw_pub)


def validate_public_key(pub_b64: str) -> str:
    try:
        raw = _b64d((pub_b64 or "").strip())
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Result key is not valid base64.") from exc
    if len(raw) != 32:
        raise ValueError("Result key must be a raw 32-byte X25519 public key.")
    X25519PublicKey.from_public_bytes(raw)
    return _b64e(raw)


def _derive(shared: bytes, epk: bytes, rpk: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=epk + rpk, info=_INFO).derive(shared)


def seal(plaintext: bytes, recipient_pub_b64: str, aad: str) -> Dict[str, Any]:
    rpk = _b64d(recipient_pub_b64)
    eph = X25519PrivateKey.generate()
    epk = eph.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key = _derive(eph.exchange(X25519PublicKey.from_public_bytes(rpk)), epk, rpk)
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad.encode())
    return {"v": 1, "alg": ALG, "epk": _b64e(epk), "nonce": _b64e(nonce), "ct": _b64e(ct)}


def open_sealed(envelope: Dict[str, Any], private_b64: str, aad: str) -> bytes:
    if envelope.get("alg") != ALG or envelope.get("v") != 1:
        raise ValueError("Unsupported envelope.")
    priv = X25519PrivateKey.from_private_bytes(_b64d(private_b64))
    rpk = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    epk = _b64d(envelope["epk"])
    key = _derive(priv.exchange(X25519PublicKey.from_public_bytes(epk)), epk, rpk)
    return AESGCM(key).decrypt(_b64d(envelope["nonce"]), _b64d(envelope["ct"]), aad.encode())


def seal_json(obj: Any, recipient_pub_b64: str, aad: str) -> Dict[str, Any]:
    return seal(json.dumps(obj).encode(), recipient_pub_b64, aad)


def open_json(envelope: Dict[str, Any], private_b64: str, aad: str) -> Any:
    return json.loads(open_sealed(envelope, private_b64, aad))
