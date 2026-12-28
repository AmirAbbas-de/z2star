"""روت‌های پنل مدیریت وب."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app import texts
from app.config import (
    TZ,
    fmt_date,
    fmt_money,
    local_day_start_utc,
    now_utc,
    settings,
)
from app.database import get_session
from app.models import (
    DEFAULT_SETTINGS,
    Coupon,
    Order,
    Payment,
    Plan,
    PlanTarget,
    Server,
    User,
    get_setting,
    set_setting,
)
from app.services import payments as svc
from app.services import welcome as welcome_service
from app.services.payments import open_panel
from app.services.xui import XUIError, XUIPanel  # XUIPanel برای روت‌های مستقیم پنل
from app.web.auth import checked_form, ensure_csrf, is_logged_in, login_redirect

log = logging.getLogger(__name__)

router = APIRouter()
templates = Jinja2Templates(directory="app/web/templates")
templates.env.filters["money"] = fmt_money
templates.env.filters["fdate"] = fmt_date

PROTECTED_PREFIXES = (
    "",
    "plans",
    "servers",
    "users",
    "orders",
    "payments",
    "coupons",
    "subscriptions",
    "inbounds",
    "wallet",
    "gateways",
    "reports",
    "broadcast",
    "settings",
)


def is_protected(path: str) -> bool:
    if path == "/payment/callback" or path.startswith("/payment/callback/"):
        return False
    if path == "/":
        return True
    for prefix in PROTECTED_PREFIXES:
        if prefix and (path == f"/{prefix}" or path.startswith(f"/{prefix}/")):
            return True
    return False


async def auth_middleware(request: Request, call_next):
    if is_protected(request.url.path) and not is_logged_in(request):
        return login_redirect(request)
    return await call_next(request)


def flash(request: Request, message: str, kind: str = "success") -> None:
    store = request.session.setdefault("flash", [])
    store.append({"kind": kind, "text": message})


async def render(request: Request, name: str, status_code: int = 200, **ctx):
    csrf = ensure_csrf(request)
    flashes = request.session.pop("flash", [])
    async with get_session() as session:
        shop = await get_setting(session, "shop_name", texts.DEFAULT_SHOP)
    ctx.setdefault("path", request.url.path)
    ctx.setdefault("flash", flashes)
    ctx.setdefault("csrf", csrf)
    ctx.setdefault("shop", shop)
    return templates.TemplateResponse(request=request, name=name, context=ctx, status_code=status_code)


# ==================== احراز هویت ====================

@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if is_logged_in(request):
        return RedirectResponse("/", status_code=303)
    return await render(request, "login.html")


@router.post("/login")
async def login_submit(request: Request):
    form = await checked_form(request)
    username = str(form.get("username", "")).strip()
    password = str(form.get("password", ""))
    if username == settings.admin_username and password == settings.admin_password:
        request.session["admin"] = True
        return RedirectResponse("/", status_code=303)
    flash(request, "نام کاربری یا رمز عبور اشتباه است", "danger")
    return RedirectResponse("/login", status_code=303)


@router.post("/logout")
async def logout(request: Request):
    try:
        await checked_form(request)
    except Exception:
        pass
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# ==================== داشبورد ====================

@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    now = now_utc()
    today = local_day_start_utc()
    week_ago = today - timedelta(days=6)
    month_ago = today - timedelta(days=29)
    paid_statuses = ("paid", "delivered")

    async with get_session() as session:
        users_count = (await session.execute(select(func.count(User.id)))).scalar_one()
        total_revenue = (
            await session.execute(select(func.coalesce(func.sum(Order.amount), 0)).where(Order.status.in_(paid_statuses)))
        ).scalar_one()
        rev_today = (
            await session.execute(
                select(func.coalesce(func.sum(Order.amount), 0)).where(
                    Order.status.in_(paid_statuses), Order.paid_at >= today
                )
            )
        ).scalar_one()
        rev_week = (
            await session.execute(
                select(func.coalesce(func.sum(Order.amount), 0)).where(
                    Order.status.in_(paid_statuses), Order.paid_at >= week_ago
                )
            )
        ).scalar_one()
        rev_month = (
            await session.execute(
                select(func.coalesce(func.sum(Order.amount), 0)).where(
                    Order.status.in_(paid_statuses), Order.paid_at >= month_ago
                )
            )
        ).scalar_one()
        pending_orders = (
            await session.execute(select(func.count(Order.id)).where(Order.status == "pending"))
        ).scalar_one()
        active_subs = (
            await session.execute(
                select(func.count(Order.id)).where(Order.status == "delivered", Order.expires_at > now)
            )
        ).scalar_one()
        expiring_subs = (
            await session.execute(
                select(func.count(Order.id)).where(
                    Order.status == "delivered", Order.expires_at > now, Order.expires_at <= now + timedelta(days=7)
                )
            )
        ).scalar_one()
        successful_payments = (
            await session.execute(select(func.count(Payment.id)).where(Payment.status == "paid"))
        ).scalar_one()
        failed_payments = (
            await session.execute(select(func.count(Payment.id)).where(Payment.status.in_(("failed", "canceled", "expired"))))
        ).scalar_one()
        servers_count = (await session.execute(select(func.count(Server.id)))).scalar_one()
        active_servers = (
            await session.execute(select(func.count(Server.id)).where(Server.is_active == True))  # noqa: E712
        ).scalar_one()
        recent = (
            await session.execute(
                select(Order).options(selectinload(Order.user), selectinload(Order.plan)).order_by(Order.created_at.desc()).limit(6)
            )
        ).scalars().all()
        payment_rows = (
            await session.execute(
                select(Payment, User).join(User, Payment.user_id == User.id).order_by(Payment.created_at.desc()).limit(6)
            )
        ).all()
        recent_payments = [{"payment": payment, "user": user} for payment, user in payment_rows]

        chart_start = today - timedelta(days=13)
        rows = (
            await session.execute(
                select(Order.paid_at, Order.amount).where(
                    Order.status.in_(paid_statuses), Order.paid_at != None, Order.paid_at >= chart_start  # noqa: E711
                )
            )
        ).all()
        daily: dict[str, int] = {}
        for paid_at, amount in rows:
            from app.config import to_local
            key = to_local(paid_at).strftime("%Y-%m-%d")
            daily[key] = daily.get(key, 0) + int(amount)
        from app.config import TZ
        from datetime import timezone
        now_local = now.replace(tzinfo=timezone.utc).astimezone(TZ)
        labels = [(now_local - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(13, -1, -1)]
        values = [daily.get(label, 0) for label in labels]

    ctx = {
        "page": "dashboard", "users_count": users_count, "total_revenue": total_revenue,
        "rev_today": rev_today, "rev_week": rev_week, "rev_month": rev_month,
        "pending_orders": pending_orders, "active_subs": active_subs, "expiring_subs": expiring_subs,
        "successful_payments": successful_payments, "failed_payments": failed_payments,
        "servers_count": servers_count, "active_servers": active_servers,
        "recent": recent, "recent_payments": recent_payments,
        "chart_labels": labels, "chart_values": values, "has_chart_data": any(values),
    }
    return await render(request, "dashboard.html", **ctx)


# ==================== پلن‌ها ====================

@router.get("/plans", response_class=HTMLResponse)
async def plans_page(request: Request):
    async with get_session() as session:
        plans = (
            await session.execute(select(Plan).options(selectinload(Plan.server)).order_by(Plan.sort_order, Plan.id))
        ).scalars().all()
        order_counts = dict(
            (await session.execute(select(Order.plan_id, func.count(Order.id)).group_by(Order.plan_id))).all()
        )
    return await render(request, "plans.html", page="plans", plans=plans, order_counts=order_counts)


@router.get("/plans/new", response_class=HTMLResponse)
async def plan_new_page(request: Request):
    async with get_session() as session:
        servers = (await session.execute(select(Server).where(Server.is_active == True))).scalars().all()  # noqa: E712
    return await render(request, "plan_form.html", page="plans", plan=None, servers=servers)


@router.post("/plans/new")
async def plan_new_submit(request: Request):
    form = await checked_form(request)
    async with get_session() as session:
        plan = Plan(
            name=str(form.get("name", "")).strip() or "پلن بدون نام",
            description=str(form.get("description", "")).strip() or None,
            price=int(form.get("price") or 0),
            duration_days=int(form.get("duration_days") or 30),
            traffic_gb=int(form.get("traffic_gb") or 0),
            server_id=int(form.get("server_id") or 0),
            inbound_id=int(form.get("inbound_id") or 0),
            limit_ip=int(form.get("limit_ip") or 0),
            auto_pick=form.get("auto_pick") == "on",
            is_active=form.get("is_active") == "on",
            sort_order=int(form.get("sort_order") or 0),
        )
        session.add(plan)
        await session.flush()
        if plan.server_id and plan.inbound_id:
            session.add(PlanTarget(plan_id=plan.id, server_id=plan.server_id, inbound_id=plan.inbound_id, sort_order=0))
        await session.commit()
    flash(request, "پلن ساخته شد")
    return RedirectResponse("/plans", status_code=303)


@router.get("/plans/{plan_id}", response_class=HTMLResponse)
async def plan_edit_page(request: Request, plan_id: int):
    async with get_session() as session:
        plan = (
            await session.execute(
                select(Plan).where(Plan.id == plan_id).options(selectinload(Plan.targets))
            )
        ).scalar_one_or_none()
        servers = (await session.execute(select(Server).where(Server.is_active == True))).scalars().all()  # noqa: E712
        target_servers = {
            target.server_id: await session.get(Server, target.server_id)
            for target in (plan.targets if plan else [])
        }
    if plan is None:
        flash(request, "پلن یافت نشد", "danger")
        return RedirectResponse("/plans", status_code=303)
    return await render(
        request,
        "plan_form.html",
        page="plans",
        plan=plan,
        servers=servers,
        targets=plan.targets,
        target_servers=target_servers,
    )


@router.post("/plans/{plan_id}")
async def plan_edit_submit(request: Request, plan_id: int):
    form = await checked_form(request)
    async with get_session() as session:
        plan = await session.get(Plan, plan_id)
        if plan is None:
            flash(request, "پلن یافت نشد", "danger")
            return RedirectResponse("/plans", status_code=303)
        plan.name = str(form.get("name", "")).strip() or plan.name
        plan.description = str(form.get("description", "")).strip() or None
        plan.price = int(form.get("price") or 0)
        plan.duration_days = int(form.get("duration_days") or 30)
        plan.traffic_gb = int(form.get("traffic_gb") or 0)
        plan.server_id = int(form.get("server_id") or plan.server_id)
        plan.inbound_id = int(form.get("inbound_id") or plan.inbound_id)
        plan.limit_ip = int(form.get("limit_ip") or 0)
        plan.auto_pick = form.get("auto_pick") == "on"
        plan.is_active = form.get("is_active") == "on"
        plan.sort_order = int(form.get("sort_order") or 0)
        count = (
            await session.execute(select(func.count(PlanTarget.id)).where(PlanTarget.plan_id == plan.id))
        ).scalar_one()
        if count == 0 and plan.server_id and plan.inbound_id:
            session.add(PlanTarget(plan_id=plan.id, server_id=plan.server_id, inbound_id=plan.inbound_id, sort_order=0))
        await session.commit()
    flash(request, "پلن ویرایش شد")
    return RedirectResponse("/plans", status_code=303)


@router.post("/plans/{plan_id}/targets")
async def plan_target_add(request: Request, plan_id: int):
    form = await checked_form(request)
    try:
        server_id = int(str(form.get("server_id", "") or 0).strip())
        inbound_id = int(str(form.get("inbound_id", "") or 0).strip())
    except (TypeError, ValueError):
        server_id = inbound_id = 0
    async with get_session() as session:
        plan = await session.get(Plan, plan_id)
        server = await session.get(Server, server_id) if server_id else None
        if plan is None:
            flash(request, "پلن یافت نشد", "danger")
            return RedirectResponse("/plans", status_code=303)
        if not server_id or not inbound_id or server is None or not server.is_active:
            flash(request, "سرور فعال و اینباند معتبر را انتخاب کنید", "warning")
            return RedirectResponse(f"/plans/{plan_id}", status_code=303)
        duplicate = (
            await session.execute(
                select(PlanTarget.id).where(
                    PlanTarget.plan_id == plan_id,
                    PlanTarget.server_id == server_id,
                    PlanTarget.inbound_id == inbound_id,
                )
            )
        ).first()
        if duplicate:
            flash(request, "این اینباند قبلا به پلن اضافه شده است", "warning")
            return RedirectResponse(f"/plans/{plan_id}", status_code=303)
        order = (
            await session.execute(select(func.count(PlanTarget.id)).where(PlanTarget.plan_id == plan_id))
        ).scalar_one()
        session.add(PlanTarget(plan_id=plan_id, server_id=server_id, inbound_id=inbound_id, sort_order=order))
        await session.commit()
    flash(request, "اینباند به پلن اضافه شد؛ با انتخاب خودکار کم‌بارترین اینباند استفاده می‌شود")
    return RedirectResponse(f"/plans/{plan_id}", status_code=303)


@router.post("/plans/{plan_id}/targets/{target_id}/delete")
async def plan_target_delete(request: Request, plan_id: int, target_id: int):
    await checked_form(request)
    async with get_session() as session:
        target = await session.get(PlanTarget, target_id)
        if target is None or target.plan_id != plan_id:
            flash(request, "تارگت یافت نشد", "danger")
            return RedirectResponse(f"/plans/{plan_id}", status_code=303)
        count = (
            await session.execute(select(func.count(PlanTarget.id)).where(PlanTarget.plan_id == plan_id))
        ).scalar_one()
        if count <= 1:
            flash(request, "حداقل یک اینباند باید برای پلن باقی بماند", "warning")
        else:
            await session.delete(target)
            flash(request, "اینباند از پلن حذف شد")
        await session.commit()
    return RedirectResponse(f"/plans/{plan_id}", status_code=303)


@router.post("/plans/{plan_id}/delete")
async def plan_delete(request: Request, plan_id: int):
    form = await checked_form(request)
    async with get_session() as session:
        plan = await session.get(Plan, plan_id)
        if plan is None:
            flash(request, "پلن یافت نشد", "danger")
            return RedirectResponse("/plans", status_code=303)
        used = (
            await session.execute(select(func.count(Order.id)).where(Order.plan_id == plan_id))
        ).scalar_one()
        if used:
            flash(request, f"این پلن {used} سفارش دارد و قابل حذف نیست؛ فقط غیرفعالش کنید", "warning")
        else:
            await session.delete(plan)
            flash(request, "پلن حذف شد")
        await session.commit()
    return RedirectResponse("/plans", status_code=303)


# ==================== سرورها (3x-ui) ====================

@router.get("/servers", response_class=HTMLResponse)
async def servers_page(request: Request):
    async with get_session() as session:
        servers = (await session.execute(select(Server).order_by(Server.id))).scalars().all()
        plan_counts = dict(
            (await session.execute(select(Plan.server_id, func.count(Plan.id)).group_by(Plan.server_id))).all()
        )
    return await render(request, "servers.html", page="servers", servers=servers, plan_counts=plan_counts)


@router.get("/servers/new", response_class=HTMLResponse)
async def server_new_page(request: Request):
    return await render(request, "server_form.html", page="servers", server=None)


@router.post("/servers/new")
async def server_new_submit(request: Request):
    form = await checked_form(request)
    server = Server(
        name=str(form.get("name", "")).strip() or "سرور جدید",
        base_url=str(form.get("base_url", "")).strip().rstrip("/"),
        username=str(form.get("username", "")).strip(),
        password=str(form.get("password", "")),
        public_address=str(form.get("public_address", "")).strip() or None,
        sub_base_url=str(form.get("sub_base_url", "")).strip().rstrip("/") or None,
        verify_ssl=form.get("verify_ssl") == "on",
        is_active=form.get("is_active") == "on",
    )
    async with get_session() as session:
        session.add(server)
        await session.commit()
    flash(request, "سرور اضافه شد")
    return RedirectResponse("/servers", status_code=303)


@router.get("/servers/{server_id}", response_class=HTMLResponse)
async def server_detail(request: Request, server_id: int):
    async with get_session() as session:
        server = await session.get(Server, server_id)
    if server is None:
        flash(request, "سرور یافت نشد", "danger")
        return RedirectResponse("/servers", status_code=303)

    inbounds = None
    error = None
    try:
        panel = open_panel(server)
        try:
            inbounds = await asyncio.wait_for(panel.get_inbounds(), timeout=20)
        finally:
            await panel.close()
    except XUIError as e:
        error = str(e)
    except Exception as e:
        error = f"ارتباط با پنل برقرار نشد ({e.__class__.__name__})"

    inbound_summaries = []
    if inbounds:
        for i in inbounds:
            import json as _json

            try:
                clients = _json.loads(i.get("settings") or "{}").get("clients") or []
            except (TypeError, ValueError):
                clients = []
            inbound_summaries.append(
                {
                    "id": i.get("id"),
                    "remark": i.get("remark"),
                    "protocol": i.get("protocol"),
                    "port": i.get("port"),
                    "clients": len(clients),
                }
            )
    return await render(
        request,
        "server_detail.html",
        page="servers",
        server=server,
        inbounds=inbound_summaries,
        error=error,
    )


@router.post("/servers/{server_id}")
async def server_edit_submit(request: Request, server_id: int):
    form = await checked_form(request)
    async with get_session() as session:
        server = await session.get(Server, server_id)
        if server is None:
            flash(request, "سرور یافت نشد", "danger")
            return RedirectResponse("/servers", status_code=303)
        server.name = str(form.get("name", "")).strip() or server.name
        server.base_url = str(form.get("base_url", "")).strip().rstrip("/") or server.base_url
        server.username = str(form.get("username", "")).strip() or server.username
        password = str(form.get("password", ""))
        if password:
            server.password = password
        server.public_address = str(form.get("public_address", "")).strip() or None
        server.sub_base_url = str(form.get("sub_base_url", "")).strip().rstrip("/") or None
        server.verify_ssl = form.get("verify_ssl") == "on"
        server.is_active = form.get("is_active") == "on"
        await session.commit()
    flash(request, "سرور ویرایش شد")
    return RedirectResponse(f"/servers/{server_id}", status_code=303)


@router.post("/servers/{server_id}/delete")
async def server_delete(request: Request, server_id: int):
    form = await checked_form(request)
    async with get_session() as session:
        server = await session.get(Server, server_id)
        if server is None:
            flash(request, "سرور یافت نشد", "danger")
            return RedirectResponse("/servers", status_code=303)
        used = (
            await session.execute(select(func.count(Plan.id)).where(Plan.server_id == server_id))
        ).scalar_one()
        target_used = (
            await session.execute(select(func.count(PlanTarget.id)).where(PlanTarget.server_id == server_id))
        ).scalar_one()
        if used or target_used:
            flash(request, f"روی این سرور {used} پلن و {target_used} تارگت تعریف شده؛ اول آن‌ها را حذف یا منتقل کنید", "warning")
        else:
            await session.delete(server)
            flash(request, "سرور حذف شد")
        await session.commit()
    return RedirectResponse("/servers", status_code=303)


@router.get("/servers/{server_id}/inbounds")
async def server_inbounds_json(request: Request, server_id: int):
    if not is_logged_in(request):
        return JSONResponse({"ok": False, "message": "unauthorized"}, status_code=401)
    async with get_session() as session:
        server = await session.get(Server, server_id)
    if server is None:
        return JSONResponse({"ok": False, "message": "سرور یافت نشد"}, status_code=404)
    try:
        panel = open_panel(server)
        try:
            inbounds = await asyncio.wait_for(panel.get_inbounds(), timeout=15)
        finally:
            await panel.close()
    except Exception as e:
        return JSONResponse({"ok": False, "message": str(e)}, status_code=502)
    return JSONResponse(
        {
            "ok": True,
            "inbounds": [
                {"id": i.get("id"), "remark": i.get("remark"), "protocol": i.get("protocol"), "port": i.get("port")}
                for i in inbounds
            ],
        }
    )


# ==================== کاربران ====================

@router.get("/users", response_class=HTMLResponse)
async def users_page(request: Request, q: str = ""):
    query = q.strip()
    stmt = select(User).order_by(User.created_at.desc()).limit(200)
    if query:
        if query.isdigit():
            stmt = stmt.where(User.id == int(query))
        else:
            like = f"%{query}%"
            stmt = stmt.where(User.username.ilike(like) | User.first_name.ilike(like))
    async with get_session() as session:
        users = (await session.execute(stmt)).scalars().all()
    return await render(request, "users.html", page="users", users=users, q=query)


@router.get("/users/{user_id}", response_class=HTMLResponse)
async def user_detail(request: Request, user_id: int):
    async with get_session() as session:
        user = await session.get(User, user_id)
        if user is None:
            flash(request, "کاربر یافت نشد", "danger")
            return RedirectResponse("/users", status_code=303)
        orders = (
            await session.execute(
                select(Order).where(Order.user_id == user_id).options(selectinload(Order.plan)).order_by(Order.created_at.desc())
            )
        ).scalars().all()
        payments = (
            await session.execute(select(Payment).where(Payment.user_id == user_id).order_by(Payment.created_at.desc()))
        ).scalars().all()
        invited = (await session.execute(select(func.count(User.id)).where(User.referred_by_id == user_id))).scalar_one()
    return await render(request, "user_detail.html", page="users", user=user, orders=orders, payments=payments, invited=invited)


@router.post("/users/{user_id}/balance")
async def user_balance(request: Request, user_id: int):
    form = await checked_form(request)
    amount = int(form.get("amount") or 0)
    async with get_session() as session:
        user = await session.get(User, user_id)
        if user is None:
            flash(request, "کاربر یافت نشد", "danger")
            return RedirectResponse("/users", status_code=303)
        user.balance = max(0, user.balance + amount)
        await session.commit()
    flash(request, f"موجودی کاربر به {user.balance:,} تومان تغییر کرد")
    return RedirectResponse(f"/users/{user_id}", status_code=303)


@router.post("/users/{user_id}/ban")
async def user_ban(request: Request, user_id: int):
    await checked_form(request)
    async with get_session() as session:
        user = await session.get(User, user_id)
        if user:
            user.is_banned = not user.is_banned
            await session.commit()
    flash(request, "وضعیت بن کاربر تغییر کرد")
    return RedirectResponse(f"/users/{user_id}", status_code=303)


@router.post("/users/{user_id}/admin")
async def user_admin(request: Request, user_id: int):
    await checked_form(request)
    async with get_session() as session:
        user = await session.get(User, user_id)
        if user:
            user.is_admin = not user.is_admin
            await session.commit()
    flash(request, "دسترسی ادمین کاربر تغییر کرد")
    return RedirectResponse(f"/users/{user_id}", status_code=303)


@router.post("/users/{user_id}/message")
async def user_message(request: Request, user_id: int):
    form = await checked_form(request)
    text = str(form.get("text", "")).strip()
    if text:
        sent = await svc.send_to_user(user_id, "📨 <b>پیام از پشتیبانی:</b>\n\n" + text)
        flash(request, "پیام ارسال شد" if sent else "ارسال نشد (بات فعال نیست یا کاربر ربات را بلاک کرده)", "success" if sent else "warning")
    return RedirectResponse(f"/users/{user_id}", status_code=303)


# ==================== سفارش‌ها ====================

@router.get("/orders", response_class=HTMLResponse)
async def orders_page(request: Request, status: str = ""):
    stmt = select(Order).options(selectinload(Order.user), selectinload(Order.plan)).order_by(Order.created_at.desc()).limit(300)
    if status:
        stmt = stmt.where(Order.status == status)
    async with get_session() as session:
        orders = (await session.execute(stmt)).scalars().all()
    return await render(request, "orders.html", page="orders", orders=orders, status=status)


@router.get("/orders/{order_id}", response_class=HTMLResponse)
async def order_detail(request: Request, order_id: int):
    async with get_session() as session:
        order = (
            await session.execute(
                select(Order)
                .where(Order.id == order_id)
                .options(selectinload(Order.user), selectinload(Order.plan).selectinload(Plan.server))
            )
        ).scalar_one_or_none()
    if order is None:
        flash(request, "سفارش یافت نشد", "danger")
        return RedirectResponse("/orders", status_code=303)
    return await render(request, "order_detail.html", page="orders", order=order)


@router.post("/orders/{order_id}/resend")
async def order_resend(request: Request, order_id: int):
    await checked_form(request)
    async with get_session() as session:
        order = (
            await session.execute(
                select(Order).where(Order.id == order_id).options(selectinload(Order.plan))
            )
        ).scalar_one_or_none()
        if order is None or order.status not in ("delivered", "delivered_disabled", "disabled"):
            flash(request, "برای این سفارش کانفیگ فعالی وجود ندارد", "danger")
            return RedirectResponse(f"/orders/{order_id}", status_code=303)
        try:
            result = await svc.order_configs_live(session, order)
        except XUIError as e:
            flash(request, f"خطا: {e}", "danger")
            return RedirectResponse(f"/orders/{order_id}", status_code=303)
        plan = order.plan
        sent = await svc.send_to_user(
            order.user_id, texts.configs_text(plan.name, result.get("sub_link"), result.get("links") or [])
        )
    flash(request, "کانفیگ‌ها دوباره برای کاربر ارسال شد" if sent else "ارسال نشد (بات غیرفعال است)")
    return RedirectResponse(f"/orders/{order_id}", status_code=303)


@router.post("/orders/{order_id}/reset-traffic")
async def order_reset_traffic(request: Request, order_id: int):
    await checked_form(request)
    async with get_session() as session:
        order = (await session.execute(select(Order).where(Order.id == order_id))).scalar_one_or_none()
        if order is None:
            flash(request, "سفارش یافت نشد", "danger")
            return RedirectResponse("/orders", status_code=303)
        if order.status not in ("delivered", "delivered_disabled", "disabled"):
            flash(request, "ترافیک فقط برای اشتراک فعال یا غیرفعال قابل صفر کردن است", "danger")
            return RedirectResponse(f"/orders/{order_id}", status_code=303)
        try:
            await svc.admin_reset_traffic(session, order)
            flash(request, "ترافیک کاربر صفر شد")
        except XUIError as e:
            flash(request, f"خطا: {e}", "danger")
    return RedirectResponse(f"/orders/{order_id}", status_code=303)


@router.post("/orders/{order_id}/toggle")
async def order_toggle(request: Request, order_id: int):
    await checked_form(request)
    async with get_session() as session:
        order = (await session.execute(select(Order).where(Order.id == order_id))).scalar_one_or_none()
        if order is None:
            flash(request, "سفارش یافت نشد", "danger")
            return RedirectResponse("/orders", status_code=303)
        if order.status not in ("delivered", "delivered_disabled", "disabled"):
            flash(request, "وضعیت این سفارش برای فعال/غیرفعال کردن معتبر نیست", "danger")
            return RedirectResponse(f"/orders/{order_id}", status_code=303)
        enable = order.status in ("disabled", "delivered_disabled")
        try:
            await svc.admin_toggle_client(session, order, enable=enable)
            order.status = "delivered" if enable else "delivered_disabled"
            await session.commit()
            flash(request, "اشتراک فعال شد" if enable else "اشتراک غیرفعال شد")
        except XUIError as e:
            flash(request, f"خطا: {e}", "danger")
    return RedirectResponse(f"/orders/{order_id}", status_code=303)


@router.post("/orders/{order_id}/cancel")
async def order_cancel(request: Request, order_id: int):
    await checked_form(request)
    async with get_session() as session:
        order = (await session.execute(select(Order).where(Order.id == order_id))).scalar_one_or_none()
        if order is None:
            flash(request, "سفارش یافت نشد", "danger")
            return RedirectResponse("/orders", status_code=303)
        deleted = True
        try:
            await svc.admin_delete_client(session, order)
        except XUIError as e:
            deleted = False
            flash(request, f"سفارش محلی لغو شد اما حذف کلاینت از پنل ناموفق بود: {e}", "warning")
        order.status = "canceled"
        await session.commit()
    if deleted:
        flash(request, "سفارش لغو و کلاینت از پنل حذف شد")
    return RedirectResponse(f"/orders/{order_id}", status_code=303)


# ==================== پرداخت‌ها ====================

@router.get("/payments", response_class=HTMLResponse)
async def payments_page(request: Request, status: str = "", ptype: str = ""):
    stmt = (
        select(Payment, User.username, User.first_name)
        .join(User, Payment.user_id == User.id)
        .order_by(Payment.created_at.desc())
        .limit(300)
    )
    if status:
        stmt = stmt.where(Payment.status == status)
    if ptype:
        stmt = stmt.where(Payment.type == ptype)
    async with get_session() as session:
        rows = (await session.execute(stmt)).all()
    payments = [{"p": r[0], "username": r[1], "first_name": r[2]} for r in rows]
    return await render(request, "payments.html", page="payments", payments=payments, status=status, ptype=ptype)


# ==================== کدهای تخفیف ====================


def _parse_coupon_expiry(raw: str):
    """تاریخ میلادی YYYY-MM-DD را به پایان روز تهران (UTC naive) تبدیل می‌کند."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        naive = datetime.strptime(raw, "%Y-%m-%d")
        local_end = naive.replace(hour=23, minute=59, second=59)
        return local_end.replace(tzinfo=TZ).astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


