"""Unified Playground & Production launcher for Phonos (CLI, Docker, and Executable).

Supports isolated localnet deployments out of the box (modeled on Gimel):

* **playground** — Pre-seeded sandbox lab ("Phonos Sandbox Lab") in ``<base>/playground``
  with SQLite, demo credentials printed on startup, a pre-loaded 3D mini-protein PDB
  structure & starter Python notebook, and ``--reset`` support (default port ``5040``).
* **production** — Clean production database in ``<base>/production`` (or PostgreSQL
  via ``DATABASE_URL``), optional initial admin bootstrap via ``--admin-user`` /
  ``--admin-password`` (or browser First-Run Setup Wizard at ``/setup``), default port ``5041``.
* **both** — Starts Playground (``:5040``) and Production (``:5041``) side by side in
  isolated subprocesses.
* **setup-ui** — Starts the zero-dependency guided Browser GUI Installer.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Literal

Mode = Literal["playground", "production", "both", "setup-ui"]

DEFAULT_HOST = "0.0.0.0"
PLAYGROUND_PORT = 5040
PRODUCTION_PORT = 5041

DEMO_ADMIN_USER = "demo"
DEMO_SCIENTIST_USER = "marie"

# Compact folded alpha-helical mini-protein structure (Trp-cage motif, 20 residues) with realistic pLDDT B-factors
DEMO_PDB_CONTENT = """HEADER    DE NOVO DESIGN / MINI-PROTEIN           25-NOV-26   PHNS
TITLE     PHONOS SANDBOX MINI-PROTEIN (TRP-CAGE FOLD WITH PLDDT CONFIDENCE)
ATOM      1  N   ASN A   1      -8.901   4.127  -0.555  1.00 84.20           N
ATOM      2  CA  ASN A   1      -8.608   3.135  -1.618  1.00 86.50           C
ATOM      3  C   ASN A   1      -7.117   2.964  -1.897  1.00 87.10           C
ATOM      4  O   ASN A   1      -6.632   1.848  -2.092  1.00 86.80           O
ATOM      5  N   LEU A   2      -6.379   4.109  -1.922  1.00 91.40           N
ATOM      6  CA  LEU A   2      -4.923   4.102  -2.164  1.00 92.80           C
ATOM      7  C   LEU A   2      -4.161   3.289  -1.119  1.00 93.10           C
ATOM      8  O   LEU A   2      -3.194   2.593  -1.432  1.00 92.90           O
ATOM      9  N   TYR A   3      -4.588   3.382   0.138  1.00 94.60           N
ATOM     10  CA  TYR A   3      -3.952   2.633   1.224  1.00 95.20           C
ATOM     11  C   TYR A   3      -4.165   1.127   1.076  1.00 95.40           C
ATOM     12  O   TYR A   3      -3.235   0.349   1.281  1.00 95.10           O
ATOM     13  N   ILE A   4      -5.388   0.718   0.728  1.00 96.10           N
ATOM     14  CA  ILE A   4      -5.712  -0.696   0.548  1.00 96.80           C
ATOM     15  C   ILE A   4      -4.812  -1.362  -0.492  1.00 96.40           C
ATOM     16  O   ILE A   4      -4.198  -2.398  -0.228  1.00 96.20           O
ATOM     17  N   GLN A   5      -4.738  -0.761  -1.678  1.00 94.90           N
ATOM     18  CA  GLN A   5      -3.912  -1.298  -2.762  1.00 94.30           C
ATOM     19  C   GLN A   5      -2.442  -1.084  -2.428  1.00 93.80           C
ATOM     20  O   GLN A   5      -1.624  -1.988  -2.612  1.00 93.50           O
ATOM     21  N   TRP A   6      -2.108   0.112  -1.938  1.00 97.20           N
ATOM     22  CA  TRP A   6      -0.732   0.468  -1.578  1.00 97.60           C
ATOM     23  C   TRP A   6      -0.212  -0.412  -0.448  1.00 97.10           C
ATOM     24  O   TRP A   6       0.948  -0.824  -0.478  1.00 96.90           O
ATOM     25  N   LEU A   7      -1.078  -0.708   0.522  1.00 95.30           N
ATOM     26  CA  LEU A   7      -0.712  -1.548   1.662  1.00 94.70           C
ATOM     27  C   LEU A   7       0.128  -2.748   1.232  1.00 92.40           C
ATOM     28  O   LEU A   7       1.112  -3.092   1.888  1.00 91.80           O
ATOM     29  N   LYS A   8      -0.262  -3.382   0.128  1.00 88.50           N
ATOM     30  CA  LYS A   8       0.462  -4.542  -0.382  1.00 86.20           C
ATOM     31  C   LYS A   8       1.942  -4.238  -0.612  1.00 83.40           C
ATOM     32  O   LYS A   8       2.768  -5.142  -0.528  1.00 82.10           O
ATOM     33  N   ASP A   9       2.272  -2.972  -0.892  1.00 76.40           N
ATOM     34  CA  ASP A   9       3.658  -2.568  -1.142  1.00 72.80           C
ATOM     35  C   ASP A   9       4.212  -1.692  -0.018  1.00 68.50           C
ATOM     36  O   ASP A   9       5.418  -1.442   0.042  1.00 66.90           O
ATOM     37  N   GLY A  10       3.328  -1.228   0.862  1.00 63.20           N
ATOM     38  CA  GLY A  10       3.738  -0.382   1.978  1.00 61.50           C
ATOM     39  C   GLY A  10       4.428   0.892   1.522  1.00 64.80           C
ATOM     40  O   GLY A  10       5.318   1.412   2.192  1.00 65.20           O
ATOM     41  N   GLY A  11       4.012   1.392   0.362  1.00 74.10           N
ATOM     42  CA  GLY A  11       4.598   2.612  -0.182  1.00 78.60           C
ATOM     43  C   GLY A  11       3.612   3.762  -0.092  1.00 82.30           C
ATOM     44  O   GLY A  11       2.428   3.588  -0.392  1.00 83.90           O
ATOM     45  N   PRO A  12       4.082   4.952   0.312  1.00 87.40           N
ATOM     46  CA  PRO A  12       3.218   6.128   0.428  1.00 89.10           C
ATOM     47  C   PRO A  12       1.882   5.862   1.118  1.00 90.20           C
ATOM     48  O   PRO A  12       0.852   6.442   0.772  1.00 90.50           O
END
"""


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _ensure_sys_path() -> None:
    root = str(_repo_root())
    prod = str(_repo_root() / "production")
    for p in (prod, root):
        if p not in sys.path:
            sys.path.insert(0, p)


def _ensure_valid_stdio(base_dir: Path) -> None:
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_dir = (
            Path(os.environ.get("LOCALAPPDATA", str(base_dir))) / "Phonos" / "logs"
            if os.name == "nt"
            else base_dir / "logs"
        )
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = (log_dir / "phonos-launcher.log").open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_file  # type: ignore[assignment]
        if sys.stderr is None:
            sys.stderr = log_file  # type: ignore[assignment]
    except OSError:
        devnull = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = devnull  # type: ignore[assignment]
        if sys.stderr is None:
            sys.stderr = devnull  # type: ignore[assignment]


def _default_base_dir() -> Path:
    env_dir = os.environ.get("PHONOS_BASE_DATA") or os.environ.get("PHONOS_HOME")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    explicit_data = os.environ.get("PHONOS_DATA_DIR")
    if explicit_data:
        return Path(explicit_data).expanduser().resolve()
    if getattr(sys, "frozen", False):
        if os.name == "nt":
            return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Phonos" / "data"
        return Path.home() / ".local" / "share" / "phonos"
    return (_repo_root() / ".data").resolve()


def _mode_data_dir(base: Path, mode: Literal["playground", "production"]) -> Path:
    if base.name in ("playground", "production") or os.environ.get("PHONOS_DATA_EXACT") == "1":
        target = base
    else:
        target = base / mode
    target.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target, 0o700)
    except OSError:
        pass
    return target


def _ensure_key_file(data_dir: Path, filename: str, env_var: str) -> str:
    existing = os.environ.get(env_var, "").strip()
    if existing and len(existing) >= 32:
        return existing
    key_file = data_dir / filename
    if key_file.is_file():
        key = key_file.read_text(encoding="utf-8").strip()
        if len(key) >= 32:
            os.environ[env_var] = key
            return key
    key = secrets.token_urlsafe(48)
    key_file.write_text(key, encoding="utf-8")
    try:
        os.chmod(key_file, 0o600)
    except OSError:
        pass
    os.environ[env_var] = key
    return key


def _postgres_url_reachable(db_url: str) -> bool:
    import socket
    from urllib.parse import urlparse
    try:
        parsed = urlparse(db_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 5432
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def _ensure_redis(base_dir: Path, mode: str | None) -> None:
    """Point REDIS_* at a working Redis, starting a Phonos-managed one if needed (see redis_bootstrap)."""
    _ensure_sys_path()
    try:
        from phonos_app.helpers.redis_bootstrap import ensure_redis
    except Exception as exc:  # noqa: BLE001
        print(f"[Phonos] Redis bootstrap unavailable: {exc}", file=sys.stderr)
        return
    result = ensure_redis(base_dir, mode)
    if result["backend"] == "memory":
        print(f"[Phonos] No Redis available ({result['detail']}). Running with the in-memory single-process "
              "fallback: queued jobs need Redis. Install Docker or redis-server, or set REDIS_HOST/REDIS_PASSWORD.",
              file=sys.stderr)
    elif result["backend"] != "skipped":
        print(f"[Phonos] Redis: {result['backend']} {result['detail']}", file=sys.stderr)
    if result["backend"] not in ("skipped", "memory"):
        _rebind_redis()


def _autofix_dependencies(base_dir: Path, mode: str | None) -> None:
    """When "install automatically at start" is on (Server Settings → Dependencies or PHONOS_AUTO_INSTALL=1),
    install missing dependencies and relaunch services before the app starts. Never blocks startup on errors."""
    _ensure_sys_path()
    try:
        from phonos_app.helpers.dep_installer import autofix_on_launch

        autofix_on_launch(base_dir, mode)
    except Exception as exc:  # noqa: BLE001
        print(f"[Phonos] Automatic dependency install skipped: {exc}", file=sys.stderr)


def _rebind_production_pools() -> None:
    """The MRS runtime and node_utils build their own Redis pools at import time. When they were imported before
    the managed Redis was chosen, those pools have no password and the 15-minute metrics job failed with
    "HELLO must be called with the client already authenticated" (seen 57 times on :5041, 2026-12-17/18)."""
    try:
        import redis
    except Exception:  # noqa: BLE001
        return
    target = {"host": os.environ["REDIS_HOST"], "port": int(os.environ.get("REDIS_PORT") or 6379),
              "db": int(os.environ.get("REDIS_DB") or 0), "password": os.environ.get("REDIS_PASSWORD") or None}
    rt = sys.modules.get("production.mrs_service.runtime")
    if rt is not None and hasattr(rt, "_build_redis_pool_kwargs"):
        try:
            for attr, decode in (("redis_pool", True), ("redis_binary_pool", False)):
                old = getattr(rt, attr, None)
                kwargs = dict(rt._build_redis_pool_kwargs(decode_responses=decode), **target)
                setattr(rt, attr, redis.ConnectionPool(**kwargs))
                if old is not None and hasattr(old, "disconnect"):
                    old.disconnect()
        except Exception as exc:  # noqa: BLE001
            print(f"[Phonos] Could not switch the MRS Redis pool: {exc}", file=sys.stderr)
    nu = sys.modules.get("production.node_utils")
    if nu is not None and hasattr(nu, "_redis_pool_kwargs"):
        try:
            old = getattr(nu, "redis_pool", None)
            nu._redis_pool_kwargs = dict(nu._redis_pool_kwargs, **target)
            nu.redis_pool = redis.ConnectionPool(**nu._redis_pool_kwargs)
            if old is not None and hasattr(old, "disconnect"):
                old.disconnect()
        except Exception as exc:  # noqa: BLE001
            print(f"[Phonos] Could not switch the node Redis pool: {exc}", file=sys.stderr)


def _rebind_redis() -> None:
    """phonos_app.app may already be imported (helpers import it); point its pool at the new Redis."""
    for mod_name in ("production.config", "config"):
        mod = sys.modules.get(mod_name)
        if mod and hasattr(mod, "Config"):
            mod.Config.REDIS_HOST = os.environ["REDIS_HOST"]
            mod.Config.REDIS_PORT = int(os.environ.get("REDIS_PORT") or 6379)
            mod.Config.REDIS_DB = int(os.environ.get("REDIS_DB") or 0)
            mod.Config.REDIS_PASSWORD = os.environ.get("REDIS_PASSWORD")
    _rebind_production_pools()
    app_mod = sys.modules.get("phonos_app.app")
    if not app_mod or not hasattr(app_mod, "_redis_pool_kwargs"):
        return
    try:
        import redis

        kwargs = dict(app_mod._redis_pool_kwargs, host=os.environ["REDIS_HOST"],
                      port=int(os.environ.get("REDIS_PORT") or 6379), db=int(os.environ.get("REDIS_DB") or 0))
        if os.environ.get("REDIS_PASSWORD"):
            kwargs["password"] = os.environ["REDIS_PASSWORD"]
        old = getattr(app_mod, "redis_pool", None)
        app_mod._redis_pool_kwargs = kwargs
        app_mod.redis_pool = redis.ConnectionPool(**kwargs)
        if hasattr(app_mod, "_redis_probe_state"):
            app_mod._redis_probe_state.clear()
        app_mod._redis_fallback_instance = None
        if old is not None and hasattr(old, "disconnect"):
            old.disconnect()
    except Exception as exc:  # noqa: BLE001
        print(f"[Phonos] Could not switch the Redis pool: {exc}", file=sys.stderr)


def _configure_env_before_import(mode: Literal["playground", "production"], data_dir: Path) -> None:
    os.environ["PHONOS_MODE"] = mode
    os.environ["PHONOS_DATA_DIR"] = str(data_dir)
    os.environ.setdefault("LOCAL_LAB_MODE", "true")
    os.environ.setdefault("ENABLE_2FA", "false")
    os.environ.setdefault("REQUIRE_TLS", "false")
    from phonos_app.helpers.tls import https_enabled
    if https_enabled():
        os.environ["SESSION_COOKIE_SECURE"] = "true"
        os.environ["PREFERRED_URL_SCHEME"] = "https"
    os.environ.setdefault("SESSION_COOKIE_SECURE", "false")
    if mode == "production":
        # LAN server default: only loopback + private networks may connect (toggle in Server Settings)
        os.environ.setdefault("PHONOS_LOCALNET_ONLY", "1")
    os.environ.setdefault("GEOBLOCK_ENABLED", "false")
    os.environ.setdefault("DEV", "true" if mode == "playground" else "false")

    job_dir = data_dir / "job_outputs"
    fallback_dir = data_dir / "job_outputs_fallback"
    job_dir.mkdir(parents=True, exist_ok=True)
    fallback_dir.mkdir(parents=True, exist_ok=True)
    os.environ["JOB_OUTPUT_DIR"] = str(job_dir)
    os.environ["JOB_OUTPUT_DIR_FALLBACK"] = str(fallback_dir)

    _ensure_key_file(data_dir, "secret.key", "SECRET_KEY")
    _ensure_key_file(data_dir, "encryption.key", "ENCRYPTION_KEY")

    db_file = (data_dir / "phonos.db").resolve()
    sqlite_url = f"sqlite:///{db_file.as_posix()}"

    existing_db_url = os.environ.get("DATABASE_URL", "").strip()
    use_sqlite = False
    if mode == "playground" or not existing_db_url or existing_db_url.startswith("sqlite:"):
        use_sqlite = True
    elif (
        existing_db_url.startswith(("postgresql://", "postgres://"))
        and os.environ.get("PHONOS_IN_DOCKER") != "1"
        and os.environ.get("PHONOS_STRICT_DB") != "1"
        and not _postgres_url_reachable(existing_db_url)
    ):
        print(
            f"[Phonos] PostgreSQL at DATABASE_URL is not running; using standalone SQLite in {db_file}",
            file=sys.stderr,
        )
        use_sqlite = True

    if use_sqlite:
        os.environ["DATABASE_URL"] = sqlite_url

    base_for_services = data_dir.parent if data_dir.name in ("playground", "production") else data_dir
    _autofix_dependencies(base_for_services, mode)
    _ensure_redis(base_for_services, mode)

    # Sync already-imported Config / Flask app if cli.py was invoked via `python -m phonos_app.cli`
    _ensure_sys_path()
    for mod_name in ("production.config", "config"):
        mod = sys.modules.get(mod_name)
        if mod and hasattr(mod, "Config"):
            cfg = mod.Config
            cfg.DATABASE_URL = os.environ["DATABASE_URL"]
            if use_sqlite:
                cfg.DATABASE_FILE = str(db_file)
            cfg.JOB_OUTPUT_DIR = str(job_dir)
            cfg.JOB_OUTPUT_DIR_FALLBACK = str(fallback_dir)
            cfg.LOCAL_LAB_MODE = os.environ.get("LOCAL_LAB_MODE", "true").lower() == "true"
            cfg.ENABLE_2FA = os.environ.get("ENABLE_2FA", "false").lower() == "true"

    app_mod = sys.modules.get("phonos_app.app")
    if app_mod and hasattr(app_mod, "app"):
        flask_app = app_mod.app
        flask_app.config["DATABASE_URL"] = os.environ["DATABASE_URL"]
        if use_sqlite:
            flask_app.config["DATABASE_FILE"] = str(db_file)
        flask_app.config["JOB_OUTPUT_DIR"] = str(job_dir)
        flask_app.config["JOB_OUTPUT_DIR_FALLBACK"] = str(fallback_dir)
        flask_app.config["SESSION_COOKIE_NAME"] = f"phonos_{mode}_session"


def _seed_playground_demo_project(db, admin_id: int, scientist_id: int, team_id: int | None, data_dir: Path) -> None:
    existing = db.execute(
        "SELECT id FROM projects WHERE creator_id = %s AND name = %s",
        (admin_id, "Trp-Cage Mini-Protein Sandbox"),
    ).fetchone()
    if existing:
        return

    cur = db.execute(
        """
        INSERT INTO projects (team_id, creator_id, name, description, is_private)
        VALUES (%s, %s, %s, %s, 1)
        RETURNING id
        """,
        (
            team_id,
            admin_id,
            "Trp-Cage Mini-Protein Sandbox",
            "Pre-seeded Playground project with a 3D mini-protein structure (pLDDT B-factors) and starter Python notebook.",
        ),
    )
    row = cur.fetchone()
    project_id = int((row["id"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]) if row else cur.lastrowid)

    db.execute(
        "INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, 'Project Manager')",
        (project_id, admin_id),
    )
    db.execute(
        "INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, 'Project Contributor')",
        (project_id, scientist_id),
    )

    proj_folder = data_dir / "job_outputs" / f"project_{project_id}"
    proj_folder.mkdir(parents=True, exist_ok=True)

    pdb_path = proj_folder / "trp_cage_design.pdb"
    pdb_path.write_text(DEMO_PDB_CONTENT, encoding="utf-8")

    nb_payload = {
        "cells": [
            {
                "cell_type": "markdown",
                "metadata": {},
                "source": [
                    "# Phonos Playground — Zero-Docker Molecular Notebook\n",
                    "Run Python, RDKit, and 3D structure helpers directly in the built-in local kernel."
                ],
            },
            {
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": [
                    "# Render a 2D ligand + compute Lipinski descriptors\n",
                    "show_smiles('CC(=O)Oc1ccccc1C(=O)O', width=360, height=220)\n",
                    "\n",
                    "# Render the pre-seeded mini-protein in interactive 3D\n",
                    f"show_structure(r'{pdb_path.as_posix()}', fmt='pdb')\n"
                ],
            },
        ],
        "metadata": {
            "kernelspec": {"display_name": "Python 3 (Local)", "language": "python", "name": "python3"},
            "language_info": {"name": "python"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    nb_path = proj_folder / "sandbox_discovery.ipynb"
    nb_path.write_text(json.dumps(nb_payload, indent=2), encoding="utf-8")

    for fpath, fname, note in (
        (pdb_path, "trp_cage_design.pdb", "Sample folded mini-protein with pLDDT confidence values in B-factor column"),
        (nb_path, "sandbox_discovery.ipynb", "Interactive RDKit + 3D structure starter notebook"),
    ):
        db.execute(
            """
            INSERT INTO files (project_id, creator_id, name, path, size, notes)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (project_id, admin_id, fname, str(fpath), fpath.stat().st_size, note),
        )

    starter_cells = [
        {
            "id": "cell-welcome-md",
            "type": "markdown",
            "source": "# Phonos Playground — Zero-Docker Molecular Notebook\nRun Python, RDKit, and 3D structure helpers directly in the built-in local kernel.",
        },
        {
            "id": "cell-rdkit-3d",
            "type": "code",
            "source": f"# Render a 2D ligand + compute Lipinski descriptors\nshow_smiles('CC(=O)Oc1ccccc1C(=O)O', width=360, height=220)\n\n# Render the pre-seeded mini-protein in interactive 3D\nshow_structure(r'{pdb_path.as_posix()}', fmt='pdb')",
            "outputs": [],
        },
    ]
    try:
        db.execute(
            """
            INSERT INTO notebooks (project_id, user_id, creator_id, name, description, kernel_type, cells)
            VALUES (%s, %s, %s, %s, %s, 'python3', %s)
            """,
            (
                project_id,
                admin_id,
                admin_id,
                "Trp-Cage 3D & RDKit Starter",
                "Pre-seeded interactive molecular discovery notebook",
                json.dumps(starter_cells),
            ),
        )
    except Exception:
        pass
    db.commit()


