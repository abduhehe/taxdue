# TaxDue

Minimal, self-hosted web app for tracking UK tax return deadlines.

Built with **FastAPI**, **SQLite**, **Jinja2**, **HTMX**, and **Tailwind CSS** (CDN, no Node build step), packaged into a single lightweight `python:3.12-slim` container.

## Features

- **Inline Quick-Add Bar** — Add `Client Name`, `Task Type` (`Self Assessment`, `CT600`, `Accounts`, `VAT`, `Confirmation Statement`), and `Due Date` in one row. Submits over HTMX, updates the sorted table and summary cards immediately, clears the form, and refocuses the client field for rapid-fire entry.
- **Summary Cards** — Clickable urgency cards at the top (`Overdue`, `Due < 1m`, `Due < 3m`, `Due < 6m`) filter the table in one click. Buckets are evaluated against `TIMEZONE` (`Europe/London` by default) so GMT/BST transitions stay accurate.
- **Deadlines Table** — Sorted by soonest due date ascending with colour-coded urgency badges, UK date formatting (`31 Jan 2027`), debounced live search (`/` shortcut), task type & status filters, inline editing (`Enter` to save, `Esc` to cancel), and delete confirmation.
- **One-Click Mark Filed + Roll Forward** — Click **Mark Filed** to complete a deadline (with a **Roll +1 year** button in the confirmation toast), or click **+1y** directly beside it to mark filed and create next year's active deadline in a single click (handles 29 Feb leap years safely).
- **Bulk CSV Import / Export** — Upload a 3-column CSV (`Client Name,Task Type,Due Date`) to import hundreds of deadlines in one transaction with duplicate skipping, header detection, flexible UK/ISO date parsing (`YYYY-MM-DD`, `DD/MM/YYYY`), and task shorthand aliases (`SA`, `CS01`, `CT`). Export a full UTF-8 CSV backup in one click (and re-import it losslessly).
- **Single-User Password Gate** — Configured via `APP_PASSWORD` in `.env`, using constant-time password comparison, HMAC-signed `HttpOnly` `SameSite=Lax` cookies, same-origin checks, and in-memory login throttling.

## Quick Start (Docker Compose)

1. Copy `.env.example` to `.env` and set a strong password and secret key:

   ```bash
   cp .env.example .env
   openssl rand -hex 32   # paste into SECRET_KEY
   ```

2. Ensure the persistent SQLite directory exists and is writable by UID 1000:

   ```bash
   mkdir -p data
   ```

3. Build and start TaxDue:

   ```bash
   docker compose up -d --build
   ```

4. Open `http://localhost:8086` (or the custom `APP_PORT` from `.env`).

The container exposes an unauthenticated `/health` endpoint for Docker healthchecks and persists your database in `./data/taxdue.db`.

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `APP_PORT` | `8086` | Host port mapped to container port `8000`. |
| `APP_PASSWORD` | `changeme` | Password required to unlock the app. Set to empty (`""`) only behind your own SSO/VPN proxy. |
| `SECRET_KEY` | *(ephemeral)* | Random secret for HMAC-signing session cookies. Set this so logins survive container restarts. |
| `APP_TITLE` | `TaxDue` | Display title shown in the header and browser tab. |
| `DATABASE_PATH` | `/app/data/taxdue.db` | Path to the SQLite database file inside the container. |
| `TIMEZONE` | `Europe/London` | Timezone used for today's date and urgency countdowns. |
| `SESSION_MAX_AGE_DAYS` | `14` | Login cookie lifetime in days. |
| `COOKIE_SECURE` | `false` | Set `true` when serving TaxDue over HTTPS behind a reverse proxy. |
| `SEED_DEMO_DATA` | `false` | Set `true` to seed a fresh empty database with sample UK client deadlines. |

## CSV Format

Standard 3-column CSV (header row optional):

```csv
Client Name,Task Type,Due Date
Acme Trading Ltd,CT600,2027-03-31
Jane Smith,Self Assessment,31/01/2027
Northshore LLP,Accounts,30/09/2027
Harbour Cafe Ltd,VAT,07/02/2027
Apex Studio Ltd,Confirmation Statement,2027-05-14
```

Accepted task type shorthands: `SA` / `SA100` → `Self Assessment`, `CT` / `Corporation Tax` → `CT600`, `Annual Accounts` → `Accounts`, `VAT Return` → `VAT`, `CS01` → `Confirmation Statement`.

Backups exported via **Export CSV** include optional `Status` and `Filed At` columns, which are preserved if you re-import the backup later.

## Local Development (without Docker)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
DATABASE_PATH=./data/taxdue.db APP_PASSWORD=dev SEED_DEMO_DATA=true \
  uvicorn app.main:app --reload --port 8000
```

## Backups

Your entire database lives in `./data/taxdue.db` (plus `-wal` / `-shm` files while running). You can back it up either via the one-click **Export CSV** button in the UI or by copying `./data/taxdue.db` with `sqlite3 ./data/taxdue.db ".backup backup.db"`.
