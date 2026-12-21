"""File manager writes must survive name conflicts and metadata lookup failures."""
import inspect
import io
from unittest.mock import Mock

import pytest
from flask import session


@pytest.mark.parametrize("event,status", [
    ("conflict", 409), ("blocked", 400), ("commit_error", 500), ("lookup_error", 201), ("ok", 201)
])
def test_file_manager_publish(tmp_path, monkeypatch, event, status):
    from phonos_app.routes import api_files as routes

    dest = tmp_path / "uploads" / "report.txt"
    db = Mock()
    db.execute.return_value.fetchone.return_value = {"id": 2, "team_id": 1}
    if event == "commit_error":
        db.commit.side_effect = RuntimeError("commit failed")
    if event == "lookup_error":
        db.commit.side_effect = lambda: setattr(db.execute, "side_effect", RuntimeError("lookup failed"))

    def scan(path, *args):
        if event == "conflict":
            dest.write_bytes(b"earlier")
        return event != "blocked", "rejected"

    for key, value in {
        "get_db": lambda: db, "validate_file_creator_access": lambda *_: (True, ""),
        "get_safe_project_path": lambda *_: str(tmp_path),
        "get_user_storage_state": lambda *_: {"available": 4096},
        "scan_upload": scan, "track_event": Mock(),
    }.items():
        monkeypatch.setattr(routes, key, value)
    with routes.app.test_request_context("/api/files/upload", method="POST", data={
        "project_id": "1", "file": (io.BytesIO(b"new"), "report.txt")
    }):
        session["user_id"] = 1
        response = routes.app.make_response(inspect.unwrap(routes.upload_file_manager)())
        assert response.status_code == status, response.get_json()
    assert not list(dest.parent.glob("*.tmp"))
    if event in {"commit_error", "blocked"}:
        assert not dest.exists()
    else:
        assert dest.read_bytes() == (b"earlier" if event == "conflict" else b"new")


def test_storage_without_hard_links(tmp_path, monkeypatch):
    import errno
    from phonos_app.routes import api_files as routes

    source = tmp_path / "scanned"
    source.write_bytes(b"first")
    dest = tmp_path / "saved.txt"
    monkeypatch.setattr(routes.os, "link", Mock(side_effect=OSError(errno.ENOTSUP, "no links")))
    routes._publish_scanned_upload(source, dest)
    source.write_bytes(b"second")
    with pytest.raises(FileExistsError):
        routes._publish_scanned_upload(source, dest)
    assert dest.read_bytes() == b"first"


@pytest.mark.parametrize("bulk", [False, True])
def test_project_upload_conflict(tmp_path, monkeypatch, bulk):
    from phonos_app.routes import api_files as routes

    dest = tmp_path / "uploads" / "report.txt"
    db = Mock()
    db.execute.return_value.fetchone.return_value = {"id": 2, "team_id": 1}

    def scan(*args):
        dest.write_bytes(b"earlier")
        return True, ""

    for key, value in {
        "get_db": lambda: db, "validate_file_creator_access": lambda *_: (True, ""),
        "get_safe_project_path": lambda *_: str(tmp_path),
        "get_user_storage_state": lambda *_: {"available": 4096}, "scan_upload": scan,
    }.items():
        monkeypatch.setattr(routes, key, value)
    handler = routes.bulk_upload_project_files if bulk else routes.handle_project_files
    with routes.app.test_request_context("/api/projects/1/files", method="POST", data={
        "files" if bulk else "file": (io.BytesIO(b"new"), "report.txt")
    }):
        session["user_id"] = 1
        response = routes.app.make_response(inspect.unwrap(handler)(1))
        assert response.status_code == (400 if bulk else 409)
        assert "already exists" in response.get_data(as_text=True)
    assert dest.read_bytes() == b"earlier"
    assert not list(dest.parent.glob("*.tmp"))
