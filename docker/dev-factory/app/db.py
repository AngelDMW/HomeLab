from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from .config import DATA_DIR, DB_PATH, DEV_FACTORY_DEFAULT_MODEL


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_connection() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


@contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {r["name"] for r in rows}


def _migrate_level_b(conn: sqlite3.Connection) -> None:
    proj_cols = _column_names(conn, "projects")
    if "autopilot_mode" not in proj_cols:
        conn.execute(
            "ALTER TABLE projects ADD COLUMN autopilot_mode TEXT NOT NULL DEFAULT 'supervised'"
        )
    if "roadmap_path" not in proj_cols:
        conn.execute(
            "ALTER TABLE projects ADD COLUMN roadmap_path TEXT NOT NULL DEFAULT 'ROADMAP.md'"
        )
    if "last_roadmap_sync" not in proj_cols:
        conn.execute("ALTER TABLE projects ADD COLUMN last_roadmap_sync TEXT")

    ticket_cols = _column_names(conn, "tickets")
    if "source" not in ticket_cols:
        conn.execute(
            "ALTER TABLE tickets ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'"
        )
    if "roadmap_hash" not in ticket_cols:
        conn.execute("ALTER TABLE tickets ADD COLUMN roadmap_hash TEXT")

    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_project_roadmap_hash
        ON tickets(project_slug, roadmap_hash)
        WHERE roadmap_hash IS NOT NULL
        """
    )




def _migrate_run_stages(conn: sqlite3.Connection) -> None:
    run_cols = _column_names(conn, "runs")
    if "stage_history" not in run_cols:
        conn.execute(
            "ALTER TABLE runs ADD COLUMN stage_history TEXT"
        )


def _migrate_verify_scope_check(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='tickets'"
    ).fetchone()
    if not row or not row["sql"]:
        return
    ddl = row["sql"]
    if "'nexus'" in ddl and "'dev-factory'" in ddl and "'sentinel'" in ddl and "'compose'" in ddl:
        return

    # Backup existing SQLite file before table rebuild
    if DB_PATH.exists():
        backup_dir = DATA_DIR / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_file = backup_dir / f"dev_ledger_pre_verify_scope_{ts}.sqlite3"
        shutil.copy2(DB_PATH, backup_file)

    conn.commit()
    conn.execute("PRAGMA foreign_keys=OFF;")
    try:
        conn.executescript(
            """
            BEGIN IMMEDIATE;

            CREATE TABLE tickets_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_slug TEXT NOT NULL REFERENCES projects(slug),
                title TEXT NOT NULL,
                spec_md TEXT NOT NULL,
                verify_scope TEXT NOT NULL DEFAULT 'api'
                    CHECK (verify_scope IN ('api', 'web', 'mobile', 'nexus', 'dev-factory', 'sentinel', 'compose', 'all')),
                model TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'backlog'
                    CHECK (status IN ('backlog', 'queued', 'running', 'review', 'pr_ready', 'merged', 'failed', 'cancelled')),
                source TEXT NOT NULL DEFAULT 'manual'
                    CHECK (source IN ('manual', 'roadmap')),
                roadmap_hash TEXT,
                branch_name TEXT,
                github_issue_number INTEGER,
                github_run_id INTEGER,
                pr_number INTEGER,
                pr_url TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_retries INTEGER NOT NULL DEFAULT 3,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            INSERT INTO tickets_new (
                id, project_slug, title, spec_md, verify_scope, model, status,
                source, roadmap_hash, branch_name, github_issue_number,
                github_run_id, pr_number, pr_url, attempts, max_retries,
                last_error, created_at, updated_at
            )
            SELECT
                id, project_slug, title, spec_md, verify_scope, model, status,
                source, roadmap_hash, branch_name, github_issue_number,
                github_run_id, pr_number, pr_url, attempts, max_retries,
                last_error, created_at, updated_at
            FROM tickets;

            DROP TABLE tickets;
            ALTER TABLE tickets_new RENAME TO tickets;

            CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status);
            CREATE INDEX IF NOT EXISTS idx_tickets_project ON tickets(project_slug);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_project_roadmap_hash
            ON tickets(project_slug, roadmap_hash)
            WHERE roadmap_hash IS NOT NULL;

            COMMIT;
            """
        )
    finally:
        conn.execute("PRAGMA foreign_keys=ON;")


def init_db() -> None:
    now = utc_now_iso()
    with db_session() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT UNIQUE NOT NULL,
                repo_full_name TEXT NOT NULL,
                default_branch TEXT NOT NULL DEFAULT 'main',
                workflow_file TEXT NOT NULL DEFAULT 'ai-dev-worker.yml',
                default_model TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                autopilot_mode TEXT NOT NULL DEFAULT 'supervised'
                    CHECK (autopilot_mode IN ('manual', 'supervised', 'autonomous')),
                roadmap_path TEXT NOT NULL DEFAULT 'ROADMAP.md',
                last_roadmap_sync TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_slug TEXT NOT NULL REFERENCES projects(slug),
                title TEXT NOT NULL,
                spec_md TEXT NOT NULL,
                verify_scope TEXT NOT NULL DEFAULT 'api'
                    CHECK (verify_scope IN ('api', 'web', 'mobile', 'nexus', 'dev-factory', 'sentinel', 'compose', 'all')),
                model TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'backlog'
                    CHECK (status IN ('backlog', 'queued', 'running', 'review', 'pr_ready', 'merged', 'failed', 'cancelled')),
                source TEXT NOT NULL DEFAULT 'manual'
                    CHECK (source IN ('manual', 'roadmap')),
                roadmap_hash TEXT,
                branch_name TEXT,
                github_issue_number INTEGER,
                github_run_id INTEGER,
                pr_number INTEGER,
                pr_url TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_retries INTEGER NOT NULL DEFAULT 3,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
                github_run_id INTEGER,
                status TEXT NOT NULL DEFAULT 'queued',
                conclusion TEXT,
                duration_sec REAL,
                steps_json TEXT,
                stage_history TEXT,
                summary TEXT,
                started_at TEXT,
                finished_at TEXT
            );

            CREATE TABLE IF NOT EXISTS factory_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                kill_switch INTEGER NOT NULL DEFAULT 0,
                max_concurrent_runs INTEGER NOT NULL DEFAULT 2,
                monthly_minutes_budget INTEGER NOT NULL DEFAULT 1500,
                default_model TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status);
            CREATE INDEX IF NOT EXISTS idx_tickets_project ON tickets(project_slug);
            CREATE INDEX IF NOT EXISTS idx_runs_ticket_id ON runs(ticket_id);
            CREATE INDEX IF NOT EXISTS idx_runs_github_run_id ON runs(github_run_id);
            """
        )

        # Idempotent schema migrations for existing SQLite databases
        _migrate_level_b(conn)
        _migrate_run_stages(conn)
        _migrate_verify_scope_check(conn)

        # Idempotent seed of factory_settings
        conn.execute(
            """
            INSERT OR IGNORE INTO factory_settings (
                id, kill_switch, max_concurrent_runs, monthly_minutes_budget, default_model
            ) VALUES (1, 0, 2, 1500, ?)
            """,
            (DEV_FACTORY_DEFAULT_MODEL,),
        )

        # Idempotent seed of projects
        seed_projects = [
            ("el-patio", "AngelDMW/el-patio", "main", "ai-dev-worker.yml", DEV_FACTORY_DEFAULT_MODEL, 1, now),
            ("dressme", "AngelDMW/DressMe", "main", "ai-dev-worker.yml", DEV_FACTORY_DEFAULT_MODEL, 0, now),
            ("homelab", "AngelDMW/HomeLab", "main", "ai-dev-worker.yml", DEV_FACTORY_DEFAULT_MODEL, 0, now),
        ]
        conn.executemany(
            """
            INSERT OR IGNORE INTO projects (
                slug, repo_full_name, default_branch, workflow_file, default_model, active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            seed_projects,
        )


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    if "steps_json" in d and isinstance(d["steps_json"], str):
        try:
            d["steps"] = json.loads(d["steps_json"])
        except Exception:
            d["steps"] = []
    if "stage_history" in d and isinstance(d["stage_history"], str):
        try:
            d["stage_history"] = json.loads(d["stage_history"])
        except Exception:
            d["stage_history"] = []
    return d


def get_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM factory_settings WHERE id = 1").fetchone()
    return dict(row) if row else {
        "id": 1,
        "kill_switch": 0,
        "max_concurrent_runs": 2,
        "monthly_minutes_budget": 1500,
        "default_model": DEV_FACTORY_DEFAULT_MODEL,
    }


def get_project(conn: sqlite3.Connection, slug: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM projects WHERE slug = ?", (slug,)).fetchone()
    return dict(row) if row else None


def get_ticket(conn: sqlite3.Connection, ticket_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    return dict(row) if row else None


def get_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    return row_to_dict(row)


def get_ticket_runs(conn: sqlite3.Connection, ticket_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM runs WHERE ticket_id = ? ORDER BY id DESC",
        (ticket_id,),
    ).fetchall()
    return [row_to_dict(r) for r in rows if r is not None]


def get_local_month_minutes(conn: sqlite3.Connection, month_prefix: str | None = None) -> float:
    prefix = month_prefix or datetime.now(timezone.utc).strftime("%Y-%m")
    row = conn.execute(
        """
        SELECT COALESCE(SUM(duration_sec), 0.0) AS total_sec
        FROM runs
        WHERE started_at LIKE ?
        """,
        (f"{prefix}%",),
    ).fetchone()
    return round((row["total_sec"] or 0.0) / 60.0, 2)
