"""Daily SQLite backup (spec §9): sqlite3 backup API (consistent while the app writes,
WAL included), file mode 600 in a 700 directory, integrity-checked right after writing,
pruned after `backup_keep_days`. Off-site copies are out of scope (spec §9)."""

from __future__ import annotations

import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ledger.config import get_settings
from ledger.timeutil import TZ

log = logging.getLogger("ledger.backup")
NAME = re.compile(r"^ledger-(\d{8}-\d{6})\.db$")


@dataclass
class BackupInfo:
    path: Path
    taken_at: datetime
    size: int


def _db_path(database_url: str) -> Path:
    if not database_url.startswith("sqlite:///"):
        raise ValueError("只支援 SQLite 備份")
    return Path(database_url.removeprefix("sqlite:///"))


def integrity_ok(path: Path) -> tuple[bool, str]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = [r[0] for r in conn.execute("PRAGMA integrity_check")]
    finally:
        conn.close()
    return rows == ["ok"], "; ".join(rows)[:300]


def list_backups(backup_dir: str | None = None) -> list[BackupInfo]:
    d = Path(backup_dir or get_settings().backup_dir)
    if not d.is_dir():
        return []
    out = []
    for f in d.iterdir():
        m = NAME.match(f.name)
        if m and f.is_file():
            taken = datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=TZ)
            out.append(BackupInfo(f, taken, f.stat().st_size))
    return sorted(out, key=lambda b: b.taken_at, reverse=True)


def run_backup(database_url: str | None = None, backup_dir: str | None = None,
               keep_days: int | None = None, now: datetime | None = None) -> BackupInfo:
    settings = get_settings()
    src = _db_path(database_url or settings.database_url)
    d = Path(backup_dir or settings.backup_dir)
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    now = now or datetime.now(TZ)
    target = d / f"ledger-{now.strftime('%Y%m%d-%H%M%S')}.db"
    tmp = target.with_suffix(".db.part")

    if not src.is_file():
        raise FileNotFoundError(f"找不到資料庫 {src}")
    old_umask = os.umask(0o077)
    try:
        # a normal connection (not mode=ro) so a WAL database is read through its -shm safely
        source = sqlite3.connect(src)
        dest = sqlite3.connect(tmp)
        try:
            source.backup(dest)
            dest.execute("PRAGMA journal_mode=DELETE")  # a single self-contained file
        finally:
            dest.close()
            source.close()
    finally:
        os.umask(old_umask)
    os.chmod(tmp, 0o600)
    ok, detail = integrity_ok(tmp)
    if not ok:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"備份檔 integrity_check 失敗：{detail}")
    tmp.replace(target)

    cutoff = now - timedelta(days=keep_days if keep_days is not None else settings.backup_keep_days)
    for b in list_backups(str(d)):
        if b.taken_at < cutoff:
            b.path.unlink(missing_ok=True)
            log.info("pruned %s", b.path.name)
    info = BackupInfo(target, now, target.stat().st_size)
    log.info("backup %s (%d bytes) integrity ok", target.name, info.size)
    return info
