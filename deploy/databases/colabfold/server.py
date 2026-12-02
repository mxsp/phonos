"""ColabFold / MMseqs2 reference databases for Phonos.

Mirrors sokrypton/ColabFold ``setup_databases.sh`` (MIT), but per database, so the admin
chooses what to download, and nothing starts until ``POST /v1/init``.

Settings (environment, set from the Phonos template):
  PHONOS_DATABASES   comma list of uniref30, envdb, pdb100, pdb_mmcif
  PHONOS_BUILD_INDEX 1 = run ``mmseqs createindex`` (faster searches, ~2x disk)
  PHONOS_DEVICE      cpu | cuda (GPU index layout, needs the GPU mmseqs build)

API:
  GET  /v1/health/live    process up
  GET  /v1/health/ready   200 when every selected database is ready, else 503
  GET  /v1/status         per-database state, disk use, free space, current step
  POST /v1/init           start downloading + indexing the selected databases (idempotent)
  POST /v1/msa            {"sequence": "..."} -> {"a3m": "..."} via colabfold_search
"""
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

DATA = os.environ.get("PHONOS_DATA", "/data")
BASE_URL = "https://opendata.mmseqs.org/colabfold"
UNIREF30 = "uniref30_2302"
ENVDB = "colabfold_envdb_202108"
PDB100 = "pdb100_230517"
PDB_SERVER = os.environ.get("PHONOS_PDB_SERVER", "rsync.wwpdb.org::ftp")
PDB_PORT = os.environ.get("PHONOS_PDB_PORT", "33444")

# Marker file names match setup_databases.sh so an existing ColabFold data folder is recognised.
DATABASES = {
    "uniref30": {"label": "UniRef30 (2302)", "marker": "UNIREF30_READY", "approx_gb": 180},
    "envdb": {"label": "ColabFoldDB environmental (202108)", "marker": "COLABDB_READY", "approx_gb": 900},
    "pdb100": {"label": "PDB100 templates (230517)", "marker": "PDB100_READY", "approx_gb": 30},
    "pdb_mmcif": {"label": "PDB mmCIF structures (rsync)", "marker": "PDB_MMCIF_READY", "approx_gb": 250},
}

log = logging.getLogger("phonos-colabfold-db")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
STATE = {"running": False, "step": "", "error": "", "started": None, "finished": None, "current": None}
_LOCK = threading.Lock()


def selected():
    raw = os.environ.get("PHONOS_DATABASES", "uniref30,envdb,pdb100")
    return [d for d in (x.strip() for x in raw.split(",")) if d in DATABASES]


def build_index():
    return os.environ.get("PHONOS_BUILD_INDEX", "1") == "1"


def gpu():
    return os.environ.get("PHONOS_DEVICE", "cpu") == "cuda"


