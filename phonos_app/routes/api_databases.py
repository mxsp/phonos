"""
API routes for public database integration.
Search and import entries from PDB, AlphaFold DB, UniProt, PubChem, NCBI and ChEMBL.

Errors are reported precisely so the Databases view can react: 400 for a bad
request, 404 for an unknown entry, 502 when the upstream service failed (the
client offers a retry), 503 when the integration itself is unavailable.
"""

import logging
import os
from datetime import datetime

from flask import Response, jsonify, request, session

logger = logging.getLogger(__name__)

MAX_BATCH_IMPORT = 20
_MIMETYPES = {
    "pdb": "chemical/x-pdb", "cif": "chemical/x-cif", "xml": "application/xml", "fasta": "text/x-fasta",
    "txt": "text/plain", "json": "application/json", "sdf": "chemical/x-mdl-sdfile", "mol": "chemical/x-mdl-molfile",
    "smi": "chemical/x-daylight-smiles", "gb": "text/plain",
}


def get_db_manager():
    """The shared PublicDatabaseManager (lazy, so app start-up never waits on it)."""
    from phonos_app.helpers import service_keys
    from phonos_app.helpers.public_databases import get_manager

    service_keys.refresh()  # API keys an administrator stored, e.g. the NCBI key
    return get_manager()


def _source() -> str:
    """``online`` (default) or ``offline``, from the query string or the JSON body; ValueError otherwise."""
    from phonos_app.helpers.local_connectors import clean_source

    body = request.get_json(silent=True) if request.method == "POST" else None
    return clean_source(request.args.get("source") or (body.get("source") if isinstance(body, dict) else None))


def _manager(source: str, database: str = ""):
    """Who answers: the online services, or the databases installed on this server.

    Offline has no way back to the internet; ChEBI, GO and ClinVar exist only as a local copy.
    """
    from phonos_app.helpers import local_connectors

    local = local_connectors.manager_for(source, database)
    return local if local is local_connectors.offline_manager() else get_db_manager()


def _unavailable_type():
    from phonos_app.helpers.public_databases import DatabaseUnavailable

    return DatabaseUnavailable


def _error(message, status, **extra):
    return jsonify({"status": "error", "message": message, **extra}), status


