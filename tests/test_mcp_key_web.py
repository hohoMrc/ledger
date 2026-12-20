"""Replacing the 發票存摺 MCP key from 設定 (phone-friendly, step-up password, tested first)."""

from __future__ import annotations

import logging
import os
import stat
from contextlib import asynccontextmanager

import pytest

from ledger import mcp_client, mcp_key
from ledger.config import get_settings
from tests.test_web import PASSWORD, client, login  # noqa: F401

NEW = "inv_" + "N3wKeyValue" * 3


def fake_source(behaviour):
    @asynccontextmanager
    async def opener(url, token):
        if behaviour == "auth":
            raise mcp_client.AuthError("金鑰失效（HTTP 401/403）")
        if behaviour == "down":
            raise mcp_client.SourceError("連線 MCP 失敗")

        class S:
            async def current_period(self):
                assert token == NEW
                return "11512"
        yield S()
    return opener


def post(c, token, **over):
    data = {"csrf_token": token, "new_key": NEW, "expires_on": "2027-06-30", "current_password": PASSWORD, **over}
    return c.post("/settings/mcp-key", data=data, follow_redirects=True)


@pytest.mark.parametrize("over,behaviour,message", [
    ({"current_password": "wrong password"}, "ok", "登入密碼錯誤"),
    ({"new_key": "abc def"}, "ok", "金鑰格式不對"),
    ({"expires_on": ""}, "ok", "請填金鑰到期日"),
    ({"expires_on": "2020-01-01"}, "ok", "到期日已經過了"),
    ({}, "auth", "沒有通過發票存摺驗證"),
    ({}, "down", "暫時連不上"),
])
def test_rejected_changes_save_nothing(client, db_url, monkeypatch, over, behaviour, message):  # noqa: F811
    monkeypatch.setattr(mcp_client, "open_mcp_source", fake_source(behaviour))
    token = login(client)
    r = post(client, token, **over)
    assert message in r.text and "沒有更換" in r.text
    assert not mcp_key.key_path().exists()
    assert NEW not in r.text


def test_successful_change_overrides_env_and_never_leaks(client, db_url, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setenv("INVOICE_MCP_TOKEN", "inv_old_env_value_123")
    monkeypatch.setenv("INVOICE_MCP_TOKEN_EXPIRES_ON", "2026-12-24")
    monkeypatch.setattr(mcp_client, "open_mcp_source", fake_source("ok"))
    caplog.set_level(logging.DEBUG)
    token = login(client)
    r = post(client, token)
    assert "已更換發票存摺金鑰" in r.text and "目前期別 11512" in r.text and "2027-06-30" in r.text
    assert NEW not in r.text and NEW not in caplog.text
    path = mcp_key.key_path()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    s = get_settings()
    assert s.invoice_mcp_token == NEW and s.invoice_mcp_token_expires_on.isoformat() == "2027-06-30"
    page = client.get("/settings").text
    assert "2027-06-30 到期" in page and NEW not in page


def test_wrong_password_counts_toward_lockout(client, db_url, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mcp_client, "open_mcp_source", fake_source("ok"))
    token = login(client)
    for _ in range(5):
        post(client, token, current_password="nope nope nope")
    r = post(client, token)  # even the right password is refused now
    assert "嘗試次數過多" in r.text and not mcp_key.key_path().exists()


def test_requires_login_and_csrf(client, db_url):  # noqa: F811
    r = client.post("/settings/mcp-key", data={"new_key": NEW}, follow_redirects=False)
    assert r.status_code in (303, 400, 403)
    login(client)
    assert client.post("/settings/mcp-key", data={"csrf_token": "bad", "new_key": NEW}).status_code in (400, 403)
    assert not mcp_key.key_path().exists()
