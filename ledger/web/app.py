"""FastAPI + Jinja2 + HTMX web UI (spec §7). Everything except /health and /login
requires a session; every POST requires a CSRF token."""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.sessions import SessionMiddleware

from ledger import features, stats
from ledger.classify import apply_rules_to_uncategorised, remember_merchant
from ledger.config import get_settings
from ledger.db import session_scope
from ledger.models import (
    Budget,
    Category,
    CategoryRule,
    Invoice,
    LegacyImport,
    MonthlyReport,
    PaymentMethod,
    RecurringExpense,
    SyncRun,
    Transaction,
)
from ledger.money import AmountError, cents_to_input, format_cents, parse_user_amount
from ledger.timeutil import (
    format_local,
    local_date_of,
    month_key,
    month_range,
    now_ts,
    parse_month_key,
    shift_month,
    today_local,
    ts_from_local,
)
from ledger.web import security

log = logging.getLogger("ledger.web")
HERE = Path(__file__).parent
PAGE_SIZE = 200
SOURCES = {"invoice": "發票", "manual": "手動", "recurring": "固定", "legacy": "舊帳"}


class LoginRequired(Exception):
    pass


def create_app() -> FastAPI:
    settings = get_settings()
    secret = settings.session_secret
    if not secret:
        if settings.cookie_secure:
            raise RuntimeError("LEDGER_SESSION_SECRET 未設定，拒絕啟動")
        secret = secrets.token_urlsafe(48)
        log.warning("LEDGER_SESSION_SECRET 未設定：使用臨時值，重啟後需重新登入（僅限本機開發）")

    app = FastAPI(root_path=settings.root_path, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SessionMiddleware, secret_key=secret, session_cookie="ledger_session",
                       max_age=security.SESSION_MAX_AGE, same_site="lax", https_only=settings.cookie_secure)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["money"] = format_cents
    templates.env.filters["money_input"] = cents_to_input
    templates.env.globals["SOURCES"] = SOURCES
    limiter = security.LoginLimiter()
    sync_lock = asyncio.Lock()

    # ---------- helpers ----------

    def u(path: str, **params) -> str:
        query = {k: v for k, v in params.items() if v not in (None, "")}
        return settings.root_path + path + (("?" + urlencode(query)) if query else "")

    templates.env.globals["u"] = u

    def redirect(path: str, **params) -> RedirectResponse:
        return RedirectResponse(u(path, **params), status_code=303)

    def safe_next(value: str | None, default: str = "/") -> str:
        """Only same-app relative paths: never an open redirect."""
        if value and value.startswith(settings.root_path + "/") and not value.startswith("//") and "\\" not in value:
            return value
        return settings.root_path + default

    def flash(request: Request, message: str, kind: str = "ok") -> None:
        request.session.setdefault("flash", []).append([kind, message])

    def render(request: Request, name: str, context: dict, status_code: int = 200) -> HTMLResponse:
        ctx = {"request": request, "csrf": security.csrf_token(request),
               "flashes": request.session.pop("flash", []), "today": today_local().isoformat(),
               "logged_in": security.is_logged_in(request), "path": request.url.path}
        if ctx["logged_in"] and "features" not in context:
            with session_scope() as fs:
                ctx["features"] = features.flags(fs)
        ctx.update(context)
        resp = templates.TemplateResponse(request, name, ctx, status_code=status_code)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def require_login(request: Request) -> None:
        if not security.is_logged_in(request):
            raise LoginRequired

    async def require_csrf(request: Request) -> None:
        form = await request.form()
        if not security.csrf_ok(request, form.get("csrf_token")):
            raise HTTPException(status_code=403, detail="CSRF 驗證失敗，請重新整理頁面")

    def db_session():
        with session_scope() as s:
            yield s

    def lookups(s: Session) -> dict:
        return {
            "categories": s.scalars(select(Category).where(Category.is_active).order_by(Category.sort_order)).all(),
            "methods": s.scalars(select(PaymentMethod).where(PaymentMethod.is_active)
                                 .order_by(PaymentMethod.sort_order)).all(),
        }

    def month_from(value: str | None) -> tuple[int, int]:
        if value:
            try:
                return parse_month_key(value)
            except ValueError:
                pass
        t = today_local()
        return t.year, t.month

    def header_context(s: Session, year: int, month: int) -> dict:
        settings_now = get_settings()
        expires = settings_now.invoice_mcp_token_expires_on
        days_left = (expires - today_local()).days if expires else None
        py, pm = shift_month(year, month, -1)
        ny, nm = shift_month(year, month, 1)
        return {
            "sync": stats.sync_status(s, year, month),
            "inbox_count": stats.inbox_count(s),
            "attention_count": stats.attention_count(s),
            "features": (fl := features.flags(s)),
            "draft_count": stats.draft_count(s) if fl.recurring else 0,
            "token_days_left": days_left,
            "token_expires": expires,
            "month_key": f"{year:04d}-{month:02d}",
            "prev_month": f"{py:04d}-{pm:02d}",
            "next_month": f"{ny:04d}-{nm:02d}",
            "is_future_next": (ny, nm) > (today_local().year, today_local().month),
            "fmt_time": format_local,
        }

    # ---------- errors & headers ----------

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, _exc: LoginRequired):
        if request.headers.get("hx-request"):
            return Response(status_code=401, headers={"HX-Redirect": u("/login")})
        return redirect("/login", next=str(request.url.path) if request.method == "GET" else None)

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Content-Security-Policy",
                                    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                    "script-src 'self'; frame-ancestors 'none'; form-action 'self'")
        return response

    # ---------- public ----------

    @app.get("/health")
    def health():
        return JSONResponse({"status": "ok"})

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str | None = None):
        if security.is_logged_in(request):
            return RedirectResponse(safe_next(next), status_code=303)
        return render(request, "login.html", {"next": next or "", "error": ""})

    @app.post("/login", response_class=HTMLResponse, dependencies=[Depends(require_csrf)])
    def login(request: Request, password: str = Form(""), next: str = Form("")):
        client = security.client_ip(request)
        wait = limiter.blocked_for(client)
        if wait:
            return render(request, "login.html",
                          {"next": next, "error": f"嘗試次數過多，請 {wait // 60 + 1} 分鐘後再試"}, 429)
        if not security.verify_password(get_settings().password_hash, password):
            limiter.fail(client)
            log.info("login failed from %s", client)
            return render(request, "login.html", {"next": next, "error": "密碼錯誤"}, 401)
        limiter.reset(client)
        security.log_in(request)
        return RedirectResponse(safe_next(next), status_code=303)

    @app.post("/logout", dependencies=[Depends(require_csrf)])
    def logout(request: Request):
        security.log_out(request)
        return redirect("/login")

    # ---------- dashboard ----------

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_login)])
    def dashboard(request: Request, month: str | None = None, s: Session = Depends(db_session)):
        year, mon = month_from(month)
        view = stats.month_view(s, year, mon)
        ctx = header_context(s, year, mon)
        ctx.update(view=view, recent=stats.recent(s), max_trend=max([p.cents for p in view.trend] + [1]),
                   budgets=stats.budgets_for_month(s, year, mon) if features.is_enabled(s, features.BUDGET) else {})
        return render(request, "dashboard.html", ctx)

    @app.post("/sync", dependencies=[Depends(require_login), Depends(require_csrf)])
    async def sync_now(request: Request, next: str = Form(""), period: str = Form("")):
        from ledger.mcp_client import is_valid_period
        from ledger.sync import run_sync

        period = period.strip()
        if period and not is_valid_period(period):
            flash(request, "期別格式錯誤：民國年 3 碼＋偶數月 2 碼，例如 11510", "error")
            return RedirectResponse(safe_next(next), status_code=303)
        if sync_lock.locked():
            flash(request, "同步已在進行中，請稍候再重新整理", "warn")
            return RedirectResponse(safe_next(next), status_code=303)
        async with sync_lock:
            result = await run_sync([period] if period else None, mode="backfill" if period else "manual")
        if result.auth_failed:
            flash(request, "金鑰失效，請在發票存摺 App 重新建立金鑰並更新主機設定", "error")
        elif result.ok:
            added = sum(p.inserted for p in result.periods)
            flash(request, f"同步完成：新增 {added} 張發票")
        else:
            bad = [f"{p.period}（{p.error or p.status}）" for p in result.periods if p.status != "success"]
            flash(request, "同步未完成：" + "；".join(bad), "error")
        return RedirectResponse(safe_next(next), status_code=303)

    # ---------- transactions ----------

    def tx_query(month: str | None, category: str | None, payment: str | None, source: str | None,
                 q: str | None, status: str | None, attention: str | None,
                 merchant: str | None = None, span: tuple[str, str] | None = None, sort: str | None = None):
        stmt = select(Transaction).options(selectinload(Transaction.category), selectinload(Transaction.payment_method),
                                           selectinload(Transaction.invoice))
        if month:
            start, end = month_range(*month_from(month))
            stmt = stmt.where(Transaction.local_date >= start, Transaction.local_date < end)
        elif span:
            stmt = stmt.where(Transaction.local_date >= span[0], Transaction.local_date < span[1])
        if merchant is not None:
            # same grouping as the store rankings: a blank name is listed as （未填店家）
            stmt = stmt.where(func.coalesce(func.nullif(Transaction.merchant_name, ""), "（未填店家）") == merchant)
        stmt = stmt.where(Transaction.status == (status if status in ("active", "draft", "excluded", "deleted") else "active"))
        if category == "none":
            stmt = stmt.where(Transaction.category_id.is_(None))
        elif category and category.isdigit():
            stmt = stmt.where(Transaction.category_id == int(category))
        if payment == "none":
            stmt = stmt.where(Transaction.payment_method_id.is_(None))
        elif payment and payment.isdigit():
            stmt = stmt.where(Transaction.payment_method_id == int(payment))
        if source in SOURCES:
            stmt = stmt.where(Transaction.source == source)
        if attention:
            stmt = stmt.outerjoin(Invoice, Invoice.id == Transaction.invoice_id).where(
                or_(Transaction.review_flag.is_not(None),
                    ((Invoice.missing_since.is_not(None)) | (Invoice.duplicate_suspect.is_(True)))
                    & (Transaction.is_reviewed.is_(False))))
        if q and q.strip():
            like = f"%{q.strip()}%"
            # invoice numbers are stored as e.g. AB12345678; accept "ab-1234 5678" too
            number = "".join(ch for ch in q.strip().upper() if ch.isalnum())
            conds = [Transaction.merchant_name.like(like), Transaction.note.like(like)]
            if len(number) >= 4:
                conds.append(Transaction.invoice_id.in_(
                    select(Invoice.id).where(Invoice.invoice_number.like(f"%{number}%"))))
            stmt = stmt.where(or_(*conds))
        newest = (Transaction.local_date.desc(), Transaction.occurred_at.desc(), Transaction.id.desc())
        if sort == "amount_desc":
            return stmt.order_by(stats.SIGNED.desc(), *newest)
        if sort == "amount_asc":
            return stmt.order_by(stats.SIGNED.asc(), *newest)
        if sort == "date_asc":
            return stmt.order_by(Transaction.local_date.asc(), Transaction.occurred_at.asc(), Transaction.id.asc())
        return stmt.order_by(*newest)

    @app.get("/transactions", response_class=HTMLResponse, dependencies=[Depends(require_login)])
    def transactions(request: Request, month: str | None = None, category: str | None = None,
                     payment: str | None = None, source: str | None = None, q: str | None = None,
                     status: str | None = None, attention: str | None = None, merchant: str | None = None,
                     start: str | None = None, end: str | None = None, sort: str | None = None,
                     s: Session = Depends(db_session)):
        sort = sort if sort in ("date_asc", "amount_desc", "amount_asc") else None
        merchant = merchant.strip() if merchant and merchant.strip() else None
        span = None
        if not month and start and end:
            (sy, sm), (ey, em) = sorted([month_from(start), month_from(end)])
            ny, nm = shift_month(ey, em, 1)
            span = (f"{sy:04d}-{sm:02d}-01", f"{ny:04d}-{nm:02d}-01")
            start, end = f"{sy:04d}-{sm:02d}", f"{ey:04d}-{em:02d}"
        else:
            start = end = None
        if month is None and span is None and not attention and not q and not merchant:
            month = month_key(today_local())
        stmt = tx_query(month, category, payment, source, q, status, attention, merchant, span, sort)
        rows = s.scalars(stmt.limit(PAGE_SIZE + 1)).all()
        total = sum(t.signed_cents for t in rows[:PAGE_SIZE])
        year, mon = month_from(month)
        ctx = header_context(s, year, mon)
        ctx.update(lookups(s))
        ctx.update(rows=rows[:PAGE_SIZE], truncated=len(rows) > PAGE_SIZE, total=total,
                   f={"month": month or "", "category": category or "", "payment": payment or "",
                      "source": source or "", "q": q or "", "status": status or "", "attention": attention or "",
                      "merchant": merchant or "", "start": start or "", "end": end or "", "sort": sort or ""},
                   # one-click sorting of the current result: same filters, only `sort` changes
                   sort_links=[(key, label, u("/transactions", **{**{k: v for k, v in request.query_params.items()
                                                                      if k != "sort"}, "sort": key or None}))
                               for key, label in (("", "日期 新→舊"), ("date_asc", "日期 舊→新"),
                                                  ("amount_desc", "金額 高→低"), ("amount_asc", "金額 低→高"))],
                   here=str(request.url.path) + (("?" + request.url.query) if request.url.query else ""))
        return render(request, "transactions.html", ctx)

    def get_tx(s: Session, tx_id: int) -> Transaction:
        tx = s.get(Transaction, tx_id)
        if tx is None:
            raise HTTPException(status_code=404, detail="找不到這筆交易")
        return tx

    @app.get("/transactions/{tx_id}/edit", response_class=HTMLResponse, dependencies=[Depends(require_login)])
    def edit_drawer(request: Request, tx_id: int, next: str = "", s: Session = Depends(db_session)):
        tx = get_tx(s, tx_id)
        ctx = lookups(s)
        ctx.update(tx=tx, next=safe_next(next, "/transactions"), fmt_time=format_local)
        return render(request, "_drawer.html" if request.headers.get("hx-request") else "edit.html", ctx)

    def parse_date(value: str) -> date:
        try:
            d = date.fromisoformat(value)
        except ValueError as exc:
            raise AmountError("日期格式錯誤") from exc
        if not (date(2000, 1, 1) <= d <= date(2100, 1, 1)):
            raise AmountError("日期超出範圍")
        return d

    def opt_id(value: str, model, s: Session) -> int | None:
        if not value:
            return None
        if not value.isdigit() or s.get(model, int(value)) is None:
            raise AmountError("選項不存在")
        return int(value)

    @app.post("/transactions/{tx_id}", dependencies=[Depends(require_login), Depends(require_csrf)])
    def update_tx(request: Request, tx_id: int, category_id: str = Form(""), payment_method_id: str = Form(""),
                  amount: str = Form(""), local_date: str = Form(""), merchant_name: str = Form(""),
                  note: str = Form(""), status: str = Form("active"), remember: str = Form(""),
                  apply_existing: str = Form(""), next: str = Form(""), s: Session = Depends(db_session)):
        tx = get_tx(s, tx_id)
        try:
            new_cat = opt_id(category_id, Category, s)
            new_pm = opt_id(payment_method_id, PaymentMethod, s)
            new_amount = parse_user_amount(amount) if amount.strip() else tx.amount_cents
            new_date = parse_date(local_date) if local_date else None
        except AmountError as exc:
            flash(request, f"未儲存：{exc}", "error")
            return RedirectResponse(safe_next(next, "/transactions"), status_code=303)
        now = now_ts()
        if new_cat != tx.category_id:
            tx.category_id = new_cat
            tx.category_source = "manual"
            tx.category_reason = "手動指定" if new_cat else "手動設為未分類"
        tx.payment_method_id = new_pm
        if new_amount != tx.amount_cents:
            tx.amount_cents = new_amount
            tx.amount_edited = True
        if new_date is not None and new_date.isoformat() != tx.local_date:
            tx.local_date = new_date.isoformat()
            tx.occurred_at = ts_from_local(new_date)
        tx.merchant_name = merchant_name.strip()[:200]
        tx.note = note.strip()[:2000]
        if status in ("active", "excluded"):
            tx.status = status
        tx.is_reviewed = True
        tx.updated_at = now
        message = "已儲存"
        if remember and new_cat:
            rule = remember_merchant(s, tx, new_cat, new_pm)
            if rule is not None:
                message += "，已記住這家店"
                if apply_existing:
                    n = apply_rules_to_uncategorised(s)
                    message += f"，並套用到 {n} 筆未分類交易"
        flash(request, message)
        return RedirectResponse(safe_next(next, "/transactions"), status_code=303)

    @app.post("/transactions/{tx_id}/delete", dependencies=[Depends(require_login), Depends(require_csrf)])
    def delete_tx(request: Request, tx_id: int, next: str = Form(""), s: Session = Depends(db_session)):
        tx = get_tx(s, tx_id)
        tx.status, tx.updated_at = "deleted", now_ts()
        flash(request, f"已刪除 {tx.local_date} {tx.merchant_name or ''} {format_cents(tx.signed_cents)}")
        return RedirectResponse(safe_next(next, "/transactions"), status_code=303)

    @app.post("/transactions/{tx_id}/restore", dependencies=[Depends(require_login), Depends(require_csrf)])
    def restore_tx(request: Request, tx_id: int, next: str = Form(""), s: Session = Depends(db_session)):
        tx = get_tx(s, tx_id)
        tx.status, tx.updated_at = "active", now_ts()
        flash(request, "已復原")
        return RedirectResponse(safe_next(next, "/transactions"), status_code=303)

    @app.post("/transactions/{tx_id}/resolve", dependencies=[Depends(require_login), Depends(require_csrf)])
    def resolve_tx(request: Request, tx_id: int, choice: str = Form(""), next: str = Form(""),
                   s: Session = Depends(db_session)):
        tx = get_tx(s, tx_id)
        if choice == "use_invoice" and tx.invoice is not None:
            tx.amount_cents, tx.amount_edited = abs(tx.invoice.amount_cents), False
            tx.type = "refund" if tx.invoice.amount_cents < 0 else "expense"
        tx.review_flag, tx.is_reviewed, tx.updated_at = None, True, now_ts()
        flash(request, "已確認")
        return RedirectResponse(safe_next(next, "/transactions"), status_code=303)

    @app.post("/transactions-batch", dependencies=[Depends(require_login), Depends(require_csrf)])
    async def batch_category(request: Request, s: Session = Depends(db_session)):
        form = await request.form()
        ids = [int(v) for v in form.getlist("ids") if str(v).isdigit()]
        next_url = safe_next(str(form.get("next", "")), "/transactions")
        try:
            cat = opt_id(str(form.get("category_id", "")), Category, s)
            pm = opt_id(str(form.get("payment_method_id", "")), PaymentMethod, s)
        except AmountError:
            cat = pm = None
        if not ids or (cat is None and pm is None):
            flash(request, "請勾選交易，並選擇要改的分類或付款方式", "warn")
            return RedirectResponse(next_url, status_code=303)
        now = now_ts()
        for tx in s.scalars(select(Transaction).where(Transaction.id.in_(ids))).all():
            if cat is not None:
                tx.category_id, tx.category_source, tx.category_reason = cat, "manual", "手動指定（批次）"
            if pm is not None:
                tx.payment_method_id = pm
            tx.is_reviewed, tx.updated_at = True, now
        parts = []
        if cat is not None:
            parts.append(f"分類「{s.get(Category, cat).name}」")
        if pm is not None:
            parts.append(f"付款方式「{s.get(PaymentMethod, pm).name}」")
        flash(request, f"已將 {len(ids)} 筆設為" + "、".join(parts))
        return RedirectResponse(next_url, status_code=303)

    # ---------- inbox ----------

    INBOX_GROUPS_PER_PAGE = 40

    @app.get("/inbox", response_class=HTMLResponse, dependencies=[Depends(require_login)])
    def inbox(request: Request, page: int = 1, s: Session = Depends(db_session)):
        """Grouped by store (fix L2-3): one choice categorises the whole group. Every
        uncategorised transaction is loaded, so the total matches the badge (fix L3);
        only the groups are paged."""
        rows = s.scalars(select(Transaction).options(selectinload(Transaction.invoice).selectinload(Invoice.items))
                         .where(Transaction.status == "active", Transaction.category_id.is_(None))
                         .order_by(Transaction.local_date.desc(), Transaction.id.desc())).all()
        groups: dict[str, dict] = {}
        for tx in rows:
            key = tx.merchant_name.strip() or "（未填店家）"
            g = groups.setdefault(key, {"name": key, "txs": [], "total": 0, "samples": []})
            g["txs"].append(tx)
            g["total"] += tx.signed_cents
            if tx.invoice is not None:
                for it in tx.invoice.items:
                    if it.name not in g["samples"] and len(g["samples"]) < 4:
                        g["samples"].append(it.name)
        ordered = sorted(groups.values(), key=lambda g: (-len(g["txs"]), -g["total"], g["name"]))
        pages = max(1, -(-len(ordered) // INBOX_GROUPS_PER_PAGE))
        page = min(max(page, 1), pages)
        first = (page - 1) * INBOX_GROUPS_PER_PAGE
        t = today_local()
        ctx = header_context(s, t.year, t.month)
        ctx.update(lookups(s))
        ctx.update(groups=ordered[first:first + INBOX_GROUPS_PER_PAGE], total_tx=len(rows), total_groups=len(ordered),
                   page=page, pages=pages, first=first + 1, last=min(first + INBOX_GROUPS_PER_PAGE, len(ordered)))
        return render(request, "inbox.html", ctx)

    @app.post("/inbox-group", dependencies=[Depends(require_login), Depends(require_csrf)])
    def inbox_group(request: Request, merchant: str = Form(""), category_id: str = Form(""),
                    remember: str = Form(""), page: str = Form("1"), s: Session = Depends(db_session)):
        try:
            cat = opt_id(category_id, Category, s)
        except AmountError:
            cat = None
        if cat is None:
            flash(request, "請選擇分類", "warn")
            return redirect("/inbox", page=page)
        stmt = select(Transaction).where(Transaction.status == "active", Transaction.category_id.is_(None))
        stmt = stmt.where(Transaction.merchant_name == ("" if merchant == "（未填店家）" else merchant))
        txs = s.scalars(stmt).all()
        if not txs:
            flash(request, "這組交易已經分類過了", "warn")
            return redirect("/inbox", page=page)
        now = now_ts()
        for tx in txs:
            tx.category_id, tx.category_source, tx.category_reason = cat, "manual", "手動指定（待分類整組）"
            tx.is_reviewed, tx.updated_at = True, now
        name = s.get(Category, cat).name
        message = f"「{merchant}」{len(txs)} 筆已分類為「{name}」"
        if remember and remember_merchant(s, txs[0], cat) is not None:
            s.flush()
            extra = apply_rules_to_uncategorised(s)
            message += "，已記住這家店" + (f"，另外 {extra} 筆也依規則分好了" if extra else "")
        flash(request, message)
        return redirect("/inbox", page=page)

    @app.get("/reclassify", response_class=HTMLResponse, dependencies=[Depends(require_login)])
    def reclassify_preview(request: Request, s: Session = Depends(db_session)):
        from ledger.classify import preview_reclassify

        t = today_local()
        ctx = header_context(s, t.year, t.month)
        ctx.update(p=preview_reclassify(s))
        return render(request, "reclassify.html", ctx)

    @app.post("/reclassify", dependencies=[Depends(require_login), Depends(require_csrf)])
    def reclassify_apply(request: Request, s: Session = Depends(db_session)):
        before = stats.inbox_count(s)
        changed = apply_rules_to_uncategorised(s)
        s.flush()
        flash(request, f"已依規則分類 {changed} 筆；待分類 {before} → {stats.inbox_count(s)} 筆")
        return redirect("/inbox")

    @app.post("/inbox/{tx_id}", response_class=HTMLResponse,
              dependencies=[Depends(require_login), Depends(require_csrf)])
    def inbox_assign(request: Request, tx_id: int, category_id: str = Form(""), remember: str = Form(""),
                     s: Session = Depends(db_session)):
        tx = get_tx(s, tx_id)
        try:
            cat = opt_id(category_id, Category, s)
        except AmountError:
            cat = None
        if cat is None:
            raise HTTPException(status_code=400, detail="請選擇分類")
        tx.category_id, tx.category_source, tx.category_reason = cat, "manual", "手動指定（待分類）"
        tx.is_reviewed, tx.updated_at = True, now_ts()
        applied = 0
        if remember and remember_merchant(s, tx, cat) is not None:
            applied = apply_rules_to_uncategorised(s)
        s.flush()
        remaining = stats.inbox_count(s)
        if request.headers.get("hx-request") and applied:
            # other rows on screen were just categorised too: reload the list so they disappear
            flash(request, f"「{tx.merchant_name or '這筆'}」已分類為「{s.get(Category, cat).name}」，"
                           f"已記住這家店，另外 {applied} 筆同店交易也已套用")
            return Response(status_code=200, headers={"HX-Refresh": "true"})
        if request.headers.get("hx-request"):
            return render(request, "_inbox_done.html",
                          {"tx": tx, "category": s.get(Category, cat), "applied": applied, "remaining": remaining,
                           "remembered": bool(remember)})
        flash(request, f"已分類為「{s.get(Category, cat).name}」")
        return redirect("/inbox")

    # ---------- quick add ----------

    @app.get("/add", response_class=HTMLResponse, dependencies=[Depends(require_login)])
    def add_form(request: Request, s: Session = Depends(db_session)):
        ctx = lookups(s)
        last_pm = s.scalar(select(Transaction.payment_method_id).where(
            Transaction.source == "manual", Transaction.payment_method_id.is_not(None))
            .order_by(Transaction.created_at.desc(), Transaction.id.desc()).limit(1))
        if last_pm is None:
            last_pm = s.scalar(select(PaymentMethod.id).where(PaymentMethod.name == "現金", PaymentMethod.is_active))
        ctx.update(error="", values={"local_date": today_local().isoformat(),
                                     "payment_method_id": str(last_pm) if last_pm else ""})
        return render(request, "add.html", ctx)

    @app.post("/add", response_class=HTMLResponse, dependencies=[Depends(require_login), Depends(require_csrf)])
    def add(request: Request, amount: str = Form(""), category_id: str = Form(""), payment_method_id: str = Form(""),
            local_date: str = Form(""), merchant_name: str = Form(""), note: str = Form(""),
            again: str = Form(""), s: Session = Depends(db_session)):
        values = {"amount": amount, "category_id": category_id, "payment_method_id": payment_method_id,
                  "local_date": local_date, "merchant_name": merchant_name, "note": note}
        try:
            cents = parse_user_amount(amount)
            cat = opt_id(category_id, Category, s)
            if cat is None:
                raise AmountError("請選擇分類")
            pm = opt_id(payment_method_id, PaymentMethod, s)
            d = parse_date(local_date) if local_date else today_local()
        except AmountError as exc:
            ctx = lookups(s)
            ctx.update(error=str(exc), values=values)
            return render(request, "add.html", ctx, 400)
        now = now_ts()
        occurred = ts_from_local(d)
        s.add(Transaction(type="expense", amount_cents=cents, occurred_at=occurred, local_date=local_date_of(occurred),
                          category_id=cat, payment_method_id=pm, merchant_name=merchant_name.strip()[:200],
                          note=note.strip()[:2000], source="manual", category_source="manual",
                          category_reason="手動補登", is_reviewed=True, status="active", amount_edited=False,
                          created_at=now, updated_at=now))
        flash(request, f"已記一筆 {format_cents(cents)}（{s.get(Category, cat).name}，{d.isoformat()}）")
        return redirect("/add") if again else redirect("/")

    # ---------- drafts (recurring, auto_post=false) ----------

    def require_recurring(s: Session = Depends(db_session)) -> None:
        if not features.is_enabled(s, features.RECURRING):
            raise HTTPException(status_code=404)

    def require_budget(s: Session = Depends(db_session)) -> None:
        if not features.is_enabled(s, features.BUDGET):
            raise HTTPException(status_code=404)

    def require_any_feature(s: Session = Depends(db_session)) -> None:
        if not features.flags(s).any:
            raise HTTPException(status_code=404)

    @app.post("/transactions/{tx_id}/confirm",
              dependencies=[Depends(require_login), Depends(require_recurring), Depends(require_csrf)])
    def confirm_draft(request: Request, tx_id: int, choice: str = Form("post"), next: str = Form(""),
                      s: Session = Depends(db_session)):
        tx = get_tx(s, tx_id)
        if tx.status != "draft":
            flash(request, "這筆不是待確認草稿", "warn")
        elif choice == "discard":
            tx.status, tx.updated_at = "deleted", now_ts()
            flash(request, f"已捨棄 {tx.local_date} {tx.merchant_name}")
        else:
            tx.status, tx.is_reviewed, tx.updated_at = "active", True, now_ts()
            flash(request, f"已入帳 {tx.local_date} {tx.merchant_name} {format_cents(tx.amount_cents)}")
        return RedirectResponse(safe_next(next, "/budgets"), status_code=303)

    # ---------- budgets & recurring ----------

    def this_month_key() -> str:
        return month_key(today_local())

    @app.get("/budgets", response_class=HTMLResponse,
             dependencies=[Depends(require_login), Depends(require_any_feature)])
    def budgets_page(request: Request, s: Session = Depends(db_session)):
        from ledger.recurring import next_due

        t = today_local()
        ctx = header_context(s, t.year, t.month)
        ctx.update(lookups(s))
        view = stats.month_view(s, t.year, t.month)
        spent = {str(c.category_id): c.cents for c in view.categories if c.category_id}
        spent["overall"] = view.total
        rules = s.scalars(select(RecurringExpense).order_by(RecurringExpense.is_active.desc(),
                                                            RecurringExpense.day_of_month)).all()
        drafts = s.scalars(select(Transaction).where(Transaction.status == "draft")
                           .order_by(Transaction.local_date)).all()
        ctx.update(budgets=stats.budgets_for_month(s, t.year, t.month), spent=spent, rules=rules,
                   next_due={r.id: next_due(r) for r in rules}, drafts=drafts, month_label=f"{t.year} 年 {t.month} 月")
        return render(request, "budgets.html", ctx)

    @app.post("/budgets", dependencies=[Depends(require_login), Depends(require_budget), Depends(require_csrf)])
    async def save_budgets(request: Request, s: Session = Depends(db_session)):
        form = await request.form()
        valid_scopes = {"overall"} | {str(c.id) for c in s.scalars(select(Category))}
        key = this_month_key()
        t = today_local()
        current = stats.budgets_for_month(s, t.year, t.month)
        changed = 0
        try:
            for field_name, raw in form.items():
                if not field_name.startswith("budget_"):
                    continue
                scope = field_name.removeprefix("budget_")
                if scope not in valid_scopes:
                    continue
                cents = parse_user_amount(str(raw)) if str(raw).strip() else 0
                if cents == current.get(scope, 0):
                    continue
                row = s.scalars(select(Budget).where(Budget.scope == scope, Budget.effective_from == key)).first()
                if row is None:
                    s.add(Budget(scope=scope, monthly_limit_cents=cents, effective_from=key))
                else:
                    row.monthly_limit_cents = cents
                changed += 1
        except AmountError as exc:
            s.rollback()
            flash(request, f"未儲存：{exc}", "error")
            return redirect("/budgets")
        flash(request, f"已更新 {changed} 項預算（自 {key} 起生效）" if changed else "預算沒有變更")
        return redirect("/budgets")

    def parse_rule_form(s: Session, name: str, amount: str, day_of_month: str, category_id: str,
                        payment_method_id: str) -> dict:
        name = name.strip()[:80]
        if not name:
            raise AmountError("請填名稱")
        if not day_of_month.isdigit() or not 1 <= int(day_of_month) <= 31:
            raise AmountError("每月幾號要在 1–31 之間")
        return {"name": name, "amount_cents": parse_user_amount(amount), "day_of_month": int(day_of_month),
                "category_id": opt_id(category_id, Category, s), "payment_method_id": opt_id(payment_method_id,
                                                                                            PaymentMethod, s)}

    @app.post("/recurring", dependencies=[Depends(require_login), Depends(require_recurring), Depends(require_csrf)])
    def add_recurring(request: Request, name: str = Form(""), amount: str = Form(""), day_of_month: str = Form(""),
                      category_id: str = Form(""), payment_method_id: str = Form(""), auto_post: str = Form(""),
                      s: Session = Depends(db_session)):
        from ledger.recurring import start_month_for_new_rule

        try:
            values = parse_rule_form(s, name, amount, day_of_month, category_id, payment_method_id)
        except AmountError as exc:
            flash(request, f"未新增：{exc}", "error")
            return redirect("/budgets")
        rule = RecurringExpense(**values, auto_post=bool(auto_post), is_active=True,
                                last_generated_month=start_month_for_new_rule(today_local(), values["day_of_month"]))
        s.add(rule)
        flash(request, f"已新增固定支出「{rule.name}」")
        return redirect("/budgets")

    @app.post("/recurring/{rule_id}",
              dependencies=[Depends(require_login), Depends(require_recurring), Depends(require_csrf)])
    def update_recurring(request: Request, rule_id: int, name: str = Form(""), amount: str = Form(""),
                         day_of_month: str = Form(""), category_id: str = Form(""), payment_method_id: str = Form(""),
                         auto_post: str = Form(""), action: str = Form("save"), s: Session = Depends(db_session)):
        rule = s.get(RecurringExpense, rule_id)
        if rule is None:
            raise HTTPException(status_code=404, detail="找不到這筆固定支出")
        if action in ("pause", "resume"):
            rule.is_active = action == "resume"
            if rule.is_active:
                # resuming never back-fills the paused months
                from ledger.recurring import start_month_for_new_rule
                rule.last_generated_month = max(rule.last_generated_month or "",
                                                start_month_for_new_rule(today_local(), rule.day_of_month))
            flash(request, f"「{rule.name}」已{'恢復' if rule.is_active else '暫停'}")
            return redirect("/budgets")
        try:
            values = parse_rule_form(s, name, amount, day_of_month, category_id, payment_method_id)
        except AmountError as exc:
            flash(request, f"未儲存：{exc}", "error")
            return redirect("/budgets")
        for k, v in values.items():
            setattr(rule, k, v)
        rule.auto_post = bool(auto_post)
        flash(request, f"已儲存「{rule.name}」（已產生的交易不會被改動）")
        return redirect("/budgets")

    @app.post("/settings/mcp-key", dependencies=[Depends(require_login), Depends(require_csrf)])
    async def replace_mcp_key(request: Request, new_key: str = Form(""), expires_on: str = Form(""),
                              current_password: str = Form("")):
        """Replace the 發票存摺 MCP key from the phone. Step-up: the login password is asked
        again; the key is tested against MCP before anything is saved; the value is never
        logged, echoed back or kept in the form (always redirect)."""
        from ledger import mcp_key
        from ledger.mcp_client import AuthError, SourceError, open_mcp_source

        client = security.client_ip(request)
        wait = limiter.blocked_for(client)
        if wait:
            flash(request, f"嘗試次數過多，請 {wait // 60 + 1} 分鐘後再試", "error")
            return redirect("/settings")
        if not security.verify_password(get_settings().password_hash, current_password):
            limiter.fail(client)
            log.info("mcp key change: wrong password from %s", client)
            flash(request, "登入密碼錯誤，金鑰沒有更換", "error")
            return redirect("/settings")
        limiter.reset(client)
        new_key = new_key.strip()
        if not mcp_key.valid_format(new_key):
            flash(request, "金鑰格式不對（要 inv_ 開頭、不含空白），沒有更換", "error")
            return redirect("/settings")
        try:
            expires = date.fromisoformat(expires_on.strip())
        except ValueError:
            flash(request, "請填金鑰到期日，沒有更換", "error")
            return redirect("/settings")
        if expires < today_local():
            flash(request, "到期日已經過了，沒有更換", "error")
            return redirect("/settings")

        async def probe() -> str:
            async with open_mcp_source(get_settings().invoice_mcp_url, new_key) as source:
                return await source.current_period()

        try:
            period = await asyncio.wait_for(probe(), timeout=30)
        except AuthError:
            flash(request, "新金鑰沒有通過發票存摺驗證（401），沒有更換。請確認複製完整", "error")
            return redirect("/settings")
        except (SourceError, TimeoutError, OSError):
            flash(request, "暫時連不上發票存摺 MCP，沒有更換，請稍後再試", "error")
            return redirect("/settings")
        mcp_key.save(new_key, expires.isoformat())
        log.info("mcp key replaced from web; expires %s", expires.isoformat())
        flash(request, f"已更換發票存摺金鑰：連線測試成功（目前期別 {period}），到期日 {expires.isoformat()}。"
                       "可以按「立即同步」確認")
        return redirect("/settings")

    @app.post("/settings/features", dependencies=[Depends(require_login), Depends(require_csrf)])
    def set_feature(request: Request, feature: str = Form(""), on: str = Form(""),
                    s: Session = Depends(db_session)):
        """Fix L8: the two switches are independent; each form changes only its own key."""
        from ledger.recurring import next_due

        key = {"budget": features.BUDGET, "recurring": features.RECURRING}.get(feature)
        if key is None:
            flash(request, "未知的功能開關", "error")
            return redirect("/settings")
        enable = on == "1"
        features.set_enabled(s, key, enable)
        label = features.LABELS[key]
        msg = f"已{'開啟' if enable else '關閉'}「{label}」"
        if key == features.BUDGET:
            msg += "，總覽與月報會顯示預算" if enable else "；預算金額都保留，重新開啟就會恢復"
        elif enable:
            dues = sorted(d for r in s.scalars(select(RecurringExpense).where(RecurringExpense.is_active))
                          if (d := next_due(r)) is not None)
            msg += f"，下次產生 {dues[0].isoformat()}（關閉期間的月份不補產生）" if dues else "，可到「固定支出」新增"
        else:
            msg += "；暫停產生交易，已產生的交易與待確認草稿不變"
        flash(request, msg)
        return redirect("/settings")

    # ---------- analysis ----------

    @app.get("/analysis", response_class=HTMLResponse, dependencies=[Depends(require_login)])
    def analysis_page(request: Request, start: str | None = None, end: str | None = None,
                      s: Session = Depends(db_session)):
        t = today_local()
        end_ym = month_from(end) if end else (t.year, t.month)
        start_ym = month_from(start) if start else shift_month(*end_ym, -5)
        if start_ym > end_ym:
            start_ym, end_ym = end_ym, start_ym
        a = stats.analysis(s, start_ym, end_ym)
        ctx = header_context(s, t.year, t.month)
        ctx.update(a=a, max_month=max(a.month_totals + [1]), max_weekday=max([w[1] for w in a.weekdays] + [1]))
        return render(request, "analysis.html", ctx)

    # ---------- settings ----------

    @app.get("/settings", response_class=HTMLResponse, dependencies=[Depends(require_login)])
    def settings_page(request: Request, s: Session = Depends(db_session)):
        from ledger.backup import list_backups
        from ledger.report import previous_month

        t = today_local()
        ctx = header_context(s, t.year, t.month)
        legacy = dict(s.execute(select(LegacyImport.result, func.count()).group_by(LegacyImport.result)).all())
        py, pm = previous_month()
        latest = s.scalars(select(SyncRun).where(SyncRun.mode != "backfill", SyncRun.status != "running")
                           .order_by(SyncRun.id.desc())).first()
        last_periods = []
        if latest is not None:
            last_periods = sorted({r.period for r in s.scalars(select(SyncRun).where(
                SyncRun.mode == latest.mode, SyncRun.started_at >= latest.started_at - 300,
                SyncRun.started_at <= latest.started_at + 300))}, reverse=True)
        since = now_ts() - 30 * 86400
        new_n, cat_n = s.execute(select(func.coalesce(func.sum(SyncRun.inserted_count), 0),
                                        func.coalesce(func.sum(SyncRun.categorised_count), 0))
                                 .where(SyncRun.started_at >= since)).one()
        from ledger.recurring import next_due

        active_rules = s.scalars(select(RecurringExpense).where(RecurringExpense.is_active)
                                 .order_by(RecurringExpense.day_of_month)).all()
        ctx.update(rule_dues=[(r.name, next_due(r)) for r in active_rules],
                   budget_rows=s.scalar(select(func.count()).select_from(Budget)) or 0)
        ctx.update(last_periods=last_periods, hit_new=int(new_n), hit_cat=int(cat_n),
                   rule_count=s.scalar(select(func.count()).select_from(CategoryRule)) or 0,
            categories_all=s.scalars(select(Category).order_by(Category.sort_order, Category.id)).all(),
            methods_all=s.scalars(select(PaymentMethod).order_by(PaymentMethod.sort_order, PaymentMethod.id)).all(),
            runs=s.scalars(select(SyncRun).order_by(SyncRun.id.desc()).limit(8)).all(),
            reports=s.scalars(select(MonthlyReport).order_by(MonthlyReport.month.desc()).limit(6)).all(),
            backups=list_backups()[:5], legacy=legacy, line_ready=bool(get_settings().line_user_id),
            report_month=f"{py:04d}-{pm:02d}")
        return render(request, "settings.html", ctx)

    @app.post("/settings/test-report", dependencies=[Depends(require_login), Depends(require_csrf)])
    def test_report(request: Request, month: str = Form("")):
        from ledger.report import send_test_report

        year, mon = month_from(month)
        try:
            kind = send_test_report(year, mon)
            flash(request, f"已發送 {year} 年 {mon} 月測試月報到你的 LINE（{'Flex 卡片' if kind == 'flex' else '文字版'}）")
        except Exception as exc:  # noqa: BLE001 — show the reason, never the token
            log.warning("test report failed: %s", type(exc).__name__)
            flash(request, f"測試月報發送失敗：{exc}", "error")
        return redirect("/settings")

    def save_named(s: Session, model, item_id: str, name: str, active: str, sort_order: str,
                   color: str | None = None) -> str:
        name = name.strip()[:40]
        if not name:
            raise AmountError("名稱不可空白")
        clash = s.scalars(select(model).where(model.name == name)).first()
        obj = s.get(model, int(item_id)) if item_id.isdigit() else None
        if clash is not None and clash is not obj:
            raise AmountError(f"「{name}」已存在")
        if obj is None:
            obj = model(name=name, sort_order=0, is_active=True)
            s.add(obj)
        obj.name = name
        obj.is_active = bool(active) or item_id == "new"
        obj.sort_order = int(sort_order) if sort_order.lstrip("-").isdigit() else obj.sort_order or 0
        if color is not None:
            if not (len(color) == 7 and color.startswith("#") and all(c in "0123456789abcdefABCDEF" for c in color[1:])):
                raise AmountError("顏色格式錯誤")
            obj.color = color
        return name

    @app.post("/settings/category", dependencies=[Depends(require_login), Depends(require_csrf)])
    def save_category(request: Request, id: str = Form("new"), name: str = Form(""), color: str = Form("#9AA3B2"),
                      active: str = Form(""), sort_order: str = Form("0"), s: Session = Depends(db_session)):
        try:
            saved = save_named(s, Category, id, name, active, sort_order, color)
            flash(request, f"分類「{saved}」已儲存")
        except AmountError as exc:
            s.rollback()
            flash(request, f"未儲存：{exc}", "error")
        return redirect("/settings")

    @app.post("/settings/payment-method", dependencies=[Depends(require_login), Depends(require_csrf)])
    def save_method(request: Request, id: str = Form("new"), name: str = Form(""), active: str = Form(""),
                    sort_order: str = Form("0"), s: Session = Depends(db_session)):
        try:
            saved = save_named(s, PaymentMethod, id, name, active, sort_order)
            flash(request, f"付款方式「{saved}」已儲存")
        except AmountError as exc:
            s.rollback()
            flash(request, f"未儲存：{exc}", "error")
        return redirect("/settings")

    # ---------- export ----------

    @app.get("/export.csv", dependencies=[Depends(require_login)])
    def export_csv(month: str | None = None, s: Session = Depends(db_session)):
        from ledger.export import transactions_csv

        start = end = None
        name = "ledger-all"
        if month:
            start, end = month_range(*month_from(month))
            name = f"ledger-{start[:7]}"
        body = transactions_csv(s, start, end)
        return Response(body, media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{name}.csv"', "Cache-Control": "no-store"})

    @app.get("/export.json", dependencies=[Depends(require_login)])
    def export_json(s: Session = Depends(db_session)):
        from ledger.export import full_json

        return Response(full_json(s), media_type="application/json", headers={
            "Content-Disposition": f'attachment; filename="ledger-{today_local().isoformat()}.json"',
            "Cache-Control": "no-store"})


    return app
