"""API keys and rate limits for the public scientific databases Phonos queries.

Most of these services work without a key but allow far more with one (NCBI/PubMed: 3 requests a
second without, 10 with); a few answer only with a key (BioGRID, OMIM).  An administrator stores the
keys once, under Copilot settings → Scientific databases; they are encrypted like the model provider keys
(``production.vault_crypto``: ``PHONOS_DATA_KEYS``, else ``ENCRYPTION_KEY``) in ``phonos_agent_settings``
(rows ``dbkey:<service>``) and never returned; without an encryption key nothing is stored.  Without a stored key the
environment variable of the service is used.

The transport (``agent/websearch.py``, ``helpers/public_databases.py``) applies both parts by host, so
no tool handles a key itself:

* :func:`authorize` adds the key to a request, only over https and only for the service's own host;
* :func:`throttle` spaces the requests of the whole process to what the service allows;
* :func:`redact` / :func:`strip_secret` keep keys out of error messages and URLs.

Keys are held in a process-wide snapshot because lookups run in worker threads that must not touch
the database; :func:`refresh` renews it at the start of a request or turn.
"""

from __future__ import annotations

import os
import re
import threading
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass, field

from production.vault_crypto import is_sealed, open_secret, seal_secret

PREFIX = "dbkey:"
SNAPSHOT_SECONDS = 30
MAX_WAIT_S = 30.0
WHERE = "Copilot settings → Scientific databases"


class ServiceKeyError(Exception):
    """A user-facing problem with a database key."""


class RateLimited(Exception):
    """The wait for a free slot would be too long."""


@dataclass(frozen=True)
class Service:
    id: str
    label: str
    about: str
    signup: str
    env: tuple[str, ...]
    # host -> (where, name): ("query", "api_key"), ("header", "x-api-key") or ("bearer", "Authorization")
    hosts: dict[str, tuple[str, str]]
    without: str                        # what works without a key
    with_key: str                       # what the key changes
    limit: tuple[int, float] = (5, 1.0)         # (requests, seconds) without a key
    limit_key: tuple[int, float] = (5, 1.0)     # … and with one
    required: bool = False
    kind: str = "key"                   # "key" or "email"
    test_url: str = ""
    extra: dict[str, str] = field(default_factory=dict)   # query parameters always sent


SERVICES: dict[str, Service] = {s.id: s for s in (
    Service("ncbi", "NCBI (PubMed, Gene, ClinVar, GenBank, GEO, SRA)",
            "One key covers every NCBI E-utilities database.",
            "https://account.ncbi.nlm.nih.gov/settings/", ("NCBI_API_KEY", "ENTREZ_API_KEY"),
            {"eutils.ncbi.nlm.nih.gov": ("query", "api_key")},
            "3 requests per second", "10 requests per second",
            (3, 1.05), (10, 1.05), extra={"tool": "phonos"},
            test_url="https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=pubmed&term=crispr&retmode=json&retmax=1"),
    Service("openalex", "OpenAlex",
            "Scholarly search, citation graph, authors and venues.",
            "https://openalex.org/settings/api", ("OPENALEX_API_KEY",),
            {"api.openalex.org": ("query", "api_key")},
            "a small daily budget shared by everyone on this network", "your own free daily budget, ten times larger",
            (10, 1.05), (30, 1.05), test_url="https://api.openalex.org/rate-limit"),
    Service("semantic_scholar", "Semantic Scholar",
            "Paper search with filters and one-sentence summaries.",
            "https://www.semanticscholar.org/product/api#api-key-form",
            ("SEMANTIC_SCHOLAR_API_KEY", "S2_API_KEY"),
            {"api.semanticscholar.org": ("header", "x-api-key")},
            "a pool shared with all anonymous users, often refused (HTTP 429)", "1 request per second reserved for you",
            (1, 1.1), (1, 1.1),
            test_url="https://api.semanticscholar.org/graph/v1/paper/search?query=crispr&limit=1&fields=title"),
    Service("core", "CORE",
            "Open-access papers and theses from repositories.",
            "https://core.ac.uk/services/api", ("CORE_API_KEY",),
            {"api.core.ac.uk": ("bearer", "Authorization")},
            "10 requests per minute", "a larger allowance, and full text",
            (10, 61.0), (10, 61.0), test_url="https://api.core.ac.uk/v3/search/works?q=crispr&limit=1"),
    Service("contact", "Contact e-mail for Crossref and Unpaywall",
            "Not a key: both services ask for an address so that they can reach heavy users. It is sent to "
            "Crossref and Unpaywall with every request.",
            "https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/",
            ("PHONOS_CONTACT_EMAIL", "CROSSREF_MAILTO"),
            {"api.crossref.org": ("query", "mailto"), "api.unpaywall.org": ("query", "email")},
            "Crossref's public pool (1 search per second); no Unpaywall",
            "Crossref's polite pool (3 searches per second) and open-access PDFs from Unpaywall",
            (1, 1.05), (3, 1.05), kind="email",
            test_url="https://api.crossref.org/works?query=crispr&rows=1&select=DOI"),
    Service("openfda", "openFDA",
            "Drug labels and adverse-event reports.",
            "https://open.fda.gov/apis/authentication/", ("OPENFDA_API_KEY", "FDA_API_KEY"),
            {"api.fda.gov": ("query", "api_key")},
            "1,000 requests per day", "120,000 requests per day",
            (4, 1.05), (4, 1.05), test_url="https://api.fda.gov/drug/label.json?search=imatinib&limit=1"),
    Service("biogrid", "BioGRID",
            "Curated protein and genetic interactions with the experiments behind them.",
            "https://webservice.thebiogrid.org/", ("BIOGRID_API_KEY", "BIOGRID_ACCESS_KEY"),
            {"webservice.thebiogrid.org": ("query", "accesskey")},
            "nothing", "all interactions",
            (3, 1.05), (3, 1.05), required=True,
            test_url="https://webservice.thebiogrid.org/interactions/?geneList=TP53&max=1&format=json&taxId=9606&searchNames=true"),
    Service("omim", "OMIM",
            "Mendelian disorders and their genes. OMIM reviews each application.",
            "https://www.omim.org/api", ("OMIM_API_KEY",),
            {"api.omim.org": ("header", "ApiKey")},
            "nothing", "entry search and text",
            (2, 1.05), (2, 1.05), required=True,
            test_url="https://api.omim.org/api/entry/search?search=BRCA1&format=json&limit=1"),
)}

