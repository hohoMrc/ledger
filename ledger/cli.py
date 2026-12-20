"""Command line entry points (run by systemd timers and by hand).

    ledger migrate                     apply Alembic migrations
    ledger sync [--daily]              current + previous period
    ledger sync --period 11510 ...     specific periods
    ledger sync --backfill             every period of the current ROC year so far
    ledger hash-password               print an Argon2 hash for LEDGER_PASSWORD_HASH
    ledger new-secret                  print a random LEDGER_SESSION_SECRET
    ledger configure [--line-from F]   set secrets in the env file via hidden prompts
    ledger monthly-report [--month M] [--dry-run]   LINE report for last month (spec §8)
    ledger daily                       recurring expenses + backup (run by ledger-daily.timer)
    ledger backup [--verify FILE]      back up the database now, or check a backup file
    ledger export --format csv|json --out FILE
    ledger import-legacy --db FILE [--apply]   dry run unless --apply (spec §10 Phase 2 #3)
    ledger reclassify [--apply]        re-run rules over uncategorised invoices; dry run unless --apply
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
    if "INVOICE_MCP_TOKEN" in updates or "INVOICE_MCP_TOKEN_EXPIRES_ON" in updates:
        from ledger import mcp_key

        merged = {**current, **updates}
        if merged.get("INVOICE_MCP_TOKEN"):
            # the web-replaceable copy wins over the env file, so keep it identical
            mcp_key.save(merged["INVOICE_MCP_TOKEN"], merged.get("INVOICE_MCP_TOKEN_EXPIRES_ON", ""),
                         get_settings().database_url)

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


def cmd_monthly_report(args) -> int:
    import json

    from ledger.report import run_monthly_report, text_message
    from ledger.timeutil import parse_month_key

    month = None
    if args.month:
        try:
            month = parse_month_key(args.month)
        except ValueError:
            print("月份格式要是 YYYY-MM", file=sys.stderr)
            return 2
    outcome = run_monthly_report(month, dry_run=args.dry_run)
    if args.dry_run:
        print(json.dumps(outcome.payload, ensure_ascii=False, indent=2))
        print("----- 文字版 -----")
        print(text_message(outcome.payload))
        return 0
    print(f"{outcome.month} {outcome.status} {outcome.detail}".rstrip())
    return 1 if outcome.status in ("sync_failed", "push_failed") else 0


def cmd_daily(_args) -> int:
    from ledger import alerts
    from ledger.backup import run_backup
    from ledger.db import session_scope
    from ledger.recurring import run_daily

    log = logging.getLogger("ledger.daily")
    code = 0
    with session_scope() as s:
        made = run_daily(s)
    for g in made:
        log.info("固定支出 %s %s %s（%s）", g.local_date, g.name, g.amount_cents, "已入帳" if g.status == "active" else "待確認")
    try:
        info = run_backup()
        log.info("backup ok: %s", info.path.name)
    except Exception as exc:  # noqa: BLE001 — report, alert, and fail the unit
        log.error("backup failed: %s", exc)
        with session_scope() as s:
            alerts.send_ops_alert(s, "backup_failed", f"每日備份失敗：{exc}"[:300])
        code = 1
    return code


def cmd_backup(args) -> int:
    from pathlib import Path

    from ledger.backup import integrity_ok, run_backup

    if args.verify:
        ok, detail = integrity_ok(Path(args.verify))
        print(f"integrity_check: {detail}")
        return 0 if ok else 1
    info = run_backup()
    print(f"{info.path}（{info.size:,} bytes，integrity ok）")
    return 0


def cmd_export(args) -> int:
    import os
    from pathlib import Path

    from ledger.db import session_scope
    from ledger.export import full_json, transactions_csv

    with session_scope() as s:
        data = transactions_csv(s, include_deleted=args.include_deleted) if args.format == "csv" else full_json(s)
    out = Path(args.out)
    old = os.umask(0o077)
    try:
        out.write_bytes(data)
    finally:
        os.umask(old)
    print(f"{out}（{len(data):,} bytes）")
    return 0


def cmd_import_legacy(args) -> int:
    from pathlib import Path

    from ledger.db import session_scope
    from ledger.legacy import apply_plan, plan_import, snapshot_legacy
    from ledger.money import format_cents

    snap_dir = Path(get_settings().backup_dir) / "legacy"
    snapshot = snapshot_legacy(Path(args.db).expanduser(), snap_dir)
    print(f"舊資料庫已複製為唯讀快照：{snapshot}（原檔未修改）")
    with session_scope() as s:
        plan = plan_import(s, snapshot, same_day_is_duplicate=args.same_day_is_duplicate)
        print(f"舊帳 {plan.legacy_total_rows} 筆，合計 {format_cents(plan.legacy_total_cents)}")
        labels = {"imported": "匯入", "deduped": "去重（已由發票記帳）", "uncertain": "匯入並標記待確認",
                  "skipped_existing": "先前已匯入，略過"}
        for key, label in labels.items():
            print(f"  {label}：{plan.count(key)} 筆")
        listed = [d for d in plan.decisions if d.result in ("deduped", "uncertain")]
        if listed:
            print("逐筆清單（去重與待確認）：")
            for d in listed:
                r = d.legacy
                m = d.matched
                match = f" ↔ 交易#{m.id} {m.local_date} {m.merchant_name} {format_cents(m.amount_cents)}" if m else ""
                print(f"  [{labels[d.result]}] 舊#{r['id']} {d.local_date} {r.get('where_text') or ''} "
                      f"{format_cents(d.cents)} {r['category']}：{d.reason}{match}")
        unmapped = [d for d in plan.decisions if d.category is None and d.result != "skipped_existing"]
        if unmapped:
            print(f"分類無對應（進待分類）：{len(unmapped)} 筆")
        for scope, cents, eff in plan.budgets:
            print(f"預算：{'整體' if scope == 'overall' else scope} {format_cents(cents)}／月，自 {eff} 起")
        for note in plan.budget_notes:
            print(f"預算：{note}")
        if not args.apply:
            print("這是試算（dry run），沒有寫入。確認後加 --apply 正式匯入。")
            s.rollback()
            return 0
        counts = apply_plan(s, plan)
    print("已匯入：" + "、".join(f"{labels[k]} {v}" for k, v in counts.items()))
    return 0


def cmd_reclassify(args) -> int:
    from ledger import stats
    from ledger.classify import apply_rules_to_uncategorised, preview_reclassify
    from ledger.db import session_scope

    with session_scope() as s:
        before = stats.inbox_count(s)
        p = preview_reclassify(s)
        print(f"待分類 {before} 筆；可重新套用的 {p.candidates} 筆中預計命中 {p.hits} 筆")
        for name, n in p.by_category:
            print(f"  {name}：{n}")
        print("命中規則：")
        for reason, n in p.by_rule:
            print(f"  {n:>4}  {reason}")
        if not args.apply:
            print("這是試算，沒有寫入。確認後加 --apply。")
            return 0
        changed = apply_rules_to_uncategorised(s)
        s.flush()
        print(f"已分類 {changed} 筆；待分類 {before} → {stats.inbox_count(s)} 筆")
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
    p_rep = sub.add_parser("monthly-report")
    p_rep.add_argument("--month", help="YYYY-MM；指定時不受自動重試上限限制（補發用），已送出的月份仍不會重發")
    p_rep.add_argument("--dry-run", action="store_true", help="只印出內容，不同步、不發送、不寫入")
    p_rep.set_defaults(fn=cmd_monthly_report)
    sub.add_parser("daily").set_defaults(fn=cmd_daily)
    p_bak = sub.add_parser("backup")
    p_bak.add_argument("--verify", metavar="FILE", help="檢查備份檔的 integrity_check")
    p_bak.set_defaults(fn=cmd_backup)
    p_exp = sub.add_parser("export")
    p_exp.add_argument("--format", choices=["csv", "json"], required=True)
    p_exp.add_argument("--out", required=True)
    p_exp.add_argument("--include-deleted", action="store_true")
    p_exp.set_defaults(fn=cmd_export)
    p_leg = sub.add_parser("import-legacy")
    p_leg.add_argument("--db", required=True, help="舊 invoice-bot 的 SQLite，例如 ~/invoice-bot/data/invoice_bot.db")
    p_leg.add_argument("--apply", action="store_true", help="正式寫入；不加只試算")
    p_leg.add_argument("--same-day-is-duplicate", action="store_true",
                       help="沒有發票號碼、但同日同金額有發票的舊帳視為重複（不匯入，只留稽核紀錄）")
    p_leg.set_defaults(fn=cmd_import_legacy)
    p_rc = sub.add_parser("reclassify")
    p_rc.add_argument("--apply", action="store_true", help="正式寫入；不加只試算")
    p_rc.set_defaults(fn=cmd_reclassify)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
