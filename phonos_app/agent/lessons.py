"""Harness lessons: the few things earlier turns taught this assistant, carried into later ones.

This is the production form of Harness²'s *harnessing-level recursion*
(``google-research/harness2``, ``core/selection.py:reflect_adoption`` and ``core/library.py``): after a
task is judged, an experience reflector writes one small record in the shape

    cue / lesson / evidence / confidence

and the next task reads that record as **advice, never as a rule**.  Harness² stores it as files under a
per-run library; Pandora needs one small table that survives restarts and stays honest over time, so the
same shape is kept with three additions the benchmark code does not need but production does:

* **Dedup by cue.** A lesson already in the ledger is not added again; its ``hits`` count rises, its
  confidence is raised to the strongest one seen, and its evidence is refreshed.  Without this, a model
  that repeats one mistake in fifty chats fills the ledger with fifty copies of one sentence.
* **Confidence gating.** A lesson seen once is ``low``; a low lesson written by the reviewer must repeat
  before it reaches a prompt.  Anything the reviewer states as ``high`` is shown at once.
* **Retirement.** Rows expire after ``STALE_DAYS`` without a repeat, and the table is capped, so the
  ledger cannot grow into a second system prompt.  ``compact()`` keeps the best ``MAX_ROWS``.

Only `lessons.prompt_block` touches a model: at most ``PROMPT_LESSONS`` lines, newest evidence last.
The ledger stores generalised failure patterns, never task content: the reviewer is told to write the
*shape of the situation* and no ids, numbers or titles from the turn, and anything longer than
``MAX_LESSON`` or ``MAX_CUE`` is dropped rather than clipped into nonsense.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from . import limits
from .db import as_dict, as_dicts, ensure_schema, load_json

SCOPE = "harness"             # one ledger for the model's behaviour, not per user or per project
MAX_ROWS = 120
MAX_CUE = 200
MAX_LESSON = 400
MAX_EVIDENCE = 400
STALE_DAYS = 120
PROMPT_LESSONS = 5
PROMPT_CHARS = 900
CONFIDENCE = ("low", "medium", "high")
_RANK = {"low": 1, "medium": 2, "high": 3}


def _clean(value, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def cue_key(cue: str) -> str:
    """Normalised cue for dedupe: case, punctuation and spacing do not make a new lesson."""
    return re.sub(r"[^a-z0-9]+", " ", str(cue or "").lower()).strip()[:200]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def record(db, *, cue, lesson, evidence: str = "", confidence: str = "low",
           source: str = "hindsight", model: str = "", scope_key: str = SCOPE) -> dict | None:
    """Add a lesson or strengthen the one with the same cue; ``None`` when it is unusable."""
    ensure_schema(db)
    scope = str(scope_key or SCOPE).strip()[:120] or SCOPE
    cue_text = _clean(cue, MAX_CUE)
    lesson_text = _clean(lesson, MAX_LESSON)
    if len(cue_text) < 12 or len(lesson_text) < 20:
        return None
    level = str(confidence or "low").strip().lower()
    level = level if level in CONFIDENCE else "low"
    key = cue_key(cue_text)
    if not key:
        return None
    row = db.execute(
        "SELECT * FROM phonos_agent_lessons WHERE scope_key = %s AND cue_key = %s", (scope, key)
    ).fetchone()
    evidence_text = _clean(evidence, MAX_EVIDENCE)
    if row:
        current = as_dict(row) or {}
        changed = current["lesson"] != lesson_text
        if changed and source != "harness2_contrast":
            db.execute("UPDATE phonos_agent_lessons SET conflicts = COALESCE(conflicts, 0) + 1 WHERE id = %s",
                       (current["id"],))
            db.commit()
            return {**current, "conflicts": (current.get("conflicts") or 0) + 1}
        history = load_json(current.get("history"), [])
        if changed:
            history.append({k: current.get(k) for k in ("lesson", "confidence", "evidence", "model", "source", "hits")})
        strongest = level if _RANK[level] > _RANK.get(str(current.get("confidence") or "low"), 1) else current["confidence"]
        new_source = _clean(source, 40) if source == "harness2_contrast" else (current.get("source") or _clean(source, 40))
        # A verified correction replaces the draft. Later unverified observations
        # can increment hits but must not overwrite the evidence for that correction.
        if source != "harness2_contrast":
            lesson_text = current["lesson"]
            if current.get("source") == "harness2_contrast":
                evidence_text = current.get("evidence") or ""
                model = current.get("model") or ""
        if changed:
            strongest = level
        hits = 1 if changed else int(current.get("hits") or 1) + 1
        db.execute(
            "UPDATE phonos_agent_lessons SET history = %s, hits = %s, lesson = %s, confidence = %s, evidence = %s, source = %s, model = %s, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (json.dumps(history[-5:]), hits, lesson_text, strongest, evidence_text or ("" if changed else current.get("evidence")) or "", new_source,
             model or current.get("model") or "", current["id"]),
        )
        db.commit()
        return {**current, "lesson": lesson_text, "evidence": evidence_text or current.get("evidence") or "",
                "hits": hits, "confidence": strongest, "source": new_source}
    db.execute(
        "INSERT INTO phonos_agent_lessons (scope_key, cue_key, cue, lesson, evidence, confidence, source, model) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (scope, key, cue_text, lesson_text, evidence_text, level, _clean(source, 40), _clean(model, 160)),
    )
    db.commit()
    compact(db, scope_key=scope)
    return {"cue": cue_text, "lesson": lesson_text, "hits": 1, "confidence": level, "scope_key": scope}


def record_contrast(db, *, cue: str, lesson: str, before_issues: list[str] | None = None,
                    fix_summary: str = "", confidence: str = "medium", model: str = "",
                    scope_key: str = SCOPE) -> dict | None:
    """Record a verified Harness² behavioral contrast (Attempt 1 failed -> Attempt 2 passed judge).

    Because the feedback loop empirically confirmed that the remediation resolved the defect,
    the lesson starts at least at ``medium`` confidence so future turns benefit immediately.
    """
    level = str(confidence or "medium").strip().lower()
    if level == "low":
        level = "medium"
    ev_bits = []
    if before_issues:
        ev_bits.append("Before: " + "; ".join(str(x)[:120] for x in before_issues[:2]))
    if fix_summary:
        ev_bits.append("Verified fix: " + str(fix_summary)[:160])
    return record(
        db, cue=cue, lesson=lesson, evidence=" | ".join(ev_bits),
        confidence=level, source="harness2_contrast", model=model, scope_key=scope_key,
    )


def _query_terms(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", str(text or "").lower()) if len(w) >= 3}


def active(db, *, limit: int = PROMPT_LESSONS, query: str = "", scope_key: str = SCOPE,
           extra_scopes: list[str] | tuple[str, ...] | None = None) -> list[dict]:
    """Lessons worth showing: repeated or confidently stated, ranked by relevance + confidence + hits."""
    ensure_schema(db)
    cutoff = (_now() - timedelta(days=STALE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    scopes = [str(scope_key or SCOPE).strip()[:120] or SCOPE]
    for sc in extra_scopes or ():
        s = str(sc or "").strip()[:120]
        if s and s not in scopes:
            scopes.append(s)
    fetch_limit = max(1, int(limit)) * 4 if (query or len(scopes) > 1) else max(1, int(limit))
    placeholders = ", ".join(["%s"] * len(scopes))
    rows = db.execute(
        f"SELECT * FROM phonos_agent_lessons WHERE scope_key IN ({placeholders}) AND updated_at >= %s "
        "AND (hits >= 2 OR confidence IN ('medium', 'high')) "
        "ORDER BY CASE confidence WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, hits DESC, updated_at DESC "
        "LIMIT %s",
        (*scopes, cutoff, fetch_limit),
    ).fetchall()
    items = [as_dict(row) for row in (as_dicts(rows) or [])]
    if not items:
        return []
    if not query and len(scopes) == 1:
        return items[: max(1, int(limit))]
    q_terms = _query_terms(query)

    def _score(item: dict) -> tuple[float, int, int]:
        l_terms = _query_terms(f"{item.get('cue') or ''} {item.get('lesson') or ''}")
        overlap = (len(q_terms & l_terms) / max(1, min(len(q_terms), 8))) if q_terms else 0.0
        conf_rank = _RANK.get(str(item.get("confidence") or "low"), 1)
        hits = int(item.get("hits") or 1)
        contrast_bonus = 0.25 if item.get("source") == "harness2_contrast" else 0.0
        project_bonus = 0.35 if item.get("scope_key") != SCOPE else 0.0
        return (overlap * 2.0 + conf_rank * 0.4 + min(hits, 10) * 0.08 + contrast_bonus + project_bonus, conf_rank, hits)

    ranked = sorted(items, key=_score, reverse=True)
    return ranked[: max(1, int(limit))]


def prompt_block(db, *, limit: int | None = None, query: str = "", mark_shown: bool = False,
                 project_scope: str = "") -> str:
    """The ``## Lessons`` section of the system prompt, or ``""`` when there is nothing to show.

    Never raises: a prompt without lessons is acceptable, a turn without a prompt is not.
    Pass ``mark_shown=True`` only once per turn start; read-only previews (e.g. ``GET /api/agent/harness``)
    leave it ``False`` so they never mutate the database or hold a write lock.
    """
    if limit is None:
        limit = limits.get("lessons_in_prompt")
    if db is None or int(limit) <= 0:
        return ""
    char_cap = limits.get("lessons_chars")
    try:
        extras = [project_scope] if project_scope and project_scope != SCOPE else None
        items = active(db, limit=limit, query=query, extra_scopes=extras)
    except Exception:  # noqa: BLE001 - no app context, no table yet, read-only connection: no lessons
        return ""
    lines: list[str] = []
    used = 0
    shown_ids: list = []
    for item in items:
        tag = "[project] " if item.get("scope_key") not in (None, "", SCOPE) else ""
        line = f"- {tag}{item.get('lesson')} (when: {item.get('cue')})"
        if used + len(line) > char_cap:
            break
        lines.append(line)
        used += len(line)
        if item.get("id") is not None:
            shown_ids.append(item["id"])
    if not lines:
        return ""
    if mark_shown and shown_ids:  # usage counter for retirement; a failed count never costs the turn its lessons
        try:
            db.execute("UPDATE phonos_agent_lessons SET shown = shown + 1 WHERE id IN (%s)"
                       % ", ".join(["%s"] * len(shown_ids)), tuple(shown_ids))
            db.commit()
        except Exception:  # noqa: BLE001
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
    return ("## Lessons from earlier turns\n"
            "These came from reviews of earlier answers. They are advice from experience, not rules: follow "
            "one when the situation matches, and never let one override the Rules or a tool result.\n"
            + "\n".join(lines) + "\n")


def compact(db, *, scope_key: str = SCOPE) -> int:
    """Delete stale rows and keep only the best ``MAX_ROWS``; returns how many were removed."""
    ensure_schema(db)
    scope = str(scope_key or SCOPE).strip()[:120] or SCOPE
    cutoff = (_now() - timedelta(days=STALE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    removed = 0
    try:
        cur = db.execute(
            "DELETE FROM phonos_agent_lessons WHERE scope_key = %s AND updated_at < %s", (scope, cutoff))
        removed += int(getattr(cur, "rowcount", 0) or 0)
        db.execute(
            "DELETE FROM phonos_agent_lessons WHERE scope_key = %s AND id NOT IN ("
            "SELECT id FROM phonos_agent_lessons WHERE scope_key = %s "
            "ORDER BY CASE confidence WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, hits DESC, "
            "updated_at DESC LIMIT %s)",
            (scope, scope, MAX_ROWS),
        )
        db.commit()
    except Exception:  # noqa: BLE001 - housekeeping never breaks a turn
        db.rollback()
    return removed


def all_rows(db, *, scope_key: str | None = SCOPE) -> list[dict]:
    """Every lesson, for the admin view (not the prompt)."""
    ensure_schema(db)
    if scope_key is None:
        rows = db.execute(
            "SELECT * FROM phonos_agent_lessons ORDER BY updated_at DESC LIMIT %s",
            (MAX_ROWS * 2,),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM phonos_agent_lessons WHERE scope_key = %s ORDER BY updated_at DESC LIMIT %s",
            (scope_key, MAX_ROWS),
        ).fetchall()
    return [as_dict(row) for row in (as_dicts(rows) or [])]


def undo(db, lesson_id: int, expected: str) -> bool:
    """Pop a verified replacement only if the displayed lesson is still current."""
    ensure_schema(db)
    row = as_dict(db.execute("SELECT history FROM phonos_agent_lessons WHERE id=%s AND scope_key=%s",
                             (lesson_id, SCOPE)).fetchone()) or {}
    history = load_json(row.get("history"), [])
    if not history:
        return False
    prev = history.pop()
    result = db.execute(
        "UPDATE phonos_agent_lessons SET lesson=%s, evidence=%s, confidence=%s, model=%s, source=%s, "
        "hits=%s, history=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s AND scope_key=%s AND lesson=%s AND history=%s",
        (prev["lesson"], prev["evidence"], prev["confidence"], prev["model"], prev["source"], prev["hits"],
         json.dumps(history), lesson_id, SCOPE, expected, row["history"]))
    db.commit()
    return result.rowcount == 1


def clear(db, lesson_id: int | None = None, *, scope_key: str = SCOPE) -> int:
    """Delete one lesson (admin) or the whole ledger (``lesson_id=None``)."""
    ensure_schema(db)
    if lesson_id is None:
        cur = db.execute("DELETE FROM phonos_agent_lessons WHERE scope_key = %s", (scope_key,))
    else:
        cur = db.execute("DELETE FROM phonos_agent_lessons WHERE scope_key = %s AND id = %s",
                         (scope_key, int(lesson_id)))
    db.commit()
    return int(getattr(cur, "rowcount", 0) or 0)
