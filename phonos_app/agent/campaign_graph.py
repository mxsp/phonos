"""Project memory in the knowledge graph (roadmap 62 B).

Hypotheses, ledger entries (candidates, controls, rejected dead ends) and blackboard findings live in the
campaign tables (``campaign.py``), keyed by project. This module copies each write into the project graph so
the Graph view, AutoEvolve and every chat see one picture:

* ``hypothesis:<node_key>`` (Hypothesis) – ``REFINES`` its parent, ``SUPPORTED_BY`` cited graph nodes;
* ``candidate:<entry_key>`` (Candidate / Control / DeadEnd by status) – ``TESTED_IN`` its jobs, ``DERIVED_FROM``
  its parent entry;
* ``finding:bb<id>`` (Finding) for blackboard findings, decisions and blockers – ``CITES`` cited graph nodes.

Only project scopes are mirrored; a failure here never breaks the campaign write (best effort).
"""

from __future__ import annotations

import re

SOURCE = "campaign"
_REF_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,40}:[^\s]{1,200}$")
_BB_KINDS = {"finding", "decision", "blocker", "constraint"}


def _project_scope(scope: str) -> bool:
    return str(scope or "").startswith("project:")


def _ref_keys(db, scope: str, refs) -> list[str]:
    """Graph keys among ``refs`` (``job:ab12``, ``PMID:123`` → ``paper:PMID123``) that exist in the graph."""
    from . import graph

    wanted = []
    for ref in refs or []:
        text = str(ref or "").strip()
        if text.upper().startswith("PMID:"):
            text = "paper:PMID" + text.split(":", 1)[1].strip()
        if _REF_KEY.match(text):
            wanted.append(text)
    return sorted(graph.existing_keys(db, scope, wanted[:30])) if wanted else []


def _write(db, scope: str, nodes: list[dict], edges: list[dict], chat_id) -> None:
    from . import graph

    try:
        graph.upsert(db, scope, nodes, edges, source=SOURCE, chat_id=chat_id, mirror=True)
    except Exception:  # noqa: BLE001 - memory mirror is best effort
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def mirror_hypothesis(db, scope: str, hyp: dict) -> None:
    if not _project_scope(scope) or not hyp or not hyp.get("node_key"):
        return
    key = f"hypothesis:{hyp['node_key']}"
    props = {k: hyp.get(k) for k in ("status", "confidence", "evidence_tier", "kill_criterion", "compute_jobs")
             if hyp.get(k) not in (None, "")}
    if hyp.get("hypothesis"):
        props["statement"] = str(hyp["hypothesis"])[:800]
    edges = []
    if hyp.get("parent_key"):
        edges.append({"src": key, "dst": f"hypothesis:{hyp['parent_key']}", "rel": "REFINES"})
    for ref in _ref_keys(db, scope, hyp.get("evidence_refs")):
        edges.append({"src": key, "dst": ref, "rel": "SUPPORTED_BY", "evidence": ref})
    _write(db, scope, [{"key": key, "label": "Hypothesis", "name": str(hyp.get("title") or key)[:200], "props": props}],
           edges, hyp.get("chat_id"))


def mirror_ledger(db, scope: str, entry: dict) -> None:
    if not _project_scope(scope) or not entry or not entry.get("entry_key"):
        return
    status = str(entry.get("status") or "active")
    label = ("DeadEnd" if status == "rejected" else
             "Control" if status in ("control_pos", "control_neg") or entry.get("kind") == "control" else "Candidate")
    key = f"candidate:{entry['entry_key']}"
    props = {k: entry.get(k) for k in ("kind", "status", "stage", "evidence_tier", "identifier", "generation",
                                       "rejection_reason") if entry.get(k) not in (None, "")}
    if entry.get("metrics"):
        props["metrics"] = entry["metrics"]
    if props.get("identifier"):
        props["identifier"] = str(props["identifier"])[:300]
    edges = [{"src": key, "dst": f"job:{job}", "rel": "TESTED_IN"} for job in (entry.get("job_ids") or [])[:20]
             if re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", str(job))]
    if entry.get("parent_ref"):
        parent = str(entry["parent_ref"]).strip()
        if not _REF_KEY.match(parent):
            parent = "candidate:" + re.sub(r"[^A-Za-z0-9_.-]+", "_", parent)[:60]
        edges.append({"src": key, "dst": parent, "rel": "DERIVED_FROM"})
    _write(db, scope, [{"key": key, "label": label, "name": str(entry.get("name") or key)[:200], "props": props}],
           edges, entry.get("chat_id"))


def mirror_blackboard(db, scope: str, item: dict) -> None:
    if not _project_scope(scope) or not item or item.get("kind") not in _BB_KINDS or not item.get("id"):
        return
    key = f"finding:bb{item['id']}"
    props = {"kind": item.get("kind"), "priority": item.get("priority"), "author": item.get("author_role")}
    if item.get("body"):
        props["summary"] = str(item["body"])[:800]
    edges = [{"src": key, "dst": ref, "rel": "CITES", "evidence": ref} for ref in _ref_keys(db, scope, item.get("refs"))]
    _write(db, scope, [{"key": key, "label": "Finding", "name": str(item.get("title") or key)[:200], "props": props}],
           edges, item.get("chat_id"))