def _du(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def ready(db):
    return os.path.exists(os.path.join(DATA, DATABASES[db]["marker"]))


def status():
    usage = shutil.disk_usage(DATA) if os.path.isdir(DATA) else None
    dbs = []
    for key in DATABASES:
        if ready(key):
            state = "ready"
        elif STATE["current"] == key:
            state = "downloading"
        elif STATE["error"] and key in selected() and not STATE["running"]:
            state = "failed"
        else:
            state = "missing"
        dbs.append({"id": key, "label": DATABASES[key]["label"], "selected": key in selected(), "state": state,
                    "approx_gb": DATABASES[key]["approx_gb"]})
    return {
        "databases": dbs,
        "running": STATE["running"], "step": STATE["step"], "error": STATE["error"],
        "started": STATE["started"], "finished": STATE["finished"],
        "build_index": build_index(), "device": "cuda" if gpu() else "cpu",
        "disk_used_bytes": _du(DATA) if os.path.isdir(DATA) else 0,
        "disk_free_bytes": usage.free if usage else None,
        "disk_total_bytes": usage.total if usage else None,
        "ready": all(ready(d) for d in selected()) and bool(selected()),
    }


def _run(cmd, step):
    STATE["step"] = step
    log.info("%s: %s", step, " ".join(cmd))
    proc = subprocess.run(cmd, cwd=DATA, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"{step} failed (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-800:]}")


def _fetch(name):
    """Download BASE_URL/name into DATA and unpack tarballs (resumes partial downloads)."""
    _run(["wget", "-q", "-c", f"{BASE_URL}/{name}", "-O", name], f"Downloading {name}")
    if name.endswith(".tar.gz"):
        _run(["tar", "xzf", name], f"Unpacking {name}")
        os.remove(os.path.join(DATA, name))


def _index_args():
    return ["--split", "1", "--index-subset", "2"] if gpu() else []


def steps_for(db):
    """Commands per database, mirroring setup_databases.sh (FAST_PREBUILT_DATABASES=1)."""
    idx = build_index()
    if db == "uniref30":
        out = [("fetch", f"{UNIREF30}.db.tar.gz"), ("fetch", f"{UNIREF30}_newtaxonomy.tar.gz")]
        if idx:
            out.append(("run", ["mmseqs", "createindex", f"{UNIREF30}_db", "tmp1", "--remove-tmp-files", "1"] + _index_args()))
        out += [("run", ["mmseqs", "createbintaxmapping", f"{UNIREF30}_db_mapping", f"{UNIREF30}_db_mapping.bin"]),
                ("run", ["ln", "-sf", f"{UNIREF30}_db_mapping.bin", f"{UNIREF30}_db.idx_mapping"]),
                ("run", ["ln", "-sf", f"{UNIREF30}_db_taxonomy", f"{UNIREF30}_db.idx_taxonomy"])]
        return out
    if db == "envdb":
        out = [("fetch", f"{ENVDB}.db.tar.gz")]
        if idx:
            out.append(("run", ["mmseqs", "createindex", f"{ENVDB}_db", "tmp2", "--remove-tmp-files", "1"] + _index_args()))
        return out
    if db == "pdb100":
        out = [("fetch", f"{PDB100}.fasta.gz"), ("fetch", f"pdb100_foldseek_230517.tar.gz"),
               ("run", ["mmseqs", "createdb", f"{PDB100}.fasta.gz", f"{PDB100}_tmp"]),
               ("run", ["mmseqs", "makepaddedseqdb", f"{PDB100}_tmp", PDB100]),
               ("run", ["mmseqs", "rmdb", f"{PDB100}_tmp"])]
        if idx:
            out.append(("run", ["mmseqs", "createindex", PDB100, "tmp3", "--remove-tmp-files", "1"] + _index_args()))
        return out
    if db == "pdb_mmcif":
        return [("run", ["mkdir", "-p", "pdb/divided", "pdb/obsolete"]),
                ("run", ["rsync", "-rlpt", "-z", "--delete", f"--port={PDB_PORT}",
                         f"{PDB_SERVER}/data/structures/divided/mmCIF/", "pdb/divided"]),
                ("run", ["rsync", "-rlpt", "-z", "--delete", f"--port={PDB_PORT}",
                         f"{PDB_SERVER}/data/structures/obsolete/mmCIF/", "pdb/obsolete"])]
    raise ValueError(db)


def initialise():
    with _LOCK:
        if STATE["running"]:
            return False
        STATE.update(running=True, error="", started=time.time(), finished=None, step="Starting")
    try:
        os.makedirs(DATA, exist_ok=True)
        os.environ["MMSEQS_FORCE_MERGE"] = "1"
        for db in selected():
            if ready(db):
                continue
            STATE["current"] = db
            for kind, arg in steps_for(db):
                if kind == "fetch":
                    _fetch(arg)
                else:
                    _run(arg, f"{DATABASES[db]['label']}: {arg[0]} {arg[1]}")
            open(os.path.join(DATA, DATABASES[db]["marker"]), "w").close()
        STATE["step"] = "Done"
    except Exception as exc:  # noqa: BLE001 - reported through /v1/status
        log.error("Initialisation failed: %s", exc)
        STATE["error"] = str(exc)[:1000]
    finally:
        STATE.update(running=False, current=None, finished=time.time())
    return True


def search(body):
    seq = "".join(str((body or {}).get("sequence") or "").split()).upper()
    if not seq or not re.fullmatch(r"[ACDEFGHIKLMNPQRSTVWYXBZUO]{1,5000}", seq):
        raise ValueError("'sequence' must be a protein sequence (max 5000 residues).")
    if not ready("uniref30"):
        raise ValueError("UniRef30 is not initialised yet.")
    work = tempfile.mkdtemp(prefix="msa-")
    try:
        q = os.path.join(work, "query.fasta")
        with open(q, "w") as fh:
            fh.write(f">query\n{seq}\n")
        cmd = ["colabfold_search", q, DATA, os.path.join(work, "out"), "--mmseqs", "mmseqs",
               "--db1", f"{UNIREF30}_db", "--use-env", "1" if ready("envdb") else "0",
               "--use-templates", "1" if ready("pdb100") else "0"]
        if ready("envdb"):
            cmd += ["--db3", f"{ENVDB}_db"]
        if ready("pdb100"):
            cmd += ["--db2", PDB100]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"colabfold_search failed: {(proc.stderr or proc.stdout)[-800:]}")
        a3ms = [f for f in os.listdir(os.path.join(work, "out")) if f.endswith(".a3m")]
        if not a3ms:
            raise RuntimeError("colabfold_search wrote no .a3m file.")
        with open(os.path.join(work, "out", a3ms[0])) as fh:
            return {"a3m": fh.read(), "databases": [d for d in ("uniref30", "envdb", "pdb100") if ready(d)]}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def create_app():
    from fastapi import Body, FastAPI, HTTPException
    from fastapi.responses import JSONResponse

    app = FastAPI(title="Phonos ColabFold databases")
    one_search = threading.Lock()

    @app.get("/v1/health/live")
    def live():
        return {"status": "live"}

    @app.get("/v1/health/ready")
    def health():
        st = status()
        if st["ready"]:
            return {"status": "ready"}
        return JSONResponse({"status": "initialising" if st["running"] else "not initialised"}, status_code=503)

    @app.get("/v1/status")
    def get_status():
        return status()

    @app.post("/v1/init")
    def init():
        if not selected():
            raise HTTPException(422, "No databases selected.")
        started = not STATE["running"]
        if started:
            threading.Thread(target=initialise, daemon=True).start()
        return {"started": started, "running": True}

    @app.post("/v1/msa")
    def msa(body: dict = Body(...)):
        try:
            with one_search:
                return search(body)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, str(exc))

    return app


try:
    app = create_app()
except ImportError:  # fastapi missing (tests import this module without it)
    app = None
