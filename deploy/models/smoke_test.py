#!/usr/bin/env python3
"""Smoke test for a running Phonos model container: one small real prediction plus a quality check.

    python3 smoke_test.py alphafold2 http://127.0.0.1:8108 [--msa colabfold|none]
    python3 smoke_test.py chai1      http://127.0.0.1:8112
    python3 smoke_test.py esmfold    http://127.0.0.1:8101     (ubiquitin: 76 residues, pLDDT >= 70)
    python3 smoke_test.py rfdiffusion http://127.0.0.1:8106     (60-residue backbone, checks length and CA-CA 3.8 A)

Uses ubiquitin (PDB 1UBQ, 76 residues), a public benchmark sequence, so nothing private leaves the machine apart from
what ``--msa colabfold`` always sends: the query sequence goes to the public ColabFold MSA server.
Exit code 0 = the container answered AND the result is scientifically sane (not just HTTP 200): a single-sequence
AlphaFold2 run (mean pLDDT ~ 40) is reported as such, and ``--msa colabfold`` fails if the answer says it did not use
the MSA server or if the pLDDT is below 80 (ubiquitin with an MSA scores > 90).
Standard library only; run it with ``python3 -I`` from anywhere.
"""
import json
import sys
import time
import urllib.error
import urllib.request

UBIQUITIN = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
PATHS = {"alphafold2": "/biology/deepmind/alphafold2", "chai1": "/biology/chaidiscovery/chai1/predict",
         "rfdiffusion": "/biology/ipd/rfdiffusion/generate", "esmfold": "/biology/meta/esmfold"}


