"""CLI:
  python -m models_broker serve
  python -m models_broker key create --name "lab-xyz" --budget 50 [--concurrent 2]
  python -m models_broker key list
  python -m models_broker key revoke <key-id>
  python -m models_broker offers <model>
"""
from __future__ import annotations

import argparse
import json
import os

from .store import Store


def main() -> None:
    p = argparse.ArgumentParser(prog="models_broker")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    k = sub.add_parser("key")
    ks = k.add_subparsers(dest="action", required=True)
    c = ks.add_parser("create")
    c.add_argument("--name", required=True)
    c.add_argument("--budget", type=float, required=True, help="USD the key may spend on GPU time")
    c.add_argument("--concurrent", type=int, default=2)
    ks.add_parser("list")
    r = ks.add_parser("revoke")
    r.add_argument("key_id")
    o = sub.add_parser("offers")
    o.add_argument("model")
    a = p.parse_args()

    if a.cmd == "serve":
        from .app import main as serve

        serve()
        return
    if a.cmd == "offers":
        from .catalog import MODELS
        from .offers import rank_offers

        print(json.dumps(rank_offers(MODELS[a.model]["min_vram_gb"]), indent=2))
        return
    store = Store(os.environ.get("BROKER_DB", "broker.db"))
    if a.action == "create":
        token = store.create_key(a.name, a.budget, a.concurrent)
        print("API key (shown once, store it in the Phonos instance):")
        print(token)
    elif a.action == "list":
        print(json.dumps(store.list_keys(), indent=2))
    elif a.action == "revoke":
        store.revoke_key(a.key_id)
        print("revoked")


if __name__ == "__main__":
    main()