@router.get("/coupons", response_class=HTMLResponse)
async def coupons_page(request: Request):
    async with get_session() as session:
        coupons = (
            await session.execute(select(Coupon).order_by(Coupon.created_at.desc(), Coupon.id.desc()))
        ).scalars().all()
    return await render(request, "coupons.html", page="coupons", coupons=coupons)


@router.post("/coupons/new")
async def coupon_new(request: Request):
    form = await checked_form(request)
    code = str(form.get("code", "")).strip().upper()
    if not code or len(code) > 32:
        flash(request, "کد تخفیف باید بین ۱ تا ۳۲ کاراکتر باشد", "danger")
        return RedirectResponse("/coupons", status_code=303)
    try:
        percent = int(str(form.get("percent", "") or 0).strip())
        fixed = int(str(form.get("fixed_amount", "") or 0).strip())
        max_uses = int(str(form.get("max_uses", "") or 0).strip())
    except (TypeError, ValueError):
        flash(request, "مقادیر عددی کد تخفیف معتبر نیستند", "danger")
        return RedirectResponse("/coupons", status_code=303)
    if not 0 <= percent <= 100 or fixed < 0 or max_uses < 0:
        flash(request, "درصد، مبلغ یا سقف استفاده معتبر نیست", "danger")
        return RedirectResponse("/coupons", status_code=303)
    if percent <= 0 and fixed <= 0:
        flash(request, "درصد یا مبلغ ثابت تخفیف را وارد کنید", "danger")
        return RedirectResponse("/coupons", status_code=303)
    expires_raw = str(form.get("expires_at", "")).strip()
    expires_at = _parse_coupon_expiry(expires_raw)
    if expires_raw and expires_at is None:
        flash(request, "تاریخ انقضا باید به صورت YYYY-MM-DD باشد", "danger")
        return RedirectResponse("/coupons", status_code=303)
    async with get_session() as session:
        dup = (
            await session.execute(select(Coupon.id).where(Coupon.code == code))
        ).first()
        if dup:
            flash(request, "این کد قبلا ثبت شده است", "danger")
            return RedirectResponse("/coupons", status_code=303)
        session.add(
            Coupon(
                code=code,
                percent=percent,
                fixed_amount=fixed,
                max_uses=max_uses,
                expires_at=expires_at,
                is_active=form.get("is_active") == "on",
            )
        )
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            flash(request, "این کد قبلا ثبت شده است", "danger")
            return RedirectResponse("/coupons", status_code=303)
    flash(request, f"کد تخفیف {code} ساخته شد")
    return RedirectResponse("/coupons", status_code=303)


