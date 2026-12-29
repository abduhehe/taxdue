"""Domain logic: urgency calculations, UK date parsing/formatting, roll-forward, CSV I/O, and CRUD."""

from __future__ import annotations

import calendar
import csv
import io
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.config import TASK_TYPES
from app.database import db_session, utc_now_iso

TASK_TYPE_ALIASES: dict[str, str] = {
    "self assessment": "Self Assessment",
    "self-assessment": "Self Assessment",
    "sa": "Self Assessment",
    "sa100": "Self Assessment",
    "sa800": "Self Assessment",
    "ct600": "CT600",
    "ct": "CT600",
    "corporation tax": "CT600",
    "corp tax": "CT600",
    "accounts": "Accounts",
    "annual accounts": "Accounts",
    "stat accounts": "Accounts",
    "statutory accounts": "Accounts",
    "year end accounts": "Accounts",
    "vat": "VAT",
    "vat return": "VAT",
    "confirmation statement": "Confirmation Statement",
    "cs01": "Confirmation Statement",
    "conf statement": "Confirmation Statement",
    "confirmation": "Confirmation Statement",
}

URGENCY_LABELS: dict[str, str] = {
    "overdue": "Overdue",
    "due_1m": "Due < 1m",
    "due_3m": "Due < 3m",
    "due_6m": "Due < 6m",
    "later": "Later",
}

_DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%d %b %Y",
    "%d %B %Y",
)

_HEADER_HINTS = {"client", "client name", "name", "task", "task type", "type", "due", "due date", "date"}


def add_one_year(d: date) -> date:
    """Roll a date forward by one calendar year, clamping Feb 29 to Feb 28."""
    target_year = d.year + 1
    max_day = calendar.monthrange(target_year, d.month)[1]
    return date(target_year, d.month, min(d.day, max_day))


def parse_due_date(raw: str) -> date:
    value = raw.strip()
    if not value:
        raise ValueError("Due date is required.")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognised date '{value}'. Use YYYY-MM-DD or DD/MM/YYYY.")


def resolve_task_type(conn: sqlite3.Connection, raw: str) -> str:
    """Resolve a (possibly new, possibly aliased) task type against the task_types table.

    New, unrecognised names are registered automatically so they reuse cleanly;
    matching is case-insensitive and trimmed, and aliases map to their canonical default.
    """
    value = " ".join(raw.strip().split())
    if not value:
        raise ValueError("Task type is required.")
    if len(value) > 80:
        raise ValueError("Task type must be 80 characters or fewer.")
    if value in TASK_TYPES:
        return value
    mapped = TASK_TYPE_ALIASES.get(value.lower())
    if mapped:
        return mapped
    existing = conn.execute(
        "SELECT name FROM task_types WHERE name = ? COLLATE NOCASE", (value,)
    ).fetchone()
    if existing:
        return existing["name"]
    conn.execute(
        "INSERT OR IGNORE INTO task_types (name, created_at) VALUES (?, ?)",
        (value, utc_now_iso()),
    )
    return value


def format_uk_date(d: date) -> str:
    return d.strftime("%d %b %Y")


def classify_urgency(due: date, today: date) -> tuple[str, str, int]:
    """Return (bucket_key, human_countdown, days_remaining)."""
    days = (due - today).days
    if days < 0:
        overdue_days = abs(days)
        unit = "day" if overdue_days == 1 else "days"
        return "overdue", f"{overdue_days} {unit} overdue", days
    if days == 0:
        return "due_1m", "Due today", 0
    if days == 1:
        return "due_1m", "Due tomorrow", 1
    if days <= 30:
        return "due_1m", f"In {days} days", days
    if days <= 90:
        return "due_3m", f"In {days} days", days
    if days <= 180:
        return "due_6m", f"In {days} days", days
    return "later", f"In {days} days", days


