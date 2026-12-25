"""لایه پرداخت و فعال‌سازی/تمدید اشتراک: زیبال + 3x-ui + ارسال به کاربر."""
from __future__ import annotations

import logging
import secrets
import time

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import now_utc, settings
from app.database import get_session
from app.models import Order, Payment, Plan, Server, User, get_setting
from app.services.xui import (
    XUIError,
    XUIPanel,
    build_links,
    build_sub_link,
    make_client,
    ms_to_utc_naive,
    new_sub_id,
    now_ms,
)
from app.services.zibal import ZibalError, ZibalGateway, payment_page_url

log = logging.getLogger(__name__)


class NotEnoughBalance(Exception):
    pass


# ---------- درگاه ----------

async def get_gateway(session) -> ZibalGateway:
    merchant = await get_setting(session, "zibal_merchant") or "zibal"
    if (await get_setting(session, "zibal_test_mode", "0")) == "1":
        merchant = "zibal"  # سندباکس زیبال
    return ZibalGateway(merchant)


# ---------- ساخت پرداخت ----------

async def create_online_order_payment(session, user: User, plan: Plan, renew_for_order_id: int | None = None) -> Payment:
    order = Order(
        user_id=user.id,
        plan_id=plan.id,
        amount=plan.price,
        status="pending",
        renew_for_order_id=renew_for_order_id,
    )
    session.add(order)
    await session.flush()

    payment = Payment(user_id=user.id, type="online", order_id=order.id, amount=plan.price, status="pending")
    session.add(payment)
    await session.flush()

    gateway = await get_gateway(session)
    callback = f"{settings.base_url}/payment/callback"
    track_id = await gateway.request(
        amount_toman=plan.price,
        callback_url=callback,
        order_id=order.id,
        description=f"خرید اشتراک - سفارش {order.id}",
    )
    payment.track_id = track_id
    await session.commit()
    return payment


async def create_topup_payment(session, user: User, amount: int) -> Payment:
    payment = Payment(user_id=user.id, type="topup", amount=amount, status="pending")
    session.add(payment)
    await session.flush()

    gateway = await get_gateway(session)
    callback = f"{settings.base_url}/payment/callback"
    track_id = await gateway.request(
        amount_toman=amount,
        callback_url=callback,
        order_id=f"topup-{payment.id}",
        description="شارژ کیف پول",
    )
    payment.track_id = track_id
    await session.commit()
    return payment


# ---------- تایید پرداخت ----------

async def verify_payment(session, track_id: int | str) -> dict:
    """تایید پرداخت نزد زیبال و ثبت نتیجه. اگر قبلا پردازش شده باشد idempotent است."""
    payment = (
        await session.execute(select(Payment).where(Payment.track_id == int(track_id)))
    ).scalar_one_or_none()
    if payment is None:
        return {"ok": False, "code": "not_found", "message": "پرداخت با این شناسه یافت نشد"}
    if payment.status == "paid":
        return {"ok": True, "already": True, "payment": payment, "message": "این پرداخت قبلا تایید شده است"}

    gateway = await get_gateway(session)
    res = await gateway.verify(payment.track_id)
    if res.get("result") != 100:
        return {"ok": False, "code": "unverified", "message": res.get("message") or "پرداخت ناموفق بود", "payment": payment}

    payment.status = "paid"
    payment.paid_at = now_utc()
    user = await session.get(User, payment.user_id)

    if payment.type == "topup":
        user.balance += int(payment.amount)
    else:
        order = await session.get(Order, payment.order_id)
        if order is not None:
            order.status = "paid"
            order.paid_at = now_utc()
            await grant_referral_bonus(session, user, int(order.amount))
    await session.commit()
    return {"ok": True, "payment": payment, "message": "پرداخت با موفقیت تایید شد"}


async def grant_referral_bonus(session, user: User, amount: int) -> None:
    """پورسانت معرف روی اولین خرید موفق کاربر."""
    if user.first_purchase_at is not None:
        return
    if user.referred_by_id:
        referrer = await session.get(User, user.referred_by_id)
        if referrer is not None and not referrer.is_banned:
            try:
                percent = int(await get_setting(session, "referral_percent", "10") or "0")
            except ValueError:
                percent = 0
            bonus = int(amount) * percent // 100
            if bonus > 0:
                referrer.balance += int(bonus)
                from app.bot.runner import get_bot

                bot = get_bot()
                if bot:
                    try:
                        await bot.send_message(
                            referrer.id,
                            f"🎁 <b>{bonus:,} تومان</b> پورسانت معرفی به حساب شما اضافه شد.",
                        )
                    except Exception:
                        pass
    user.first_purchase_at = now_utc()


