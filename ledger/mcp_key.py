"""Where the 發票存摺 MCP key lives once it is replaced from the web UI.

The systemd unit keeps /etc read-only for the app (ProtectSystem=strict), so a key changed
from 設定 is written to `<data>/secrets/invoice_mcp.env` (dir 700, file 600) instead, and
that file takes precedence over INVOICE_MCP_TOKEN / INVOICE_MCP_TOKEN_EXPIRES_ON from the
EnvironmentFile. `ledger configure` writes both places so they never disagree.

The value is never logged, rendered or returned; backups and exports copy only the DB.
"""

from __future__ import annotations

import os
from pathlib import Path

from ledger.envfile import read_env, update_env

FILE_NAME = "invoice_mcp.env"
TOKEN, EXPIRES = "INVOICE_MCP_TOKEN", "INVOICE_MCP_TOKEN_EXPIRES_ON"


def secrets_dir(database_url: str | None = None) -> Path:
    explicit = os.environ.get("LEDGER_SECRETS_DIR", "")
    if explicit:
        return Path(explicit)
    url = database_url or os.environ.get("DATABASE_URL", "sqlite:///data/ledger.db")
    if url.startswith("sqlite:///"):
        return Path(url.removeprefix("sqlite:///")).parent / "secrets"
    return Path("secrets")


def key_path(database_url: str | None = None) -> Path:
    return secrets_dir(database_url) / FILE_NAME


def read_override(database_url: str | None = None) -> dict[str, str]:
    path = key_path(database_url)
    try:
        return {k: v for k, v in read_env(path).items() if k in (TOKEN, EXPIRES) and v}
    except OSError:
        return {}


def valid_format(token: str) -> bool:
    return token.startswith("inv_") and 8 <= len(token) <= 512 and token.isascii() and \
        not any(c.isspace() or c in "'\"" for c in token)


def save(token: str, expires_on: str, database_url: str | None = None) -> Path:
    if not valid_format(token):
        raise ValueError("金鑰格式不對")
    d = secrets_dir(database_url)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    path = d / FILE_NAME
    update_env(path, {TOKEN: token, EXPIRES: expires_on})  # atomic, mode 600
    return path
