"""Knowledge graph for Copilot: a property graph per project (or personal scope).

Two backends:

* **built-in** (always on): nodes and edges in the Phonos database
  (``phonos_agent_graph_nodes`` / ``phonos_agent_graph_edges``).  Works on
  SQLite and PostgreSQL, needs nothing else, feeds the Graph tab.
* **Neo4j** (optional): when an administrator configures a Neo4j HTTP endpoint
  in Copilot Settings → Connections, every write is mirrored there (best
  effort, by scope) and the read-only ``graph_cypher`` tool can query it.  The
  password is sealed with ``data_crypto`` and never returned to the browser.

Node keys are ``<type>:<id>`` strings, e.g. ``project:12``, ``job:ab12``,
``model:esmfold``, ``protein:P69905``, ``compound:CID2244``.  The project
importer creates the Phonos part of the graph (project, jobs, models, files,
pipelines, flows) so the assistant can add science facts on top of it.

Each scope also has a *graph policy* (``graph_policy.py``): node types and sources that
are not stored (selective ingest, enforced in ``upsert``) and defaults for what the Graph
view hides (selective display, applied by ``snapshot``).
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from collections import deque

from ..helpers import data_crypto
from . import graph_policy
from .db import as_dict, as_dicts, ensure_schema, jsonable, load_json

MAX_NODES_PER_SCOPE = 20000
MAX_EDGES_PER_SCOPE = 60000
MAX_UPSERT = 500
MAX_PROPS_CHARS = 8000
NEO4J_LABEL = "phonos_agent.neo4j_password"
NEO4J_TIMEOUT_S = 15

_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,40}:[^\s]{1,200}$")
_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,40}$")
_REL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,60}$")
_CYPHER_WRITE = re.compile(
    r"\b(CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|LOAD\s+CSV|FOREACH|GRANT|DENY|REVOKE|ALTER|RENAME|"
    r"START\s+DATABASE|STOP\s+DATABASE)\b|\bCALL\s+(dbms|apoc\.(create|merge|refactor|periodic|load|export|"
    r"trigger|cypher\.(run|do)Write?)|db\.(create|drop))",
    re.I,
)


class GraphError(Exception):
    pass


# ---------------------------------------------------------------------------
# scope
# ---------------------------------------------------------------------------
def scope_key(*, project_id: int | None, user_id: int) -> str:
    return f"project:{int(project_id)}" if project_id else f"user:{int(user_id)}"


def _clean_key(value) -> str:
    key = str(value or "").strip()
    if not _KEY_RE.match(key):
        raise GraphError(f"Invalid node key '{key[:60]}'. Use '<type>:<id>', e.g. 'protein:P69905'.")
    return key


def _clean_label(value, key: str) -> str:
    label = str(value or "").strip() or key.split(":", 1)[0].capitalize()
    label = re.sub(r"[^A-Za-z0-9_]", "_", label)
    if not _LABEL_RE.match(label):
        raise GraphError(f"Invalid label '{label}'.")
    return label[:1].upper() + label[1:]


def _clean_rel(value) -> str:
    rel = re.sub(r"[^A-Za-z0-9_]", "_", str(value or "").strip()).upper()
    if not _REL_RE.match(rel):
        raise GraphError(f"Invalid relationship type '{value}'.")
    return rel


def _props(value) -> str:
    if value in (None, ""):
        return "{}"
    if not isinstance(value, dict):
        raise GraphError("props must be an object.")
    text = json.dumps(jsonable(value), ensure_ascii=False, default=str)
    if len(text) > MAX_PROPS_CHARS:
        raise GraphError("props are too large (max 8 KB per node or edge).")
    return text


def _node_out(row) -> dict:
    item = jsonable(as_dict(row) or {})
    return {
        "key": item.get("node_key"),
        "label": item.get("label"),
        "name": item.get("name") or item.get("node_key"),
        "props": load_json(item.get("props"), {}) or {},
        "source": item.get("source") or "",
        "updated_at": item.get("updated_at"),
    }


def _edge_out(row) -> dict:
    item = jsonable(as_dict(row) or {})
    return {
        "src": item.get("src_key"),
        "dst": item.get("dst_key"),
        "rel": item.get("rel"),
        "props": load_json(item.get("props"), {}) or {},
        "source": item.get("source") or "",
        **({"confidence": item["confidence"]} if item.get("confidence") is not None else {}),
        **({"evidence": item["evidence"]} if item.get("evidence") else {}),
    }


def _count(db, table: str, scope: str) -> int:
    row = db.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE scope_key = %s", (scope,)).fetchone()
    return int((as_dict(row) or {}).get("n") or 0)


# ---------------------------------------------------------------------------
# writes
# ---------------------------------------------------------------------------
def _confidence(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise GraphError("confidence must be a number between 0 and 1.") from exc
    if number > 1 and number <= 100:
        number /= 100.0  # 85 → 0.85
    if not 0 <= number <= 1:
        raise GraphError("confidence must be a number between 0 and 1.")
    return round(number, 3)


def _evidence(value) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, (list, tuple)):
        value = "; ".join(str(v) for v in value if v)
    return " ".join(str(value).split())[:300] or None


def resolve(db, scope: str, key: str) -> str:
    """The canonical key for ``key`` (follows merges recorded as aliases)."""
    row = db.execute("SELECT node_key FROM phonos_agent_graph_aliases WHERE scope_key = %s AND alias = %s",
                     (scope, key)).fetchone()
    return (as_dict(row) or {}).get("node_key") or key


def upsert(db, scope: str, nodes: list | None = None, edges: list | None = None, *, source: str = "copilot",
           mirror: bool = True, chat_id: int | None = None) -> dict:
    """Insert or update nodes and edges. Edge endpoints that do not exist are created as stubs.

    Edges may carry ``confidence`` (0–1) and ``evidence`` (a citation: ``P12:3``, ``PMID:…``,
    ``job:42``); keys merged into another node are redirected to it.
    """
    ensure_schema(db)
    nodes = list(nodes or [])
    edges = list(edges or [])
    if len(nodes) + len(edges) > MAX_UPSERT:
        raise GraphError(f"At most {MAX_UPSERT} nodes and edges per call.")
    created = updated = edges_created = edges_updated = 0
    clean_nodes: list[dict] = []
    for raw in nodes:
        if not isinstance(raw, dict):
            raise GraphError("Each node must be an object with key, label, name, props.")
        key = resolve(db, scope, _clean_key(raw.get("key")))
        clean_nodes.append({
            "key": key,
            "label": _clean_label(raw.get("label"), key),
            "name": " ".join(str(raw.get("name") or "").split())[:200] or key.split(":", 1)[1],
            "props": _props(raw.get("props")),
        })
    clean_edges: list[dict] = []
    for raw in edges:
        if not isinstance(raw, dict):
            raise GraphError("Each edge must be an object with src, dst, rel, props.")
        clean_edges.append({
            "src": resolve(db, scope, _clean_key(raw.get("src"))),
            "dst": resolve(db, scope, _clean_key(raw.get("dst"))),
            "rel": _clean_rel(raw.get("rel") or "RELATED_TO"),
            "props": _props(raw.get("props")),
            "confidence": _confidence(raw.get("confidence")),
            "evidence": _evidence(raw.get("evidence")),
        })
    # Selective ingest: drop what this graph's policy does not store.
    policy = graph_policy.load(db, scope)
    skipped_nodes = skipped_edges = 0
    if not graph_policy.ingest_allows(policy, "", source):
        skipped_nodes, skipped_edges = len(clean_nodes), len(clean_edges)
        clean_nodes, clean_edges = [], []
    else:
        labels_off = set(policy["ingest"]["labels_off"])
        if labels_off:
            known = {n["key"]: n["label"] for n in clean_nodes}

            def _label_of(key: str) -> str:
                if key not in known:
                    row = db.execute("SELECT label FROM phonos_agent_graph_nodes WHERE scope_key = %s "
                                     "AND node_key = %s", (scope, key)).fetchone()
                    known[key] = (as_dict(row) or {}).get("label") or _clean_label("", key)
                return known[key]

            kept_nodes = [n for n in clean_nodes if n["label"] not in labels_off]
            kept_edges = [e for e in clean_edges
                          if _label_of(e["src"]) not in labels_off and _label_of(e["dst"]) not in labels_off]
            skipped_nodes = len(clean_nodes) - len(kept_nodes)
            skipped_edges = len(clean_edges) - len(kept_edges)
            clean_nodes, clean_edges = kept_nodes, kept_edges
    if _count(db, "phonos_agent_graph_nodes", scope) + len(clean_nodes) > MAX_NODES_PER_SCOPE:
        raise GraphError("This graph reached its node limit.")
    if _count(db, "phonos_agent_graph_edges", scope) + len(clean_edges) > MAX_EDGES_PER_SCOPE:
        raise GraphError("This graph reached its edge limit.")

    def _put_node(node: dict, *, stub: bool = False) -> None:
        nonlocal created, updated
        row = db.execute(
            "SELECT id, props FROM phonos_agent_graph_nodes WHERE scope_key = %s AND node_key = %s",
            (scope, node["key"]),
        ).fetchone()
        if row:
            if stub:
                return
            merged = {**(load_json((as_dict(row) or {}).get("props"), {}) or {}), **json.loads(node["props"])}
            db.execute(
                "UPDATE phonos_agent_graph_nodes SET label = %s, name = %s, props = %s, source = %s, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (node["label"], node["name"], json.dumps(merged, ensure_ascii=False), source,
                 (as_dict(row) or {})["id"]),
            )
            updated += 1
        else:
            db.execute(
                "INSERT INTO phonos_agent_graph_nodes (scope_key, node_key, label, name, props, source, chat_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (scope, node["key"], node["label"], node["name"], node["props"], source, chat_id),
            )
            created += 1

    for node in clean_nodes:
        _put_node(node)
    for edge in clean_edges:
        for key in (edge["src"], edge["dst"]):
            _put_node({"key": key, "label": _clean_label("", key), "name": key.split(":", 1)[1], "props": "{}"},
                      stub=True)
        row = db.execute(
            "SELECT id FROM phonos_agent_graph_edges WHERE scope_key = %s AND src_key = %s AND dst_key = %s "
            "AND rel = %s",
            (scope, edge["src"], edge["dst"], edge["rel"]),
        ).fetchone()
        if row:
            # Keep earlier provenance when an update does not bring its own.
            db.execute("UPDATE phonos_agent_graph_edges SET props = %s, source = %s, "
                       "confidence = COALESCE(%s, confidence), evidence = COALESCE(%s, evidence) WHERE id = %s",
                       (edge["props"], source, edge["confidence"], edge["evidence"], (as_dict(row) or {})["id"]))
            edges_updated += 1
        else:
            db.execute(
                "INSERT INTO phonos_agent_graph_edges (scope_key, src_key, dst_key, rel, props, source, confidence, "
                "evidence, chat_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (scope, edge["src"], edge["dst"], edge["rel"], edge["props"], source, edge["confidence"],
                 edge["evidence"], chat_id),
            )
            edges_created += 1
    db.commit()
    mirrored = None
    if mirror and (clean_nodes or clean_edges):
        mirrored = _mirror_upsert(db, scope, clean_nodes, clean_edges)
    return {
        "nodes_created": created, "nodes_updated": updated,
        "edges_created": edges_created, "edges_updated": edges_updated,
        "skipped_nodes": skipped_nodes, "skipped_edges": skipped_edges,
        "mirrored": mirrored,
    }


def delete_nodes(db, scope: str, keys: list) -> dict:
    ensure_schema(db)
    keys = [_clean_key(k) for k in (keys or [])][:MAX_UPSERT]
    removed = 0
    for key in keys:
        db.execute("DELETE FROM phonos_agent_graph_edges WHERE scope_key = %s AND (src_key = %s OR dst_key = %s)",
                   (scope, key, key))
        cursor = db.execute("DELETE FROM phonos_agent_graph_nodes WHERE scope_key = %s AND node_key = %s",
                            (scope, key))
        removed += int(getattr(cursor, "rowcount", 0) or 0)
        db.execute("DELETE FROM phonos_agent_graph_aliases WHERE scope_key = %s AND node_key = %s", (scope, key))
    db.commit()
    if keys and neo4j_config(db).get("enabled"):
        try:
            neo4j_run(db, "MATCH (n:PhonosNode {scope: $scope}) WHERE n.key IN $keys DETACH DELETE n",
                      {"scope": scope, "keys": keys}, write=True)
        except GraphError:
            pass
    return {"removed": removed}


def clear(db, scope: str) -> None:
    ensure_schema(db)
    db.execute("DELETE FROM phonos_agent_graph_edges WHERE scope_key = %s", (scope,))
    db.execute("DELETE FROM phonos_agent_graph_nodes WHERE scope_key = %s", (scope,))
    db.execute("DELETE FROM phonos_agent_graph_aliases WHERE scope_key = %s", (scope,))
    db.commit()


def prune(db, scope: str, policy: dict | None = None) -> dict:
    """Delete what the ingest policy no longer allows: nodes of disabled types or sources, and
    relationships written by a disabled source.  Only runs when asked; changing the policy alone
    never deletes anything."""
    ensure_schema(db)
    ingest = (policy or graph_policy.load(db, scope))["ingest"]
    labels_off, sources_off = ingest["labels_off"], ingest["sources_off"]
    if not labels_off and not sources_off:
        return {"removed_nodes": 0, "removed_edges": 0}
    edges_before = _count(db, "phonos_agent_graph_edges", scope)
    conds, params = [], []
    if labels_off:
        conds.append("label IN (" + ", ".join(["%s"] * len(labels_off)) + ")")
        params += labels_off
    if sources_off:
        conds.append("COALESCE(source, '') IN (" + ", ".join(["%s"] * len(sources_off)) + ")")
        params += sources_off
    keys = [as_dict(r)["node_key"] for r in db.execute(
        "SELECT node_key FROM phonos_agent_graph_nodes WHERE scope_key = %s AND (" + " OR ".join(conds) + ")",
        (scope, *params)).fetchall()]
    removed_nodes = 0
    for start in range(0, len(keys), MAX_UPSERT):
        removed_nodes += delete_nodes(db, scope, keys[start:start + MAX_UPSERT])["removed"]
    if sources_off:
        db.execute("DELETE FROM phonos_agent_graph_edges WHERE scope_key = %s AND COALESCE(source, '') IN ("
                   + ", ".join(["%s"] * len(sources_off)) + ")", (scope, *sources_off))
        db.commit()
    return {"removed_nodes": removed_nodes,
            "removed_edges": max(0, edges_before - _count(db, "phonos_agent_graph_edges", scope))}


# ---------------------------------------------------------------------------
# reads
# ---------------------------------------------------------------------------
def stats(db, scope: str) -> dict:
    ensure_schema(db)
    labels = as_dicts(db.execute(
        "SELECT label, COUNT(*) AS n FROM phonos_agent_graph_nodes WHERE scope_key = %s GROUP BY label "
        "ORDER BY n DESC", (scope,)).fetchall())
    rels = as_dicts(db.execute(
        "SELECT rel, COUNT(*) AS n FROM phonos_agent_graph_edges WHERE scope_key = %s GROUP BY rel "
        "ORDER BY n DESC", (scope,)).fetchall())
    return {
        "nodes": sum(int(r["n"]) for r in labels),
        "edges": sum(int(r["n"]) for r in rels),
        "labels": {r["label"]: int(r["n"]) for r in labels},
        "relationships": {r["rel"]: int(r["n"]) for r in rels},
    }


def get_node(db, scope: str, key: str) -> dict | None:
    ensure_schema(db)
    row = db.execute("SELECT * FROM phonos_agent_graph_nodes WHERE scope_key = %s AND node_key = %s",
                     (scope, resolve(db, scope, _clean_key(key)))).fetchone()
    if not row:
        return None
    node = _node_out(row)
    aliases = [as_dict(r)["alias"] for r in db.execute(
        "SELECT alias FROM phonos_agent_graph_aliases WHERE scope_key = %s AND node_key = %s ORDER BY alias",
        (scope, node["key"])).fetchall()]
    if aliases:
        node["aliases"] = aliases
    return node


def audit(db, scope: str, *, limit: int = 50) -> dict:
    """Relationships Copilot recorded without evidence or with low confidence (imports excluded)."""
    ensure_schema(db)
    base = "FROM phonos_agent_graph_edges WHERE scope_key = %s AND COALESCE(source, '') <> 'phonos'"
    total = int((as_dict(db.execute("SELECT COUNT(*) AS n " + base, (scope,)).fetchone()) or {}).get("n") or 0)
    unsupported = as_dicts(db.execute("SELECT * " + base + " AND (evidence IS NULL OR evidence = '') ORDER BY id DESC "
                                      "LIMIT %s", (scope, max(1, min(int(limit), 200)))).fetchall())
    n_unsupported = int((as_dict(db.execute("SELECT COUNT(*) AS n " + base + " AND (evidence IS NULL OR evidence = '')",
                                            (scope,)).fetchone()) or {}).get("n") or 0)
    n_low = int((as_dict(db.execute("SELECT COUNT(*) AS n " + base + " AND confidence < 0.5",
                                    (scope,)).fetchone()) or {}).get("n") or 0)
    return {"edges": total, "unsupported": n_unsupported, "low_confidence": n_low,
            "examples": [_edge_out(r) for r in unsupported]}


def merge(db, scope: str, keep: str, drop: list[str]) -> dict:
    """Merge ``drop`` nodes into ``keep``: edges move over, properties fill gaps, and the
    dropped keys become aliases so later writes and lookups land on ``keep``."""
    ensure_schema(db)
    keep = resolve(db, scope, _clean_key(keep))
    if not get_node(db, scope, keep):
        raise GraphError(f"No node {keep} in this graph.")
    target = as_dict(db.execute("SELECT id, props FROM phonos_agent_graph_nodes WHERE scope_key = %s AND node_key = %s",
                                (scope, keep)).fetchone())
    props = load_json(target.get("props"), {}) or {}
    merged, moved = [], 0
    for raw in drop or []:
        key = resolve(db, scope, _clean_key(raw))
        if key == keep:
            continue
        row = as_dict(db.execute("SELECT id, props FROM phonos_agent_graph_nodes WHERE scope_key = %s AND node_key = %s",
                                 (scope, key)).fetchone())
        if not row:
            raise GraphError(f"No node {key} in this graph.")
        for name, value in (load_json(row.get("props"), {}) or {}).items():
            props.setdefault(name, value)
        for edge in as_dicts(db.execute(
                "SELECT * FROM phonos_agent_graph_edges WHERE scope_key = %s AND (src_key = %s OR dst_key = %s)",
                (scope, key, key)).fetchall()):
            src = keep if edge["src_key"] == key else edge["src_key"]
            dst = keep if edge["dst_key"] == key else edge["dst_key"]
            clash = db.execute("SELECT id FROM phonos_agent_graph_edges WHERE scope_key = %s AND src_key = %s AND "
                               "dst_key = %s AND rel = %s AND id <> %s",
                               (scope, src, dst, edge["rel"], edge["id"])).fetchone()
            if src == dst or clash:
                db.execute("DELETE FROM phonos_agent_graph_edges WHERE id = %s", (edge["id"],))
            else:
                db.execute("UPDATE phonos_agent_graph_edges SET src_key = %s, dst_key = %s WHERE id = %s",
                           (src, dst, edge["id"]))
                moved += 1
        db.execute("DELETE FROM phonos_agent_graph_nodes WHERE id = %s", (row["id"],))
        db.execute("UPDATE phonos_agent_graph_aliases SET node_key = %s WHERE scope_key = %s AND node_key = %s",
                   (keep, scope, key))
        if not db.execute("SELECT 1 FROM phonos_agent_graph_aliases WHERE scope_key = %s AND alias = %s",
                          (scope, key)).fetchone():
            db.execute("INSERT INTO phonos_agent_graph_aliases (scope_key, alias, node_key) VALUES (%s, %s, %s)",
                       (scope, key, keep))
        merged.append(key)
    db.execute("UPDATE phonos_agent_graph_nodes SET props = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
               (json.dumps(jsonable(props), ensure_ascii=False)[:MAX_PROPS_CHARS * 2], target["id"]))
    db.commit()
    return {"kept": keep, "merged": merged, "edges_moved": moved}


def search(db, scope: str, *, text: str = "", label: str = "", limit: int = 50) -> list[dict]:
    ensure_schema(db)
    where, params = ["scope_key = %s"], [scope]
    if label:
        where.append("LOWER(label) = LOWER(%s)")
        params.append(str(label)[:40])
    if text:
        where.append("(LOWER(name) LIKE LOWER(%s) OR LOWER(node_key) LIKE LOWER(%s) OR LOWER(COALESCE(props, '')) "
                     "LIKE LOWER(%s) OR node_key IN (SELECT node_key FROM phonos_agent_graph_aliases "
                     "WHERE scope_key = %s AND LOWER(alias) LIKE LOWER(%s)))")
        like = f"%{str(text)[:120]}%"
        params.extend([like, like, like, scope, like])
    rows = db.execute(
        "SELECT * FROM phonos_agent_graph_nodes WHERE " + " AND ".join(where) +
        " ORDER BY updated_at DESC LIMIT %s",
        (*params, max(1, min(int(limit), 500))),
    ).fetchall()
    return [_node_out(r) for r in rows]


def _adjacent(db, scope: str, keys: list[str], rel: str = "") -> list[dict]:
    if not keys:
        return []
    marks = ", ".join(["%s"] * len(keys))
    extra, params = "", []
    if rel:
        extra = " AND rel = %s"
        params.append(_clean_rel(rel))
    rows = db.execute(
        f"SELECT * FROM phonos_agent_graph_edges WHERE scope_key = %s AND (src_key IN ({marks}) "
        f"OR dst_key IN ({marks})){extra} LIMIT 5000",
        (scope, *keys, *keys, *params),
    ).fetchall()
    return [_edge_out(r) for r in rows]


def _nodes_for(db, scope: str, keys) -> list[dict]:
    keys = list(keys)
    out: list[dict] = []
    for start in range(0, len(keys), 400):
        chunk = keys[start:start + 400]
        marks = ", ".join(["%s"] * len(chunk))
        rows = db.execute(
            f"SELECT * FROM phonos_agent_graph_nodes WHERE scope_key = %s AND node_key IN ({marks})",
            (scope, *chunk),
        ).fetchall()
        out.extend(_node_out(r) for r in rows)
    return out


def neighborhood(db, scope: str, key: str, *, depth: int = 1, rel: str = "", limit: int = 200) -> dict:
    ensure_schema(db)
    key = resolve(db, scope, _clean_key(key))
    depth = max(1, min(int(depth or 1), 3))
    limit = max(1, min(int(limit or 200), 1000))
    seen = {key}
    frontier = [key]
    edges: dict[tuple, dict] = {}
    for _ in range(depth):
        found = _adjacent(db, scope, frontier, rel)
        nxt: list[str] = []
        for edge in found:
            edges[(edge["src"], edge["dst"], edge["rel"])] = edge
            for other in (edge["src"], edge["dst"]):
                if other not in seen and len(seen) < limit:
                    seen.add(other)
                    nxt.append(other)
        frontier = nxt
        if not frontier:
            break
    nodes = _nodes_for(db, scope, seen)
    present = {n["key"] for n in nodes}
    return {
        "center": key,
        "nodes": nodes,
        "edges": [e for e in edges.values() if e["src"] in present and e["dst"] in present],
    }


def shortest_path(db, scope: str, src: str, dst: str, *, max_depth: int = 6) -> dict:
    ensure_schema(db)
    src, dst = resolve(db, scope, _clean_key(src)), resolve(db, scope, _clean_key(dst))
    parents: dict[str, tuple[str, dict] | None] = {src: None}
    queue = deque([(src, 0)])
    while queue:
        current, dist = queue.popleft()
        if current == dst:
            break
        if dist >= max(1, min(int(max_depth), 8)):
            continue
        for edge in _adjacent(db, scope, [current]):
            other = edge["dst"] if edge["src"] == current else edge["src"]
            if other not in parents:
                parents[other] = (current, edge)
                queue.append((other, dist + 1))
        if len(parents) > 20000:
            break
    if dst not in parents:
        return {"found": False, "nodes": [], "edges": []}
    chain: list[dict] = []
    keys = [dst]
    cursor = dst
    while parents[cursor] is not None:
        prev, edge = parents[cursor]
        chain.append(edge)
        keys.append(prev)
        cursor = prev
    keys.reverse()
    chain.reverse()
    nodes = {n["key"]: n for n in _nodes_for(db, scope, keys)}
    return {"found": True, "length": len(chain), "nodes": [nodes[k] for k in keys if k in nodes], "edges": chain}


def snapshot(db, scope: str, *, limit: int = 600, label: str = "", filters: dict | None = None) -> dict:
    """Nodes and edges for the Graph view (most recently updated first).

    ``filters`` is the selective-display filter: ``labels_off``, ``sources_off`` and ``rels_off``
    hide those node types, writers and relationship types.  Nothing is deleted; ``stats`` always
    describes the whole graph so the view can still offer the hidden types.
    """
    ensure_schema(db)
    filters = filters or {}
    labels_off = [str(x) for x in filters.get("labels_off") or []]
    sources_off = [str(x) for x in filters.get("sources_off") or []]
    rels_off = {str(x) for x in filters.get("rels_off") or []}
    where, params = ["scope_key = %s"], [scope]
    if label:
        where.append("label = %s")
        params.append(label)
    if labels_off:
        where.append("label NOT IN (" + ", ".join(["%s"] * len(labels_off)) + ")")
        params += labels_off
    if sources_off:
        where.append("COALESCE(source, '') NOT IN (" + ", ".join(["%s"] * len(sources_off)) + ")")
        params += sources_off
    limit = max(1, min(int(limit), 3000))
    rows = db.execute(
        "SELECT * FROM phonos_agent_graph_nodes WHERE " + " AND ".join(where) +
        " ORDER BY updated_at DESC LIMIT %s",
        (*params, limit),
    ).fetchall()
    nodes = [_node_out(r) for r in rows]
    keys = {n["key"] for n in nodes}
    edges = [e for e in _adjacent(db, scope, list(keys)[:900]) if e["src"] in keys and e["dst"] in keys] if keys else []
    if rels_off:
        edges = [e for e in edges if e["rel"] not in rels_off]
    if sources_off:
        edges = [e for e in edges if (e.get("source") or "") not in sources_off]
    aliases: dict[str, list[str]] = {}
    for row in as_dicts(db.execute("SELECT alias, node_key FROM phonos_agent_graph_aliases WHERE scope_key = %s "
                                   "LIMIT 5000", (scope,)).fetchall()):
        aliases.setdefault(row["node_key"], []).append(row["alias"])
    for node in nodes:
        if node["key"] in aliases:
            node["aliases"] = sorted(aliases[node["key"]])
    return {"nodes": nodes, "edges": edges, "stats": stats(db, scope), "truncated": len(nodes) >= limit,
            "filtered": bool(labels_off or sources_off or rels_off)}


# ---------------------------------------------------------------------------
# project importer
# ---------------------------------------------------------------------------
def build_from_project(db, project_id: int, *, limit: int = 500) -> dict:
    """Create the Phonos part of a project's graph: project, jobs, models, files, pipelines, flows."""
    scope = scope_key(project_id=project_id, user_id=0)
    project = as_dict(db.execute("SELECT id, name, description FROM projects WHERE id = %s",
                                 (project_id,)).fetchone())
    if not project:
        raise GraphError("Project not found.")
    pkey = f"project:{project_id}"
    nodes = [{"key": pkey, "label": "Project", "name": project.get("name") or pkey,
              "props": {"description": (project.get("description") or "")[:500]}}]
    edges: list[dict] = []
    jobs = as_dicts(db.execute(
        "SELECT job_id, name, model, status, created_at, cost FROM jobs WHERE project_id = %s "
        "ORDER BY created_at DESC LIMIT %s", (project_id, limit)).fetchall())
    models: set[str] = set()
    for job in jobs:
        jkey = f"job:{job['job_id']}"
        nodes.append({"key": jkey, "label": "Job", "name": job.get("name") or job["job_id"],
                      "props": jsonable({"status": job.get("status"), "model": job.get("model"),
                                         "created_at": job.get("created_at")})})
        edges.append({"src": pkey, "dst": jkey, "rel": "HAS_JOB"})
        model = str(job.get("model") or "").strip()
        if model:
            mkey = f"model:{re.sub(r'[^A-Za-z0-9_.-]', '_', model)[:80]}"
            if mkey not in models:
                models.add(mkey)
                nodes.append({"key": mkey, "label": "Model", "name": model})
            edges.append({"src": jkey, "dst": mkey, "rel": "RAN_ON"})
    files = as_dicts(db.execute(
        "SELECT id, name, size, notes FROM files WHERE project_id = %s ORDER BY created_at DESC LIMIT %s",
        (project_id, limit)).fetchall())
    for item in files:
        fkey = f"file:{item['id']}"
        nodes.append({"key": fkey, "label": "File", "name": item.get("name") or fkey,
                      "props": jsonable({"size": item.get("size"), "notes": (item.get("notes") or "")[:300]})})
        edges.append({"src": pkey, "dst": fkey, "rel": "HAS_FILE"})
    for table, label, id_col, rel in (("job_pipelines", "Pipeline", "pipeline_id", "HAS_PIPELINE"),
                                      ("flows", "Flow", "flow_id", "HAS_FLOW")):
        try:
            rows = as_dicts(db.execute(
                f"SELECT {id_col} AS ref, name, status FROM {table} WHERE project_id = %s LIMIT %s",
                (project_id, 200)).fetchall())
        except Exception:  # noqa: BLE001 - optional tables on older installs
            db.rollback()
            rows = []
        for row in rows:
            key = f"{label.lower()}:{row['ref']}"
            nodes.append({"key": key, "label": label, "name": row.get("name") or str(row["ref"]),
                          "props": {"status": row.get("status")}})
            edges.append({"src": pkey, "dst": key, "rel": rel})
    try:
        steps = as_dicts(db.execute(
            "SELECT jp.pipeline_id, s.job_id FROM job_pipeline_steps s JOIN job_pipelines jp ON jp.id = s.pipeline_id "
            "WHERE jp.project_id = %s AND s.job_id IS NOT NULL LIMIT 2000", (project_id,)).fetchall())
    except Exception:  # noqa: BLE001
        db.rollback()
        steps = []
    job_keys = {f"job:{j['job_id']}" for j in jobs}
    for step in steps:
        jkey = f"job:{step['job_id']}"
        if jkey in job_keys:
            edges.append({"src": f"pipeline:{step['pipeline_id']}", "dst": jkey, "rel": "HAS_STEP"})
    totals = {"nodes_created": 0, "nodes_updated": 0, "edges_created": 0, "edges_updated": 0,
              "skipped_nodes": 0, "skipped_edges": 0}
    batch_nodes, batch_edges = nodes, edges
    for start in range(0, max(len(batch_nodes), len(batch_edges)), MAX_UPSERT // 2):
        result = upsert(db, scope, batch_nodes[start:start + MAX_UPSERT // 2],
                        batch_edges[start:start + MAX_UPSERT // 2], source="phonos")
        for k in totals:
            totals[k] += int(result.get(k) or 0)
    return {"scope": scope, "jobs": len(jobs), "files": len(files), "models": len(models), **totals}


# ---------------------------------------------------------------------------
# Live on-the-go project database updater (auto-sync from tools & subagents)
# ---------------------------------------------------------------------------
def _kg_slug(value: object, limit: int = 120) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.:/-]+", "_", str(value or "").strip()).strip("_.")
    return cleaned[:limit]


def ensure_project_seeded(db, project_id: int | None) -> dict | None:
    """Seed the project knowledge graph once if it currently has zero nodes."""
    if not project_id:
        return None
    ensure_schema(db)
    scope = scope_key(project_id=int(project_id), user_id=0)
    if _count(db, "phonos_agent_graph_nodes", scope) > 0:
        return None
    try:
        return build_from_project(db, int(project_id))
    except Exception:  # noqa: BLE001
        db.rollback()
        return None


def sync_from_tool_result(
    db,
    *,
    scope: str,
    chat_id: int | None = None,
    project_id: int | None = None,
    project_name: str = "",
    tool_name: str,
    arguments: dict | None = None,
    result: dict | None = None,
    subagent_codename: str = "",
) -> dict | None:
    """Incrementally update the project knowledge graph database on the go from a tool result.

    Extracts concrete project entities (jobs, models, files, artifacts, notebooks) and scientific
    entities (proteins, structures, compounds, genes, pathways, diseases, papers, interactions)
    using Phonos's canonical ``<type>:<id>`` keys so repeated writes merge cleanly.
    """
    if not scope or not tool_name:
        return None
    args = arguments if isinstance(arguments, dict) else {}
    res = result if isinstance(result, dict) else {}
    if res.get("ok") is False:
        return None
    if tool_name in ("graph_upsert", "graph_merge", "graph_delete", "graph_import_project",
                     "graph_query", "graph_search", "graph_cypher", "graph_enrich"):
        return None

    pkey = f"project:{int(project_id)}" if project_id else None
    nodes_by_key: dict[str, dict] = {}
    edges: list[dict] = []
    evidence = (f"subagent:{subagent_codename}:{tool_name}" if subagent_codename else f"tool:{tool_name}")[:240]

    def _add_node(key: str, label: str, name: str, props: dict | None = None) -> str | None:
        if not key or not _KEY_RE.match(key):
            return None
        clean_props = {k: v for k, v in (props or {}).items() if v not in (None, "", [], {})}
        if key in nodes_by_key:
            nodes_by_key[key]["props"].update(clean_props)
            if name and len(name) > len(nodes_by_key[key]["name"]):
                nodes_by_key[key]["name"] = name[:200]
        else:
            nodes_by_key[key] = {
                "key": key,
                "label": label,
                "name": " ".join(str(name or key.split(":", 1)[-1]).split())[:200],
                "props": clean_props,
            }
        return key

    def _add_edge(src: str | None, dst: str | None, rel: str, *, confidence: float | None = None,
                  props: dict | None = None) -> None:
        if not src or not dst or src == dst:
            return
        if not _KEY_RE.match(src) or not _KEY_RE.match(dst):
            return
        edges.append({
            "src": src,
            "dst": dst,
            "rel": rel,
            "props": props or {},
            "confidence": confidence,
            "evidence": evidence,
        })

    def _ensure_project() -> None:
        if pkey and pkey not in nodes_by_key:
            _add_node(pkey, "Project", project_name or pkey, {"project_id": int(project_id)})

    source_kind = "copilot"

    # 1. Bio-model jobs & campaign chaining (source_job_id -> job_id -> model)
    job_id = res.get("job_id") or args.get("job_id")
    job_ids_list = res.get("job_ids") or args.get("job_ids")
    source_job_id = args.get("source_job_id") or res.get("source_job_id")
    job_refs: list[str] = []
    if job_id:
        job_refs.append(str(job_id))
    if isinstance(job_ids_list, list):
        for jid in job_ids_list[:8]:
            if jid and str(jid) not in job_refs:
                job_refs.append(str(jid))
    jmodel = str(res.get("model") or args.get("model") or args.get("model_id") or "").strip()
    created_jkeys: list[str] = []
    if job_refs:
        source_kind = "phonos"
        _ensure_project()
        mkey = None
        if jmodel:
            mslug = _kg_slug(jmodel, 80)
            if mslug:
                mkey = _add_node(f"model:{mslug}", "Model", jmodel)
        for jref in job_refs:
            jslug = _kg_slug(jref, 100)
            if not jslug:
                continue
            jkey = _add_node(
                f"job:{jslug}", "Job",
                str(res.get("name") or args.get("name") or f"Job {jref}"),
                {"status": res.get("status"), "model": jmodel or None, "job_id": jref},
            )
            if jkey:
                created_jkeys.append(jkey)
                _add_edge(pkey, jkey, "HAS_JOB")
                _add_edge(jkey, mkey, "RAN_ON")
    if source_job_id:
        source_kind = "phonos"
        _ensure_project()
        s_slug = _kg_slug(source_job_id, 100)
        s_jkey = _add_node(f"job:{s_slug}", "Job", f"Job {source_job_id}", {"job_id": str(source_job_id)}) if s_slug else None
        _add_edge(pkey, s_jkey, "HAS_JOB")
        for dst_jkey in created_jkeys:
            _add_edge(s_jkey, dst_jkey, "NEXT_STAGE")

    # 2. Project files & workspace files
    file_id = res.get("file_id") or args.get("file_id")
    if file_id:
        source_kind = "phonos"
        _ensure_project()
        fslug = _kg_slug(file_id, 80)
        fname = str(res.get("name") or res.get("filename") or args.get("filename") or f"File {file_id}")
        fkey = _add_node(
            f"file:{fslug}", "File", fname,
            {"file_id": file_id, "bytes": res.get("bytes"), "folder": res.get("folder")},
        ) if fslug else None
        _add_edge(pkey, fkey, "HAS_FILE")
        for jk in created_jkeys:
            _add_edge(jk, fkey, "USED_INPUT")
    ws_path = res.get("workspace_path") or args.get("workspace_path") or (
        (res.get("path") or args.get("path"))
        if tool_name in ("ws_write", "ws_edit", "ws_import_project_file", "ws_import_job_output", "fasta_patch")
        else None
    )
    if ws_path:
        _ensure_project()
        wslug = _kg_slug(ws_path, 110)
        if wslug:
            wname = str(ws_path).rsplit("/", 1)[-1] or str(ws_path)
            wkey = _add_node(f"file:ws_{wslug}", "File", wname, {"workspace_path": str(ws_path), "bytes": res.get("bytes")})
            _add_edge(pkey, wkey, "HAS_FILE")
            for jk in created_jkeys:
                _add_edge(jk, wkey, "USED_INPUT")

    # 3. Copilot artifacts
    if tool_name in ("create_artifact", "update_artifact", "artifact_from_job", "artifact_from_workspace",
                     "make_chart", "research_report"):
        art = res.get("artifact") if isinstance(res.get("artifact"), dict) else {}
        aid = art.get("uid") or art.get("id") or res.get("uid") or res.get("artifact_id") or args.get("artifact_id")
        atitle = art.get("title") or res.get("title") or args.get("title")
        if aid or atitle:
            _ensure_project()
            aslug = _kg_slug(aid or atitle, 90)
            if aslug:
                akey = _add_node(
                    f"artifact:{aslug}", "Artifact", str(atitle or f"Artifact {aid}"),
                    {"kind": art.get("kind") or res.get("kind") or args.get("kind"), "artifact_id": aid},
                )
                _add_edge(pkey, akey, "HAS_ARTIFACT")
                for jk in created_jkeys:
                    _add_edge(jk, akey, "PRODUCED")

    # 4. Notebooks
    nb_id = res.get("notebook_id") or args.get("notebook_id")
    if nb_id:
        source_kind = "phonos"
        _ensure_project()
        nslug = _kg_slug(nb_id, 80)
        if nslug:
            nkey = _add_node(f"notebook:{nslug}", "Notebook", str(res.get("title") or res.get("name") or f"Notebook {nb_id}"),
                             {"notebook_id": nb_id})
            _add_edge(pkey, nkey, "HAS_NOTEBOOK")

    # 5. Structures (PDB)
    pdb_candidates: list[str] = []
    for raw_pdb in (res.get("pdb_id"), args.get("pdb_id")):
        if isinstance(raw_pdb, str) and 3 <= len(raw_pdb.strip()) <= 8:
            pdb_candidates.append(raw_pdb.strip().upper())
    if tool_name in ("pdb_entry", "pdb_search") and isinstance(res.get("results"), list):
        for item in res["results"][:4]:
            if isinstance(item, dict) and item.get("pdb_id"):
                pdb_candidates.append(str(item["pdb_id"]).strip().upper())
    elif tool_name in ("database_search", "database_import") and str(args.get("database") or res.get("database") or "").lower() in ("pdb", "rcsb"):
        for item in (res.get("results") or [])[:4]:
            if isinstance(item, dict) and (item.get("id") or item.get("pdb_id")):
                pdb_candidates.append(str(item.get("pdb_id") or item.get("id")).strip().upper())
        if args.get("identifier"):
            pdb_candidates.append(str(args["identifier"]).strip().upper())
    for pcode in dict.fromkeys(p for p in pdb_candidates if re.match(r"^[A-Z0-9]{4,8}$", p)):
        source_kind = "enrich"
        _ensure_project()
        skey = _add_node(
            f"structure:{pcode}", "Structure", f"PDB {pcode}",
            {"pdb_id": pcode, "title": res.get("title") if pcode == str(res.get("pdb_id") or "").upper() else None,
             "resolution": res.get("resolution") if pcode == str(res.get("pdb_id") or "").upper() else None},
        )
        _add_edge(pkey, skey, "USES_STRUCTURE")
        for jk in created_jkeys:
            _add_edge(jk, skey, "USED_INPUT")

    # 6. Proteins (UniProt / AlphaFold)
    prot_items: list[dict] = []
    if tool_name in ("uniprot_entry", "alphafold_entry"):
        acc = res.get("accession") or res.get("primaryAccession") or args.get("accession") or args.get("uniprot_id")
        if acc:
            prot_items.append({
                "acc": str(acc).strip(),
                "name": res.get("protein_name") or res.get("name") or str(acc),
                "gene": res.get("gene") or (res.get("genes")[0] if isinstance(res.get("genes"), list) and res.get("genes") else None),
                "organism": res.get("organism"),
                "length": res.get("length"),
            })
    elif tool_name == "uniprot_search" or (
        tool_name in ("database_search", "database_import")
        and str(args.get("database") or res.get("database") or "").lower() in ("uniprot", "alphafold")
    ):
        for item in (res.get("results") or [])[:4]:
            if isinstance(item, dict):
                acc = item.get("accession") or item.get("primaryAccession") or item.get("id")
                if acc:
                    prot_items.append({
                        "acc": str(acc).strip(),
                        "name": item.get("protein_name") or item.get("name") or item.get("title") or str(acc),
                        "gene": item.get("gene"),
                        "organism": item.get("organism"),
                    })
    for pitem in prot_items:
        acc_slug = _kg_slug(pitem["acc"], 60)
        if not acc_slug:
            continue
        source_kind = "enrich"
        _ensure_project()
        pr_key = _add_node(
            f"protein:{acc_slug}", "Protein", str(pitem["name"]),
            {"accession": pitem["acc"], "gene": pitem.get("gene"), "organism": pitem.get("organism"),
             "length": pitem.get("length")},
        )
        _add_edge(pkey, pr_key, "STUDIES")
        if pitem.get("gene"):
            gslug = _kg_slug(pitem["gene"], 50)
            if gslug:
                gkey = _add_node(f"gene:{gslug}", "Gene", str(pitem["gene"]))
                _add_edge(gkey, pr_key, "ENCODES")

    # 7. Compounds / Small molecules (PubChem / ChEMBL)
    comp_items: list[dict] = []
    if tool_name == "pubchem_compound":
        cid = res.get("cid") or args.get("cid")
        if cid:
            comp_items.append({
                "key": f"compound:CID{_kg_slug(cid, 30)}",
                "name": res.get("name") or res.get("iupac_name") or args.get("name") or f"CID {cid}",
                "props": {"cid": cid, "smiles": res.get("canonical_smiles") or res.get("smiles"),
                          "formula": res.get("molecular_formula"), "mw": res.get("molecular_weight")},
            })
    elif tool_name in ("chembl_search", "chembl_target", "chembl_activities") or (
        tool_name in ("database_search", "database_import")
        and str(args.get("database") or res.get("database") or "").lower() in ("pubchem", "chembl")
    ):
        for item in (res.get("results") or res.get("molecules") or res.get("activities") or [])[:4]:
            if not isinstance(item, dict):
                continue
            chembl_id = item.get("molecule_chembl_id") or item.get("chembl_id")
            cid = item.get("cid")
            if chembl_id:
                comp_items.append({
                    "key": f"compound:{_kg_slug(chembl_id, 40)}",
                    "name": item.get("pref_name") or item.get("name") or str(chembl_id),
                    "props": {"chembl_id": chembl_id, "smiles": item.get("smiles"),
                              "standard_type": item.get("standard_type"), "standard_value": item.get("standard_value"),
                              "standard_units": item.get("standard_units")},
                })
            elif cid:
                comp_items.append({
                    "key": f"compound:CID{_kg_slug(cid, 30)}",
                    "name": item.get("name") or f"CID {cid}",
                    "props": {"cid": cid, "smiles": item.get("smiles")},
                })
    for citem in comp_items:
        source_kind = "enrich"
        _ensure_project()
        ckey = _add_node(citem["key"], "Compound", str(citem["name"]), citem.get("props"))
        _add_edge(pkey, ckey, "STUDIES")

    # 8. Genes, pathways, diseases, and STRING protein-protein interactions
    if tool_name in ("ensembl_lookup", "ncbi_gene", "crispr_design_sgrna", "crispr_safety_check"):
        gsym = res.get("symbol") or res.get("display_name") or res.get("gene") or args.get("symbol") or args.get("gene")
        gid = res.get("gene_id") or res.get("ensembl_id") or res.get("id")
        if gsym or gid:
            source_kind = "enrich"
            _ensure_project()
            gslug = _kg_slug(gsym or gid, 60)
            if gslug:
                gkey = _add_node(f"gene:{gslug}", "Gene", str(gsym or gid),
                                 {"ensembl_id": res.get("ensembl_id"), "gene_id": gid, "organism": res.get("organism")})
                _add_edge(pkey, gkey, "STUDIES")
    if tool_name == "string_interactions":
        partners = res.get("interactions") or res.get("results") or []
        if isinstance(partners, list) and partners:
            source_kind = "enrich"
            _ensure_project()
            for row in partners[:6]:
                if not isinstance(row, dict):
                    continue
                pa = row.get("preferredName_A") or row.get("protein_a") or row.get("source")
                pb = row.get("preferredName_B") or row.get("protein_b") or row.get("target")
                if pa and pb:
                    ka = _add_node(f"protein:{_kg_slug(pa, 50)}", "Protein", str(pa))
                    kb = _add_node(f"protein:{_kg_slug(pb, 50)}", "Protein", str(pb))
                    score = row.get("score")
                    conf = float(score) if isinstance(score, (int, float)) and 0 <= float(score) <= 1 else None
                    _add_edge(ka, kb, "INTERACTS_WITH", confidence=conf)
                    _add_edge(pkey, ka, "STUDIES")
    if tool_name in ("kegg_lookup", "reactome_lookup"):
        for item in (res.get("results") or ([res] if res.get("id") else []))[:4]:
            if isinstance(item, dict) and (item.get("id") or item.get("stId")):
                pid_val = str(item.get("stId") or item.get("id"))
                pslug = _kg_slug(pid_val, 60)
                if pslug:
                    source_kind = "enrich"
                    _ensure_project()
                    pw_key = _add_node(f"pathway:{pslug}", "Pathway", str(item.get("name") or item.get("displayName") or pid_val),
                                       {"pathway_id": pid_val, "source_db": tool_name})
                    _add_edge(pkey, pw_key, "STUDIES")
    if tool_name in ("clinvar_search", "opentargets_search"):
        for item in (res.get("results") or res.get("diseases") or [])[:4]:
            if isinstance(item, dict):
                dname = item.get("disease") or item.get("disease_name") or item.get("name") or item.get("condition")
                did = item.get("disease_id") or item.get("efo_id") or item.get("id") or dname
                if did:
                    dslug = _kg_slug(did, 60)
                    if dslug:
                        source_kind = "enrich"
                        _ensure_project()
                        dkey = _add_node(f"disease:{dslug}", "Disease", str(dname or did), {"disease_id": str(did)})
                        _add_edge(pkey, dkey, "STUDIES")

    # 9. Literature / Papers (PubMed, Europe PMC, arXiv, bioRxiv, Library)
    paper_rows: list[dict] = []
    if tool_name in ("pubmed_abstract", "paper_details", "library_add", "library_read", "paper_ingest"):
        if isinstance(res.get("paper"), dict):
            paper_rows.append(res["paper"])
        elif isinstance(res.get("papers"), list):
            paper_rows.extend([p for p in res["papers"][:4] if isinstance(p, dict)])
        elif res.get("pmid") or res.get("doi") or res.get("arxiv_id") or res.get("title"):
            paper_rows.append(res)
    elif tool_name in ("pubmed_search", "europepmc_search", "paper_search", "arxiv_search", "biorxiv_search",
                       "semantic_scholar_search"):
        for item in (res.get("results") or res.get("papers") or [])[:3]:
            if isinstance(item, dict):
                paper_rows.append(item)
    for prow in paper_rows:
        pmid = prow.get("pmid")
        doi = prow.get("doi")
        arxiv = prow.get("arxiv_id") or prow.get("arxiv")
        pkey_val = None
        if pmid:
            pkey_val = f"paper:PMID{_kg_slug(pmid, 30)}"
        elif arxiv:
            pkey_val = f"paper:ARXIV_{_kg_slug(arxiv, 40)}"
        elif doi:
            pkey_val = f"paper:DOI_{_kg_slug(doi, 90)}"
        if pkey_val:
            source_kind = "enrich"
            _ensure_project()
            ptitle = prow.get("title") or pkey_val.split(":", 1)[1]
            pp_key = _add_node(
                pkey_val, "Paper", str(ptitle),
                {"pmid": pmid, "doi": doi, "arxiv": arxiv, "year": prow.get("year"), "journal": prow.get("journal")},
            )
            _add_edge(pkey, pp_key, "CITES")

    # Don't write a bare project node alone when no entity was extracted
    meaningful_nodes = [n for k, n in nodes_by_key.items() if k != pkey]
    if not meaningful_nodes and not edges:
        return None

    try:
        out = upsert(
            db, scope, list(nodes_by_key.values()), edges,
            source=source_kind, mirror=True, chat_id=chat_id,
        )
        changed = int(out.get("nodes_created") or 0) + int(out.get("nodes_updated") or 0) + \
            int(out.get("edges_created") or 0) + int(out.get("edges_updated") or 0)
        return out if changed > 0 else None
    except Exception:  # noqa: BLE001 - auto project DB sync must never interrupt a turn
        db.rollback()
        return None


# ---------------------------------------------------------------------------
# Neo4j (optional)
# ---------------------------------------------------------------------------
def _rows(db) -> dict:
    ensure_schema(db)
    out = {}
    for row in db.execute(
        "SELECT setting_key, setting_value FROM phonos_agent_settings WHERE setting_key LIKE %s",
        ("graph_%",),
    ).fetchall():
        item = as_dict(row) or {}
        out[item.get("setting_key")] = item.get("setting_value") or ""
    return out


def neo4j_config(db, *, with_secret: bool = False) -> dict:
    import os

    rows = _rows(db)
    url = (os.environ.get("PHONOS_NEO4J_URL") or rows.get("graph_neo4j_url") or "").strip().rstrip("/")
    user = (os.environ.get("PHONOS_NEO4J_USER") or rows.get("graph_neo4j_user") or "neo4j").strip()
    database = (os.environ.get("PHONOS_NEO4J_DATABASE") or rows.get("graph_neo4j_database") or "neo4j").strip()
    env_password = os.environ.get("PHONOS_NEO4J_PASSWORD") or ""
    sealed = rows.get("graph_neo4j_password") or ""
    password = env_password
    if not password and sealed and with_secret:
        try:
            password = data_crypto.unseal(NEO4J_LABEL, sealed) or ""
        except Exception:  # noqa: BLE001
            password = ""
    enabled = bool(url) and rows.get("graph_neo4j_enabled", "1") != "0"
    info = {
        "enabled": enabled,
        "url": url,
        "user": user,
        "database": database,
        "password_set": bool(env_password or sealed),
        "source": "environment" if os.environ.get("PHONOS_NEO4J_URL") else ("settings" if url else "none"),
        "mirror": rows.get("graph_mirror", "1") != "0",
    }
    if with_secret:
        info["password"] = password
    return info


def save_neo4j_config(db, user_id: int, payload: dict) -> dict:
    from .settings import SettingsError, _upsert_setting, validate_url

    if "url" in payload:
        url = str(payload.get("url") or "").strip()
        if url:
            try:
                url = validate_url(url, field="Neo4j URL")
            except SettingsError as exc:
                raise GraphError(str(exc)) from exc
        _upsert_setting(db, "graph_neo4j_url", url, user_id)
    if "user" in payload:
        _upsert_setting(db, "graph_neo4j_user", str(payload.get("user") or "neo4j").strip()[:80], user_id)
    if "database" in payload:
        name = re.sub(r"[^A-Za-z0-9_.-]", "", str(payload.get("database") or "neo4j"))[:63] or "neo4j"
        _upsert_setting(db, "graph_neo4j_database", name, user_id)
    if "enabled" in payload:
        _upsert_setting(db, "graph_neo4j_enabled", "1" if payload.get("enabled") else "0", user_id)
    if "mirror" in payload:
        _upsert_setting(db, "graph_mirror", "1" if payload.get("mirror") else "0", user_id)
    if payload.get("clear_password"):
        db.execute("DELETE FROM phonos_agent_settings WHERE setting_key = %s", ("graph_neo4j_password",))
    if str(payload.get("password") or "").strip():
        try:
            sealed = data_crypto.seal(NEO4J_LABEL, str(payload["password"]).strip())
        except Exception as exc:  # noqa: BLE001
            raise GraphError(f"The password could not be stored: {exc}") from exc
        _upsert_setting(db, "graph_neo4j_password", sealed, user_id)
    db.commit()
    return neo4j_config(db)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def neo4j_run(db, statement: str, parameters: dict | None = None, *, write: bool = False,
              timeout: int = NEO4J_TIMEOUT_S) -> dict:
    """Run one Cypher statement over Neo4j's HTTP transactional API."""
    cfg = neo4j_config(db, with_secret=True)
    if not cfg.get("url"):
        raise GraphError("No Neo4j endpoint is configured (Copilot Settings → Connections).")
    url = f"{cfg['url']}/db/{cfg['database']}/tx/commit"
    body = json.dumps({"statements": [{"statement": statement, "parameters": parameters or {},
                                       "resultDataContents": ["row"]}]}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json",
               "User-Agent": "phonos-agent/1.0"}
    if not write:
        headers["access-mode"] = "READ"
    if cfg.get("password"):
        token = base64.b64encode(f"{cfg['user']}:{cfg['password']}".encode()).decode()
        headers["Authorization"] = "Basic " + token
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            data = json.loads(response.read(4 * 1024 * 1024).decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        raise GraphError(f"Neo4j answered with HTTP {exc.code}.") from exc
    except Exception as exc:  # noqa: BLE001
        raise GraphError(f"Could not reach Neo4j: {exc}") from exc
    errors = data.get("errors") or []
    if errors:
        first = errors[0] if isinstance(errors[0], dict) else {}
        raise GraphError(f"Neo4j: {first.get('code', '')} {first.get('message', '')}".strip())
    results = data.get("results") or [{}]
    first = results[0] if results else {}
    columns = first.get("columns") or []
    rows = [item.get("row") for item in (first.get("data") or []) if isinstance(item, dict)]
    return {"columns": columns, "rows": rows}


def neo4j_test(db) -> dict:
    try:
        result = neo4j_run(db, "RETURN 1 AS ok")
        return {"ok": True, "detail": "Connected.", "result": result}
    except GraphError as exc:
        return {"ok": False, "detail": str(exc)}


def cypher_read(db, statement: str, parameters: dict | None = None, *, limit: int = 200) -> dict:
    text = str(statement or "").strip().rstrip(";")
    if not text:
        raise GraphError("A Cypher query is required.")
    if ";" in text:
        raise GraphError("Send one statement at a time.")
    if _CYPHER_WRITE.search(text):
        raise GraphError("Only read queries are allowed (no CREATE, MERGE, SET, DELETE, REMOVE, DROP or admin calls).")
    if not re.search(r"\bLIMIT\s+\d+\s*$", text, re.I):
        text += f" LIMIT {max(1, min(int(limit), 1000))}"
    return neo4j_run(db, text, parameters or {})


def _mirror_upsert(db, scope: str, nodes: list[dict], edges: list[dict]) -> dict | None:
    cfg = neo4j_config(db)
    if not cfg.get("enabled") or not cfg.get("mirror"):
        return None
    try:
        if nodes:
            neo4j_run(db, (
                "UNWIND $nodes AS n MERGE (x:PhonosNode {scope: $scope, key: n.key}) "
                "SET x.label = n.label, x.name = n.name, x.props = n.props"
            ), {"scope": scope, "nodes": [{**n, "props": n["props"]} for n in nodes]}, write=True)
        if edges:
            neo4j_run(db, (
                "UNWIND $edges AS e MERGE (a:PhonosNode {scope: $scope, key: e.src}) "
                "MERGE (b:PhonosNode {scope: $scope, key: e.dst}) "
                "MERGE (a)-[r:PHONOS_REL {rel: e.rel}]->(b) SET r.props = e.props"
            ), {"scope": scope, "edges": edges}, write=True)
        return {"ok": True}
    except GraphError as exc:
        return {"ok": False, "detail": str(exc)}
