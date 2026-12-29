"""End-to-end and unit tests for TaxDue."""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import services
from app.config import Settings
from app.main import create_app


def _make_settings(tmp_path: Path, password: str = "secret123", seed: bool = False) -> Settings:
    return Settings(
        app_title="TaxDue",
        database_path=tmp_path / "test.db",
        app_password=password,
        secret_key="test-secret-key-for-hmac-signing",
        secret_key_ephemeral=False,
        session_max_age_days=7,
        cookie_secure=False,
        timezone="Europe/London",
        seed_demo_data=seed,
    )


@pytest.fixture()
def client(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as c:
        yield c


def _login(client: TestClient, password: str = "secret123") -> None:
    resp = client.post("/login", data={"password": password}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"


def test_health_is_unauthenticated(client: TestClient):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"


def test_auth_gate_redirects_and_htmx_header(client: TestClient):
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login"

    htmx_resp = client.get("/deadlines", headers={"HX-Request": "true"}, follow_redirects=False)
    assert htmx_resp.status_code == 204
    assert htmx_resp.headers["HX-Redirect"] == "/login"

    bad = client.post("/login", data={"password": "wrong"})
    assert bad.status_code == 401
    assert "Incorrect password" in bad.text

    _login(client)
    ok = client.get("/")
    assert ok.status_code == 200
    assert "TaxDue" in ok.text


def test_quick_add_inline_edit_and_delete(client: TestClient):
    _login(client)
    today = datetime.now(client.app.state.settings.tz).date()
    due_soon = (today + timedelta(days=10)).isoformat()
    due_later = (today + timedelta(days=120)).isoformat()

    add_resp = client.post(
        "/deadlines",
        data={"client_name": "Acme Ltd", "task_type": "CT600", "due_date": due_soon},
        headers={"HX-Request": "true"},
    )
    assert add_resp.status_code == 200
    assert "Acme Ltd" in add_resp.text
    assert "quickAddReset" in add_resp.headers.get("HX-Trigger", "")
    assert 'hx-swap-oob="outerHTML:#summary-cards"' in add_resp.text
    assert 'hx-swap-oob="outerHTML:#quick-add-form"' in add_resp.text

    # Add an earlier item to verify sorting (soonest first)
    earlier = (today - timedelta(days=3)).isoformat()
    client.post(
        "/deadlines",
        data={"client_name": "Zeta LLP", "task_type": "VAT", "due_date": earlier},
        headers={"HX-Request": "true"},
    )
    listing = client.get("/deadlines").text
    assert listing.index("Zeta LLP") < listing.index("Acme Ltd")
    assert "3 days overdue" in listing

    # Fetch row ID from database via service
    items = services.list_deadlines(client.app.state.settings.database_path, today)
    acme = next(item for item in items if item["client_name"] == "Acme Ltd")

    edit_form = client.get(f"/deadlines/{acme['id']}/edit")
    assert edit_form.status_code == 200
    assert 'value="Acme Ltd"' in edit_form.text

    # Cancel restores read row
    row_html = client.get(f"/deadlines/{acme['id']}/row")
    assert row_html.status_code == 200
    assert "Mark Filed" in row_html.text

    # Save update
    upd = client.put(
        f"/deadlines/{acme['id']}",
        data={"client_name": "Acme Holdings Ltd", "task_type": "Accounts", "due_date": due_later},
        headers={"HX-Request": "true"},
    )
    assert upd.status_code == 200
    assert "Acme Holdings Ltd" in upd.text
    assert "Accounts" in upd.text

    # Regression check: submitting quick-add with task_type=VAT while filter is All task types
    # must NOT apply a task_type filter chip.
    vat_add = client.post(
        "/deadlines",
        data={
            "client_name": "Harbour VAT Co",
            "task_type": "VAT",
            "due_date": due_soon,
            "f_q": "",
            "f_task_type": "",
            "f_status": "active",
            "f_bucket": "",
        },
        headers={"HX-Request": "true"},
    )
    assert vat_add.status_code == 200
    assert "Clear all" not in vat_add.text
    assert "Acme Holdings Ltd" in vat_add.text
    assert "Harbour VAT Co" in vat_add.text

    # Clean up extra test row before final count assertion
    all_items = services.list_deadlines(client.app.state.settings.database_path, today)
    harbour = next(item for item in all_items if item["client_name"] == "Harbour VAT Co")
    client.delete(f"/deadlines/{harbour['id']}", headers={"HX-Request": "true"})

    # Delete
    deleted = client.delete(f"/deadlines/{acme['id']}", headers={"HX-Request": "true"})
    assert deleted.status_code == 200
    remaining = services.list_deadlines(client.app.state.settings.database_path, today)
    assert len(remaining) == 1
    assert remaining[0]["client_name"] == "Zeta LLP"


def test_mark_filed_and_roll_forward_including_leap_year(client: TestClient):
    _login(client)
    today = datetime.now(client.app.state.settings.tz).date()

    # Roll forward in one click during Mark Filed (leap day edge case)
    created = services.create_deadline(
        client.app.state.settings.database_path,
        "Leap Year Ltd",
        "Accounts",
        "2028-02-29",
        today,
    )
    resp = client.post(
        f"/deadlines/{created['id']}/file?roll_forward=true",
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200
    assert "28 Feb 2029" in resp.text

    active = services.list_deadlines(client.app.state.settings.database_path, today, status="active")
    filed = services.list_deadlines(client.app.state.settings.database_path, today, status="filed")
    assert len(filed) == 1
    assert filed[0]["due_date"] == "2028-02-29"
    assert len(active) == 1
    assert active[0]["due_date"] == "2029-02-28"

    # Second roll forward should NOT create a duplicate
    dup_resp = client.post(
        f"/deadlines/{filed[0]['id']}/roll-forward",
        headers={"HX-Request": "true"},
    )
    assert dup_resp.status_code == 200
    assert "already exists" in dup_resp.text
    active_after = services.list_deadlines(client.app.state.settings.database_path, today, status="active")
    assert len(active_after) == 1

    # Mark filed without roll-forward shows "Roll +1 year" toast button
    plain = services.create_deadline(
        client.app.state.settings.database_path,
        "Plain Filing Co",
        "VAT",
        "2027-02-07",
        today,
    )
    plain_resp = client.post(f"/deadlines/{plain['id']}/file", headers={"HX-Request": "true"})
    assert plain_resp.status_code == 200
    assert "Roll +1 year" in plain_resp.text
    assert f"/deadlines/{plain['id']}/roll-forward" in plain_resp.text

    # Reopen moves item back to active
    client.post(f"/deadlines/{plain['id']}/reopen", headers={"HX-Request": "true"})
    reopened = services.get_deadline(client.app.state.settings.database_path, plain["id"], today)
    assert reopened is not None and reopened["status"] == "active"


def test_urgency_buckets_and_filtering(tmp_path: Path):
    db = tmp_path / "buckets.db"
    from app.database import init_db

    today = date(2027, 1, 15)
    init_db(db)
    services.create_deadline(db, "Client Overdue", "VAT", (today - timedelta(days=5)).isoformat(), today)
    services.create_deadline(db, "Client Today", "VAT", today.isoformat(), today)
    services.create_deadline(db, "Client 1m", "CT600", (today + timedelta(days=30)).isoformat(), today)
    services.create_deadline(db, "Client 3m", "Accounts", (today + timedelta(days=60)).isoformat(), today)
    services.create_deadline(db, "Client 6m", "Self Assessment", (today + timedelta(days=150)).isoformat(), today)
    services.create_deadline(db, "Client Later", "Confirmation Statement", (today + timedelta(days=250)).isoformat(), today)

    summary = services.compute_summary(db, today)
    assert summary["overdue"] == 1
    assert summary["due_1m"] == 2
    assert summary["due_3m"] == 1
    assert summary["due_6m"] == 1
    assert summary["later"] == 1
    assert summary["active_total"] == 6

    only_1m = services.list_deadlines(db, today, bucket="due_1m")
    assert [i["client_name"] for i in only_1m] == ["Client Today", "Client 1m"]

    only_ct = services.list_deadlines(db, today, task_type="CT600")
    assert [i["client_name"] for i in only_ct] == ["Client 1m"]

    searched = services.list_deadlines(db, today, q="over")
    assert [i["client_name"] for i in searched] == ["Client Overdue"]


def test_bulk_csv_import_and_roundtrip_export(client: TestClient):
    _login(client)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Client Name", "Task Type", "Due Date"])
    for i in range(250):
        writer.writerow([f"Client {i:03d} Ltd", "SA" if i % 2 == 0 else "CS01", "31/01/2027"])
    writer.writerow(["Bad Type Co", "PAYE", "2027-01-31"])
    writer.writerow(["Bad Date Co", "VAT", "not-a-date"])
    writer.writerow(["Client 000 Ltd", "Self Assessment", "2027-01-31"])  # duplicate

    resp = client.post(
        "/import/csv",
        files={"file": ("clients.csv", buf.getvalue().encode("utf-8"), "text/csv")},
        data={"skip_duplicates": "true"},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200
    assert "Imported: <strong>250</strong>" in resp.text
    assert "Duplicates skipped: <strong>1</strong>" in resp.text
    assert "Invalid rows: <strong>2</strong>" in resp.text
    assert 'hx-swap-oob="outerHTML:#deadline-table-container"' in resp.text

    export = client.get("/export/csv")
    assert export.status_code == 200
    assert export.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(export.text)))
    assert rows[0] == ["Client Name", "Task Type", "Due Date", "Status", "Filed At"]
    assert len(rows) == 251


def test_sample_csv_download(client: TestClient):
    _login(client)
    resp = client.get("/import/sample.csv")
    assert resp.status_code == 200
    rows = list(csv.reader(io.StringIO(resp.text)))
    assert rows[0] == ["Client Name", "Task Type", "Due Date"]
    assert len(rows) >= 6


def test_auth_disabled_mode(tmp_path: Path):
    app = create_app(_make_settings(tmp_path, password=""))
    with TestClient(app) as c:
        resp = c.get("/")
        assert resp.status_code == 200
        assert "APP_PASSWORD" in resp.text


def test_login_rate_limiter(client: TestClient):
    for _ in range(10):
        resp = client.post("/login", data={"password": "nope"})
        assert resp.status_code == 401
    blocked = client.post("/login", data={"password": "secret123"})
    assert blocked.status_code == 429
    assert "Too many failed attempts" in blocked.text


def test_cross_origin_post_rejected(client: TestClient):
    resp = client.post(
        "/login",
        data={"password": "secret123"},
        headers={"Origin": "https://evil.example"},
    )
    assert resp.status_code == 403
