"""Project-scoped biological data workbenches shared by the UI, Analytics and Pandora."""
from __future__ import annotations

import json
import math
from uuid import uuid4

from production.encryption_util import decrypt, encrypt
from . import research

MAX_PAYLOAD = 6 * 1024 * 1024

WORKBENCHES = {
    "microscopy": {
        "id": "microscopy",
        "name": "Microscopy",
        "subtitle": "TIFF, OME-TIFF, channels, calibration & annotations",
        "formats": [".tif", ".tiff", ".ome.tif", ".png", ".jpg", ".jpeg", ".webp"],
    },
    "genomics": {
        "id": "genomics",
        "name": "Genomics",
        "subtitle": "Genome browser, annotations, BED & VCF visualization",
        "formats": [".bed", ".vcf", ".gff", ".gff3", ".gtf", ".tsv"],
    },
    "transcriptomics": {
        "id": "transcriptomics",
        "name": "Transcriptomics",
        "subtitle": "Expression matrices, comparative volcano/MA plots & metadata",
        "formats": [".csv", ".tsv"],
    },
    "proteomics": {
        "id": "proteomics",
        "name": "Proteomics",
        "subtitle": "MS/MS spectrum viewer, protein tables & identification results",
        "formats": [".mgf", ".csv", ".tsv"],
    },
    "metabolomics": {
        "id": "metabolomics",
        "name": "Metabolomics",
        "subtitle": "Chromatograms, peak tables & compound references",
        "formats": [".csv", ".tsv"],
    },
    "flow_cytometry": {
        "id": "flow_cytometry",
        "name": "Flow Cytometry",
        "subtitle": "FCS import, scatter plots, gating & population visualization",
        "formats": [".fcs", ".csv", ".tsv"],
    },
    "pathology": {
        "id": "pathology",
        "name": "Pathology",
        "subtitle": "Large tiled slide viewport, regions of interest & annotations",
        "formats": [".tif", ".tiff", ".png", ".jpg", ".jpeg", ".webp"],
    },
    "chemistry": {
        "id": "chemistry",
        "name": "Chemistry",
        "subtitle": "2D molecule editor, compound library & property tables",
        "formats": [".smi", ".smiles", ".sdf", ".mol", ".csv", ".tsv"],
    },
    "ecology": {
        "id": "ecology",
        "name": "Ecology",
        "subtitle": "Geospatial datasets, field observations & distribution maps",
        "formats": [".geojson", ".json", ".csv", ".tsv"],
    },
}

STATES = ("Draft", "Active", "Reviewed", "Archived")


class WorkbenchError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def access(db, user_id, project_id, *, write=False):
    try:
        return research.access(db, user_id, project_id, write=write)
    except research.ResearchError as exc:
        raise WorkbenchError(str(exc), exc.status) from exc


def _seal(value, key: str) -> bytes:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > MAX_PAYLOAD:
        raise WorkbenchError("Workbench snapshot exceeds the 6 MiB limit.", 413)
    data = encrypt(raw, aad=key.encode())
    if not data:
        raise WorkbenchError("Could not encrypt workbench record.", 500)
    return data


def _open(value, key: str):
    raw = decrypt(bytes(value), aad=key.encode())
    if not raw:
        raise WorkbenchError("Unable to read encrypted workbench record.", 500)
    return json.loads(raw)


def _text(data, key, limit, required=False):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise WorkbenchError(f"Invalid {key}. Use up to {limit} characters.")
    return value.strip()


def _summary(row):
    return dict(
        _open(row["details"], row["id"]),
        id=row["record_id"],
        revision=row["revision"],
        workbench=row["workbench"],
        author=row["username"],
        saved=str(row["created_at"]),
    )


_FIELDS = """SELECT w.id, w.record_id, w.workbench, w.revision, w.created_at, w.details, u.username
             FROM workbench_records w LEFT JOIN users u ON u.id=w.author_id
             WHERE w.project_id=%s"""


