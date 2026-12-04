#!/usr/bin/env bash
# Single source of truth for the Phonos release version.
#
# The version lives in two files that the release pipeline requires to agree
# (.github/workflows/release.yml fails the release if they differ):
#   - phonos_app/version.py   APP_VERSION = "X.Y.Z"   (read by the app and the in-app updater)
#   - pyproject.toml          version = "X.Y.Z"        (the Python package version)
#
# Usage:
#   scripts/release-version.sh get          print the current version
#   scripts/release-version.sh check        exit non-zero unless both files agree and are valid semver
#   scripts/release-version.sh set X.Y.Z    rewrite both files to the new version
#
# Semver accepted: X.Y.Z or X.Y.Z-prerelease (e.g. 1.6.0 or 1.6.0-rc.1).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION_PY="${ROOT}/phonos_app/version.py"
PYPROJECT="${ROOT}/pyproject.toml"
SEMVER='^[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9._-]+)?$'

read_version_py() { sed -n 's/^APP_VERSION = "\(.*\)"$/\1/p' "$VERSION_PY"; }
read_pyproject()  { sed -n 's/^version = "\(.*\)"$/\1/p' "$PYPROJECT"; }

cmd="${1:-check}"

case "$cmd" in
  get)
    read_version_py
    ;;

  check)
    app="$(read_version_py)"
    proj="$(read_pyproject)"
    if [[ -z "$app" ]]; then echo "could not read APP_VERSION from $VERSION_PY" >&2; exit 1; fi
    if [[ -z "$proj" ]]; then echo "could not read version from $PYPROJECT" >&2; exit 1; fi
    if [[ ! "$app" =~ $SEMVER ]]; then echo "APP_VERSION '$app' is not valid semver (X.Y.Z or X.Y.Z-prerelease)" >&2; exit 1; fi
    if [[ "$app" != "$proj" ]]; then
      echo "version mismatch: phonos_app/version.py ($app) != pyproject.toml ($proj)" >&2
      echo "run: scripts/release-version.sh set <version>" >&2
      exit 1
    fi
    echo "version OK: $app"
    ;;

  set)
    new="${2:-}"
    if [[ ! "$new" =~ $SEMVER ]]; then
      echo "usage: scripts/release-version.sh set X.Y.Z[-prerelease]" >&2
      exit 1
    fi
    # Rewrite the single line in each file; fail if the expected line is absent.
    python3 - "$VERSION_PY" "$PYPROJECT" "$new" <<'PY'
import re, sys
version_py, pyproject, new = sys.argv[1], sys.argv[2], sys.argv[3]

def replace_one(path, pattern, repl):
    text = open(path, encoding="utf-8").read()
    updated, n = re.subn(pattern, repl, text, count=1, flags=re.M)
    if n != 1:
        sys.exit(f"could not find the version line to update in {path}")
    open(path, "w", encoding="utf-8").write(updated)

replace_one(version_py, r'^APP_VERSION = ".*"$', f'APP_VERSION = "{new}"')
replace_one(pyproject,  r'^version = ".*"$',       f'version = "{new}"')
PY
    echo "version set to $new in phonos_app/version.py and pyproject.toml"
    ;;

  *)
    echo "usage: scripts/release-version.sh {get|check|set X.Y.Z}" >&2
    exit 1
    ;;
esac
