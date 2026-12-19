import sqlite3

from phonos_app.routes.api_admin import _collect_external_worker_summary


def test_terminal_jobs_are_excluded_from_active_queue_counts():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE jobs (id INTEGER PRIMARY KEY, status TEXT);
        CREATE TABLE external_job_queue (id INTEGER PRIMARY KEY, job_id INTEGER, status TEXT);
        INSERT INTO jobs VALUES (1, 'failed'), (2, 'completed'), (3, 'cancelled'), (4, 'processing');
        INSERT INTO external_job_queue (job_id, status) VALUES
            (1, 'processing'), (2, 'assigned'), (3, 'pending'), (4, 'processing'),
            (5, 'pending'), (6, 'failed');
        PRAGMA query_only = ON;
    """)
    _, counts = _collect_external_worker_summary(db)
    assert counts == {
        "pending": 1, "assigned": 0, "processing": 1,
        "completed": 1, "failed": 2, "cancelled": 1,
    }
    db.close()