def decorate_row(row: sqlite3.Row, today: date) -> dict[str, Any]:
    due = date.fromisoformat(row["due_date"])
    bucket, countdown, days = classify_urgency(due, today)
    status = row["status"]
    filed_label = ""
    if row["filed_at"]:
        try:
            filed_dt = datetime.fromisoformat(row["filed_at"].replace("Z", "+00:00"))
            filed_label = filed_dt.strftime("%d %b %Y")
        except ValueError:
            filed_label = row["filed_at"][:10]
    return {
        "id": row["id"],
        "client_name": row["client_name"],
        "task_type": row["task_type"],
        "due_date": row["due_date"],
        "due_date_display": format_uk_date(due),
        "next_due_date_display": format_uk_date(add_one_year(due)),
        "status": status,
        "filed_at": row["filed_at"],
        "filed_label": filed_label,
        "bucket": "filed" if status == "filed" else bucket,
        "bucket_label": "Filed" if status == "filed" else URGENCY_LABELS[bucket],
        "countdown": countdown,
        "days": days,
        "renewed_task_id": row["renewed_task_id"] if "renewed_task_id" in row.keys() else None,
        "action_type": row["action_type"] if "action_type" in row.keys() else None,
        "waiting_for_reply": bool(row["waiting_for_reply"]) if "waiting_for_reply" in row.keys() else False,
    }


def compute_summary(db_path: Path, today: date) -> dict[str, int]:
    """Count active deadlines in each mutually exclusive urgency bucket."""
    counts = {
        "overdue": 0,
        "due_1m": 0,
        "due_3m": 0,
        "due_6m": 0,
        "later": 0,
        "active_total": 0,
        "filed_total": 0,
    }
    with db_session(db_path) as conn:
        rows = conn.execute("SELECT due_date, status FROM deadlines").fetchall()
    for row in rows:
        if row["status"] == "filed":
            counts["filed_total"] += 1
            continue
        counts["active_total"] += 1
        bucket, _, _ = classify_urgency(date.fromisoformat(row["due_date"]), today)
        counts[bucket] += 1
    return counts


