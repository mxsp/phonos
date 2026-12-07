"""The research journal and the evidence log: what a project has established so far.

Long scientific work outlives any one chat.  The **journal** keeps hypotheses,
open questions, decisions, results, to-dos and notes with a status
(``open`` → ``supported`` / ``refuted`` / ``done`` …); the **evidence log** keeps
claims with the sources that support or contradict them (a library passage, a
paper, a job, a database record, an experiment) and a confidence.  Both live in
the project's scope (``project:<id>``, else ``user:<id>``), so every chat in the
project sees the same state, and a digest of it is part of the system prompt.
"""

from __future__ import annotations

import json
import re

from .db import as_dict, as_dicts, ensure_schema, load_json

KINDS = ("hypothesis", "question", "decision", "result", "todo", "note")
STATUSES = ("open", "testing", "supported", "refuted", "inconclusive", "done", "dropped")
STANCES = ("supports", "refutes", "mixed", "context")
SOURCE_TYPES = ("paper", "library", "job", "database", "experiment", "web", "analysis", "other")
MAX_ENTRIES = 5000


class JournalError(ValueError):
    pass


def _choice(value, choices, default, field):
    text = str(value or default).strip().lower()
    if text not in choices:
        raise JournalError(f"{field} must be one of: " + ", ".join(choices))
    return text


def _tags(value) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    return sorted({re.sub(r"\s+", "-", str(t).strip().lower())[:40] for t in (value or []) if str(t).strip()})[:12]


def _refs(value) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[,;\n]", value)
    return [" ".join(str(r).split())[:200] for r in (value or []) if str(r).strip()][:20]


def _confidence(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise JournalError("confidence must be a number between 0 and 1.") from exc
    if 1 < number <= 100:
        number /= 100
    if not 0 <= number <= 1:
        raise JournalError("confidence must be a number between 0 and 1.")
    return round(number, 3)


def _entry_out(row: dict | None) -> dict | None:
    if not row:
        return None
    return {"id": row["id"], "ref": f"J{row['id']}", "kind": row["kind"], "title": row["title"],
            "body": row.get("body") or "", "status": row.get("status") or "", "tags": load_json(row.get("tags"), []) or [],
            "refs": load_json(row.get("refs"), []) or [], "chat_id": row.get("chat_id"),
            "created": str(row.get("created_at") or "")[:19], "updated": str(row.get("updated_at") or "")[:19]}


def _evidence_out(row: dict | None) -> dict | None:
    if not row:
        return None
    return {"id": row["id"], "ref": f"E{row['id']}", "claim": row["claim"], "stance": row["stance"],
            "source_type": row["source_type"], "source": row["source_ref"], "quote": row.get("quote") or "",
            "confidence": row.get("confidence"), "note": row.get("note") or "", "chat_id": row.get("chat_id"),
            "created": str(row.get("created_at") or "")[:19]}


def _parse_ref(ref, prefix: str) -> int:
    match = re.match(rf"^{prefix}?(\d+)$", str(ref or "").strip(), re.I)
    if not match:
        raise JournalError(f"Not a {prefix}… reference: {ref!r}.")
    return int(match.group(1))


# ---------------------------------------------------------------------------
# journal
# ---------------------------------------------------------------------------
def add_entry(db, scope: str, *, user_id: int, chat_id: int | None, kind: str, title: str, body: str = "",
              status: str = "", tags=None, refs=None) -> dict:
    ensure_schema(db)
    kind = _choice(kind, KINDS, "note", "kind")
    title = " ".join(str(title or "").split())[:300]
    if not title:
        raise JournalError("A journal entry needs a title.")
    default_status = {"hypothesis": "open", "question": "open", "todo": "open"}.get(kind, "")
    status = _choice(status, STATUSES, default_status, "status") if (status or default_status) else ""
    count = as_dict(db.execute("SELECT COUNT(*) AS n FROM phonos_agent_journal WHERE scope_key = %s", (scope,)).fetchone())
    if int((count or {}).get("n") or 0) >= MAX_ENTRIES:
        raise JournalError("The journal is full; close or remove old entries first.")
    cursor = db.execute(
        "INSERT INTO phonos_agent_journal (scope_key, user_id, chat_id, kind, title, body, status, tags, refs) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (scope, user_id, chat_id, kind, title, str(body or "")[:8000], status or None, json.dumps(_tags(tags)),
         json.dumps(_refs(refs))),
    )
    db.commit()
    return get_entry(db, scope, cursor.lastrowid)


