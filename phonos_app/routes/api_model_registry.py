"""Model registry API: cost estimate, app version.

``/api/available_models`` (api_files.py) serves the registry itself; this module adds
``GET|POST /api/models/<id>/estimate`` and ``GET /api/version``. Model metadata
(ui, hosted_by, retired, replacement) lives in ``production/config.py``.
"""
from __future__ import annotations

import json
import os

from flask import jsonify, request, session

from config import Config

from ..app import app, logger
from ..helpers import get_db, login_required


def get_app_version() -> str:
    """One version string: a VERSION file in the repo root wins, else phonos_app.__version__."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
    try:
        with open(os.path.join(root, 'VERSION'), encoding='utf-8') as fh:
            value = fh.read().strip()
            if value:
                return value
    except OSError:
        pass
    from .. import __version__
    return __version__


@app.context_processor
def inject_phonos_version():
    return {'phonos_version': get_app_version()}


@app.context_processor
def inject_model_helpers():
    """Jinja helpers for model pages."""
    def model_runs_at(model_id):
        model = Config.get_model_definition(model_id) or {}
        hosted = model.get('hosted_by') or Config.DEFAULT_HOSTED_BY
        return {'provider': hosted.get('provider', ''), 'region': hosted.get('region', '')}

    return {'model_runs_at': model_runs_at,
            'public_model_table': Config.public_model_table}


@app.route('/api/version', methods=['GET'])
def api_version():
    return jsonify({'version': get_app_version()})
