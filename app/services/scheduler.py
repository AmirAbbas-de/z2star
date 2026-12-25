"""کارهای زمان‌بندی‌شده: پاکسازی پرداخت‌های نیمه‌تمام و یادآوری انقضای اشتراک."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from app.config import TZ, now_utc
from app.database import get_session
from app.models import Order, Payment, get_setting
from app.services.payments import send_to_user

log = logging.getLogger(__name__)

CLEANUP_MINUTES = 30  # پرداخت‌های pending قدیمی‌تر از این لغو می‌شوند
REMIND_DAYS = 3       # چند روز قبل از انقضا یادآوری شود


async def cleanup_pending_payments() -> None:
    cutoff = now_utc() - timedelta(minutes=CLEANUP_MINUTES)
    try:
        async with get_session() as session:
            payments = (
                await session.execute(select(Payment).where(Payment.status == "pending", Payment.created_at < cutoff))
            ).scalars().all()
            for p in payments:
                p.status = "canceled"
                if p.order_id:
                    order = await session.get(Order, p.order_id)
                    if order is not None and order.status == "pending":
                        order.status = "canceled"
            await session.commit()
    except Exception as e:
        log.error("cleanup_pending_payments failed: %s", e)


async def remind_expiring_subscriptions() -> None:
    """کاربرانی که اشتراکشان تا REMIND_DAYS روز آینده تمام می‌شود؛ فقط یک بار."""
    now = now_utc()
    until = now + timedelta(days=REMIND_DAYS)
    try:
        async with get_session() as session:
            orders = (
                await session.execute(
                    select(Order).where(
                        Order.status == "delivered",
                        Order.reminded == False,  # noqa: E712
                        Order.expires_at != None,  # noqa: E711
                        Order.expires_at > now,
                        Order.expires_at <= until,
                    )
                )
            ).scalars().all()
            shop = await get_setting(session, "shop_name")
            for order in orders:
                days_left = max(1, (order.expires_at - now).days)
                sent = await send_to_user(
                    order.user_id,
                    f"⏳ اشتراک شما ({shop}) تا <b>{days_left} روز</b> دیگر منقضی می‌شود.\n"
                    "برای تمدید از بخش «اشتراک‌های من» اقدام کنید.",
                )
                if sent:
                    order.reminded = True
            await session.commit()
    except Exception as e:
        log.error("remind_expiring_subscriptions failed: %s", e)


def setup_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=str(TZ))
    scheduler.add_job(cleanup_pending_payments, "interval", minutes=10, id="cleanup")
    scheduler.add_job(
        remind_expiring_subscriptions,
        "interval",
        hours=6,
        id="remind",
        next_run_time=datetime.now(TZ) + timedelta(minutes=1),
    )
    return scheduler