def _prepare_playground(data_dir: Path, reset: bool) -> tuple[str, str]:
    if reset:
        for suffix in ("", "-wal", "-shm"):
            p = data_dir / f"phonos.db{suffix}"
            if p.exists():
                p.unlink()
        cred_old = data_dir / "demo-login.txt"
        if cred_old.exists():
            cred_old.unlink()
        shutil.rmtree(data_dir / "job_outputs", ignore_errors=True)
        (data_dir / "job_outputs").mkdir(parents=True, exist_ok=True)

    _ensure_sys_path()
    from production.main import app, ensure_database
    from phonos_app.helpers.database import get_db
    from phonos_app.helpers.lab_accounts import (
        ROLE_ADMIN,
        ROLE_SCIENTIST,
        create_local_account,
        ensure_default_lab_team,
        ensure_lab_accounts_schema,
        set_lab_setting,
    )

    ensure_database()
    cred_file = data_dir / "demo-login.txt"

    with app.app_context():
        db = get_db()
        ensure_lab_accounts_schema(db)
        cnt_row = db.execute("SELECT COUNT(*) as cnt FROM users").fetchone()
        has_users = int((cnt_row["cnt"] if isinstance(cnt_row, dict) or hasattr(cnt_row, "keys") else cnt_row[0]) or 0) > 0
        if not has_users:
            demo_pw = f"Phonos-{secrets.token_urlsafe(9)}"
            sci_pw = f"Helix-{secrets.token_urlsafe(9)}"
            admin_acct = create_local_account(
                db,
                username=DEMO_ADMIN_USER,
                password=demo_pw,
                system_role=ROLE_ADMIN,
                legal_name="Demo Lab Admin",
                actor="playground-seed",
            )
            team_id = ensure_default_lab_team(db, admin_acct["id"], lab_name="Phonos Sandbox Lab")
            sci_acct = create_local_account(
                db,
                username=DEMO_SCIENTIST_USER,
                password=sci_pw,
                system_role=ROLE_SCIENTIST,
                legal_name="Dr. Marie Curie (Demo)",
                lab_team_role="contributor",
                actor="playground-seed",
            )
            set_lab_setting(db, "is_playground_demo", "1")
            db.commit()
            _seed_playground_demo_project(db, admin_acct["id"], sci_acct["id"], team_id, data_dir)

            cred_file.write_text(
                f"{DEMO_ADMIN_USER}\n{demo_pw}\n# Secondary scientist login: {DEMO_SCIENTIST_USER} / {sci_pw}\n",
                encoding="utf-8",
            )
            try:
                os.chmod(cred_file, 0o600)
            except OSError:
                pass
            return DEMO_ADMIN_USER, demo_pw

    if cred_file.is_file():
        lines = cred_file.read_text(encoding="utf-8").splitlines()
        if len(lines) >= 2:
            return lines[0].strip(), lines[1].strip()
    return DEMO_ADMIN_USER, f"(see {cred_file})"