def http(method, url, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, {"content-type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - URL is given by the operator
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.load(exc)
        except ValueError:
            return exc.code, {"error": exc.reason}


def mean_plddt(pdb_text):
    """Mean of the CA B-factors (ColabFold writes pLDDT there)."""
    vals = [float(ln[60:66]) for ln in pdb_text.splitlines() if ln.startswith("ATOM") and ln[12:16].strip() == "CA"]
    return sum(vals) / len(vals) if vals else None


def ca_chain(pdb_text):
    """CA coordinates of the first chain, in file order."""
    return [(float(ln[30:38]), float(ln[38:46]), float(ln[46:54])) for ln in pdb_text.splitlines()
            if ln.startswith("ATOM") and ln[12:16].strip() == "CA"]


def ca_steps(cas):
    """Distances between consecutive CA atoms (a real backbone: 3.8 A everywhere)."""
    return [sum((a - b) ** 2 for a, b in zip(p, q)) ** 0.5 for p, q in zip(cas, cas[1:])]


def plddt_fraction(pdb_text):
    """Mean CA B-factor as a 0..1 fraction (ESMFold writes pLDDT as 0..1 or 0..100 depending on the version)."""
    mean = mean_plddt(pdb_text)
    if mean is None:
        return None
    return mean / 100.0 if mean > 1.5 else mean


def fail(msg):
    print(f"FAIL: {msg}")
    sys.exit(1)


def main(argv):
    args = [a for a in argv if a]
    if len(args) < 2:
        print(__doc__)
        return 2
    model, base = args[0], args[1].rstrip("/")
    msa = args[args.index("--msa") + 1] if "--msa" in args else ""
    code, health = http("GET", base + "/v1/health/ready", timeout=15)
    if code != 200:
        fail(f"/v1/health/ready -> HTTP {code}: {health.get('error') or health.get('status')}")
    hw = health.get("hardware") or {}
    print(f"ready: {health.get('model')} on {health.get('device')}; GPU: "
          f"{[g.get('name') for g in hw.get('gpu', [])] or 'none'}")
    if model not in PATHS:
        print("OK: container healthy (no prediction test defined for this model)")
        return 0

    t0 = time.time()
    if model == "alphafold2":
        body = {"sequence": UBIQUITIN, "num_models": 1, "num_recycles": 3}
        if msa:
            body["msa_mode"] = msa
        code, out = http("POST", base + PATHS[model], body, timeout=7200)
        if code != 200:
            fail(f"HTTP {code}: {out.get('detail') or out}")
        plddt = mean_plddt((out.get("pdbs") or [""])[0])
        scores = (out.get("scores") or [{}])[0]
        print(f"alphafold2: {time.time() - t0:.0f} s, msa_mode={out.get('msa_mode')}, mean pLDDT="
              f"{plddt and round(plddt, 1)}, pTM={scores.get('ptm')}")
        if plddt is None:
            fail("no CA atoms in the returned PDB")
        if msa == "colabfold":
            if out.get("msa_mode") != "colabfold_server":
                fail(f"asked for the ColabFold MSA server but the container used '{out.get('msa_mode')}'")
            if plddt < 80:
                fail(f"mean pLDDT {plddt:.1f} < 80 for ubiquitin with an MSA: the alignment did not help")
        elif out.get("msa_mode") == "single_sequence":
            print("note: single-sequence run, lower accuracy by design; use --msa colabfold for full AlphaFold2 quality")
    elif model == "esmfold":
        code, out = http("POST", base + PATHS[model], {"sequence": UBIQUITIN}, timeout=3600)
        if code != 200:
            fail(f"HTTP {code}: {out.get('detail') or out}")
        pdb = (out.get("pdbs") or [""])[0]
        cas, frac = ca_chain(pdb), plddt_fraction(pdb)
        steps = ca_steps(cas)
        print(f"esmfold: {time.time() - t0:.0f} s, {len(cas)} residues, mean pLDDT {frac and round(frac * 100, 1)}, "
              f"CA-CA max {max(steps, default=0):.2f} A")
        if len(cas) != len(UBIQUITIN):
            fail(f"expected {len(UBIQUITIN)} residues, got {len(cas)}")
        if frac is None or frac < 0.7:
            fail("mean pLDDT below 70 for ubiquitin: the prediction is not sane")
        if max(steps) > 4.3:
            fail("not a connected backbone")
    elif model == "rfdiffusion":
        body = {"contigs": "60-60", "num_designs": 1, "diffusion_steps": 50}
        code, out = http("POST", base + PATHS[model], body, timeout=7200)
        if code != 200:
            fail(f"HTTP {code}: {out.get('detail') or out}")
        pdbs = out.get("pdbs") or []
        if not pdbs:
            fail("no design in the answer")
        cas = ca_chain(pdbs[0])
        steps = ca_steps(cas)
        mean = sum(steps) / len(steps) if steps else 0.0
        print(f"rfdiffusion: {time.time() - t0:.0f} s, {len(pdbs)} design(s), {len(cas)} residues, "
              f"CA-CA {mean:.2f} A (max {max(steps, default=0):.2f})")
        if len(cas) != 60:
            fail(f"asked for a 60-residue backbone, got {len(cas)}")
        if not 3.7 <= mean <= 3.9 or max(steps) > 4.3:
            fail("not a connected protein backbone (CA-CA distances should be 3.8 A)")
    else:  # chai1
        body = {"sequence": UBIQUITIN, "num_trunk_recycles": 1, "num_diffn_timesteps": 50, "seed": 1}
        code, out = http("POST", base + PATHS[model], body, timeout=7200)
        if code != 200:
            fail(f"HTTP {code}: {out.get('detail') or out}")
        structs = out.get("structures") or []
        if not structs or "_atom_site" not in structs[0].get("structure", ""):
            fail("no mmCIF structure in the answer")
        best = (out.get("scores") or [{}])[0]
        print(f"chai1: {time.time() - t0:.0f} s, {len(structs)} models, best aggregate_score="
              f"{best.get('aggregate_score')}, pTM={best.get('ptm')}")
        ptm = best.get("ptm")
        if ptm is not None and ptm < 0.5:
            fail(f"pTM {ptm} < 0.5 for ubiquitin: the prediction is not sane")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
