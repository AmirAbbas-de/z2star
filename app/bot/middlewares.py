"""میدل‌ور: ساخت/به‌روزرسانی کاربر و مسدودسازی کاربران بن‌شده."""
from __future__ import annotations

import logging
import secrets
import time

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from app import texts
from app.config import settings
from app.database import get_session
from app.models import User

log = logging.getLogger(__name__)


async def _visible_notice(event, text: str) -> None:
    """حتی هنگام خطای دیتابیس هم کاربر بی‌پاسخ نمی‌ماند."""
    try:
        if isinstance(event, CallbackQuery):
            await event.answer(text, show_alert=True)
        elif isinstance(event, Message):
            await event.answer(text)
    except Exception:
        log.debug("could not send fallback notice", exc_info=True)


class CallbackProcessingMiddleware(BaseMiddleware):
    """پاسخ فوری به callback و جلوگیری از اجرای هم‌زمان کلیک تکراری."""

    def __init__(self, duplicate_window: float = 3.0):
        self.duplicate_window = duplicate_window
        self._active: set[tuple[int, str]] = set()
        self._recent: dict[tuple[int, str], float] = {}

    async def __call__(self, handler, event, data):
        if not isinstance(event, CallbackQuery) or event.from_user is None:
            return await handler(event, data)
        key = (event.from_user.id, event.data or "")
        now = time.monotonic()
        if key in self._active or now - self._recent.get(key, 0) < self.duplicate_window:
            await _visible_notice(event, "این درخواست قبلا در حال پردازش است؛ لطفا صبر کنید.")
            return None

        self._active.add(key)
        self._recent[key] = now
        if len(self._recent) > 1000:
            self._recent = {k: v for k, v in self._recent.items() if now - v < 60}
        try:
            await event.answer("در حال پردازش…")
        except TelegramBadRequest:
            pass
        try:
            return await handler(event, data)
        except Exception:
            log.exception("callback handler failed for %s", key[1])
            if event.message is not None:
                try:
                    await event.message.answer("خطای غیرمنتظره در پردازش درخواست؛ لطفا دوباره تلاش کنید.")
                except Exception:
                    log.debug("could not send callback error fallback")
            raise
        finally:
            self._active.discard(key)


class UserContextMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        tg_user = getattr(event, "from_user", None)
        if tg_user is None or tg_user.is_bot:
            return await handler(event, data)

        # دستورات منوی اصلی باید همیشه FSM قبلی را پاک کنند؛ otherwise دکمه انصراف
        # یا «خرید» در حالت مبلغ/پشتیبانی به‌عنوان ورودی state بلعیده می‌شود.
        if isinstance(event, Message) and event.text:
            menu_texts = {button for row in texts.MAIN_MENU for button in row} | {texts.BTN_CANCEL}
            if event.text.startswith("/") or event.text in menu_texts:
                state = data.get("state")
                if state is not None:
                    await state.clear()

        try:
            async with get_session() as session:
                user = await session.get(User, tg_user.id)
                if user is None:
                    # ساخت کد رفرال یکتا
                    code = secrets.token_hex(4)
                    while (
                        await session.execute(select(User.id).where(User.referral_code == code))
                    ).scalar_one_or_none() is not None:
                        code = secrets.token_hex(4)
                    user = User(
                        id=tg_user.id,
                        username=tg_user.username,
                        first_name=tg_user.first_name,
                        last_name=tg_user.last_name,
                        referral_code=code,
                        is_admin=tg_user.id in settings.admin_ids,
                    )
                    session.add(user)
                    await session.commit()
                else:
                    changed = False
                    if user.username != tg_user.username:
                        user.username = tg_user.username
                        changed = True
                    if user.first_name != tg_user.first_name:
                        user.first_name = tg_user.first_name
                        changed = True
                    if user.last_name != tg_user.last_name:
                        user.last_name = tg_user.last_name
                        changed = True
                    if tg_user.id in settings.admin_ids and not user.is_admin:
                        user.is_admin = True
                        changed = True
                    if changed:
                        await session.commit()

                if user.is_banned:
                    await _visible_notice(event, "دسترسی بات برای حساب شما مسدود شده است.")
                    return

                data["db_user"] = user
        except Exception:
            log.exception("user middleware error")
            await _visible_notice(event, "خطا در دسترسی به پایگاه داده؛ لطفا چند لحظه بعد دوباره تلاش کنید.")
            return

        return await handler(event, data)
