from sqlalchemy import inspect, select, text

from ledger import db
from ledger.models import Category, PaymentMethod, SellerCategoryMap


def test_migrations_create_tables_and_seed(db_url, session):
    tables = set(inspect(db.get_engine(db_url)).get_table_names())
    assert {"invoices", "invoice_items", "transactions", "categories", "payment_methods", "category_rules",
            "budgets", "recurring_expenses", "sync_runs", "monthly_reports", "seller_category_map",
            "alert_log"} <= tables
    names = session.scalars(select(Category.name).order_by(Category.sort_order)).all()
    assert names == ["餐飲", "交通", "購物", "居家", "醫療健康", "娛樂", "育兒", "訂閱服務", "保險稅費", "其他"]
    assert session.scalars(select(PaymentMethod.name).order_by(PaymentMethod.sort_order)).all() == [
        "現金", "國泰", "富邦", "台新", "永豐"]
    assert session.get(SellerCategoryMap, "unknown") is None


def test_sqlite_runs_in_wal_mode(db_url, session):
    assert session.execute(text("PRAGMA journal_mode")).scalar() == "wal"
    assert session.execute(text("PRAGMA foreign_keys")).scalar() == 1


def test_invoice_number_is_not_unique(db_url):
    indexes = inspect(db.get_engine(db_url)).get_indexes("invoices")
    idx = next(i for i in indexes if i["name"] == "ix_invoices_period_number")
    assert idx["column_names"] == ["period", "invoice_number"] and not idx["unique"]
