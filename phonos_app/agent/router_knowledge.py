"""HTTP routes for interface preferences, the paper library, the research journal,
the evidence log and background runs.

Registered on the Pandora blueprint (``router.agent_bp``), so the same opt-in
gate, session login and CSRF rules apply.
"""

from __future__ import annotations

from flask import request, session

from ..helpers import get_db, login_required
from ..helpers.security import csrf_protect
from . import ui_prefs
from .router import _error, _json, _user, agent_bp


# ---------------------------------------------------------------------------
# interface preferences
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/ui", methods=["GET"])
@login_required
def ui_get():
    db = get_db()
    prefs = ui_prefs.get(db, int(session["user_id"]))
    return _json({"status": "success", "prefs": prefs, "effective": ui_prefs.effective(prefs),
                  **ui_prefs.catalog()})


@agent_bp.route("/api/agent/ui", methods=["PUT"])
@login_required
@csrf_protect
def ui_put():
    db = get_db()
    try:
        prefs = ui_prefs.save(db, int(session["user_id"]), request.get_json(silent=True) or {})
    except ui_prefs.UiPrefsError as exc:
        return _error(str(exc), 422)
    return _json({"status": "success", "prefs": prefs, "effective": ui_prefs.effective(prefs)})


# ---------------------------------------------------------------------------
# molecule depiction for SMILES artifacts (RDKit → SVG, shown in <img>)
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/depict", methods=["GET"])
@login_required
def depict():
    from flask import Response

    smiles = (request.args.get("smiles") or "").strip()
    if not smiles or len(smiles) > 600:
        return _error("Send ?smiles= (at most 600 characters).", 400)
    try:
        from rdkit import Chem
        from rdkit.Chem.Draw import rdMolDraw2D
    except Exception:  # noqa: BLE001
        return _error("RDKit is not installed on this server.", 501)
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return _error("Not a valid SMILES string.", 422)
    drawer = rdMolDraw2D.MolDraw2DSVG(280, 280)
    drawer.drawOptions().clearBackground = False
    drawer.DrawMolecule(mol)
    drawer.FinishDrawing()
    response = Response(drawer.GetDrawingText(), mimetype="image/svg+xml")
    response.headers["Cache-Control"] = "private, max-age=86400"
    response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return response


# ---------------------------------------------------------------------------
# paper library
# ---------------------------------------------------------------------------
def _lib_scope(db, *, write: bool = False):
    from . import project_scope
    from .router_extra import _scope_for

    try:
        key, _scope = _scope_for(db, _user(db), write=write)
    except project_scope.ScopeError as exc:
        raise _Refused(str(exc), 403 if write else 400) from exc
    return key


