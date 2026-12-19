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
def _features_on(request, monkeypatch):
    """Both optional features are off by default in production (fix L8), but most tests
    exercise them, so tests run with them on unless marked `features_default`."""
    if request.node.get_closest_marker("features_default"):
        return
    from ledger import features

    monkeypatch.setattr(features, "DEFAULTS", {features.BUDGET: True, features.RECURRING: True})