def _prepare_production(
    admin_user: str,
    admin_password: str,
    admin_name: str,
    lab_name: str,
) -> int:
    _ensure_sys_path()
    from production.main import app, ensure_database
    from phonos_app.helpers.database import get_db
    from phonos_app.helpers.lab_accounts import (
        ROLE_ADMIN,
        check_password_strength,
        create_local_account,
        ensure_default_lab_team,
        ensure_lab_accounts_schema,
        get_lab_setting,
        normalize_username,
    )
    import bcrypt

    ensure_database()
    with app.app_context():
        db = get_db()
        ensure_lab_accounts_schema(db)
        if get_lab_setting(db, "is_playground_demo", "") == "1":
            print(
                "ERROR: The Production data folder contains a Playground demo database. "
                "Please use a clean data directory or PostgreSQL (DATABASE_URL).",
                file=sys.stderr,
            )
            return 2

        cnt_row = db.execute("SELECT COUNT(*) as cnt FROM users").fetchone()
        user_count = int((cnt_row["cnt"] if isinstance(cnt_row, dict) or hasattr(cnt_row, "keys") else cnt_row[0]) or 0)

        username = (
            admin_user
            or os.environ.get("PHONOS_ADMIN_USER", "")
            or os.environ.get("PHONOS_ADMIN_EMAIL", "")
        ).strip()
        pw = (admin_password or os.environ.get("PHONOS_ADMIN_PASSWORD", "")).strip()
        display_name = (admin_name or os.environ.get("PHONOS_ADMIN_NAME", "") or username).strip()

        if username and pw:
            try:
                norm_u = normalize_username(username)
                check_password_strength(pw, username=norm_u)
            except ValueError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 2

            existing = db.execute("SELECT id FROM users WHERE LOWER(username) = %s", (norm_u,)).fetchone()
            if existing:
                uid = int(existing["id"] if isinstance(existing, dict) or hasattr(existing, "keys") else existing[0])
                hashed = bcrypt.hashpw(pw.encode("utf-8"), bcrypt.gensalt())
                db.execute("UPDATE user_credentials SET password = %s, email_verified = 1 WHERE user_id = %s", (hashed, uid))
                db.execute("UPDATE users SET is_admin = 1, system_role = 'admin', is_active = 1 WHERE id = %s", (uid,))
                db.commit()
                ensure_default_lab_team(db, uid, lab_name=lab_name or "Phonos Lab")
                db.commit()
                print(f"[Production] Admin account updated & unlocked: {norm_u}")
            else:
                acct = create_local_account(
                    db,
                    username=norm_u,
                    password=pw,
                    system_role=ROLE_ADMIN,
                    legal_name=display_name or norm_u,
                    actor="cli-bootstrap",
                )
                ensure_default_lab_team(db, acct["id"], lab_name=lab_name or "Phonos Lab")
                db.commit()
                print(f"[Production] Admin account created: {norm_u}")
        elif user_count == 0:
            print(
                "[Production] No user accounts yet — create your first Admin account in the browser at /setup\n"
                "  or via CLI: `phonos accounts add admin --role admin`",
                file=sys.stderr,
            )
    return 0


