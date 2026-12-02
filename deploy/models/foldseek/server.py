"""Foldseek (steineggerlab/foldseek, GPL-3.0) structure similarity search against the PDB.

POST /biology/steineggerlab/foldseek/search  {"structure": "<PDB text>", "max_hits": 25}
-> {"database": "pdb", "hits": [{"target": ..., "identity": ..., "length": ..., "evalue": ..., "bits": ...}]}
The PDB database (~1 GB) downloads into the /cache volume on first start.
"""
import os
import subprocess
import tempfile

from phonos_server import create_app

DB = "/cache/db/pdb"
MAX_HITS = 100
FORMAT = "query,target,fident,alnlen,evalue,bits"


def parse_hits(text, limit):
    hits = []
    for line in text.splitlines():
        cols = line.split("\t")
        if len(cols) < 6:
            continue
        try:
            hits.append({"target": cols[1], "identity": float(cols[2]), "length": int(cols[3]),
                         "evalue": float(cols[4]), "bits": float(cols[5])})
        except ValueError:
            continue
    hits.sort(key=lambda h: (h["evalue"], -h["bits"]))
    return hits[:limit]


def load():
    if os.path.isfile(DB + ".dbtype"):
        return
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    with tempfile.TemporaryDirectory(dir="/cache") as tmp:
        run = subprocess.run(["foldseek", "databases", "PDB", DB, tmp, "--threads", str(os.cpu_count() or 1)],
                             capture_output=True, text=True, check=False)
    if run.returncode != 0:
        raise RuntimeError((run.stderr or run.stdout or "foldseek database download failed").strip()[-400:])


def infer(body):
    structure = str(body.get("structure") or body.get("protein") or "")
    if "ATOM" not in structure:
        raise ValueError("'structure' must be PDB text.")
    try:
        limit = int(float(body.get("max_hits") or 25))
    except (TypeError, ValueError):
        raise ValueError("'max_hits' must be a number.") from None
    limit = max(1, min(limit, MAX_HITS))
    with tempfile.TemporaryDirectory() as work:
        query, out = os.path.join(work, "query.pdb"), os.path.join(work, "out.m8")
        with open(query, "w") as fh:
            fh.write(structure)
        run = subprocess.run(["foldseek", "easy-search", query, DB, out, os.path.join(work, "tmp"),
                              "--format-output", FORMAT, "--threads", str(os.cpu_count() or 1)],
                             capture_output=True, text=True, timeout=1800, check=False)
        if run.returncode != 0 or not os.path.isfile(out):
            raise RuntimeError((run.stderr or run.stdout or "foldseek search failed").strip()[-400:])
        with open(out) as fh:
            return {"database": "pdb", "hits": parse_hits(fh.read(), limit)}


app = create_app("Foldseek", "/biology/steineggerlab/foldseek/search", load, infer)
