"""Monthly LINE report (spec §8).

- Content comes from the same `stats` queries as the dashboard, so `--dry-run` numbers
  equal the dashboard for that month (acceptance #1).
- One row per month in `monthly_reports` (month UNIQUE). A month with `sent_at` is never
  sent again. The LINE retry key is derived from the month, so even a timeout after LINE
  accepted the request cannot produce a second message.
- Before sending: sync current + previous period. A failed sync is a failed attempt; no
  partial report goes out. Automatic attempts are capped at 3 with growing gaps; after
  the third failure one ops alert is sent. Running with an explicit month ignores the cap
  (manual catch-up) but still never re-sends a sent month.
- Flex build or Flex rejection falls back to the equivalent plain text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledger import alerts, features, stats
from ledger.config import get_settings
from ledger.db import session_scope
from ledger.models import MonthlyReport
from ledger.money import format_cents
from ledger.timeutil import now_ts, shift_month, today_local

log = logging.getLogger("ledger.report")

MAX_AUTO_ATTEMPTS = 3
BACKOFF_SECONDS = [0, 3600, 3 * 3600]  # before attempt 1, 2, 3
SEND_DAY = 3

# colours from spec §7
BG, CARD, BORDER, TEXT, MUTED, ACCENT, BAD, GOOD = (
    "#0F1115", "#171A21", "#262B36", "#E8EAF0", "#9AA3B2", "#E8B34B", "#F26D6D", "#4CC38A")


def build_payload(session: Session, year: int, month: int) -> dict[str, Any]:
    view = stats.month_view(session, year, month)
    top = [c for c in view.categories if c.cents > 0][:5]
    budget = view.budget if features.is_enabled(session, features.BUDGET) else None
    winners = view.winners
    base = get_settings().public_base_url
    return {
        "month": f"{year:04d}-{month:02d}",
        "title": f"{year} 年 {month} 月支出統計",
        "total_cents": view.total,
        "count": view.count,
        "prev_total_cents": view.prev_total if view.prev_count else None,
        "diff_cents": view.diff if view.prev_count else None,
        "diff_pct": round(view.diff_pct, 1) if (view.prev_count and view.diff_pct is not None) else None,
        "top_categories": [{"name": c.name, "cents": c.cents, "pct": round(c.pct, 1)} for c in top],
        "budget": ({"used_cents": view.total, "limit_cents": budget, "pct": round(view.total / budget * 100, 1)}
                   if budget else None),
        "uncategorised": stats.month_uncategorised(session, year, month),
        "winners": ({"count": len(winners), "cents": sum(w.winning_amount_cents for w in winners)}
                    if winners else None),
        "url": f"{base}/?month={year:04d}-{month:02d}" if base else None,
    }


def _diff_text(p: dict) -> str | None:
    if p["diff_cents"] is None:
        return None
    d = p["diff_cents"]
    arrow = "▲" if d > 0 else ("▼" if d < 0 else "＝")
    pct = f"（{abs(p['diff_pct']):.0f}%）" if p["diff_pct"] is not None else ""
    return f"與前月比較 {arrow} {format_cents(abs(d))}{pct}"


def text_message(p: dict, test: bool = False) -> str:
    lines = [("【測試】" if test else "") + p["title"], f"總支出 {format_cents(p['total_cents'])}（{p['count']} 筆）"]
    if (diff := _diff_text(p)) is not None:
        lines.append(diff)
    if p["top_categories"]:
        lines.append("")
        lines.append("分類 Top 5")
        lines += [f"{i}. {c['name']} {format_cents(c['cents'])}（{c['pct']:.0f}%）"
                  for i, c in enumerate(p["top_categories"], 1)]
    if p["budget"]:
        b = p["budget"]
        lines += ["", f"預算 {format_cents(b['used_cents'])} / {format_cents(b['limit_cents'])}（{b['pct']:.0f}%）"]
    if p["uncategorised"]:
        lines.append(f"待分類 {p['uncategorised']} 筆，記得去整理")
    if p["winners"]:
        lines.append(f"中獎發票 {p['winners']['count']} 張，共 {format_cents(p['winners']['cents'])}")
    if p["url"]:
        lines += ["", f"開啟帳本：{p['url']}"]
    return "\n".join(lines)


def _text(text: str, **kw) -> dict:
    return {"type": "text", "text": text, "wrap": True, **kw}


def _row(left: str, right: str, color: str = TEXT, size: str = "sm") -> dict:
    return {"type": "box", "layout": "horizontal", "contents": [
        _text(left, size=size, color=MUTED if color == TEXT else color, flex=3),
        _text(right, size=size, color=color, align="end", flex=2)]}


def flex_contents(p: dict, test: bool = False) -> dict:
    body: list[dict] = [
        _text(("【測試】" if test else "") + p["title"], weight="bold", size="md", color=ACCENT),
        _text(format_cents(p["total_cents"]), weight="bold", size="xxl", color=TEXT, margin="md"),
        _text(f"{p['count']} 筆", size="xs", color=MUTED),
    ]
    if (diff := _diff_text(p)) is not None:
        body.append(_text(diff, size="sm", color=BAD if p["diff_cents"] > 0 else GOOD, margin="sm"))
    if p["top_categories"]:
        body += [{"type": "separator", "margin": "lg", "color": BORDER},
                 _text("分類 Top 5", size="sm", color=MUTED, margin="lg")]
        body += [_row(f"{c['name']}  {c['pct']:.0f}%", format_cents(c["cents"])) for c in p["top_categories"]]
    if p["budget"]:
        b = p["budget"]
        over = b["used_cents"] > b["limit_cents"]
        body += [{"type": "separator", "margin": "lg", "color": BORDER},
                 _row("預算", f"{b['pct']:.0f}%", BAD if over else GOOD),
                 _text(f"{format_cents(b['used_cents'])} / {format_cents(b['limit_cents'])}", size="xs", color=MUTED)]
    if p["uncategorised"]:
        body.append(_row("待分類", f"{p['uncategorised']} 筆", ACCENT))
    if p["winners"]:
        body.append(_row("中獎發票", f"{p['winners']['count']} 張 {format_cents(p['winners']['cents'])}", GOOD))
    bubble: dict[str, Any] = {
        "type": "bubble",
        "styles": {"body": {"backgroundColor": CARD}, "footer": {"backgroundColor": CARD}},
        "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": body},
    }
    if p["url"]:
        bubble["footer"] = {"type": "box", "layout": "vertical", "contents": [
            {"type": "button", "style": "primary", "color": ACCENT, "height": "sm",
             "action": {"type": "uri", "label": "開啟帳本", "uri": p["url"]}}]}
    else:
        bubble["styles"].pop("footer")
    return bubble


def _sdk_messages(p: dict, test: bool) -> tuple[list, list]:
    """(flex messages, text fallback messages) as SDK objects."""
    from linebot.v3.messaging import FlexContainer, FlexMessage, TextMessage

    text = [TextMessage(text=text_message(p, test))]
    try:
        flex = [FlexMessage(alt_text=("【測試】" if test else "") + f"{p['title']}：{format_cents(p['total_cents'])}",
                            contents=FlexContainer.from_dict(flex_contents(p, test)))]
    except Exception:
        log.exception("flex build failed, using text")
        flex = []
    return flex, text


PushFn = Callable[[list, str | None], str | None]


def push_report(p: dict, test: bool, retry_key: str | None, push: PushFn | None = None) -> tuple[str | None, str]:
    """Returns (line message id, 'flex' | 'text'). Raises on failure."""
    push = push or alerts.line_push
    flex, text = _sdk_messages(p, test)
    if flex:
        try:
            return push(flex, retry_key), "flex"
        except alerts.AlreadyAccepted:
            raise
        except RuntimeError as exc:
            if "HTTP 400" not in str(exc):
                raise
            log.warning("flex rejected (%s), sending text", exc)
            retry_key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{retry_key}:text")) if retry_key else None
    return push(text, retry_key), "text"


def previous_month() -> tuple[int, int]:
    t = today_local()
    return shift_month(t.year, t.month, -1)


@dataclass
class ReportOutcome:
    month: str
    status: str  # sent | already_sent | not_due | waiting | gave_up | sync_failed | push_failed | dry_run
    detail: str = ""
    payload: dict | None = None


SyncRunner = Callable[[], Any]  # returns a SyncResult-like object with .ok


def _default_sync():
    from ledger.sync import run_sync

    return asyncio.run(run_sync(None, mode="manual"))


def run_monthly_report(month: tuple[int, int] | None = None, *, dry_run: bool = False,
                       sync_runner: SyncRunner | None = None, push: PushFn | None = None,
                       alert_push: alerts.PushFn | None = None, now: int | None = None) -> ReportOutcome:
    explicit = month is not None
    year, mon = month or previous_month()
    key = f"{year:04d}-{mon:02d}"
    now = now or now_ts()

    if dry_run:
        with session_scope() as s:
            return ReportOutcome(key, "dry_run", payload=build_payload(s, year, mon))

    if not explicit and today_local().day < SEND_DAY:
        return ReportOutcome(key, "not_due", f"每月 {SEND_DAY} 日起才發送")

    with session_scope() as s:
        rep = s.scalars(select(MonthlyReport).where(MonthlyReport.month == key)).first()
        if rep is not None and rep.sent_at:
            return ReportOutcome(key, "already_sent", f"已於 {rep.sent_at} 送出")
        attempts = rep.attempt_count if rep else 0
        last = rep.last_attempt_at if rep else None
        if not explicit:
            if attempts >= MAX_AUTO_ATTEMPTS:
                return ReportOutcome(key, "gave_up", f"已嘗試 {attempts} 次")
            if last is not None and now - last < BACKOFF_SECONDS[min(attempts, MAX_AUTO_ATTEMPTS - 1)]:
                return ReportOutcome(key, "waiting", "等待下次重試")
        if rep is None:
            rep = MonthlyReport(month=key, attempt_count=0)
            s.add(rep)
        rep.attempt_count = attempts + 1
        rep.last_attempt_at = now
        attempt_no = rep.attempt_count

    def fail(status: str, error: str) -> ReportOutcome:
        with session_scope() as s:
            rep = s.scalars(select(MonthlyReport).where(MonthlyReport.month == key)).one()
            rep.last_error = error[:500]
            if not explicit and attempt_no >= MAX_AUTO_ATTEMPTS:
                alerts.send_ops_alert(s, "monthly_report_failing",
                                      f"{key} 月報已連續 {attempt_no} 次無法發送（{error[:120]}）。"
                                      f"排除問題後執行 ledger monthly-report --month {key} 補發。", push=alert_push)
        log.warning("monthly report %s attempt %s failed: %s", key, attempt_no, error)
        return ReportOutcome(key, status, error)

    result = (sync_runner or _default_sync)()
    if not getattr(result, "ok", False):
        bad = [f"{p.period}:{p.error or p.status}" for p in getattr(result, "periods", []) if p.status != "success"]
        reason = "金鑰失效" if getattr(result, "auth_failed", False) else ("；".join(bad) or "同步失敗")
        return fail("sync_failed", f"同步未成功，不發送不完整的統計：{reason}")

    with session_scope() as s:
        payload = build_payload(s, year, mon)
    retry_key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"ledger-monthly-report:{key}"))
    try:
        message_id, kind = push_report(payload, test=False, retry_key=retry_key, push=push)
    except alerts.AlreadyAccepted:
        message_id, kind = None, "already_accepted"
    except Exception as exc:  # noqa: BLE001 — record and retry later
        return fail("push_failed", f"{type(exc).__name__}: {exc}")

    with session_scope() as s:
        rep = s.scalars(select(MonthlyReport).where(MonthlyReport.month == key)).one()
        rep.sent_at, rep.line_message_id, rep.last_error = now_ts(), message_id, ""
        rep.payload_json = json.dumps(payload, ensure_ascii=False)
    log.info("monthly report %s sent as %s", key, kind)
    return ReportOutcome(key, "sent", kind, payload)


def send_test_report(year: int, month: int, push: PushFn | None = None) -> str:
    """Settings page button: to the owner, title marked 【測試】, never recorded as sent."""
    with session_scope() as s:
        payload = build_payload(s, year, month)
    _, kind = push_report(payload, test=True, retry_key=None, push=push)
    return kind
