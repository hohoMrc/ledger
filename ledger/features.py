"""Optional features switched on and off in 設定 › 進階功能 (fix spec L8).

Two independent switches, stored in `app_settings` so they survive a restart:

- 預算 (`feature_budget_enabled`): display only — dashboard progress, the budget page
  section and the monthly report's budget block. Turning it off keeps every amount.
- 固定支出 (`feature_recurring_enabled`): when off, the daily job generates nothing; existing
  transactions and drafts are left alone. Turning it back on never back-fills the months
  it was off: each active rule restarts at its next due date.

A missing row means off (the default).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledger.models import AppSetting, RecurringExpense
from ledger.timeutil import now_ts, today_local

BUDGET = "feature_budget_enabled"
RECURRING = "feature_recurring_enabled"
LABELS = {BUDGET: "預算", RECURRING: "固定支出"}
DEFAULTS: dict[str, bool] = {BUDGET: False, RECURRING: False}


@dataclass(frozen=True)
class Flags:
    budget: bool
    recurring: bool

    @property
    def any(self) -> bool:
        return self.budget or self.recurring

    @property
    def label(self) -> str:
        if self.budget and self.recurring:
            return "預算與固定支出"
        return "預算" if self.budget else "固定支出"


def is_enabled(session: Session, key: str) -> bool:
    row = session.get(AppSetting, key)
    return DEFAULTS[key] if row is None else row.value == "1"


def flags(session: Session) -> Flags:
    return Flags(budget=is_enabled(session, BUDGET), recurring=is_enabled(session, RECURRING))


def set_enabled(session: Session, key: str, on: bool, today: date | None = None) -> None:
    if key not in DEFAULTS:
        raise KeyError(key)
    was = is_enabled(session, key)
    row = session.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key, value="0", updated_at=now_ts())
        session.add(row)
    row.value, row.updated_at = ("1" if on else "0"), now_ts()
    if key == RECURRING and on and not was:
        _restart_without_backfill(session, today or today_local())
    session.flush()


def _restart_without_backfill(session: Session, today: date) -> None:
    from ledger.recurring import start_month_for_new_rule

    for rule in session.scalars(select(RecurringExpense).where(RecurringExpense.is_active)):
        rule.last_generated_month = max(rule.last_generated_month or "",
                                        start_month_for_new_rule(today, rule.day_of_month))
