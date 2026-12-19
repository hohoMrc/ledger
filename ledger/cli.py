"""Command line entry points (run by systemd timers and by hand).

    ledger migrate                     apply Alembic migrations
    ledger sync [--daily]              current + previous period
    ledger sync --period 11510 ...     specific periods
    ledger sync --backfill             every period of the current ROC year so far
    ledger hash-password               print an Argon2 hash for LEDGER_PASSWORD_HASH
    ledger new-secret                  print a random LEDGER_SESSION_SECRET
    ledger configure [--line-from F]   set secrets in the env file via hidden prompts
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


def cmd_configure(args) -> int:
    """Interactive: nothing typed is echoed and no value is ever printed. Enter = keep."""
    from datetime import date
    from pathlib import Path

    from argon2 import PasswordHasher

    from ledger.envfile import read_env, update_env

    path = Path(args.env)
    if not path.exists():
        print(f"找不到 {path}", file=sys.stderr)
        return 1
    current = read_env(path)
    updates: dict[str, str] = {}

    if args.line_from:
        src = read_env(Path(args.line_from).expanduser())
        token = src.get("LINE_CHANNEL_ACCESS_TOKEN", "")
        user = src.get("LINE_USER_ID") or src.get("ALLOWED_LINE_USER_ID", "")
        if not token or not user:
            print(f"{args.line_from} 裡找不到 LINE token 或 user id", file=sys.stderr)
            return 1
        updates["LINE_CHANNEL_ACCESS_TOKEN"], updates["LINE_USER_ID"] = token, user
        print("LINE：已從舊設定帶入 token 與 user id")

    def state(key: str) -> str:
        return "已設定" if current.get(key) else "未設定"

    mcp = getpass.getpass(f"發票 MCP 金鑰（inv_ 開頭，目前{state('INVOICE_MCP_TOKEN')}，Enter 保留）：").strip()
    if mcp:
        if not mcp.startswith("inv_") or any(c.isspace() for c in mcp):
            print("金鑰格式不對（要 inv_ 開頭、不含空白），未儲存任何變更", file=sys.stderr)
            return 1
        updates["INVOICE_MCP_TOKEN"] = mcp
    expires = input(f"金鑰到期日 YYYY-MM-DD（目前 {current.get('INVOICE_MCP_TOKEN_EXPIRES_ON') or '未設定'}，Enter 保留）：").strip()
    if expires:
        try:
            date.fromisoformat(expires)
        except ValueError:
            print("日期格式錯誤，未儲存任何變更", file=sys.stderr)
            return 1
        updates["INVOICE_MCP_TOKEN_EXPIRES_ON"] = expires

    pw = getpass.getpass(f"帳本登入密碼（至少 10 字元，目前{state('LEDGER_PASSWORD_HASH')}，Enter 保留）：")
    if pw:
        if len(pw) < 10 or getpass.getpass("再輸入一次：") != pw:
            print("密碼太短或兩次不一致，未儲存任何變更", file=sys.stderr)
            return 1
        updates["LEDGER_PASSWORD_HASH"] = PasswordHasher().hash(pw)

    if not updates:
        print("沒有變更")
        return 0
    update_env(path, updates)
    print("已更新：" + "、".join(sorted(updates)) + f"（{path}，權限 600）")

    if "INVOICE_MCP_TOKEN" in updates:
        from ledger.mcp_client import SourceError, open_mcp_source

        async def check() -> str:
            async with open_mcp_source(get_settings().invoice_mcp_url, updates["INVOICE_MCP_TOKEN"]) as source:
                return await source.current_period()

        try:
            print(f"MCP 連線測試成功，目前期別 {asyncio.run(check())}")
        except SourceError as exc:
            print(f"MCP 連線測試失敗：{exc}", file=sys.stderr)
            return 1
    print("記得重啟服務：sudo systemctl restart ledger")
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
    p_conf = sub.add_parser("configure")
    p_conf.add_argument("--env", default="/etc/ledger/ledger.env")
    p_conf.add_argument("--line-from", help="從既有 .env 帶入 LINE token 與 user id（例如 ~/invoice-bot/.env）")
    p_conf.set_defaults(fn=cmd_configure)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
