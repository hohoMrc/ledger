"""Phase 2 acceptance (spec §10): monthly report, recurring, legacy import, export, backup."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import os
import sqlite3
import stat
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from ledger import alerts, db, report, stats
from ledger.backup import integrity_ok, list_backups, run_backup
from ledger.export import full_json, transactions_csv
from ledger.legacy import apply_plan, plan_import, snapshot_legacy
from ledger.models import (
    AlertLog,
    Budget,
    Category,
    LegacyImport,
    MonthlyReport,
    PaymentMethod,
    RecurringExpense,
    Transaction,
)
from ledger.recurring import generate_due, start_month_for_new_rule
from ledger.sync import run_sync
from ledger.timeutil import TZ, ts_from_local
from tests.fakes import FakeSource, factory_for, make_invoice


def add_tx(s, d: str, cents: int, cat: str | None = None, source="manual", merchant="店", status="active"):
    cid = s.scalar(select(Category.id).where(Category.name == cat)) if cat else None
    ts = ts_from_local(date.fromisoformat(d))
    t = Transaction(type="expense", amount_cents=cents, occurred_at=ts, local_date=d, category_id=cid,
                    merchant_name=merchant, source=source, status=status, created_at=ts, updated_at=ts)
    s.add(t)
    s.flush()
    return t


# ---------------- monthly report ----------------

@dataclass
class FakeSync:
    ok: bool = True
    auth_failed: bool = False
    periods: list = field(default_factory=list)


class Pusher:
    def __init__(self, fail_with: Exception | None = None, reject_flex: bool = False):
        self.calls: list[tuple[str, str | None]] = []
        self.fail_with, self.reject_flex = fail_with, reject_flex

    def __call__(self, messages, retry_key):
        kind = type(messages[0]).__name__
        self.calls.append((kind, retry_key))
        if self.fail_with:
            raise self.fail_with
        if self.reject_flex and kind == "FlexMessage":
            raise RuntimeError("LINE API 回應 HTTP 400")
        return f"msg-{len(self.calls)}"


@pytest.fixture()
def report_day(monkeypatch):
    """Pretend today is 2027-01-03, so the report month is 2026-12."""
    monkeypatch.setattr(report, "today_local", lambda: date(2027, 1, 3))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://ledger.example.test")


def seed_month(db_url):
    with db.session_scope(db_url) as s:
        add_tx(s, "2026-12-01", 30000, "餐飲")
        add_tx(s, "2026-12-15", 12000, "交通")
        add_tx(s, "2026-12-31", 5000, None)
        add_tx(s, "2026-11-20", 40000, "餐飲")
        add_tx(s, "2026-12-10", 99900, "購物", status="excluded")
        add_tx(s, "2026-12-11", 77700, "購物", status="draft")
        s.add(Budget(scope="overall", monthly_limit_cents=50000, effective_from="2026-10"))


def test_dry_run_numbers_match_dashboard(db_url, report_day):
    seed_month(db_url)
    out = report.run_monthly_report((2026, 12), dry_run=True)
    p = out.payload
    with db.session_scope(db_url) as s:
        view = stats.month_view(s, 2026, 12)
    assert p["total_cents"] == view.total == 47000  # excluded and draft do not count
    assert p["count"] == view.count == 3
    assert p["prev_total_cents"] == 40000 and p["diff_cents"] == 7000 and p["diff_pct"] == 17.5
    assert [c["name"] for c in p["top_categories"]] == ["餐飲", "交通", "未分類"]
    assert p["budget"] == {"used_cents": 47000, "limit_cents": 50000, "pct": 94.0}
    assert p["uncategorised"] == 1 and p["winners"] is None
    assert p["url"] == "https://ledger.example.test/?month=2026-12"
    with db.session_scope(db_url) as s:
        assert s.scalar(select(func.count()).select_from(MonthlyReport)) == 0  # dry run writes nothing
    text = report.text_message(p)
    assert "總支出 $470" in text and "預算 $470 / $500（94%）" in text and "待分類 1 筆" in text


def test_sent_once_and_never_again(db_url, report_day):
    seed_month(db_url)
    push = Pusher()
    out = report.run_monthly_report(sync_runner=FakeSync, push=push)
    assert out.status == "sent" and out.detail == "flex"
    again = report.run_monthly_report(sync_runner=FakeSync, push=push)
    manual = report.run_monthly_report((2026, 12), sync_runner=FakeSync, push=push)
    assert again.status == manual.status == "already_sent"
    assert len(push.calls) == 1
    with db.session_scope(db_url) as s:
        rep = s.scalars(select(MonthlyReport)).one()
        assert rep.month == "2026-12" and rep.sent_at and rep.line_message_id == "msg-1" and rep.attempt_count == 1
        assert json.loads(rep.payload_json)["total_cents"] == 47000


def test_retry_key_is_stable_per_month(db_url, report_day):
    seed_month(db_url)
    push = Pusher(fail_with=TimeoutError("read timeout"))
    report.run_monthly_report((2026, 12), sync_runner=FakeSync, push=push)
    report.run_monthly_report((2026, 12), sync_runner=FakeSync, push=push)
    keys = {k for _, k in push.calls}
    assert len(push.calls) == 2 and len(keys) == 1  # LINE drops the duplicate if the first was accepted


def test_already_accepted_counts_as_sent(db_url, report_day):
    seed_month(db_url)
    out = report.run_monthly_report(sync_runner=FakeSync, push=Pusher(fail_with=alerts.AlreadyAccepted()))
    assert out.status == "sent"


def test_sync_failure_blocks_report_then_retries_with_backoff_and_alerts(db_url, report_day):
    seed_month(db_url)
    push, alerts_sent = Pusher(), []
    failing = lambda: FakeSync(ok=False, periods=[])
    t0 = 1_800_000_000
    out = report.run_monthly_report(sync_runner=failing, push=push, alert_push=alerts_sent.append, now=t0)
    assert out.status == "sync_failed"
    assert report.run_monthly_report(sync_runner=failing, push=push, now=t0 + 600).status == "waiting"
    report.run_monthly_report(sync_runner=failing, push=push, alert_push=alerts_sent.append, now=t0 + 3600)
    assert report.run_monthly_report(sync_runner=failing, push=push, now=t0 + 3600 + 3000).status == "waiting"
    report.run_monthly_report(sync_runner=failing, push=push, alert_push=alerts_sent.append, now=t0 + 3600 * 5)
    assert report.run_monthly_report(sync_runner=FakeSync, push=push, now=t0 + 3600 * 9).status == "gave_up"
    assert push.calls == []  # nothing incomplete was ever sent
    assert len(alerts_sent) == 1 and "2026-12" in alerts_sent[0]
    with db.session_scope(db_url) as s:
        rep = s.scalars(select(MonthlyReport)).one()
        assert rep.attempt_count == 3 and rep.sent_at is None and "同步未成功" in rep.last_error
        assert s.scalar(select(func.count()).select_from(AlertLog)
                        .where(AlertLog.kind == "monthly_report_failing")) == 1
    # recovered: manual catch-up for the month sends it once
    out = report.run_monthly_report((2026, 12), sync_runner=FakeSync, push=push)
    assert out.status == "sent" and len(push.calls) == 1


def test_not_before_the_third(db_url, monkeypatch):
    monkeypatch.setattr(report, "today_local", lambda: date(2027, 1, 2))
    assert report.run_monthly_report(sync_runner=FakeSync, push=Pusher()).status == "not_due"


def test_flex_rejected_falls_back_to_text(db_url, report_day):
    seed_month(db_url)
    push = Pusher(reject_flex=True)
    out = report.run_monthly_report(sync_runner=FakeSync, push=push)
    assert out.status == "sent" and out.detail == "text"
    assert [k for k, _ in push.calls] == ["FlexMessage", "TextMessage"]
    assert push.calls[0][1] != push.calls[1][1]  # the text retry is a new request


def test_report_presync_uses_real_sync_and_failure_is_recorded(db_url, report_day):
    """End to end with the real sync: an auth failure means no report."""
    from tests.fakes import AUTH, failing_factory

    seed_month(db_url)

    def runner():
        return asyncio.run(run_sync(None, mode="manual", source_factory=failing_factory(AUTH), push=lambda _t: None))

    out = report.run_monthly_report(sync_runner=runner, push=Pusher(), alert_push=lambda _t: None)
    assert out.status == "sync_failed" and "金鑰失效" in out.detail


def test_test_report_marked_and_not_recorded(db_url, report_day):
    seed_month(db_url)
    push = Pusher()
    assert report.send_test_report(2026, 12, push=push) == "flex"
    flex = report.flex_contents(report.run_monthly_report((2026, 12), dry_run=True).payload, test=True)
    assert flex["body"]["contents"][0]["text"].startswith("【測試】")
    with db.session_scope(db_url) as s:
        assert s.scalar(select(func.count()).select_from(MonthlyReport)) == 0


def test_flex_is_valid_for_sdk(db_url, report_day):
    from linebot.v3.messaging import FlexContainer

    seed_month(db_url)
    p = report.run_monthly_report((2026, 12), dry_run=True).payload
    FlexContainer.from_dict(report.flex_contents(p))  # raises if the structure is invalid


# ---------------- recurring ----------------

def make_rule(s, **kw):
    values = {"name": "房租", "amount_cents": 1_500_000, "day_of_month": 5, "auto_post": True, "is_active": True,
              "category_id": s.scalar(select(Category.id).where(Category.name == "居家"))}
    values.update(kw)
    r = RecurringExpense(**values)
    s.add(r)
    s.flush()
    return r


def test_recurring_generates_on_day_and_is_idempotent(session):
    rule = make_rule(session, last_generated_month="2026-11")
    assert generate_due(session, date(2026, 12, 4)) == []
    made = generate_due(session, date(2026, 12, 5))
    assert [(g.local_date, g.status) for g in made] == [("2026-12-05", "active")]
    assert generate_due(session, date(2026, 12, 5)) == [] and generate_due(session, date(2026, 12, 31)) == []
    tx = session.scalars(select(Transaction).where(Transaction.recurring_id == rule.id)).one()
    assert (tx.source, tx.amount_cents, tx.status) == ("recurring", 1_500_000, "active")


def test_recurring_draft_not_counted_until_confirmed(session):
    make_rule(session, auto_post=False, last_generated_month="2026-11")
    generate_due(session, date(2026, 12, 6))
    tx = session.scalars(select(Transaction)).one()
    assert tx.status == "draft" and stats.month_total(session, 2026, 12) == (0, 0)
    assert stats.draft_count(session) == 1
    tx.status = "active"
    session.flush()
    assert stats.month_total(session, 2026, 12) == (1_500_000, 1)


def test_recurring_day_31_clamps_and_catches_up(session):
    make_rule(session, day_of_month=31, last_generated_month="2026-12")
    made = generate_due(session, date(2027, 3, 31))
    assert [g.local_date for g in made] == ["2027-01-31", "2027-02-28", "2027-03-31"]


def test_new_rule_never_posts_in_the_past():
    assert start_month_for_new_rule(date(2026, 12, 19), 5) == "2026-12"   # 12/5 passed -> starts January
    assert start_month_for_new_rule(date(2026, 12, 19), 25) == "2026-11"  # 12/25 still ahead -> this month
    assert start_month_for_new_rule(date(2026, 12, 19), 19) == "2026-11"  # today counts


# ---------------- legacy import ----------------

def make_legacy_db(path, rows, budgets=(("overall", 20000),)):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE expenses (id INTEGER PRIMARY KEY AUTOINCREMENT, amount INTEGER NOT NULL, category TEXT NOT NULL,
          where_text TEXT, why_text TEXT, timestamp INTEGER NOT NULL, created_at INTEGER NOT NULL,
          source TEXT NOT NULL DEFAULT 'manual', invoice_number TEXT, seller_tax_id TEXT, payment_method TEXT);
        CREATE TABLE budgets (scope TEXT PRIMARY KEY, monthly_limit INTEGER NOT NULL);
        CREATE TABLE pending_scans (line_user_id TEXT PRIMARY KEY);""")
    for r in rows:
        conn.execute("INSERT INTO expenses (id, amount, category, where_text, why_text, timestamp, created_at, source,"
                     " invoice_number, seller_tax_id, payment_method) VALUES (?,?,?,?,?,?,?,?,?,?,?)", r)
    conn.executemany("INSERT INTO budgets VALUES (?, ?)", budgets)
    conn.commit()
    conn.close()


