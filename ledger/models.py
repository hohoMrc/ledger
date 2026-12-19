"""Schema (spec §5). Money is *_cents INTEGER; times are UTC epoch seconds.

Additions beyond the spec, all small and documented in the Phase 1 report:
- invoices.original_amount / seller_parent_name / carrier_type (real MCP fields, §5.1 mapping)
- transactions.amount_edited / review_flag (needed to implement §4.1 rule 7)
- seller_category_map (the mapping table §6 rule 5 asks to maintain)
- sync_runs.mode / unique_count / duplicate_count / missing_count (§4.1 rules 4a, 6)
- alert_log (24h de-dupe of LINE ops alerts, §4.1 rule 9)
Phase 2:
- transactions.recurring_id + status 'draft' (§2.1 固定支出「先產生待確認草稿」)
- monthly_reports.last_attempt_at (§8 retry backoff)
- legacy_imports (§11: every legacy row's fate is auditable, one row per legacy id)
"""

from __future__ import annotations

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class AppSetting(Base):
    """Small key/value settings changed from the web UI (e.g. feature switches, fix L8)."""
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(200))
    updated_at: Mapped[int] = mapped_column(Integer)


class Category(Base):
    __tablename__ = "categories"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(40), unique=True)
    icon: Mapped[str] = mapped_column(String(20), default="")
    color: Mapped[str] = mapped_column(String(9), default="#9AA3B2")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class PaymentMethod(Base):
    __tablename__ = "payment_methods"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(40), unique=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class CategoryRule(Base):
    __tablename__ = "category_rules"
    id: Mapped[int] = mapped_column(primary_key=True)
    match_type: Mapped[str] = mapped_column(String(20))  # seller_tax_id | merchant_keyword | item_keyword
    pattern: Mapped[str] = mapped_column(String(200))
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    payment_method_id: Mapped[int | None] = mapped_column(ForeignKey("payment_methods.id"), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    hit_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[int] = mapped_column(Integer)

    category: Mapped[Category] = relationship()
    payment_method: Mapped[PaymentMethod | None] = relationship()

    __table_args__ = (UniqueConstraint("match_type", "pattern", name="uq_rule_match"),)


class SellerCategoryMap(Base):
    __tablename__ = "seller_category_map"
    seller_category: Mapped[str] = mapped_column(String(40), primary_key=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))

    category: Mapped[Category] = relationship()


class Budget(Base):
    __tablename__ = "budgets"
    id: Mapped[int] = mapped_column(primary_key=True)
    scope: Mapped[str] = mapped_column(String(20))  # "overall" or str(category_id)
    monthly_limit_cents: Mapped[int] = mapped_column(Integer)
    effective_from: Mapped[str] = mapped_column(String(7))  # YYYY-MM

    __table_args__ = (UniqueConstraint("scope", "effective_from", name="uq_budget_scope_month"),)


class RecurringExpense(Base):
    __tablename__ = "recurring_expenses"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    amount_cents: Mapped[int] = mapped_column(Integer)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"), nullable=True)
    payment_method_id: Mapped[int | None] = mapped_column(ForeignKey("payment_methods.id"), nullable=True)
    day_of_month: Mapped[int] = mapped_column(Integer)
    auto_post: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_generated_month: Mapped[str | None] = mapped_column(String(7), nullable=True)


class Invoice(Base):
    """Read-only snapshot of what MCP returned (spec §5.1)."""

    __tablename__ = "invoices"
    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_number: Mapped[str] = mapped_column(String(20))
    period: Mapped[str] = mapped_column(String(5))
    issued_at: Mapped[int] = mapped_column(Integer)
    amount_cents: Mapped[int] = mapped_column(Integer)
    original_amount: Mapped[str] = mapped_column(String(32))
    currency: Mapped[str] = mapped_column(String(8))
    seller_tax_id: Mapped[str] = mapped_column(String(16), default="")
    seller_name: Mapped[str] = mapped_column(String(200), default="")
    seller_parent_name: Mapped[str] = mapped_column(String(200), default="")
    seller_category: Mapped[str] = mapped_column(String(40), default="")
    carrier_type: Mapped[str] = mapped_column(String(20), default="")
    winning_status: Mapped[str] = mapped_column(String(20), default="")
    winning_amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    raw_json: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    duplicate_suspect: Mapped[bool] = mapped_column(Boolean, default=False)
    first_seen_at: Mapped[int] = mapped_column(Integer)
    last_seen_at: Mapped[int] = mapped_column(Integer)
    missing_since: Mapped[int | None] = mapped_column(Integer, nullable=True)

    items: Mapped[list[InvoiceItem]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan", order_by="InvoiceItem.sort_order"
    )

    # Not UNIQUE on purpose: spec §4.1 rule 4 (numbers can repeat across years / re-issues).
    __table_args__ = (Index("ix_invoices_period_number", "period", "invoice_number"),)