# Services without keys that publish (or enforce) a limit: (requests, seconds).
HOST_LIMITS: dict[str, tuple[int, float]] = {
    "rest.ensembl.org": (14, 1.0),
    "pubchem.ncbi.nlm.nih.gov": (5, 1.05),
    "rest.kegg.jp": (3, 1.05),
    "export.arxiv.org": (1, 3.0),
    "gnomad.broadinstitute.org": (10, 60.0),
    "string-db.org": (1, 1.0),
    "clinicaltrials.gov": (10, 12.0),
    "api.platform.opentargets.org": (5, 1.0),
    "www.ebi.ac.uk": (10, 1.0),
    "reactome.org": (5, 1.0),
    "gtexportal.org": (5, 1.0),
    "www.proteinatlas.org": (3, 1.0),
    "bindingdb.org": (2, 1.0),
}

_HOST_SERVICE = {host: service for service in SERVICES.values() for host in service.hosts}
_STATE: dict = {"keys": {}, "at": 0.0}
_LOCK = threading.Lock()
_SLOTS: dict[str, deque] = {}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


# ---------------------------------------------------------------------------
# the stored keys
# ---------------------------------------------------------------------------
def _env(service: Service) -> str:
    for name in service.env:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def _schema(db) -> None:
    from ..agent.db import ensure_schema

    ensure_schema(db)


def refresh(db=None, *, force: bool = False) -> None:
    """Renew the snapshot of the stored keys (at most every half minute unless ``force``). Never raises."""
    if not force and time.monotonic() - _STATE["at"] < SNAPSHOT_SECONDS and _STATE["at"]:
        return
    try:
        if db is None:
            from flask import has_app_context

            if not has_app_context():
                return
            from .database import get_db

            db = get_db()
        _schema(db)
        keys = {}
        for row in db.execute("SELECT setting_key, setting_value FROM phonos_agent_settings WHERE setting_key LIKE %s",
                              (PREFIX + "%",)).fetchall():
            row = dict(row)
            service_id = str(row["setting_key"])[len(PREFIX):]
            if service_id in SERVICES and row["setting_value"]:
                try:
                    keys[service_id] = open_secret(row["setting_value"]) or ""
                except Exception:  # noqa: BLE001 - sealed with another encryption key: treat as not set
                    continue
    except Exception:  # noqa: BLE001 - a lookup without its key is better than no lookup
        return
    _STATE["keys"] = {k: v for k, v in keys.items() if v}
    _STATE["at"] = time.monotonic()


def key(service_id: str) -> str:
    """The key in use: the stored one, else the environment variable, else ``""``."""
    service = SERVICES[service_id]
    return _STATE["keys"].get(service_id) or _env(service)