def inv(*args, **kw):
    """make_invoice for period 11510 (the fake defaults to term 11512)."""
    r = make_invoice(*args, **kw)
    r["term"] = "11510"
    return r


def ts(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=TZ).timestamp())


def test_legacy_import_audit_dedupe_and_idempotent(db_url, tmp_path):
    asyncio.run(run_sync(["11510"], mode="backfill", db_url=db_url, source_factory=factory_for(FakeSource(
        {"11510": [inv("ZZ00000001", dt="2026-09-03 12:00:00 +0800", price="150", tax_id="11111111"),
                   inv("ZZ00000002", dt="2026-09-04 19:00:00 +0800", price="320", name="鼎泰豐")]},
        current="11510"))))
    legacy = tmp_path / "invoice_bot.db"
    make_legacy_db(legacy, [
        (1, 150, "吃飯", "全家", "", ts("2026-09-03 12:05"), 1, "qr", "ZZ00000001", "11111111", "現金"),  # proven dup
        (2, 320, "吃飯", "鼎泰豐", "晚餐", ts("2026-09-04 20:00"), 1, "manual", None, None, "台新"),  # maybe dup
        (3, 88, "交通", "", "捷運", ts("2026-09-05 08:00"), 1, "manual", None, None, None),
        (4, 1200, "醫療", "診所", "", ts("2026-10-01 10:00"), 1, "manual", None, None, "永豐"),
        (5, 60, "神秘分類", "", "", ts("2026-10-02 10:00"), 1, "manual", None, None, "現金"),
    ])
    before = hashlib.sha256(legacy.read_bytes()).hexdigest()
    snap = snapshot_legacy(legacy, tmp_path / "snaps")
    assert stat.S_IMODE(snap.stat().st_mode) == 0o600

    with db.session_scope(db_url) as s:
        plan = plan_import(s, snap)
        assert plan.legacy_total_rows == 5 and plan.legacy_total_cents == (150 + 320 + 88 + 1200 + 60) * 100
        assert {d.legacy["id"]: d.result for d in plan.decisions} == {
            1: "deduped", 2: "uncertain", 3: "imported", 4: "imported", 5: "imported"}
        counts = apply_plan(s, plan)
    assert counts == {"imported": 3, "deduped": 1, "uncertain": 1, "skipped_existing": 0}
    assert hashlib.sha256(legacy.read_bytes()).hexdigest() == before  # legacy file untouched

    with db.session_scope(db_url) as s:
        audit = {li.legacy_id: li for li in s.scalars(select(LegacyImport))}
        assert len(audit) == 5  # every legacy row accounted for
        assert audit[1].transaction_id is None and audit[1].matched_transaction_id is not None
        assert "ZZ00000001" in audit[1].reason
        flagged = s.get(Transaction, audit[2].transaction_id)
        assert flagged.review_flag == "legacy_maybe_duplicate" and flagged.source == "legacy"
        med = s.get(Transaction, audit[4].transaction_id)
        assert med.category.name == "醫療健康" and med.payment_method.name == "永豐" and med.amount_cents == 120000
        assert med.local_date == "2026-10-01"
        assert s.get(Transaction, audit[5].transaction_id).category_id is None  # unmapped -> inbox
        assert s.get(Transaction, audit[3].transaction_id).note == "捷運"
        b = s.scalars(select(Budget).where(Budget.scope == "overall")).one()
        assert (b.monthly_limit_cents, b.effective_from) == (2_000_000, "2026-09")
        assert stats.attention_count(s) >= 1

    # second run: nothing new
    with db.session_scope(db_url) as s:
        plan2 = plan_import(s, snapshot_legacy(legacy, tmp_path / "snaps"))
        assert apply_plan(s, plan2) == {"imported": 0, "deduped": 0, "uncertain": 0, "skipped_existing": 5}
        assert s.scalar(select(func.count()).select_from(Transaction).where(Transaction.source == "legacy")) == 4


