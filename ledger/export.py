"""Exports (spec §2.1, §9): CSV in UTF-8 with BOM so Excel shows Chinese correctly, and
a full JSON dump of everything the owner would need to rebuild the ledger elsewhere."""

from __future__ import annotations

import csv
import io
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ledger.models import (
    Budget,
    Category,
    CategoryRule,
    Invoice,
    LegacyImport,
    PaymentMethod,
    RecurringExpense,
    Transaction,
)
from ledger.money import cents_to_input
from ledger.timeutil import format_local, now_ts, utc_iso

STATUS = {"active": "計入", "draft": "待確認", "excluded": "排除", "deleted": "已刪除"}
SOURCE = {"invoice": "發票", "manual": "手動", "recurring": "固定", "legacy": "舊帳"}
CSV_COLUMNS = ["日期", "店家", "分類", "付款方式", "金額", "類型", "來源", "狀態", "備註", "發票號碼", "期別", "交易ID"]


def _cell(value: str) -> str:
    """Neutralise spreadsheet formulas (CSV injection): merchant names come from outside."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def _tx_query(include_deleted: bool, start: str | None, end: str | None):
    stmt = select(Transaction).options(selectinload(Transaction.category), selectinload(Transaction.payment_method),
                                       selectinload(Transaction.invoice))
    if not include_deleted:
        stmt = stmt.where(Transaction.status != "deleted")
    if start:
        stmt = stmt.where(Transaction.local_date >= start)
    if end:
        stmt = stmt.where(Transaction.local_date < end)
    return stmt.order_by(Transaction.local_date, Transaction.occurred_at, Transaction.id)


def transactions_csv(session: Session, start: str | None = None, end: str | None = None,
                     include_deleted: bool = False) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(CSV_COLUMNS)
    for t in session.scalars(_tx_query(include_deleted, start, end)):
        w.writerow([
            t.local_date, _cell(t.merchant_name), t.category.name if t.category else "未分類",
            t.payment_method.name if t.payment_method else "未標記", cents_to_input(t.signed_cents),
            "退款" if t.type == "refund" else "支出", SOURCE.get(t.source, t.source), STATUS.get(t.status, t.status),
            _cell(t.note), t.invoice.invoice_number if t.invoice else "", t.invoice.period if t.invoice else "", t.id,
        ])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def _row(obj, skip: tuple[str, ...] = ()) -> dict[str, Any]:
    return {c.key: getattr(obj, c.key) for c in obj.__table__.columns if c.key not in skip}


def full_json(session: Session) -> bytes:
    invoices = session.scalars(select(Invoice).options(selectinload(Invoice.items)).order_by(Invoice.id)).all()
    data = {
        "format": "ledger-export/1",
        "exported_at": utc_iso(now_ts()),
        "exported_at_local": format_local(now_ts()),
        "money_unit": "cents (TWD)",
        "categories": [_row(c) for c in session.scalars(select(Category).order_by(Category.id))],
        "payment_methods": [_row(m) for m in session.scalars(select(PaymentMethod).order_by(PaymentMethod.id))],
        "category_rules": [_row(r) for r in session.scalars(select(CategoryRule).order_by(CategoryRule.id))],
        "budgets": [_row(b) for b in session.scalars(select(Budget).order_by(Budget.id))],
        "recurring_expenses": [_row(r) for r in session.scalars(select(RecurringExpense).order_by(RecurringExpense.id))],
        "transactions": [_row(t) for t in session.scalars(select(Transaction).order_by(Transaction.id))],
        "invoices": [dict(_row(i, skip=("raw_json",)), raw=json.loads(i.raw_json), items=[_row(x) for x in i.items])
                     for i in invoices],
        "legacy_imports": [_row(x) for x in session.scalars(select(LegacyImport).order_by(LegacyImport.id))],
    }
    return json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