class InvoiceItem(Base):
    __tablename__ = "invoice_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(300))
    quantity: Mapped[str] = mapped_column(String(32))
    unit_price_cents: Mapped[int] = mapped_column(Integer)
    subtotal_cents: Mapped[int] = mapped_column(Integer)
    sort_order: Mapped[int] = mapped_column(Integer)

    invoice: Mapped[Invoice] = relationship(back_populates="items")


class Transaction(Base):
    """The editable ledger entry (spec §5.3)."""

    __tablename__ = "transactions"
    id: Mapped[int] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(10), default="expense")  # expense | refund
    amount_cents: Mapped[int] = mapped_column(Integer)
    occurred_at: Mapped[int] = mapped_column(Integer)
    local_date: Mapped[str] = mapped_column(String(10), index=True)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"), nullable=True, index=True)
    payment_method_id: Mapped[int | None] = mapped_column(ForeignKey("payment_methods.id"), nullable=True)
    merchant_name: Mapped[str] = mapped_column(String(200), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(10))  # invoice | manual | recurring | legacy
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id"), nullable=True, unique=True)
    recurring_id: Mapped[int | None] = mapped_column(ForeignKey("recurring_expenses.id"), nullable=True)
    category_source: Mapped[str] = mapped_column(String(20), default="none")
    category_reason: Mapped[str] = mapped_column(String(300), default="")
    is_reviewed: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(10), default="active")  # active | draft | excluded | deleted
    amount_edited: Mapped[bool] = mapped_column(Boolean, default=False)
    review_flag: Mapped[str | None] = mapped_column(String(40), nullable=True)  # e.g. amount_changed
    created_at: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[int] = mapped_column(Integer)

    category: Mapped[Category | None] = relationship()
    payment_method: Mapped[PaymentMethod | None] = relationship()
    invoice: Mapped[Invoice | None] = relationship()

    __table_args__ = (Index("ix_transactions_status_date", "status", "local_date"),)

    @property
    def signed_cents(self) -> int:
        return -self.amount_cents if self.type == "refund" else self.amount_cents


class SyncRun(Base):
    __tablename__ = "sync_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[int] = mapped_column(Integer)
    finished_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    period: Mapped[str] = mapped_column(String(5))
    mode: Mapped[str] = mapped_column(String(10))  # daily | manual | backfill
    fetched_count: Mapped[int] = mapped_column(Integer, default=0)
    unique_count: Mapped[int] = mapped_column(Integer, default=0)
    duplicate_count: Mapped[int] = mapped_column(Integer, default=0)
    inserted_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_count: Mapped[int] = mapped_column(Integer, default=0)
    missing_count: Mapped[int] = mapped_column(Integer, default=0)
    categorised_count: Mapped[int] = mapped_column(Integer, default=0)  # new invoices auto-categorised
    status: Mapped[str] = mapped_column(String(12), default="running")  # running|success|partial|failed|auth_failed
    error_summary: Mapped[str] = mapped_column(Text, default="")


class MonthlyReport(Base):
    __tablename__ = "monthly_reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    month: Mapped[str] = mapped_column(String(7), unique=True)
    payload_json: Mapped[str] = mapped_column(Text, default="")
    sent_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    line_message_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")


class LegacyImport(Base):
    """One row per legacy `expenses.id`: what happened to it and why (spec §10 Phase 2 #3)."""

    __tablename__ = "legacy_imports"
    id: Mapped[int] = mapped_column(primary_key=True)
    legacy_id: Mapped[int] = mapped_column(Integer, unique=True)
    result: Mapped[str] = mapped_column(String(12))  # imported | deduped | uncertain
    transaction_id: Mapped[int | None] = mapped_column(ForeignKey("transactions.id"), nullable=True)
    matched_transaction_id: Mapped[int | None] = mapped_column(ForeignKey("transactions.id"), nullable=True)
    reason: Mapped[str] = mapped_column(String(300), default="")
    legacy_json: Mapped[str] = mapped_column(Text)
    imported_at: Mapped[int] = mapped_column(Integer)


class AlertLog(Base):
    __tablename__ = "alert_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    created_at: Mapped[int] = mapped_column(Integer)
    sent: Mapped[bool] = mapped_column(Boolean, default=False)
    detail: Mapped[str] = mapped_column(Text, default="")