def test_invoice_number_without_matching_seller_or_time_is_not_dropped(db_url, tmp_path):
    asyncio.run(run_sync(["11510"], mode="backfill", db_url=db_url, source_factory=factory_for(FakeSource(
        {"11510": [inv("YY00000001", dt="2026-09-03 12:00:00 +0800", price="150", tax_id="22222222")]},
        current="11510"))))
    legacy = tmp_path / "old.db"
    make_legacy_db(legacy, [(1, 150, "吃飯", "", "", ts("2026-09-10 12:00"), 1, "qr", "YY00000001", "99999999", None)])
    with db.session_scope(db_url) as s:
        plan = plan_import(s, snapshot_legacy(legacy, tmp_path / "s"))
        assert plan.decisions[0].result == "uncertain"


# ---------------- export ----------------

def test_csv_has_bom_chinese_and_no_formula_injection(session):
    add_tx(session, "2026-12-01", 12345, "餐飲", merchant="=HYPERLINK(\"x\")")
    refund = add_tx(session, "2026-12-02", 150, "購物", merchant="退貨")
    refund.type = "refund"
    add_tx(session, "2026-12-03", 999, "購物", status="deleted")
    session.flush()
    raw = transactions_csv(session)
    assert raw.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert rows[0][:5] == ["日期", "店家", "分類", "付款方式", "金額"]
    assert len(rows) == 3  # deleted excluded
    assert rows[1][1] == "'=HYPERLINK(\"x\")" and rows[1][2] == "餐飲" and rows[1][4] == "123.45"
    assert rows[2][4] == "-1.50" and rows[2][5] == "退款"