LOOPBACK_HOST = "127.0.0.1"
ANY_HOSTS = ("0.0.0.0", "::")


def _stored_expose_lan() -> str:
    """"1" / "0" as saved in Server Settings -> Network & Access, "" when never set."""
    try:
        from production.main import app as _app
        from phonos_app.helpers.database import get_db
        from phonos_app.helpers.lab_accounts import get_lab_setting, set_lab_setting

        with _app.app_context():
            db = get_db()
            saved = get_lab_setting(db, "expose_lan", "")
            initial = os.environ.get("PHONOS_INITIAL_EXPOSE_LAN", "")
            if saved == "" and initial in ("0", "1"):
                # Choice made in the browser installer, stored once.
                set_lab_setting(db, "expose_lan", initial)
                db.commit()
                return initial
            return saved
    except Exception as exc:  # noqa: BLE001 - fall back to the default bind
        print(f"[Phonos] Note: could not read the LAN setting: {exc}", file=sys.stderr)
        return ""


def resolve_bind_host(requested: str | None) -> tuple[str, str]:
    """Return ``(host, source)``. Command line beats ``PHONOS_HOST`` beats the saved setting."""
    if requested:
        return requested, "command line"
    env_host = os.environ.get("PHONOS_HOST", "").strip()
    if env_host:
        return env_host, "environment"
    saved = _stored_expose_lan()
    if saved == "0":
        return LOOPBACK_HOST, "setting"
    if saved == "1":
        return DEFAULT_HOST, "setting"
    return DEFAULT_HOST, "default"


