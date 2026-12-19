"""Invoice sync (spec §4.1). One sync_runs row per period.

- every page is read; fetched count must equal paging.total_count, else the period is
  'partial' and nothing is marked missing
- exact duplicates inside one response (same content, different server id) collapse to
  one record (§4.1 rule 4a); same number with different seller/time is kept twice and
  flagged duplicate_suspect (rule 4)
- an existing invoice only gets its snapshot refreshed; its transaction is never
  re-categorised, and an amount the user edited is flagged instead of overwritten
- 401/403 stops everything and raises one ops alert per 24h
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledger import alerts
from ledger.classify import apply_classification, classify_invoice
from ledger.config import get_settings
from ledger.db import session_scope
from ledger.mcp_client import (
    AuthError,
    InvoiceSource,
    PeriodFetch,
    SourceError,
    fetch_period,
    is_valid_period,
    open_mcp_source,
    previous_period,
)
from ledger.models import Invoice, InvoiceItem, SyncRun, Transaction
from ledger.money import AmountError, str_to_cents
from ledger.timeutil import local_date_of, now_ts, parse_mcp_datetime

log = logging.getLogger("ledger.sync")

SourceFactory = Callable[[], AbstractAsyncContextManager[InvoiceSource]]
FAILING_ALERT_THRESHOLD = 3


@dataclass
class PeriodResult:
    period: str
    status: str
    fetched: int = 0
    unique: int = 0
    duplicates: int = 0
    inserted: int = 0
    updated: int = 0
    missing: int = 0
    categorised: int = 0
    error: str = ""


@dataclass
class SyncResult:
    periods: list[PeriodResult] = field(default_factory=list)
    auth_failed: bool = False

    @property
    def ok(self) -> bool:
        return not self.auth_failed and all(p.status == "success" for p in self.periods)


# ---------- pure helpers ----------

def content_hash(record: dict[str, Any]) -> str:
    stripped = {k: v for k, v in record.items() if k != "id"}
    if isinstance(stripped.get("items"), list):
        stripped["items"] = [{k: v for k, v in i.items() if k != "id"} for i in stripped["items"]]
    if isinstance(stripped.get("carrier"), dict):
        stripped["carrier"] = {k: v for k, v in stripped["carrier"].items() if k != "id"}
    blob = json.dumps(stripped, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def collapse_duplicates(records: list[dict[str, Any]]) -> tuple[list[tuple[dict[str, Any], str]], int]:
    """Drop exact repeats (same content hash). Returns ([(record, hash)], dropped_count)."""
    seen: set[str] = set()
    out: list[tuple[dict[str, Any], str]] = []
    for record in records:
        digest = content_hash(record)
        if digest in seen:
            continue
        seen.add(digest)
        out.append((record, digest))
    return out, len(records) - len(out)


@dataclass
class ParsedInvoice:
    invoice_number: str
    period: str
    issued_at: int
    amount_cents: int
    original_amount: str
    currency: str
    seller_tax_id: str
    seller_name: str
    seller_parent_name: str
    seller_category: str
    carrier_type: str
    winning_status: str
    winning_amount_cents: int
    items: list[dict[str, Any]]


def parse_record(record: dict[str, Any], period: str) -> ParsedInvoice:
    seller = record.get("seller") or {}
    carrier = record.get("carrier") or {}
    local_price = record.get("local_price") or record.get("price") or "0"
    items = []
    for order, item in enumerate(record.get("items") or []):
        items.append({
            "name": str(item.get("name", "")),
            "quantity": str(item.get("quantity", "")),
            "unit_price_cents": str_to_cents(str(item.get("unit_price", "0"))),
            "subtotal_cents": str_to_cents(str(item.get("total_price", "0"))),
            "sort_order": order,
        })
    return ParsedInvoice(
        invoice_number=str(record["invoice_number"]),
        period=str(record.get("term") or period),
        issued_at=parse_mcp_datetime(record["invoice_datetime"]),
        amount_cents=str_to_cents(str(local_price)),
        original_amount=str(record.get("price", "")),
        currency=str(record.get("currency", "")),
        seller_tax_id=str(seller.get("tax_id") or ""),
        seller_name=str(seller.get("name") or ""),
        seller_parent_name=str(seller.get("parent_name") or ""),
        seller_category=str(seller.get("category") or ""),
        carrier_type=str(carrier.get("type") or ""),
        winning_status=str(record.get("winning_status") or ""),
        winning_amount_cents=int(record.get("winning_amount") or 0) * 100,
        items=items,
    )


# ---------- database side ----------

def _set_snapshot(inv: Invoice, p: ParsedInvoice, record: dict[str, Any], digest: str) -> None:
    inv.invoice_number = p.invoice_number
    inv.period = p.period
    inv.issued_at = p.issued_at
    inv.amount_cents = p.amount_cents
    inv.original_amount = p.original_amount
    inv.currency = p.currency
    inv.seller_tax_id = p.seller_tax_id
    inv.seller_name = p.seller_name
    inv.seller_parent_name = p.seller_parent_name
    inv.seller_category = p.seller_category
    inv.carrier_type = p.carrier_type
    inv.winning_status = p.winning_status
    inv.winning_amount_cents = p.winning_amount_cents
    inv.raw_json = json.dumps(record, ensure_ascii=False, sort_keys=True)
    inv.content_hash = digest
    inv.items = [InvoiceItem(**item) for item in p.items]


def _new_transaction(session: Session, inv: Invoice, now: int) -> Transaction:
    tx = Transaction(
        type="refund" if inv.amount_cents < 0 else "expense",
        amount_cents=abs(inv.amount_cents),
        occurred_at=inv.issued_at,
        local_date=local_date_of(inv.issued_at),
        merchant_name=inv.seller_name or inv.seller_parent_name,
        note="",
        source="invoice",
        invoice=inv,
        category_source="none",
        category_reason="",
        is_reviewed=False,
        status="active",
        amount_edited=False,
        created_at=now,
        updated_at=now,
    )
    session.add(tx)
    apply_classification(tx, classify_invoice(session, inv))
    return tx


def _refresh_transaction(session: Session, inv: Invoice, old_amount: int, now: int) -> None:
    tx = session.scalars(select(Transaction).where(Transaction.invoice_id == inv.id)).first()
    if tx is None:  # should not happen; recreate rather than lose the expense
        _new_transaction(session, inv, now)
        return
    if inv.amount_cents != old_amount:
        if tx.amount_edited:
            tx.review_flag = "amount_changed"
        else:
            tx.amount_cents = abs(inv.amount_cents)
            tx.type = "refund" if inv.amount_cents < 0 else "expense"
    if tx.occurred_at != inv.issued_at and not tx.amount_edited:
        tx.occurred_at = inv.issued_at
        tx.local_date = local_date_of(inv.issued_at)
    tx.updated_at = now


def store_period(session: Session, fetch: PeriodFetch, run: SyncRun, now: int) -> PeriodResult:
    result = PeriodResult(fetch.period, "success" if fetch.complete else "partial", fetched=len(fetch.invoices))
    records, result.duplicates = collapse_duplicates(fetch.invoices)
    result.unique = len(records)
    seen_ids: set[int] = set()

    for record, digest in records:
        try:
            parsed = parse_record(record, fetch.period)
        except (KeyError, ValueError, AmountError) as exc:
            result.status = "partial"
            result.error = f"有發票格式無法解析（{type(exc).__name__}），已略過"
            continue
        candidates = session.scalars(select(Invoice).where(
            Invoice.period == parsed.period, Invoice.invoice_number == parsed.invoice_number)).all()
        same = next((c for c in candidates if c.seller_tax_id == parsed.seller_tax_id
                     and c.issued_at == parsed.issued_at and c.id not in seen_ids), None)
        if same is not None:
            seen_ids.add(same.id)
            same.last_seen_at = now
            same.missing_since = None
            if same.content_hash != digest:
                old_amount = same.amount_cents
                _set_snapshot(same, parsed, record, digest)
                _refresh_transaction(session, same, old_amount, now)
                result.updated += 1
            continue

        inv = Invoice(first_seen_at=now, last_seen_at=now, duplicate_suspect=bool(candidates))
        _set_snapshot(inv, parsed, record, digest)
        session.add(inv)
        for other in candidates:
            other.duplicate_suspect = True
        session.flush()
        seen_ids.add(inv.id)
        tx = _new_transaction(session, inv, now)
        result.inserted += 1
        if tx.category_id is not None:
            result.categorised += 1

    if result.status == "success":
        stale = session.scalars(select(Invoice).where(
            Invoice.period == fetch.period, Invoice.missing_since.is_(None),
            Invoice.id.not_in(seen_ids) if seen_ids else Invoice.id.is_not(None))).all()
        for inv in stale:
            inv.missing_since = now
        result.missing = len(stale)
    return result


def _finish_run(run: SyncRun, r: PeriodResult) -> None:
    run.finished_at = now_ts()
    run.status = r.status
    run.fetched_count, run.unique_count, run.duplicate_count = r.fetched, r.unique, r.duplicates
    run.inserted_count, run.updated_count, run.missing_count = r.inserted, r.updated, r.missing
    run.categorised_count = r.categorised
    run.error_summary = r.error[:500]


def _check_failing_streak(session: Session, push) -> None:
    last = session.scalars(select(SyncRun).where(SyncRun.mode == "daily").order_by(SyncRun.id.desc())
                           .limit(FAILING_ALERT_THRESHOLD)).all()
    if len(last) == FAILING_ALERT_THRESHOLD and all(r.status in ("failed", "partial") for r in last):
        alerts.send_ops_alert(session, "sync_failing",
                              f"發票同步連續 {FAILING_ALERT_THRESHOLD} 次未完成，最近錯誤：{last[0].error_summary[:120]}",
                              push=push)


async def run_sync(periods: list[str] | None = None, mode: str = "manual",
                   source_factory: SourceFactory | None = None, push: alerts.PushFn | None = None,
                   db_url: str | None = None) -> SyncResult:
    settings = get_settings()
    factory = source_factory or (lambda: open_mcp_source(settings.invoice_mcp_url, settings.invoice_mcp_token))
    for p in periods or []:
        if not is_valid_period(p):
            raise ValueError(f"期別格式錯誤：{p}（需為民國年 3 碼 + 偶數月 2 碼，例如 11512）")

    result = SyncResult()
    targets: list[str] = list(periods or [])
    open_run_ids: list[int] = []

    try:
        async with factory() as source:
            if not targets:
                current = await source.current_period()
                targets = [current, previous_period(current)]
            for period in targets:
                with session_scope(db_url) as session:
                    run = SyncRun(started_at=now_ts(), period=period, mode=mode, status="running")
                    session.add(run)
                    session.flush()
                    run_id = run.id
                open_run_ids.append(run_id)
                try:
                    fetch = await fetch_period(source, period)
                except AuthError:
                    raise
                except SourceError as exc:
                    pr = PeriodResult(period, "failed", error=str(exc))
                else:
                    with session_scope(db_url) as session:
                        pr = store_period(session, fetch, session.get(SyncRun, run_id), now_ts())
                        if not fetch.complete and not pr.error:
                            pr.error = f"取得 {len(fetch.invoices)} 筆，與 total_count {fetch.total_count} 不一致"
                with session_scope(db_url) as session:
                    _finish_run(session.get(SyncRun, run_id), pr)
                open_run_ids.remove(run_id)
                result.periods.append(pr)
    except (AuthError, SourceError) as exc:
        status = "auth_failed" if isinstance(exc, AuthError) else "failed"
        result.auth_failed = status == "auth_failed"
        message = str(exc)
        with session_scope(db_url) as session:
            done = {p.period for p in result.periods}
            for run_id in open_run_ids:  # period that was in flight
                run = session.get(SyncRun, run_id)
                pr = PeriodResult(run.period, status, error=message)
                _finish_run(run, pr)
                result.periods.append(pr)
                done.add(run.period)
            for period in [t for t in targets if t not in done] or ([] if done else ["?"]):
                run = SyncRun(started_at=now_ts(), period=period, mode=mode, status=status)
                pr = PeriodResult(period, status, error=message)
                _finish_run(run, pr)
                session.add(run)
                result.periods.append(pr)
            if status == "auth_failed":
                alerts.send_ops_alert(session, "mcp_auth_failed", message, push=push)

    if mode == "daily" and not result.auth_failed:
        with session_scope(db_url) as session:
            _check_failing_streak(session, push)
    return result


def run_sync_blocking(**kwargs) -> SyncResult:
    return asyncio.run(run_sync(**kwargs))
