"""Direct REST API routes for Google DeepMind AlphaGenome (hosted API & self-hosted container)."""
from __future__ import annotations

import os
from urllib.parse import urlparse

from flask import jsonify, request, session

from ..app import app, logger
from ..helpers import get_db, login_required
from ..helpers.model_access import model_access_required
from ..helpers.security import csrf_protect

try:
    from ..helpers.usage_limits import charge_credits, has_enough_credits
except ImportError:
    def has_enough_credits(_db, _user_id, _cost):  # noqa: ARG001
        return True

    def charge_credits(_db, _user_id, _cost):  # noqa: ARG001
        return None

from production.alphagenome_worker import (
    ALPHAGENOME_LINKS,
    CURATED_ONTOLOGY_PRESETS,
    DEFAULT_ALPHAGENOME_API_URL,
    DEFAULT_API_VERSION,
    DEFAULT_V2_CONDITIONS,
    SUPPORTED_INTERVAL_AGGREGATIONS,
    SUPPORTED_INTERVAL_SCORER_OUTPUTS,
    SUPPORTED_INTERVAL_SCORER_WIDTHS,
    SUPPORTED_MODEL_VERSIONS,
    SUPPORTED_MODES,
    SUPPORTED_OUTPUT_TYPES,
    SUPPORTED_VARIANT_SCORER_KEYS,
    V1_OUTPUT_TYPES,
    V2_OUTPUT_TYPES,
    VALID_SEQUENCE_LENGTHS,
    call_alphagenome_api,
    ensure_alphagenome_client,
    is_google_alphagenome_url,
    normalize_organism,
    resolve_alphagenome_url,
)

ALPHAGENOME_API_URL = resolve_alphagenome_url()
ALPHAGENOME_CREDIT_COST = 20


def current_alphagenome_api_url() -> str:
    """Resolve AlphaGenome URL dynamically per request (env -> admin override -> DeepMind API)."""
    return resolve_alphagenome_url()


class _DynamicAlphaGenomeKey:
    """Resolves ALPHAGENOME_API_KEY dynamically (User BYOK -> Env -> Encrypted Instance DB)."""

    def _val(self) -> str:
        try:
            from flask import has_request_context
            from ..helpers.model_providers import resolve_alphagenome_api_key

            uid = session.get("user_id") if has_request_context() else None
            val = resolve_alphagenome_api_key(user_id=uid)
            if val:
                return val
        except Exception:  # noqa: BLE001
            pass
        return (os.environ.get("ALPHAGENOME_API_KEY") or os.environ.get("ALPHA_GENOME_API_KEY") or "").strip()

    def __bool__(self) -> bool:
        return bool(self._val())

    def __str__(self) -> str:
        return self._val()

    def strip(self, *args, **kwargs) -> str:
        return self._val().strip(*args, **kwargs)


ALPHAGENOME_API_KEY = _DynamicAlphaGenomeKey()


@app.route("/api/alphagenome/info", methods=["GET"])
@login_required
def alphagenome_info():
    """Return AlphaGenome 2 capabilities, links, and active backend status (no secrets)."""
    endpoint_url = current_alphagenome_api_url()
    hosted = is_google_alphagenome_url(endpoint_url)
    return jsonify({
        "status": "success",
        "model": "alphagenome",
        "model_family": "AlphaGenome 2",
        "backend": "google_deepmind_api" if hosted else "self_hosted_container",
        "api_key_configured": bool(ALPHAGENOME_API_KEY) if hosted else True,
        "default_api_version": DEFAULT_API_VERSION,
        "supported_api_versions": ["v2", "auto", "v1"],
        "supported_model_versions": list(SUPPORTED_MODEL_VERSIONS),
        "default_v2_conditions": dict(DEFAULT_V2_CONDITIONS),
        "supported_modes": list(SUPPORTED_MODES),
        "supported_sequence_lengths": list(VALID_SEQUENCE_LENGTHS),
        "supported_outputs": list(SUPPORTED_OUTPUT_TYPES),
        "v1_outputs": list(V1_OUTPUT_TYPES),
        "v2_outputs": list(V2_OUTPUT_TYPES),
        "supported_variant_scorers": list(SUPPORTED_VARIANT_SCORER_KEYS),
        "supported_interval_scorers": list(SUPPORTED_INTERVAL_SCORER_OUTPUTS),
        "supported_interval_widths": list(SUPPORTED_INTERVAL_SCORER_WIDTHS),
        "supported_interval_aggregations": list(SUPPORTED_INTERVAL_AGGREGATIONS),
        "supported_organisms": ["HOMO_SAPIENS", "MUS_MUSCULUS"],
        "ontology_presets": CURATED_ONTOLOGY_PRESETS,
        "links": ALPHAGENOME_LINKS,
        "default_api_url": DEFAULT_ALPHAGENOME_API_URL,
    })