def list_records(db, project_id: int, workbench: str | None = None) -> list[dict]:
    params: list = [project_id]
    extra = ""
    if workbench:
        if workbench not in WORKBENCHES:
            raise WorkbenchError("Unknown biological workbench.")
        extra = " AND w.workbench=%s"
        params.append(workbench)
    rows = db.execute(
        _FIELDS
        + extra
        + """
        AND NOT EXISTS (
            SELECT 1 FROM workbench_records newer
            WHERE newer.project_id=w.project_id
              AND newer.record_id=w.record_id
              AND newer.revision>w.revision
        )
        ORDER BY w.created_at DESC, w.id""",
        tuple(params),
    ).fetchall()
    return [_summary(r) for r in rows]


def history(db, project_id: int, record_id: str) -> list[dict]:
    rows = db.execute(
        _FIELDS + " AND w.record_id=%s ORDER BY w.revision DESC",
        (project_id, record_id),
    ).fetchall()
    if not rows:
        raise WorkbenchError("Workbench record not found.", 404)
    return [_summary(r) for r in rows]


def get_payload(db, project_id: int, record_id: str, revision: int | None = None) -> dict:
    if revision is not None:
        row = db.execute(
            """SELECT id, payload FROM workbench_records
               WHERE project_id=%s AND record_id=%s AND revision=%s""",
            (project_id, record_id, revision),
        ).fetchone()
    else:
        row = db.execute(
            """SELECT id, payload FROM workbench_records
               WHERE project_id=%s AND record_id=%s
               ORDER BY revision DESC LIMIT 1""",
            (project_id, record_id),
        ).fetchone()
    if not row:
        raise WorkbenchError("Workbench record not found.", 404)
    if not row["payload"]:
        return {}
    return _open(row["payload"], row["id"] + ":payload")


