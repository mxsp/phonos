"""Detect what a Custom Model job produced, for the output page (/view_user_model_output).

Custom-model jobs store their result in two shapes:

* inline, in ``jobs.message`` (``{"pdb": "ATOM ..."}`` and similar), or
* as a file in the job output folder, with only a stub in ``jobs.message``
  (``{"format": "pdb", "output_file": "<job_id>.pdb"}``). This is what the direct-HTTP
  runner (``custom_endpoint_runner``) writes, e.g. for self-hosted Model Library models.

:func:`detect_output` handles both and returns ``(format, content)``.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Iterable, Optional, Tuple

MAX_INLINE_BYTES = 50 * 1024 * 1024  # larger files are offered as a download only
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,200}$")
_EXT_FORMAT = {"pdb": "pdb", "ent": "pdb", "cif": "cif", "mmcif": "cif", "sdf": "sdf", "mol": "sdf",
               "fasta": "fasta", "fa": "fasta", "faa": "fasta", "json": "json", "txt": "text", "csv": "text"}
_PRIORITY_FIELDS = ("pdb_text", "pdb_content", "pdb", "pdb_string", "structure_pdb", "cif", "mmcif", "structure",
                    "mfasta", "fasta", "fasta_text", "sequence", "smiles", "sdf", "mol", "output", "result", "data", "content")


def sniff(content: str) -> Optional[str]:
    """Format of a text payload, or None when it is not a recognised bio format."""
    if not isinstance(content, str):
        return None
    head = content.lstrip()[:2000]
    if head.startswith(("HEADER", "ATOM  ", "HETATM", "MODEL ", "PARENT", "REMARK", "CRYST1")) or "\nATOM  " in head:
        return "pdb"
    if head.startswith("data_") or "_atom_site." in head:
        return "cif"
    if "V2000" in head or "V3000" in head or content.rstrip().endswith(("M  END", "$$$$")):
        return "sdf"
    if head.startswith(">"):
        return "fasta"
    return None


def _from_result(result: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    candidates = [result.get(f) for f in _PRIORITY_FIELDS]
    # NIM-style lists: {"pdbs": ["ATOM ..."]}, {"structures": [{"structure": "..."}]}
    for key in ("pdbs", "structures", "outputs"):
        items = result.get(key)
        if isinstance(items, list) and items:
            first = items[0]
            candidates.append(first.get("structure") if isinstance(first, dict) else first)
    candidates += [v for v in result.values() if isinstance(v, str) and len(v) > 100]
    for value in candidates:
        if isinstance(value, str) and len(value.strip()) > 3:
            fmt = sniff(value)
            if fmt:
                return fmt, value.strip()
    return None, None


def _safe_file(name: str, folders: Iterable[str]) -> Optional[str]:
    """Absolute path of ``name`` inside one of ``folders``; never follows paths out of them.

    ``name`` is a bare file name, or an absolute path that lies directly in one of the folders
    (some runners store the full path in jobs.output_file).
    """
    name = str(name or "")
    if "\x00" in name:
        return None
    roots = [os.path.realpath(f) for f in folders if f]
    if os.path.isabs(name):
        real = os.path.realpath(name)
        if os.path.dirname(real) in roots and os.path.isfile(real) and _SAFE_NAME.match(os.path.basename(real)):
            return real
        name = os.path.basename(name)  # stored path from another data folder: look the file up by name
    if os.path.basename(name) != name or not _SAFE_NAME.match(name):
        return None
    for root in roots:
        path = os.path.realpath(os.path.join(root, name))
        if os.path.dirname(path) == root and os.path.isfile(path):
            return path
    return None


def read_output_file(name: str, folders: Iterable[str]) -> Tuple[Optional[str], Optional[str]]:
    """``(format, content)`` of a saved job output file, or ``(None, None)``."""
    path = _safe_file(name, folders)
    if not path or os.path.getsize(path) > MAX_INLINE_BYTES:
        return None, None
    with open(path, encoding="utf-8", errors="replace") as fh:
        content = fh.read()
    fmt = sniff(content)
    if not fmt:
        fmt = _EXT_FORMAT.get(path.rsplit(".", 1)[-1].lower() if "." in os.path.basename(path) else "")
        if fmt in ("pdb", "cif", "sdf", "fasta") or fmt is None:
            fmt = "text"  # unknown, or the extension says structure but the content is not one: show as text
    if fmt == "json":
        try:
            content = json.dumps(json.loads(content), indent=2)
        except ValueError:
            fmt = "text"
    return fmt, content


def read_sidecar_metadata(
    result: Any,
    job_id: Optional[str],
    folders: Iterable[str],
    *,
    max_bytes: int = 2 * 1024 * 1024,
) -> Dict[str, Any]:
    """Load structured sidecar metadata saved alongside an extracted artifact (PDB/CIF/SDF/FASTA).

    ``custom_endpoint_runner`` embeds compact sidecar metadata inline at ``result['metadata']``
    and always writes ``<job_id>_metadata.json`` (referenced by ``result['metadata_file']``)
    when a model returns sibling scores, confidences, ensemble stats, or physicality rows.
    """
    if isinstance(result, dict):
        inline = result.get("metadata")
        if isinstance(inline, dict) and inline:
            return inline
        meta_file = result.get("metadata_file")
    else:
        meta_file = None

    candidates = []
    if isinstance(meta_file, str) and meta_file.strip():
        candidates.append(meta_file.strip())
    if job_id and isinstance(job_id, str):
        default_name = f"{job_id}_metadata.json"
        if default_name not in candidates:
            candidates.append(default_name)

    folder_list = list(folders)
    for name in candidates:
        path = _safe_file(name, folder_list)
        if not path:
            continue
        try:
            if os.path.getsize(path) > max_bytes:
                continue
            with open(path, encoding="utf-8", errors="replace") as fh:
                parsed = json.load(fh)
            if isinstance(parsed, dict) and parsed:
                return parsed
        except (OSError, ValueError):
            continue
    return {}


def detect_output(result: Any, output_file: Optional[str], folders: Iterable[str]) -> Tuple[Optional[str], Optional[str]]:
    """Best guess of ``(format, content)`` for a finished custom-model job.

    ``format`` is one of pdb, cif, sdf, fasta (rendered as structure / sequence), json or text
    (shown as text), or None when there is nothing to show beyond the raw result.
    """
    if isinstance(result, dict):
        fmt, content = _from_result(result)
        if fmt:
            return fmt, content
        output_file = output_file or result.get("output_file")
    if output_file:
        fmt, content = read_output_file(str(output_file), list(folders))
        if fmt:
            return fmt, content
    return None, None
