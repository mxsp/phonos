"""Tests for the notebook kernel console.

The Terminal panel is a console onto the notebook kernel (an execute_request
on the same kernel the cells use), not an OS shell in the container. These
tests cover the two pieces that are easy to get wrong:

- session validation (ownership, virtual runtimes, dead/missing sessions), and
- keeping console traffic out of the cell replay buffer, so a reload never
  replays shell history into an unrelated cell.

Run with:
    ENCRYPTION_KEY="a-secure-test-key-for-dev-use-32" pytest tests/test_notebook_console.py -v
"""
from __future__ import annotations

import os
import sys
import types
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
PRODUCTION_DIR = os.path.join(PROJECT_ROOT, 'production')
if PRODUCTION_DIR not in sys.path:
    sys.path.insert(0, PRODUCTION_DIR)

os.environ.setdefault('ENCRYPTION_KEY', 'a-secure-test-key-for-dev-use-32')


def _session(user_id=7, virtual=False):
    return types.SimpleNamespace(
        user_id=user_id,
        is_virtual=virtual,
        status='idle',
        container_ip='127.0.0.1',
        connection_info={'key': 'k'},
    )


class _FakeSocketIO:
    def __init__(self):
        self.events = []

    def emit(self, event, data, room=None, namespace=None):
        self.events.append({'event': event, 'data': data, 'room': room, 'namespace': namespace})


class _ConsoleTestBase(unittest.TestCase):
    def setUp(self):
        try:
            import phonos_app.socket_handlers_notebook as nb
        except Exception as e:  # pragma: no cover - environment dependent
            self.skipTest(f"socket_handlers_notebook not importable in this env: {e}")
        self.nb = nb
        self._saved_buffers = dict(nb._output_buffers)
        self._saved_console = dict(nb._console_msgs)
        nb._output_buffers.clear()
        nb._console_msgs.clear()

    def tearDown(self):
        self.nb._output_buffers.clear()
        self.nb._output_buffers.update(self._saved_buffers)
        self.nb._console_msgs.clear()
        self.nb._console_msgs.update(self._saved_console)


class ConsoleSessionValidationTests(_ConsoleTestBase):
    def test_missing_session_is_rejected(self):
        with patch.object(self.nb.kernel_manager, 'get_session', return_value=None):
            session, error = self.nb._resolve_console_session('missing', 7)
        self.assertIsNone(session)
        self.assertEqual(error, 'Session not active')

    def test_foreign_session_is_rejected(self):
        with patch.object(self.nb.kernel_manager, 'get_session', return_value=_session(user_id=99)):
            session, error = self.nb._resolve_console_session('sid', 7)
        self.assertIsNone(session)
        self.assertEqual(error, 'Session not active')

    def test_virtual_runtime_is_rejected_with_a_clear_message(self):
        with patch.object(self.nb.kernel_manager, 'get_session', return_value=_session(virtual=True)):
            session, error = self.nb._resolve_console_session('sid', 7)
        self.assertIsNone(session)
        self.assertIn('lightweight runtime', error)

    def test_owned_container_session_is_accepted(self):
        live = _session(user_id=7)
        with patch.object(self.nb.kernel_manager, 'get_session', return_value=live):
            session, error = self.nb._resolve_console_session('sid', 7)
        self.assertIs(session, live)
        self.assertIsNone(error)

    def test_lookup_failure_is_treated_as_missing(self):
        with patch.object(self.nb.kernel_manager, 'get_session', side_effect=RuntimeError('boom')):
            session, error = self.nb._resolve_console_session('sid', 7)
        self.assertIsNone(session)
        self.assertEqual(error, 'Session not active')


class ConsoleBufferTests(_ConsoleTestBase):
    def test_console_output_is_not_buffered_for_replay(self):
        sio = _FakeSocketIO()
        self.nb._console_msgs['m-console'] = self.nb.time.time()

        self.nb._emit_and_buffer(
            sio, 'notebook:output',
            {'msg_id': 'm-console', 'output_type': 'stream', 'text': 'x'},
            room='notebook:sess', session_id='sess')

        self.assertEqual(len(sio.events), 1)
        self.assertNotIn('sess', self.nb._output_buffers)
        # Tagged so the client can route late output to the console.
        self.assertTrue(sio.events[0]['data'].get('console_run'))

    def test_cell_output_is_buffered(self):
        sio = _FakeSocketIO()

        self.nb._emit_and_buffer(
            sio, 'notebook:output',
            {'msg_id': 'm-cell', 'cell_id': 'cell-1', 'output_type': 'stream', 'text': 'x'},
            room='notebook:sess', session_id='sess')

        self.assertEqual(len(sio.events), 1)
        self.assertEqual(len(self.nb._output_buffers['sess']), 1)
        self.assertFalse(sio.events[0]['data'].get('console_run'))

    def test_console_marker_survives_the_reply(self):
        """Late output (a background thread printing) must stay identifiable."""
        sio = _FakeSocketIO()
        msg_id = 'm-console'
        self.nb._console_msgs[msg_id] = self.nb.time.time()

        self.nb._handle_execute_reply(sio, 'sess', 'notebook:sess', msg_id, 'ok', 3)

        self.assertIn(msg_id, self.nb._console_msgs)
        self.assertNotIn('sess', self.nb._output_buffers)
        self.assertEqual(sio.events[-1]['event'], 'notebook:execute_reply')

        # Output that arrives after the reply is still console traffic.
        self.nb._emit_and_buffer(
            sio, 'notebook:output',
            {'msg_id': msg_id, 'output_type': 'stream', 'text': 'late'},
            room='notebook:sess', session_id='sess')
        self.assertNotIn('sess', self.nb._output_buffers)
        self.assertTrue(sio.events[-1]['data'].get('console_run'))

    def test_console_registry_is_bounded(self):
        limit = self.nb._MAX_CONSOLE_MSGS
        now = self.nb.time.time()
        for i in range(limit + 20):
            self.nb._console_msgs[f'm{i}'] = now
            self.nb._prune_console_msgs(now)
        self.assertEqual(len(self.nb._console_msgs), limit)
        self.assertNotIn('m0', self.nb._console_msgs)
        self.assertIn(f'm{limit + 19}', self.nb._console_msgs)

    def test_expired_console_markers_are_pruned(self):
        now = self.nb.time.time()
        self.nb._console_msgs['old'] = now - self.nb._CONSOLE_MSG_TTL - 1
        self.nb._console_msgs['fresh'] = now
        # A marker written by an older build had no timestamp; it must not live
        # forever either.
        self.nb._console_msgs['legacy'] = 'sid'

        self.nb._prune_console_msgs(now)

        self.assertNotIn('old', self.nb._console_msgs)
        self.assertNotIn('legacy', self.nb._console_msgs)
        self.assertIn('fresh', self.nb._console_msgs)


if __name__ == '__main__':
    unittest.main()
