"""Fix spec L8: 預算 and 固定支出 as two independent switches in 設定 › 進階功能.

Every test here runs with the production default (both off) and turns switches on itself.
"""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from ledger import db, features, stats
from ledger.models import AppSetting, Budget, RecurringExpense, Transaction
from ledger.recurring import next_due, run_daily, start_month_for_new_rule
from ledger.report import build_payload
from ledger.timeutil import today_local
from tests.test_web import client, login  # noqa: F401  (fixture + helper)

pytestmark = pytest.mark.features_default


def toggle(c, token, feature, on):
    return c.post("/settings/features", data={"csrf_token": token, "feature": feature, "on": "1" if on else "0"},
                  follow_redirects=True)


def flags(db_url):
    with db.session_scope(db_url) as s:
        return features.flags(s)


# 1 ---------------------------------------------------------------------------------------
def test_1_default_both_off_looks_like_before(client, db_url):  # noqa: F811
    with db.session_scope(db_url) as s:
        assert s.scalar(select(func.count()).select_from(AppSetting)) == 0  # missing row = off
        s.add(RecurringExpense(name="房租", amount_cents=1_500_000, day_of_month=1, auto_post=True,
                               is_active=True, last_generated_month="2026-11"))
    assert flags(db_url) == features.Flags(budget=False, recurring=False)
    token = login(client)
    home = client.get("/").text
    assert "預算" not in home and "/budgets" not in home and "固定支出" not in home
    settings = client.get("/settings").text
    assert 'href="/budgets"' not in settings
    assert "進階功能" in settings and settings.count("已關閉") == 2
    assert client.get("/budgets").status_code == 404
    assert client.post("/budgets", data={"csrf_token": token, "budget_overall": "1"}).status_code == 404
    assert client.post("/recurring", data={"csrf_token": token, "name": "x", "amount": "1",
                                           "day_of_month": "1"}).status_code == 404
    with db.session_scope(db_url) as s:
        assert build_payload(s, 2026, 12)["budget"] is None  # monthly report: no budget block
        assert run_daily(s, date(2026, 12, 1)) == []  # daily job generates nothing
        assert s.scalar(select(func.count()).select_from(Transaction)) == 0


# 2 ---------------------------------------------------------------------------------------
def test_2_budget_only_set_hide_and_restore(client, db_url):  # noqa: F811
    t = today_local()
    token = login(client)
    r = toggle(client, token, "budget", True)
    assert "已開啟「預算」" in r.text
    assert flags(db_url) == features.Flags(budget=True, recurring=False)
    page = client.get("/budgets").text
    assert "月預算" in page and "<h2>固定支出</h2>" not in page and ">預算</a>" in page  # nav label
    assert client.post("/recurring", data={"csrf_token": token, "name": "x", "amount": "1",
                                           "day_of_month": "1"}).status_code == 404
    client.post("/budgets", data={"csrf_token": token, "budget_overall": "50000"})
    home = client.get("/").text
    assert "/ $50,000" in home and 'class="progress' in home
    with db.session_scope(db_url) as s:
        assert build_payload(s, t.year, t.month)["budget"]["limit_cents"] == 5_000_000

    r = toggle(client, token, "budget", False)
    assert "預算金額都保留" in r.text
    home = client.get("/").text
    assert "/ $50,000" not in home and 'class="progress' not in home
    with db.session_scope(db_url) as s:
        assert s.scalar(select(func.count()).select_from(Budget)) == 1  # kept, not deleted
        assert build_payload(s, t.year, t.month)["budget"] is None

    toggle(client, token, "budget", True)
    assert "/ $50,000" in client.get("/").text  # comes back without re-entering