# ---------- پرداخت با کیف پول ----------

async def buy_with_wallet(session, user: User, plan: Plan, renew_for_order_id: int | None = None) -> Order:
    if user.balance < plan.price:
        raise NotEnoughBalance(f"موجودی کیف پول شما {user.balance:,} تومان است")
    user.balance -= int(plan.price)
    order = Order(
        user_id=user.id,
        plan_id=plan.id,
        amount=plan.price,
        status="paid",
        paid_at=now_utc(),
        renew_for_order_id=renew_for_order_id,
    )
    session.add(order)
    await session.flush()
    payment = Payment(user_id=user.id, type="wallet", order_id=order.id, amount=plan.price, status="paid", paid_at=now_utc())
    session.add(payment)
    await grant_referral_bonus(session, user, int(plan.price))
    await session.commit()
    return order


# ---------- فعال‌سازی (ساخت کانفیگ روی 3x-ui) ----------

async def _load_plan_with_server(session, plan_id: int) -> Plan:
    plan = (
        await session.execute(select(Plan).where(Plan.id == plan_id).options(selectinload(Plan.server)))
    ).scalar_one()
    return plan


async def provision_order(session, order: Order) -> dict:
    """ساخت کلاینت روی اینباند پنل و ثبت مشخصات در سفارش. خروجی برای ساخت پیام."""
    plan = await _load_plan_with_server(session, order.plan_id)
    server = plan.server
    panel = XUIPanel(server.base_url, server.username, server.password, verify_ssl=bool(server.verify_ssl))
    try:
        inbounds = await panel.get_inbounds()
        inbound = next((i for i in inbounds if int(i.get("id") or 0) == int(plan.inbound_id)), None)
        if inbound is None:
            raise XUIError(f"اینباند شماره {plan.inbound_id} روی سرور «{server.name}» یافت نشد")

        email = f"tg{order.user_id}o{order.id}"
        sub_id = new_sub_id()
        total_bytes = int(plan.traffic_gb) * 1024**3 if int(plan.traffic_gb) > 0 else 0
        expiry_ms = now_ms() + int(plan.duration_days) * 86400000
        client = make_client(
            inbound,
            email=email,
            total_bytes=total_bytes,
            expiry_ms=expiry_ms,
            limit_ip=int(plan.limit_ip or 0),
            tg_id=order.user_id,
            sub_id=sub_id,
        )
        await panel.add_client(int(plan.inbound_id), client)
    finally:
        await panel.close()

    order.remark = email
    order.client_uuid = client["id"]
    order.sub_id = sub_id
    order.status = "delivered"
    order.expires_at = ms_to_utc_naive(expiry_ms)

    server_host = server.public_address or (server.base_url.split("//")[-1].split("/")[0].split(":")[0])
    links = build_links(inbound, client, server_host)
    sub_link = build_sub_link(server.sub_base_url, sub_id)
    return {"links": links, "sub_link": sub_link, "client": client, "inbound": inbound}


async def extend_subscription(session, order: Order) -> dict:
    """تمدید یک اشتراک موجود: تمدید زمان و افزودن حجم روی همان کلاینت پنل."""
    plan = await _load_plan_with_server(session, order.plan_id)
    server = plan.server
    panel = XUIPanel(server.base_url, server.username, server.password, verify_ssl=bool(server.verify_ssl))
    try:
        inbounds = await panel.get_inbounds()
        inbound = next((i for i in inbounds if int(i.get("id") or 0) == int(plan.inbound_id)), None)
        if inbound is None:
            raise XUIError(f"اینباند شماره {plan.inbound_id} روی سرور «{server.name}» یافت نشد")

        clients = _clients_of(inbound)
        client = next(
            (c for c in clients if c.get("id") == order.client_uuid or c.get("email") == order.remark),
            None,
        )
        if client is None:
            raise XUIError("اشتراک قبلی روی پنل یافت نشد؛ لطفا یک خرید جدید انجام دهید")

        now = now_ms()
        base = max(int(client.get("expiryTime") or 0), now)
        new_expiry = base + int(plan.duration_days) * 86400000
        extra_bytes = int(plan.traffic_gb) * 1024**3 if int(plan.traffic_gb) > 0 else 0
        client["expiryTime"] = new_expiry
        if extra_bytes:
            client["totalGB"] = int(client.get("totalGB") or 0) + extra_bytes
        client["enable"] = True
        await panel.update_client(int(plan.inbound_id), client)
    finally:
        await panel.close()

    order.expires_at = ms_to_utc_naive(new_expiry)
    order.status = "delivered"

    server_host = server.public_address or (server.base_url.split("//")[-1].split("/")[0].split(":")[0])
    links = build_links(inbound, client, server_host)
    sub_link = build_sub_link(server.sub_base_url, order.sub_id)
    return {"links": links, "sub_link": sub_link, "client": client, "inbound": inbound, "renewed": True}


