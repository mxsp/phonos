"""Storage for the assistant: additive tables, rows and small helpers.

All tables are prefixed ``phonos_agent_`` and are created lazily on first use.
The rest of Phonos never reads them, so a deployment without the assistant
behaves exactly as before.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable

from ..app import app
from ..helpers.database import (
    PostgreSQLConnection,
    SQLiteCompatConnection,
    _get_raw_connection,
    _use_sqlite,
    get_db,
)

_LOCK = threading.Lock()
_READY: set[str] = set()


def _is_sqlite() -> bool:
    if app.config.get("TESTING") and app.config.get("DATABASE_FILE"):
        return True
    return str(app.config.get("DATABASE_URL") or "").startswith("sqlite")


def _id_column() -> str:
    # PostgreSQL uses SERIAL; SQLite needs INTEGER PRIMARY KEY AUTOINCREMENT.
    return "INTEGER PRIMARY KEY AUTOINCREMENT" if _is_sqlite() else "SERIAL PRIMARY KEY"


def _schema_key() -> str:
    return "|".join(
        str(part)
        for part in (
            app.config.get("DATABASE_URL"),
            app.config.get("DATABASE_FILE"),
        )
    )


def ensure_schema(db=None) -> None:
    """Create the assistant tables once per process and database."""
    key = _schema_key()
    if key in _READY:
        return
    with _LOCK:
        if key in _READY:
            return
        conn = db or get_db()
        pk = _id_column()
        statements = [
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_chats (
                id {pk},
                user_id INTEGER NOT NULL,
                title TEXT,
                provider TEXT,
                model TEXT,
                write_mode INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_message_at TIMESTAMP,
                deleted_at TIMESTAMP
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_messages (
                id {pk},
                chat_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT,
                tool_calls TEXT,
                tool_call_id TEXT,
                name TEXT,
                model TEXT,
                usage TEXT,
                interrupted INTEGER NOT NULL DEFAULT 0,
                hidden_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS phonos_agent_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT,
                updated_by INTEGER,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            # Cowork additions: persistent memory notes, the reversible change
            # log of workspace writes, and per-chat preferences (permission mode,
            # thinking effort, endpoint profile, plan).
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_notes (
                id {pk},
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                content TEXT,
                tags TEXT,
                pinned INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_changes (
                id {pk},
                user_id INTEGER NOT NULL,
                chat_id INTEGER,
                tool TEXT,
                path TEXT NOT NULL,
                before_exists INTEGER NOT NULL DEFAULT 0,
                before_text TEXT,
                after_exists INTEGER NOT NULL DEFAULT 1,
                after_text TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                reverted_at TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS phonos_agent_chat_prefs (
                chat_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                prefs TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            # Artifacts: versioned documents, tables, figures and code the
            # assistant produces in a chat (each version is its own row).
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_artifacts (
                id {pk},
                uid TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                user_id INTEGER NOT NULL,
                chat_id INTEGER,
                project_id INTEGER,
                kind TEXT NOT NULL,
                title TEXT,
                language TEXT,
                content TEXT,
                size INTEGER NOT NULL DEFAULT 0,
                note TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                deleted_at TIMESTAMP
            )
            """,
            # Knowledge graph (built-in backend): a property graph per scope
            # ("project:<id>" or "user:<id>").
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_graph_nodes (
                id {pk},
                scope_key TEXT NOT NULL,
                node_key TEXT NOT NULL,
                label TEXT NOT NULL,
                name TEXT,
                props TEXT,
                source TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_graph_edges (
                id {pk},
                scope_key TEXT NOT NULL,
                src_key TEXT NOT NULL,
                dst_key TEXT NOT NULL,
                rel TEXT NOT NULL,
                props TEXT,
                source TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_phonos_agent_artifacts_uid "
            "ON phonos_agent_artifacts(uid, version)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_artifacts_chat "
            "ON phonos_agent_artifacts(chat_id, id)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_phonos_agent_graph_nodes_key "
            "ON phonos_agent_graph_nodes(scope_key, node_key)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_phonos_agent_graph_edges_key "
            "ON phonos_agent_graph_edges(scope_key, src_key, dst_key, rel)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_graph_edges_dst "
            "ON phonos_agent_graph_edges(scope_key, dst_key)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_notes_user "
            "ON phonos_agent_notes(user_id, updated_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_changes_user "
            "ON phonos_agent_changes(user_id, id DESC)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_chats_user "
            "ON phonos_agent_chats(user_id, last_message_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_messages_chat "
            "ON phonos_agent_messages(chat_id, id)",
        ]
        for statement in statements:
            conn.execute(statement)
        conn.commit()
        # Additive columns for project-scoped Pandora (chats and changes belong to a project).
        for table, column in (("phonos_agent_chats", "project_id"), ("phonos_agent_changes", "project_id")):
            _add_column(conn, table, column, "INTEGER")
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_phonos_agent_chats_project "
                         "ON phonos_agent_chats(project_id, last_message_at DESC)")
            conn.commit()
        except Exception:  # noqa: BLE001
            conn.rollback()
        apply_migrations(conn)
        _READY.add(key)


