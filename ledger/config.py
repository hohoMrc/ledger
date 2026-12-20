"""Settings come from environment variables only (systemd EnvironmentFile in production).

Values are read when needed rather than frozen at import, so tests can monkeypatch
the environment. Secret values are never logged or rendered anywhere.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_url: str
    public_base_url: str
    root_path: str
    invoice_mcp_url: str
    invoice_mcp_token: str
    invoice_mcp_token_expires_on: date | None
    line_channel_access_token: str
    line_user_id: str
    password_hash: str
    session_secret: str
    cookie_secure: bool
    backup_dir: str
    backup_keep_days: int


def _parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def get_settings() -> Settings:
    from ledger.mcp_key import EXPIRES, TOKEN, read_override

    environ = os.environ.get
    override = read_override(environ("DATABASE_URL", "sqlite:///data/ledger.db"))

    def env(key: str, default: str = "") -> str:
        return override.get(key) or environ(key, default) if key in (TOKEN, EXPIRES) else environ(key, default)

    return Settings(
        database_url=env("DATABASE_URL", "sqlite:///data/ledger.db"),
        public_base_url=env("PUBLIC_BASE_URL", "").rstrip("/"),
        root_path=env("ROOT_PATH", "").rstrip("/"),
        invoice_mcp_url=env("INVOICE_MCP_URL", "https://mdata-mcp.invos.com.tw/invoice/mcp"),
        invoice_mcp_token=env("INVOICE_MCP_TOKEN", ""),
        invoice_mcp_token_expires_on=_parse_date(env("INVOICE_MCP_TOKEN_EXPIRES_ON", "")),
        line_channel_access_token=env("LINE_CHANNEL_ACCESS_TOKEN", ""),
        line_user_id=env("LINE_USER_ID", ""),
        password_hash=env("LEDGER_PASSWORD_HASH", ""),
        session_secret=env("LEDGER_SESSION_SECRET", ""),
        cookie_secure=env("LEDGER_COOKIE_SECURE", "1") != "0",
        backup_dir=env("LEDGER_BACKUP_DIR", "") or _default_backup_dir(env("DATABASE_URL", "sqlite:///data/ledger.db")),
        backup_keep_days=int(env("LEDGER_BACKUP_KEEP_DAYS", "30") or 30),
    )


def _default_backup_dir(database_url: str) -> str:
    """Next to the database: data/ledger.db -> data/backups."""
    if database_url.startswith("sqlite:///"):
        return str(Path(database_url.removeprefix("sqlite:///")).parent / "backups")
    return "backups"
