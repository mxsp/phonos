#!/usr/bin/env python3
"""Turn the lessons the hindsight reviewer collected into a *proposed* system-prompt edit.

    python3 scripts/propose_harness.py                      # the ledger, read-only (no model call)
    python3 scripts/propose_harness.py --propose            # ask the model for at most 3 additions, print the diff
    python3 scripts/propose_harness.py --propose --out /tmp/harness.patch
    python3 scripts/propose_harness.py --propose --probe    # also run the harness tests (candidate only, no write)
    python3 scripts/propose_harness.py --propose --apply    # write the diff into harness.py (backup first)

The proposal is never applied by the agent, a turn or a schedule: only this command writes, only with
``--apply``, and it keeps ``harness.py.propose-<timestamp>.bak`` next to the file. "KEEP_BASE" (nothing
passed the checks) is the normal outcome and is printed as such.

The checks between "the model said it" and "the owner sees a diff" live in ``agent/harness_edit.py`` and are
unit-tested: section must exist, text short and imperative, not a near-duplicate, and the prompt must stay
under its length cap.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import tempfile
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
import urllib.parse
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "production"))

HARNESS_PATH = os.path.join(PROJECT_ROOT, "phonos_app", "agent", "harness.py")

SYSTEM = """You maintain the system prompt of Phonos Pandora, a scientific research assistant, using lessons a \
reviewer collected from its own past mistakes. You make the smallest edit that would have prevented a real \
failure. Reply with ONE JSON object and nothing else.