def _port_in_use(port: int) -> bool:
    """True when something already accepts connections on this port on this machine."""
    import socket

    for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.5)
                if sock.connect_ex((addr, port)) == 0:
                    return True
        except OSError:
            continue
    return False


def _running_phonos_url(port: int) -> str | None:
    """Base URL of a Phonos server already answering on ``port`` (``/api/version``), else None."""
    import ssl
    import urllib.request

    insecure = ssl.create_default_context()
    insecure.check_hostname = False
    insecure.verify_mode = ssl.CERT_NONE  # self-signed local certificate
    for scheme in ("http", "https"):
        url = f"{scheme}://{LOOPBACK_HOST}:{port}"
        try:
            with urllib.request.urlopen(f"{url}/api/version", timeout=1.5,
                                        context=insecure if scheme == "https" else None) as resp:
                data = json.loads(resp.read(4096).decode("utf-8", "replace") or "{}")
            if isinstance(data, dict) and data.get("version"):
                return url
        except Exception:  # noqa: BLE001 - not Phonos, or not this scheme
            continue
    return None


def _wait_for_port(port: int, seconds: float = 20.0) -> bool:
    """Wait until ``port`` is free (used after an in-app restart). True when it freed up."""
    import time

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _port_in_use(port):
            return True
        time.sleep(0.25)
    return not _port_in_use(port)


