"""Fix spec ledger-fixes-20261219 (L2–L7)."""

from __future__ import annotations

import asyncio
import re

from sqlalchemy import func, select

from ledger import db, stats
from ledger.classify import apply_rules_to_uncategorised, preview_reclassify
from ledger.models import Category, CategoryRule, PaymentMethod, SyncRun, Transaction
from ledger.sync import run_sync
from tests.fakes import FakeSource, factory_for, make_invoice
from tests.test_web import client, login  # noqa: F401  (fixture + helper)


def sync(db_url, invoices, period="11512"):
    return asyncio.run(run_sync([period], source_factory=factory_for(FakeSource({period: invoices})), db_url=db_url))


def test_seed_rules_present_and_below_owner_rules(session):
    rules = session.scalars(select(CategoryRule)).all()
    patterns = {r.pattern: r.category.name for r in rules}
    assert patterns["睿太數位"] == "交通" and patterns["OpenAI"] == "訂閱服務" and patterns["蝦皮"] == "購物"
    assert patterns["冠星生活館"] == "居家" and patterns["統一超商"] == "餐飲"
    assert all(r.priority == -10 for r in rules)


def test_new_unknown_invoices_hit_seed_rules_and_hit_rate_is_recorded(db_url):
    sync(db_url, [
        make_invoice("AA00000001", name="睿太數位股份有限公司", tax_id="94243579", category="unknown"),
        make_invoice("AA00000002", name="竑穗興業股份有限公司台中交通局朝富營業處", tax_id="93459109"),
        make_invoice("AA00000003", name="某路邊停車", tax_id="1",
                     items=[{"id": 9, "name": "停車費用", "total_price": "30.0000", "quantity": "1.0000",
                             "unit_price": "30.0000"}], price="30"),
        make_invoice("AA00000004", name="神秘小店", tax_id="2"),
    ])
    with db.session_scope(db_url) as s:
        by = {t.invoice.invoice_number: t for t in s.scalars(select(Transaction))}
        assert by["AA00000001"].category.name == "交通" and "睿太數位" in by["AA00000001"].category_reason
        assert by["AA00000003"].category.name == "交通" and "品項含「停車」" in by["AA00000003"].category_reason
        assert by["AA00000004"].category_id is None
        run = s.scalars(select(SyncRun)).one()
        assert (run.inserted_count, run.categorised_count) == (4, 3)


def test_reclassify_dry_run_then_apply_skips_manual_uncategorised(db_url):
    sync(db_url, [make_invoice(f"AA0000000{i}", name=n, tax_id=str(i)) for i, n in
                  enumerate(["神秘甲", "神秘乙", "神秘丙"], 1)])
    with db.session_scope(db_url) as s:
        txs = s.scalars(select(Transaction).order_by(Transaction.id)).all()
        # owner explicitly left the third one uncategorised
        txs[2].category_source, txs[2].category_reason = "manual", "手動設為未分類"
        food = s.scalar(select(Category.id).where(Category.name == "餐飲"))
        s.add_all([CategoryRule(match_type="merchant_keyword", pattern="神秘", category_id=food, created_at=0)])
    with db.session_scope(db_url) as s:
        before = stats.inbox_count(s)
        p = preview_reclassify(s)
        assert (p.candidates, p.hits, p.by_category) == (2, 2, [("餐飲", 2)])
        assert stats.inbox_count(s) == before == 3  # dry run wrote nothing
    with db.session_scope(db_url) as s:
        assert apply_rules_to_uncategorised(s) == 2
    with db.session_scope(db_url) as s:
        assert stats.inbox_count(s) == 1
        left = s.scalars(select(Transaction).where(Transaction.category_id.is_(None))).one()
        assert left.category_reason == "手動設為未分類"