def test_json_export_is_complete(session):
    add_tx(session, "2026-12-01", 100, "餐飲")
    data = json.loads(full_json(session))
    assert data["format"] == "ledger-export/1"
    assert len(data["categories"]) == 10 and len(data["transactions"]) == 1
    assert {"payment_methods", "category_rules", "budgets", "recurring_expenses", "invoices"} <= data.keys()


# ---------------- backup ----------------

def test_backup_private_restorable_and_pruned(db_url, tmp_path):
    with db.session_scope(db_url) as s:
        add_tx(s, "2026-12-01", 100, "餐飲")
    bdir = tmp_path / "backups"
    now = datetime(2026, 12, 19, 0, 10, tzinfo=TZ)
    old = run_backup(db_url, str(bdir), keep_days=30, now=now - timedelta(days=31))
    info = run_backup(db_url, str(bdir), keep_days=30, now=now)
    assert not old.path.exists() and info.path.exists()  # >30 days pruned
    assert stat.S_IMODE(info.path.stat().st_mode) == 0o600 and stat.S_IMODE(bdir.stat().st_mode) == 0o700
    assert integrity_ok(info.path) == (True, "ok")
    assert [b.path for b in list_backups(str(bdir))] == [info.path]
    # restore: the copy opens on its own and has the data
    restored = tmp_path / "restored.db"
    restored.write_bytes(info.path.read_bytes())
    conn = sqlite3.connect(restored)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM categories").fetchone()[0] == 10
    finally:
        conn.close()
    assert not any(p.name.endswith(".part") for p in bdir.iterdir())
    assert os.access(info.path, os.R_OK)


