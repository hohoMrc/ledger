from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from ledger import db
from ledger.classify import remember_merchant
from ledger.models import AlertLog, Category, Invoice, SyncRun, Transaction
from ledger.sync import run_sync
from tests.fakes import AUTH, FakeSource, factory_for, failing_factory, make_invoice, twin


def sync(db_url, source, periods=("11512",), mode="manual", push=None):
    return asyncio.run(run_sync(list(periods) if periods else None, mode=mode,
                                source_factory=factory_for(source), push=push, db_url=db_url))


def count_of(db_url, model, *where):
    with db.session_scope(db_url) as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


def cat_id(db_url, name):
    with db.session_scope(db_url) as s:
        return s.scalar(select(Category.id).where(Category.name == name))


def test_exact_duplicates_collapse_and_resync_is_idempotent(db_url):
    a = make_invoice("AA00000001", category="restaurant")
    b = make_invoice("AA00000002", price="85")
    src = FakeSource({"11512": [a, twin(a), b, twin(b), make_invoice("AA00000003", price="40")]})
    r = sync(db_url, src)
    p = r.periods[0]
    assert (p.status, p.fetched, p.unique, p.duplicates, p.inserted) == ("success", 5, 3, 2, 3)
    assert src.calls == [("11512", 1), ("11512", 2), ("11512", 3)]  # every page read
    assert count_of(db_url, Transaction) == 3

    r2 = sync(db_url, src)
    assert (r2.periods[0].inserted, r2.periods[0].updated) == (0, 0)
    assert count_of(db_url, Transaction) == 3
    with db.session_scope(db_url) as s:
        run = s.scalars(select(SyncRun).order_by(SyncRun.id.desc())).first()
        assert (run.status, run.duplicate_count, run.unique_count) == ("success", 2, 3)


def test_default_periods_come_from_the_server(db_url):
    src = FakeSource({"11512": [make_invoice("AA00000001")], "11510": [make_invoice("AA00000009")]})
    r = sync(db_url, src, periods=None)
    assert [p.period for p in r.periods] == ["11512", "11510"]


def test_zero_and_foreign_currency_amounts(db_url):
    src = FakeSource({"11512": [make_invoice("AA00000001", price="0"),
                                make_invoice("AA00000002", price="20", local_price="640", currency="USD")]})
    sync(db_url, src)
    with db.session_scope(db_url) as s:
        amounts = {t.invoice.invoice_number: t.amount_cents for t in s.scalars(select(Transaction))}
        usd = s.scalars(select(Invoice).where(Invoice.currency == "USD")).one()
        assert usd.original_amount == "20"
    assert amounts == {"AA00000001": 0, "AA00000002": 64000}


def test_count_mismatch_is_partial_and_marks_nothing_missing(db_url):
    sync(db_url, FakeSource({"11512": [make_invoice("AA00000001"), make_invoice("AA00000002")]}))
    r = sync(db_url, FakeSource({"11512": [make_invoice("AA00000001")]}, total_override={"11512": 2}))
    assert r.periods[0].status == "partial" and "不一致" in r.periods[0].error
    assert count_of(db_url, Invoice, Invoice.missing_since.is_not(None)) == 0
    assert count_of(db_url, Transaction, Transaction.status == "active") == 2


def test_vanished_invoice_is_flagged_not_deleted(db_url):
    sync(db_url, FakeSource({"11512": [make_invoice("AA00000001"), make_invoice("AA00000002")]}))
    r = sync(db_url, FakeSource({"11512": [make_invoice("AA00000001")]}))
    assert r.periods[0].missing == 1
    with db.session_scope(db_url) as s:
        gone = s.scalars(select(Invoice).where(Invoice.invoice_number == "AA00000002")).one()
        assert gone.missing_since is not None
        assert s.scalars(select(Transaction).where(Transaction.invoice_id == gone.id)).one().status == "active"
    sync(db_url, FakeSource({"11512": [make_invoice("AA00000001"), make_invoice("AA00000002")]}))
    assert count_of(db_url, Invoice, Invoice.missing_since.is_not(None)) == 0


def test_amount_change_follows_snapshot_unless_user_edited(db_url):
    sync(db_url, FakeSource({"11512": [make_invoice("AA00000001", price="100"), make_invoice("AA00000002", price="100")]}))
    with db.session_scope(db_url) as s:
        tx = s.scalars(select(Transaction).join(Invoice).where(Invoice.invoice_number == "AA00000002")).one()
        tx.amount_cents, tx.amount_edited = 9000, True
    sync(db_url, FakeSource({"11512": [make_invoice("AA00000001", price="80"), make_invoice("AA00000002", price="80")]}))
    with db.session_scope(db_url) as s:
        by_num = {t.invoice.invoice_number: t for t in s.scalars(select(Transaction))}
        assert (by_num["AA00000001"].amount_cents, by_num["AA00000001"].review_flag) == (8000, None)
        assert (by_num["AA00000002"].amount_cents, by_num["AA00000002"].review_flag) == (9000, "amount_changed")


