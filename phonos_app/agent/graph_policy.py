"""Graph policy: which parts of a knowledge graph are *stored* and which are *shown*.

One small JSON object per graph scope (``project:<id>`` or ``user:<id>``), kept in
``phonos_agent_settings`` under ``graphpolicy:<scope>``::

    {
      "ingest":  {"labels_off": ["Paper"], "sources_off": ["enrich"]},
      "display": {"labels_off": ["File"],  "sources_off": [], "rels_off": ["HAS_FILE"]}
    }

* **Ingest** is enforced at write time by ``graph.upsert`` (so the project importer,
  Copilot's ``graph_upsert`` and ``graph_enrich`` all honor it).  Disabled node types
  are never written, and relationships that would touch one are skipped.
* **Display** is only a default filter for ``graph.snapshot``; it never changes stored
  data, so it can be flipped back at any time.

Everything is allowed by default, so graphs created before this module existed behave
exactly as before.  The policy is a deny-list on purpose: a new node type that appears
later (Copilot invents labels freely) is stored unless somebody turned it off.
"""

from __future__ import annotations

import json
import re

from .db import as_dict, ensure_schema, load_json

SETTING_PREFIX = "graphpolicy:"
MAX_ITEMS = 60

# Node types grouped into the layers shown in the UI.  Labels outside these lists still
# work (they appear under "Other" as soon as the graph contains them).
LAYERS: dict[str, dict] = {
    "phonos": {"title": "Phonos project data",
               "labels": ["Project", "Job", "File", "Model", "Pipeline", "Flow", "Artifact", "Notebook", "Member",
                          "Chat", "Question", "Database"]},
    "proteins": {"title": "Proteins & genomics",
                 "labels": ["Protein", "Structure", "Gene", "Organism", "Pocket", "Pathway", "Disease"]},
    "molecules": {"title": "Small molecules",
                  "labels": ["Compound", "Target", "Assay"]},
    "literature": {"title": "Literature",
                   "labels": ["Paper"]},
}

# ``source`` column of nodes and edges: who wrote them.
SOURCES: dict[str, str] = {
    "phonos": "Imported from Phonos (jobs, files, models, pipelines)",
    "auto_map": "Auto-mapped from project files, jobs, chat & entities",
    "enrich": "Fetched from public databases (UniProt, PubChem, ...)",
    "copilot": "Added by Copilot",
    "chat": "From Copilot chats (what each question used and produced)",
}

_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,40}$")
_SOURCE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")
_REL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,60}$")


class PolicyError(ValueError):
    pass


def default_policy() -> dict:
    return {
        "ingest": {"labels_off": [], "sources_off": []},
        "display": {"labels_off": [], "sources_off": [], "rels_off": []},
    }


def normalize_label(value) -> str:
    """Same normalisation as graph labels (``protein`` -> ``Protein``)."""
    text = re.sub(r"[^A-Za-z0-9_]", "_", str(value or "").strip())
    if not _LABEL_RE.match(text):
        raise PolicyError(f"Invalid node type '{str(value)[:40]}'.")
    return text[:1].upper() + text[1:]


def _clean_list(values, kind: str) -> list[str]:
    if values in (None, ""):
        return []
    if not isinstance(values, (list, tuple)):
        raise PolicyError(f"{kind} must be a list.")
    out: list[str] = []
    for raw in values[:MAX_ITEMS]:
        if kind == "label":
            item = normalize_label(raw)
        elif kind == "source":
            item = str(raw or "").strip().lower()
            if not _SOURCE_RE.match(item):
                raise PolicyError(f"Invalid source '{str(raw)[:40]}'.")
        else:
            item = re.sub(r"[^A-Za-z0-9_]", "_", str(raw or "").strip()).upper()
            if not _REL_RE.match(item):
                raise PolicyError(f"Invalid relationship type '{str(raw)[:40]}'.")
        if item not in out:
            out.append(item)
    return out


def clean(payload, base: dict | None = None) -> dict:
    """Merge a (partial) payload over ``base``; unknown keys are ignored."""
    policy = json.loads(json.dumps(base or default_policy()))
    if payload in (None, ""):
        return policy
    if not isinstance(payload, dict):
        raise PolicyError("The policy must be an object.")
    for section, fields in (("ingest", (("labels_off", "label"), ("sources_off", "source"))),
                            ("display", (("labels_off", "label"), ("sources_off", "source"),
                                         ("rels_off", "rel")))):
        part = payload.get(section)
        if part is None:
            continue
        if not isinstance(part, dict):
            raise PolicyError(f"'{section}' must be an object.")
        for name, kind in fields:
            if name in part:
                policy[section][name] = _clean_list(part.get(name), kind)
    return policy


def _key(scope: str) -> str:
    return SETTING_PREFIX + scope


def load(db, scope: str) -> dict:
    ensure_schema(db)
    row = db.execute("SELECT setting_value FROM phonos_agent_settings WHERE setting_key = %s",
                     (_key(scope),)).fetchone()
    if not row:
        return default_policy()
    try:
        return clean(load_json((as_dict(row) or {}).get("setting_value"), {}) or {})
    except PolicyError:
        return default_policy()


def save(db, scope: str, user_id: int, payload) -> dict:
    """Merge ``payload`` into the stored policy for ``scope`` and return the result."""
    from .settings import _upsert_setting

    policy = clean(payload, load(db, scope))
    _upsert_setting(db, _key(scope), json.dumps(policy, separators=(",", ":")), user_id)
    db.commit()
    return policy


def ingest_allows(policy: dict, label: str, source: str = "") -> bool:
    ingest = (policy or {}).get("ingest") or {}
    if label and label in (ingest.get("labels_off") or []):
        return False
    if source and source in (ingest.get("sources_off") or []):
        return False
    return True


def ingest_off_summary(policy: dict) -> str:
    ingest = (policy or {}).get("ingest") or {}
    parts = [*(ingest.get("labels_off") or []), *[f"source:{s}" for s in ingest.get("sources_off") or []]]
    return ", ".join(parts)


def is_default(policy: dict) -> bool:
    return clean(policy) == default_policy()


def catalog(labels_in_graph=(), sources_in_graph=()) -> dict:
    """Everything the UI can offer as a toggle: the known layers plus whatever the graph holds."""
    known = {label for layer in LAYERS.values() for label in layer["labels"]}
    other = sorted({str(label) for label in labels_in_graph if label} - known)
    layers = [{"id": key, "title": layer["title"], "labels": list(layer["labels"])}
              for key, layer in LAYERS.items()]
    if other:
        layers.append({"id": "other", "title": "Other", "labels": other})
    sources = [{"id": key, "title": title} for key, title in SOURCES.items()]
    extra = sorted({str(s) for s in sources_in_graph if s} - set(SOURCES))
    sources += [{"id": key, "title": key} for key in extra]
    return {"layers": layers, "sources": sources}
