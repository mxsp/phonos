"""API routes for project messages."""
from __future__ import annotations

import base64
import gzip
import json
import math
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import psycopg2
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

import bcrypt
import redis
from flask import (
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from flask_socketio import join_room
from werkzeug.utils import secure_filename

from config import Config

# Import encryption for secure job payloads
try:
    from encryption_util import encrypt
except ImportError:
    encrypt = None

TEAM_MUTABLE_ROLES = Config.TEAM_MUTABLE_ROLES
TEAM_ROLE_ADMIN = Config.TEAM_ROLE_ADMIN
TEAM_ROLE_BILLING = Config.TEAM_ROLE_BILLING
TEAM_ROLE_MEMBER = Config.TEAM_ROLE_MEMBER
TEAM_ROLE_OWNER = Config.TEAM_ROLE_OWNER
PROJECT_MUTABLE_ROLES = Config.PROJECT_MUTABLE_ROLES
PROJECT_ROLE_CONTRIBUTOR = Config.PROJECT_ROLE_CONTRIBUTOR
PROJECT_ROLE_MANAGER = Config.PROJECT_ROLE_MANAGER
PROJECT_ROLE_VIEWER = Config.PROJECT_ROLE_VIEWER
from plan_service import DEFAULT_PLAN, get_plan_definition, is_valid_plan, normalize_plan
from model_overrides import apply_overrides_to_models, fetch_model_overrides, get_model_state

from ..app import NODE_ID_PATTERN, SUPPORTED_MODEL_IDS, app, get_redis_connection, logger, socketio
from ..helpers import (
    admin_required,
    allowed_file,
    apply_plan_to_user,
    build_plan_catalog,
    create_user_notification,
    delete_job_file_and_update_storage,
    determine_job_target_queue,
    ensure_notifications_table,
    ensure_personal_team,
    ensure_user_layout_columns,
    externalize_project_role,
    format_storage_bytes,
    generate_unique_team_slug,
    get_db,
    get_team_membership,
    get_team_node_rows,
    get_project_assignment,
    get_project_storage_roots,
    get_safe_project_path,
    get_user_storage_state,
    is_valid_public_key,
    login_required,
    normalize_project_role,
    normalize_worker_types,
    team_has_team_plan,
    team_is_enterprise,
    team_role_required,
    parse_sqlite_timestamp,
    parse_worker_types,
    project_role_required,
    record_job_notification,
    send_email,
    serialize_datetime,
    serialize_team,
    serialize_team_member,
    serialize_team_node,
    user_has_team_plan,
    tags as tags_helper,
)

# Import security decorators
from ..helpers.security import csrf_protect, rate_limit, sanitize_json_inputs, sanitize_html, sanitize_input, validate_sql_identifier
from ..helpers.file_scanner import scan_upload

IMAGE_ALLOWED_EXTENSIONS = Config.IMAGE_ALLOWED_EXTENSIONS
PROJECT_ALLOWED_EXTENSIONS = Config.PROJECT_ALLOWED_EXTENSIONS

_COPILOT_MENTION_RE = re.compile(r"(?:^|[\s(\[.,;:!?])@(?:pandora|copilot)\b", re.IGNORECASE)  # @copilot = old name
_CHAT_IMAGE_EXTS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg'}
_CHAT_VISION_MIME = {
    'png': 'image/png',
    'jpg': 'image/jpeg',
    'jpeg': 'image/jpeg',
    'gif': 'image/gif',
    'webp': 'image/webp',
}
_CHAT_TEXT_EXTS = {'txt', 'md', 'csv', 'tsv', 'json', 'fasta', 'fa', 'fna', 'faa', 'pdb', 'cif', 'smi', 'sdf', 'py', 'yml', 'yaml'}
_CHAT_STRUCTURE_EXTS = {'pdb', 'cif', 'mmcif', 'sdf', 'mol', 'mol2', 'xyz'}


def _project_attachments_dir(project_id: int) -> str:
    upload_folder = os.path.realpath(os.path.join(os.path.dirname(__file__), '..', '..', 'uploads'))
    folder = os.path.realpath(os.path.join(upload_folder, 'attachments', str(int(project_id))))
    os.makedirs(folder, exist_ok=True)
    return folder


def _resolve_attachment_in_project(project_id: int, token_or_path: str | None) -> Optional[str]:
    """Validate that an uploaded filename/path lives strictly inside the project's attachment dir."""
    if not token_or_path:
        return None
    folder = _project_attachments_dir(project_id)
    base = os.path.basename(str(token_or_path).strip())
    if not base or base in ('.', '..'):
        return None
    candidate = os.path.realpath(os.path.join(folder, base))
    if not (candidate == folder or candidate.startswith(folder + os.sep)):
        return None
    return candidate if os.path.isfile(candidate) else None


def _read_text_snippet(path: str | None, limit: int = 3500) -> str:
    if not path or not os.path.isfile(path):
        return ''
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            text = fh.read(limit + 1)
        if len(text) > limit:
            text = text[:limit] + '\n… (truncated)'
        return text.strip()
    except Exception:
        return ''


def _collect_project_chat_context(db, project_id: int, prompt_message: dict) -> tuple[str, list[dict]]:
    """Build concise scientific project context + vision image parts for @copilot in project chat."""
    from ..agent import graph as agent_graph
    from ..agent.db import as_dict, as_dicts

    project = as_dict(db.execute(
        'SELECT id, name, description, notes FROM projects WHERE id = %s',
        (project_id,),
    ).fetchone()) or {}

    files = as_dicts(db.execute(
        'SELECT id, name, path, size, notes FROM files WHERE project_id = %s ORDER BY created_at DESC LIMIT 20',
        (project_id,),
    ).fetchall())
    jobs = as_dicts(db.execute(
        'SELECT job_id, name, model, status, message, created_at FROM jobs WHERE project_id = %s ORDER BY created_at DESC LIMIT 15',
        (project_id,),
    ).fetchall())
    members = as_dicts(db.execute(
        """
        SELECT u.username, pa.role
        FROM project_assignments pa
        JOIN users u ON pa.user_id = u.id
        WHERE pa.project_id = %s
        ORDER BY u.username ASC
        LIMIT 25
        """,
        (project_id,),
    ).fetchall())

    # Knowledge graph stats + top entities
    graph_lines: list[str] = []
    try:
        scope = agent_graph.scope_key(project_id=project_id, user_id=0)
        gstats = agent_graph.stats(db, scope)
        if gstats.get('nodes'):
            snap = agent_graph.snapshot(db, scope, limit=25)
            top_nodes = [f"{n.get('label')}:{n.get('name')}" for n in (snap.get('nodes') or [])[:15]]
            graph_lines.append(
                f"Knowledge graph: {gstats.get('nodes', 0)} nodes, {gstats.get('edges', 0)} edges "
                f"(key entities: {', '.join(top_nodes)})"
            )
    except Exception:
        pass

    # Recent project chat history for coworking continuity
    recent = as_dicts(db.execute(
        """
        SELECT pm.id, pm.content, pm.message_type, u.username
        FROM project_messages pm
        JOIN users u ON pm.sender_id = u.id
        WHERE pm.project_id = %s
        ORDER BY pm.created_at DESC, pm.id DESC
        LIMIT 14
        """,
        (project_id,),
    ).fetchall())
    recent.reverse()

    lines = [
        f"Project: {project.get('name') or f'Project #{project_id}'} (id={project_id})",
    ]
    if project.get('description'):
        lines.append(f"Description: {str(project['description'])[:400]}")
    if members:
        lines.append("Members: " + ", ".join(f"{m['username']} ({m['role']})" for m in members))
    if files:
        file_bits = [f"#{f['id']} {f['name']}" + (f" ({f['notes'][:60]})" if f.get('notes') else '') for f in files[:15]]
        lines.append("Project files: " + "; ".join(file_bits))
    else:
        lines.append("Project files: none uploaded yet")
    if jobs:
        job_bits = [f"{j.get('name') or j['job_id']} [{j.get('model') or 'model'}: {j.get('status')}]" for j in jobs[:12]]
        lines.append("Recent jobs: " + "; ".join(job_bits))
    else:
        lines.append("Recent jobs: none yet")
    lines.extend(graph_lines)

    # Referenced project file snippet (if attached via file_id)
    ref_file_id = prompt_message.get('file_id')
    if ref_file_id:
        frow = as_dict(db.execute(
            'SELECT id, name, path, notes FROM files WHERE id = %s AND project_id = %s',
            (ref_file_id, project_id),
        ).fetchone())
        if frow:
            ext = (frow['name'].rsplit('.', 1)[-1].lower() if '.' in (frow.get('name') or '') else '')
            lines.append(f"\nReferenced project file: {frow['name']} (file_id={frow['id']})")
            if ext in _CHAT_TEXT_EXTS and frow.get('path'):
                snippet = _read_text_snippet(frow['path'], limit=2600)
                if snippet:
                    lines.append(f"--- Content excerpt of {frow['name']} ---\n{snippet}\n---")

    # Attached images & files from the triggering message
    vision_images: list[dict] = []
    att_rows = as_dicts(db.execute(
        'SELECT id, file_name, file_path, file_type, file_size FROM message_attachments WHERE message_id = %s ORDER BY id ASC',
        (prompt_message['id'],),
    ).fetchall())
    if att_rows:
        att_names = [f"{a['file_name']} ({a.get('file_type') or 'file'})" for a in att_rows]
        lines.append("Attached to this message: " + ", ".join(att_names))
        for a in att_rows[:4]:
            ftype = (a.get('file_type') or '').lower()
            apath = a.get('file_path') or ''
            if ftype in _CHAT_VISION_MIME and apath and os.path.isfile(apath):
                try:
                    raw = open(apath, 'rb').read(6 * 1024 * 1024)
                    if len(raw) <= 5 * 1024 * 1024:
                        vision_images.append({
                            'mime': _CHAT_VISION_MIME[ftype],
                            'data_b64': base64.b64encode(raw).decode('ascii'),
                            'name': a['file_name'],
                        })
                except Exception:
                    pass
            elif ftype in _CHAT_TEXT_EXTS and apath and os.path.isfile(apath):
                snippet = _read_text_snippet(apath, limit=2200)
                if snippet:
                    lines.append(f"--- Excerpt of attached file {a['file_name']} ---\n{snippet}\n---")

    if recent:
        lines.append("\nRecent team chat:")
        for r in recent:
            who = 'Phonos Pandora' if r.get('message_type') == 'copilot' else (r.get('username') or 'Member')
            lines.append(f"- {who}: {str(r.get('content') or '')[:450]}")

    return "\n".join(lines), vision_images


def _build_local_copilot_fallback(db, project_id: int, prompt_message: dict, reason: str = "") -> str:
    """Helpful project-grounded answer when no LLM provider/key is configured yet."""
    from ..agent.db import as_dict, as_dicts

    project = as_dict(db.execute('SELECT name, description FROM projects WHERE id = %s', (project_id,)).fetchone()) or {}
    file_count = int((as_dict(db.execute('SELECT COUNT(*) AS n FROM files WHERE project_id = %s', (project_id,)).fetchone()) or {}).get('n') or 0)
    job_count = int((as_dict(db.execute('SELECT COUNT(*) AS n FROM jobs WHERE project_id = %s', (project_id,)).fetchone()) or {}).get('n') or 0)
    att_names = [a.get('file_name') for a in (prompt_message.get('attachments') or []) if a.get('file_name')]
    ref_file = prompt_message.get('referenced_file')

    bits = [
        f"I received your `@pandora` request in **{project.get('name') or f'Project #{project_id}'}** "
        f"({file_count} file{'s' if file_count != 1 else ''}, {job_count} job{'s' if job_count != 1 else ''}).",
    ]
    if att_names:
        bits.append("Attached reference files seen: " + ", ".join(f"`{n}`" for n in att_names) + ".")
    if ref_file and ref_file.get('name'):
        bits.append(f"Referenced project file: `{ref_file['name']}`.")
    if reason:
        bits.append(f"\n> **Pandora LLM is not ready yet:** {reason}")
    bits.append(
        "\nConfigure an LLM provider and API key (or local Ollama/vLLM endpoint) under **Pandora → Settings** "
        "to enable live AI & vision responses right inside Project Chat."
    )
    return "\n".join(bits)


def _generate_project_copilot_reply(project_id: int, user_id: int, prompt_message: dict) -> dict:
    """Invoke Phonos Pandora with project + reference image context and save its reply into project_messages."""
    from ..helpers.messages import create_project_message
    from ..agent import llm as agent_llm
    from ..agent import settings as agent_settings

    db = get_db()
    socketio.emit(
        'project_copilot_status',
        {'project_id': project_id, 'status': 'thinking', 'parent_message_id': prompt_message['id']},
        room=f'project_{project_id}',
    )

    reply_text = ""
    try:
        info = agent_settings.provider(db)
        has_provider = bool(info.get('base_url')) and bool(info.get('keyless') or info.get('api_key'))
        if not has_provider:
            reply_text = _build_local_copilot_fallback(
                db, project_id, prompt_message,
                reason="No active Pandora provider key or local model endpoint is configured.",
            )
        else:
            context_text, vision_images = _collect_project_chat_context(db, project_id, prompt_message)
            raw_prompt = str(prompt_message.get('content') or '').strip()
            cleaned_prompt = _COPILOT_MENTION_RE.sub(' ', raw_prompt).strip() or 'Please help with the attached references and recent discussion.'
            sender_name = prompt_message.get('sender_username') or 'A team member'

            system_prompt = (
                "You are Phonos Pandora participating directly inside a shared scientific Project Chat with multiple team members. "
                "Be concise, scientifically accurate, and actionable. Reference the project's actual files, jobs, structures, "
                "reference images, and knowledge graph when relevant. Use clean Markdown formatting."
            )
            user_msg: dict[str, Any] = {
                'role': 'user',
                'content': (
                    f"Project workspace context:\n{context_text}\n\n"
                    f"Message from @{sender_name}:\n{cleaned_prompt}"
                ),
            }
            if vision_images and info.get('vision', 'auto') != 'off':
                user_msg['images'] = vision_images

            messages = [
                {'role': 'system', 'content': system_prompt},
                user_msg,
            ]

            def _run_stream(msgs):
                chunks: list[str] = []
                done_content = ""
                for ev in agent_llm.stream_completion(
                    info,
                    model=info.get('model') or '',
                    messages=msgs,
                    tools=None,
                    temperature=float(info.get('temperature') or 0.2),
                    timeout=min(int(info.get('timeout_s') or 90), 90),
                    max_tokens=min(int(info.get('max_tokens') or 2048), 2048),
                ):
                    if ev.get('type') == 'text' and ev.get('text'):
                        chunks.append(ev['text'])
                    elif ev.get('type') == 'done':
                        done_content = ev.get('content') or ''
                return (done_content or ''.join(chunks)).strip()

            try:
                reply_text = _run_stream(messages)
            except agent_llm.ProviderError as exc:
                if vision_images:
                    # Retry without images if the selected model does not support multimodal inputs
                    user_msg.pop('images', None)
                    try:
                        reply_text = _run_stream(messages)
                    except Exception as exc2:
                        reply_text = _build_local_copilot_fallback(db, project_id, prompt_message, reason=str(exc2)[:220])
                else:
                    reply_text = _build_local_copilot_fallback(db, project_id, prompt_message, reason=str(exc)[:220])
            except Exception as exc:
                reply_text = _build_local_copilot_fallback(db, project_id, prompt_message, reason=str(exc)[:220])

            if not reply_text:
                reply_text = _build_local_copilot_fallback(db, project_id, prompt_message, reason="The model returned an empty response.")
    finally:
        socketio.emit(
            'project_copilot_status',
            {'project_id': project_id, 'status': 'idle', 'parent_message_id': prompt_message['id']},
            room=f'project_{project_id}',
        )

    copilot_message = create_project_message(
        project_id=project_id,
        sender_id=user_id,
        content=reply_text,
        message_type='copilot',
        parent_message_id=prompt_message['id'],
    )
    socketio.emit('new_project_message', {
        'project_id': project_id,
        'message': copilot_message,
    }, room=f'project_{project_id}')
    return copilot_message


def _run_project_copilot_bg(project_id: int, user_id: int, prompt_message: dict) -> None:
    with app.app_context():
        try:
            _generate_project_copilot_reply(project_id, user_id, prompt_message)
        except Exception as exc:
            logger.warning("Project chat @copilot background task failed: %s", exc)
            socketio.emit(
                'project_copilot_status',
                {'project_id': project_id, 'status': 'idle', 'parent_message_id': prompt_message.get('id')},
                room=f'project_{project_id}',
            )


@app.route('/api/projects/<int:project_id>/chat/context', methods=['GET'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR, PROJECT_ROLE_VIEWER})
def get_project_chat_context(project_id):
    """Return members (for @mentions), project files (for referencing), and @copilot status."""
    from ..agent import settings as agent_settings

    db = get_db()
    members_rows = db.execute(
        """
        SELECT u.id as user_id, u.username, u.profile_picture_url, pa.role
        FROM project_assignments pa
        JOIN users u ON pa.user_id = u.id
        WHERE pa.project_id = %s
        ORDER BY u.username ASC
        """,
        (project_id,),
    ).fetchall()
    members = [dict(r) for r in members_rows]

    file_rows = db.execute(
        """
        SELECT id, name, size, notes, created_at
        FROM files
        WHERE project_id = %s
        ORDER BY created_at DESC
        LIMIT 80
        """,
        (project_id,),
    ).fetchall()
    files = []
    for row in file_rows:
        item = dict(row)
        ext = item['name'].rsplit('.', 1)[-1].lower() if '.' in (item.get('name') or '') else ''
        item['ext'] = ext
        item['is_image'] = ext in _CHAT_IMAGE_EXTS
        item['is_structure'] = ext in _CHAT_STRUCTURE_EXTS
        item['created_at'] = serialize_datetime(item.get('created_at'))
        files.append(item)

    copilot_info = {'available': True, 'configured': False, 'provider_label': '', 'model': ''}
    try:
        p = agent_settings.provider(db)
        copilot_info['configured'] = bool(p.get('base_url')) and bool(p.get('keyless') or p.get('api_key'))
        copilot_info['provider_label'] = p.get('provider_label') or ''
        copilot_info['model'] = p.get('model') or ''
    except Exception:
        pass

    return jsonify({
        'status': 'success',
        'members': members,
        'files': files,
        'copilot': copilot_info,
    })


@app.route('/api/projects/<int:project_id>/messages', methods=['GET', 'POST'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR, PROJECT_ROLE_VIEWER})
@csrf_protect
def handle_project_messages(project_id):
    """Get or send messages in a project chat (supports attachments, file references, replies, and @copilot)."""
    from ..helpers.messages import create_project_message, get_project_message, get_project_messages, get_message_count
    from ..helpers.attachments import create_attachment

    db = get_db()
    user_id = session['user_id']

    if request.method == 'GET':
        limit = request.args.get('limit', 50, type=int)
        before_id = request.args.get('before_id', None, type=int)

        messages = get_project_messages(project_id, limit=limit, before_id=before_id)
        total_count = get_message_count(project_id)

        return jsonify({
            'status': 'success',
            'messages': messages,
            'total_count': total_count
        })

    elif request.method == 'POST':
        data = request.json or {}
        content = str(data.get('content') or '').strip()
        message_type = str(data.get('message_type') or 'text').strip()
        if message_type not in ('text', 'file', 'image', 'system'):
            message_type = 'text'
        raw_file_id = data.get('file_id')
        file_id = None
        if raw_file_id not in (None, '', 0):
            try:
                candidate_fid = int(raw_file_id)
                row = db.execute(
                    'SELECT id FROM files WHERE id = %s AND project_id = %s',
                    (candidate_fid, project_id),
                ).fetchone()
                if row:
                    file_id = candidate_fid
            except (TypeError, ValueError):
                file_id = None

        raw_parent_id = data.get('parent_message_id')
        parent_message_id = None
        if raw_parent_id not in (None, '', 0):
            try:
                candidate_pid = int(raw_parent_id)
                prow = db.execute(
                    'SELECT id FROM project_messages WHERE id = %s AND project_id = %s',
                    (candidate_pid, project_id),
                ).fetchone()
                if prow:
                    parent_message_id = candidate_pid
            except (TypeError, ValueError):
                parent_message_id = None

        raw_attachments = data.get('attachments') if isinstance(data.get('attachments'), list) else []
        valid_attachments: list[dict] = []
        for item in raw_attachments[:10]:
            if not isinstance(item, dict):
                continue
            token = item.get('token') or item.get('path')
            resolved = _resolve_attachment_in_project(project_id, token)
            if not resolved:
                continue
            thumb_resolved = _resolve_attachment_in_project(project_id, item.get('thumbnail_token') or item.get('thumbnail'))
            name = str(item.get('name') or os.path.basename(resolved))[:200]
            ftype = (str(item.get('type') or '').lower() or (name.rsplit('.', 1)[-1].lower() if '.' in name else 'file'))[:20]
            fsize = os.path.getsize(resolved)
            valid_attachments.append({
                'name': name,
                'path': resolved,
                'type': ftype,
                'size': fsize,
                'thumbnail': thumb_resolved,
            })

        if not content and not valid_attachments and not file_id:
            return jsonify({'status': 'error', 'message': 'Message content or an attachment is required.'}), 400

        if not content:
            if valid_attachments:
                content = f"Shared {len(valid_attachments)} reference attachment{'s' if len(valid_attachments) != 1 else ''}"
            elif file_id:
                content = "Shared a project file reference"

        # Create the user message
        user_message = create_project_message(
            project_id=project_id,
            sender_id=user_id,
            content=content,
            message_type=message_type,
            file_id=file_id,
            parent_message_id=parent_message_id,
        )

        # Link any uploaded attachments
        if user_message and valid_attachments:
            for att in valid_attachments:
                create_attachment(
                    Config.DATABASE_FILE,
                    user_message['id'],
                    att['name'],
                    att['path'],
                    att['type'],
                    att['size'],
                    att['thumbnail'],
                )
            user_message = get_project_message(user_message['id'])

        # Emit real-time update via SocketIO
        socketio.emit('new_project_message', {
            'project_id': project_id,
            'message': user_message
        }, room=f'project_{project_id}')

        # Trigger @copilot if mentioned or explicitly requested
        copilot_triggered = bool(data.get('invoke_copilot')) or bool(_COPILOT_MENTION_RE.search(content))
        copilot_message = None
        if copilot_triggered and user_message:
            if data.get('sync_copilot'):
                copilot_message = _generate_project_copilot_reply(project_id, user_id, user_message)
            else:
                socketio.start_background_task(_run_project_copilot_bg, project_id, user_id, dict(user_message))

        return jsonify({
            'status': 'success',
            'message': user_message,
            'copilot_triggered': copilot_triggered,
            **({'copilot_message': copilot_message} if copilot_message else {}),
        }), 201


@app.route('/api/projects/<int:project_id>/messages/<int:message_id>', methods=['DELETE'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR})
@csrf_protect
def delete_project_message(project_id, message_id):
    """Delete a project message (only sender can delete)."""
    from ..helpers.messages import delete_project_message as delete_msg

    user_id = session['user_id']

    success = delete_msg(message_id, user_id)

    if not success:
        return jsonify({
            'status': 'error',
            'message': 'Message not found or you do not have permission to delete it.'
        }), 404

    # Emit real-time update
    socketio.emit('project_message_deleted', {
        'project_id': project_id,
        'message_id': message_id
    }, room=f'project_{project_id}')

    return jsonify({'status': 'success'})


@app.route('/api/projects/<int:project_id>/messages/upload', methods=['POST'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR})
@csrf_protect
def upload_message_attachment(project_id):
    """Upload file attachment for messages"""
    from ..helpers.attachments import allowed_file, MAX_FILE_SIZE, is_image, generate_thumbnail
    from ..helpers.analytics import track_event
    import os
    import hashlib

    db = get_db()
    user_id = session['user_id']

    if 'file' not in request.files:
        return jsonify({'status': 'error', 'message': 'No file provided.'}), 400

    file = request.files['file']

    if file.filename == '':
        return jsonify({'status': 'error', 'message': 'No file selected.'}), 400

    if not allowed_file(file.filename):
        return jsonify({'status': 'error', 'message': 'File type not allowed.'}), 400

    # Check file size
    file.seek(0, os.SEEK_END)
    file_size_check = file.tell()
    file.seek(0)

    if file_size_check > MAX_FILE_SIZE:
        return jsonify({'status': 'error', 'message': f'File too large. Max size is {MAX_FILE_SIZE / 1024 / 1024}MB.'}), 400

    # Check storage quota before uploading
    storage_state = get_user_storage_state(db, user_id)
    if file_size_check > storage_state['available']:
        return jsonify({
            'status': 'error',
            'message': f'Insufficient storage. Need {format_storage_bytes(file_size_check - storage_state["available"])} more space.'
        }), 507

    # Prepare file saving with security scanning
    filename = secure_filename(file.filename)
    file_type = filename.rsplit('.', 1)[1].lower() if '.' in filename else 'unknown'

    # Create unique filename with timestamp and hash
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    unique_name = f"{timestamp}_{hashlib.md5(filename.encode()).hexdigest()[:8]}_{filename}"

    # Create directory structure
    upload_folder = os.path.join(os.path.dirname(__file__), '..', '..', 'uploads')
    folder_path = os.path.join(upload_folder, 'attachments', str(project_id))
    os.makedirs(folder_path, exist_ok=True)

    # Save to temporary location first
    file_path = os.path.join(folder_path, unique_name)
    temp_path = file_path + '.tmp'
    file.save(temp_path)

    # Scan the file
    is_safe, message = scan_upload(temp_path, filename, user_id, request.remote_addr)
    if not is_safe:
        # temp_path is automatically deleted by scan_upload
        return jsonify({'status': 'error', 'message': message}), 400

    # Move to final location only if safe
    os.rename(temp_path, file_path)

    # Get file size
    file_size = os.path.getsize(file_path)

    # Generate thumbnail for images
    thumbnail_path = None
    thumbnail_size = 0
    if is_image(filename):
        thumbnail_name = f"thumb_{unique_name.rsplit('.', 1)[0]}.jpg"
        thumbnail_path = os.path.join(folder_path, thumbnail_name)
        if generate_thumbnail(file_path, thumbnail_path):
            thumbnail_size = os.path.getsize(thumbnail_path)
        else:
            thumbnail_path = None

    # Total size includes thumbnail
    total_size = file_size + thumbnail_size

    # Update user's storage usage
    try:
        db.execute('UPDATE users SET storage_used = storage_used + %s WHERE id = %s', (total_size, user_id))
        db.commit()

        # Track storage event
        track_event(
            user_id=user_id,
            event_type='attachment_uploaded',
            storage_delta=total_size,
            project_id=project_id,
            metadata={
                'file_name': filename,
                'file_size': file_size,
                'thumbnail_size': thumbnail_size
            }
        )

        # Notify user of storage change
        socketio.emit('user_info_update', room=f"user_{user_id}")

    except Exception as e:
        logger.warning(f"Failed to update storage for attachment upload: {e}")

    # Return safe attachment metadata (no raw filesystem paths leaked to browser)
    thumb_basename = os.path.basename(thumbnail_path) if thumbnail_path else None
    is_img = is_image(filename)
    preview_url = (
        f'/api/projects/{project_id}/messages/uploads/{thumb_basename}'
        if thumb_basename else (f'/api/projects/{project_id}/messages/uploads/{unique_name}' if is_img else '')
    )
    return jsonify({
        'status': 'success',
        'file': {
            'name': file.filename,
            'token': unique_name,
            'thumbnail_token': thumb_basename,
            'type': file_type,
            'size': file_size,
            'is_image': is_img,
            'preview_url': preview_url,
            'uploader_id': user_id
        }
    }), 201


@app.route('/api/projects/<int:project_id>/messages/uploads/<path:filename>', methods=['GET'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR, PROJECT_ROLE_VIEWER})
def serve_pending_message_upload(project_id, filename):
    """Serve a newly uploaded pending attachment preview inside the project."""
    resolved = _resolve_attachment_in_project(project_id, filename)
    if not resolved:
        return jsonify({'status': 'error', 'message': 'Attachment not found.'}), 404
    mime, _ = mimetypes.guess_type(resolved)
    ext = resolved.rsplit('.', 1)[-1].lower() if '.' in resolved else ''
    as_att = ext not in {'png', 'jpg', 'jpeg', 'gif', 'webp'}
    resp = send_file(resolved, mimetype=mime or 'application/octet-stream', as_attachment=as_att)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Cache-Control'] = 'private, max-age=3600'
    return resp


@app.route('/api/projects/<int:project_id>/messages/attachments/<int:attachment_id>', methods=['GET'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR, PROJECT_ROLE_VIEWER})
def serve_message_attachment(project_id, attachment_id):
    """Serve a persisted message attachment (or its ?thumb=1 thumbnail) to project members."""
    db = get_db()
    row = db.execute(
        """
        SELECT ma.id, ma.file_name, ma.file_path, ma.file_type, ma.thumbnail_path
        FROM message_attachments ma
        JOIN project_messages pm ON ma.message_id = pm.id
        WHERE ma.id = %s AND pm.project_id = %s
        """,
        (attachment_id, project_id),
    ).fetchone()
    if not row:
        return jsonify({'status': 'error', 'message': 'Attachment not found.'}), 404
    att = dict(row)
    want_thumb = request.args.get('thumb') in ('1', 'true')
    want_download = request.args.get('download') in ('1', 'true')
    target_path = att.get('thumbnail_path') if (want_thumb and att.get('thumbnail_path')) else att.get('file_path')
    resolved = _resolve_attachment_in_project(project_id, target_path)
    if not resolved:
        return jsonify({'status': 'error', 'message': 'Attachment file is missing.'}), 404
    mime, _ = mimetypes.guess_type(resolved)
    ext = (att.get('file_type') or '').lower()
    inline_safe = (ext in {'png', 'jpg', 'jpeg', 'gif', 'webp'}) or want_thumb
    resp = send_file(
        resolved,
        mimetype=mime or 'application/octet-stream',
        as_attachment=(want_download or not inline_safe),
        download_name=att.get('file_name') or os.path.basename(resolved),
    )
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Cache-Control'] = 'private, max-age=86400'
    return resp


@app.route('/api/projects/<int:project_id>/messages/<int:message_id>/attachments', methods=['GET'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR, PROJECT_ROLE_VIEWER})
def get_message_attachments(project_id, message_id):
    """Get attachments for a specific message"""
    from ..helpers.attachments import get_message_attachments as get_attachments
    from ..helpers.messages import _serialize_attachment_row

    attachments = [
        _serialize_attachment_row(project_id, a)
        for a in get_attachments(Config.DATABASE_FILE, message_id)
    ]

    return jsonify({
        'status': 'success',
        'attachments': attachments
    })


@app.route('/api/projects/<int:project_id>/messages/<int:message_id>/reactions', methods=['POST', 'DELETE'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR, PROJECT_ROLE_VIEWER})
@csrf_protect
def handle_message_reaction(project_id, message_id):
    """Add or remove a reaction to/from a message."""
    from ..helpers.messages import add_message_reaction, remove_message_reaction

    user_id = session['user_id']
    data = request.get_json()

    if not data or 'reaction' not in data:
        return jsonify({
            'status': 'error',
            'message': 'Reaction emoji is required.'
        }), 400

    reaction = data['reaction']

    if request.method == 'POST':
        result = add_message_reaction(message_id, user_id, reaction)

        # Emit real-time update
        socketio.emit('message_reaction_added', {
            'project_id': project_id,
            'message_id': message_id,
            'reaction': reaction,
            'user_id': user_id,
            'reactions': result['reactions']
        }, room=f'project_{project_id}')

        return jsonify({
            'status': 'success',
            'data': result
        }), 201
    else:  # DELETE
        result = remove_message_reaction(message_id, user_id, reaction)

        # Emit real-time update
        socketio.emit('message_reaction_removed', {
            'project_id': project_id,
            'message_id': message_id,
            'reaction': reaction,
            'user_id': user_id,
            'reactions': result['reactions']
        }, room=f'project_{project_id}')

        return jsonify({
            'status': 'success',
            'data': result
        })


@app.route('/api/projects/<int:project_id>/messages/<int:message_id>/edit', methods=['PATCH'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR})
@csrf_protect
def edit_message(project_id, message_id):
    """Edit a message (only sender can edit)."""
    from ..helpers.messages import edit_project_message

    user_id = session['user_id']
    data = request.get_json()

    if not data or 'content' not in data:
        return jsonify({
            'status': 'error',
            'message': 'Message content is required.'
        }), 400

    new_content = data['content'].strip()

    if not new_content:
        return jsonify({
            'status': 'error',
            'message': 'Message content cannot be empty.'
        }), 400

    updated_message = edit_project_message(message_id, user_id, new_content)

    if not updated_message:
        return jsonify({
            'status': 'error',
            'message': 'Message not found or you do not have permission to edit it.'
        }), 404

    # Emit real-time update
    socketio.emit('message_edited', {
        'project_id': project_id,
        'message': updated_message
    }, room=f'project_{project_id}')

    return jsonify({
        'status': 'success',
        'message': updated_message
    })


@app.route('/api/projects/<int:project_id>/messages/<int:message_id>/pin', methods=['POST', 'DELETE'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR})
@csrf_protect
def handle_pin_message(project_id, message_id):
    """Pin or unpin a message."""
    from ..helpers.messages import pin_project_message, unpin_project_message

    if request.method == 'POST':
        success = pin_project_message(message_id, project_id)

        if not success:
            return jsonify({
                'status': 'error',
                'message': 'Message not found or does not belong to this project.'
            }), 404

        # Emit real-time update
        socketio.emit('message_pinned', {
            'project_id': project_id,
            'message_id': message_id
        }, room=f'project_{project_id}')

        return jsonify({'status': 'success', 'pinned': True})
    else:  # DELETE
        success = unpin_project_message(message_id, project_id)

        if not success:
            return jsonify({
                'status': 'error',
                'message': 'Pinned message not found.'
            }), 404

        # Emit real-time update
        socketio.emit('message_unpinned', {
            'project_id': project_id,
            'message_id': message_id
        }, room=f'project_{project_id}')

        return jsonify({'status': 'success', 'pinned': False})


@app.route('/api/projects/<int:project_id>/messages/pinned', methods=['GET'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR, PROJECT_ROLE_VIEWER})
def get_pinned_project_messages(project_id):
    """Get all pinned messages for a project."""
    from ..helpers.messages import get_pinned_messages

    pinned_messages = get_pinned_messages(project_id)

    return jsonify({
        'status': 'success',
        'messages': pinned_messages
    })


@app.route('/api/projects/<int:project_id>/messages/search', methods=['GET'])
@login_required
@project_role_required({PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR, PROJECT_ROLE_VIEWER})
def search_project_messages(project_id):
    """Search messages in a project."""
    from ..helpers.database import get_db

    query = request.args.get('q', '').strip()

    if not query:
        return jsonify({
            'status': 'error',
            'message': 'Search query is required.'
        }), 400

    db = get_db()
    # cursor = db.cursor() # Not needed with PostgreSQL wrapper

    result = db.execute(
        """
        SELECT
            pm.id, pm.project_id, pm.sender_id, pm.content,
            pm.message_type, pm.file_id, pm.gemini_response,
            pm.parent_message_id, pm.created_at,
            u.username as sender_username,
            u.profile_picture_url as sender_picture,
            f.name as file_name
        FROM project_messages pm
        JOIN users u ON pm.sender_id = u.id
        LEFT JOIN files f ON pm.file_id = f.id
        WHERE pm.project_id = %s AND pm.content ILIKE %s
        ORDER BY pm.created_at DESC
        LIMIT 50
        """,
        (project_id, f'%{query}%'),
    )

    messages = []
    for row in result.fetchall():
        message = dict(row)
        message_id = message['id']

        # Get attachments
        att_result = db.execute(
            """
            SELECT id, file_name, file_path, file_type, file_size, thumbnail_path, uploaded_at
            FROM message_attachments
            WHERE message_id = %s
            """,
            (message_id,),
        )
        message['attachments'] = [dict(att) for att in att_result.fetchall()]

        # Get reactions
        react_result = db.execute(
            """
            SELECT mr.reaction, COUNT(*) as count,
                   STRING_AGG(u.username, ',') as users
            FROM message_reactions mr
            JOIN users u ON mr.user_id = u.id
            WHERE mr.message_id = %s
            GROUP BY mr.reaction
            """,
            (message_id,),
        )
        message['reactions'] = [dict(r) for r in react_result.fetchall()]

        messages.append(message)

    return jsonify({
        'status': 'success',
        'messages': messages,
        'count': len(messages)
    })