def resolve_launch_port(port: int, *, explicit: bool, avoid: tuple[int, ...] = (), label: str = "Phonos",
                        no_browser: bool = False) -> int | None:
    """Pick the port to serve on, or return None when there is nothing left to start.

    * Port free: use it.
    * A Phonos server already answers there: say so, open it in the browser, return None.
    * Another program holds a default port: use the next free one (and say so).
    * Another program holds a port the user chose: explain and fail (``-1``).
    """
    if not _port_in_use(port):
        return port
    existing = _running_phonos_url(port)
    if existing:
        print("=" * 68)
        print(f"  {label} is already running: {existing}")
        print("  Opening it instead of starting a second copy.")
        print("=" * 68)
        if not no_browser and os.environ.get("PHONOS_NO_BROWSER") != "1":
            webbrowser.open(existing)
        return None
    if explicit:
        print(f"ERROR: Port {port} is already used by another program. "
              f"Stop that program or start Phonos with a different --port.", file=sys.stderr)
        return -1
    for candidate in range(port + 1, port + 50):
        if candidate in avoid or _port_in_use(candidate):
            continue
        print(f"[Phonos] Port {port} is used by another program; using port {candidate} instead.", file=sys.stderr)
        return candidate
    print(f"ERROR: No free port found between {port} and {port + 49}. Start Phonos with --port.", file=sys.stderr)
    return -1


def _restart_argv(mode: str, port: int, base_dir: Path, requested_host: str | None) -> list[str]:
    prefix = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "phonos_app.launcher"]
    argv = prefix + ["--mode", mode, "--port", str(port), "--data-dir", str(base_dir), "--no-browser",
                     "--wait-for-port"]
    if requested_host:
        argv += ["--host", requested_host]
    return argv