def _flag(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


class _ImportFailure(Exception):
    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra


def _import_entry(db, user_id, project_id, project_path, database, identifier, file_format, notes, source="online"):
    """Fetch one entry and register it as a project file; returns the file row as a dict."""
    from werkzeug.utils import secure_filename

    from phonos_app.helpers.file_scanner import scan_upload
    from phonos_app.helpers.security import sanitize_html
    from phonos_app.helpers.storage import format_storage_bytes, get_user_storage_state

    DatabaseUnavailable = _unavailable_type()
    try:
        file_content, original_filename = _manager(source, database).fetch_file(database, identifier, file_format)
    except LookupError as exc:
        raise _ImportFailure(str(exc), 404)
    except ValueError as exc:
        raise _ImportFailure(str(exc), 400)
    except DatabaseUnavailable as exc:
        raise _ImportFailure(str(exc), 502, retryable=True)

    target_dir = os.path.join(project_path, "database-imports")
    os.makedirs(target_dir, exist_ok=True)
    filename = secure_filename(original_filename) or secure_filename(f"{database}_{identifier}") or "entry"
    file_path = os.path.join(target_dir, filename)
    if os.path.exists(file_path):
        base, ext = os.path.splitext(filename)
        filename = f"{base}_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}"
        file_path = os.path.join(target_dir, filename)

    file_size = len(file_content)
    storage_state = get_user_storage_state(db, user_id)
    if storage_state["available"] <= 0:
        raise _ImportFailure("You have no storage remaining.", 507, storage=storage_state)
    if file_size > storage_state["available"]:
        raise _ImportFailure(
            f"This file requires {format_storage_bytes(file_size)}, but only "
            f"{format_storage_bytes(storage_state['available'])} is available.", 507, storage=storage_state)

    temp_path = file_path + ".tmp"
    with open(temp_path, "wb") as handle:
        handle.write(file_content)
    try:
        is_safe, message = scan_upload(temp_path, filename, user_id, request.remote_addr)
    except Exception:
        os.remove(temp_path)
        raise
    if not is_safe:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise _ImportFailure(message, 400)
    os.replace(temp_path, file_path)

    metadata_notes = f"Imported from {database.upper()}: {identifier}" + (" (local copy)" if source == "offline" else "")
    metadata_notes = sanitize_html(f"{metadata_notes}\n\n{notes}" if notes else metadata_notes)
    try:
        cursor = db.execute(
            "INSERT INTO files (project_id, creator_id, name, path, size, notes) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (project_id, user_id, filename, file_path, file_size, metadata_notes),
        )
        file_id = cursor.fetchone()["id"]
        db.execute("UPDATE users SET storage_used = storage_used + %s WHERE id = %s", (file_size, user_id))
        db.commit()
    except Exception:
        db.rollback()
        if os.path.exists(file_path):
            os.remove(file_path)
        logger.error("Failed to save imported file %s", identifier, exc_info=True)
        raise _ImportFailure("Failed to save the imported file.", 500)
    row = db.execute(
        "SELECT id, name as filename, size, created_at, notes, project_id, 'upload' as type FROM files WHERE id = %s",
        (file_id,),
    ).fetchone()
    file_dict = dict(row)
    if file_dict.get("created_at") and hasattr(file_dict["created_at"], "isoformat"):
        file_dict["created_at"] = file_dict["created_at"].isoformat()
    file_dict["identifier"] = identifier
    return file_dict


def register_database_routes(app):
    """Register all public database integration routes."""

    @app.route('/api/databases/available', methods=['GET'])
    def get_available_databases():
        """List the databases with their formats, filters, examples and ID formats.

        Online: a list; databases that are also installed here carry ``local``. ``?source=offline``:
        ``{databases, message}`` with the installed ones only.
        """
        from phonos_app.helpers.auth import login_required

        @login_required
        def _handler():
            try:
                from phonos_app.helpers import local_connectors

                if _source() == "offline":
                    return jsonify({"status": "success", "source": "offline", **local_connectors.available("offline")}), 200
                return jsonify(local_connectors.available("online", get_db_manager())["databases"]), 200
            except ValueError as e:
                return _error(str(e), 400)
            except Exception as e:  # noqa: BLE001
                logger.error(f"Database integration unavailable: {e}", exc_info=True)
                return _error('Database integration is not available.', 503)

        return _handler()

    @app.route('/api/databases/<database>/search', methods=['GET'])
    def search_database(database):
        """One page of search results with the real total, filters and ID hints."""
        from phonos_app.helpers.auth import login_required

        @login_required
        def _handler():
            DatabaseUnavailable = _unavailable_type()
            query = request.args.get('query', '')
            try:
                page = max(1, int(request.args.get('page', 1)))
                limit = min(100, max(1, int(request.args.get('limit', 20))))
            except ValueError:
                return _error('page and limit must be numbers.', 400)
            filters = {}
            if request.args.get('reviewed') is not None:
                filters['reviewed'] = _flag(request.args.get('reviewed'))
            if request.args.get('organism'):
                filters['organism'] = request.args.get('organism')
            try:
                source = _source()
                result = _manager(source, database).search_page(database, query, limit=limit, offset=(page - 1) * limit,
                                                                filters=filters)
            except ValueError as e:
                return _error(str(e), 400)
            except DatabaseUnavailable as e:
                return _error(str(e), 502, retryable=True)
            except Exception as e:  # noqa: BLE001
                logger.error(f"Error searching {database}: {e}", exc_info=True)
                return _error('Search failed unexpectedly. Try again.', 500, retryable=True)
            total = result['total']
            total_pages = max(1, (total + limit - 1) // limit) if total else 0
            return jsonify({
                'status': 'success',
                'source': source,
                'database': result['database'],
                'query': result['query'],
                'filters': result.get('filters') or {},
                'count': len(result['results']),
                'results': result['results'],
                'suggestions': result.get('suggestions') or [],
                'matched': result.get('matched'),
                'via': result.get('via'),
                'exact': bool(result.get('exact')),
                'cached': bool(result.get('cached')),
                'pagination': {
                    'page': page,
                    'limit': limit,
                    'total': total,
                    'total_pages': total_pages,
                    'has_next': bool(result.get('has_more')),
                    'has_prev': page > 1,
                },
            }), 200

        return _handler()

    @app.route('/api/databases/<database>/import', methods=['POST'])
    def import_from_database(database):
        """Import one entry (identifier) or several (identifiers, up to 20) into a project."""
        from phonos_app.helpers.auth import login_required
        from phonos_app.helpers.database import get_db
        from phonos_app.helpers.paths import get_safe_project_path
        from phonos_app.helpers.projects import (
            PROJECT_ROLE_CONTRIBUTOR,
            PROJECT_ROLE_MANAGER,
            get_project_assignment,
        )
        from phonos_app.helpers.security import csrf_protect

        @login_required
        @csrf_protect
        def _handler():
            db = get_db()
            user_id = session['user_id']
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return _error('No data provided.', 400)
            project_id = data.get('project_id')
            identifiers = data.get('identifiers')
            if isinstance(identifiers, str):
                identifiers = [part for part in identifiers.replace(',', ' ').split() if part]
            single = not identifiers
            if single:
                identifiers = [data.get('identifier')] if data.get('identifier') else []
            identifiers = [str(i).strip() for i in identifiers if str(i or '').strip()]
            identifiers = list(dict.fromkeys(identifiers))  # keep order, drop repeats
            if not project_id or not identifiers:
                return _error('project_id and identifier (or identifiers) are required.', 400)
            if len(identifiers) > MAX_BATCH_IMPORT:
                return _error(f'Import at most {MAX_BATCH_IMPORT} entries at once.', 400)
            try:
                source = _source()
                if not _manager(source, database).get_connector(database):
                    return _error(f"Unknown database '{database}'." if source == 'online' else
                                  f"{database} is not installed on this server.", 400)
            except ValueError as e:
                return _error(str(e), 400)
            except _unavailable_type() as e:
                return _error(str(e), 502, retryable=True)
            try:
                project_id = int(project_id)
            except (TypeError, ValueError):
                return _error('project_id must be a number.', 400)

            role = get_project_assignment(db, user_id, project_id)
            if not role or role not in [PROJECT_ROLE_MANAGER, PROJECT_ROLE_CONTRIBUTOR]:
                return _error('You do not have permission to import files to this project.', 403)
            project = db.execute('SELECT name, team_id FROM projects WHERE id = %s', (project_id,)).fetchone()
            if not project:
                return _error('Project not found.', 404)
            project_path = get_safe_project_path(project_id, project['team_id'])
            if not project_path:
                return _error('Invalid project path.', 404)

            imported, failed = [], []
            for identifier in identifiers:
                logger.info(f"Importing {identifier} from {database} for user {user_id}")
                try:
                    imported.append(_import_entry(db, user_id, project_id, project_path, database, identifier,
                                                  data.get('file_format'), data.get('notes'), source))
                except _ImportFailure as exc:
                    failed.append({'identifier': identifier, 'message': str(exc), 'status': exc.status, **exc.extra})
                    if exc.status == 507:  # out of storage: the rest cannot fit either
                        break
                except Exception as exc:  # noqa: BLE001
                    logger.error(f"Error importing {identifier} from {database}: {exc}", exc_info=True)
                    failed.append({'identifier': identifier, 'message': 'Import failed unexpectedly.', 'status': 500})

            project_name = project['name'] if 'name' in project.keys() else None
            for item in imported:
                item['project_name'] = project_name
            if single:
                if failed:
                    fail = failed[0]
                    extra = {k: v for k, v in fail.items() if k not in ('identifier', 'message', 'status')}
                    return _error(fail['message'], fail['status'], **extra)
                item = imported[0]
                return jsonify({
                    'status': 'success',
                    'message': f"Imported {item['filename']} from {database.upper()}",
                    'file': item,
                    'source': {'database': database, 'identifier': identifiers[0],
                               'format': data.get('file_format') or 'default'},
                }), 201
            status = 'success' if imported and not failed else ('partial' if imported else 'error')
            return jsonify({
                'status': status,
                'message': f"Imported {len(imported)} of {len(identifiers)} entries from {database.upper()}"
                           + (f" into {project_name}" if project_name else ''),
                'imported': imported,
                'failed': failed,
                'file': imported[0] if imported else None,
            }), (201 if imported else (failed[0]['status'] if failed else 400))

        return _handler()

    @app.route('/api/databases/<database>/preview/<identifier>', methods=['GET'])
    def preview_database_entry(database, identifier):
        """Metadata for one entry without downloading it."""
        from phonos_app.helpers.auth import login_required

        @login_required
        def _handler():
            DatabaseUnavailable = _unavailable_type()
            try:
                metadata = _manager(_source(), database).get_metadata(database, identifier)
            except LookupError as e:
                return _error(str(e), 404)
            except ValueError as e:
                return _error(str(e), 400)
            except DatabaseUnavailable as e:
                return _error(str(e), 502, retryable=True)
            except Exception as e:  # noqa: BLE001
                logger.error(f"Error previewing {identifier} from {database}: {e}", exc_info=True)
                return _error('Preview failed unexpectedly.', 500, retryable=True)
            return jsonify({'status': 'success', 'database': database, 'identifier': identifier,
                            'metadata': metadata}), 200

        return _handler()

    @app.route('/api/databases/<database>/content/<identifier>', methods=['GET'])
    def fetch_database_content(database, identifier):
        """File content as JSON for the in-page 3D viewer; ``format`` is the format actually served."""
        from phonos_app.helpers.auth import login_required

        @login_required
        def _handler():
            DatabaseUnavailable = _unavailable_type()
            try:
                content, filename = _manager(_source(), database).fetch_file(database, identifier, request.args.get('format'))
            except LookupError as e:
                return _error(str(e), 404)
            except ValueError as e:
                return _error(str(e), 400)
            except DatabaseUnavailable as e:
                return _error(str(e), 502, retryable=True)
            except Exception as e:  # noqa: BLE001
                logger.error(f"Error fetching content for {identifier} from {database}: {e}", exc_info=True)
                return _error('Fetching the file failed unexpectedly.', 500)
            try:
                content_str = content.decode('utf-8')
            except UnicodeDecodeError:
                content_str = content.decode('latin-1')
            served = filename.rsplit('.', 1)[-1].lower() if '.' in filename else (request.args.get('format') or '')
            return jsonify({'status': 'success', 'content': content_str, 'filename': filename,
                            'format': served}), 200

        return _handler()

    @app.route('/api/databases/<database>/<identifier>/download', methods=['GET'])
    def download_database_entry(database, identifier):
        """Download one entry as a file (default format of the database unless ``format`` is given)."""
        from werkzeug.utils import secure_filename

        from phonos_app.helpers.auth import login_required

        @login_required
        def _handler():
            DatabaseUnavailable = _unavailable_type()
            try:
                content, filename = _manager(_source(), database).fetch_file(database, identifier, request.args.get('format'))
            except LookupError as e:
                return _error(str(e), 404)
            except ValueError as e:
                return _error(str(e), 400)
            except DatabaseUnavailable as e:
                return _error(str(e), 502, retryable=True)
            except Exception as e:  # noqa: BLE001
                logger.error(f"Error downloading {identifier} from {database}: {e}", exc_info=True)
                return _error('Download failed unexpectedly.', 500)
            safe_name = secure_filename(filename) or 'entry'
            ext = safe_name.rsplit('.', 1)[-1].lower() if '.' in safe_name else ''
            return Response(content, mimetype=_MIMETYPES.get(ext, 'application/octet-stream'), headers={
                'Content-Disposition': f'attachment; filename="{safe_name}"',
                'X-Content-Type-Options': 'nosniff',
            })

        return _handler()

    @app.route('/api/databases/uniprot/<uniprot_id>/fasta', methods=['GET'])
    def proxy_uniprot_fasta(uniprot_id):
        """Proxy UniProt FASTA requests to avoid CORS issues."""
        from werkzeug.utils import secure_filename

        from phonos_app.helpers.auth import login_required

        @login_required
        def _handler():
            DatabaseUnavailable = _unavailable_type()
            try:
                content, filename = get_db_manager().fetch_file('uniprot', uniprot_id, 'fasta')
            except LookupError:
                return _error('UniProt ID not found', 404)
            except ValueError as e:
                return _error(str(e), 400)
            except DatabaseUnavailable as e:
                return _error(str(e), 502, retryable=True)
            except Exception as e:  # noqa: BLE001
                logger.error(f"Error proxying UniProt FASTA for {uniprot_id}: {e}")
                return _error('UniProt request failed.', 500)
            return Response(content, mimetype='text/plain', headers={
                'Content-Disposition': f'inline; filename="{secure_filename(filename) or "entry.fasta"}"'
            })

        return _handler()

    @app.route('/api/databases/stats', methods=['GET'])
    def get_database_import_stats():
        """Statistics on imported database files for the current user."""
        from phonos_app.helpers.auth import login_required
        from phonos_app.helpers.database import get_db

        @login_required
        def _handler():
            try:
                db = get_db()
                user_id = session['user_id']
                stats = db.execute("""
                    SELECT
                        COUNT(*) as total_imports,
                        SUM(size) as total_size,
                        COUNT(DISTINCT project_id) as projects_with_imports
                    FROM files
                    WHERE creator_id = %s
                    AND notes LIKE 'Imported from%%'
                """, (user_id,)).fetchone()
                breakdown = db.execute("""
                    SELECT
                        CASE
                            WHEN notes LIKE 'Imported from PDB:%%' THEN 'PDB'
                            WHEN notes LIKE 'Imported from ALPHAFOLD:%%' THEN 'AlphaFold'
                            WHEN notes LIKE 'Imported from UNIPROT:%%' THEN 'UniProt'
                            WHEN notes LIKE 'Imported from PUBCHEM:%%' THEN 'PubChem'
                            ELSE 'Other'
                        END as database,
                        COUNT(*) as count,
                        SUM(size) as total_size
                    FROM files
                    WHERE creator_id = %s
                    AND notes LIKE 'Imported from%%'
                    GROUP BY database
                    ORDER BY count DESC
                """, (user_id,)).fetchall()
                return jsonify({
                    'status': 'success',
                    'stats': dict(stats) if stats else {},
                    'breakdown': [dict(row) for row in breakdown]
                }), 200
            except Exception as e:  # noqa: BLE001
                logger.error(f"Error fetching database import stats: {e}", exc_info=True)
                return _error('Failed to fetch stats.', 500)

        return _handler()
