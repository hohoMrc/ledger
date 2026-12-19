"""A fake invoice source shaped like the real MCP responses seen in Phase 0."""

from __future__ import annotations

import copy
from contextlib import asynccontextmanager
from itertools import count

from ledger.mcp_client import AuthError

_ids = count(1000)


def make_invoice(number="AB12345678", dt="2026-11-03 12:34:56 +0800", price="120", local_price=None,
                 currency="TWD", tax_id="12345678", name="全家便利商店", category="unknown",
                 items=None, parent_name=""):
    return {
        "id": next(_ids),
        "carrier": {"id": 1, "barcode": "/AB1C2D3", "type": "3J0002", "name": ""},
        "currency": currency,
        "invoice_datetime": dt,
        "invoice_number": number,
        "is_donated": False,
        "is_donatable": False,
        "items": items if items is not None else [
            {"id": next(_ids), "name": "飯糰", "total_price": f"{price}.0000", "quantity": "1.0000",
             "unit_price": f"{price}.0000"}],
        "local_price": local_price if local_price is not None else price,
        "memo": "",
        "needs_display_time": True,
        "term": "11512",
        "price": price,
        "random_code": "",
        "seller": {"tax_id": tax_id, "category": category, "name": name, "parent_name": parent_name},
        "sync_status": "completed",
        "type": "carrier",
        "winning_amount": 0,
        "winning_status": "unchecked",
    }


def twin(record):
    """Same invoice served again with a different server id (Phase 0 finding)."""
    dup = copy.deepcopy(record)
    dup["id"] = next(_ids)
    for item in dup["items"]:
        item["id"] = next(_ids)
    return dup


class FakeSource:
    def __init__(self, data: dict[str, list[dict]], current="11512", page_size=2, total_override=None):
        self.data = data
        self.current = current
        self.page_size = page_size
        self.total_override = total_override or {}
        self.calls: list[tuple[str, int]] = []

    async def current_period(self) -> str:
        return self.current

    async def list_page(self, period: str, page: int) -> dict:
        self.calls.append((period, page))
        rows = self.data.get(period, [])
        pages = max(1, -(-len(rows) // self.page_size))
        chunk = rows[(page - 1) * self.page_size: page * self.page_size]
        return {"invoices": copy.deepcopy(chunk), "is_refreshable": False,
                "paging": {"current_page": page, "page_size": self.page_size,
                           "total_count": self.total_override.get(period, len(rows)), "total_pages": pages}}


def factory_for(source):
    @asynccontextmanager
    async def factory():
        yield source
    return factory


def failing_factory(exc):
    @asynccontextmanager
    async def factory():
        raise exc
        yield  # pragma: no cover
    return factory


AUTH = AuthError("金鑰失效（HTTP 401/403），請在發票存摺 App 重新建立金鑰")
