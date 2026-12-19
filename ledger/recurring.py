"""Recurring expenses (spec §2.1, §10 Phase 2 #4).

Each active rule produces one transaction per month on `day_of_month` (clamped to the
month's last day, so 31 works in February). `auto_post=True` posts it straight into the
ledger; otherwise it is a `draft` that counts nowhere until confirmed.

Idempotent: `last_generated_month` is advanced in the same unit of work as the insert,
so running twice a day, or catching up after the host was off, never duplicates.
A rule never back-fills months before it was created.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledger.models import RecurringExpense, Transaction
from ledger.timeutil import days_in_month, local_date_of, now_ts, shift_month, today_local, ts_from_local

log = logging.getLogger("ledger.recurring")


def due_date(year: int, month: int, day_of_month: int) -> date:
    return date(year, month, min(day_of_month, days_in_month(year, month)))


def _month_key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def start_month_for_new_rule(today: date, day_of_month: int) -> str:
    """`last_generated_month` for a rule created today: the month before the first one
    to generate. If this month's day has already passed, start from next month, so
    creating a rule never silently posts an expense dated in the past."""
    if due_date(today.year, today.month, day_of_month) < today:
        return _month_key(today.year, today.month)
    y, m = shift_month(today.year, today.month, -1)
    return _month_key(y, m)


def next_due(rule: RecurringExpense, today: date | None = None) -> date | None:
    if not rule.is_active:
        return None
    today = today or today_local()
    if rule.last_generated_month:
        ly, lm = (int(x) for x in rule.last_generated_month.split("-"))
        y, m = shift_month(ly, lm, 1)
    else:
        y, m = today.year, today.month
    return due_date(y, m, rule.day_of_month)


@dataclass
class Generated:
    rule_id: int
    name: str
    local_date: str
    status: str
    amount_cents: int


def run_daily(session: Session, today: date | None = None) -> list[Generated]:
    """The daily job's entry point: nothing is generated while the 固定支出 switch is off."""
    from ledger import features

    if not features.is_enabled(session, features.RECURRING):
        return []
    return generate_due(session, today)


def generate_due(session: Session, today: date | None = None) -> list[Generated]:
    today = today or today_local()
    out: list[Generated] = []
    rules = session.scalars(select(RecurringExpense).where(RecurringExpense.is_active)
                            .order_by(RecurringExpense.id)).all()
    for rule in rules:
        # catch up month by month, but at most 12 months, in case the host was off for long
        for _ in range(12):
            d = next_due(rule, today)
            if d is None or d > today:
                break
            now = now_ts()
            occurred = ts_from_local(d)
            status = "active" if rule.auto_post else "draft"
            session.add(Transaction(
                type="expense", amount_cents=rule.amount_cents, occurred_at=occurred,
                local_date=local_date_of(occurred), category_id=rule.category_id,
                payment_method_id=rule.payment_method_id, merchant_name=rule.name, note="",
                source="recurring", recurring_id=rule.id,
                category_source="manual" if rule.category_id else "none",
                category_reason="固定支出設定" if rule.category_id else "",
                is_reviewed=bool(rule.auto_post), status=status, amount_edited=False,
                created_at=now, updated_at=now))
            rule.last_generated_month = _month_key(d.year, d.month)
            session.flush()
            out.append(Generated(rule.id, rule.name, d.isoformat(), status, rule.amount_cents))
            log.info("recurring rule=%s date=%s status=%s", rule.id, d.isoformat(), status)
    return out
