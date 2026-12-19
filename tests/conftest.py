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
