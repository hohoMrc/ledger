"""發票存摺 MCP client (spec §4, Phase 0 findings §4.0).

The official SDK turns HTTP 401 into a generic JSON-RPC -32603 error, so raw HTTP
statuses are captured with an httpx2 response hook to tell an invalid key apart from
any other failure. Error messages never contain the key.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client


class SourceError(Exception):
    """Any failure talking to the invoice source. Message is safe to store and show."""


class AuthError(SourceError):
    """HTTP 401/403: key invalid, expired or deleted. Do not retry."""


@dataclass
class PeriodFetch:
    period: str
    invoices: list[dict[str, Any]] = field(default_factory=list)
    total_count: int | None = None
    pages_read: int = 0

    @property
    def complete(self) -> bool:
        return self.total_count is not None and len(self.invoices) == self.total_count


class InvoiceSource(Protocol):
    async def current_period(self) -> str: ...
    async def list_page(self, period: str, page: int) -> dict[str, Any]: ...


async def fetch_period(source: InvoiceSource, period: str, max_pages: int = 100) -> PeriodFetch:
    """Read every page of a period. Raises SourceError mid-way; the caller decides."""
    result = PeriodFetch(period)
    page = 1
    while page <= max_pages:
        data = await source.list_page(period, page)
        paging = data.get("paging") or {}
        result.invoices.extend(data.get("invoices") or [])
        result.total_count = paging.get("total_count")
        result.pages_read = page
        if page >= int(paging.get("total_pages") or 1):
            break
        page += 1
    return result


def previous_period(period: str) -> str:
    year, month = int(period[:3]), int(period[3:])
    return f"{year - 1:03d}12" if month == 2 else f"{year:03d}{month - 2:02d}"


def is_valid_period(period: str) -> bool:
    return len(period) == 5 and period.isdigit() and int(period[3:]) in (2, 4, 6, 8, 10, 12)


def _payload(result) -> Any:
    if result.is_error:
        text = " ".join(getattr(c, "text", "") for c in result.content)[:300]
        raise SourceError(f"MCP 工具回傳錯誤：{text}")
    if result.structured_content:
        return result.structured_content
    text = "".join(getattr(c, "text", "") for c in result.content)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise SourceError("MCP 回傳格式無法解析") from exc


class McpInvoiceSource:
    def __init__(self, session: ClientSession):
        self._session = session

    async def current_period(self) -> str:
        data = _payload(await self._session.call_tool("get_current_invoice_period", {}))
        period = str(data.get("period", ""))
        if not is_valid_period(period):
            raise SourceError(f"目前期別格式不符預期：{period!r}")
        return period

    async def list_page(self, period: str, page: int) -> dict[str, Any]:
        data = _payload(await self._session.call_tool("list_invoices", {"period": period, "page": page}))
        if not isinstance(data, dict) or "invoices" not in data:
            raise SourceError("list_invoices 回傳缺少 invoices")
        return data


def _flatten(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        return [e for sub in exc.exceptions for e in _flatten(sub)]
    return [exc]


@asynccontextmanager
async def open_mcp_source(url: str, token: str) -> AsyncIterator[McpInvoiceSource]:
    if not token:
        raise AuthError("尚未設定 INVOICE_MCP_TOKEN")
    statuses: list[int] = []

    async def record(response) -> None:
        statuses.append(response.status_code)

    http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    http.event_hooks["response"].append(record)
    try:
        async with (
            http,
            streamable_http_client(url, http_client=http) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()
            yield McpInvoiceSource(session)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        if any(code in (401, 403) for code in statuses):
            raise AuthError("金鑰失效（HTTP 401/403），請在發票存摺 App 重新建立金鑰") from None
        leaves = _flatten(exc)
        known = next((e for e in leaves if isinstance(e, SourceError)), None)
        if known is not None:
            raise known from None
        names = ", ".join(sorted({type(e).__name__ for e in leaves}))
        last = statuses[-1] if statuses else "無回應"
        raise SourceError(f"連線 MCP 失敗（{names}；最後 HTTP 狀態 {last}）") from None