def run_single(
    mode: Literal["playground", "production"],
    *,
    host: str | None,
    port: int,
    base_dir: Path,
    reset: bool = False,
    no_browser: bool = False,
    init_only: bool = False,
    admin_user: str = "",
    admin_password: str = "",
    admin_name: str = "Administrator",
    lab_name: str = "Phonos Lab",
    explicit_port: bool | None = None,
    wait_for_port: bool = False,
) -> int:
    original_env = dict(os.environ)
    requested_host = host
    if not init_only:
        if wait_for_port:
            if not _wait_for_port(port):
                print(f"ERROR: Port {port} did not become free after the restart.", file=sys.stderr)
                return 1
        else:
            if explicit_port is None:
                explicit_port = port not in (PLAYGROUND_PORT, PRODUCTION_PORT)
            label = "Phonos Playground" if mode == "playground" else "Phonos Production"
            resolved = resolve_launch_port(port, explicit=explicit_port, label=label, no_browser=no_browser)
            if resolved is None:
                return 0
            if resolved == -1:
                return 1
            port = resolved
    _ensure_valid_stdio(base_dir)
    data_dir = _mode_data_dir(base_dir, mode)
    _configure_env_before_import(mode, data_dir)
    _ensure_sys_path()

    from phonos_app.helpers.lab_accounts import local_lan_ips
    from phonos_app.helpers.tls import ensure_self_signed_cert, https_enabled

    use_https = https_enabled()
    scheme = "https" if use_https else "http"

    def _network(requested):
        bind, source = resolve_bind_host(requested)
        os.environ["PHONOS_BIND_HOST_EFFECTIVE"] = bind
        os.environ["PHONOS_BIND_SOURCE"] = source
        os.environ["PHONOS_PORT_EFFECTIVE"] = str(port)  # cloud GPUs reach the worker API here (SSH -R)
        ips = local_lan_ips() if bind in ANY_HOSTS else []
        local = LOOPBACK_HOST if bind in ANY_HOSTS else bind
        ssl = ensure_self_signed_cert(data_dir, ips) if use_https else None
        return bind, source, f"{scheme}://{local}:{port}", [f"{scheme}://{ip}:{port}" for ip in ips], ssl

    if mode == "playground":
        user, password = _prepare_playground(data_dir, reset=reset)
        if init_only:
            return 0
        host, bind_source, local_url, lan_urls, ssl_files = _network(requested_host)
        print("=" * 68)
        print("  PHONOS PLAYGROUND (Sandbox Lab · Pre-Seeded 3D & Notebook)")
        print(f"  Local:    {local_url}/login")
        for lan_url in lan_urls:
            print(f"  LAN:      {lan_url}/login")
        print(f"  Network:  {'exposed to LAN' if host != LOOPBACK_HOST else 'local only'} (from {bind_source})")
        print(f"  Data:     {data_dir}")
        print(f"  Username: {user}")
        print(f"  Password: {password}")
        print("=" * 68)
        open_target = f"{local_url}/login"
    else:
        rc = _prepare_production(admin_user, admin_password, admin_name, lab_name)
        if rc != 0 or init_only:
            return rc
        host, bind_source, local_url, lan_urls, ssl_files = _network(requested_host)
        from production.main import app as _app
        from phonos_app.helpers.database import get_db
        with _app.app_context():
            cnt_row = get_db().execute("SELECT COUNT(*) as cnt FROM users").fetchone()
            needs_setup = int((cnt_row["cnt"] if isinstance(cnt_row, dict) or hasattr(cnt_row, "keys") else cnt_row[0]) or 0) == 0
        entry_path = "/setup" if needs_setup else ""
        setup_token = ""
        if needs_setup:
            # One-time token lets an admin finish /setup from another LAN machine
            setup_token = secrets.token_urlsafe(9)
            os.environ["PHONOS_SETUP_TOKEN"] = setup_token
        print("=" * 68)
        print("  PHONOS PRODUCTION (Self-Hosted Lab Server)")
        print(f"  Local:    {local_url}{entry_path}")
        for lan_url in lan_urls:
            print(f"  LAN:      {lan_url}{entry_path}")
        print(f"  Database: {os.environ.get('DATABASE_URL') or data_dir}")
        print(f"  Network:  {'exposed to LAN' if host != LOOPBACK_HOST else 'local only'} (from {bind_source})")
        print(f"  HTTPS:    {'on (self-signed, ' + str(ssl_files[0]) + ')' if ssl_files else 'off (start with --https to enable)'}")
        print(f"  Access:   {'local network only' if os.environ.get('PHONOS_LOCALNET_ONLY') in ('1', 'true') else 'any network'}")
        if needs_setup:
            print(f"  Setup:    Open {local_url}/setup to create the first Admin")
            print(f"            From another machine, enter setup token: {setup_token}")
        print("=" * 68)
        open_target = f"{local_url}{entry_path}"

    from production.main import app
    from phonos_app import socketio
    from phonos_app.database_updater import start_job_update_listener
    import phonos_app.routes  # noqa: F401

    app.config["SESSION_COOKIE_NAME"] = f"phonos_{mode}_session"
    if use_https:
        app.config["SESSION_COOKIE_SECURE"] = True
    try:
        from phonos_app.helpers.database import get_db as _get_db
        from phonos_app.helpers.runtime_settings import load_network_settings
        from phonos_app.helpers.model_providers import sync_vault_to_env
        with app.app_context():
            load_network_settings(_get_db())
            sync_vault_to_env(_get_db())
    except Exception as exc:  # noqa: BLE001 - never block startup on settings
        print(f"[Phonos] Note: could not apply stored settings: {exc}", file=sys.stderr)
    start_job_update_listener()

    from phonos_app.helpers.restart import register_restart
    register_restart(_restart_argv(mode, port, base_dir, requested_host), original_env)

    if not no_browser and os.environ.get("PHONOS_NO_BROWSER") != "1":
        threading.Timer(1.3, lambda: webbrowser.open(open_target)).start()

    run_kwargs = dict(host=host, port=port, debug=False, use_reloader=False, allow_unsafe_werkzeug=True)
    if ssl_files:
        if getattr(socketio, "async_mode", "") == "eventlet":
            run_kwargs.update(certfile=str(ssl_files[0]), keyfile=str(ssl_files[1]), server_side=True)
        else:
            run_kwargs["ssl_context"] = (str(ssl_files[0]), str(ssl_files[1]))
    socketio.run(app, **run_kwargs)
    return 0


