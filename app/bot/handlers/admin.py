"""دستورات ادمین داخل بات: آمار سریع."""
from __future__ import annotations

import logging
from datetime import timedelta

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app import texts
from app.config import local_day_start_utc, now_utc, settings
from app.database import get_session
from app.models import Order, Payment, User

log = logging.getLogger(__name__)
router = Router(name="admin")


def _is_admin(db_user: User | None, tg_id: int) -> bool:
    return (db_user is not None and db_user.is_admin) or tg_id in settings.admin_ids


async def _stats_text() -> str:
    async with get_session() as session:
        users_count = (await session.execute(select(func.count(User.id)))).scalar_one()
        today = local_day_start_utc()
        month_ago = now_utc() - timedelta(days=30)

        sold_today = (
            await session.execute(
                select(func.coalesce(func.sum(Order.amount), 0), func.count(Order.id)).where(
                    Order.status.in_(("paid", "delivered", "failed")), Order.paid_at >= today
                )
            )
        ).first()
        sold_month = (
            await session.execute(
                select(func.coalesce(func.sum(Order.amount), 0), func.count(Order.id)).where(
                    Order.status.in_(("paid", "delivered", "failed")), Order.paid_at >= month_ago
                )
            )
        ).first()
        pending = (
            await session.execute(select(func.count(Order.id)).where(Order.status == "pending"))
        ).scalar_one()
        active_subs = (
            await session.execute(
                select(func.count(Order.id)).where(Order.status == "delivered", Order.expires_at > now_utc())
            )
        ).scalar_one()

    return (
        "📊 <b>آمار فروشگاه</b>\n\n"
        f"👥 کاربران: <b>{users_count:,}</b>\n\n"
        f"💰 فروش امروز: <b>{sold_today[0]:,} تومان</b> ({sold_today[1]} سفارش)\n"
        f"💰 فروش ۳۰ روز: <b>{sold_month[0]:,} تومان</b> ({sold_month[1]} سفارش)\n\n"
        f"⏳ سفارش در انتظار پرداخت: <b>{pending}</b>\n"
        f"🟢 اشتراک‌های فعال: <b>{active_subs}</b>\n\n"
        f"🖥 <a href=\"{settings.base_url}\">ورود به پنل مدیریت کامل</a>"
    )


@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if not _is_admin(None, message.from_user.id):
        await message.answer("این دستور فقط برای مدیران در دسترس است.")
        return
    await message.answer(await _stats_text())


@router.callback_query(F.data == "adm:refresh")
async def cb_admin_refresh(cb: CallbackQuery):
    if not _is_admin(None, cb.from_user.id):
        if cb.message is not None:
            await cb.message.answer("این بخش فقط برای مدیران در دسترس است.")
        return
    try:
        if cb.message is None:
            return
        await cb.message.edit_text(await _stats_text())
    except Exception as exc:
        log.warning("admin refresh failed: %s", exc.__class__.__name__)
        if cb.message is not None:
            await cb.message.answer("به‌روزرسانی آمار ناموفق بود؛ لطفا دوباره تلاش کنید.")
