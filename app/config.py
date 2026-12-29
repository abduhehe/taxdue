"""Environment-driven application configuration."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    # dotenv not installed, proceed with system environment variables
    pass

TASK_TYPES: tuple[str, ...] = (
    "Self Assessment",
    "CT600",
    "Accounts",
    "VAT",
    "Confirmation Statement",
    "P11D",
    "ATED",
    "Payroll",
    "Charity",
)


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int, minimum: int = 1) -> int:
    if not value:
        return default
    try:
        parsed = int(value.strip())
    except ValueError:
        return default
    return max(minimum, parsed)


def _resolve_timezone(name: str) -> str:
    candidate = name.strip() or "Europe/London"
    try:
        ZoneInfo(candidate)
        return candidate
    except ZoneInfoNotFoundError:
        return "Europe/London"


@dataclass(frozen=True)
class Settings:
    app_title: str
    database_path: Path
    app_password: str
    secret_key: str
    secret_key_ephemeral: bool
    session_max_age_days: int
    cookie_secure: bool
    timezone: str
    seed_demo_data: bool

    @property
    def auth_enabled(self) -> bool:
        return bool(self.app_password)

    @property
    def session_max_age_seconds(self) -> int:
        return self.session_max_age_days * 86400

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def load_settings() -> Settings:
    raw_secret = os.getenv("SECRET_KEY", "").strip()
    ephemeral = False
    if not raw_secret:
        raw_secret = secrets.token_hex(32)
        ephemeral = True

    raw_db = os.getenv("DATABASE_PATH", "/app/data/taxdue.db").strip() or "./data/taxdue.db"
    return Settings(
        app_title=os.getenv("APP_TITLE", "TaxDue").strip() or "TaxDue",
        database_path=Path(raw_db),
        app_password=os.getenv("APP_PASSWORD", ""),
        secret_key=raw_secret,
        secret_key_ephemeral=ephemeral,
        session_max_age_days=_parse_int(os.getenv("SESSION_MAX_AGE_DAYS"), default=14, minimum=1),
        cookie_secure=_parse_bool(os.getenv("COOKIE_SECURE"), default=False),
        timezone=_resolve_timezone(os.getenv("TIMEZONE", "Europe/London")),
        seed_demo_data=_parse_bool(os.getenv("SEED_DEMO_DATA"), default=False),
    )
