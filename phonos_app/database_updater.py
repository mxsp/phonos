"""Listens for job status updates on Redis and updates the application database."""
from __future__ import annotations

import os
import threading

from .app import logger
from .helpers.listeners import listen_for_job_updates
from .housekeeper import start_timeout_monitor


def _listener_entrypoint() -> None:
    """Adapter that runs the shared listener logic in a background thread."""
    logger.info("Job update listener thread started; delegating to helpers.listeners.listen_for_job_updates().")
    try:
        listen_for_job_updates()
    except Exception:  # pragma: no cover - defensive safeguard for background thread
        logger.exception("Job update listener encountered an unexpected error and will exit.")


def start_job_update_listener() -> None:
    """Start the Redis job update listener if it is not already running."""
    if os.environ.get("FLASK_ENV") == "development" and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
        # In debug mode with the reloader, this function runs twice.
        # Only start the listener in the primary process.
        return

    # Reopen remote links and FyreFly Cloud forwarders synchronously BEFORE startup_recovery
    # resubmits interrupted FyreFly Cloud jobs so local forwarder ports (47100..47999) are bound
    # before any recovered job thread probes or POSTs to them.
    try:
        from .app import app as _app
        from .helpers import fyrefly_cloud_client, remote_links
        from .helpers.database import get_db

        with _app.app_context():
            db = get_db()
            try:
                remote_links.ensure(db)
            except Exception:  # pragma: no cover - never block startup
                logger.exception("Startup initialization of remote links failed.")
            try:
                fyrefly_cloud_client.ensure_forwarders(db)
            except Exception:  # pragma: no cover - never block startup
                logger.exception("Startup initialization of FyreFly Cloud forwarders failed.")
    except Exception:  # pragma: no cover - never block startup
        logger.exception("Startup initialization of links / forwarders failed.")

    # Work the previous server process left half done (in-process model jobs, Pandora background runs)
    # can never finish now: mark it failed / interrupted before anything new starts.
    try:
        from .app import app as _app
        from .helpers.startup_recovery import recover_interrupted_work

        recover_interrupted_work(_app)
    except Exception:  # pragma: no cover - never block startup
        logger.exception("Startup recovery of interrupted work failed.")

    thread = threading.Thread(target=_listener_entrypoint, daemon=True, name="JobUpdateListener")
    thread.start()
    logger.info("Job update listener background thread has been started.")

    # Start housekeeping (timeouts)
    start_timeout_monitor()

    # Containers: Docker starts none of Phonos' containers by itself. Now that Phonos is starting, start the
    # ones in autostart (and nothing else), fix unsafe old containers, then watch host memory.
    try:
        from .app import app
        from .helpers import autostart

        if autostart.start_in_background(app):
            logger.info("Container autostart and memory guard started.")
    except Exception:  # pragma: no cover - never block startup
        logger.exception("Container autostart / memory guard could not start.")