@app.route("/api/alphagenome/metadata", methods=["GET"])
@login_required
def alphagenome_metadata():
    """Return curated v2 presets and (when live=1 and API key is set) live supported_conditions / observed_metadata."""
    org = normalize_organism(request.args.get("organism") or "HOMO_SAPIENS")
    api_ver = (request.args.get("api_version") or DEFAULT_API_VERSION).strip().lower()
    if api_ver not in ("v1", "v2"):
        api_ver = DEFAULT_API_VERSION
    query = (request.args.get("q") or "").strip().lower()
    live = (request.args.get("live") or "0").strip().lower() in ("1", "true", "yes")

    curated_filtered = [
        p for p in CURATED_ONTOLOGY_PRESETS
        if (not p.get("organisms") or org in p["organisms"])
        and (not query or query in str(p.get("curie", "")).lower() or query in str(p.get("label", "")).lower())
    ]

    payload = {
        "status": "success",
        "organism": org,
        "api_version": api_ver,
        "default_condition": DEFAULT_V2_CONDITIONS.get(org, DEFAULT_V2_CONDITIONS["HOMO_SAPIENS"]),
        "outputs": list(V2_OUTPUT_TYPES if api_ver == "v2" else V1_OUTPUT_TYPES),
        "variant_scorers": list(SUPPORTED_VARIANT_SCORER_KEYS),
        "ontology_presets": curated_filtered,
        "curated_presets": curated_filtered,
        "live_queried": False,
        "conditions": curated_filtered,
        "live_conditions": [],
        "live_condition_count": 0,
    }
    if not live:
        return jsonify(payload), 200

    resolved_key = str(ALPHAGENOME_API_KEY).strip()
    if not resolved_key:
        msg = "ALPHAGENOME_API_KEY is not configured; returning curated v2 condition presets."
        payload["warning"] = msg
        payload["live_error"] = msg
        return jsonify(payload), 200

    try:
        endpoint_url = current_alphagenome_api_url()
        parsed = urlparse(endpoint_url)
        host = parsed.hostname or "gdmscience.googleapis.com"
        port = parsed.port or 443
        dna_client, _genome = ensure_alphagenome_client(api_version=api_ver)
        client = dna_client.create(api_key=resolved_key, address=f"dns:///{host}:{port}")
        org_enum = getattr(dna_client.Organism, org)
        items = []
        total_live = 0
        if api_ver == "v2" and hasattr(client, "supported_conditions"):
            df = client.supported_conditions(org_enum)
            if df is not None and hasattr(df, "to_dict"):
                all_recs = df.to_dict(orient="records")
                total_live = len(all_recs)
                for rec in all_recs:
                    row_txt = " ".join(str(v) for v in rec.values()).lower()
                    if query and query not in row_txt:
                        continue
                    curie = str(rec.get("condition") or rec.get("curie") or "").strip()
                    bname = str(rec.get("biosample_name") or curie).strip()
                    btype = str(rec.get("biosample_type") or "").strip()
                    obs_mods = [
                        k.upper() for k, v in rec.items()
                        if k not in ("condition", "curie", "biosample_name", "biosample_type")
                        and str(v).strip().lower() == "observed"
                    ]
                    items.append({
                        "curie": curie,
                        "condition": curie,
                        "label": bname,
                        "biosample_name": bname,
                        "biosample_type": btype,
                        "observed_modalities": obs_mods,
                        "observed_count": len(obs_mods),
                    })
                    if len(items) >= 150:
                        break
            elif isinstance(df, (list, tuple)):
                total_live = len(df)
                for rec in df:
                    curie = str(getattr(rec, "curie", None) or getattr(rec, "condition", None) or (rec.get("curie") if isinstance(rec, dict) else "") or "").strip()
                    bname = str(getattr(rec, "biosample_name", None) or (rec.get("biosample_name") if isinstance(rec, dict) else "") or curie).strip()
                    btype = str(getattr(rec, "biosample_type", None) or (rec.get("biosample_type") if isinstance(rec, dict) else "") or "").strip()
                    obs_mods = list(getattr(rec, "observed_modalities", None) or (rec.get("observed_modalities") if isinstance(rec, dict) else None) or [])
                    if query and query not in f"{curie} {bname} {btype}".lower():
                        continue
                    items.append({
                        "curie": curie,
                        "condition": curie,
                        "label": bname,
                        "biosample_name": bname,
                        "biosample_type": btype,
                        "observed_modalities": obs_mods,
                        "observed_count": len(obs_mods),
                    })
                    if len(items) >= 150:
                        break
        elif hasattr(client, "output_metadata"):
            om = client.output_metadata(org_enum)
            conc = om.concatenate() if hasattr(om, "concatenate") else None
            if conc is not None and hasattr(conc, "to_dict"):
                seen = set()
                for rec in conc.to_dict(orient="records"):
                    curie = str(rec.get("ontology_curie") or rec.get("biosample_curie") or "").strip()
                    name = str(rec.get("biosample_name") or rec.get("name") or "").strip()
                    if not curie or curie in seen:
                        continue
                    if query and query not in curie.lower() and query not in name.lower():
                        continue
                    seen.add(curie)
                    items.append({"curie": curie, "label": name or curie, "biosample_type": str(rec.get("biosample_type") or "")})
                    if len(items) >= 150:
                        break
                total_live = len(items)
        payload["live_queried"] = True
        payload["conditions"] = items
        payload["live_conditions"] = items
        payload["live_condition_count"] = total_live or len(items)
        return jsonify(payload), 200
    except Exception as exc:  # noqa: BLE001
        logger.warning("AlphaGenome live metadata lookup failed: %s", exc)
        payload["warning"] = str(exc)
        payload["live_error"] = str(exc)
        return jsonify(payload), 200


