"""Project research registry shared by the dashboard and Pandora."""
from __future__ import annotations

import json
from uuid import uuid4

from production.encryption_util import decrypt, encrypt
from .projects import (get_project_assignment, PROJECT_ROLE_MANAGER,
                       PROJECT_ROLE_CONTRIBUTOR, PROJECT_ROLE_VIEWER)

STATES = {
    "sample": ("Available", "Reserved", "Used", "Archived"),
    "experiment": ("Planned", "In progress", "Completed", "Paused", "Archived"),
    "analysis": ("Saved",),
}
WRITERS = {PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR}
MAX_SHEET = 4 * 1024 * 1024


class ResearchError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def access(db, user_id, project_id, *, write=False):
    role = get_project_assignment(db, user_id, project_id)
    if role not in WRITERS | {PROJECT_ROLE_VIEWER} or (write and role not in WRITERS):
        raise ResearchError("You do not have the required project permissions.", 403)
    if not db.execute("SELECT id FROM projects WHERE id=%s AND is_archived=0", (project_id,)).fetchone():
        raise ResearchError("Project unavailable.", 404)
    return role in WRITERS


def _seal(value, key):
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > MAX_SHEET:
        raise ResearchError("Save a smaller selection. The limit is 4 MiB.", 413)
    data = encrypt(raw, aad=key.encode())
    if not data:
        raise ResearchError("Could not protect this record.", 500)
    return data


def _open(value, key):
    raw = decrypt(bytes(value), aad=key.encode())
    if not raw:
        raise ResearchError("Unable to read the encrypted record.", 500)
    return json.loads(raw)


def _summary(row):
    return dict(_open(row["details"], row["id"]), id=row["record_id"], revision=row["revision"],
                kind=row["kind"], author=row["username"], saved=str(row["created_at"]))


_FIELDS = """SELECT r.id, r.record_id, r.kind, r.revision, r.created_at, r.details, u.username
             FROM research_records r LEFT JOIN users u ON u.id=r.author_id
             WHERE r.project_id=%s"""


def records(db, project_id):
    rows = db.execute(_FIELDS + """
        AND NOT EXISTS (SELECT 1 FROM research_records newer WHERE newer.project_id=r.project_id
                        AND newer.record_id=r.record_id AND newer.revision>r.revision)
        ORDER BY r.created_at DESC, r.id""", (project_id,)).fetchall()
    return [_summary(r) for r in rows]


def history(db, project_id, record_id):
    rows = db.execute(_FIELDS + " AND r.record_id=%s ORDER BY r.revision DESC",
                      (project_id, record_id)).fetchall()
    if not rows:
        raise ResearchError("Record not found.", 404)
    return [_summary(r) for r in rows]


def worksheet(db, project_id, record_id):
    row = db.execute("""SELECT id, worksheet FROM research_records
        WHERE project_id=%s AND record_id=%s AND kind='analysis'""", (project_id, record_id)).fetchone()
    if not row:
        raise ResearchError("Analysis not found.", 404)
    return _open(row["worksheet"], row["id"] + ":sheet")


def resources(db, project_id):
    rows = db.execute("""
        SELECT 'file' AS kind, CAST(id AS TEXT) AS ref, name FROM files WHERE project_id=%s
        UNION ALL SELECT 'job', job_id, COALESCE(NULLIF(name,''),model) FROM jobs WHERE project_id=%s
        UNION ALL SELECT 'notebook', CAST(id AS TEXT), name FROM notebooks
        WHERE project_id=%s AND COALESCE(is_deleted,0)=0 ORDER BY kind, name""",
        (project_id, project_id, project_id)).fetchall()
    return [{"ref": r["kind"] + ":" + r["ref"], "title": r["name"]} for r in rows if r["ref"]]


def _text(data, key, limit, required=False):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ResearchError(f"Invalid {key}. Use up to {limit} characters.")
    return value.strip()


def _validate_sheet(value):
    if not isinstance(value, dict):
        raise ResearchError("A worksheet is required.")
    raw, columns = value.get("raw"), value.get("columns")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 10000 or not isinstance(raw[0], list):
        raise ResearchError("Expected 1–10,000 rows.")
    width = len(raw[0])
    if not 1 <= width <= 128 or width * len(raw) > 100000:
        raise ResearchError("Worksheet exceeds 128 columns or 100,000 cells.")
    if not isinstance(columns, list) or len(columns) > width or not all(isinstance(k, str) for k in columns):
        raise ResearchError("Invalid column labels.")
    if any(not isinstance(row, list) or len(row) != width or
           not all(isinstance(cell, str) for cell in row) for row in raw):
        raise ResearchError("Expected a rectangular grid of text values.")
    return {"columns": columns, "raw": raw}


def save(db, user_id, project_id, data, record_id=None):
    """Append a revision without committing. A unique constraint rejects concurrent edits."""
    access(db, user_id, project_id, write=True)
    if not isinstance(data, dict):
        raise ResearchError("Expected a JSON record.")
    kind = _text(data, "kind", 16, True)
    if kind not in STATES:
        raise ResearchError("Unknown record type.")
    state = data.get("state", STATES[kind][0])
    if state not in STATES[kind]:
        raise ResearchError("Invalid status.")
    revision = 1
    if record_id is not None:
        previous = history(db, project_id, record_id)[0]
        if previous["kind"] != kind or kind == "analysis":
            raise ResearchError("Record type and saved worksheets are immutable.")
        if data.get("revision") != previous["revision"]:
            raise ResearchError("Another change was saved. Refresh before editing.", 409)
        revision = previous["revision"] + 1
    else:
        record_id = uuid4().hex

    details = {"title": _text(data, "title", 160, True), "state": state,
               "notes": _text(data, "notes", 6000), "label": _text(data, "label", 240)}
    links = data.get("links", [])
    if not isinstance(links, list) or len(links) > 100 or not all(isinstance(k, str) for k in links):
        raise ResearchError("Use up to 100 project references.")
    details["links"] = list(dict.fromkeys(links))
    if links:
        valid = {item["ref"] for item in resources(db, project_id)}
        details["linked_revisions"] = {}
        if kind != "sample":
            for item in records(db, project_id):
                if item["kind"] == "sample" or (kind == "analysis" and item["kind"] == "experiment"):
                    key_ref = item["kind"] + ":" + item["id"]
                    valid.add(key_ref)
                    if key_ref in links:
                        details["linked_revisions"][key_ref] = item["revision"]
        if not set(links) <= valid:
            raise ResearchError("Unknown or unavailable reference in this project.")

    key = uuid4().hex
    payload = None
    if kind == "analysis":
        sheet = _validate_sheet(data.get("worksheet"))
        details["rows"] = len(sheet["raw"])
        details["columns"] = len(sheet["raw"][0])
        payload = _seal(sheet, key + ":sheet")
    result = db.execute("""
        INSERT INTO research_records (id, project_id, record_id, revision, kind, author_id, details, worksheet)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(project_id,record_id,revision) DO NOTHING RETURNING id""",
        (key, project_id, record_id, revision, kind, user_id, _seal(details, key), payload)).fetchone()
    if not result:
        raise ResearchError("Another change was saved. Refresh before editing.", 409)
    return history(db, project_id, record_id)[0]