@router.post("/coupons/{coupon_id}/toggle")
async def coupon_toggle(request: Request, coupon_id: int):
    await checked_form(request)
    async with get_session() as session:
        coupon = await session.get(Coupon, coupon_id)
        if coupon is None:
            flash(request, "کد تخفیف یافت نشد", "danger")
            return RedirectResponse("/coupons", status_code=303)
        coupon.is_active = not coupon.is_active
        await session.commit()
    flash(request, "وضعیت کد تخفیف تغییر کرد")
    return RedirectResponse("/coupons", status_code=303)


@router.post("/coupons/{coupon_id}/delete")
async def coupon_delete(request: Request, coupon_id: int):
    await checked_form(request)
    async with get_session() as session:
        coupon = await session.get(Coupon, coupon_id)
        if coupon is None:
            flash(request, "کد تخفیف یافت نشد", "danger")
            return RedirectResponse("/coupons", status_code=303)
        await session.delete(coupon)
        await session.commit()
    flash(request, "کد تخفیف حذف شد")
    return RedirectResponse("/coupons", status_code=303)


# ==================== پیام همگانی ====================

_broadcast_state = {"running": False, "sent": 0, "failed": 0, "total": 0, "text": ""}


async def _broadcast_task(text: str):
    try:
        from app.bot.runner import get_bot

        bot = get_bot()
        if bot is None:
            _broadcast_state.update(running=False, done=True)
            return
        async with get_session() as session:
            user_ids = (await session.execute(select(User.id).where(User.is_banned == False))).scalars().all()  # noqa: E712
        _broadcast_state["total"] = len(user_ids)
        for uid in user_ids:
            try:
                await bot.send_message(uid, text, disable_web_page_preview=True)
                _broadcast_state["sent"] += 1
            except Exception:
                _broadcast_state["failed"] += 1
            await asyncio.sleep(0.06)
    finally:
        _broadcast_state["running"] = False