def list_deadlines(
    db_path: Path,
    today: date,
    *,
    q: str = "",
    task_type: str = "",
    status: str = "active",
    bucket: str = "",
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM deadlines WHERE 1=1"
    params: list[Any] = []

    if status in {"active", "filed"}:
        sql += " AND status = ?"
        params.append(status)

    if task_type:
        sql += " AND task_type = ?"
        params.append(task_type)

    query = q.strip()
    if query:
        like_term = f"%{query}%"
        sql += " AND (client_name LIKE ? COLLATE NOCASE OR task_type LIKE ? COLLATE NOCASE)"
        params.extend([like_term, like_term])

    if status == "filed":
        sql += " ORDER BY COALESCE(filed_at, updated_at) DESC, due_date DESC, id DESC"
    else:
        sql += " ORDER BY due_date ASC, client_name COLLATE NOCASE ASC, id ASC"

    with db_session(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()

    items = [decorate_row(row, today) for row in rows]
    if bucket in {"overdue", "due_1m", "due_3m", "due_6m", "later"}:
        items = [item for item in items if item["status"] == "active" and item["bucket"] == bucket]
    return items


def get_deadline(db_path: Path, deadline_id: int, today: date) -> dict[str, Any] | None:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()
    return decorate_row(row, today) if row else None


def create_deadline(
    db_path: Path,
    client_name: str,
    task_type: str,
    due_date_raw: str,
    today: date,
    waiting_for_reply: int = 0,
) -> dict[str, Any]:
    name = " ".join(client_name.strip().split())
    if not name:
        raise ValueError("Client name is required.")
    if len(name) > 200:
        raise ValueError("Client name must be 200 characters or fewer.")
    due = parse_due_date(due_date_raw)
    now = utc_now_iso()
    reply_flag = 1 if waiting_for_reply else 0

    with db_session(db_path) as conn:
        normalized_task = resolve_task_type(conn, task_type)
        cur = conn.execute(
            """
            INSERT INTO deadlines (client_name, task_type, due_date, status, filed_at, waiting_for_reply, created_at, updated_at)
            VALUES (?, ?, ?, 'active', NULL, ?, ?, ?)
            """,
            (name, normalized_task, due.isoformat(), reply_flag, now, now),
        )
        new_id = cur.lastrowid
        row = conn.execute("SELECT * FROM deadlines WHERE id = ?", (new_id,)).fetchone()
    assert row is not None
    return decorate_row(row, today)


def update_deadline(
    db_path: Path,
    deadline_id: int,
    client_name: str,
    task_type: str,
    due_date_raw: str,
    today: date,
    waiting_for_reply: int | None = None,
) -> dict[str, Any] | None:
    name = " ".join(client_name.strip().split())
    if not name:
        raise ValueError("Client name is required.")
    if len(name) > 200:
        raise ValueError("Client name must be 200 characters or fewer.")
    due = parse_due_date(due_date_raw)
    now = utc_now_iso()

    with db_session(db_path) as conn:
        normalized_task = resolve_task_type(conn, task_type)
        if waiting_for_reply is None:
            cur = conn.execute(
                """
                UPDATE deadlines
                SET client_name = ?, task_type = ?, due_date = ?, updated_at = ?
                WHERE id = ?
                """,
                (name, normalized_task, due.isoformat(), now, deadline_id),
            )
        else:
            cur = conn.execute(
                """
                UPDATE deadlines
                SET client_name = ?, task_type = ?, due_date = ?, waiting_for_reply = ?, updated_at = ?
                WHERE id = ?
                """,
                (name, normalized_task, due.isoformat(), 1 if waiting_for_reply else 0, now, deadline_id),
            )
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()
    assert row is not None
    return decorate_row(row, today)


def toggle_waiting_for_reply(
    db_path: Path,
    deadline_id: int,
    today: date,
) -> dict[str, Any] | None:
    """Flip the waiting_for_reply flag on a deadline and return the updated row."""
    now = utc_now_iso()
    with db_session(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE deadlines
            SET waiting_for_reply = CASE WHEN waiting_for_reply = 1 THEN 0 ELSE 1 END,
                updated_at = ?
            WHERE id = ?
            """,
            (now, deadline_id),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()
    assert row is not None
    return decorate_row(row, today)


def delete_deadline(db_path: Path, deadline_id: int) -> dict[str, Any] | None:
    with db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM deadlines WHERE id = ?", (deadline_id,))
    return dict(row)


def mark_filed(
    db_path: Path,
    deadline_id: int,
    today: date,
    *,
    roll_forward: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Mark a deadline as filed, optionally creating next year's active deadline."""
    now = utc_now_iso()
    rolled_item: dict[str, Any] | None = None
    action_type = "filed" if roll_forward else "moved_aside"

    with db_session(db_path) as conn:
        existing = conn.execute("SELECT * FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()
        if not existing:
            return None, None

        conn.execute(
            """
            UPDATE deadlines
            SET status = 'filed',
                filed_at = COALESCE(filed_at, ?),
                action_type = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (now, action_type, now, deadline_id),
        )

        if roll_forward:
            rolled_item = _insert_next_year_if_missing(conn, existing, now, today)
            if rolled_item:
                conn.execute(
                    "UPDATE deadlines SET renewed_task_id = ? WHERE id = ?",
                    (rolled_item["id"], deadline_id),
                )

        filed_row = conn.execute("SELECT * FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()

    assert filed_row is not None
    return decorate_row(filed_row, today), rolled_item


def roll_forward_deadline(
    db_path: Path,
    deadline_id: int,
    today: date,
) -> tuple[dict[str, Any] | None, bool]:
    """Create next year's active deadline from an existing record. Returns (item, created_new)."""
    now = utc_now_iso()
    with db_session(db_path) as conn:
        existing = conn.execute("SELECT * FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()
        if not existing:
            return None, False
        next_due = add_one_year(date.fromisoformat(existing["due_date"])).isoformat()
        duplicate = conn.execute(
            """
            SELECT * FROM deadlines
            WHERE client_name = ? AND task_type = ? AND due_date = ? AND status = 'active'
            LIMIT 1
            """,
            (existing["client_name"], existing["task_type"], next_due),
        ).fetchone()
        if duplicate:
            return decorate_row(duplicate, today), False
        created = _insert_next_year_if_missing(conn, existing, now, today)
        return created, created is not None


def _insert_next_year_if_missing(
    conn: sqlite3.Connection,
    source_row: sqlite3.Row,
    now: str,
    today: date,
) -> dict[str, Any] | None:
    next_due = add_one_year(date.fromisoformat(source_row["due_date"])).isoformat()
    duplicate = conn.execute(
        """
        SELECT id FROM deadlines
        WHERE client_name = ? AND task_type = ? AND due_date = ? AND status = 'active'
        LIMIT 1
        """,
        (source_row["client_name"], source_row["task_type"], next_due),
    ).fetchone()
    if duplicate:
        return None
    cur = conn.execute(
        """
        INSERT INTO deadlines (client_name, task_type, due_date, status, filed_at, created_at, updated_at)
        VALUES (?, ?, ?, 'active', NULL, ?, ?)
        """,
        (source_row["client_name"], source_row["task_type"], next_due, now, now),
    )
    row = conn.execute("SELECT * FROM deadlines WHERE id = ?", (cur.lastrowid,)).fetchone()
    return decorate_row(row, today) if row else None


def reopen_deadline(db_path: Path, deadline_id: int, today: date) -> dict[str, Any] | None:
    now = utc_now_iso()
    with db_session(db_path) as conn:
        source = conn.execute("SELECT * FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()
        if not source:
            return None

        # Undo a prior "+1y" roll-forward: drop the renewal task this row spawned.
        renewed_id = source["renewed_task_id"] if "renewed_task_id" in source.keys() else None
        if renewed_id:
            conn.execute("DELETE FROM deadlines WHERE id = ?", (renewed_id,))

        cur = conn.execute(
            """
            UPDATE deadlines
            SET status = 'active',
                filed_at = NULL,
                action_type = NULL,
                renewed_task_id = NULL,
                updated_at = ?
            WHERE id = ?
            """,
            (now, deadline_id),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()
    assert row is not None
    return decorate_row(row, today)


@dataclass
class CsvImportResult:
    imported: int = 0
    duplicates_skipped: int = 0
    errors: list[str] | None = None

    def __post_init__(self) -> None:
        if self.errors is None:
            self.errors = []


def _looks_like_header(row: list[str]) -> bool:
    normalized = [" ".join(cell.strip().lower().split()) for cell in row[:3]]
    matches = sum(1 for cell in normalized if cell in _HEADER_HINTS)
    return matches >= 2


def import_csv_bytes(
    db_path: Path,
    raw_bytes: bytes,
    *,
    skip_duplicates: bool = True,
) -> CsvImportResult:
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    result = CsvImportResult()
    now = utc_now_iso()

    rows_to_insert: list[tuple[str, str, str, str, str | None, str, str]] = []
    first_non_empty = True

    with db_session(db_path) as conn:
        existing_keys: set[tuple[str, str, str, str]] = set()
        if skip_duplicates:
            for existing in conn.execute(
                "SELECT client_name, task_type, due_date, status FROM deadlines"
            ).fetchall():
                existing_keys.add(
                    (
                        existing["client_name"].lower(),
                        existing["task_type"],
                        existing["due_date"],
                        existing["status"],
                    )
                )

        for line_no, raw_row in enumerate(reader, start=1):
            if not raw_row or not any(cell.strip() for cell in raw_row):
                continue
            if first_non_empty:
                first_non_empty = False
                if _looks_like_header(raw_row):
                    continue

            if len(raw_row) < 3:
                result.errors.append(f"Row {line_no}: expected 3 columns (Client Name, Task Type, Due Date).")
                continue

            client_name = " ".join(raw_row[0].strip().split())
            if not client_name:
                result.errors.append(f"Row {line_no}: client name is blank.")
                continue
            if len(client_name) > 200:
                result.errors.append(f"Row {line_no}: client name exceeds 200 characters.")
                continue

            try:
                task_type = resolve_task_type(conn, raw_row[1])
                due = parse_due_date(raw_row[2])
            except ValueError as exc:
                result.errors.append(f"Row {line_no}: {exc}")
                continue

            # Preserve optional Status and Filed At columns when re-importing a TaxDue backup
            status = "active"
            filed_at: str | None = None
            if len(raw_row) >= 4 and raw_row[3].strip().lower() == "filed":
                status = "filed"
                if len(raw_row) >= 5 and raw_row[4].strip():
                    filed_at = raw_row[4].strip()
                else:
                    filed_at = now

            key = (client_name.lower(), task_type, due.isoformat(), status)
            if skip_duplicates and key in existing_keys:
                result.duplicates_skipped += 1
                continue
            existing_keys.add(key)

            rows_to_insert.append((client_name, task_type, due.isoformat(), status, filed_at, now, now))

        if rows_to_insert:
            conn.executemany(
                """
                INSERT INTO deadlines (client_name, task_type, due_date, status, filed_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
            result.imported = len(rows_to_insert)

    return result


def export_csv_string(db_path: Path) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Client Name", "Task Type", "Due Date", "Status", "Filed At"])
    with db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT client_name, task_type, due_date, status, filed_at
            FROM deadlines
            ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END,
                     due_date ASC,
                     client_name COLLATE NOCASE ASC,
                     id ASC
            """
        ).fetchall()
    for row in rows:
        writer.writerow(
            [
                row["client_name"],
                row["task_type"],
                row["due_date"],
                row["status"],
                row["filed_at"] or "",
            ]
        )
    return output.getvalue()


def list_task_type_stats(db_path: Path) -> list[dict[str, Any]]:
    """All registered task types with the number of active + history tasks using each."""
    with db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT t.id,
                   t.name,
                   (
                       SELECT COUNT(*)
                       FROM deadlines d
                       WHERE d.task_type = t.name COLLATE NOCASE
                   ) AS usage_count
            FROM task_types t
            ORDER BY t.id
            """
        ).fetchall()
    return [dict(row) for row in rows]


def add_task_type(db_path: Path, raw_name: str) -> tuple[str, bool]:
    """Register a new task type; returns (canonical name, created). Case-insensitive dupes ignored."""
    value = " ".join(raw_name.strip().split())
    if not value:
        raise ValueError("Task type name is required.")
    if len(value) > 80:
        raise ValueError("Task type name must be 80 characters or fewer.")
    with db_session(db_path) as conn:
        existing = conn.execute(
            "SELECT name FROM task_types WHERE name = ? COLLATE NOCASE", (value,)
        ).fetchone()
        if existing:
            return existing["name"], False
        conn.execute(
            "INSERT OR IGNORE INTO task_types (name, created_at) VALUES (?, ?)",
            (value, utc_now_iso()),
        )
    return value, True


def delete_task_type(db_path: Path, type_id: int) -> tuple[dict[str, Any] | None, int]:
    """Delete a task type. Refuses when tasks still use it; returns (row, usage_count)."""
    with db_session(db_path) as conn:
        row = conn.execute("SELECT id, name FROM task_types WHERE id = ?", (type_id,)).fetchone()
        if not row:
            return None, 0
        usage = conn.execute(
            "SELECT COUNT(*) FROM deadlines WHERE task_type = ? COLLATE NOCASE", (row["name"],)
        ).fetchone()[0]
        if usage:
            return dict(row), usage
        conn.execute("DELETE FROM task_types WHERE id = ?", (type_id,))
    return dict(row), 0


def sample_csv_string() -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Client Name", "Task Type", "Due Date"])
    writer.writerow(["Acme Trading Ltd", "CT600", "2027-03-31"])
    writer.writerow(["Jane Smith", "Self Assessment", "2027-01-31"])
    writer.writerow(["Northshore LLP", "Accounts", "30/09/2027"])
    writer.writerow(["Harbour Cafe Ltd", "VAT", "07/02/2027"])
    writer.writerow(["Apex Studio Ltd", "Confirmation Statement", "2027-05-14"])
    return output.getvalue()
