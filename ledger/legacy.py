"""One-time import of the old invoice-bot SQLite (spec §2.1, §9, §10 Phase 2 #3, §11).

Safety:
- The legacy DB is first copied (sqlite backup API) to a private snapshot; only the
  snapshot is read, opened `mode=ro`. The legacy file is never written.
- Every legacy `expenses.id` gets exactly one `legacy_imports` row saying what happened
  and why; re-running skips ids already recorded, so the import is idempotent.
- Nothing is dropped on a guess (spec §11): a row is `deduped` only when its invoice
  number matches an MCP invoice of the same period *and* the seller or time agrees.
  A same-day, same-amount invoice without that proof is imported and flagged
  `legacy_maybe_duplicate` for the owner to decide.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledger.models import Budget, Category, Invoice, LegacyImport, PaymentMethod, Transaction
from ledger.timeutil import TZ, local_date_of, now_ts

CATEGORY_MAP = {"吃飯": "餐飲", "交通": "交通", "娛樂": "娛樂", "購物": "購物", "醫療": "醫療健康",
                "居家": "居家", "其他": "其他"}  # spec §5.5
TIME_TOLERANCE = 15 * 60


def snapshot_legacy(src: Path, dest_dir: Path) -> Path:
    """Copy the legacy DB without touching it: read-only source, private destination."""
    if not src.is_file():
        raise FileNotFoundError(f"找不到舊資料庫 {src}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_dir, 0o700)
    dest = dest_dir / f"invoice_bot-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}.db"
    old = os.umask(0o077)
    try:
        s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        d = sqlite3.connect(dest)
        try:
            s.backup(d)
        finally:
            d.close()
            s.close()
    finally:
        os.umask(old)
    os.chmod(dest, 0o600)
    return dest


def _period_of(ts: int) -> str:
    d = datetime.fromtimestamp(ts, TZ)
    return f"{d.year - 1911:03d}{d.month + (d.month % 2):02d}"


@dataclass
class Decision:
    legacy: dict
    result: str  # imported | deduped | uncertain | skipped_existing
    reason: str
    matched: Transaction | None = None
    category: str | None = None
    payment: str | None = None
    local_date: str = ""
    cents: int = 0


@dataclass
class Plan:
    snapshot: Path
    decisions: list[Decision] = field(default_factory=list)
    budgets: list[tuple[str, int, str]] = field(default_factory=list)  # scope label, cents, effective_from
    budget_notes: list[str] = field(default_factory=list)
    legacy_total_rows: int = 0
    legacy_total_cents: int = 0

    def count(self, result: str) -> int:
        return sum(1 for d in self.decisions if d.result == result)


SAME_DAY_AMOUNT = "同日有一張同金額的發票"


def _invoice_tx(session: Session, legacy: dict, same_day_is_duplicate: bool = False
                ) -> tuple[str, str, Transaction | None]:
    """(result, reason, matched transaction)."""
    ts, cents = legacy["timestamp"], legacy["cents"]
    number = (legacy.get("invoice_number") or "").strip().upper()
    if number:
        candidates = session.scalars(select(Invoice).where(Invoice.period == _period_of(ts),
                                                           Invoice.invoice_number == number)).all()
        for inv in candidates:
            tax_ok = bool(legacy.get("seller_tax_id")) and legacy["seller_tax_id"] == inv.seller_tax_id
            time_ok = abs(inv.issued_at - ts) <= TIME_TOLERANCE
            if tax_ok or time_ok:
                tx = session.scalars(select(Transaction).where(Transaction.invoice_id == inv.id)).first()
                why = "統編相同" if tax_ok else "時間相差 15 分鐘內"
                return "deduped", f"同期別 {inv.period} 發票 {number}，{why}，已由發票同步記帳", tx
        if candidates:
            return "uncertain", f"發票號碼 {number} 存在，但統編與時間都對不上", None
    day = local_date_of(ts)
    same = session.scalars(select(Transaction).where(
        Transaction.source == "invoice", Transaction.local_date == day, Transaction.amount_cents == cents,
        Transaction.status != "deleted")).first()
    if same is not None:
        if same_day_is_duplicate:
            return "deduped", (f"{SAME_DAY_AMOUNT}（{same.merchant_name or '未填店家'}），無發票號碼；"
                               "依 HOHO 決定視為重複，已由發票記帳"), same
        return "uncertain", f"{SAME_DAY_AMOUNT}（{same.merchant_name or '未填店家'}），無發票號碼可確認", same
    return "imported", "", None


def plan_import(session: Session, snapshot: Path, same_day_is_duplicate: bool = False) -> Plan:
    """`same_day_is_duplicate`: a legacy row with no invoice number whose day and amount
    equal an invoice transaction is treated as already recorded (owner's decision,
    2026-12-19). Rows whose invoice number exists but disagrees stay `uncertain`."""
    plan = Plan(snapshot)
    conn = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(expenses)")}
        rows = [dict(r) for r in conn.execute("SELECT * FROM expenses ORDER BY id")]
        budgets = [dict(r) for r in conn.execute("SELECT * FROM budgets")] if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='budgets'").fetchone() else []
    finally:
        conn.close()
    if not {"id", "amount", "category", "timestamp"} <= cols:
        raise ValueError(f"舊資料表欄位不符：{sorted(cols)}")

    done = set(session.scalars(select(LegacyImport.legacy_id)))
    claimed: set[int] = set(session.scalars(select(LegacyImport.matched_transaction_id).where(
        LegacyImport.result == "deduped", LegacyImport.matched_transaction_id.is_not(None))))
    first_month = None
    for r in rows:
        amount = r["amount"]
        cents = round(float(amount) * 100) if not isinstance(amount, int) else amount * 100
        r["cents"] = cents
        plan.legacy_total_rows += 1
        plan.legacy_total_cents += cents
        d = Decision(r, "", "", category=CATEGORY_MAP.get(r["category"] or "", None),
                     payment=(r.get("payment_method") or None), local_date=local_date_of(r["timestamp"]),
                     cents=cents)
        first_month = min(first_month or d.local_date[:7], d.local_date[:7])
        if r["id"] in done:
            d.result, d.reason = "skipped_existing", "先前已匯入"
        else:
            d.result, d.reason, d.matched = _invoice_tx(session, r, same_day_is_duplicate)
            if d.result == "deduped" and d.matched is not None:
                if d.matched.id in claimed:
                    # the same invoice already absorbed another legacy row: two real purchases
                    d.result = "uncertain"
                    d.reason = f"對應的發票交易#{d.matched.id} 已被另一筆舊帳對應，可能是兩次消費"
                else:
                    claimed.add(d.matched.id)
            if d.category is None:
                d.reason = (d.reason + "；" if d.reason else "") + f"舊分類「{r['category']}」無對應，列入待分類"
        plan.decisions.append(d)

    if done:
        # budgets are carried over on the first import only: a re-run must not bring back
        # a budget the owner has since changed or deleted
        budgets = []
    for b in budgets:
        scope = b["scope"]
        cents = int(b["monthly_limit"]) * 100
        if scope == "overall":
            plan.budgets.append(("overall", cents, first_month or datetime.now(TZ).strftime("%Y-%m")))
        elif scope in CATEGORY_MAP:
            plan.budgets.append((CATEGORY_MAP[scope], cents, first_month or datetime.now(TZ).strftime("%Y-%m")))
        else:
            plan.budget_notes.append(f"預算範圍「{scope}」無對應分類，未匯入")
    return plan


def apply_plan(session: Session, plan: Plan) -> dict[str, int]:
    cats = {c.name: c.id for c in session.scalars(select(Category))}
    methods = {m.name: m.id for m in session.scalars(select(PaymentMethod))}
    now = now_ts()
    counts = {"imported": 0, "deduped": 0, "uncertain": 0, "skipped_existing": 0}
    for d in plan.decisions:
        counts[d.result] += 1
        if d.result == "skipped_existing":
            continue
        r = d.legacy
        tx = None
        if d.result in ("imported", "uncertain"):
            cat_id = cats.get(d.category) if d.category else None
            tx = Transaction(
                type="expense", amount_cents=d.cents, occurred_at=int(r["timestamp"]), local_date=d.local_date,
                category_id=cat_id, payment_method_id=methods.get(d.payment) if d.payment else None,
                merchant_name=(r.get("where_text") or "").strip()[:200], note=(r.get("why_text") or "").strip()[:2000],
                source="legacy", category_source="manual" if cat_id else "none",
                category_reason=f"舊帳分類「{r['category']}」" if cat_id else "",
                is_reviewed=d.result == "imported", status="active", amount_edited=False,
                review_flag="legacy_maybe_duplicate" if d.result == "uncertain" else None,
                created_at=int(r.get("created_at") or now), updated_at=now)
            session.add(tx)
            session.flush()
        legacy_clean = {k: v for k, v in r.items() if k != "cents"}
        session.add(LegacyImport(legacy_id=int(r["id"]), result=d.result, transaction_id=tx.id if tx else None,
                                 matched_transaction_id=d.matched.id if d.matched else None, reason=d.reason[:300],
                                 legacy_json=json.dumps(legacy_clean, ensure_ascii=False), imported_at=now))
    for scope_label, cents, eff in plan.budgets:
        scope = "overall" if scope_label == "overall" else str(cats[scope_label])
        exists = session.scalars(select(Budget).where(Budget.scope == scope, Budget.effective_from == eff)).first()
        if exists is None:
            session.add(Budget(scope=scope, monthly_limit_cents=cents, effective_from=eff))
    session.flush()
    return counts