Rules:
- At most 3 additions. Each is ONE sentence, imperative, at most 300 characters.
- Add it to an existing section of the prompt (use a section title exactly as given).
- Only add a rule that changes behaviour: a check to perform, a claim to avoid, a tool to consult first. \
Never restate a rule that is already there, never add background, examples, ids, numbers, names, quotes or \
anything specific to one user, project or paper.
- Evidence: cite the lesson cues a suggestion rests on. If the lessons are one-off facts, contradictory, or \
already covered, propose nothing: {"additions": []} is a good answer (KEEP_BASE).
- The prompt is already long; every sentence competes with the answer for context."""


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default="", help="agent database (default: the app's, from .env / .data)")
    parser.add_argument("--propose", action="store_true", help="ask the configured model for additions")
    parser.add_argument("--apply", action="store_true", help="write the kept additions into harness.py")
    parser.add_argument("--probe", action="store_true", help="run the harness tests on the candidate")
    parser.add_argument("--report", help="write candidate scores, fingerprints and probe status as JSON")
    parser.add_argument("--out", default="", help="write the unified diff to this file instead of stdout only")
    parser.add_argument("--model", default="", help="override the endpoint model for the proposal")
    parser.add_argument("--min-hits", type=int, default=1, help="only lessons seen at least this often")
    return parser.parse_args(argv)


def find_db(explicit: str) -> str:
    if explicit:
        expanded = os.path.expanduser(explicit)
        if not os.path.exists(expanded):
            raise SystemExit(f"Agent database not found: {explicit}")
        return expanded
    env = os.environ.get("DATABASE_FILE") or ""
    if env and os.path.exists(env):
        return env
    data_dir = (
        os.environ.get("PHONOS_BASE_DATA")
        or os.environ.get("PHONOS_HOME")
        or os.environ.get("PHONOS_DATA_DIR")
        or os.path.join(PROJECT_ROOT, ".data")
    )
    for candidate in (
        os.path.join(data_dir, "production", "phonos.db"),
        os.path.join(data_dir, "playground", "phonos.db"),
        os.path.join(PROJECT_ROOT, "phonos.db"),
    ):
        if os.path.exists(candidate):
            return candidate
    raise SystemExit("No agent database found; pass --db.")


def load_lessons(db_path: str, min_hits: int) -> list[dict]:
    encoded = urllib.parse.quote(os.path.abspath(db_path))
    conn = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT cue, lesson, evidence, confidence, hits, shown FROM phonos_agent_lessons "
            "WHERE scope_key = 'harness' AND hits >= ? ORDER BY hits DESC, updated_at DESC LIMIT 40", (max(1, min_hits),)).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()
    return [dict(row) for row in rows]


def digest(rows: list[dict]) -> str:
    if not rows:
        return "No lessons yet: nothing has repeated often enough to propose a prompt change."
    lines = [f"{len(rows)} lesson(s):"]
    for row in rows:
        lines.append(f"- [{row['confidence']}, seen {row['hits']}x, shown {row['shown']}x] {row['lesson']}"
                     + (f"  (when: {row['cue']})" if row.get("cue") else ""))
    return "\n".join(lines)


def ask_model(db_path: str, sections: list[str], rows: list[dict], model_override: str) -> list[dict]:
    """One model call: the section titles + the lesson digest -> ``additions``."""
    sys.path.insert(0, PROJECT_ROOT)
    from phonos_app.agent import hindsight, routing, settings as agent_settings
    from phonos_app.agent.llm import stream_completion
    from phonos_app.helpers.database import SQLiteCompatConnection

    raw_conn = sqlite3.connect(db_path)
    raw_conn.row_factory = sqlite3.Row
    conn = SQLiteCompatConnection(raw_conn)
    try:
        settings = agent_settings.read_settings(conn)
        model = model_override or settings.get("model") or ""
        route = routing.route_for(conn, settings, routing.DEFAULT, model, "harness proposer")
        info = agent_settings.provider(conn, route.profile_arg)
        lessons_text = "\n".join(
            f"- cue: {row['cue']}\n  lesson: {row['lesson']}\n  evidence: {row.get('evidence') or '-'} "
            f"(seen {row['hits']}x, confidence {row['confidence']})" for row in rows)
        user = ("SECTIONS (use one title exactly):\n" + "\n".join(f"- {title}" for title in sections)
                + "\n\nLESSONS:\n" + (lessons_text or "(none)")
                + '\n\nReply as {"additions": [{"section": "...", "text": "...", "cues": ["..."]}]} '
                  'or {"additions": []}.')
        parts: list[str] = []
        for event in stream_completion(db=conn, model=route.model, info=info, profile_id=route.profile_arg,
                                       messages=[{"role": "system", "content": SYSTEM},
                                                 {"role": "user", "content": user}],
                                       temperature=0.2, timeout_s=180, max_tokens=2400, deadline_s=180,
                                       reasoning_effort="low", session_id="phonos-propose-harness"):
            if event.get("type") == "text":
                parts.append(event.get("text") or "")
    finally:
        raw_conn.close()
    text = "".join(parts)
    for data in hindsight._json_objects(text):
        if isinstance(data, dict) and isinstance(data.get("additions"), list):
            return [item for item in data["additions"] if isinstance(item, dict)][:5]
    return []


def _prompt(source: str) -> str:
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "DEFAULT_HARNESS"
                                                for t in node.targets):
            value = ast.literal_eval(node.value)
            if isinstance(value, str):
                return value
    raise ValueError("Missing DEFAULT_HARNESS literal")


def run_probe(candidate: str) -> int:
    # Only the data literal crosses into the test process. Never execute proposed
    # source or put it in the server's import path, even temporarily.
    program = """