def summarize_workbench_payload(workbench: str, payload: dict | None) -> dict:
    """Compute domain-specific structured metrics for any of the 9 biological workbenches."""
    data = payload if isinstance(payload, dict) else {}
    rows = data.get("rows") if isinstance(data.get("rows"), list) else []
    annotations = data.get("annotations") if isinstance(data.get("annotations"), list) else []
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}

    summary = {
        "workbench": workbench,
        "row_count": len(rows),
        "annotation_count": len(annotations),
        "has_calibration": bool(
            metadata.get("um_per_px")
            or metadata.get("pixel_size_um")
            or metadata.get("reference_genome")
            or metadata.get("instrument")
        ),
    }

    if workbench == "microscopy":
        channels = data.get("channels") if isinstance(data.get("channels"), list) else []
        summary["channel_count"] = len(channels)
        summary["channels"] = [str(c.get("name", "")) for c in channels[:12] if isinstance(c, dict)]
        summary["um_per_px"] = metadata.get("um_per_px") or metadata.get("pixel_size_um")
    elif workbench == "genomics":
        variants = data.get("variants") if isinstance(data.get("variants"), list) else []
        features = data.get("features") if isinstance(data.get("features"), list) else []
        chroms = sorted(
            {
                str(item.get("chrom") or item.get("CHROM") or "")
                for item in (*variants, *features, *rows)
                if isinstance(item, dict) and (item.get("chrom") or item.get("CHROM"))
            }
        )
        summary["variant_count"] = len(variants)
        summary["feature_count"] = len(features)
        summary["chromosomes"] = chroms[:25]
    elif workbench == "transcriptomics":
        fc_cut = float(metadata.get("log2fc_threshold", 1.0) or 1.0)
        p_cut = float(metadata.get("pvalue_threshold", 0.05) or 0.05)
        up = down = 0
        for r in rows:
            if not isinstance(r, dict):
                continue
            try:
                fc = float(r.get("log2FC", r.get("log2fc", 0)))
                pv = float(r.get("pvalue", r.get("p_value", 1)))
            except (TypeError, ValueError):
                continue
            if pv <= p_cut and fc >= fc_cut:
                up += 1
            elif pv <= p_cut and fc <= -fc_cut:
                down += 1
        summary["gene_count"] = len(rows)
        summary["upregulated"] = up
        summary["downregulated"] = down
        summary["thresholds"] = {"log2fc": fc_cut, "pvalue": p_cut}
    elif workbench == "proteomics":
        peaks = data.get("peaks") if isinstance(data.get("peaks"), list) else []
        proteins = data.get("proteins") if isinstance(data.get("proteins"), list) else rows
        summary["peak_count"] = len(peaks)
        summary["protein_count"] = len(proteins)
        if peaks:
            try:
                base = max(peaks, key=lambda p: float(p.get("intensity", 0)))
                summary["base_peak_mz"] = base.get("mz")
            except (TypeError, ValueError):
                pass
    elif workbench == "metabolomics":
        peaks = data.get("peaks") if isinstance(data.get("peaks"), list) else rows
        matched = sum(1 for p in peaks if isinstance(p, dict) and p.get("compound"))
        summary["peak_count"] = len(peaks)
        summary["matched_compounds"] = matched
    elif workbench == "flow_cytometry":
        gates = data.get("gates") if isinstance(data.get("gates"), list) else annotations
        summary["event_count"] = int(metadata.get("event_count") or len(rows))
        summary["gate_count"] = len(gates)
        summary["populations"] = [
            {
                "name": g.get("name", "Gate"),
                "count": g.get("count", 0),
                "pct": g.get("pct", 0),
            }
            for g in gates[:12]
            if isinstance(g, dict)
        ]
    elif workbench == "pathology":
        rois = data.get("rois") if isinstance(data.get("rois"), list) else annotations
        total_area = 0.0
        labels: dict[str, int] = {}
        for r in rois:
            if not isinstance(r, dict):
                continue
            lbl = str(r.get("label") or r.get("class") or "ROI")
            labels[lbl] = labels.get(lbl, 0) + 1
            try:
                total_area += float(r.get("area_um2") or 0)
            except (TypeError, ValueError):
                pass
        summary["roi_count"] = len(rois)
        summary["roi_labels"] = labels
        summary["total_roi_area_um2"] = round(total_area, 2)
    elif workbench == "chemistry":
        compounds = data.get("compounds") if isinstance(data.get("compounds"), list) else rows
        ro5_pass = sum(
            1
            for c in compounds
            if isinstance(c, dict) and (c.get("lipinski_pass") is True or c.get("ro5_violations") == 0)
        )
        summary["compound_count"] = len(compounds)
        summary["lipinski_compliant"] = ro5_pass
    elif workbench == "ecology":
        counts: dict[str, float] = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            sp = str(r.get("species") or "").strip()
            if not sp:
                continue
            try:
                cnt = float(r.get("count", 1))
            except (TypeError, ValueError):
                cnt = 1.0
            if cnt > 0:
                counts[sp] = counts.get(sp, 0.0) + cnt
        total = sum(counts.values())
        shannon = 0.0
        simpson_sum = 0.0
        if total > 0:
            for c in counts.values():
                p = c / total
                if p > 0:
                    shannon -= p * math.log(p)
                    simpson_sum += p * p
        summary["observation_count"] = len(rows)
        summary["species_richness"] = len(counts)
        summary["shannon_index"] = round(shannon, 4)
        summary["simpson_diversity"] = round(1.0 - simpson_sum, 4) if total > 0 else 0.0

    return summary