def get_entry(db, scope: str, ref) -> dict | None:
    ensure_schema(db)
    row = db.execute("SELECT * FROM phonos_agent_journal WHERE scope_key = %s AND id = %s",
                     (scope, _parse_ref(ref, "J"))).fetchone()
    return _entry_out(as_dict(row))


def update_entry(db, scope: str, ref, *, status=None, body=None, append=None, title=None, tags=None, refs=None) -> dict:
    entry = get_entry(db, scope, ref)
    if not entry:
        raise JournalError(f"No journal entry {ref}.")
    sets, params = [], []
    if status is not None:
        sets.append("status = %s")
        params.append(_choice(status, STATUSES, "", "status"))
    if title:
        sets.append("title = %s")
        params.append(" ".join(str(title).split())[:300])
    if body is not None or append:
        text = str(body) if body is not None else entry["body"]
        if append:
            text = (text + "\n\n" if text else "") + str(append)
        sets.append("body = %s")
        params.append(text[:8000])
    if tags is not None:
        sets.append("tags = %s")
        params.append(json.dumps(_tags(tags)))
    if refs is not None:
        sets.append("refs = %s")
        params.append(json.dumps(sorted(set(entry["refs"]) | set(_refs(refs)))[:20]))
    if not sets:
        raise JournalError("Nothing to change: pass status, body, append, title, tags or refs.")
    db.execute("UPDATE phonos_agent_journal SET " + ", ".join(sets) + ", updated_at = CURRENT_TIMESTAMP "
               "WHERE id = %s AND scope_key = %s", (*params, entry["id"], scope))
    db.commit()
    return get_entry(db, scope, entry["id"])


def delete_entry(db, scope: str, ref) -> None:
    entry = get_entry(db, scope, ref)
    if not entry:
        raise JournalError(f"No journal entry {ref}.")
    db.execute("DELETE FROM phonos_agent_journal WHERE id = %s AND scope_key = %s", (entry["id"], scope))
    db.commit()


def list_entries(db, scope: str, *, kind: str = "", status: str = "", text: str = "", open_only: bool = False,
                 limit: int = 50) -> list[dict]:
    ensure_schema(db)
    sql, params = "SELECT * FROM phonos_agent_journal WHERE scope_key = %s", [scope]
    if kind:
        sql += " AND kind = %s"
        params.append(_choice(kind, KINDS, "", "kind"))
    if status:
        sql += " AND status = %s"
        params.append(_choice(status, STATUSES, "", "status"))
    if open_only:
        sql += " AND status IN ('open', 'testing')"
    if text:
        sql += " AND (LOWER(title) LIKE %s OR LOWER(COALESCE(body, '')) LIKE %s OR LOWER(COALESCE(tags, '')) LIKE %s)"
        like = f"%{text.lower()[:120]}%"
        params += [like, like, like]
    sql += " ORDER BY updated_at DESC, id DESC LIMIT %s"
    params.append(max(1, min(int(limit or 50), 500)))
    return [_entry_out(r) for r in as_dicts(db.execute(sql, tuple(params)).fetchall())]


# ---------------------------------------------------------------------------
# evidence
# ---------------------------------------------------------------------------
def add_evidence(db, scope: str, *, user_id: int, chat_id: int | None, claim: str, source: str, stance: str = "supports",
                 source_type: str = "", quote: str = "", confidence=None, note: str = "") -> dict:
    ensure_schema(db)
    claim = " ".join(str(claim or "").split())[:600]
    source = " ".join(str(source or "").split())[:300]
    if not claim or not source:
        raise JournalError("Evidence needs a claim and a source (P12:3, PMID:…, doi:…, job:…, an accession).")
    stance = _choice(stance, STANCES, "supports", "stance")
    source_type = _choice(source_type or guess_source_type(source), SOURCE_TYPES, "other", "source_type")
    cursor = db.execute(
        "INSERT INTO phonos_agent_evidence (scope_key, user_id, chat_id, claim, stance, source_type, source_ref, quote, "
        "confidence, note) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (scope, user_id, chat_id, claim, stance, source_type, source, str(quote or "")[:1500] or None,
         _confidence(confidence), str(note or "")[:1000] or None),
    )
    db.commit()
    row = db.execute("SELECT * FROM phonos_agent_evidence WHERE id = %s", (cursor.lastrowid,)).fetchone()
    return _evidence_out(as_dict(row))


