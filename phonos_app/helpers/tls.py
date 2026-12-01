"""Optional self-signed HTTPS for LAN deployments (``phonos production --https``).

Generates a long-lived self-signed certificate in ``<data_dir>/tls`` whose
Subject Alternative Names cover localhost, the hostname and every LAN IPv4
address, so browsers on other machines can trust it after importing the cert.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import ipaddress
import os
import socket
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

CERT_NAME = "phonos-selfsigned.crt"
KEY_NAME = "phonos-selfsigned.key"


def https_enabled() -> bool:
    return os.environ.get("PHONOS_HTTPS", "0").strip().lower() in ("1", "true", "yes", "on")


def tls_dir(data_dir: Optional[Path] = None) -> Path:
    base = Path(data_dir or os.environ.get("PHONOS_DATA_DIR") or ".data")
    return base / "tls"


def cert_paths(data_dir: Optional[Path] = None) -> Tuple[Path, Path]:
    d = tls_dir(data_dir)
    return d / CERT_NAME, d / KEY_NAME


def _san_ips(extra_ips: Iterable[str]) -> List[str]:
    ips = ["127.0.0.1"]
    for ip in extra_ips:
        if ip and ip not in ips:
            ips.append(ip)
    return ips


def _cert_covers(cert_path: Path, ips: List[str]) -> bool:
    try:
        from cryptography import x509

        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        if cert.not_valid_after_utc < _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=14):
            return False
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        have = {str(x) for x in san.get_values_for_type(x509.IPAddress)}
        return all(ip in have for ip in ips)
    except Exception:  # noqa: BLE001 - regenerate on any parse problem
        return False


def ensure_self_signed_cert(data_dir: Optional[Path] = None, lan_ips: Iterable[str] = ()) -> Tuple[Path, Path]:
    """Create (or refresh, when LAN IPs changed / near expiry) the self-signed cert. Returns (cert, key)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    cert_path, key_path = cert_paths(data_dir)
    ips = _san_ips(lan_ips)
    if cert_path.is_file() and key_path.is_file() and _cert_covers(cert_path, ips):
        return cert_path, key_path

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    hostname = socket.gethostname() or "phonos"
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, f"Phonos ({hostname})"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Phonos Self-Hosted Lab"),
    ])
    dns = {"localhost", hostname}
    san = [x509.DNSName(d) for d in sorted(dns)] + [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ips]
    now = _dt.datetime.now(_dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=5))
        .not_valid_after(now + _dt.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


def cert_info(data_dir: Optional[Path] = None) -> dict:
    """Fingerprint/expiry/SANs of the current cert (empty dict when there is none)."""
    cert_path, _ = cert_paths(data_dir)
    if not cert_path.is_file():
        return {}
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        der = cert.public_bytes(serialization.Encoding.DER)
        fp = hashlib.sha256(der).hexdigest().upper()
        try:
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            names = [str(x) for x in san.get_values_for_type(x509.DNSName)] + [
                str(x) for x in san.get_values_for_type(x509.IPAddress)
            ]
        except Exception:  # noqa: BLE001
            names = []
        return {
            "sha256": ":".join(fp[i:i + 2] for i in range(0, len(fp), 2)),
            "not_after": cert.not_valid_after_utc.isoformat(),
            "names": names,
        }
    except Exception:  # noqa: BLE001
        return {}