@router.get("/broadcast", response_class=HTMLResponse)
async def broadcast_page(request: Request):
    return await render(request, "broadcast.html", page="broadcast", bc=_broadcast_state)


@router.post("/broadcast")
async def broadcast_submit(request: Request):
    form = await checked_form(request)
    text = str(form.get("text", "")).strip()
    if not text:
        flash(request, "متن پیام خالی است", "danger")
        return RedirectResponse("/broadcast", status_code=303)
    if _broadcast_state["running"]:
        flash(request, "یک ارسال همگانی در جریان است؛ صبر کنید", "warning")
        return RedirectResponse("/broadcast", status_code=303)
    _broadcast_state.update(running=True, sent=0, failed=0, total=0)
    asyncio.create_task(_broadcast_task(text))
    flash(request, "ارسال همگانی شروع شد؛ پیشرفت را از همین صفحه دنبال کنید", "info")
    return RedirectResponse("/broadcast", status_code=303)


@router.get("/broadcast/status")
async def broadcast_status(request: Request):
    if not is_logged_in(request):
        return JSONResponse({"ok": False}, status_code=401)
    return JSONResponse(_broadcast_state)


# ==================== صفحات عملیاتی ====================

@router.get("/subscriptions", response_class=HTMLResponse)
async def subscriptions_page(request: Request, soon: str = ""):
    now = now_utc()
    async with get_session() as session:
        stmt = (
            select(Order)
            .where(Order.status == "delivered", Order.expires_at > now)
            .options(selectinload(Order.user), selectinload(Order.plan))
            .order_by(Order.expires_at.asc())
            .limit(300)
        )
        if soon == "1":
            stmt = stmt.where(Order.expires_at <= now + timedelta(days=7))
        orders = (await session.execute(stmt)).scalars().all()
    return await render(request, "subscriptions.html", page="subscriptions", orders=orders, soon=soon)


