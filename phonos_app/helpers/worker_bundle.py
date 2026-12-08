"""Setup and standalone scripts for the Local Remote Worker (standard library only).

* ``setup.sh`` / ``setup.ps1``: the control scripts in ``deploy/remote-worker/``; they fetch the worker from
  Phonos (or from next to themselves).
* ``standalone.sh`` / ``standalone.ps1``: the same scripts with ``phonos_local_worker.py`` embedded
  (base64, inside comments), so one file installs and runs a worker on a machine with no other download.

Phonos serves them with its own URL filled in (``/api/remote-workers/v1/<kind>``); for offline use,
``python deploy/remote-worker/build_standalone.py`` writes the standalone files. That script loads this
module straight from its file, so nothing here may import the Phonos package.
"""
from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path
from typing import Dict, Optional

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_DIR = ROOT / "deploy" / "remote-worker"
WORKER = ROOT / "phonos_local_worker.py"
SOURCES = {"setup.sh": "phonos-worker.sh", "setup.ps1": "phonos-worker.ps1",
           "standalone.sh": "phonos-worker.sh", "standalone.ps1": "phonos-worker.ps1"}
DOWNLOAD_NAMES = {"setup.sh": "phonos-worker.sh", "setup.ps1": "phonos-worker.ps1",
                  "standalone.sh": "phonos-worker-standalone.sh", "standalone.ps1": "phonos-worker-standalone.ps1"}
BEGIN, END = "__PHONOS_WORKER_B64_BEGIN__", "__PHONOS_WORKER_B64_END__"
URL_PLACEHOLDER = "__PHONOS_URL__"
_URL_SAFE = re.compile(r"^https?://[A-Za-z0-9.\-]+(:\d{1,5})?$|^https?://\[[0-9A-Fa-f:.]+\](:\d{1,5})?$")


def worker_info(source: Optional[bytes] = None) -> Dict[str, str]:
    src = WORKER.read_bytes() if source is None else source
    m = re.search(rb'^WORKER_VERSION = "([^"]+)"', src, re.M)
    return {"version": m.group(1).decode() if m else "?", "sha256": hashlib.sha256(src).hexdigest()}


def build(kind: str, server_url: str = "") -> Optional[str]:
    """The script for ``kind``. ``server_url`` is written in only when it is a plain scheme://host[:port]
    (it ends up inside a script the user runs)."""
    name = SOURCES.get(kind)
    if not name or not (SCRIPT_DIR / name).is_file():
        return None
    text = (SCRIPT_DIR / name).read_text(encoding="utf-8")
    url = (server_url or "").strip().rstrip("/")
    if url and _URL_SAFE.match(url):
        text = text.replace(URL_PLACEHOLDER, url)
    if not kind.startswith("standalone"):
        return text
    if not WORKER.is_file():
        return None
    src = WORKER.read_bytes()
    info = worker_info(src)
    b64 = base64.encodebytes(src).decode("ascii")  # 76-character lines
    label = f"phonos_local_worker.py {info['version']} (sha256 {info['sha256']})"
    if kind.endswith(".sh"):
        lines = [f"# ---- embedded {label}: unpacked by 'setup'; every line is a comment ----", f"#{BEGIN}"]
        lines += [f"#{ln}" for ln in b64.splitlines()] + [f"#{END}"]
        return text.rstrip("\n") + "\n\n" + "\n".join(lines) + "\n"
    # PowerShell parses the whole file, so the payload sits inside a comment block (base64 never contains "#>")
    return text.rstrip("\n") + f"\n\n# ---- embedded {label}: unpacked by 'setup' ----\n<#\n{BEGIN}\n{b64}{END}\n#>\n"