# 3 ---------------------------------------------------------------------------------------
def test_3_recurring_only_draft_pause_and_no_backfill(db_url):
    with db.session_scope(db_url) as s:
        features.set_enabled(s, features.RECURRING, True, today=date(2027, 1, 1))
        rule = RecurringExpense(name="Netflix", amount_cents=39_000, day_of_month=5, auto_post=False,
                                is_active=True, last_generated_month=start_month_for_new_rule(date(2027, 1, 1), 5))
        s.add(rule)
        s.flush()
        rid = rule.id
        made = run_daily(s, date(2027, 1, 5))
        assert [(g.local_date, g.status) for g in made] == [("2027-01-05", "draft")]
        assert stats.month_total(s, 2027, 1) == (0, 0)  # draft does not count
        assert stats.draft_count(s) == 1

        features.set_enabled(s, features.RECURRING, False, today=date(2027, 1, 10))
        assert run_daily(s, date(2027, 2, 5)) == [] and run_daily(s, date(2027, 3, 5)) == []
        assert stats.draft_count(s) == 1  # the existing draft is left alone

        features.set_enabled(s, features.RECURRING, True, today=date(2027, 3, 20))
        assert next_due(s.get(RecurringExpense, rid), date(2027, 3, 20)) == date(2027, 4, 5)
        assert run_daily(s, date(2027, 3, 20)) == []  # Feb and Mar are not back-filled
        assert [g.local_date for g in run_daily(s, date(2027, 4, 5))] == ["2027-04-05"]
        dates = s.scalars(select(Transaction.local_date).where(Transaction.recurring_id == rid)
                          .order_by(Transaction.local_date)).all()
        assert dates == ["2027-01-05", "2027-04-05"]
        assert features.is_enabled(s, features.BUDGET) is False  # untouched


def test_3_recurring_only_web(client, db_url):  # noqa: F811
    token = login(client)
    toggle(client, token, "recurring", True)
    assert flags(db_url) == features.Flags(budget=False, recurring=True)
    page = client.get("/budgets").text
    assert "<h2>固定支出</h2>" in page and "月預算" not in page and ">固定支出</a>" in page
    assert client.post("/budgets", data={"csrf_token": token, "budget_overall": "1"}).status_code == 404
    client.post("/recurring", data={"csrf_token": token, "name": "房租", "amount": "15000", "day_of_month": "28"})
    with db.session_scope(db_url) as s:
        due = next_due(s.scalars(select(RecurringExpense)).one())
    assert f"下次 <span class=\"num\">{due}</span>" in client.get("/settings").text
    toggle(client, token, "recurring", False)
    assert "暫停中" in client.get("/settings").text
    r = toggle(client, token, "recurring", True)
    assert "下次產生" in r.text and "不補產生" in r.text
    assert "預算" not in client.get("/").text


# 4 ---------------------------------------------------------------------------------------
def test_4_independent_and_survive_restart(client, db_url, monkeypatch):  # noqa: F811
    token = login(client)
    toggle(client, token, "budget", True)
    assert flags(db_url) == features.Flags(True, False)
    toggle(client, token, "recurring", True)
    assert flags(db_url) == features.Flags(True, True)
    toggle(client, token, "budget", False)
    assert flags(db_url) == features.Flags(False, True)
    assert "固定支出</a>" in client.get("/settings").text

    # "restart": drop every pooled connection and build a new app
    db.dispose_engines()
    from ledger.web.app import create_app

    c2 = TestClient(create_app())
    login(c2)
    settings = c2.get("/settings").text
    assert settings.count("已開啟") == 1 and settings.count("已關閉") == 1
    assert flags(db_url) == features.Flags(False, True)
    assert c2.get("/budgets").status_code == 200


def test_unknown_feature_and_csrf_rejected(client, db_url):  # noqa: F811
    token = login(client)
    assert "未知的功能開關" in client.post("/settings/features", data={"csrf_token": token, "feature": "x", "on": "1"},
                                           follow_redirects=True).text
    assert client.post("/settings/features", data={"csrf_token": "bad", "feature": "budget", "on": "1"}).status_code in (
        400, 403)
    assert flags(db_url) == features.Flags(False, False)
