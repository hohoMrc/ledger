"""LINE ops alerts (spec §0: only key-expiry and repeated sync failure, §4.1 rule 9:
same event at most once per 24 hours). Every attempt is recorded in alert_log."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledger.config import get_settings
from ledger.models import AlertLog
from ledger.timeutil import now_ts

log = logging.getLogger("ledger.alerts")

ALLOWED_KINDS = {"mcp_auth_failed", "mcp_token_expiring", "sync_failing"}
DEDUPE_SECONDS = 24 * 3600

PushFn = Callable[[str], None]


def line_push_text(text: str) -> None:
    from linebot.v3.messaging import ApiClient, Configuration, MessagingApi, PushMessageRequest, TextMessage

    settings = get_settings()
    if not settings.line_channel_access_token or not settings.line_user_id:
        raise RuntimeError("LINE_CHANNEL_ACCESS_TOKEN / LINE_USER_ID 未設定")
    with ApiClient(Configuration(access_token=settings.line_channel_access_token)) as client:
        MessagingApi(client).push_message(
            PushMessageRequest(to=settings.line_user_id, messages=[TextMessage(text=text)]),
            x_line_retry_key=str(uuid.uuid4()),
        )


def send_ops_alert(session: Session, kind: str, text: str, push: PushFn | None = None) -> bool:
    """Returns True if a message was pushed now."""
    if kind not in ALLOWED_KINDS:
        raise ValueError(f"not an allowed alert kind: {kind}")
    since = now_ts() - DEDUPE_SECONDS
    recent = session.scalars(select(AlertLog).where(
        AlertLog.kind == kind, AlertLog.sent.is_(True), AlertLog.created_at >= since)).first()
    if recent is not None:
        return False
    entry = AlertLog(kind=kind, created_at=now_ts(), sent=False, detail=text[:500])
    session.add(entry)
    try:
        (push or line_push_text)(f"【帳本維運】{text}")
        entry.sent = True
    except Exception as exc:  # noqa: BLE001 — an alert failure must never break the sync itself
        entry.detail = f"{text[:300]} | 推播失敗：{type(exc).__name__}"
        log.warning("ops alert %s not sent: %s", kind, type(exc).__name__)
    session.flush()
    return entry.sent