def test_inbox_grouped_count_consistent_and_group_assign(client, db_url):  # noqa: F811
    invs = [make_invoice(f"BB{i:08d}", name="甲店", tax_id="70000001", dt=f"2026-12-{i + 1:02d} 10:00:00 +0800")
            for i in range(5)]
    invs += [make_invoice(f"CC{i:08d}", name=f"店{i}", tax_id=f"8{i:07d}") for i in range(45)]
    sync(db_url, invs)
    token = login(client)
    page = client.get("/inbox").text
    assert "共 50 筆 · 46 家店" in page
    assert "顯示第 1–40 家（共 46 家、50 筆）" in page and "下一頁" in page
    assert "第 1 / 2 頁" in page
    assert re.search(r"待分類<span class=\"badge num\">50</span>", page)
    page2 = client.get("/inbox", params={"page": 2}).text
    assert "顯示第 41–46 家" in page2
    with db.session_scope(db_url) as s:
        fun = s.scalar(select(Category.id).where(Category.name == "娛樂"))
    r = client.post("/inbox-group", data={"csrf_token": token, "merchant": "甲店", "category_id": str(fun),
                                          "remember": "1", "page": "1"}, follow_redirects=True)
    assert "「甲店」5 筆已分類為「娛樂」" in r.text and "已記住這家店" in r.text
    assert "共 45 筆 · 45 家店" in r.text
    with db.session_scope(db_url) as s:
        assert s.scalar(select(func.count()).select_from(CategoryRule).where(CategoryRule.pattern == "70000001")) == 1
    # a later invoice from the same store is categorised automatically
    sync(db_url, invs + [make_invoice("DD00000001", name="甲店", tax_id="70000001")])
    with db.session_scope(db_url) as s:
        t = s.scalars(select(Transaction).join(Transaction.invoice).where(Transaction.merchant_name == "甲店")
                      .order_by(Transaction.id.desc())).first()
        assert t.category.name == "娛樂" and t.category_source == "rule"


def test_reclassify_page_and_post(client, db_url):  # noqa: F811
    sync(db_url, [make_invoice("AA00000001", name="新加坡商蝦皮娛樂電商有限公司台灣分公司", tax_id="56801904")])
    with db.session_scope(db_url) as s:
        tx = s.scalars(select(Transaction)).one()
        tx.category_id, tx.category_source, tx.category_reason = None, "none", ""  # as before the seed rules
    token = login(client)
    page = client.get("/reclassify").text
    assert "預計命中 <strong class=\"num\">1</strong> 筆" in page and "購物" in page
    r = client.post("/reclassify", data={"csrf_token": token}, follow_redirects=True)
    assert "已依規則分類 1 筆；待分類 1 → 0 筆" in r.text


def test_settings_shows_periods_hit_rate_and_mcp_title(client, db_url):  # noqa: F811
    asyncio.run(run_sync(None, source_factory=factory_for(FakeSource(
        {"11512": [make_invoice("AA00000001", name="統一超商股份有限公司")], "11510": []}, current="11512")),
        db_url=db_url))
    login(client)
    page = client.get("/settings").text
    assert "發票存摺 MCP 金鑰與同步" in page
    assert "MCP 目前期別＋上一期別（上次：<span class=\"num\">11512＋11510</span>）" in page
    assert "近 30 天新發票 1 張，自動分類 1 張（100%）" in page
    assert "抓取 1 · 新增 1 · 更新 0 · 未變 0 · 重複略過 0 · 自動分類 1" in page
    assert 'class="hex">#' in page  # colour shown as swatch + code


def test_quick_add_defaults_to_last_payment_method(client, db_url):  # noqa: F811
    token = login(client)
    with db.session_scope(db_url) as s:
        cash = s.scalar(select(PaymentMethod.id).where(PaymentMethod.name == "現金"))
        taishin = s.scalar(select(PaymentMethod.id).where(PaymentMethod.name == "台新"))
        food = s.scalar(select(Category.id).where(Category.name == "餐飲"))
    assert f'id="m{cash}" name="payment_method_id" value="{cash}" checked' in client.get("/add").text
    client.post("/add", data={"csrf_token": token, "amount": "80", "category_id": str(food),
                              "payment_method_id": str(taishin)})
    page = client.get("/add").text
    assert f'id="m{taishin}" name="payment_method_id" value="{taishin}" checked' in page
    assert 'id="m0" name="payment_method_id" value="" checked' not in page  # 未標記 still offered, not default


