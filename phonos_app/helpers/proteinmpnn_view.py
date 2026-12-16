"""Parse ProteinMPNN (`proteinmpnn-re` and `type-4`) outputs for `/view_output/<job_id>`.

Handles:
- Extracting the input backbone PDB (from `job['sequence']` or `metadata` params) into
  `_input_protein.pdb` so the 3D viewer renders the backbone cleanly.
- Extracting the real 1-letter amino-acid sequence from PDB CA atoms so the Sequence tab
  never tries to display raw PDB coordinates (`ATOM 1 N MET...`) as residues.
- Parsing designed FASTA files (`.fasta` / `.fa`) along with ProteinMPNN / LigandMPNN
  header metrics (`T`, `sample`/`id`, `score`, `global_score`, `seq_recovery`/`seq_rec`,
  `overall_confidence`, `ligand_confidence`) and optional worker-provided `scores`.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_AA3_TO_1: Dict[str, str] = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M", "SEC": "U", "PYL": "O", "HSD": "H", "HSE": "H", "HSP": "H",
}

_KV_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^\s,;]+)")


def looks_like_pdb_text(text: Any) -> bool:
    if not isinstance(text, str) or not text:
        return False
    head = text.lstrip()[:4000]
    return (
        head.startswith(("ATOM  ", "HETATM", "HEADER", "MODEL ", "REMARK", "CRYST1", "TITLE "))
        or "\nATOM  " in head
    )


def extract_sequence_from_pdb_text(pdb_text: str) -> str:
    """Extract 1-letter amino acid sequence from PDB CA atoms (chains joined by '/')."""
    if not pdb_text:
        return ""
    chains: Dict[str, List[str]] = {}
    chain_order: List[str] = []
    seen = set()
    for line in pdb_text.splitlines():
        if not line.startswith("ATOM") or len(line) < 27:
            continue
        if line[12:16].strip() != "CA":
            continue
        resname = line[17:20].strip().upper()
        chain = line[21:22].strip() or "A"
        resseq = line[22:27].strip()
        key = (chain, resseq)
        if key in seen:
            continue
        seen.add(key)
        if chain not in chains:
            chains[chain] = []
            chain_order.append(chain)
        chains[chain].append(_AA3_TO_1.get(resname, "X"))
    if not chain_order:
        return ""
    return "/".join("".join(chains[c]) for c in chain_order)


def _to_float(val: Any) -> Optional[float]:
    try:
        num = float(val)
        return num if num == num else None  # reject NaN
    except (TypeError, ValueError):
        return None


def parse_mpnn_fasta(fasta_text: str, scores_fallback: Optional[List[Any]] = None) -> Dict[str, Any]:
    """Parse ProteinMPNN/LigandMPNN multi-FASTA text into structured records + summary."""
    raw_records: List[Dict[str, str]] = []
    current: Optional[Dict[str, str]] = None
    for raw_line in (fasta_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(">"):
            if current is not None:
                raw_records.append(current)
            current = {"header": line[1:].strip(), "sequence": ""}
        elif current is not None:
            current["sequence"] += re.sub(r"\s+", "", line)
    if current is not None:
        raw_records.append(current)

    records: List[Dict[str, Any]] = []
    for idx, rec in enumerate(raw_records):
        header = rec["header"]
        seq = rec["sequence"]
        kv = {m.group(1).lower(): m.group(2) for m in _KV_RE.finditer(header)}

        sample = kv.get("sample") or kv.get("id")
        temp = _to_float(kv.get("t") or kv.get("temp") or kv.get("temperature"))
        score = _to_float(kv.get("score"))
        global_score = _to_float(kv.get("global_score"))
        seq_recovery = _to_float(kv.get("seq_recovery") or kv.get("seq_rec"))
        overall_conf = _to_float(kv.get("overall_confidence"))
        ligand_conf = _to_float(kv.get("ligand_confidence"))

        # ProteinMPNN / LigandMPNN conventionally emit the native backbone sequence as record 0
        # without a `sample=` / `id=` / `T=` tag when multiple records are present.
        # Note: real ProteinMPNN native headers include `designed_chains=['A']`, so only reject
        # explicit design record names like `design_1` / `ligand_design_1`.
        is_native = bool(
            idx == 0
            and len(raw_records) > 1
            and sample is None
            and temp is None
            and seq_recovery is None
            and not re.match(r"^(?:ligand_)?design[_\s#-]?\d*", header.lower())
        )
        records.append({
            "index": idx + 1,
            "header": header,
            "sequence": seq,
            "length": len(seq.replace("/", "")),
            "sample": sample,
            "temp": temp,
            "score": score,
            "global_score": global_score,
            "seq_recovery": seq_recovery,
            "overall_confidence": overall_conf,
            "ligand_confidence": ligand_conf,
            "is_native": is_native,
        })

    # Merge worker-reported scores if FASTA headers didn't include score=
    if isinstance(scores_fallback, list) and scores_fallback:
        designed_recs = [r for r in records if not r["is_native"]]
        targets = designed_recs if len(designed_recs) == len(scores_fallback) else records
        for rec, sc in zip(targets, scores_fallback):
            if rec["score"] is None:
                if isinstance(sc, dict):
                    rec["score"] = _to_float(sc.get("score"))
                    if rec["overall_confidence"] is None:
                        rec["overall_confidence"] = _to_float(sc.get("overall_confidence"))
                    if rec["ligand_confidence"] is None:
                        rec["ligand_confidence"] = _to_float(sc.get("ligand_confidence"))
                    if rec["seq_recovery"] is None:
                        rec["seq_recovery"] = _to_float(sc.get("seq_rec") or sc.get("seq_recovery"))
                else:
                    rec["score"] = _to_float(sc)

    designed = [r for r in records if not r["is_native"]] or records
    lengths = [r["length"] for r in designed if r["length"] > 0]
    scores = [r["score"] for r in designed if r["score"] is not None]
    recoveries = [r["seq_recovery"] for r in designed if r["seq_recovery"] is not None]
    temps = sorted({r["temp"] for r in designed if r["temp"] is not None})

    # Normalize seq_recovery to percentage when reported in [0, 1]
    avg_rec_pct: Optional[float] = None
    if recoveries:
        avg_r = sum(recoveries) / len(recoveries)
        avg_rec_pct = round(avg_r * 100.0 if avg_r <= 1.0 else avg_r, 1)

    summary = {
        "total_records": len(records),
        "designed_count": len([r for r in records if not r["is_native"]]),
        "has_native": any(r["is_native"] for r in records),
        "avg_length": int(round(sum(lengths) / len(lengths))) if lengths else 0,
        "best_score": round(min(scores), 4) if scores else None,  # lower MPNN NLL score = better
        "avg_recovery_pct": avg_rec_pct,
        "temperatures": temps,
    }
    return {"sequences": records, "summary": summary}


def _find_input_pdb_text(job: Dict[str, Any], metadata: Dict[str, Any]) -> str:
    seq = job.get("sequence") or ""
    if looks_like_pdb_text(seq):
        return seq
    for container_key in ("custom_params", "params"):
        container = metadata.get(container_key)
        if isinstance(container, dict):
            for key in ("input_pdb", "pdb", "pdb_content", "protein_pdb"):
                val = container.get(key)
                if looks_like_pdb_text(val):
                    return val
    return ""


def populate_proteinmpnn_view(
    job: Dict[str, Any],
    job_output_dir: Optional[str],
    artifacts_info: List[Dict[str, Any]],
    metadata: Dict[str, Any],
) -> bool:
    """Populate `metadata['fasta_sequences']`, `metadata['proteinmpnn_summary']`, and input PDB.

    Returns True when a PDB structure artifact is available for the 3D viewer.
    """
    has_pdb = any(
        (a.get("filename") or "").lower().endswith((".pdb", ".cif"))
        for a in artifacts_info
    )

    input_pdb_content = _find_input_pdb_text(job, metadata)
    if input_pdb_content:
        metadata["input_is_pdb"] = True
        extracted_seq = extract_sequence_from_pdb_text(input_pdb_content)
        if extracted_seq and not metadata.get("extracted_sequence"):
            metadata["extracted_sequence"] = extracted_seq

        if job_output_dir and os.path.isdir(job_output_dir):
            input_pdb_path = os.path.join(job_output_dir, "_input_protein.pdb")
            if not os.path.exists(input_pdb_path):
                try:
                    with open(input_pdb_path, "w", encoding="utf-8") as fh:
                        fh.write(input_pdb_content)
                except OSError as exc:
                    logger.error("[ProteinMPNN] Error saving input PDB for job %s: %s", job.get("job_id"), exc)
            if os.path.exists(input_pdb_path) and os.path.getsize(input_pdb_path) > 0:
                if not any(a.get("filename") == "_input_protein.pdb" for a in artifacts_info):
                    artifacts_info.append({
                        "filename": "_input_protein.pdb",
                        "display_name": "Input Backbone (PDB)",
                        "path": input_pdb_path,
                        "size": os.path.getsize(input_pdb_path),
                        "type": "input",
                    })
                metadata["input_pdb_filename"] = "_input_protein.pdb"
                has_pdb = True

    # Locate FASTA output file (from artifacts or jobs.output_file)
    fasta_path = None
    for a in artifacts_info:
        fname = a.get("filename") or ""
        if fname.lower().endswith((".fasta", ".fa")):
            cand = a.get("path") or (os.path.join(job_output_dir, fname) if job_output_dir else "")
            if cand and os.path.isfile(cand):
                fasta_path = cand
                break
    if not fasta_path:
        out_file = job.get("output_file") or ""
        if isinstance(out_file, str) and out_file.lower().endswith((".fasta", ".fa")) and os.path.isfile(out_file):
            fasta_path = out_file

    if fasta_path:
        try:
            with open(fasta_path, "r", encoding="utf-8", errors="replace") as fh:
                parsed = parse_mpnn_fasta(fh.read(), scores_fallback=metadata.get("scores"))
            if parsed["sequences"]:
                metadata["fasta_sequences"] = parsed["sequences"]
                metadata["proteinmpnn_summary"] = parsed["summary"]
                metadata["is_fasta_output"] = True
                # If no PDB-derived sequence was available, use native record sequence for Sequence tab
                if not metadata.get("extracted_sequence"):
                    metadata["extracted_sequence"] = parsed["sequences"][0]["sequence"]
        except OSError as exc:
            logger.error("[ProteinMPNN] Error parsing FASTA %s: %s", fasta_path, exc)

    metadata["artifacts_info"] = artifacts_info
    return has_pdb