@router.get("/inbounds", response_class=HTMLResponse)
async def inbounds_page(request: Request):
    async with get_session() as session:
        plans = (
            await session.execute(
                select(Plan).join(Server, Plan.server_id == Server.id).options(selectinload(Plan.server)).order_by(Server.name, Plan.id)
            )
        ).scalars().all()
    return await render(request, "inbounds.html", page="servers", plans=plans)


@router.get("/wallet", response_class=HTMLResponse)
async def wallet_page(request: Request):
    async with get_session() as session:
        users = (await session.execute(select(User).order_by(User.balance.desc(), User.id).limit(300))).scalars().all()
        total_balance = (await session.execute(select(func.coalesce(func.sum(User.balance), 0)))).scalar_one()
        topup_total = (
            await session.execute(select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.type == "topup", Payment.status == "paid"))
        ).scalar_one()
    return await render(request, "wallet.html", page="payments", users=users, total_balance=total_balance, topup_total=topup_total)


@router.get("/gateways", response_class=HTMLResponse)
async def gateways_page(request: Request):
    async with get_session() as session:
        merchant = await get_setting(session, "zibal_merchant", "zibal")
        test_mode = await get_setting(session, "zibal_test_mode", "1")
        successful = (await session.execute(select(func.count(Payment.id)).where(Payment.status == "paid"))).scalar_one()
        failed = (await session.execute(select(func.count(Payment.id)).where(Payment.status.in_(("failed", "canceled", "expired"))))).scalar_one()
        pending = (await session.execute(select(func.count(Payment.id)).where(Payment.status == "pending"))).scalar_one()
        revenue = (
            await session.execute(select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.status == "paid"))
        ).scalar_one()
    return await render(
        request, "gateways.html", page="gateways", merchant=merchant, test_mode=test_mode,
        successful=successful, failed=failed, pending=pending, revenue=revenue,
    )


