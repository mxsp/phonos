"""Independent parallel working trees for Phonos Pandora subgoals.

The Orchestrator decomposes a goal into 2–4 subgoals.  Each subgoal runs as a
Tier-1 Team Lead in its own isolated staging tree:

    worktrees/<goal_id>/<subgoal_key>/

Parallel workers therefore cannot see or overwrite each other's files.  When a
worker finishes, its metadata (status, model tier, summary, file digests) is
recorded in ``phonos_agent_worktrees`` (schema migration 11).  A later
``merge_worktrees`` call copies vetted files into the main workspace:

* identical destination content (same sha256) is deduplicated;
* divergent destination content is kept on both sides, with the incoming file
  written under a deterministic conflict name
  ``<stem>.conflict-<subgoal><ext>``;
* every file is tracked in the assistant change log via ``workspace.store_bytes``.

Team Leads cannot call these tools (hard depth/privilege boundary), and Tier-2
leaf subagents exclude them as well.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets

from .db import as_dict, as_dicts, as_json, ensure_schema, load_json
from .tools import ToolContext, ToolError, ToolSpec

MIN_SUBGOALS = 2
MAX_SUBGOALS = 4
_GOAL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _owner(ctx: ToolContext):
    """The workspace owner: the chat's project scope, else the user's personal folder."""
    return (ctx.extras or {}).get("scope") or ctx.user_id


def _chat_id(ctx: ToolContext) -> int:
    return int(ctx.chat_id or 0)


def _require_writable(ctx: ToolContext) -> None:
    scope = (ctx.extras or {}).get("scope")
    if scope is not None and not getattr(scope, "writable", True):
        raise ToolError("This project is read-only; cannot create or merge subgoal worktrees.", kind="permission")


def _slug(value: str, limit: int = 24) -> str:
    text = _SLUG_RE.sub("-", str(value or "").strip().lower()).strip("-")
    return (text[:limit].strip("-") or "task")


def _goal_id(explicit: str | None) -> str:
    raw = str(explicit or "").strip().lower()
    if not raw:
        return f"goal_{secrets.token_hex(3)}"
    if not _GOAL_ID_RE.match(raw):
        raise ToolError("goal_id must be 1-48 lowercase letters, digits, '-' or '_'.", kind="invalid_args")
    return raw


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_dir(owner, staging_dir: str) -> tuple[str, str]:
    """Resolve a worktree staging directory inside the owner's workspace."""
    from . import workspace

    try:
        full, clean = workspace.resolve(owner, staging_dir)
    except workspace.WorkspaceError as exc:
        raise ToolError(str(exc), kind="invalid_args") from exc
    if not clean:
        raise ToolError("A worktree staging directory is required.", kind="invalid_args")
    return full, clean


def create_tree(owner, staging_dir: str) -> tuple[str, str]:
    """Create the isolated tree directory; returns ``(absolute_dir, clean_rel)``."""
    full, clean = _tree_dir(owner, staging_dir)
    os.makedirs(full, exist_ok=True)
    return full, clean


def snapshot_tree(owner, staging_dir: str) -> tuple[list[dict], str]:
    """List files in a tree with sizes and sha256 digests (sorted, traversal-safe)."""
    full, _clean = _tree_dir(owner, staging_dir)
    if not os.path.isdir(full):
        return [], ""
    base = os.path.realpath(full)
    files: list[dict] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            path = os.path.join(dirpath, name)
            real = os.path.realpath(path)
            if not (real == base or real.startswith(base + os.sep)):
                continue
            if not os.path.isfile(real):
                continue
            rel = os.path.relpath(real, base).replace(os.sep, "/")
            try:
                digest = _sha256_file(real)
                size = os.path.getsize(real)
            except OSError:
                continue
            files.append({"path": rel, "bytes": size, "sha256": digest})
    files.sort(key=lambda item: item["path"])
    if not files:
        return files, ""
    joined = "|".join(f"{f['path']}:{f['sha256']}" for f in files)
    return files, _sha256_bytes(joined.encode("utf-8"))