import os, sys, pytest
os.environ["PHONOS_DISABLE_SCHEDULER"] = "1"
os.environ["PHONOS_REDIS_MODE"] = "memory"
os.environ.setdefault("ENABLE_COPILOT", "true")
from phonos_app.agent import harness
harness.DEFAULT_HARNESS = sys.stdin.buffer.read().decode("utf-8")
raise SystemExit(pytest.main(sys.argv[1:]))
"""
    try:
        with tempfile.TemporaryDirectory(prefix="pandora-probe-") as data_dir:
            env = dict(os.environ, PHONOS_DATA_DIR=data_dir, DATABASE_URL="sqlite:///" + data_dir + "/probe.db")
            result = subprocess.run(
                [sys.executable, "-c", program, "tests/test_agent_harness.py",
                 "tests/test_agent_hindsight.py", "tests/test_harness_propose.py", "-q"],
                input=_prompt(candidate).encode("utf-8"), cwd=PROJECT_ROOT, timeout=180, env=env,
            )
        return int(result.returncode)
    except subprocess.TimeoutExpired:
        return 124


def install_candidate(path: Path, original: str, candidate: str) -> Path:
    """Stage in the same directory so readers see one complete version."""
    import fcntl

    with path.open("r", encoding="utf-8") as current:
        fcntl.flock(current, fcntl.LOCK_EX)
        if path.read_text(encoding="utf-8") != original:
            raise RuntimeError("The harness changed during evaluation. Review a new diff.")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = path.with_name(f"{path.name}.propose-{stamp}.bak")
        with backup.open("x", encoding="utf-8") as handle:
            handle.write(original)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            staged = Path(handle.name)
            try:
                handle.write(candidate.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
                staged.chmod(path.stat().st_mode & 0o777)
                os.replace(staged, path)
            finally:
                staged.unlink(missing_ok=True)
        return backup


def main(argv=None) -> int:
    args = parse_args(argv)
    db_path = find_db(args.db)
    destinations = [Path(p).resolve() for p in (args.out, args.report) if p]
    protected = {Path(HARNESS_PATH).resolve(), Path(db_path).resolve()}
    if len(set(destinations)) != len(destinations) or protected.intersection(destinations):
        print("Choose distinct output paths separate from the prompt and database.", file=sys.stderr)
        return 2
    rows = load_lessons(db_path, args.min_hits)
    print(f"# lessons from {db_path}\n{digest(rows)}\n")
    from phonos_app.agent import harness_edit as he

    with open(HARNESS_PATH, encoding="utf-8") as handle:
        original_text = handle.read()
    lines = original_text.splitlines()
    titles = list(he.sections(lines))
    if not args.propose:
        print("Run with --propose to ask the model for a candidate edit (nothing is written unless --apply).")
        return 0
    if not rows:
        print("KEEP_BASE: no lessons to base an edit on.")
        return 0
    additions = ask_model(db_path, titles, rows, args.model)
    variants = he.rank_variants(lines, additions, rows)
    selected = variants[0]["indices"]
    candidate, decisions, notes = he.apply_additions(lines, [additions[i] for i in selected])
    print(f"Compared {len(variants)} variants including the baseline. Best evidence score {variants[0]['score']}.")
    print("Decision:" if decisions else "The model proposed nothing.")
    for decision in decisions:
        print("  " + decision.row())
    diff = he.render_diff(lines, candidate)
    print("\n" + (diff or "(no change)\n"))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(diff)
        print(f"Diff written to {args.out}")
    if notes:
        print(notes)
    candidate_text = "\n".join(candidate) + "\n" if selected else original_text
    rc = None
    if selected and (args.probe or args.apply):
        rc = run_probe(candidate_text)
    if args.report:
        report = {"baseline_sha256": hashlib.sha256(original_text.encode()).hexdigest(),
                  "candidate_sha256": hashlib.sha256(candidate_text.encode()).hexdigest(),
                  "variants": variants, "probe_exit": rc}
        Path(args.report).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if rc:
        print("Probe failed. The original prompt remains in place.")
        return rc
    if not selected:
        return 0
    if not args.apply:
        print("Candidate only. The original prompt remains in place.")
        return 0
    backup = install_candidate(Path(HARNESS_PATH), original_text, candidate_text)
    print(f"Applied {len(selected)} addition(s) after a successful probe. Backup at {backup}")
    return 0


if __name__ == "__main__":
    os.environ["PHONOS_DISABLE_SCHEDULER"] = "1"
    raise SystemExit(main())