@router.get("/reports", response_class=HTMLResponse)
async def reports_page(request: Request):
    now = now_utc()
    start = now - timedelta(days=29)
    async with get_session() as session:
        rows = (
            await session.execute(
                select(Order.paid_at, Order.amount).where(
                    Order.status.in_(("paid", "delivered")), Order.paid_at != None, Order.paid_at >= start  # noqa: E711
                )
            )
        ).all()
        status_rows = (await session.execute(select(Order.status, func.count(Order.id)).group_by(Order.status))).all()
        payment_status_rows = (await session.execute(select(Payment.status, func.count(Payment.id)).group_by(Payment.status))).all()
        daily: dict[str, int] = {}
        from app.config import to_local
        for paid_at, amount in rows:
            key = to_local(paid_at).strftime("%Y-%m-%d")
            daily[key] = daily.get(key, 0) + int(amount)
        local_now = to_local(now)
        labels = [(local_now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(29, -1, -1)]
        values = [daily.get(label, 0) for label in labels]
        status_counts = dict(status_rows)
        payment_counts = dict(payment_status_rows)
    return await render(
        request, "reports.html", page="reports", labels=labels, values=values,
        has_chart_data=any(values), status_counts=status_counts, payment_counts=payment_counts,
    )


# ==================== تنظیمات ====================

SETTING_KEYS = [key for key in DEFAULT_SETTINGS if not key.startswith("welcome_image_")]


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    async with get_session() as session:
        values = {k: await get_setting(session, k) for k in SETTING_KEYS}
        base_url = settings.base_url
        trial_plan = (
            await session.execute(
                select(Plan)
                .where(Plan.is_trial == True)  # noqa: E712
                .options(selectinload(Plan.server))
            )
        ).scalars().first()
        servers = (
            await session.execute(select(Server).where(Server.is_active == True))  # noqa: E712
        ).scalars().all()
    return await render(
        request,
        "settings.html",
        page="settings",
        values=values,
        base_url=base_url,
        trial_plan=trial_plan,
        servers=servers,
    )


@router.post("/settings")
async def settings_submit(request: Request):
    form = await checked_form(request)
    if "shop_name" in form:
        shop_name = str(form.get("shop_name", "")).strip()
        if not shop_name or len(shop_name) > 100:
            flash(request, "نام فروشگاه باید بین ۱ تا ۱۰۰ کاراکتر باشد", "danger")
            return RedirectResponse("/settings", status_code=303)
    if "welcome_message" in form and len(str(form.get("welcome_message", ""))) > 700:
        flash(request, "پیام خوش‌آمدگویی نباید بیشتر از ۷۰۰ کاراکتر باشد", "danger")
        return RedirectResponse("/settings", status_code=303)
    for key, minimum, maximum in (("referral_percent", 0, 100), ("min_topup", 1000, None)):
        if key not in form:
            continue
        try:
            value = int(str(form.get(key, "")).strip())
        except (TypeError, ValueError):
            flash(request, "مقادیر عددی تنظیمات معتبر نیستند", "danger")
            return RedirectResponse("/settings", status_code=303)
        if value < minimum or (maximum is not None and value > maximum):
            flash(request, "محدوده یکی از مقادیر عددی تنظیمات معتبر نیست", "danger")
            return RedirectResponse("/settings", status_code=303)
    if "force_channel" in form:
        channel = str(form.get("force_channel", "")).strip().lstrip("@").strip()
        if channel and (any(char.isspace() for char in channel) or "/" in channel):
            flash(request, "یوزرنیم کانال اجباری معتبر نیست", "danger")
            return RedirectResponse("/settings", status_code=303)
        form["force_channel"] = channel
    async with get_session() as session:
        for key in SETTING_KEYS:
            if key == "trial_enabled":
                continue  # با فرم جداگانه اشتراک آزمایشی ذخیره می‌شود
            if key == "zibal_test_mode":
                value = "1" if form.get(key) == "on" else "0"
            elif key in form:
                value = str(form.get(key, "")).strip()
            else:
                continue
            await set_setting(session, key, value)
        await session.commit()
    flash(request, "تنظیمات ذخیره شد")
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/trial")
async def settings_trial(request: Request):
    form = await checked_form(request)
    enabled = "1" if form.get("enabled") == "on" else "0"
    try:
        server_id = int(str(form.get("server_id", "") or 0).strip())
        inbound_id = int(str(form.get("inbound_id", "") or 0).strip())
        traffic_gb = int(str(form.get("traffic_gb", "1") or 1).strip())
        hours = int(str(form.get("duration_hours", "2") or 2).strip())
    except (TypeError, ValueError):
        flash(request, "مقادیر اشتراک آزمایشی معتبر نیستند", "danger")
        return RedirectResponse("/settings", status_code=303)
    if traffic_gb < 0 or hours < 1:
        flash(request, "حجم نمی‌تواند منفی باشد و مدت باید حداقل یک ساعت باشد", "danger")
        return RedirectResponse("/settings", status_code=303)
    async with get_session() as session:
        trial = (
            await session.execute(select(Plan).where(Plan.is_trial == True))  # noqa: E712
        ).scalars().first()
        if server_id:
            server = await session.get(Server, server_id)
            if server is None or not server.is_active:
                flash(request, "سرور انتخاب‌شده فعال نیست", "danger")
                return RedirectResponse("/settings", status_code=303)
        if server_id and inbound_id:
            if trial is None:
                trial = Plan(name="اشتراک آزمایشی رایگان", price=0, is_trial=True)
                session.add(trial)
            trial.price = 0
            trial.traffic_gb = traffic_gb
            trial.duration_hours = hours
            trial.server_id = server_id
            trial.inbound_id = inbound_id
            trial.limit_ip = 1
            trial.is_active = True
            trial.description = "اشتراک آزمایشی رایگان - هر کاربر یک بار"
        await set_setting(session, "trial_enabled", enabled)
        await session.commit()
        valid = trial is not None and bool(trial.server_id) and bool(trial.inbound_id)
        if enabled and valid:
            flash(request, "اشتراک آزمایشی ذخیره و فعال شد")
        elif enabled:
            flash(request, "اشتراک آزمایشی فعال شد اما سرور/اینباند انتخاب نشده؛ دکمه آزمایشی نمایش داده نمی‌شود", "warning")
        else:
            flash(request, "اشتراک آزمایشی غیرفعال شد")
    return RedirectResponse("/settings", status_code=303)


# ==================== ظاهر و خوش‌آمدگویی ربات ====================

@router.get("/settings/bot-appearance", response_class=HTMLResponse)
async def bot_appearance_page(request: Request):
    async with get_session() as session:
        appearance = await welcome_service.appearance_settings(session)
        shop = await get_setting(session, "shop_name", texts.DEFAULT_SHOP)
    return await render(
        request, "bot_appearance.html", page="settings", appearance=appearance, shop=shop,
        welcome_text=texts.welcome(shop, appearance["message"]),
        welcome_preview=texts.welcome_plain(shop, appearance["message"]),
        menu=[button for row in texts.MAIN_MENU for button in row],
    )


@router.get("/settings/bot-appearance/preview", response_class=HTMLResponse)
async def bot_appearance_preview(request: Request):
    async with get_session() as session:
        appearance = await welcome_service.appearance_settings(session)
        shop = await get_setting(session, "shop_name", texts.DEFAULT_SHOP)
    return await render(
        request, "bot_appearance_preview.html", page="settings", appearance=appearance, shop=shop,
        welcome_text=texts.welcome(shop, appearance["message"]),
        welcome_preview=texts.welcome_plain(shop, appearance["message"]),
        menu=[button for row in texts.MAIN_MENU for button in row],
    )


@router.post("/settings/bot-appearance")
async def bot_appearance_submit(request: Request):
    form = await checked_form(request)
    message = str(form.get("welcome_message", "")).strip()
    if len(message) > 700:
        flash(request, "پیام خوش‌آمدگویی نباید بیشتر از ۷۰۰ کاراکتر باشد", "danger")
        return RedirectResponse("/settings/bot-appearance", status_code=303)
    async with get_session() as session:
        await set_setting(session, "welcome_message", message)
        await set_setting(session, "welcome_image_enabled", "1" if form.get("welcome_image_enabled") == "on" else "0")
        await session.commit()
    flash(request, "تنظیمات ظاهر ربات ذخیره شد")
    return RedirectResponse("/settings/bot-appearance", status_code=303)


@router.post("/settings/bot-appearance/image")
async def bot_appearance_upload(request: Request):
    form = await checked_form(request)
    upload = form.get("image")
    if upload is None or not hasattr(upload, "read"):
        flash(request, "لطفا یک فایل تصویر انتخاب کنید", "danger")
        return RedirectResponse("/settings/bot-appearance", status_code=303)
    try:
        data = await upload.read(welcome_service.MAX_IMAGE_BYTES + 1)
        if len(data) > welcome_service.MAX_IMAGE_BYTES:
            raise ValueError("حجم تصویر بیشتر از ۵ مگابایت است")
        async with get_session() as session:
            await welcome_service.save_welcome_image(session, data)
    except ValueError as exc:
        flash(request, str(exc), "danger")
    except Exception:
        log.exception("welcome image upload failed")
        flash(request, "ذخیره تصویر ناموفق بود؛ فایل و مسیر storage را بررسی کنید", "danger")
    finally:
        try:
            await upload.close()
        except Exception:
            pass
    return RedirectResponse("/settings/bot-appearance", status_code=303)


@router.get("/settings/bot-appearance/image/view")
async def bot_appearance_image(request: Request):
    async with get_session() as session:
        image_path = await get_setting(session, "welcome_image_path", "")
    asset = welcome_service.read_welcome_image(image_path)
    if asset is None:
        raise HTTPException(status_code=404, detail="تصویر یافت نشد")
    data, media_type = asset
    return Response(content=data, media_type=media_type, headers={"Cache-Control": "private, max-age=300"})


@router.post("/settings/bot-appearance/image/remove")
async def bot_appearance_remove(request: Request):
    await checked_form(request)
    async with get_session() as session:
        await welcome_service.remove_welcome_image(session)
    flash(request, "تصویر خوش‌آمدگویی حذف شد")
    return RedirectResponse("/settings/bot-appearance", status_code=303)


@router.post("/settings/bot-appearance/restore")
async def bot_appearance_restore(request: Request):
    await checked_form(request)
    async with get_session() as session:
        await welcome_service.restore_defaults(session)
    flash(request, "تنظیمات پیش‌فرض بازگردانی شد")
    return RedirectResponse("/settings/bot-appearance", status_code=303)


# ==================== کال‌بک زیبال (عمومی) ====================

@router.get("/payment/callback", response_class=HTMLResponse)
async def zibal_callback(request: Request):
    """Callback تنها یک سیگنال است؛ اعتبارسنجی همیشه با verify/inquiry انجام می‌شود."""
    qs = request.query_params
    track_id_raw = qs.get("trackId", "")
    ok = False
    message = ""
    plan_name = None
    bot_username = ""
    try:
        if not track_id_raw.isdigit() or int(track_id_raw) <= 0:
            message = "پارامترهای کال‌بک نامعتبر است"
        else:
            track_id = int(track_id_raw)
            async with get_session() as session:
                bot_username = await get_setting(session, "bot_username", "")
                payment = (
                    await session.execute(select(Payment).where(Payment.track_id == track_id))
                ).scalar_one_or_none()
                callback_order = qs.get("orderId")
                if payment is not None and callback_order:
                    expected = f"topup-{payment.id}" if payment.type == "topup" else str(payment.order_id)
                    if callback_order != expected:
                        message = "شناسه سفارش کال‌بک با پرداخت محلی مطابقت ندارد"
                        return await render(request, "callback_result.html", ok=False, message=message, bot_username=bot_username)

                # success/status کال‌بک قابل جعل هستند؛ حتی برای failed هم verify authoritative لازم است.
                result = await svc.verify_payment(session, track_id)
                if not result["ok"]:
                    message = result.get("message") or "پرداخت تایید نشد"
                else:
                    payment = result["payment"]
                    if payment.type == "topup":
                        if result.get("already"):
                            message = texts.PAYMENT_ALREADY
                        else:
                            await svc.fulfill_paid_payment(session, payment)
                            ok = True
                            message = f"کیف پول شما به مبلغ {payment.amount:,} تومان شارژ شد ✅"
                    else:
                        order = await session.get(Order, payment.order_id) if payment.order_id else None
                        if result.get("already") and order is not None and order.status in (
                            "delivered", "delivered_disabled", "disabled"
                        ):
                            message = texts.PAYMENT_ALREADY
                        else:
                            err = await svc.fulfill_paid_payment(session, payment)
                            if err:
                                message = "پرداخت انجام شد اما فعال‌سازی اشتراک با خطا مواجه شد؛ پشتیبانی رسیدگی می‌کند ⚠️"
                            else:
                                ok = True
                                if order is not None:
                                    plan = await session.get(Plan, order.plan_id)
                                    plan_name = plan.name if plan else None
                                message = texts.payment_successful(plan_name)
    except Exception:
        log.exception("callback error")
        message = "خطا در پردازش پرداخت؛ لطفا بعدا وضعیت تراکنش را بررسی کنید"

    return await render(
        request,
        "callback_result.html",
        ok=ok,
        message=message,
        bot_username=bot_username,
    )