def test_methods_seed_untouched(session):
    names = [m.name for m in session.scalars(select(PaymentMethod).order_by(PaymentMethod.sort_order))]
    assert names == ["現金", "國泰", "富邦", "台新", "永豐"]


def test_same_day_option_dedupes_but_one_invoice_absorbs_one_row(db_url, tmp_path):
    asyncio.run(run_sync(["11510"], mode="backfill", db_url=db_url, source_factory=factory_for(FakeSource(
        {"11510": [inv("XX00000001", dt="2026-09-04 19:00:00 +0800", price="35", name="全家")]},
        current="11510"))))
    legacy = tmp_path / "old.db"
    make_legacy_db(legacy, [
        (1, 35, "吃飯", "全家", "", ts("2026-09-04 08:00"), 1, "manual", None, None, None),
        (2, 35, "吃飯", "全家", "", ts("2026-09-04 19:00"), 1, "manual", None, None, None),  # second real purchase?
        (3, 99, "吃飯", "麵店", "", ts("2026-09-04 12:00"), 1, "manual", None, None, None),
    ], budgets=())
    with db.session_scope(db_url) as s:
        plan = plan_import(s, snapshot_legacy(legacy, tmp_path / "s"), same_day_is_duplicate=True)
        assert [d.result for d in plan.decisions] == ["deduped", "uncertain", "imported"]
        assert "HOHO 決定" in plan.decisions[0].reason and "已被另一筆舊帳對應" in plan.decisions[1].reason
        assert apply_plan(s, plan) == {"imported": 1, "deduped": 1, "uncertain": 1, "skipped_existing": 0}
        audit = s.scalars(select(LegacyImport).where(LegacyImport.legacy_id == 1)).one()
        assert audit.transaction_id is None and audit.matched_transaction_id is not None


def test_rerun_does_not_bring_back_a_deleted_budget(db_url, tmp_path):
    legacy = tmp_path / "old.db"
    make_legacy_db(legacy, [(1, 50, "吃飯", "", "", ts("2026-09-01 12:00"), 1, "manual", None, None, None)])
    with db.session_scope(db_url) as s:
        apply_plan(s, plan_import(s, snapshot_legacy(legacy, tmp_path / "s")))
        assert s.scalar(select(func.count()).select_from(Budget)) == 1
        s.query(Budget).delete()
    with db.session_scope(db_url) as s:
        plan = plan_import(s, snapshot_legacy(legacy, tmp_path / "s"))
        assert plan.budgets == []
        apply_plan(s, plan)
        assert s.scalar(select(func.count()).select_from(Budget)) == 0