def test_manual_category_survives_resync(db_url):
    sync(db_url, FakeSource({"11512": [make_invoice("AA00000001", category="restaurant")]}))
    other = cat_id(db_url, "其他")
    with db.session_scope(db_url) as s:
        tx = s.scalars(select(Transaction)).one()
        assert tx.category.name == "餐飲" and tx.category_source == "seller_category"
        tx.category_id, tx.category_source, tx.category_reason = other, "manual", "手動指定"
    changed = make_invoice("AA00000001", category="restaurant")
    changed["winning_status"] = "won"
    r = sync(db_url, FakeSource({"11512": [changed]}))
    assert r.periods[0].updated == 1
    with db.session_scope(db_url) as s:
        tx = s.scalars(select(Transaction)).one()
        assert (tx.category_id, tx.category_source) == (other, "manual")
        assert tx.invoice.winning_status == "won"


def test_same_number_different_seller_kept_and_flagged(db_url):
    src = FakeSource({"11512": [make_invoice("AA00000001", tax_id="11111111"),
                                make_invoice("AA00000001", tax_id="22222222")]})
    sync(db_url, src)
    with db.session_scope(db_url) as s:
        invs = s.scalars(select(Invoice)).all()
        assert len(invs) == 2 and all(i.duplicate_suspect for i in invs)
    assert count_of(db_url, Transaction) == 2


def test_month_boundary_uses_taipei(db_url):
    sync(db_url, FakeSource({"11512": [make_invoice("AA00000001", dt="2026-12-01 00:30:00 +0800")]}))
    with db.session_scope(db_url) as s:
        assert s.scalars(select(Transaction)).one().local_date == "2026-12-01"


def test_auth_failure_records_run_and_alerts_once_per_day(db_url):
    pushed = []
    for _ in range(2):
        r = asyncio.run(run_sync(["11512"], mode="daily", source_factory=failing_factory(AUTH),
                                 push=pushed.append, db_url=db_url))
        assert r.auth_failed and r.periods[0].status == "auth_failed"
    assert len(pushed) == 1 and "金鑰失效" in pushed[0]
    with db.session_scope(db_url) as s:
        runs = s.scalars(select(SyncRun)).all()
        assert [x.status for x in runs] == ["auth_failed", "auth_failed"]
        assert s.scalar(select(func.count()).select_from(AlertLog)) == 1


def test_existing_data_untouched_on_auth_failure(db_url):
    sync(db_url, FakeSource({"11512": [make_invoice("AA00000001")]}))
    asyncio.run(run_sync(["11512"], source_factory=failing_factory(AUTH), push=lambda t: None, db_url=db_url))
    assert count_of(db_url, Transaction, Transaction.status == "active") == 1


def test_three_failed_daily_runs_raise_sync_failing_alert(db_url):
    from ledger.mcp_client import SourceError
    pushed = []
    for _ in range(3):
        asyncio.run(run_sync(["11512"], mode="daily", source_factory=failing_factory(SourceError("timeout")),
                             push=pushed.append, db_url=db_url))
    assert len(pushed) == 1 and "連續 3 次" in pushed[0]


def test_invalid_period_rejected(db_url):
    with pytest.raises(ValueError):
        sync(db_url, FakeSource({}), periods=["11511"])


def test_rules_priority_and_remember_merchant(db_url):
    items = [{"id": 1, "name": "尿布", "total_price": "500.0000", "quantity": "1.0000", "unit_price": "500.0000"},
             {"id": 2, "name": "牛奶", "total_price": "60.0000", "quantity": "1.0000", "unit_price": "60.0000"}]
    sync(db_url, FakeSource({"11512": [make_invoice("AA00000001", tax_id="99999999", category="grocery", name="好市多")]}))
    with db.session_scope(db_url) as s:
        tx = s.scalars(select(Transaction)).one()
        assert tx.category.name == "購物"  # seller_category map
        kids = s.scalar(select(Category.id).where(Category.name == "育兒"))
        food = s.scalar(select(Category.id).where(Category.name == "餐飲"))
        from ledger.models import CategoryRule
        s.add_all([CategoryRule(match_type="item_keyword", pattern="尿布", category_id=kids, created_at=0),
                   CategoryRule(match_type="item_keyword", pattern="牛奶", category_id=food, created_at=0)])
        s.flush()
        tx.category_id, tx.category_source = kids, "manual"
        remember_merchant(s, tx, kids)
    sync(db_url, FakeSource({"11512": [
        make_invoice("AA00000001", tax_id="99999999", category="grocery", name="好市多"),
        make_invoice("AA00000002", tax_id="99999999", category="grocery", name="好市多"),
        make_invoice("AA00000003", tax_id="55555555", name="某某藥妝", items=items, price="560")]}))
    with db.session_scope(db_url) as s:
        by_num = {t.invoice.invoice_number: t for t in s.scalars(select(Transaction))}
        assert by_num["AA00000002"].category.name == "育兒"
        assert "統編 99999999" in by_num["AA00000002"].category_reason
        assert by_num["AA00000003"].category.name == "育兒"
        assert "多個分類命中" in by_num["AA00000003"].category_reason


def test_unknown_seller_category_goes_to_inbox(db_url):
    sync(db_url, FakeSource({"11512": [make_invoice("AA00000001", category="unknown")]}))
    with db.session_scope(db_url) as s:
        tx = s.scalars(select(Transaction)).one()
        assert tx.category_id is None and tx.category_source == "none"