def run_both(
    *,
    host: str | None,
    playground_port: int,
    production_port: int,
    base_dir: Path,
    reset: bool = False,
    no_browser: bool = False,
    admin_user: str = "",
    admin_password: str = "",
    admin_name: str = "",
) -> int:
    _ensure_valid_stdio(base_dir)
    pg_port = resolve_launch_port(playground_port, explicit=playground_port != PLAYGROUND_PORT,
                                  avoid=(production_port,), label="Phonos Playground", no_browser=no_browser)
    prod_port = resolve_launch_port(production_port, explicit=production_port != PRODUCTION_PORT,
                                    avoid=(playground_port, pg_port or 0), label="Phonos Production",
                                    no_browser=no_browser)
    if pg_port == -1 or prod_port == -1:
        return 1
    if pg_port is None and prod_port is None:
        return 0
    if pg_port is None or prod_port is None:
        print("ERROR: One of the two Phonos servers is already running. Stop it first, or start the "
              "other one on its own (phonos playground / phonos production).", file=sys.stderr)
        return 1
    playground_port, production_port = pg_port, prod_port
    # Stop any APScheduler started when phonos_app was imported in this supervisor process
    app_mod = sys.modules.get("phonos_app.app")
    if app_mod and hasattr(app_mod, "scheduler"):
        try:
            app_mod.scheduler.shutdown(wait=False)
        except Exception:
            pass
    if getattr(sys, "frozen", False):
        base_cmd = [sys.executable]
    else:
        base_cmd = [sys.executable, "-m", "phonos_app.launcher"]

    pg_cmd = [
        *base_cmd,
        "--mode", "playground",
        "--port", str(playground_port),
        "--data-dir", str(base_dir),
    ]
    if host:
        pg_cmd += ["--host", host]
    if reset:
        pg_cmd.append("--reset")
    if no_browser:
        pg_cmd.append("--no-browser")

    prod_cmd = [
        *base_cmd,
        "--mode", "production",
        "--port", str(production_port),
        "--data-dir", str(base_dir),
        "--no-browser",
    ]
    if host:
        prod_cmd += ["--host", host]
    if admin_user and admin_password:
        prod_cmd += ["--admin-user", admin_user, "--admin-password", admin_password]
        if admin_name:
            prod_cmd += ["--admin-name", admin_name]

    # Install/start missing dependencies (Docker, Redis, Python packages) once before spawning both children.
    _autofix_dependencies(base_dir, None)
    # Start (or find) the shared Redis once, before both children look for it.
    _ensure_redis(base_dir, None)
    child_env = dict(os.environ, PHONOS_AUTOFIX_DONE="1")
    if getattr(sys, "frozen", False):
        # A server that installs an update on Windows restarts this supervisor, so both servers come back.
        child_env["PHONOS_SUPERVISOR_ARGV"] = json.dumps([sys.executable, *sys.argv[1:]])
    print(f"Starting Phonos Playground (:{playground_port}) and Production (:{production_port}) side by side…")
    procs = [subprocess.Popen(pg_cmd, env=child_env), subprocess.Popen(prod_cmd, env=child_env)]

    def _shutdown(*_args):
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        while all(proc.poll() is None for proc in procs):
            for proc in procs:
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
    except KeyboardInterrupt:
        _shutdown()
    finally:
        _shutdown()
        for proc in procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="phonos-launcher",
        description="Phonos — Unified Playground & Production Launcher",
    )
    p.add_argument(
        "--mode",
        choices=("playground", "production", "both", "setup-ui"),
        default=os.environ.get("PHONOS_MODE", "playground"),
        help="Runtime mode: 'playground' (demo sandbox), 'production' (clean lab), 'both', or 'setup-ui'",
    )
    p.add_argument("--host", default=None, help="Bind address (overrides the Server Settings LAN switch)")
    bind = p.add_mutually_exclusive_group()
    bind.add_argument("--local", dest="host", action="store_const", const=LOOPBACK_HOST, help="This machine only")
    bind.add_argument("--lan", dest="host", action="store_const", const=DEFAULT_HOST, help="Expose to the local network")
    p.add_argument("--port", type=int, default=int(os.environ.get("PHONOS_PORT", "0") or 0))
    p.add_argument("--playground-port", type=int, default=PLAYGROUND_PORT)
    p.add_argument("--production-port", type=int, default=PRODUCTION_PORT)
    p.add_argument("--data-dir", default="", help="Base data directory containing playground/ and production/")
    p.add_argument("--reset", action="store_true", help="Reset Playground database & demo files before start")
    p.add_argument("--init-only", action="store_true", help="Initialize database/accounts and exit without serving")
    p.add_argument(
        "--no-browser",
        action="store_true",
        default=os.environ.get("PHONOS_NO_BROWSER") == "1",
        help="Do not automatically open the web browser",
    )
    p.add_argument("--admin-user", "--admin-email", dest="admin_user", default="")
    p.add_argument("--admin-password", default="")
    p.add_argument("--admin-name", default="Administrator")
    p.add_argument("--lab-name", default=os.environ.get("PHONOS_LAB_NAME", "Phonos Lab"))
    p.add_argument("--https", action="store_true", help="Serve over HTTPS with an auto-generated self-signed certificate")
    # Internal: set by the in-app restart, which relaunches while the old process is still exiting.
    p.add_argument("--wait-for-port", action="store_true", help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "https", False):
        os.environ["PHONOS_HTTPS"] = "1"
    base_dir = Path(args.data_dir).expanduser().resolve() if args.data_dir else _default_base_dir()

    if args.mode == "setup-ui":
        install_script = _repo_root() / "scripts" / "install-ui.py"
        if install_script.is_file():
            cmd = [sys.executable, str(install_script)]
            if args.port:
                cmd += ["--port", str(args.port)]
            if args.no_browser:
                cmd.append("--no-browser")
            return subprocess.call(cmd)
        print("Error: scripts/install-ui.py not found.", file=sys.stderr)
        return 1

    if args.mode == "both":
        return run_both(
            host=args.host,
            playground_port=args.playground_port,
            production_port=args.production_port,
            base_dir=base_dir,
            reset=args.reset,
            no_browser=args.no_browser,
            admin_user=args.admin_user,
            admin_password=args.admin_password,
            admin_name=args.admin_name,
        )

    port = args.port or (PLAYGROUND_PORT if args.mode == "playground" else PRODUCTION_PORT)
    return run_single(
        args.mode,
        host=args.host,
        port=port,
        base_dir=base_dir,
        reset=args.reset,
        no_browser=args.no_browser,
        init_only=args.init_only,
        admin_user=args.admin_user,
        admin_password=args.admin_password,
        admin_name=args.admin_name,
        lab_name=args.lab_name,
        explicit_port=bool(args.port),
        wait_for_port=args.wait_for_port,
    )


if __name__ == "__main__":
    raise SystemExit(main())
