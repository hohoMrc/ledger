from __future__ import annotations

import asyncio
import re

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from sqlalchemy import select

from ledger import db
from ledger.models import Category, Transaction
from ledger.sync import run_sync
from tests.fakes import FakeSource, factory_for, make_invoice

PASSWORD = "correct horse battery"


@pytest.fixture()
def client(db_url, monkeypatch):
    monkeypatch.setenv("LEDGER_PASSWORD_HASH", PasswordHasher().hash(PASSWORD))
    monkeypatch.setenv("LEDGER_SESSION_SECRET", "test-secret-" + "x" * 40)
    monkeypatch.setenv("LEDGER_COOKIE_SECURE", "0")
    monkeypatch.delenv("INVOICE_MCP_TOKEN_EXPIRES_ON", raising=False)
    from ledger.web.app import create_app
    return TestClient(create_app())


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def login(client) -> str:
    page = client.get("/login")
    r = client.post("/login", data={"password": PASSWORD, "csrf_token": csrf_of(page.text), "next": ""},
                    follow_redirects=False)
    assert r.status_code == 303
    return csrf_of(client.get("/").text)


@pytest.mark.parametrize("path", ["/", "/transactions", "/inbox", "/add", "/transactions/1/edit"])
def test_pages_require_login(client, path):
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert "測試小店" not in r.text


