"""Small helpers that keep long assistant waits from freezing the server.

Phonos serves Socket.IO with eventlet *without* monkey-patching.  A plain
``time.sleep`` or a blocking Docker read inside a request would then stall every
other request of that worker.  Waits go through :func:`pause`, and blocking work
that may take seconds goes through :func:`offload`, which runs it in an OS
thread pool under eventlet and inline otherwise.
"""

from __future__ import annotations

import threading
import time


def _eventlet_mode() -> bool:
    try:
        from ..app import socketio

        return getattr(socketio, "async_mode", "") == "eventlet"
    except Exception:  # noqa: BLE001
        return False


def pause(seconds: float) -> None:
    """Sleep cooperatively (eventlet) or normally (threading / tests)."""
    seconds = max(0.0, float(seconds))
    if _eventlet_mode() and threading.current_thread() is threading.main_thread():
        try:
            import eventlet

            eventlet.sleep(seconds)
            return
        except ImportError:  # pragma: no cover - eventlet mode implies eventlet
            pass
    time.sleep(seconds)


def offload(fn, *args, **kwargs):
    """Run blocking I/O off the eventlet hub; call it directly elsewhere or from OS worker threads."""
    if _eventlet_mode() and threading.current_thread() is threading.main_thread():
        try:
            from eventlet import tpool

            return tpool.execute(fn, *args, **kwargs)
        except ImportError:  # pragma: no cover
            pass
    return fn(*args, **kwargs)
