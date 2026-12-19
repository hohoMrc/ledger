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
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.sessions import SessionMiddleware

from ledger import stats
from ledger.classify import apply_rules_to_uncategorised, remember_merchant
from ledger.config import get_settings
from ledger.db import session_scope
from ledger.models import Category, Invoice, PaymentMethod, Transaction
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
        client = request.client.host if request.client else "unknown"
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
        ctx.update(view=view, recent=stats.recent(s), max_trend=max([p.cents for p in view.trend] + [1]))
        return render(request, "dashboard.html", ctx)

    @app.post("/sync", dependencies=[Depends(require_login), Depends(require_csrf)])
    async def sync_now(request: Request, next: str = Form("")):
        from ledger.sync import run_sync

        if sync_lock.locked():
            flash(request, "同步已在進行中，請稍候再重新整理", "warn")
            return RedirectResponse(safe_next(next), status_code=303)
        async with sync_lock:
            result = await run_sync(None, mode="manual")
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
                 q: str | None, status: str | None, attention: str | None):
        stmt = select(Transaction).options(selectinload(Transaction.category), selectinload(Transaction.payment_method),
                                           selectinload(Transaction.invoice))
        if month:
            start, end = month_range(*month_from(month))
            stmt = stmt.where(Transaction.local_date >= start, Transaction.local_date < end)
        stmt = stmt.where(Transaction.status == (status if status in ("active", "excluded", "deleted") else "active"))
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
            stmt = stmt.where(or_(Transaction.merchant_name.like(like), Transaction.note.like(like)))
        return stmt.order_by(Transaction.local_date.desc(), Transaction.occurred_at.desc(), Transaction.id.desc())

    @app.get("/transactions", response_class=HTMLResponse, dependencies=[Depends(require_login)])
    def transactions(request: Request, month: str | None = None, category: str | None = None,
                     payment: str | None = None, source: str | None = None, q: str | None = None,
                     status: str | None = None, attention: str | None = None, s: Session = Depends(db_session)):
        if month is None and not attention and not q:
            month = month_key(today_local())
        stmt = tx_query(month, category, payment, source, q, status, attention)
        rows = s.scalars(stmt.limit(PAGE_SIZE + 1)).all()
        total = sum(t.signed_cents for t in rows[:PAGE_SIZE])
        year, mon = month_from(month)
        ctx = header_context(s, year, mon)
        ctx.update(lookups(s))
        ctx.update(rows=rows[:PAGE_SIZE], truncated=len(rows) > PAGE_SIZE, total=total,
                   f={"month": month or "", "category": category or "", "payment": payment or "",
                      "source": source or "", "q": q or "", "status": status or "", "attention": attention or ""},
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
            tx.category_source = "manual" if new_cat else "none"
            tx.category_reason = "手動指定" if new_cat else ""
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
        except AmountError:
            cat = None
        if not ids or cat is None:
            flash(request, "請勾選交易並選擇分類", "warn")
            return RedirectResponse(next_url, status_code=303)
        now = now_ts()
        for tx in s.scalars(select(Transaction).where(Transaction.id.in_(ids))).all():
            tx.category_id, tx.category_source, tx.category_reason = cat, "manual", "手動指定（批次）"
            tx.is_reviewed, tx.updated_at = True, now
        flash(request, f"已將 {len(ids)} 筆改為「{s.get(Category, cat).name}」")
        return RedirectResponse(next_url, status_code=303)

    # ---------- inbox ----------

    @app.get("/inbox", response_class=HTMLResponse, dependencies=[Depends(require_login)])
    def inbox(request: Request, s: Session = Depends(db_session)):
        rows = s.scalars(select(Transaction).options(selectinload(Transaction.invoice))
                         .where(Transaction.status == "active", Transaction.category_id.is_(None))
                         .order_by(Transaction.local_date.desc(), Transaction.id.desc()).limit(PAGE_SIZE)).all()
        t = today_local()
        ctx = header_context(s, t.year, t.month)
        ctx.update(lookups(s))
        ctx.update(rows=rows)
        return render(request, "inbox.html", ctx)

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
        ctx.update(error="", values={"local_date": today_local().isoformat()})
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

    return app
