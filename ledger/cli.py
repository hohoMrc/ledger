"""Command line entry points (run by systemd timers and by hand).

    ledger migrate                     apply Alembic migrations
    ledger sync [--daily]              current + previous period
    ledger sync --period 11510 ...     specific periods
    ledger sync --backfill             every period of the current ROC year so far
    ledger hash-password               print an Argon2 hash for LEDGER_PASSWORD_HASH
    ledger new-secret                  print a random LEDGER_SESSION_SECRET
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import secrets
import sys

from ledger.config import get_settings
from ledger.timeutil import today_local


def _setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for noisy in ("httpx", "httpx2", "httpcore", "mcp", "sqlalchemy.engine", "alembic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def cmd_migrate(_args) -> int:
    from ledger.migrate import upgrade

    upgrade()
    print("migrations applied")
    return 0


async def _backfill_periods() -> list[str]:
    from ledger.mcp_client import open_mcp_source

    s = get_settings()
    async with open_mcp_source(s.invoice_mcp_url, s.invoice_mcp_token) as source:
        current = await source.current_period()
    year, month = current[:3], int(current[3:])
    return [f"{year}{m:02d}" for m in range(2, month + 1, 2)]


def cmd_sync(args) -> int:
    from ledger import alerts
    from ledger.db import session_scope
    from ledger.sync import run_sync

    log = logging.getLogger("ledger.sync")
    periods = args.period or None
    if args.backfill:
        from ledger.mcp_client import SourceError

        try:
            periods = asyncio.run(_backfill_periods())
        except SourceError as exc:
            periods = None
            log.error("無法取得目前期別：%s", exc)
    mode = "daily" if args.daily else ("backfill" if args.backfill or args.period else "manual")

    result = asyncio.run(run_sync(periods, mode=mode))
    for p in result.periods:
        log.info("period=%s status=%s fetched=%s unique=%s dup=%s inserted=%s updated=%s missing=%s %s",
                 p.period, p.status, p.fetched, p.unique, p.duplicates, p.inserted, p.updated, p.missing, p.error)

    if args.daily:
        expires = get_settings().invoice_mcp_token_expires_on
        if expires is not None and (expires - today_local()).days <= 3:
            with session_scope() as session:
                alerts.send_ops_alert(session, "mcp_token_expiring",
                                      f"發票 MCP 金鑰將於 {expires.isoformat()} 到期，請在 App 建立新金鑰並更新主機設定")
    return 0 if result.ok else 1


def cmd_hash_password(_args) -> int:
    from argon2 import PasswordHasher

    first = getpass.getpass("新密碼：")
    if len(first) < 10:
        print("密碼至少 10 個字元", file=sys.stderr)
        return 1
    if getpass.getpass("再輸入一次：") != first:
        print("兩次輸入不一致", file=sys.stderr)
        return 1
    print(PasswordHasher().hash(first))
    return 0


def cmd_new_secret(_args) -> int:
    print(secrets.token_urlsafe(48))
    return 0


def main(argv: list[str] | None = None) -> int:
    _setup_logging()
    parser = argparse.ArgumentParser(prog="ledger")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    p_sync = sub.add_parser("sync")
    p_sync.add_argument("--period", action="append", help="民國期別，例如 11512；可重複")
    p_sync.add_argument("--backfill", action="store_true", help="回補今年已過的所有期別")
    p_sync.add_argument("--daily", action="store_true", help="由每日 timer 呼叫：計入連續失敗與金鑰到期警示")
    p_sync.set_defaults(fn=cmd_sync)
    sub.add_parser("hash-password").set_defaults(fn=cmd_hash_password)
    sub.add_parser("new-secret").set_defaults(fn=cmd_new_secret)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
