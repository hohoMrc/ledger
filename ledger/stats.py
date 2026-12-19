"""Read-side queries for the dashboard. Only status='active' transactions count;
refunds count negative. Month = Asia/Taipei local_date range."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ledger.models import Budget, Category, Invoice, SyncRun, Transaction
from ledger.timeutil import days_in_month, month_range, shift_month, today_local

SIGNED = case((Transaction.type == "refund", -Transaction.amount_cents), else_=Transaction.amount_cents)


def _in_month(year: int, month: int):
    start, end = month_range(year, month)
    return (Transaction.status == "active", Transaction.local_date >= start, Transaction.local_date < end)


def month_total(session: Session, year: int, month: int) -> tuple[int, int]:
    total, n = session.execute(select(func.coalesce(func.sum(SIGNED), 0), func.count())
                               .where(*_in_month(year, month))).one()
    return int(total), int(n)


@dataclass
class CategoryShare:
    name: str
    color: str
    cents: int
    pct: float
    category_id: int | None


def by_category(session: Session, year: int, month: int) -> list[CategoryShare]:
    rows = session.execute(
        select(Transaction.category_id, Category.name, Category.color, func.sum(SIGNED))
        .outerjoin(Category, Category.id == Transaction.category_id)
        .where(*_in_month(year, month))
        .group_by(Transaction.category_id, Category.name, Category.color)
    ).all()
    total = sum(max(int(r[3]), 0) for r in rows) or 1
    shares = [CategoryShare(r[1] or "未分類", r[2] or "#6B7280", int(r[3]), max(int(r[3]), 0) / total * 100, r[0])
              for r in rows]
    return sorted(shares, key=lambda s: s.cents, reverse=True)


@dataclass
class TrendPoint:
    key: str
    label: str
    cents: int
    current: bool


def trend(session: Session, year: int, month: int, months: int = 6) -> list[TrendPoint]:
    points = []
    for delta in range(-(months - 1), 1):
        y, m = shift_month(year, month, delta)
        points.append(TrendPoint(f"{y:04d}-{m:02d}", f"{m}月", month_total(session, y, m)[0], delta == 0))
    return points


def top_merchants(session: Session, year: int, month: int, limit: int = 5) -> list[tuple[str, int, int]]:
    name = func.coalesce(func.nullif(Transaction.merchant_name, ""), "（未填店家）")
    rows = session.execute(
        select(name, func.sum(SIGNED), func.count()).where(*_in_month(year, month))
        .group_by(name).order_by(func.sum(SIGNED).desc()).limit(limit)).all()
    return [(r[0], int(r[1]), int(r[2])) for r in rows]


def recent(session: Session, limit: int = 10) -> list[Transaction]:
    return list(session.scalars(select(Transaction).where(Transaction.status == "active")
                                .order_by(Transaction.local_date.desc(), Transaction.occurred_at.desc(),
                                          Transaction.id.desc()).limit(limit)))


def winners(session: Session, year: int, month: int) -> list[Invoice]:
    start, end = month_range(year, month)
    return list(session.scalars(select(Invoice).join(Transaction, Transaction.invoice_id == Invoice.id)
                                .where(Invoice.winning_amount_cents > 0, Transaction.local_date >= start,
                                       Transaction.local_date < end).order_by(Invoice.issued_at)))


def inbox_count(session: Session) -> int:
    return int(session.scalar(select(func.count()).select_from(Transaction).where(
        Transaction.status == "active", Transaction.category_id.is_(None))) or 0)


def attention_count(session: Session) -> int:
    """Transactions needing a decision: amount changed upstream, or an invoice that vanished
    or looks duplicated and has not been reviewed yet."""
    return int(session.scalar(
        select(func.count()).select_from(Transaction).outerjoin(Invoice, Invoice.id == Transaction.invoice_id)
        .where(Transaction.status == "active",
               (Transaction.review_flag.is_not(None))
               | (((Invoice.missing_since.is_not(None)) | (Invoice.duplicate_suspect.is_(True)))
                  & (Transaction.is_reviewed.is_(False))))) or 0)


def budget_for(session: Session, year: int, month: int, scope: str = "overall") -> int | None:
    key = f"{year:04d}-{month:02d}"
    b = session.scalars(select(Budget).where(Budget.scope == scope, Budget.effective_from <= key)
                        .order_by(Budget.effective_from.desc())).first()
    return b.monthly_limit_cents if b else None


def period_for_month(year: int, month: int) -> str:
    return f"{year - 1911:03d}{month + (month % 2):02d}"


@dataclass
class SyncStatus:
    last_run: SyncRun | None = None
    last_success_at: int | None = None
    auth_failed: bool = False
    month_period_status: str | None = None  # status of the latest run covering the viewed month
    problems: list[str] = field(default_factory=list)


def sync_status(session: Session, year: int, month: int) -> SyncStatus:
    st = SyncStatus()
    st.last_run = session.scalars(select(SyncRun).where(SyncRun.status != "running")
                                  .order_by(SyncRun.id.desc())).first()
    st.last_success_at = session.scalar(select(func.max(SyncRun.finished_at)).where(SyncRun.status == "success"))
    st.auth_failed = st.last_run is not None and st.last_run.status == "auth_failed"
    period = period_for_month(year, month)
    latest = session.scalars(select(SyncRun).where(SyncRun.period == period, SyncRun.status != "running")
                             .order_by(SyncRun.id.desc())).first()
    st.month_period_status = latest.status if latest else None
    if latest is not None and latest.status in ("partial", "failed"):
        st.problems.append(f"本月所屬發票期別（{period}）最近一次同步{'不完整' if latest.status == 'partial' else '失敗'}"
                           f"：{latest.error_summary or '原因未記錄'}")
    return st


@dataclass
class MonthView:
    year: int
    month: int
    total: int
    count: int
    prev_total: int
    prev_count: int
    daily_avg: int
    budget: int | None
    categories: list[CategoryShare]
    trend: list[TrendPoint]
    merchants: list[tuple[str, int, int]]
    winners: list[Invoice]

    @property
    def diff(self) -> int:
        return self.total - self.prev_total

    @property
    def diff_pct(self) -> float | None:
        return self.diff / self.prev_total * 100 if self.prev_total else None


def month_view(session: Session, year: int, month: int) -> MonthView:
    total, count = month_total(session, year, month)
    py, pm = shift_month(year, month, -1)
    prev_total, prev_count = month_total(session, py, pm)
    today = today_local()
    if (year, month) == (today.year, today.month):
        elapsed = today.day
    elif (year, month) > (today.year, today.month):
        elapsed = 1
    else:
        elapsed = days_in_month(year, month)
    return MonthView(year, month, total, count, prev_total, prev_count, total // max(elapsed, 1),
                     budget_for(session, year, month), by_category(session, year, month),
                     trend(session, year, month), top_merchants(session, year, month), winners(session, year, month))


# ---------- Phase 2: budgets, drafts, analysis ----------

def budgets_for_month(session: Session, year: int, month: int) -> dict[str, int]:
    """scope -> limit for the month (latest effective_from <= month; 0 means 'removed')."""
    key = f"{year:04d}-{month:02d}"
    out: dict[str, int] = {}
    for b in session.scalars(select(Budget).where(Budget.effective_from <= key).order_by(Budget.effective_from)):
        out[b.scope] = b.monthly_limit_cents
    return {k: v for k, v in out.items() if v > 0}


def draft_count(session: Session) -> int:
    return int(session.scalar(select(func.count()).select_from(Transaction)
                              .where(Transaction.status == "draft")) or 0)


def month_uncategorised(session: Session, year: int, month: int) -> int:
    return int(session.scalar(select(func.count()).select_from(Transaction)
                              .where(*_in_month(year, month), Transaction.category_id.is_(None))) or 0)


def _in_range(start: str, end: str):
    return (Transaction.status == "active", Transaction.local_date >= start, Transaction.local_date < end)


@dataclass
class Analysis:
    start_key: str
    end_key: str
    months: list[str]
    total: int
    category_matrix: list[dict]  # {name, color, id, cells: [cents per month], total}
    month_totals: list[int]
    merchants: list[tuple[str, int, int]]
    payments: list[tuple[str, int, int, float]]  # name, cents, count, pct
    coverage: list[tuple[str, int, int, float | None]]  # month, invoice cents, total cents, pct
    weekdays: list[tuple[str, int, int]]  # label, cents, count


WEEKDAYS = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]


def analysis(session: Session, start: tuple[int, int], end: tuple[int, int], merchant_limit: int = 15) -> Analysis:
    """Inclusive month range [start, end]."""
    months: list[str] = []
    y, m = start
    while (y, m) <= end and len(months) < 36:
        months.append(f"{y:04d}-{m:02d}")
        y, m = shift_month(y, m, 1)
    lo = months[0] + "-01"
    ey, em = shift_month(*end, 1)
    hi = f"{ey:04d}-{em:02d}-01"
    mon = func.substr(Transaction.local_date, 1, 7)

    rows = session.execute(
        select(Transaction.category_id, Category.name, Category.color, mon, func.sum(SIGNED))
        .outerjoin(Category, Category.id == Transaction.category_id)
        .where(*_in_range(lo, hi)).group_by(Transaction.category_id, Category.name, Category.color, mon)).all()
    cats: dict = {}
    for cid, name, color, mk, cents in rows:
        c = cats.setdefault(cid, {"id": cid, "name": name or "未分類", "color": color or "#6B7280",
                                  "cells": dict.fromkeys(months, 0)})
        c["cells"][mk] = int(cents)
    matrix = []
    for c in cats.values():
        cells = [c["cells"][k] for k in months]
        matrix.append({"id": c["id"], "name": c["name"], "color": c["color"], "cells": cells, "total": sum(cells)})
    matrix.sort(key=lambda c: c["total"], reverse=True)
    month_totals = [sum(c["cells"][i] for c in matrix) for i in range(len(months))]
    total = sum(month_totals)

    name = func.coalesce(func.nullif(Transaction.merchant_name, ""), "（未填店家）")
    merchants = [(r[0], int(r[1]), int(r[2])) for r in session.execute(
        select(name, func.sum(SIGNED), func.count()).where(*_in_range(lo, hi))
        .group_by(name).order_by(func.sum(SIGNED).desc()).limit(merchant_limit))]

    from ledger.models import PaymentMethod
    prow = session.execute(
        select(PaymentMethod.name, func.sum(SIGNED), func.count())
        .outerjoin(PaymentMethod, PaymentMethod.id == Transaction.payment_method_id)
        .where(*_in_range(lo, hi)).group_by(PaymentMethod.name).order_by(func.sum(SIGNED).desc())).all()
    pos = sum(max(int(r[1]), 0) for r in prow) or 1
    payments = [(r[0] or "未標記", int(r[1]), int(r[2]), max(int(r[1]), 0) / pos * 100) for r in prow]

    inv = dict(session.execute(select(mon, func.sum(SIGNED)).where(*_in_range(lo, hi), Transaction.source == "invoice")
                               .group_by(mon)).all())
    coverage = []
    for i, k in enumerate(months):
        t = month_totals[i]
        ic = int(inv.get(k, 0) or 0)
        coverage.append((k, ic, t, (ic / t * 100) if t > 0 else None))

    # SQLite strftime('%w'): 0 = Sunday. Map to Monday-first.
    wd = {int(r[0]): (int(r[1]), int(r[2])) for r in session.execute(
        select(func.strftime("%w", Transaction.local_date), func.sum(SIGNED), func.count())
        .where(*_in_range(lo, hi)).group_by(func.strftime("%w", Transaction.local_date)))}
    weekdays = [(WEEKDAYS[i], *wd.get((i + 1) % 7, (0, 0))) for i in range(7)]
    return Analysis(months[0], months[-1], months, total, matrix, month_totals, merchants, payments, coverage, weekdays)
