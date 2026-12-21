"""Phonos Pandora — an in-app assistant with a typed, context-aware tool catalog.

The package is deliberately self-contained: it uses the existing Flask app,
session authentication and database helpers, and it adds only its own tables
(``phonos_agent_*``).  Nothing in the core application imports from here, so
the assistant can be disabled by not registering :func:`register_agent_routes`.
"""

from __future__ import annotations

__all__ = ["register_agent_routes"]


def _unbuffer_sse(app) -> None:
    """Send Pandora's SSE events immediately.

    eventlet's WSGI server batches response writes until 4 KB.  A turn that waits
    for the user's approval would then never show the approval card.  eventlet
    reads a per-request override from the *server's* environ (Flask hands views a
    copy), so it is set here, at the WSGI layer, for the chat stream only.
    """
    inner = app.wsgi_app

    def wsgi(environ, start_response):
        path = environ.get("PATH_INFO") or ""
        if path.startswith("/api/agent/chats/") and path.endswith("/messages"):
            environ["eventlet.minimum_write_chunk_size"] = 0
        return inner(environ, start_response)

    app.wsgi_app = wsgi


def register_agent_routes(app):
    """Register the assistant blueprint and its page on ``app``."""
    from .router import agent_bp
    from . import router_extra  # noqa: F401 - registers artifact, graph and connection routes
    from . import router_knowledge  # noqa: F401 - interface prefs, library, journal, evidence, runs
    from . import router_evolve  # noqa: F401 - AutoEvolve and the graph change log
    from . import router_setup  # noqa: F401 - first-time setup dialog
    from . import router_dbkeys  # noqa: F401 - API keys of the scientific databases
    from . import router_voice  # noqa: F401 - registers local speech-in / speech-out routes
    from . import router_models  # noqa: F401 - model route check, key → endpoint

    if "agent" not in app.blueprints:
        app.register_blueprint(agent_bp)
        _unbuffer_sse(app)

        @app.context_processor
        def _copilot_nav():  # noqa: ANN202
            """``copilot_nav()`` in templates: 'on', 'setup' (admin, still off) or ''."""
            def copilot_nav() -> str:
                from flask import session

                from .settings import copilot_enabled, copilot_ui_visible

                if not copilot_ui_visible():
                    return ""  # hidden from the UI for now
                try:
                    if copilot_enabled():
                        return "on"
                except Exception:  # noqa: BLE001
                    return ""
                return "setup" if session.get("is_admin") else ""
            return {"copilot_nav": copilot_nav}
    return agent_bp