def test_batch_marks_payment_method_and_analysis_explains_unmarked(client, db_url):  # noqa: F811
    sync(db_url, [make_invoice("AA00000001", name="神秘甲", tax_id="1", dt="2026-12-02 10:00:00 +0800"),
                  make_invoice("AA00000002", name="神秘乙", tax_id="2", dt="2026-12-03 10:00:00 +0800")])
    token = login(client)
    with db.session_scope(db_url) as s:
        ids = [str(t.id) for t in s.scalars(select(Transaction))]
        cash = s.scalar(select(PaymentMethod.id).where(PaymentMethod.name == "現金"))
    page = client.get("/analysis", params={"start": "2026-12", "end": "2026-12"}).text
    assert "「未標記」占 100%" in page and "發票同步本身不含付款方式" in page
    assert "店家排行 Top 2" in page and "two-col" in page
    r = client.post("/transactions-batch", data={"csrf_token": token, "ids": ids, "category_id": "",
                                                  "payment_method_id": str(cash), "next": "/transactions"},
                    follow_redirects=True)
    assert "已將 2 筆設為付款方式「現金」" in r.text
    with db.session_scope(db_url) as s:
        assert {t.payment_method_id for t in s.scalars(select(Transaction))} == {cash}
        assert all(t.category_id is None for t in s.scalars(select(Transaction)))  # category untouched


def test_store_ranking_links_to_that_stores_transactions(client, db_url):  # noqa: F811
    sync(db_url, [
        make_invoice("AA00000001", name="甲店", tax_id="1", dt="2026-11-02 10:00:00 +0800", price="100"),
        make_invoice("AA00000002", name="甲店", tax_id="1", dt="2026-12-03 10:00:00 +0800", price="250"),
        make_invoice("AA00000003", name="甲店分店", tax_id="3", dt="2026-12-04 10:00:00 +0800", price="40"),
        make_invoice("AA00000004", name="乙店", tax_id="2", dt="2026-12-05 10:00:00 +0800", price="70"),
    ])
    login(client)
    page = client.get("/analysis", params={"start": "2026-11", "end": "2026-12"}).text
    assert 'href="/transactions?merchant=%E7%94%B2%E5%BA%97&amp;start=2026-11&amp;end=2026-12"' in page
    r = client.get("/transactions", params={"merchant": "甲店", "start": "2026-11", "end": "2026-12"}).text
    assert "2 筆" in r and "$350" in r and "店家：<strong>甲店</strong>" in r and "2026-11 – 2026-12" in r
    assert "甲店分店" not in r and "乙店" not in r  # exact store, not a substring match
    one_month = client.get("/transactions", params={"merchant": "甲店", "month": "2026-12"}).text
    assert "1 筆" in one_month and "$250" in one_month
    home = client.get("/", params={"month": "2026-12"}).text
    assert 'href="/transactions?merchant=%E7%94%B2%E5%BA%97&amp;month=2026-12"' in home


def test_dashboard_recent_opens_invoice_details(client, db_url):  # noqa: F811
    sync(db_url, [make_invoice("AA00000009", name="甲店", tax_id="1", dt="2026-12-03 10:00:00 +0800")])
    login(client)
    with db.session_scope(db_url) as s:
        tx_id = s.scalars(select(Transaction)).one().id
    home = client.get("/", params={"month": "2026-12"}).text
    assert f'hx-get="/transactions/{tx_id}/edit?next=%2F%3Fmonth%3D2026-12"' in home
    drawer = client.get(f"/transactions/{tx_id}/edit", params={"next": "/?month=2026-12"},
                        headers={"HX-Request": "true"}).text
    assert "發票 AA00000009" in drawer and "<table" in drawer  # invoice number and items