def _hint(value: str, kind: str) -> str:
    if not value:
        return ""
    return value if kind == "email" else (("…" + value[-4:]) if len(value) > 8 else "set")


def status(db) -> list[dict]:
    """One row per service for the settings page; never contains a key."""
    refresh(db, force=True)
    out = []
    for service in SERVICES.values():
        stored, env = _STATE["keys"].get(service.id) or "", _env(service)
        out.append({
            "id": service.id, "label": service.label, "about": service.about, "signup": service.signup,
            "kind": service.kind, "required": service.required, "env_var": service.env[0],
            "without": service.without, "with_key": service.with_key,
            "stored": bool(stored), "stored_hint": _hint(stored, service.kind), "env": bool(env),
            "source": "database" if stored else ("environment" if env else "none"), "set": bool(stored or env),
        })
    return out


def _clean(service: Service, value) -> str:
    text = str(value or "").strip()
    if not text:
        raise ServiceKeyError("Enter an e-mail address first." if service.kind == "email" else "Paste a key first.")
    if len(text) > 512 or any(ch.isspace() or not ch.isprintable() for ch in text) or not text.isascii():
        raise ServiceKeyError("A key has no spaces, line breaks or special characters. Copy it again.")
    if service.kind == "email" and not _EMAIL.match(text):
        raise ServiceKeyError("That is not an e-mail address.")
    return text


def _service(service_id: str) -> Service:
    service = SERVICES.get(str(service_id))
    if service is None:
        raise ServiceKeyError("Unknown database service.")
    return service


def save(db, user_id: int, service_id: str, value) -> None:
    service = _service(service_id)
    text = _clean(service, value)
    _schema(db)
    try:
        sealed = seal_secret(text)
    except Exception as exc:  # noqa: BLE001
        raise ServiceKeyError(f"The key could not be stored: {type(exc).__name__}.") from exc
    if not is_sealed(sealed):
        raise ServiceKeyError("This server has no ENCRYPTION_KEY, so the key would be stored in plain text. Set one, or "
                              f"put the key into the environment variable {service.env[0]} instead.")
    db.execute("DELETE FROM phonos_agent_settings WHERE setting_key = %s", (PREFIX + service.id,))
    db.execute("INSERT INTO phonos_agent_settings (setting_key, setting_value, updated_by, updated_at) "
               "VALUES (%s, %s, %s, CURRENT_TIMESTAMP)", (PREFIX + service.id, sealed, user_id))
    db.commit()
    refresh(db, force=True)


def delete(db, service_id: str) -> None:
    service = _service(service_id)
    _schema(db)
    db.execute("DELETE FROM phonos_agent_settings WHERE setting_key = %s", (PREFIX + service.id,))
    db.commit()
    refresh(db, force=True)