class _Refused(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _web_allowed(db) -> bool:
    from . import settings as agent_settings

    return bool(agent_settings.read_settings(db).get("web_enabled"))


@agent_bp.errorhandler(_Refused)
def _refused(exc: _Refused):
    return _error(str(exc), exc.status)


@agent_bp.route("/api/agent/library", methods=["GET"])
@login_required
def library_index():
    from . import library

    db = get_db()
    key = _lib_scope(db)
    papers = library.list_papers(db, key, text=(request.args.get("q") or "").strip()[:200],
                                 tag=(request.args.get("tag") or "").strip()[:40],
                                 limit=int(request.args.get("limit") or 200))
    tags = sorted({t for p in library.list_papers(db, key, limit=500) for t in p["tags"]})
    return _json({"status": "success", "scope": key, "papers": papers, "total": library.count(db, key),
                  "tags": tags, "search_mode": "hybrid" if library.embeddings_enabled() else "keyword",
                  "web": _web_allowed(db)})


@agent_bp.route("/api/agent/library/search", methods=["GET"])
@login_required
def library_search_route():
    from . import library

    db = get_db()
    key = _lib_scope(db)
    query = (request.args.get("q") or "").strip()[:400]
    if not query:
        return _error("Send ?q=.", 400)
    return _json({"status": "success", "passages": library.search(db, key, query, limit=int(request.args.get("limit") or 12))})


@agent_bp.route("/api/agent/library/find", methods=["GET"])
@login_required
def library_find():
    """Search arXiv / Europe PMC / OpenAlex from the Library view."""
    from . import library, literature

    db = get_db()
    if not _web_allowed(db):
        return _error("Web access is switched off for Pandora.", 403)
    key = _lib_scope(db)
    query = (request.args.get("q") or "").strip()[:400]
    if not query:
        return _error("Send ?q=.", 400)
    sources = [s for s in (request.args.get("sources") or "").split(",") if s] or None
    data = literature.search(query, sources=sources, limit=min(int(request.args.get("limit") or 15), 25),
                             sort=request.args.get("sort") or "relevance")
    saved = {p["key"] for p in library.list_papers(db, key, limit=500)}
    for row in data["results"]:
        row["in_library"] = literature.paper_key(row) in saved
        row.pop("referenced_works", None)
    return _json({"status": "success", **data})


@agent_bp.route("/api/agent/library", methods=["POST"])
@login_required
@csrf_protect
def library_add_route():
    from . import library, literature

    db = get_db()
    if not _web_allowed(db):
        return _error("Web access is switched off for Pandora.", 403)
    key = _lib_scope(db, write=True)
    payload = request.get_json(silent=True) or {}
    ids = payload.get("ids") or ([payload["id"]] if payload.get("id") else [])
    ids = [str(i) for i in ids][:10]
    if not ids:
        return _error("Send ids: [arxiv:…, doi:…, pmid:…].", 400)
    added, failed = [], []
    for identifier in ids:
        try:
            record = literature.get(identifier)
            sections, how = literature.full_text(record) if payload.get("full_text", True) is not False else ([], "")
            paper = library.add_paper(db, key, record, sections=sections or None, full_text_how=how if sections else "",
                                      user_id=int(session["user_id"]), tags=payload.get("tags") or [])
            added.append(paper)
        except (literature.LiteratureError, library.LibraryError) as exc:
            failed.append({"id": identifier, "error": str(exc)[:200]})
    return _json({"status": "success" if added else "error", "added": added, "failed": failed},
                 200 if added else 422)


@agent_bp.route("/api/agent/library/<int:paper_id>", methods=["GET"])
@login_required
def library_paper(paper_id: int):
    from . import library

    db = get_db()
    key = _lib_scope(db)
    try:
        data = library.read_passages(db, key, paper_id, start=int(request.args.get("start") or 1),
                                     count_=int(request.args.get("count") or 30))
    except library.LibraryError as exc:
        return _error(str(exc), 404)
    data["bibtex"] = library.bibtex(data["paper"])
    return _json({"status": "success", **data})


@agent_bp.route("/api/agent/library/<int:paper_id>", methods=["PATCH"])
@login_required
@csrf_protect
def library_paper_update(paper_id: int):
    from . import library

    db = get_db()
    key = _lib_scope(db, write=True)
    payload = request.get_json(silent=True) or {}
    try:
        paper = library.update_paper(db, key, paper_id, tags=payload.get("tags"), notes=payload.get("notes"))
    except library.LibraryError as exc:
        return _error(str(exc), 404)
    return _json({"status": "success", "paper": paper})


@agent_bp.route("/api/agent/library/<int:paper_id>", methods=["DELETE"])
@login_required
@csrf_protect
def library_paper_delete(paper_id: int):
    from . import library

    db = get_db()
    key = _lib_scope(db, write=True)
    try:
        library.remove_paper(db, key, paper_id)
    except library.LibraryError as exc:
        return _error(str(exc), 404)
    return _json({"status": "success"})


@agent_bp.route("/api/agent/library/bibtex", methods=["GET"])
@login_required
def library_bibtex():
    from flask import Response

    from . import library

    db = get_db()
    key = _lib_scope(db)
    papers = [library.get_paper(db, key, p["id"]) for p in library.list_papers(db, key, limit=500)]
    text = "\n\n".join(library.bibtex(p) for p in papers if p)
    response = Response(text + "\n", mimetype="text/x-bibtex")
    response.headers["Content-Disposition"] = "attachment; filename=library.bib"
    return response


# ---------------------------------------------------------------------------
# research journal, evidence log, report
# ---------------------------------------------------------------------------
def _journal_call(fn, *args, **kwargs):
    from . import journal

    try:
        return fn(*args, **kwargs)
    except journal.JournalError as exc:
        raise _Refused(str(exc), 422) from exc


@agent_bp.route("/api/agent/journal", methods=["GET"])
@login_required
def journal_index():
    from . import journal

    db = get_db()
    key = _lib_scope(db)
    entries = _journal_call(journal.list_entries, db, key, kind=(request.args.get("kind") or "").strip(),
                            text=(request.args.get("q") or "").strip()[:120], limit=300)
    return _json({"status": "success", "scope": key, "entries": entries, "claims": journal.claims(db, key),
                  "kinds": list(journal.KINDS), "statuses": list(journal.STATUSES), "stances": list(journal.STANCES)})


@agent_bp.route("/api/agent/journal", methods=["POST"])
@login_required
@csrf_protect
def journal_create():
    from . import journal

    db = get_db()
    key = _lib_scope(db, write=True)
    payload = request.get_json(silent=True) or {}
    entry = _journal_call(journal.add_entry, db, key, user_id=int(session["user_id"]), chat_id=None,
                          kind=payload.get("kind"), title=payload.get("title"), body=payload.get("body") or "",
                          status=payload.get("status") or "", tags=payload.get("tags"), refs=payload.get("refs"))
    return _json({"status": "success", "entry": entry})


@agent_bp.route("/api/agent/journal/<int:entry_id>", methods=["PATCH"])
@login_required
@csrf_protect
def journal_patch(entry_id: int):
    from . import journal

    db = get_db()
    key = _lib_scope(db, write=True)
    payload = request.get_json(silent=True) or {}
    entry = _journal_call(journal.update_entry, db, key, entry_id, status=payload.get("status"),
                          body=payload.get("body"), title=payload.get("title"), tags=payload.get("tags"))
    return _json({"status": "success", "entry": entry})


@agent_bp.route("/api/agent/journal/<int:entry_id>", methods=["DELETE"])
@login_required
@csrf_protect
def journal_delete(entry_id: int):
    from . import journal

    db = get_db()
    key = _lib_scope(db, write=True)
    _journal_call(journal.delete_entry, db, key, entry_id)
    return _json({"status": "success"})


@agent_bp.route("/api/agent/evidence/<int:item_id>", methods=["DELETE"])
@login_required
@csrf_protect
def evidence_delete(item_id: int):
    from . import journal

    db = get_db()
    key = _lib_scope(db, write=True)
    _journal_call(journal.delete_evidence, db, key, item_id)
    return _json({"status": "success"})


@agent_bp.route("/api/agent/report", methods=["GET"])
@login_required
def report_download():
    from flask import Response

    from .journal_tools import build_report

    db = get_db()
    key = _lib_scope(db)
    title = (request.args.get("title") or "Research report").strip()[:160]
    markdown, _papers = build_report(db, key, title=title)
    response = Response(markdown, mimetype="text/markdown")
    response.headers["Content-Disposition"] = "attachment; filename=research-report.md"
    return response


# ---------------------------------------------------------------------------
# background runs
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/chats/<int:chat_id>/run", methods=["GET"])
@login_required
def chat_run(chat_id: int):
    from flask import current_app

    from . import bgruns, msgqueue, store
    from .router import _chat_busy, _kick

    db = get_db()
    user_id = int(session["user_id"])
    if not store.get_chat(db, user_id, chat_id):
        return _error("Chat not found.", 404)
    queue = msgqueue.listing(db, chat_id, user_id=user_id)
    if queue and not _chat_busy(chat_id):
        # Messages were queued but the run that should have started them is gone (a server restart): start them.
        _kick(current_app._get_current_object(), chat_id)
    return _json({"status": "success", "run": bgruns.latest(db, chat_id), "queue": queue,
                  "queued_count": len(queue)})


# ---------------------------------------------------------------------------
# project knowledge bridge (knowledge_bridge.py): what the project knows, as Pandora sees it
# ---------------------------------------------------------------------------
@agent_bp.route("/api/agent/knowledge", methods=["GET"])
@login_required
def knowledge_recall():
    """``?q=`` (text) and/or ``?keys=a,b``: the same recall Pandora gets; ``?preview=1`` adds the prompt block."""
    from . import knowledge_bridge

    db = get_db()
    try:
        key = _lib_scope(db)
    except _Refused as exc:
        return _error(str(exc), exc.status)
    user = _user(db)
    query = (request.args.get("q") or "").strip()[:500]
    keys = [k.strip() for k in (request.args.get("keys") or "").split(",") if k.strip()][:12]
    project_id = int(key.split(":", 1)[1]) if key.startswith("project:") else None
    if not query and not keys:
        return _json({"status": "success", "health": knowledge_bridge.health(db, key)})
    data = knowledge_bridge.recall(db, key, user_id=int(user["id"]), project_id=project_id, query=query, keys=keys)
    if request.args.get("preview") in ("1", "true"):
        from types import SimpleNamespace

        data["prompt_block"] = knowledge_bridge.prompt_block(db, user, SimpleNamespace(project_id=project_id), query)
    return _json({"status": "success", **data})


@agent_bp.route("/api/agent/knowledge/health", methods=["GET"])
@login_required
def knowledge_health():
    from . import knowledge_bridge

    db = get_db()
    try:
        key = _lib_scope(db)
    except _Refused as exc:
        return _error(str(exc), exc.status)
    return _json({"status": "success", **knowledge_bridge.health(db, key)})