def test_transactions_sort_by_amount(client, db_url):  # noqa: F811
    sync(db_url, [make_invoice("AA00000011", name="中店", tax_id="1", dt="2026-12-03 10:00:00 +0800", price="250"),
                  make_invoice("AA00000012", name="大店", tax_id="2", dt="2026-12-01 10:00:00 +0800", price="900"),
                  make_invoice("AA00000013", name="小店", tax_id="3", dt="2026-12-05 10:00:00 +0800", price="30")])
    login(client)

    def order(**params):
        text = client.get("/transactions", params={"month": "2026-12", **params}).text
        return sorted(["中店", "大店", "小店"], key=text.index)

    assert order() == ["小店", "中店", "大店"]  # newest first (default)
    assert order(sort="date_asc") == ["大店", "中店", "小店"]
    assert order(sort="amount_desc") == ["大店", "中店", "小店"]
    assert order(sort="amount_asc") == ["小店", "中店", "大店"]
    assert order(sort="bogus") == ["小店", "中店", "大店"]
    # sort links keep the current filters and only swap `sort`
    page = client.get("/transactions", params={"month": "2026-12", "category": "none", "sort": "amount_desc"}).text
    assert 'href="/transactions?month=2026-12&amp;category=none&amp;sort=amount_asc"' in page
    assert 'href="/transactions?month=2026-12&amp;category=none"' in page  # back to default order
    assert '<input type="hidden" name="sort" value="amount_desc">' in page  # re-filtering keeps the order
    assert 'aria-current="true">金額 高→低' in page


def test_analysis_cells_link_to_month_category_details(client, db_url):  # noqa: F811
    sync(db_url, [
        make_invoice("AA00000021", name="居家店", tax_id="1", dt="2026-07-03 10:00:00 +0800", price="700", category="home"),
        make_invoice("AA00000022", name="居家店", tax_id="1", dt="2026-07-09 10:00:00 +0800", price="52", category="home"),
        make_invoice("AA00000023", name="居家店", tax_id="1", dt="2026-08-01 10:00:00 +0800", price="99", category="home"),
        make_invoice("AA00000024", name="餐廳", tax_id="2", dt="2026-07-05 10:00:00 +0800", price="80",
                     category="restaurant"),
    ], period="11508")
    login(client)
    with db.session_scope(db_url) as s:
        home_id = s.scalar(select(Category.id).where(Category.name == "居家"))
    page = client.get("/analysis", params={"start": "2026-07", "end": "2026-08"}).text
    cell = f'href="/transactions?month=2026-07&amp;category={home_id}&amp;sort=amount_desc"'
    assert cell in page and f"{cell} title=\"2026-07 居家 的明細\">752</a>" in page
    r = client.get("/transactions", params={"month": "2026-07", "category": str(home_id), "sort": "amount_desc"}).text
    assert "2 筆" in r and "$752" in r and "餐廳" not in r.split("<section")[-1]
    whole = client.get("/transactions", params={"category": str(home_id), "start": "2026-07", "end": "2026-08"}).text
    assert "3 筆" in whole and "$851" in whole and "期間：<strong class=\"num\">2026-07 – 2026-08</strong>" in whole


def test_search_by_invoice_number(client, db_url):  # noqa: F811
    sync(db_url, [make_invoice("QX12345678", name="甲店", tax_id="1", dt="2026-12-03 10:00:00 +0800"),
                  make_invoice("QX87654321", name="乙店", tax_id="2", dt="2026-12-04 10:00:00 +0800")])
    login(client)
    for q in ("QX12345678", "qx-1234 5678", "12345678", "5678"):
        page = client.get("/transactions", params={"q": q}).text
        assert "甲店" in page and "乙店" not in page.split("<section")[-1], q
    assert "1 筆" in client.get("/transactions", params={"q": "QX12345678"}).text