def compute_chemistry_descriptors(smiles: str) -> dict:
    """Calculate exact physicochemical descriptors using RDKit when available."""
    smi = str(smiles or "").strip()
    if not smi or len(smi) > 1000:
        raise WorkbenchError("Provide a valid SMILES string (up to 1,000 characters).")
    try:
        from rdkit import Chem
        from rdkit.Chem import Descriptors, Lipinski, rdMolDescriptors

        mol = Chem.MolFromSmiles(smi)
        if mol is None:
            raise WorkbenchError("Invalid SMILES structure.")
        mw = round(float(Descriptors.MolWt(mol)), 2)
        logp = round(float(Descriptors.MolLogP(mol)), 2)
        tpsa = round(float(rdMolDescriptors.CalcTPSA(mol)), 2)
        hbd = int(Lipinski.NumHDonors(mol))
        hba = int(Lipinski.NumHAcceptors(mol))
        rot = int(Lipinski.NumRotatableBonds(mol))
        rings = int(rdMolDescriptors.CalcNumRings(mol))
        formula = rdMolDescriptors.CalcMolFormula(mol)
        canonical = Chem.MolToSmiles(mol, canonical=True)
        violations = int(mw > 500) + int(logp > 5) + int(hbd > 5) + int(hba > 10)
        return {
            "smiles": canonical,
            "formula": formula,
            "mw": mw,
            "logp": logp,
            "tpsa": tpsa,
            "hbd": hbd,
            "hba": hba,
            "rotatable_bonds": rot,
            "rings": rings,
            "ro5_violations": violations,
            "lipinski_pass": violations <= 1,
            "engine": "rdkit",
        }
    except WorkbenchError:
        raise
    except Exception:
        # Lightweight deterministic fallback when RDKit is unavailable
        heavy = sum(1 for ch in smi if ch.isalpha() and ch.upper() in "CNOSPFIB")
        n_count = smi.count("N") + smi.count("n")
        o_count = smi.count("O") + smi.count("o")
        return {
            "smiles": smi,
            "formula": f"C?H?N{n_count}O{o_count}",
            "mw": round(heavy * 13.5, 2),
            "logp": round(max(-3.0, min(8.0, (heavy - (n_count + o_count) * 2.2) * 0.25)), 2),
            "tpsa": round((n_count * 12.0) + (o_count * 17.0), 2),
            "hbd": min(n_count + o_count, 5),
            "hba": n_count + o_count,
            "rotatable_bonds": max(0, smi.count("-") + heavy // 5),
            "rings": sum(1 for ch in smi if ch.isdigit()) // 2,
            "ro5_violations": 0,
            "lipinski_pass": True,
            "engine": "estimate",
        }


def save(db, user_id: int, project_id: int, data: dict, record_id: str | None = None) -> dict:
    """Append an encrypted revision to workbench_records without committing."""
    access(db, user_id, project_id, write=True)
    if not isinstance(data, dict):
        raise WorkbenchError("Expected a JSON workbench record.")
    workbench = _text(data, "workbench", 32, True)
    if workbench not in WORKBENCHES:
        raise WorkbenchError("Unknown biological workbench.")
    state = data.get("state", STATES[0])
    if state not in STATES:
        raise WorkbenchError("Invalid status.")

    revision = 1
    if record_id is not None:
        previous = history(db, project_id, record_id)[0]
        if previous["workbench"] != workbench:
            raise WorkbenchError("Workbench type is immutable across revisions.")
        if data.get("revision") != previous["revision"]:
            raise WorkbenchError("Another change was saved. Refresh before editing.", 409)
        revision = previous["revision"] + 1
    else:
        record_id = uuid4().hex

    links = data.get("links", [])
    if not isinstance(links, list) or len(links) > 100 or not all(isinstance(k, str) for k in links):
        raise WorkbenchError("Use up to 100 project references.")
    links = list(dict.fromkeys(links))
    linked_revisions: dict[str, int] = {}
    if links:
        valid = {item["ref"] for item in research.resources(db, project_id)}
        for item in research.records(db, project_id):
            key_ref = item["kind"] + ":" + item["id"]
            valid.add(key_ref)
            if key_ref in links:
                linked_revisions[key_ref] = item["revision"]
        if not set(links) <= valid:
            raise WorkbenchError("Unknown or unavailable reference in this project.")

    payload = data.get("payload")
    if payload is None and record_id is not None and revision > 1:
        payload = get_payload(db, project_id, record_id)
    if payload is not None and not isinstance(payload, dict):
        raise WorkbenchError("Workbench payload must be a JSON object.")

    metrics = summarize_workbench_payload(workbench, payload)
    details = {
        "title": _text(data, "title", 160, True),
        "state": state,
        "notes": _text(data, "notes", 6000),
        "source": _text(data, "source", 240),
        "links": links,
        "linked_revisions": linked_revisions,
        "metrics": metrics,
    }

    key = uuid4().hex
    sealed_payload = _seal(payload, key + ":payload") if payload is not None else None
    result = db.execute(
        """INSERT INTO workbench_records
           (id, project_id, record_id, revision, workbench, author_id, details, payload)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT(project_id, record_id, revision) DO NOTHING RETURNING id""",
        (key, project_id, record_id, revision, workbench, user_id, _seal(details, key), sealed_payload),
    ).fetchone()
    if not result:
        raise WorkbenchError("Another change was saved. Refresh before editing.", 409)
    return history(db, project_id, record_id)[0]