def guess_source_type(source: str) -> str:
    low = str(source or "").lower()
    if re.match(r"^p\d+(:\d+)?$", low):
        return "library"
    if low.startswith(("pmid", "doi", "arxiv", "pmc", "10.")):
        return "paper"
    if low.startswith("job"):
        return "job"
    if low.startswith(("http://", "https://")):
        return "web"
    if re.match(r"^(chembl\d+|[opq]\d[a-z0-9]{3}\d|\d[a-z0-9]{3}|cid\s?\d+|ens[a-z]*\d+|uniprot|pdb|pubchem)", low):
        return "database"
    return "other"


def list_evidence(db, scope: str, *, text: str = "", stance: str = "", limit: int = 50) -> list[dict]:
    ensure_schema(db)
    sql, params = "SELECT * FROM phonos_agent_evidence WHERE scope_key = %s", [scope]
    if text:
        sql += " AND (LOWER(claim) LIKE %s OR LOWER(source_ref) LIKE %s OR LOWER(COALESCE(quote, '')) LIKE %s)"
        like = f"%{text.lower()[:120]}%"
        params += [like, like, like]
    if stance:
        sql += " AND stance = %s"
        params.append(_choice(stance, STANCES, "", "stance"))
    sql += " ORDER BY id DESC LIMIT %s"
    params.append(max(1, min(int(limit or 50), 500)))
    return [_evidence_out(r) for r in as_dicts(db.execute(sql, tuple(params)).fetchall())]


def delete_evidence(db, scope: str, ref) -> None:
    eid = _parse_ref(ref, "E")
    cursor = db.execute("DELETE FROM phonos_agent_evidence WHERE id = %s AND scope_key = %s", (eid, scope))
    if not getattr(cursor, "rowcount", 0):
        raise JournalError(f"No evidence {ref}.")
    db.commit()


def claims(db, scope: str, *, limit: int = 200) -> list[dict]:
    """Evidence grouped by claim: ``[{claim, supports, refutes, mixed, sources: [...]}]``."""
    groups: dict[str, dict] = {}
    for item in list_evidence(db, scope, limit=limit * 3):
        key = item["claim"].lower()
        group = groups.setdefault(key, {"claim": item["claim"], "supports": 0, "refutes": 0, "mixed": 0, "context": 0,
                                        "items": []})
        group[item["stance"]] += 1
        group["items"].append(item)
    return list(groups.values())[:limit]


# ---------------------------------------------------------------------------
# prompt digest
# ---------------------------------------------------------------------------
def prompt_block(db, scope: str) -> str:
    """Open hypotheses, questions and to-dos plus recent decisions and results, for the Session part."""
    try:
        ensure_schema(db)
        open_items = list_entries(db, scope, open_only=True, limit=12)
        recent = [e for e in list_entries(db, scope, limit=20) if e["kind"] in ("decision", "result")][:5]
        n_evidence = int((as_dict(db.execute("SELECT COUNT(*) AS n FROM phonos_agent_evidence WHERE scope_key = %s",
                                             (scope,)).fetchone()) or {}).get("n") or 0)
    except Exception:  # noqa: BLE001 - never block a turn on the journal
        db.rollback()
        return ""
    if not open_items and not recent and not n_evidence:
        return ""
    lines = ["Research journal (shared by every chat in this scope; update it with journal_add / journal_update):"]
    for entry in open_items:
        lines.append(f"- [{entry['ref']} {entry['kind']}, {entry['status']}] {entry['title'][:160]}")
    for entry in recent:
        lines.append(f"- [{entry['ref']} {entry['kind']}] {entry['title'][:160]}")
    if n_evidence:
        lines.append(f"Evidence log: {n_evidence} item(s); evidence_list shows them by claim.")
    return "\n".join(lines) + "\n"
