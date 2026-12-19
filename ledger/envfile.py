"""Read and rewrite a systemd EnvironmentFile without ever printing values.

Values are always written single-quoted so `$` in an Argon2 hash is never expanded,
and the file is replaced atomically with mode 600.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def _quote(value: str) -> str:
    if "'" in value or "\n" in value:
        raise ValueError("value contains a quote or newline")
    return f"'{value}'" if value else ""


def update_env(path: Path, updates: dict[str, str]) -> None:
    """Set keys in place, keeping comments, order and every other line."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    pending = dict(updates)
    out = []
    for raw in lines:
        key = raw.split("=", 1)[0].strip() if "=" in raw and not raw.lstrip().startswith("#") else None
        if key in pending:
            out.append(f"{key}={_quote(pending.pop(key))}")
        else:
            out.append(raw)
    out.extend(f"{k}={_quote(v)}" for k, v in pending.items())
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