# ---------------------------------------------------------------------------
# requests
# ---------------------------------------------------------------------------
def _host(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def service_for(url: str) -> Service | None:
    return _HOST_SERVICE.get(_host(url))


def is_api(url: str) -> bool:
    """Whether ``url`` is on a database service Phonos knows (limits and retries apply)."""
    host = _host(url)
    return host in _HOST_SERVICE or host in HOST_LIMITS


def authorize(url: str, headers: dict, value: str | None = None) -> tuple[str, dict]:
    """``(url, headers)`` with the service's key added; unchanged for other hosts and for plain http.

    ``value`` uses a key that is not stored yet (the Test button).
    """
    service = service_for(url)
    if service is None or urllib.parse.urlsplit(url).scheme != "https":
        return url, headers
    where, name = service.hosts[_host(url)]
    params = dict(service.extra)
    secret = value or key(service.id)
    if secret:
        if where == "query":
            params[name] = secret
        else:
            headers = {**headers, name: ("Bearer " + secret) if where == "bearer" else secret}
    if params:
        parts = urllib.parse.urlsplit(url)
        query = "&".join(p for p in (parts.query, urllib.parse.urlencode(params)) if p)
        url = urllib.parse.urlunsplit(parts._replace(query=query))
    return url, headers


def strip_secret(url: str) -> str:
    """Remove key parameters from a URL on a known service (a redirect may repeat them)."""
    service = service_for(url)
    if service is None:
        names = {name for s in SERVICES.values() for where, name in s.hosts.values() if where == "query"}
    else:
        where, name = service.hosts[_host(url)]
        names = {name} if where == "query" else set()
    secrets = _secrets()
    parts = urllib.parse.urlsplit(url)
    kept = [p for p in parts.query.split("&") if p and not (
        p.partition("=")[0] in names and urllib.parse.unquote_plus(p.partition("=")[2]) in secrets)]
    return urllib.parse.urlunsplit(parts._replace(query="&".join(kept)))


def _secrets() -> set[str]:
    return {value for value in (key(service_id) for service_id in SERVICES) if value}


def redact(text: str, *more: str) -> str:
    text = str(text)
    for secret in {*_secrets(), *(m for m in more if m)}:
        for form in {secret, urllib.parse.quote_plus(secret), urllib.parse.quote(secret, safe="")}:
            text = text.replace(form, "[key]")
    return text


def _limit(url: str) -> tuple[str, int, float] | None:
    host = _host(url)
    service = _HOST_SERVICE.get(host)
    if service is not None:
        count, seconds = service.limit_key if key(service.id) else service.limit
        return host, count, seconds
    if host in HOST_LIMITS:
        return (host, *HOST_LIMITS[host])
    return None


def throttle(url: str, pause) -> float:
    """Wait (with ``pause(seconds)``) until this process may send another request to the host of ``url``."""
    limit = _limit(url)
    if limit is None:
        return 0.0
    host, count, seconds = limit
    with _LOCK:
        now = time.monotonic()
        slots = _SLOTS.get(host)
        if slots is None or slots.maxlen != count:
            slots = _SLOTS[host] = deque(slots or (), maxlen=count)
        at = max(now, slots[0] + seconds) if len(slots) == count else now
        if at - now > MAX_WAIT_S:
            raise RateLimited(f"{host} allows {count} requests per {seconds:.0f} s and the queue is full. "
                              "Try again in a minute or ask for fewer items.")
        slots.append(at)
    if at > now:
        pause(at - now)
    return at - now


def retry_after(headers: dict, attempt: int) -> float:
    """Seconds to wait after HTTP 429/503: the service's own ``Retry-After`` when it is short, else a backoff."""
    raw = str(headers.get("retry-after") or "").strip()
    if raw.replace(".", "", 1).isdigit():
        return float(raw)
    return 1.5 * (attempt + 1)


def explain(url: str, code: int, body: bytes = b"") -> str:
    """A user-facing sentence for an HTTP error, naming the key when the key is the reason."""
    service = service_for(url)
    if service is None:
        if code == 429:
            return f"The server answered with HTTP 429: too many requests to {_host(url)}. Try again in a minute."
        return f"The server answered with HTTP {code}."
    used = bool(key(service.id))
    text = body[:2000].decode("utf-8", "replace").lower() if body else ""
    if code in (401, 403) or (code == 400 and "api" in text and "key" in text):
        if used:
            return (f"{service.label} refused the configured key (HTTP {code}). An administrator can test or replace "
                    f"it under {WHERE}.")
        return f"{service.label} needs a key (HTTP {code}). " + missing(service.id)
    if code == 429:
        if used:
            return f"{service.label} answered with HTTP 429: the limit of the configured key is used up for now."
        return (f"{service.label} answered with HTTP 429: the limit without a key is reached. A free key allows "
                f"{service.with_key}. " + missing(service.id))
    return f"The server answered with HTTP {code}."


def missing(service_id: str) -> str:
    service = SERVICES[service_id]
    what = "an address" if service.kind == "email" else "a key"
    return f"An administrator can add {what} under {WHERE} (get one at {service.signup})."


def test(db, service_id: str, value=None) -> dict:
    """Send one small request with the stored (or a just-typed) key and report the limit the service states."""
    from ..agent import concurrency, websearch

    service = _service(service_id)
    refresh(db, force=True)
    secret = _clean(service, value) if str(value or "").strip() else key(service.id)
    if not secret:
        raise ServiceKeyError("No key is stored for this service yet.")
    try:
        code, headers, body = concurrency.offload(websearch.probe, service.test_url, secret)
    except (websearch.WebError, RateLimited) as exc:
        raise ServiceKeyError(redact(str(exc), secret)) from exc
    text = body[:2000].decode("utf-8", "replace").lower()
    if code in (401, 403) or (code == 400 and "key" in text):
        raise ServiceKeyError(f"{service.label} does not accept this key (HTTP {code}).")
    if code == 429:
        raise ServiceKeyError(f"{service.label} is busy right now (HTTP 429), so the key could not be checked. "
                              "Try again in a minute.")
    if code >= 400:
        raise ServiceKeyError(f"{service.label} answered with HTTP {code}; the key could not be checked.")
    limit = headers.get("x-ratelimit-limit") or headers.get("x-rate-limit-limit") or ""
    interval = headers.get("x-rate-limit-interval") or ""
    return {"ok": True, "service": service.id, "limit": str(limit)[:20], "interval": str(interval)[:20],
            "gives": service.with_key}
