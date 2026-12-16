"""Project scope for Pandora: every chat lives inside one Phonos project.

* Access is the project's own: anyone who can open the project can chat in it;
  only Project Managers and Contributors (and admins) may write files.
* The workspace of a project chat is ``<project folder>/copilot/``.  Files the
  assistant writes there are registered in the ``files`` table, so they show up
  in the project's file manager, count towards the writer's storage and can be
  used as job inputs.  Every write is still logged and undoable.
* Chat transcripts are saved as ``<project folder>/chat/<title>-<id>.mxt``
  (JSON, see :mod:`transcripts`) and registered the same way.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from .db import as_dict

COPILOT_DIR = "copilot"
CHAT_DIR = "chat"


class ScopeError(Exception):
    """The user cannot use this project (missing, no access, no storage path)."""


@dataclass
class ProjectScope:
    project_id: int
    user_id: int
    path: str                 # <project folder>/copilot
    project_path: str         # <project folder>
    name: str = ""
    role: str | None = None
    writable: bool = False
    is_admin: bool = False
    meta: dict = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"{self.name or 'project'} / {COPILOT_DIR}"


def _roles():
    try:
        from ..helpers.projects import PROJECT_ROLE_CONTRIBUTOR, PROJECT_ROLE_MANAGER

        writers = {PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR}
    except Exception:  # noqa: BLE001
        writers = {"Project Manager", "Project Contributor"}
    try:
        from production.config import Config

        writers.add(getattr(Config, "PROJECT_ROLE_OWNER", "Project Owner"))
    except Exception:  # noqa: BLE001
        pass
    return writers


def _is_personal_team_slug(slug: str | None) -> bool:
    text = str(slug or "").strip().lower()
    if not text:
        return False
    return text.startswith("personal-") or (text.startswith("user-") and text.endswith("-personal"))


def direct_project_role(db, user: dict, project_id: int, *, row: dict | None = None) -> str | None:
    """Return the user's true project role without granting implicit admin access to other users' projects.

    Access comes from:
    1. A direct ``project_assignments`` entry;
    2. Membership in the project's shared (non-personal) team/organization;
    3. Being the project's ``creator_id``.
    """
    uid = user.get("id")
    if uid is None:
        return None
    if row is None:
        row = as_dict(db.execute(
            "SELECT id, team_id, organization_id, creator_id FROM projects WHERE id = %s",
            (project_id,),
        ).fetchone())
        if not row:
            return None
    try:
        from ..helpers.projects import (
            PROJECT_ROLE_CONTRIBUTOR,
            PROJECT_ROLE_MANAGER,
            PROJECT_ROLE_VIEWER,
            normalize_project_role,
        )
    except Exception:  # noqa: BLE001
        PROJECT_ROLE_MANAGER = "Project Manager"
        PROJECT_ROLE_CONTRIBUTOR = "Project Contributor"
        PROJECT_ROLE_VIEWER = "Project Viewer"
        normalize_project_role = lambda value: value  # noqa: E731

    role: str | None = None
    assignment = as_dict(db.execute(
        "SELECT role FROM project_assignments WHERE user_id = %s AND project_id = %s",
        (uid, project_id),
    ).fetchone())
    if assignment:
        role = normalize_project_role(assignment.get("role")) or assignment.get("role")

    if role is None:
        team_id = row.get("team_id") or row.get("organization_id")
        if team_id:
            tm = as_dict(db.execute(
                "SELECT tm.role, t.slug FROM team_members tm "
                "LEFT JOIN teams t ON t.id = tm.team_id "
                "WHERE tm.team_id = %s AND tm.user_id = %s",
                (team_id, uid),
            ).fetchone())
            if tm and not _is_personal_team_slug(tm.get("slug")):
                trole = str(tm.get("role") or "").strip().lower()
                if trole in ("owner", "admin"):
                    role = PROJECT_ROLE_MANAGER
                elif trole == "member":
                    role = PROJECT_ROLE_CONTRIBUTOR
                else:
                    role = PROJECT_ROLE_VIEWER

    if role is None and row.get("creator_id") == uid:
        role = PROJECT_ROLE_MANAGER

    if role and not user.get("is_admin"):
        try:
            from ..helpers.lab_accounts import ROLE_VIEWER, get_user_auth_state

            auth_state = get_user_auth_state(db, uid)
            if not auth_state.get("exists") or not auth_state.get("active"):
                return None
            if auth_state.get("system_role") == ROLE_VIEWER:
                return PROJECT_ROLE_VIEWER
        except Exception:  # noqa: BLE001
            pass
    return role


def resolve(db, user: dict, project_id, *, allow_admin_override: bool = False) -> ProjectScope:
    """Build the scope for ``user`` in ``project_id`` or raise :class:`ScopeError`."""
    try:
        project_id = int(project_id)
    except (TypeError, ValueError) as exc:
        raise ScopeError("A project is required.") from exc
    row = as_dict(db.execute(
        "SELECT id, name, team_id, organization_id, creator_id, is_archived FROM projects WHERE id = %s",
        (project_id,),
    ).fetchone())
    if not row:
        raise ScopeError("Project not found.")
    is_admin = bool(user.get("is_admin"))
    role = direct_project_role(db, user, project_id, row=row)
    if role is None:
        if is_admin and allow_admin_override:
            role = "Project Manager"
        else:
            raise ScopeError("You do not have access to this project.")
    from ..helpers.paths import get_safe_project_path

    project_path = get_safe_project_path(project_id, row.get("team_id"))
    if not project_path:
        raise ScopeError("The project's storage folder could not be determined.")
    writable = is_admin or role in _roles()
    if row.get("is_archived"):
        writable = False
    return ProjectScope(
        project_id=project_id, user_id=int(user["id"]),
        path=os.path.join(project_path, COPILOT_DIR), project_path=project_path,
        name=str(row.get("name") or ""), role=role, writable=writable, is_admin=is_admin,
    )


def register_file(db, scope: ProjectScope, full_path: str, *, notes: str = "Created by Phonos Pandora") -> int | None:
    """Insert or update the ``files`` row for ``full_path`` and keep storage_used in step."""
    try:
        size = os.path.getsize(full_path)
    except OSError:
        return None
    name = os.path.basename(full_path)
    row = as_dict(db.execute("SELECT id, size, creator_id FROM files WHERE path = %s", (full_path,)).fetchone())
    if row:
        delta = size - int(row.get("size") or 0)
        db.execute("UPDATE files SET size = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s", (size, row["id"]))
        if delta:
            db.execute("UPDATE users SET storage_used = COALESCE(storage_used, 0) + %s WHERE id = %s",
                       (delta, row.get("creator_id") or scope.user_id))
        db.commit()
        return row["id"]
    cursor = db.execute(
        "INSERT INTO files (project_id, creator_id, name, path, size, notes) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (scope.project_id, scope.user_id, name, full_path, size, notes),
    )
    inserted = cursor.fetchone()
    db.execute("UPDATE users SET storage_used = COALESCE(storage_used, 0) + %s WHERE id = %s", (size, scope.user_id))
    db.commit()
    if inserted is None:
        return getattr(cursor, "lastrowid", None)
    return dict(inserted).get("id")


def unregister_file(db, scope: ProjectScope, full_path: str) -> None:
    row = as_dict(db.execute("SELECT id, size, creator_id FROM files WHERE path = %s", (full_path,)).fetchone())
    if not row:
        return
    db.execute("DELETE FROM files WHERE id = %s", (row["id"],))
    db.execute("UPDATE users SET storage_used = MAX(COALESCE(storage_used, 0) - %s, 0) WHERE id = %s"
               if _sqlite(db) else
               "UPDATE users SET storage_used = GREATEST(COALESCE(storage_used, 0) - %s, 0) WHERE id = %s",
               (int(row.get("size") or 0), row.get("creator_id") or scope.user_id))
    db.commit()


def storage_available(db, user_id: int) -> int | None:
    try:
        from ..helpers.storage import get_user_storage_state

        return int(get_user_storage_state(db, user_id).get("available"))
    except Exception:  # noqa: BLE001
        return None


def _sqlite(db) -> bool:
    from .db import _is_sqlite

    return _is_sqlite()


def summary(db, scope: ProjectScope) -> dict:
    """Small facts for the system prompt."""
    out = {"files": None, "jobs": None, "running": None}
    try:
        out["files"] = int(dict(db.execute("SELECT COUNT(*) AS n FROM files WHERE project_id = %s",
                                           (scope.project_id,)).fetchone())["n"])
        out["jobs"] = int(dict(db.execute("SELECT COUNT(*) AS n FROM jobs WHERE project_id = %s",
                                          (scope.project_id,)).fetchone())["n"])
        out["running"] = int(dict(db.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE project_id = %s AND status IN ('queued','pending','running','submitted')",
            (scope.project_id,)).fetchone())["n"])
    except Exception:  # noqa: BLE001
        db.rollback()
    return out
