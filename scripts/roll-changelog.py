#!/usr/bin/env python3
"""Move the CHANGELOG's ``[Unreleased]`` entries into a new released version.

Usage:
    scripts/roll-changelog.py NEW_VERSION PREV_VERSION [YYYY-MM-DD] [owner/repo]

Keep-a-Changelog layout is assumed (see CHANGELOG.md). The ``[Unreleased]``
section's entries become ``## [NEW_VERSION] - DATE``; ``[Unreleased]`` is left
empty for the next cycle; and the comparison links at the bottom are updated.
Idempotency is not required - the release-prep workflow runs this once per bump.
"""
from __future__ import annotations

import datetime as _dt
import re
import sys

PATH = "CHANGELOG.md"


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    new = sys.argv[1]
    prev = sys.argv[2]
    date = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else _dt.date.today().isoformat()
    repo = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] else "mxsp/phonos"

    text = open(PATH, encoding="utf-8").read()

    # Split body (version sections) from the trailing link-reference block.
    link_re = re.compile(r"^\[[^\]]+\]:\s+\S+$", re.M)
    first_link = link_re.search(text)
    body = text[:first_link.start()].rstrip() if first_link else text.rstrip()
    links = text[first_link.start():] if first_link else ""

    m = re.search(r"^## \[Unreleased\]\s*?\n(.*?)(?=^## \[|\Z)", body, re.S | re.M)
    if not m:
        print("No '## [Unreleased]' section found in CHANGELOG.md", file=sys.stderr)
        return 1
    entries = m.group(1).strip("\n")
    if not entries.strip():
        entries = "- No user-facing changes recorded."

    new_section = f"## [Unreleased]\n\n## [{new}] - {date}\n\n{entries}\n\n"
    body = body[:m.start()] + new_section + body[m.end():]

    # Rewrite the link references: Unreleased now compares from the new tag,
    # the new version compares from the previous tag, older links are kept.
    base = f"https://github.com/{repo}"
    kept = [ln for ln in links.splitlines()
            if ln.strip() and not re.match(r"^\[Unreleased\]:", ln) and not re.match(rf"^\[{re.escape(new)}\]:", ln)]
    new_links = [
        f"[Unreleased]: {base}/compare/v{new}...HEAD",
        f"[{new}]: {base}/compare/v{prev}...v{new}",
    ] + kept

    open(PATH, "w", encoding="utf-8").write(body.rstrip() + "\n\n" + "\n".join(new_links) + "\n")
    print(f"CHANGELOG rolled: [Unreleased] -> [{new}] - {date}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