@app.route("/api/alphagenome/predict", methods=["POST"])
@login_required
@csrf_protect
@model_access_required("alphagenome")
def alphagenome_predict():
    """Run an AlphaGenome regulatory genomics prediction or scoring analysis directly."""
    endpoint_url = current_alphagenome_api_url()
    try:
        data = request.get_json(silent=True) or {}
        if not data:
            return jsonify({"error": True, "message": "No request body provided."}), 400

        hosted = is_google_alphagenome_url(endpoint_url)
        resolved_key = str(ALPHAGENOME_API_KEY).strip() if hosted else ""
        if hosted and not resolved_key:
            return jsonify({
                "error": True,
                "message": (
                    "Google DeepMind AlphaGenome API key is not configured. "
                    "Add it in Server Settings -> API Keys or deploy the self-hosted AlphaGenome container."
                ),
                "links": ALPHAGENOME_LINKS,
            }), 400

        user_id = session.get("user_id")
        db = get_db()
        if not has_enough_credits(db, user_id, ALPHAGENOME_CREDIT_COST):
            return jsonify({
                "error": True,
                "message": f"Insufficient credits. AlphaGenome requires {ALPHAGENOME_CREDIT_COST} credits.",
            }), 402

        result = call_alphagenome_api(
            prediction_mode=data.get("prediction_mode") or "sequence",
            api_version=data.get("api_version") or DEFAULT_API_VERSION,
            model_version=str(data.get("model_version") or ""),
            sequence=str(data.get("sequence") or ""),
            alt_sequence=str(data.get("alt_sequence") or ""),
            organism=data.get("organism") or "HOMO_SAPIENS",
            sequence_length=data.get("sequence_length") or 16384,
            requested_outputs=data.get("requested_outputs"),
            ontology_terms=data.get("ontology_terms"),
            condition=str(data.get("condition") or ""),
            strand=data.get("strand") or "all",
            observed_only=data.get("observed_only", False),
            interval_str=str(data.get("interval_str") or ""),
            variant_str=str(data.get("variant_str") or ""),
            chromosome=str(data.get("chromosome") or ""),
            interval_start=data.get("interval_start"),
            interval_end=data.get("interval_end"),
            variant_position=data.get("variant_position"),
            reference_bases=str(data.get("reference_bases") or ""),
            alternate_bases=str(data.get("alternate_bases") or ""),
            run_variant_scorers=data.get("run_variant_scorers", True),
            variant_scorers=data.get("variant_scorers"),
            include_active_scorers=data.get("include_active_scorers", False),
            run_interval_scorers=data.get("run_interval_scorers", False),
            interval_scorers=data.get("interval_scorers"),
            interval_scorer_width=data.get("interval_scorer_width"),
            interval_scorer_agg=str(data.get("interval_scorer_agg") or "MEAN"),
            ism_interval=str(data.get("ism_interval") or ""),
            ism_width=data.get("ism_width", 32),
            ism_scorer=str(data.get("ism_scorer") or "DNASE"),
            gene_id=str(data.get("gene_id") or ""),
            gradient_output=str(data.get("gradient_output") or "RNA_SEQ"),
            zoom_bp=data.get("zoom_bp", 4096),
            cell_conditioning_json=data.get("cell_conditioning_json"),
            cell_condition_name=str(data.get("cell_condition_name") or ""),
            endpoint_url=endpoint_url,
            api_key=resolved_key or None,
        )
        charge_credits(db, user_id, ALPHAGENOME_CREDIT_COST)
        return jsonify(result), 200
    except ValueError as ve:
        return jsonify({"error": True, "message": str(ve)}), 400
    except Exception as exc:  # noqa: BLE001
        logger.error("AlphaGenome direct prediction failed: %s", exc)
        return jsonify({"error": True, "message": str(exc)}), 502
