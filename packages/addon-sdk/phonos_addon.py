#!/usr/bin/env python3
"""
Phonos add-on SDK command-line tool.

    python packages/addon-sdk/phonos_addon.py new my-addon [--dir PATH]
    python packages/addon-sdk/phonos_addon.py validate PATH
    python packages/addon-sdk/phonos_addon.py pack PATH [-o my-addon.zip]

``new`` copies the starter template, ``validate`` applies the same rules the
server applies on upload, and ``pack`` validates and zips the add-on for
"Upload .zip" in the dashboard's Add Ons page.

The rules live in ``phonos_app/helpers/addon_manifest.py`` (no server
dependencies); this tool imports them from the repository it sits in, or from
the directory given by the PHONOS_ROOT environment variable.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "template")


def _rules():
    root = os.environ.get("PHONOS_ROOT") or os.path.abspath(os.path.join(HERE, "..", ".."))
    path = os.path.join(root, "phonos_app", "helpers", "addon_manifest.py")
    if not os.path.isfile(path):
        sys.exit(f"Cannot find {path}. Run this from a Phonos checkout or set PHONOS_ROOT.")
    import importlib.util
    spec = importlib.util.spec_from_file_location("phonos_addon_manifest", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _collect(folder: str) -> dict:
    files = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in ("node_modules", "__pycache__")]
        for fn in filenames:
            if fn.startswith(".") or fn.endswith(".zip"):
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, folder).replace(os.sep, "/")
            with open(full, "rb") as fh:
                files[rel] = fh.read()
    return files


def cmd_new(args) -> int:
    rules = _rules()
    if not rules.ID_RE.match(args.id):
        print(f"error: '{args.id}' is not a valid add-on id (lowercase letters, digits, '-')", file=sys.stderr)
        return 2
    dest = os.path.join(args.dir or os.getcwd(), args.id)
    if os.path.exists(dest):
        print(f"error: {dest} already exists", file=sys.stderr)
        return 2
    shutil.copytree(TEMPLATE, dest)
    mpath = os.path.join(dest, "addon.json")
    with open(mpath, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    manifest["id"] = args.id
    manifest["name"] = args.name or args.id.replace("-", " ").title()
    with open(mpath, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")
    print(f"Created {dest}\nEdit index.html, then: python {os.path.relpath(__file__)} pack {dest}")
    return 0


def _validate(folder: str):
    rules = _rules()
    try:
        return rules.validate_package(_collect(folder))
    except rules.ManifestError as e:
        print(f"{folder}: not a valid add-on", file=sys.stderr)
        for err in e.errors:
            print(f"  - {err}", file=sys.stderr)
        return None


def cmd_validate(args) -> int:
    result = _validate(args.path)
    if not result:
        return 1
    manifest, files = result
    print(f"OK  {manifest['id']} {manifest['version']} — {len(files)} files, "
          f"permissions: {', '.join(manifest['permissions']) or 'none'}")
    return 0


def cmd_pack(args) -> int:
    result = _validate(args.path)
    if not result:
        return 1
    manifest, files = result
    out = args.output or f"{manifest['id']}-{manifest['version']}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in sorted(files):
            zf.writestr(f"{manifest['id']}/{rel}", files[rel])
    print(f"Wrote {out} — upload it on the Add Ons page (My Add Ons → Upload .zip).")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="phonos_addon", description="Phonos add-on SDK tool")
    sub = p.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("new", help="create an add-on from the starter template")
    n.add_argument("id")
    n.add_argument("--name")
    n.add_argument("--dir")
    n.set_defaults(func=cmd_new)
    v = sub.add_parser("validate", help="check an add-on folder")
    v.add_argument("path")
    v.set_defaults(func=cmd_validate)
    k = sub.add_parser("pack", help="validate and zip an add-on folder")
    k.add_argument("path")
    k.add_argument("-o", "--output")
    k.set_defaults(func=cmd_pack)
    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
