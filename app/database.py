"""SQLite database setup, schema management, and connection helpers."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from app.config import TASK_TYPES

SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS deadlines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_name TEXT NOT NULL,
    task_type TEXT NOT NULL,
    due_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'filed')),
    filed_at TEXT,
    action_type TEXT,
    renewed_task_id INTEGER,
    waiting_for_reply INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_deadlines_status_due
    ON deadlines (status, due_date, client_name);

CREATE INDEX IF NOT EXISTS idx_deadlines_client_name
    ON deadlines (client_name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS task_types (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created_at TEXT NOT NULL
);
"""

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn

@contextmanager
def db_session(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db(db_path: Path, seed_demo: bool = False, today: date | None = None) -> None:
    with db_session(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        if seed_demo:
            existing = conn.execute("SELECT COUNT(*) FROM deadlines").fetchone()[0]
            if existing == 0:
                _seed_demo_rows(conn, today or date.today())
        
        # Migration check
        _migrate_db(conn)
        _seed_task_types(conn)
        _backfill_task_types(conn)

def _seed_task_types(conn: sqlite3.Connection) -> None:
    """Seed the default UK accounting task types (case-insensitive duplicates ignored)."""
    now = utc_now_iso()
    for name in TASK_TYPES:
        conn.execute(
            "INSERT OR IGNORE INTO task_types (name, created_at) VALUES (?, ?)",
            (name, now),
        )

def _backfill_task_types(conn: sqlite3.Connection) -> None:
    """Register any task type string already present on deadlines rows (e.g. from CSV imports)."""
    conn.execute(
        """
        INSERT OR IGNORE INTO task_types (name, created_at)
        SELECT DISTINCT task_type, ? FROM deadlines
        """,
        (utc_now_iso(),),
    )

def get_task_type_names(db_path: Path) -> list[str]:
    with db_session(db_path) as conn:
        rows = conn.execute("SELECT name FROM task_types ORDER BY id").fetchall()
    return [row["name"] for row in rows]

def _seed_demo_rows(conn: sqlite3.Connection, today: date) -> None:
    now = utc_now_iso()
    sample = [
        ("Alder & Finch Ltd", "VAT", today - timedelta(days=9), "active"),
        ("Bramwell Consulting", "Self Assessment", today - timedelta(days=2), "active"),
        ("Cotswold Bakery Ltd", "Confirmation Statement", today + timedelta(days=6), "active"),
        ("Dr. Priya Nair", "Self Assessment", today + timedelta(days=19), "active"),
        ("Harbourview Logistics Ltd", "CT600", today + timedelta(days=27), "active"),
        ("Kestrel Design Studio", "Accounts", today + timedelta(days=48), "active"),
        ("Meadowbrook Vets LLP", "VAT", today + timedelta(days=63), "active"),
        ("Northgate Plumbing Ltd", "CT600", today + timedelta(days=82), "active"),
        ("Oakwood Property Group", "Accounts", today + timedelta(days=118), "active"),
        ("Redbridge Interiors Ltd", "Confirmation Statement", today + timedelta(days=152), "active"),
        ("Thames Valley Audio Ltd", "Accounts", today + timedelta(days=214), "active"),
        ("Whitmore & Co", "Self Assessment", today - timedelta(days=21), "filed"),
    ]
    conn.executemany(
        """
        INSERT INTO deadlines (client_name, task_type, due_date, status, filed_at, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                client,
                task,
                due.isoformat(),
                status,
                now if status == "filed" else None,
                now,
                now,
            )
            for client, task, due, status in sample
        ],
    )

def _migrate_db(conn: sqlite3.Connection) -> None:
    """Add necessary columns to the deadlines table for the new features."""
    columns = [
        ("action_type", "TEXT"),
        ("renewed_task_id", "INTEGER"),
        ("waiting_for_reply", "INTEGER NOT NULL DEFAULT 0"),
    ]
    for col_name, col_type in columns:
        try:
            conn.execute(f"ALTER TABLE deadlines ADD COLUMN {col_name} {col_type}")
        except sqlite3.OperationalError as e:
            if "duplicate column name" in str(e).lower():
                pass
            else:
                raise

    _drop_legacy_task_type_check(conn)

def _drop_legacy_task_type_check(conn: sqlite3.Connection) -> None:
    """Rebuild deadlines without the legacy task_type IN (...) CHECK so custom types can be stored."""
    table_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'deadlines'"
    ).fetchone()
    if not table_sql or "CHECK (task_type IN" not in (table_sql["sql"] or ""):
        return

    columns = [row["name"] for row in conn.execute("PRAGMA table_info(deadlines)").fetchall()]
    col_list = ", ".join(columns)
    conn.execute("DROP TABLE IF EXISTS deadlines__rebuilt")
    conn.execute(
        f"""
        CREATE TABLE deadlines__rebuilt (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_name TEXT NOT NULL,
            task_type TEXT NOT NULL,
            due_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'filed')),
            filed_at TEXT,
            action_type TEXT,
            renewed_task_id INTEGER,
            waiting_for_reply INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        f"INSERT INTO deadlines__rebuilt ({col_list}) SELECT {col_list} FROM deadlines"
    )
    conn.execute("DROP TABLE deadlines")
    conn.execute("ALTER TABLE deadlines__rebuilt RENAME TO deadlines")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_deadlines_status_due
            ON deadlines (status, due_date, client_name)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_deadlines_client_name
            ON deadlines (client_name COLLATE NOCASE)
        """
    )

def check_db_health(db_path: Path) -> bool:
    try:
        with db_session(db_path) as conn:
            conn.execute("SELECT 1 FROM deadlines LIMIT 1").fetchall()
        return True
    except sqlite3.Error:
        return False
