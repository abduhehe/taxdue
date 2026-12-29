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
                    (rolled_item["id"], deadline_id)
                )

        filed_row = conn.execute("SELECT * FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()

    assert filed_row is not None
    return decorate_row(filed_row, today), rolled_item
