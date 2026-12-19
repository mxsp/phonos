#!/usr/bin/env python3
"""Manage the FyreFly Cloud verified-model list on a relay (offline, straight on the relay's production database).

    ffc_verify.py list                       every model the pool could run, and whether it is verified
    ffc_verify.py trial  chai1 [minutes]     let keys run it for a while so the check can happen (not listed yet)
    ffc_verify.py verify chai1 --gpu "RTX PRO 6000" --note "smoke_test: pTM 0.8"
    ffc_verify.py unverify chai1

Run it as the relay user with the relay's environment, from the release folder (same path ``phonos accounts`` uses):

    set -a; . ~/.config/fyrefly-cloud/cloud.env; set +a; cd ~/fyrefly-cloud/app
    ~/fyrefly-cloud/venv/bin/python scripts/ffc_verify.py list

``verify`` records the model's CURRENT recipe hash: change the Dockerfile, server.py or the shared phonos_server.py and
the model drops out of the list until it is verified again. See ``phonos_app/helpers/ffc_verified.py``.
"""
import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _context(data_dir: str):
    from phonos_app import launcher

    base = Path(data_dir).expanduser().resolve()
    launcher._configure_env_before_import("production", launcher._mode_data_dir(base, "production"))  # noqa: SLF001
    launcher._ensure_sys_path()  # noqa: SLF001
    from production.main import app, ensure_database

    ensure_database()
    return app


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["list", "trial", "verify", "unverify"])
    ap.add_argument("model", nargs="?")
    ap.add_argument("minutes", nargs="?", type=float, default=120.0)
    ap.add_argument("--data-dir", default=os.path.expanduser("~/.local/share/fyrefly-cloud"))
    ap.add_argument("--gpu", default="")
    ap.add_argument("--note", default="")
    ap.add_argument("--by", default=os.environ.get("USER", "cli"))
    args = ap.parse_args(argv)
    if args.action != "list" and not args.model:
        ap.error(f"{args.action} needs a model id")
    app = _context(args.data_dir)
    from phonos_app.helpers import ffc_verified as fv
    from phonos_app.helpers.database import get_db

    with app.app_context():
        db = get_db()
        try:
            if args.action == "trial":
                print(f"{args.model}: trial open for {args.minutes:g} min (until {fv.begin_trial(db, args.model, args.minutes):.0f})")
            elif args.action == "verify":
                rec = fv.mark(db, args.model, by=args.by, basis="smoke", gpu=args.gpu, note=args.note)
                print(f"{args.model}: verified (recipe {rec['recipe']})")
            elif args.action == "unverify":
                fv.unmark(db, args.model)
                print(f"{args.model}: withdrawn")
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"{'model':<24}{'state':<11}{'basis':<8}{'by':<10}note")
        for m in fv.listing(db):
            flag = " (quality check required)" if m["quality_check_required"] and m["status"] != "verified" else ""
            print(f"{m['id']:<24}{m['status']:<11}{(m['basis'] or '-'):<8}{(m['by'] or '-'):<10}{m['note'] or ''}{flag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
