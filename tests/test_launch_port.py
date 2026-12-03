"""Launcher port handling: reuse a running Phonos, skip busy default ports, explain busy chosen ports."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from phonos_app import launcher  # noqa: E402


def _ports(monkeypatch, busy, phonos=None):
    monkeypatch.setattr(launcher, "_port_in_use", lambda port: port in busy)
    monkeypatch.setattr(launcher, "_running_phonos_url", lambda port: (phonos or {}).get(port))
    opened = []
    monkeypatch.setattr(launcher.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.delenv("PHONOS_NO_BROWSER", raising=False)
    return opened


def test_free_port_is_used(monkeypatch):
    _ports(monkeypatch, busy=set())
    assert launcher.resolve_launch_port(5041, explicit=False) == 5041


def test_running_phonos_is_opened_instead_of_started(monkeypatch, capsys):
    opened = _ports(monkeypatch, busy={5041}, phonos={5041: "http://127.0.0.1:5041"})
    assert launcher.resolve_launch_port(5041, explicit=False) is None
    assert opened == ["http://127.0.0.1:5041"]
    assert "already running" in capsys.readouterr().out


def test_running_phonos_respects_no_browser(monkeypatch):
    opened = _ports(monkeypatch, busy={5041}, phonos={5041: "http://127.0.0.1:5041"})
    assert launcher.resolve_launch_port(5041, explicit=True, no_browser=True) is None
    assert opened == []


def test_busy_default_port_moves_to_next_free(monkeypatch, capsys):
    _ports(monkeypatch, busy={5041, 5042})
    assert launcher.resolve_launch_port(5041, explicit=False, avoid=(5043,)) == 5044
    assert "using port 5044" in capsys.readouterr().err


def test_busy_chosen_port_fails_with_explanation(monkeypatch, capsys):
    _ports(monkeypatch, busy={8080})
    assert launcher.resolve_launch_port(8080, explicit=True) == -1
    assert "already used by another program" in capsys.readouterr().err


def test_restart_argv_waits_for_port():
    argv = launcher._restart_argv("production", 5041, launcher.Path("."), None)
    assert "--wait-for-port" in argv
    args = launcher.build_parser().parse_args(argv[argv.index("--mode"):])
    assert args.wait_for_port is True and args.port == 5041