def _clients_of(inbound: dict) -> list[dict]:
    import json as _json

    try:
        settings = _json.loads(inbound.get("settings") or "{}")
        return settings.get("clients") or []
    except (TypeError, ValueError):
        return []


# ---------- ارسال پیام به کاربر ----------

async def send_to_user(chat_id: int, text: str) -> bool:
    from app.bot.runner import get_bot

    bot = get_bot()
    if bot is None:
        log.info("BOT disabled - message not sent to %s: %s", chat_id, text[:80])
        return False
    try:
        await bot.send_message(chat_id, text, disable_web_page_preview=True)
        return True
    except Exception as e:
        log.warning("send to %s failed: %s", chat_id, e)
        return False


# ---------- اجرای کامل پس از پرداخت موفق ----------

async def fulfill_paid_payment(session, payment: Payment) -> str | None:
    """فعال‌سازی/تمدید اشتراک یا شارژ کیف پول پس از تایید پرداخت. خطا را برمی‌گرداند (یا None)."""
    user = await session.get(User, payment.user_id)

    if payment.type == "topup":
        await send_to_user(user.id, f"✅ کیف پول شما به مبلغ <b>{payment.amount:,} تومان</b> شارژ شد.")
        return None

    order = await session.get(Order, payment.order_id)
    if order is None:
        return "سفارش مرتبط با این پرداخت یافت نشد"

    try:
        if order.renew_for_order_id:
            original = await session.get(Order, order.renew_for_order_id)
            result = await extend_subscription(session, original)
            await send_to_user(
                user.id,
                _renew_done_text(original, plan=await _load_plan_with_server(session, order.plan_id), result=result),
            )
        else:
            result = await provision_order(session, order)
            plan = await _load_plan_with_server(session, order.plan_id)
            await send_to_user(user.id, _delivery_text(order, plan, result))
        await session.commit()
        return None
    except XUIError as e:
        order.status = "failed"
        await session.commit()
        log.error("provision failed for order %s: %s", order.id, e)
        await send_to_user(
            user.id,
            "⚠️ پرداخت شما ثبت شد اما فعال‌سازی اشتراک با خطا مواجه شد.\n"
            "پشتیبانی به‌زودی رسیدگی می‌کند. خطا: " + str(e),
        )
        return str(e)


async def fulfill_new_order(session, order: Order) -> str | None:
    """فعال‌سازی یک سفارش پرداخت‌شده (مثلا خرید با کیف پول) و ارسال کانفیگ."""
    try:
        result = await provision_order(session, order)
        plan = await _load_plan_with_server(session, order.plan_id)
        await send_to_user(order.user_id, _delivery_text(order, plan, result))
        await session.commit()
        return None
    except XUIError as e:
        order.status = "failed"
        await session.commit()
        log.error("provision failed for order %s: %s", order.id, e)
        return str(e)


# ---------- متن پیام‌ها ----------

def _delivery_text(order: Order, plan: Plan, result: dict) -> str:
    import html as _html

    parts = [
        "✅ <b>اشتراک شما با موفقیت فعال شد!</b>",
        "",
        f"📦 پلن: <b>{_html.escape(plan.name)}</b>",
        f"📊 حجم: <b>{plan.traffic_gb if plan.traffic_gb > 0 else 'نامحدود'}</b>"
        + (f" گیگابایت" if plan.traffic_gb > 0 else ""),
        f"📅 اعتبار تا: <b>{order.expires_at.strftime('%Y-%m-%d %H:%M')}</b> (تهران)",
        f"🔐 محدودیت دستگاه: <b>{plan.limit_ip if plan.limit_ip > 0 else 'نامحدود'}</b>",
        "",
    ]
    if result.get("sub_link"):
        parts += [
            "🔗 <b>لینک اشتراک (به‌روزرسانی خودکار):</b>",
            f"<code>{_html.escape(result['sub_link'])}</code>",
            "",
        ]
    if result.get("links"):
        parts.append("⚙️ <b>کانفیگ‌ها:</b>")
        for link in result["links"]:
            parts.append(f"<code>{_html.escape(link)}</code>")
        parts.append("")
    parts.append(
        "📌 نحوه استفاده: در اپلیکیشن (v2rayNG / Streisand / Nekobox / Hiddify) از منوی +، گزینه «Import from clipboard» را بزنید یا لینک اشتراک را اضافه کنید."
    )
    return "\n".join(parts)