# ---------------------------------------------------------------------------
# Versioned migrations
# ---------------------------------------------------------------------------
# The tables above are the original schema (created idempotently).  Everything
# added later is a numbered migration: applied once, in order, recorded in
# ``phonos_agent_schema_version``.  Statements stay idempotent (IF NOT EXISTS)
# so two workers racing on the first request cannot break each other.
def _migrations() -> list[tuple[int, str, list[str]]]:
    pk = _id_column()
    sqlite = _is_sqlite()
    text_search = (
        # SQLite: an FTS5 index over paper passages (BM25 ranking built in).
        ["CREATE VIRTUAL TABLE IF NOT EXISTS phonos_agent_paper_fts USING fts5("
         "text, section, chunk_id UNINDEXED, paper_id UNINDEXED, scope_key UNINDEXED, "
         "tokenize = 'porter unicode61')"]
        if sqlite else
        # PostgreSQL: a GIN index on the passage text's tsvector.
        ["CREATE INDEX IF NOT EXISTS idx_phonos_agent_paper_chunks_tsv ON phonos_agent_paper_chunks "
         "USING GIN (to_tsvector('english', coalesce(section, '') || ' ' || coalesce(text, '')))"]
    )
    return [
        (1, "user interface preferences", [
            """
            CREATE TABLE IF NOT EXISTS phonos_agent_user_prefs (
                user_id INTEGER PRIMARY KEY,
                prefs TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
        ]),
        (2, "paper library", [
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_papers (
                id {pk},
                scope_key TEXT NOT NULL,
                paper_key TEXT NOT NULL,
                source TEXT,
                external_id TEXT,
                doi TEXT,
                title TEXT NOT NULL,
                authors TEXT,
                year INTEGER,
                venue TEXT,
                abstract TEXT,
                url TEXT,
                pdf_url TEXT,
                full_text INTEGER NOT NULL DEFAULT 0,
                chars INTEGER NOT NULL DEFAULT 0,
                chunks INTEGER NOT NULL DEFAULT 0,
                tags TEXT,
                notes TEXT,
                meta TEXT,
                added_by INTEGER,
                chat_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_paper_chunks (
                id {pk},
                paper_id INTEGER NOT NULL,
                scope_key TEXT NOT NULL,
                seq INTEGER NOT NULL,
                section TEXT,
                page INTEGER,
                text TEXT NOT NULL,
                embedding TEXT
            )
            """,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_phonos_agent_papers_key ON phonos_agent_papers(scope_key, paper_key)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_paper_chunks_paper ON phonos_agent_paper_chunks(paper_id, seq)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_paper_chunks_scope ON phonos_agent_paper_chunks(scope_key)",
        ] + text_search),
        (3, "research journal and evidence log", [
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_journal (
                id {pk},
                scope_key TEXT NOT NULL,
                user_id INTEGER,
                chat_id INTEGER,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT,
                status TEXT,
                tags TEXT,
                refs TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_evidence (
                id {pk},
                scope_key TEXT NOT NULL,
                user_id INTEGER,
                chat_id INTEGER,
                claim TEXT NOT NULL,
                stance TEXT NOT NULL DEFAULT 'supports',
                source_type TEXT NOT NULL,
                source_ref TEXT NOT NULL,
                quote TEXT,
                confidence REAL,
                note TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_journal_scope ON phonos_agent_journal(scope_key, id DESC)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_evidence_scope ON phonos_agent_evidence(scope_key, id DESC)",
        ]),
        (4, "graph provenance and aliases", [
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_graph_aliases (
                id {pk},
                scope_key TEXT NOT NULL,
                alias TEXT NOT NULL,
                node_key TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_phonos_agent_graph_aliases_key "
            "ON phonos_agent_graph_aliases(scope_key, alias)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_graph_nodes_label "
            "ON phonos_agent_graph_nodes(scope_key, label)",
        ]),
        (5, "background runs and history summaries", [
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_runs (
                id {pk},
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                prompt TEXT,
                events TEXT,
                event_count INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                finished_at TIMESTAMP
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_runs_chat ON phonos_agent_runs(chat_id, id DESC)",
        ]),
        (6, "messages queued while an answer is running", [
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_queue (
                id {pk},
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                prompt TEXT NOT NULL,
                context TEXT,
                extras TEXT,
                priority INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_queue_chat ON phonos_agent_queue(chat_id, id)",
        ]),
        (7, "session agent graph", [
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_session_graph_nodes (
                id {pk},
                chat_id INTEGER NOT NULL,
                node_key TEXT NOT NULL,
                kind TEXT NOT NULL,
                label TEXT NOT NULL,
                subtitle TEXT,
                status TEXT NOT NULL DEFAULT 'done',
                turn_index INTEGER NOT NULL DEFAULT 0,
                parent_key TEXT,
                data TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chat_id, node_key)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_session_graph_edges (
                id {pk},
                chat_id INTEGER NOT NULL,
                edge_key TEXT NOT NULL,
                source_key TEXT NOT NULL,
                target_key TEXT NOT NULL,
                relation TEXT NOT NULL,
                label TEXT,
                data TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chat_id, edge_key)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_sg_nodes_chat ON phonos_agent_session_graph_nodes(chat_id, id)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_sg_edges_chat ON phonos_agent_session_graph_edges(chat_id, id)",
        ]),
        (8, "memory notes per project", []),
        (9, "harness lessons (harness2-style improvement harness)", [
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_lessons (
                id {pk},
                scope_key TEXT NOT NULL,
                cue_key TEXT NOT NULL,
                cue TEXT NOT NULL,
                lesson TEXT NOT NULL,
                evidence TEXT,
                confidence TEXT NOT NULL DEFAULT 'low',
                hits INTEGER NOT NULL DEFAULT 1,
                shown INTEGER NOT NULL DEFAULT 0,
                source TEXT,
                model TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(scope_key, cue_key)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_lessons_scope "
            "ON phonos_agent_lessons(scope_key, hits DESC, updated_at DESC)",
        ]),
        (10, "scientific teams, blackboard, candidate ledger, hypothesis tree and campaigns", [
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_team_leads (
                id {pk},
                lead_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                scope_key TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                codename TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'idle',
                staging_dir TEXT NOT NULL,
                charter TEXT,
                messages TEXT,
                summary TEXT,
                artifacts TEXT,
                usage TEXT,
                jobs_used INTEGER NOT NULL DEFAULT 0,
                max_jobs INTEGER NOT NULL DEFAULT 6,
                steps_used INTEGER NOT NULL DEFAULT 0,
                children_spawned INTEGER NOT NULL DEFAULT 0,
                model TEXT,
                endpoint TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chat_id, lead_id)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_blackboard (
                id {pk},
                scope_key TEXT NOT NULL,
                chat_id INTEGER,
                author_id TEXT NOT NULL,
                author_role TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'finding',
                priority TEXT NOT NULL DEFAULT 'normal',
                title TEXT NOT NULL,
                body TEXT,
                refs TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_ledger (
                id {pk},
                scope_key TEXT NOT NULL,
                chat_id INTEGER,
                entry_key TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'candidate',
                name TEXT NOT NULL,
                identifier TEXT,
                parent_ref TEXT,
                generation INTEGER NOT NULL DEFAULT 1,
                stage TEXT,
                metrics TEXT,
                job_ids TEXT,
                evidence_tier TEXT NOT NULL DEFAULT 'L4',
                status TEXT NOT NULL DEFAULT 'active',
                rejection_reason TEXT,
                notes TEXT,
                author TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(scope_key, entry_key)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_hypotheses (
                id {pk},
                scope_key TEXT NOT NULL,
                chat_id INTEGER,
                node_key TEXT NOT NULL,
                parent_key TEXT,
                title TEXT NOT NULL,
                hypothesis TEXT,
                kill_criterion TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                confidence REAL,
                evidence_tier TEXT NOT NULL DEFAULT 'L5',
                evidence_refs TEXT,
                compute_jobs INTEGER NOT NULL DEFAULT 0,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(scope_key, node_key)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_campaigns (
                id {pk},
                campaign_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                scope_key TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                goal TEXT,
                playbook TEXT,
                phase TEXT NOT NULL DEFAULT 'discovery',
                status TEXT NOT NULL DEFAULT 'active',
                wait_job_ids TEXT,
                wake_policy TEXT,
                wake_prompt TEXT,
                milestones TEXT,
                budget TEXT,
                spent TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chat_id, campaign_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_team_leads_chat ON phonos_agent_team_leads(chat_id, updated_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_blackboard_scope ON phonos_agent_blackboard(scope_key, id DESC)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_ledger_scope ON phonos_agent_ledger(scope_key, status, updated_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_hypotheses_scope ON phonos_agent_hypotheses(scope_key, status, id DESC)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_campaigns_status ON phonos_agent_campaigns(status, updated_at DESC)",
        ]),
        (11, "parallel subgoal worktrees for independent orchestration trees", [
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_worktrees (
                id {pk},
                goal_id TEXT NOT NULL,
                worktree_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                scope_key TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                title TEXT,
                role TEXT NOT NULL,
                task TEXT,
                staging_dir TEXT NOT NULL,
                tier TEXT,
                status TEXT NOT NULL DEFAULT 'created',
                lead_id TEXT,
                model TEXT,
                summary TEXT,
                files TEXT,
                files_sha TEXT,
                merged_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chat_id, worktree_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_worktrees_goal "
            "ON phonos_agent_worktrees(chat_id, goal_id, id)",
        ]),
        (12, "simulation runs, batches, manifests and trajectory provenance", [
            f"""
            CREATE TABLE IF NOT EXISTS phonos_agent_simulations (
                id {pk},
                simulation_id TEXT NOT NULL,
                batch_id TEXT,
                chat_id INTEGER,
                scope_key TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                engine TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'prepared',
                title TEXT,
                input_path TEXT,
                work_dir TEXT,
                params TEXT,
                manifest TEXT,
                validation TEXT,
                command TEXT,
                result TEXT,
                metrics TEXT,
                error TEXT,
                artifacts TEXT,
                started_at TIMESTAMP,
                finished_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(scope_key, simulation_id)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_simulations_scope "
            "ON phonos_agent_simulations(scope_key, updated_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_phonos_agent_simulations_batch "
            "ON phonos_agent_simulations(scope_key, batch_id)",
        ]),
        (13, "turn identity and action receipts", [
            f"""CREATE TABLE IF NOT EXISTS phonos_agent_actions (
                id {pk}, run_id INTEGER NOT NULL, input_id INTEGER NOT NULL,
                step INTEGER NOT NULL, tool TEXT NOT NULL, action_key TEXT UNIQUE,
                state TEXT NOT NULL, message_id INTEGER, duration_ms INTEGER,
                refs TEXT, error_kind TEXT, started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                finished_at TIMESTAMP
            )""",
            "CREATE INDEX IF NOT EXISTS idx_agent_actions_run ON phonos_agent_actions(run_id, id)",
            "CREATE INDEX IF NOT EXISTS idx_agent_actions_input ON phonos_agent_actions(input_id, state)",
        ]),
        (14, "living project graph (change log, heat) and AutoEvolve", [
            # Every write to the knowledge graph, append-only: what changed, by which source and chat.
            f"""CREATE TABLE IF NOT EXISTS phonos_agent_graph_log (
                id {pk}, scope_key TEXT NOT NULL, op TEXT NOT NULL, item TEXT NOT NULL,
                node_key TEXT, src_key TEXT, dst_key TEXT, rel TEXT, label TEXT, name TEXT,
                before_props TEXT, after_props TEXT, source TEXT, chat_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            "CREATE INDEX IF NOT EXISTS idx_agent_graph_log_scope ON phonos_agent_graph_log(scope_key, id)",
            "CREATE INDEX IF NOT EXISTS idx_agent_graph_log_node ON phonos_agent_graph_log(scope_key, node_key)",
            # One row per project: the AutoEvolve level, its budgets and the scheduler's lease.
            f"""CREATE TABLE IF NOT EXISTS phonos_agent_evolve (
                id {pk}, project_id INTEGER NOT NULL UNIQUE, scope_key TEXT NOT NULL,
                level TEXT NOT NULL DEFAULT 'off', settings TEXT, owner_user_id INTEGER, chat_id INTEGER,
                status TEXT NOT NULL DEFAULT 'idle', paused INTEGER NOT NULL DEFAULT 0,
                lease_owner TEXT, lease_until TEXT, run_id INTEGER, episode INTEGER NOT NULL DEFAULT 0,
                episode_started_at TEXT, last_episode_at TEXT, next_episode_at TEXT,
                last_watch_at TEXT, last_digest_at TEXT, last_sweep_at TEXT,
                day TEXT, episodes_today INTEGER NOT NULL DEFAULT 0, tokens_today INTEGER NOT NULL DEFAULT 0,
                fail_streak INTEGER NOT NULL DEFAULT 0, last_error TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            # What AutoEvolve did (the live ticker and activity feed of the AutoEvolve tab).
            f"""CREATE TABLE IF NOT EXISTS phonos_agent_evolve_events (
                id {pk}, project_id INTEGER NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
                body TEXT, refs TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            "CREATE INDEX IF NOT EXISTS idx_agent_evolve_events ON phonos_agent_evolve_events(project_id, id)",
            # Things AutoEvolve found that wait for a person (accept / reject).
            f"""CREATE TABLE IF NOT EXISTS phonos_agent_evolve_proposals (
                id {pk}, project_id INTEGER NOT NULL, scope_key TEXT NOT NULL, kind TEXT NOT NULL,
                dedupe_key TEXT NOT NULL, title TEXT NOT NULL, body TEXT, node_key TEXT, payload TEXT,
                origin TEXT NOT NULL DEFAULT 'watch', status TEXT NOT NULL DEFAULT 'open',
                decided_by INTEGER, decided_at TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(project_id, dedupe_key)
            )""",
            "CREATE INDEX IF NOT EXISTS idx_agent_evolve_proposals ON phonos_agent_evolve_proposals(project_id, status, id)",
        ]),
    ]


# Columns added by migrations to the original tables: (version, table, column, type).
_MIGRATION_COLUMNS = [
    (14, "phonos_agent_graph_nodes", "first_source", "TEXT"),
    (14, "phonos_agent_graph_nodes", "last_touched_at", "TIMESTAMP"),
    (14, "phonos_agent_graph_nodes", "touch_count", "INTEGER DEFAULT 0"),
    (14, "phonos_agent_graph_edges", "first_source", "TEXT"),
    (14, "phonos_agent_graph_edges", "updated_at", "TIMESTAMP"),
    (13, "phonos_agent_runs", "input_id", "INTEGER"),
    (13, "phonos_agent_runs", "stats", "TEXT"),
    (13, "phonos_agent_runs", "control", "TEXT"),
    (13, "phonos_agent_lessons", "history", "TEXT"),
    (13, "phonos_agent_lessons", "conflicts", "INTEGER DEFAULT 0"),
    (4, "phonos_agent_graph_edges", "confidence", "REAL"),
    (4, "phonos_agent_graph_edges", "evidence", "TEXT"),
    (4, "phonos_agent_graph_edges", "chat_id", "INTEGER"),
    (4, "phonos_agent_graph_nodes", "chat_id", "INTEGER"),
    (5, "phonos_agent_chat_prefs", "summary", "TEXT"),
    (8, "phonos_agent_notes", "project_id", "INTEGER"),
    (8, "phonos_agent_notes", "everywhere", "INTEGER"),
]

SCHEMA_VERSION = 14


def schema_version(conn) -> int:
    try:
        row = conn.execute("SELECT MAX(version) AS v FROM phonos_agent_schema_version").fetchone()
        return int((as_dict(row) or {}).get("v") or 0)
    except Exception:  # noqa: BLE001
        conn.rollback()
        return 0


def apply_migrations(conn) -> list[int]:
    """Apply pending migrations in order; returns the versions applied now."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS phonos_agent_schema_version ("
        "version INTEGER PRIMARY KEY, name TEXT, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    conn.commit()
    current = schema_version(conn)
    applied: list[int] = []
    for version, name, statements in _migrations():
        if version <= current:
            continue
        try:
            for statement in statements:
                conn.execute(statement)
            conn.commit()
        except Exception:  # noqa: BLE001 - e.g. SQLite without FTS5: keep the rest usable
            conn.rollback()
            if not _retry_without_fts(conn, statements):
                raise
        for v, table, column, kind in _MIGRATION_COLUMNS:
            if v == version:
                _add_column(conn, table, column, kind)
        try:
            conn.execute("INSERT INTO phonos_agent_schema_version (version, name) VALUES (%s, %s)", (version, name))
            conn.commit()
        except Exception:  # noqa: BLE001 - another worker recorded it first
            conn.rollback()
        applied.append(version)
    return applied


def _retry_without_fts(conn, statements: list[str]) -> bool:
    """Run a migration again without its FTS5 statement (SQLite built without FTS5)."""
    rest = [s for s in statements if "fts5" not in s.lower()]
    if len(rest) == len(statements):
        return False
    for statement in rest:
        conn.execute(statement)
    conn.commit()
    return True


def has_fts(conn) -> bool:
    """Whether the SQLite FTS5 passage index exists (always False on PostgreSQL)."""
    if not _is_sqlite():
        return False
    try:
        conn.execute("SELECT 1 FROM phonos_agent_paper_fts LIMIT 1").fetchone()
        return True
    except Exception:  # noqa: BLE001
        conn.rollback()
        return False


def is_sqlite() -> bool:
    return _is_sqlite()


def _has_column(conn, table: str, column: str) -> bool:
    try:
        if _is_sqlite():
            rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
            return any((dict(row).get("name") if not isinstance(row, tuple) else row[1]) == column for row in rows)
        row = conn.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name = %s AND column_name = %s",
            (table, column),
        ).fetchone()
        return row is not None
    except Exception:  # noqa: BLE001
        conn.rollback()
        return False


def _add_column(conn, table: str, column: str, kind: str) -> None:
    if _has_column(conn, table, column):
        return
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        conn.commit()
    except Exception:  # noqa: BLE001 - another worker may have added it first
        conn.rollback()


def as_dict(row) -> dict | None:
    """Normalise a sqlite.Row / psycopg2 RealDictRow into a plain dict."""
    if row is None:
        return None
    try:
        return dict(row)
    except Exception:  # pragma: no cover - defensive
        return None


def as_dicts(rows: Iterable[Any] | None) -> list[dict]:
    out: list[dict] = []
    for row in rows or []:
        item = as_dict(row)
        if item is not None:
            out.append(item)
    return out


def jsonable(value: Any) -> Any:
    """Make database values safe for JSON without leaking bytes or Decimals."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")[:4096]
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


def clamp(value: Any, default: int = 25, maximum: int = 100) -> int:
    try:
        return max(1, min(int(value), maximum))
    except (TypeError, ValueError):
        return default


def as_json(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return json.dumps(jsonable(value), ensure_ascii=False)
    except Exception:  # pragma: no cover - defensive
        return None


def load_json(value: Any, default=None):
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


@contextmanager
def independent_db():
    """A connection that is not tied to the Flask request teardown.

    SSE handlers return a streaming response; the request-scoped ``g.db`` can
    be closed by the time the generator runs.  The assistant turn gets its own
    connection and closes it when the response ends.
    """
    raw = _get_raw_connection()
    conn = SQLiteCompatConnection(raw) if _use_sqlite() else PostgreSQLConnection(raw)
    try:
        yield conn
    finally:
        try:
            conn.close()
        except Exception:  # pragma: no cover - defensive
            pass