def _row_public(row: dict, files: list[dict] | None = None) -> dict:
    stored_files = load_json(row.get("files"), []) if files is None else files
    out = {
        "goal_id": row.get("goal_id"),
        "worktree_id": row.get("worktree_id"),
        "subgoal": str(row.get("worktree_id") or "").split("/")[-1],
        "title": row.get("title") or "",
        "role": row.get("role") or "",
        "status": row.get("status") or "created",
        "tier": row.get("tier") or "",
        "staging_dir": row.get("staging_dir") or "",
        "lead_id": row.get("lead_id") or "",
        "model": row.get("model") or "",
        "summary": row.get("summary") or "",
        "files": stored_files if isinstance(stored_files, list) else [],
        "file_count": len(stored_files) if isinstance(stored_files, list) else 0,
        "merged_at": row.get("merged_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }
    return out


def _rows_for_chat(db, chat_id: int, goal_id: str | None = None) -> list[dict]:
    ensure_schema(db)
    if goal_id:
        rows = db.execute(
            "SELECT * FROM phonos_agent_worktrees WHERE chat_id = %s AND goal_id = %s ORDER BY id ASC",
            (chat_id, goal_id),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM phonos_agent_worktrees WHERE chat_id = %s ORDER BY id ASC",
            (chat_id,),
        ).fetchall()
    return as_dicts(rows)


def _latest_goal_id(db, chat_id: int) -> str:
    row = db.execute(
        "SELECT goal_id FROM phonos_agent_worktrees WHERE chat_id = %s ORDER BY id DESC LIMIT 1",
        (chat_id,),
    ).fetchone()
    return str((as_dict(row) or {}).get("goal_id") or "")


def _goal_rows(db, chat_id: int, goal_id: str) -> list[dict]:
    goal = str(goal_id or "").strip() or _latest_goal_id(db, chat_id)
    if not goal:
        raise ToolError("No subgoal worktrees found in this chat.", kind="not_found")
    rows = _rows_for_chat(db, chat_id, goal)
    if not rows:
        raise ToolError(f"No subgoal worktrees found for goal '{goal}'.", kind="not_found")
    return rows


def _parse_subgoals(args: dict) -> list[dict]:
    from . import teams

    raw = args.get("subgoals")
    if not isinstance(raw, list) or not MIN_SUBGOALS <= len(raw) <= MAX_SUBGOALS:
        raise ToolError(
            f"spawn_subgoals requires {MIN_SUBGOALS} to {MAX_SUBGOALS} subgoal specs in 'subgoals'.",
            kind="invalid_args",
        )
    clean: list[dict] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ToolError("Each subgoal must be an object.", kind="invalid_args")
        task = str(item.get("task") or item.get("charter") or "").strip()
        if not task:
            raise ToolError("Each subgoal needs a 'task'.", kind="invalid_args")
        title = " ".join(str(item.get("title") or "").split())[:160] or f"Subgoal {idx + 1}"
        role = teams.normalise_lead_role(item.get("role"))
        tier = teams._parse_tier(item.get("tier"))
        clean.append({
            "title": title,
            "task": task,
            "role": role,
            "context": str(item.get("context") or ""),
            "exit_criteria": str(item.get("exit_criteria") or ""),
            "max_jobs": item.get("max_jobs"),
            "tier": tier,
        })
    return clean


def _worktree_key(idx: int, title: str, used: set[str]) -> str:
    stem = f"sg{idx + 1}_{_slug(title)}"
    key = stem
    counter = 2
    while key in used:
        key = f"{stem}_{counter}"
        counter += 1
    used.add(key)
    return key


def _update_row(db, chat_id: int, worktree_id: str, *, status: str, summary: str = "",
                files: list[dict] | None = None, files_sha: str = "", lead_id: str = "",
                model: str = "", tier: str = "") -> None:
    sets = ["status = %s", "summary = %s", "files = %s", "files_sha = %s", "updated_at = CURRENT_TIMESTAMP"]
    params: list = [
        status,
        str(summary or "")[:4000],
        as_json(files if files is not None else []),
        files_sha or "",
    ]
    for column, value in (("lead_id", lead_id), ("model", model), ("tier", tier)):
        if value:
            sets.append(f"{column} = %s")
            params.append(value)
    params.extend([chat_id, worktree_id])
    db.execute(
        f"UPDATE phonos_agent_worktrees SET {', '.join(sets)} WHERE chat_id = %s AND worktree_id = %s",
        tuple(params),
    )


def _conflict_name(rel: str, subgoal: str) -> str:
    directory, base = os.path.split(rel)
    stem, ext = os.path.splitext(base)
    name = f"{stem}.conflict-{subgoal}{ext}"
    return f"{directory}/{name}" if directory else name


def _destination_state(owner, rel: str) -> tuple[str, str | None]:
    """Return ``(absolute_path, sha256_or_None)`` for a workspace-relative path."""
    from . import workspace

    full, clean = workspace.resolve(owner, rel)
    if not clean or not os.path.exists(full):
        return full, None
    if not os.path.isfile(full):
        raise ToolError(f"Destination '{clean}' is a folder, not a file.", kind="invalid_args")
    return full, _sha256_file(full)


def _merge_goal(ctx: ToolContext, goal_id: str, selected: list[str] | None = None) -> dict:
    """Merge files from the selected (or all) subgoal trees into the main workspace."""
    from . import workspace

    _require_writable(ctx)
    owner = _owner(ctx)
    chat_id = _chat_id(ctx)
    rows = _goal_rows(ctx.db, chat_id, goal_id)
    goal_id = str(rows[0].get("goal_id") or goal_id)

    wanted = [str(x).strip() for x in (selected or []) if str(x).strip()]
    if wanted:
        matched: list[dict] = []
        missing: list[str] = []
        for token in wanted:
            hit = None
            for row in rows:
                wid = str(row.get("worktree_id") or "")
                key = wid.split("/")[-1]
                if token in (wid, key, str(row.get("lead_id") or "")):
                    hit = row
                    break
            if hit is None:
                missing.append(token)
            elif hit not in matched:
                matched.append(hit)
        if missing:
            raise ToolError(f"Unknown worktree(s) for goal '{goal_id}': {', '.join(missing)}.", kind="not_found")
        rows = matched

    actions: list[dict] = []
    merged = renamed = deduped = 0
    for row in rows:
        wid = str(row.get("worktree_id") or "")
        subgoal = wid.split("/")[-1] or "subgoal"
        staging_dir = str(row.get("staging_dir") or "")
        files, _digest = snapshot_tree(owner, staging_dir)
        tree_root, _clean = _tree_dir(owner, staging_dir)
        for item in files:
            rel = item["path"]
            source_path = os.path.join(tree_root, *rel.split("/"))
            try:
                with open(source_path, "rb") as handle:
                    data = handle.read()
            except OSError:
                continue
            digest = _sha256_bytes(data)
            try:
                full, clean = workspace.resolve(owner, rel)
            except workspace.WorkspaceError as exc:
                actions.append({"subgoal": subgoal, "source": f"{staging_dir}/{rel}",
                                "dest": None, "action": "error", "error": str(exc)})
                continue
            dest = clean
            existing_sha = _sha256_file(full) if os.path.isfile(full) else None
            if existing_sha is not None and existing_sha == digest:
                deduped += 1
                actions.append({"subgoal": subgoal, "source": f"{staging_dir}/{rel}",
                                "dest": dest, "action": "deduped", "bytes": len(data), "sha256": digest})
                continue
            if existing_sha is not None:
                candidate = _conflict_name(dest, subgoal)
                cand_full, cand_clean = workspace.resolve(owner, candidate)
                cand_sha = _sha256_file(cand_full) if os.path.isfile(cand_full) else None
                if cand_sha is not None and cand_sha == digest:
                    deduped += 1
                    actions.append({"subgoal": subgoal, "source": f"{staging_dir}/{rel}",
                                    "dest": cand_clean, "action": "deduped", "bytes": len(data), "sha256": digest})
                    continue
                if cand_sha is not None:
                    directory, base = os.path.split(candidate)
                    stem, ext = os.path.splitext(base)
                    suffix = digest[:8]
                    candidate = f"{directory}/{stem}-{suffix}{ext}" if directory else f"{stem}-{suffix}{ext}"
                    counter = 2
                    while True:
                        alt_full, alt_clean = workspace.resolve(owner, candidate)
                        alt_sha = _sha256_file(alt_full) if os.path.isfile(alt_full) else None
                        if alt_sha is None:
                            break
                        if alt_sha == digest:
                            deduped += 1
                            actions.append({"subgoal": subgoal, "source": f"{staging_dir}/{rel}",
                                            "dest": alt_clean, "action": "deduped",
                                            "bytes": len(data), "sha256": digest})
                            candidate = ""
                            break
                        directory, base = os.path.split(candidate)
                        stem, ext = os.path.splitext(base)
                        candidate = (f"{directory}/{stem}-{counter}{ext}" if directory
                                     else f"{stem}-{counter}{ext}")
                        counter += 1
                    if not candidate:
                        continue
                dest = candidate
                try:
                    out = workspace.store_bytes(ctx.db, owner, dest, data,
                                                chat_id=ctx.chat_id, tool="merge_worktrees")
                except workspace.WorkspaceError as exc:
                    raise ToolError(str(exc), kind="permission") from exc
                renamed += 1
                actions.append({"subgoal": subgoal, "source": f"{staging_dir}/{rel}",
                                "dest": out.get("path") or dest, "action": "renamed",
                                "conflict_with": clean, "bytes": len(data), "sha256": digest})
                continue
            try:
                out = workspace.store_bytes(ctx.db, owner, dest, data,
                                            chat_id=ctx.chat_id, tool="merge_worktrees")
            except workspace.WorkspaceError as exc:
                raise ToolError(str(exc), kind="permission") from exc
            merged += 1
            actions.append({"subgoal": subgoal, "source": f"{staging_dir}/{rel}",
                            "dest": out.get("path") or dest, "action": "merged",
                            "bytes": len(data), "sha256": digest})
        ctx.db.execute(
            "UPDATE phonos_agent_worktrees SET merged_at = CURRENT_TIMESTAMP, "
            "updated_at = CURRENT_TIMESTAMP WHERE chat_id = %s AND worktree_id = %s",
            (chat_id, wid),
        )

    return {
        "ok": True,
        "goal_id": goal_id,
        "merged": merged,
        "renamed": renamed,
        "deduped": deduped,
        "conflicts": renamed,
        "actions": actions,
        "summary": (
            f"Merged {len(rows)} subgoal worktree(s) for '{goal_id}': "
            f"{merged} file(s) written, {renamed} conflict rename(s), {deduped} duplicate(s) skipped."
        ),
    }


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------
def tool_spawn_subgoals(ctx: ToolContext, args: dict) -> dict:
    from flask import current_app

    from . import teams

    _require_writable(ctx)
    goal = " ".join(str(args.get("goal") or args.get("objective") or "").split())
    if not goal:
        raise ToolError("Parameter 'goal' is required for spawn_subgoals.", kind="invalid_args")
    goal = goal[:2000]
    items = _parse_subgoals(args)
    ensure_schema(ctx.db)
    chat_id = _chat_id(ctx)
    owner = _owner(ctx)
    goal_id = _goal_id(args.get("goal_id"))
    existing = ctx.db.execute(
        "SELECT 1 AS hit FROM phonos_agent_worktrees WHERE chat_id = %s AND goal_id = %s LIMIT 1",
        (chat_id, goal_id),
    ).fetchone()
    if existing is not None:
        raise ToolError(f"Goal '{goal_id}' already exists in this chat; use a new goal_id.", kind="invalid_args")

    extras = ctx.extras or {}
    scope = extras.get("scope")
    scope_key = f"project:{getattr(scope, 'project_id', '')}" if scope is not None and getattr(scope, "project_id", None) is not None else f"user:{int(ctx.user_id)}"
    specs: list[dict] = []
    rows_meta: list[dict] = []
    used_keys: set[str] = set()
    for idx, item in enumerate(items):
        key = _worktree_key(idx, item["title"], used_keys)
        worktree_id = f"{goal_id}/{key}"
        staging_dir = f"worktrees/{goal_id}/{key}"
        try:
            create_tree(owner, staging_dir)
        except ToolError as exc:
            raise ToolError(f"Could not create worktree {worktree_id}: {exc}", kind=exc.kind) from exc
        worktree = {
            "goal_id": goal_id,
            "root": f"worktrees/{goal_id}",
            "worktree_id": worktree_id,
            "key": key,
            "subgoal": key,
            "staging_dir": staging_dir,
        }
        context = item["context"]
        header = f"Goal: {goal}\nSubgoal ({worktree_id}): {item['title']}"
        context = f"{header}\n\n{context}".strip()
        tier = item["tier"]
        specs.append({
            "role": item["role"],
            "task": item["task"],
            "context": context,
            "exit_criteria": item["exit_criteria"],
            "max_jobs": item["max_jobs"],
            "tier": tier,
            "staging_dir": staging_dir,
            "worktree": worktree,
        })
        rows_meta.append({
            "worktree_id": worktree_id,
            "key": key,
            "title": item["title"],
            "role": item["role"],
            "task": item["task"],
            "staging_dir": staging_dir,
            "tier": tier,
        })
        ctx.db.execute(
            "INSERT INTO phonos_agent_worktrees "
            "(goal_id, worktree_id, chat_id, scope_key, user_id, title, role, task, staging_dir, "
            "tier, status, files, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)",
            (
                goal_id, worktree_id, chat_id, scope_key, int(ctx.user_id),
                item["title"][:200], item["role"], item["task"][:4000], staging_dir,
                item["tier"] or "", "running", as_json([]),
            ),
        )
    ctx.db.commit()

    results: list[dict] = []
    try:
        for ev in teams.run_many_leads(
            app=current_app._get_current_object(),
            user=ctx.user or {"id": ctx.user_id, "is_admin": ctx.is_admin},
            specs=specs,
            lead_routes=extras.get("lead_routes"),
            sub_routes=extras.get("sub_routes"),
            sub_profile=extras.get("sub_profile"),
            sub_model=extras.get("sub_model") or "",
            fallback=extras.get("sub_fallback"),
            web_enabled=bool(extras.get("web_enabled", True)),
            reasoning_effort=None,
            should_stop=extras.get("should_stop") or (lambda: False),
            page_context=ctx.context,
            scope=scope,
            chat_id=ctx.chat_id,
            tier_plan=extras.get("tier_plan"),
            exec_extras=extras,
        ):
            if ev.get("type") == "_results":
                results = ev["results"]
    except Exception:
        for meta in rows_meta:
            _update_row(ctx.db, chat_id, meta["worktree_id"], status="failed", summary="Subgoal run crashed.")
        ctx.db.commit()
        raise

    for idx, meta in enumerate(rows_meta):
        res = results[idx] if idx < len(results) and isinstance(results[idx], dict) else {}
        files, digest = snapshot_tree(owner, meta["staging_dir"])
        ok = bool(res.get("ok"))
        status = "done" if ok else "failed"
        summary = str(res.get("answer") or res.get("error") or "")
        if res.get("partial") and not ok:
            summary = f"[salvaged] {summary}"
        _update_row(
            ctx.db, chat_id, meta["worktree_id"],
            status=status,
            summary=summary[:4000],
            files=files,
            files_sha=digest,
            lead_id=str(res.get("lead_id") or ""),
            model=str(res.get("model") or ""),
            tier=str(res.get("model_tier") or meta["tier"] or ""),
        )
        # Keep the recorded tier consistent with what actually ran (e.g. budget fallback to helios).
        if res.get("model_tier") and res.get("model_tier") != meta["tier"]:
            ctx.db.execute(
                "UPDATE phonos_agent_worktrees SET tier = %s WHERE chat_id = %s AND worktree_id = %s",
                (res["model_tier"], chat_id, meta["worktree_id"]),
            )
    ctx.db.commit()

    out = teams.team_result(results, ctx=ctx, save=bool(args.get("save_as_artifacts")))
    rows = _rows_for_chat(ctx.db, chat_id, goal_id)
    out["goal_id"] = goal_id
    out["subgoals"] = [_row_public(r) for r in rows]
    out["worktrees"] = [r["worktree_id"] for r in rows]
    out["hint"] = (
        teams.TEAM_RESULT_HINT
        + " Each subgoal ran in an isolated tree under `worktrees/<goal_id>/<subgoal>/`. "
        "Inspect trees with `worktree_status` and merge vetted files into the main workspace with `merge_worktrees`."
    )
    if args.get("merge") or args.get("auto_merge"):
        out["merge"] = _merge_goal(ctx, goal_id)
    return out


def tool_worktree_status(ctx: ToolContext, args: dict) -> dict:
    ensure_schema(ctx.db)
    chat_id = _chat_id(ctx)
    goal_arg = str(args.get("goal_id") or "").strip()
    rows = _rows_for_chat(ctx.db, chat_id, goal_arg or None)
    if goal_arg and not rows:
        raise ToolError(f"No subgoal worktrees found for goal '{goal_arg}'.", kind="not_found")
    owner = _owner(ctx)
    goals: dict[str, dict] = {}
    for row in rows:
        goal_id = str(row.get("goal_id") or "")
        bucket = goals.setdefault(goal_id, {"goal_id": goal_id, "subgoals": [], "files": 0, "merged": 0})
        files, _digest = snapshot_tree(owner, str(row.get("staging_dir") or ""))
        item = _row_public(row, files=files)
        if row.get("merged_at"):
            bucket["merged"] += 1
        bucket["files"] += len(files)
        bucket["subgoals"].append(item)
    goal_list = list(goals.values())
    total_subgoals = sum(len(g["subgoals"]) for g in goal_list)
    return {
        "ok": True,
        "goals": goal_list,
        "count": total_subgoals,
        "summary": (
            f"{len(goal_list)} subgoal goal(s), {total_subgoals} worktree(s), "
            f"{sum(g['files'] for g in goal_list)} file(s)."
        ),
    }


def tool_merge_worktrees(ctx: ToolContext, args: dict) -> dict:
    ensure_schema(ctx.db)
    chat_id = _chat_id(ctx)
    goal_arg = str(args.get("goal_id") or "").strip()
    rows = _goal_rows(ctx.db, chat_id, goal_arg)
    goal_id = str(rows[0].get("goal_id") or goal_arg)
    selected: list[str] = []
    raw_ids = args.get("worktree_ids")
    if isinstance(raw_ids, str):
        selected.extend(part.strip() for part in raw_ids.split(",") if part.strip())
    elif isinstance(raw_ids, list):
        selected.extend(str(x).strip() for x in raw_ids if str(x).strip())
    if args.get("worktree_id"):
        selected.append(str(args.get("worktree_id")).strip())
    return _merge_goal(ctx, goal_id, selected or None)


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------
SUBGOAL_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="spawn_subgoals",
        description=(
            "Decompose a goal into 2-4 independent subgoals and run each in its own isolated parallel working tree "
            "(`worktrees/<goal_id>/<subgoal>/`), without workers overwriting each other's files. Each subgoal runs "
            "as a Tier-1 Team Lead (Helios by default; set tier='prometheus' only for hard reasoning, which spends "
            "the per-turn frontier budget). Results are recorded in phonos_agent_worktrees; inspect with "
            "`worktree_status` and merge vetted files with `merge_worktrees` (or set merge=true here)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "Overall parent goal being decomposed into subgoals."},
                "goal_id": {"type": "string", "description": "Optional goal id (lowercase letters/digits/-/_). Auto-generated if omitted."},
                "subgoals": {
                    "type": "array",
                    "minItems": MIN_SUBGOALS,
                    "maxItems": MAX_SUBGOALS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "description": "Short subgoal title (used in the worktree key)."},
                            "role": {"type": "string", "description": "Team Lead role: discovery_lead, literature_lead, modeling_lead, analysis_lead, genomics_lead, or red_team_lead."},
                            "task": {"type": "string", "description": "Self-contained task charter for this subgoal."},
                            "context": {"type": "string", "description": "Relevant background, IDs, constraints."},
                            "exit_criteria": {"type": "string", "description": "Quantitative pass/fail criteria."},
                            "max_jobs": {"type": "integer", "description": "Optional bio-model job cap for this subgoal."},
                            "tier": {"type": "string", "enum": ["helios", "prometheus"], "description": "Model tier (default helios; prometheus spends the capped frontier budget)."},
                        },
                        "required": ["task"],
                    },
                },
                "merge": {"type": "boolean", "description": "Merge the resulting trees into the main workspace after all subgoals finish (default false)."},
                "save_as_artifacts": {"type": "boolean", "description": "Save subgoal deliverables as Markdown artifacts."},
            },
            "required": ["goal", "subgoals"],
        },
        handler=tool_spawn_subgoals,
        category="Cowork",
        mutates=True,
    ),
    ToolSpec(
        name="worktree_status",
        description="List subgoal worktree goals/trees for this chat: status, model tier, staging dir, files and merge state.",
        parameters={
            "type": "object",
            "properties": {
                "goal_id": {"type": "string", "description": "Optional goal id to filter (default: all goals in this chat)."},
            },
        },
        handler=tool_worktree_status,
        category="Cowork",
    ),
    ToolSpec(
        name="merge_worktrees",
        description=(
            "Merge files from subgoal worktrees into the main workspace. Identical files (same sha256) are "
            "deduplicated; conflicting files are preserved under a deterministic conflict name "
            "`<stem>.conflict-<subgoal><ext>`."
        ),
        parameters={
            "type": "object",
            "properties": {
                "goal_id": {"type": "string", "description": "Goal id (defaults to the latest goal in this chat)."},
                "worktree_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional subset of worktree ids, subgoal keys, or lead ids to merge (default: all).",
                },
                "worktree_id": {"type": "string", "description": "Convenience alias for a single worktree id/key."},
            },
        },
        handler=tool_merge_worktrees,
        category="Cowork",
        mutates=True,
    ),
]