def test_health_is_public_and_minimal(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_wrong_password_and_rate_limit(client):
    token = csrf_of(client.get("/login").text)
    for _ in range(5):
        assert client.post("/login", data={"password": "nope", "csrf_token": token}).status_code == 401
    r = client.post("/login", data={"password": PASSWORD, "csrf_token": token})
    assert r.status_code == 429


def test_post_without_csrf_rejected(client):
    login(client)
    r = client.post("/add", data={"amount": "100", "category_id": "1"})
    assert r.status_code == 403


def test_open_redirect_blocked(client):
    token = csrf_of(client.get("/login").text)
    r = client.post("/login", data={"password": PASSWORD, "csrf_token": token, "next": "//evil.example/x"},
                    follow_redirects=False)
    assert r.headers["location"] == "/"


def test_quick_add_updates_dashboard_and_delete_restores(client, db_url):
    token = login(client)
    r = client.post("/add", data={"amount": "1,250", "category_id": "1", "payment_method_id": "1",
                                  "local_date": "", "merchant_name": "早餐店", "note": "", "csrf_token": token},
                    follow_redirects=True)
    assert r.status_code == 200 and "已記一筆 $1,250" in r.text
    assert "$1,250" in client.get("/").text
    with db.session_scope(db_url) as s:
        tx = s.scalars(select(Transaction)).one()
        assert (tx.amount_cents, tx.source, tx.category_source) == (125000, "manual", "manual")
        tx_id = tx.id
    client.post(f"/transactions/{tx_id}/delete", data={"csrf_token": token, "next": "/"})
    assert "本月尚無交易" in client.get("/").text


def test_quick_add_validation(client):
    token = login(client)
    r = client.post("/add", data={"amount": "-5", "category_id": "1", "csrf_token": token})
    assert r.status_code == 400 and "金額要大於 0" in r.text
    r = client.post("/add", data={"amount": "5", "category_id": "999", "csrf_token": token})
    assert r.status_code == 400


def test_inbox_assign_and_remember(client, db_url):
    src = FakeSource({"11512": [make_invoice("AA00000001", tax_id="88888888", name="神秘小店", dt="2026-12-02 10:00:00 +0800"),
                                make_invoice("AA00000002", tax_id="88888888", name="神秘小店", dt="2026-12-03 10:00:00 +0800")]})
    asyncio.run(run_sync(["11512"], source_factory=factory_for(src), db_url=db_url))
    token = login(client)
    page = client.get("/inbox")
    assert "神秘小店" in page.text and "2 筆" in page.text
    with db.session_scope(db_url) as s:
        first = s.scalars(select(Transaction).order_by(Transaction.id)).first().id
        fun = s.scalar(select(Category.id).where(Category.name == "娛樂"))
    r = client.post(f"/inbox/{first}", data={"category_id": str(fun), "remember": "1", "csrf_token": token},
                    headers={"HX-Request": "true"})
    assert r.status_code == 200 and r.headers["hx-refresh"] == "true"
    assert "另外 1 筆同店交易也已套用" in client.get("/inbox").text
    with db.session_scope(db_url) as s:
        txs = s.scalars(select(Transaction).order_by(Transaction.id)).all()
        assert [t.category_source for t in txs] == ["manual", "rule"]
        assert "統編 88888888" in txs[1].category_reason
    assert "沒有待處理" in client.get("/inbox").text


def test_edit_drawer_and_update(client, db_url):
    asyncio.run(run_sync(["11512"], source_factory=factory_for(FakeSource({"11512": [
        make_invoice("AA00000001", dt="2026-12-02 10:00:00 +0800", category="restaurant")]})), db_url=db_url))
    token = login(client)
    with db.session_scope(db_url) as s:
        tx_id = s.scalars(select(Transaction)).one().id
    drawer = client.get(f"/transactions/{tx_id}/edit", headers={"HX-Request": "true"})
    assert "<dialog" in drawer.text and "AA00000001" in drawer.text and "發票賣方分類 restaurant" in drawer.text
    client.post(f"/transactions/{tx_id}", data={"category_id": "10", "payment_method_id": "2", "amount": "99",
                                                "local_date": "2026-12-02", "merchant_name": "改名", "note": "n",
                                                "status": "active", "csrf_token": token, "next": "/transactions"})
    with db.session_scope(db_url) as s:
        tx = s.get(Transaction, tx_id)
        assert (tx.category_id, tx.category_source, tx.amount_cents, tx.amount_edited) == (10, "manual", 9900, True)


def test_auth_failure_banner_keeps_old_data(client, db_url):
    from tests.fakes import AUTH, failing_factory
    asyncio.run(run_sync(["11512"], source_factory=factory_for(FakeSource({"11512": [
        make_invoice("AA00000001", dt="2026-12-02 10:00:00 +0800", name="舊資料店")]})), db_url=db_url))
    asyncio.run(run_sync(["11512"], source_factory=failing_factory(AUTH), push=lambda t: None, db_url=db_url))
    login(client)
    page = client.get("/", params={"month": "2026-12"}).text
    assert "發票金鑰失效" in page and "舊資料店" in page


def test_security_headers(client):
    r = client.get("/login")
    assert r.headers["x-frame-options"] == "DENY"
    assert "script-src 'self'" in r.headers["content-security-policy"]


def test_rate_limit_uses_cloudflare_ip_and_has_global_cap():
    from starlette.requests import Request

    from ledger.web.security import LoginLimiter, client_ip

    def req(peer, cf=None):
        headers = [(b"cf-connecting-ip", cf.encode())] if cf else []
        return Request({"type": "http", "client": (peer, 1), "headers": headers})

    assert client_ip(req("127.0.0.1", "203.0.113.9")) == "203.0.113.9"
    assert client_ip(req("198.51.100.7", "203.0.113.9")) == "198.51.100.7"  # not loopback: header ignored

    lim = LoginLimiter(max_failures=5, max_global=8)
    for _ in range(5):
        lim.fail("a")
    assert lim.blocked_for("a") > 0 and lim.blocked_for("owner") == 0
    for i in range(3):
        lim.fail(f"spoofed-{i}")
    assert lim.blocked_for("owner") > 0  # global cap reached


# ---------------- Phase 2 pages ----------------

def test_phase2_pages_require_login(client):
    for path in ("/budgets", "/analysis", "/settings", "/export.csv", "/export.json"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and "/login" in r.headers["location"], path
    r = client.post("/budgets", data={"budget_overall": "1"}, follow_redirects=False)
    assert r.status_code in (303, 403)


def test_budget_save_and_dashboard_shows_it(client, db_url):
    token = login(client)
    with db.session_scope(db_url) as s:
        food = s.scalar(select(Category.id).where(Category.name == "餐飲"))
    r = client.post("/budgets", data={"csrf_token": token, "budget_overall": "20000", f"budget_{food}": "6,000"},
                    follow_redirects=True)
    assert "已更新 2 項預算" in r.text
    page = client.get("/").text
    assert "$20,000" in page
    # clearing removes it from this month on
    client.post("/budgets", data={"csrf_token": token, "budget_overall": "", f"budget_{food}": "6000"})
    assert "尚未設定月預算" in client.get("/").text
    bad = client.post("/budgets", data={"csrf_token": token, "budget_overall": "abc"}, follow_redirects=True)
    assert "未儲存" in bad.text


def test_recurring_add_generate_draft_and_confirm(client, db_url):
    from datetime import date

    from ledger.recurring import generate_due
    from ledger.timeutil import today_local

    token = login(client)
    day = today_local().day
    r = client.post("/recurring", data={"csrf_token": token, "name": "Netflix", "amount": "390",
                                        "day_of_month": str(day), "category_id": "", "payment_method_id": ""},
                    follow_redirects=True)
    assert "已新增固定支出" in r.text and "Netflix" in r.text
    with db.session_scope(db_url) as s:
        made = generate_due(s, today_local())
        assert [m.status for m in made] == ["draft"]
        tx_id = s.scalar(select(Transaction.id).where(Transaction.source == "recurring"))
    page = client.get("/budgets").text
    assert "待確認的固定支出" in page
    r = client.post(f"/transactions/{tx_id}/confirm", data={"csrf_token": token, "choice": "post"},
                    follow_redirects=True)
    assert "已入帳" in r.text
    with db.session_scope(db_url) as s:
        assert s.get(Transaction, tx_id).status == "active"
        assert generate_due(s, date(today_local().year, today_local().month, 28)) == []
    bad = client.post("/recurring", data={"csrf_token": token, "name": "x", "amount": "1", "day_of_month": "40"},
                      follow_redirects=True)
    assert "1–31" in bad.text


def test_analysis_settings_and_exports(client, db_url):
    token = login(client)
    with db.session_scope(db_url) as s:
        s.add(Transaction(type="expense", amount_cents=12000, occurred_at=0, local_date="2026-12-02",
                          merchant_name="測試店", source="manual", status="active", created_at=0, updated_at=0))
    a = client.get("/analysis", params={"start": "2026-07", "end": "2026-12"})
    assert a.status_code == 200 and "分類月趨勢" in a.text and "測試店" in a.text and "發票覆蓋率" in a.text
    st = client.get("/settings")
    assert st.status_code == 200 and "LINE 月報" in st.text and "INVOICE_MCP_TOKEN=" not in st.text
    csv_r = client.get("/export.csv")
    assert csv_r.content.startswith(b"\xef\xbb\xbf") and "測試店" in csv_r.content.decode("utf-8-sig")
    assert csv_r.headers["content-disposition"].startswith("attachment")
    js = client.get("/export.json").json()
    assert js["transactions"][0]["merchant_name"] == "測試店"
    r = client.post("/settings/category", data={"csrf_token": token, "id": "new", "name": "寵物", "color": "#33AA77",
                                                 "sort_order": "11"}, follow_redirects=True)
    assert "分類「寵物」已儲存" in r.text
    dup = client.post("/settings/category", data={"csrf_token": token, "id": "new", "name": "寵物",
                                                   "color": "#33AA77"}, follow_redirects=True)
    assert "已存在" in dup.text
    evil = client.post("/settings/category", data={"csrf_token": token, "id": "new", "name": "x",
                                                    "color": "red;background:url(x)"}, follow_redirects=True)
    assert "顏色格式錯誤" in evil.text


def test_test_report_without_line_config_shows_error(client, monkeypatch):
    monkeypatch.delenv("LINE_CHANNEL_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("LINE_USER_ID", raising=False)
    token = login(client)
    r = client.post("/settings/test-report", data={"csrf_token": token, "month": "2026-11"}, follow_redirects=True)
    assert "測試月報發送失敗" in r.text


def test_backfill_period_validation(client):
    token = login(client)
    r = client.post("/sync", data={"csrf_token": token, "period": "11511", "next": "/settings"}, follow_redirects=True)
    assert "期別格式錯誤" in r.text


def test_budgets_hidden_when_switched_off(db_url, monkeypatch):
    from datetime import date

    from ledger import report
    from ledger.models import Budget
    from ledger.web.app import create_app

    monkeypatch.setenv("LEDGER_BUDGETS_ENABLED", "0")
    monkeypatch.setenv("LEDGER_PASSWORD_HASH", PasswordHasher().hash(PASSWORD))
    monkeypatch.setenv("LEDGER_SESSION_SECRET", "test-secret-" + "x" * 40)
    monkeypatch.setenv("LEDGER_COOKIE_SECURE", "0")
    with db.session_scope(db_url) as s:
        s.add(Budget(scope="overall", monthly_limit_cents=1_500_000, effective_from="2026-01"))
    c = TestClient(create_app())
    token = login(c)
    home = c.get("/").text
    assert "預算" not in home and "/budgets" not in home
    assert "預算與固定支出" not in c.get("/settings").text
    assert c.get("/budgets").status_code == 404
    assert c.post("/budgets", data={"csrf_token": token, "budget_overall": "1"}).status_code == 404
    assert c.post("/recurring", data={"csrf_token": token, "name": "x", "amount": "1",
                                      "day_of_month": "1"}).status_code == 404
    monkeypatch.setattr(report, "today_local", lambda: date(2027, 1, 3))
    assert report.run_monthly_report((2026, 12), dry_run=True).payload["budget"] is None
