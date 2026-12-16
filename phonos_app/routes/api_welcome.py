"""First-login welcome wizard: state, research profile, complete/skip."""

from flask import jsonify, request, session

from ..app import app, logger
from ..helpers import login_required
from ..helpers.security import csrf_protect
from ..helpers import welcome_profile as wp


@app.route('/api/welcome/state', methods=['GET'])
@login_required
def api_welcome_state():
    user_id = session['user_id']
    try:
        return jsonify({
            'success': True,
            'show': wp.should_show(user_id),
            'profile': wp.get_profile(user_id),
            'roles': list(wp.ROLES),
        })
    except Exception as exc:  # noqa: BLE001 - the wizard must never block the dashboard
        logger.warning('welcome state failed: %s', exc)
        return jsonify({'success': False, 'show': False, 'profile': None}), 200


@app.route('/api/welcome/profile', methods=['POST'])
@login_required
@csrf_protect
def api_welcome_profile():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'Expected a JSON object.'}), 400
    try:
        profile = wp.save_profile(session['user_id'], data)
    except Exception as exc:  # noqa: BLE001
        logger.error('welcome profile save failed: %s', exc)
        return jsonify({'success': False, 'error': 'Could not save the profile.'}), 500
    return jsonify({'success': True, 'profile': profile})


@app.route('/api/welcome/complete', methods=['POST'])
@login_required
@csrf_protect
def api_welcome_complete():
    wp.complete(session['user_id'])
    return jsonify({'success': True})


@app.route('/api/welcome/skip', methods=['POST'])
@login_required
@csrf_protect
def api_welcome_skip():
    wp.skip(session['user_id'])
    return jsonify({'success': True})
