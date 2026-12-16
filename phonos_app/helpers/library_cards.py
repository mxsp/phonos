"""Model Library models as normal job cards: the useful ones, booted by a FyreFly GPU on the first job.

A Model Library model (GNINA, P2Rank, Chai-1, LigandMPNN, ADMET-AI, ThermoMPNN, ESM-2, Foldseek) has a container
recipe, an input schema (``model_catalog.RUN_SPECS``) and an API, but no per-model job route — so it never showed
up in New Job → Advanced. The project already has the bridge for exactly this shape: a *managed, public custom
model* with the schema, output format and response path, executed by ``helpers/custom_endpoint_runner`` (direct
HTTP, output auto-detected as PDB/mmCIF/SDF/FASTA/JSON).

``sync()`` keeps one such card per model that the connected relay offers, pointing at that model's local
forwarder (``backend_router.fyrefly_url``, the same URL the router uses for built-ins). The forwarder is stable on
disk (``fyrefly_cloud_routes``), the relay boots the GPU when the card's first job arrives, and the health check
re-opens the forwarder if it is lost — so the card needs no manual deploy.

``CARD_MODELS`` is the curated list; add an id here and the next tick creates its card.
"""

from __future__ import annotations

import logging
import socket
import time
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# What each card is good for, and why it made the list. Order is the order in the wiki/README.
CARD_MODELS: Dict[str, str] = {
    "omegafold": "Single-sequence protein structure prediction (no MSA required)",
    "gnina": "Docking with CNN scoring: a second opinion on DiffDock poses, and an affinity-like score",
    "p2rank": "Binding-pocket detection from a protein structure in seconds",
    "chai1": "Protein–ligand complexes: cross-checks Boltz-2 on a different architecture",
    "ligandmpnn": "Sequence design for ligand-bound backbones (sees ligands, metals and nucleic acids)",
    "admet-ai": "ADMET and physicochemical property predictions with DrugBank percentiles",
    "thermompnn": "Stability change (ddG) and site-saturation mutagenesis for a structure",
    "amplify": "Protein language model embeddings, zero-shot mutation scoring and fitness (120M/350M)",
    "dnabert2": "DNA language-model embeddings for regulatory and coding sequences",
    "reinvent4": "De novo molecule generation, Mol2Mol optimization, R-group and linker design",
    "chemberta": "Fast molecule embeddings from SMILES (ChemBERTa-2)",
    "esm2": "Protein embeddings and zero-shot mutation scores (no MSA needed)",
    "foldseek": "Structural similarity search: find what a predicted fold resembles",
}
SYNC_EVERY_S = 300.0
_LAST = {"t": 0.0}


def _route_url(db, mid: str) -> Optional[str]:
    """The model's forwarder URL from the persisted route, only if that port really listens right now.

    Never starts a forwarder: the server's own link tick owns the listeners, and a card that points at a port
    nobody serves is worse than no card. A dead or missing port deactivates the card until the next sync.
    """
    from . import backend_router as br
    from . import fyrefly_cloud_client as fcc
    from .model_catalog import CATALOG_BY_ID

    port = 0
    d = fcc.dep_record(db, mid) or {}
    if d.get("target") == fcc.TARGET_ID and d.get("forward_port"):
        port = int(d["forward_port"])
    if not port:
        port = int((br._rw()._get(db, br.ROUTES_KEY, {}) or {}).get(mid) or 0)  # noqa: SLF001
    if not port:
        return None
    with socket.socket() as probe:
        probe.settimeout(0.2)
        if probe.connect_ex(("127.0.0.1", port)) != 0:
            return None
    api_path = str((CATALOG_BY_ID.get(mid) or {}).get("api_path") or "")
    return f"http://127.0.0.1:{port}{api_path}"


def _admin_id(db) -> int | None:
    try:
        row = db.execute("SELECT id FROM users WHERE is_admin = 1 ORDER BY id LIMIT 1").fetchone()
    except Exception:  # noqa: BLE001
        return None
    if not row:
        return None
    return int(row["id"] if hasattr(row, "keys") else row[0])


def sync(db, force: bool = False, only: List[str] | None = None) -> List[str]:
    """Create/refresh the cards for every curated model the relay offers; returns the ids handled."""
    now = time.time()
    if not force and now - _LAST["t"] < SYNC_EVERY_S:
        return []
    _LAST["t"] = now
    from . import backend_router as br
    from . import fyrefly_cloud_client as fcc
    from . import model_deploy as dep
    from .model_catalog import CATALOG_BY_ID

    if not fcc.connected(db):
        return []
    admin = _admin_id(db)
    if not admin:
        return []
    offered = set(br.offered(db))
    done: List[str] = []
    for mid in (only or CARD_MODELS):
        model = CATALOG_BY_ID.get(mid)
        if not model or mid not in offered:
            if offered and mid not in offered:
                # Deactivate stale FyreFly-managed cards that the relay no longer offers (never touch local deploys).
                try:
                    d_rec = fcc.dep_record(db, mid) or {}
                    reg = dep._get_json(db, "model_custom_ids", {}) or {}  # noqa: SLF001
                    known = reg.get(mid) if isinstance(reg, dict) else None
                    is_local = bool(d_rec.get("target") and d_rec.get("target") != fcc.TARGET_ID)
                    if known and not is_local:
                        row = db.execute(
                            "SELECT model_name, worker_endpoint_url FROM user_models WHERE id = %s AND is_active = 1",
                            (int(known["id"]),),
                        ).fetchone()
                        if row:
                            nm = str((row["model_name"] if hasattr(row, "keys") else row[0]) or "")
                            u = str((row["worker_endpoint_url"] if hasattr(row, "keys") else row[1]) or "")
                            if ("FyreFly Cloud" in nm) or d_rec.get("target") == fcc.TARGET_ID or fcc.is_forwarder_url(u, db):
                                dep._deactivate_custom_model(db, mid)  # noqa: SLF001
                except Exception:  # noqa: BLE001
                    pass
            continue
        try:
            url = _route_url(db, mid)
        except Exception as exc:  # noqa: BLE001 - one forwarder must not stop the others
            logger.info("Model card %s: no forwarder yet: %s", mid, exc)
            url = None
        if not url:
            dep._deactivate_custom_model(db, mid)  # noqa: SLF001 - never leave a card pointing at a dead port
            continue
        label = fcc.model_label(db, mid)
        if dep._register_custom_model(db, model, url, admin, label=label) is not None:  # noqa: SLF001
            done.append(mid)
    if done:
        logger.info("Model cards refreshed for: %s", ", ".join(sorted(done)))
    return done


def tick(app) -> None:
    """Scheduler entry: throttled sync inside an app context."""
    try:
        with app.app_context():
            from .database import get_db

            sync(get_db())
    except Exception as exc:  # noqa: BLE001 - a missing card is better than a dead scheduler job
        logger.info("Model card sync failed: %s", exc)