def _renew_done_text(original: Order, plan: Plan, result: dict) -> str:
    import html as _html

    parts = [
        "♻️ <b>اشتراک شما تمدید شد!</b>",
        "",
        f"📦 پلن: <b>{_html.escape(plan.name)}</b>",
        f"📅 اعتبار جدید تا: <b>{original.expires_at.strftime('%Y-%m-%d %H:%M')}</b> (تهران)",
    ]
    if result.get("sub_link"):
        parts += ["", "🔗 لینک اشتراک شما تغییری نکرده است:", f"<code>{_html.escape(result['sub_link'])}</code>"]
    return "\n".join(parts)


# ---------- ابزارهای پنل مدیریت ----------

async def order_configs_live(session, order: Order) -> dict:
    """دریافت کانفیگ‌های زنده سفارش از پنل (برای ارسال مجدد و نمایش)."""
    plan = await _load_plan_with_server(session, order.plan_id)
    server = plan.server
    panel = XUIPanel(server.base_url, server.username, server.password, verify_ssl=bool(server.verify_ssl))
    try:
        inbounds = await panel.get_inbounds()
        inbound = next((i for i in inbounds if int(i.get("id") or 0) == int(plan.inbound_id)), None)
        if inbound is None:
            raise XUIError(f"اینباند {plan.inbound_id} یافت نشد")
        clients = _clients_of(inbound)
        client = next(
            (c for c in clients if c.get("id") == order.client_uuid or c.get("email") == order.remark),
            None,
        )
        if client is None:
            raise XUIError("کلاینت روی پنل یافت نشد (حذف شده است)")
        server_host = server.public_address or (server.base_url.split("//")[-1].split("/")[0].split(":")[0])
        links = build_links(inbound, client, server_host)
        sub_link = build_sub_link(server.sub_base_url, order.sub_id)
        traffic = None
        try:
            traffic = await panel.get_client_traffic(order.remark or "")
        except XUIError:
            pass
        return {"links": links, "sub_link": sub_link, "client": client, "traffic": traffic, "plan": plan}
    finally:
        await panel.close()


async def admin_toggle_client(session, order: Order, enable: bool) -> None:
    plan = await _load_plan_with_server(session, order.plan_id)
    server = plan.server
    panel = XUIPanel(server.base_url, server.username, server.password, verify_ssl=bool(server.verify_ssl))
    try:
        inbounds = await panel.get_inbounds()
        inbound = next((i for i in inbounds if int(i.get("id") or 0) == int(plan.inbound_id)), None)
        if inbound is None:
            raise XUIError(f"اینباند {plan.inbound_id} یافت نشد")
        client = next(
            (c for c in _clients_of(inbound) if c.get("id") == order.client_uuid or c.get("email") == order.remark),
            None,
        )
        if client is None:
            raise XUIError("کلاینت روی پنل یافت نشد")
        client["enable"] = enable
        await panel.update_client(int(plan.inbound_id), client)
    finally:
        await panel.close()


async def admin_reset_traffic(session, order: Order) -> None:
    plan = await _load_plan_with_server(session, order.plan_id)
    server = plan.server
    panel = XUIPanel(server.base_url, server.username, server.password, verify_ssl=bool(server.verify_ssl))
    try:
        await panel.reset_traffic(int(plan.inbound_id), order.remark or "")
    finally:
        await panel.close()


async def admin_delete_client(session, order: Order) -> None:
    plan = await _load_plan_with_server(session, order.plan_id)
    server = plan.server
    panel = XUIPanel(server.base_url, server.username, server.password, verify_ssl=bool(server.verify_ssl))
    try:
        if order.client_uuid:
            try:
                await panel.delete_client(int(plan.inbound_id), order.client_uuid)
            except XUIError as e:
                if "not exist" not in str(e).lower():
                    raise
    finally:
        await panel.close()
