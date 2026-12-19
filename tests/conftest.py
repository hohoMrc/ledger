from __future__ import annotations

import pytest

from ledger import db
from ledger.migrate import upgrade


@pytest.fixture()
def db_url(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    upgrade(url)
    yield url
    db.dispose_engines()


@pytest.fixture()
def session(db_url):
    with db.session_scope(db_url) as s:
        yield s


@pytest.fixture(autouse=True)
def _budgets_on(monkeypatch):
    """Budgets/recurring are hidden in production (LEDGER_BUDGETS_ENABLED=0) but the code is
    still tested; tests that check the hidden state turn it off themselves."""
    monkeypatch.setenv("LEDGER_BUDGETS_ENABLED", "1")
