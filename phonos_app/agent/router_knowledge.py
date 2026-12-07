"""HTTP routes for interface preferences, the paper library, the research journal,
the evidence log and background runs.

Registered on the Copilot blueprint (``router.agent_bp``), so the same opt-in
gate, session login and CSRF rules apply.
"""

from __future__ import annotations

from flask import request, session

from ..helpers import get_db, login_required
from ..helpers.security import csrf_protect
from . import ui_prefs
from .router import _error, _json, agent_bp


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
