"""اجرای بات تلگرام (long polling) + مدیریت instance سراسری."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from app.config import settings
from app.database import get_session
from app.models import set_setting

log = logging.getLogger(__name__)

_bot: Bot | None = None


def get_bot() -> Bot | None:
    return _bot


def set_bot(bot: Bot | None) -> None:
    global _bot
    _bot = bot


async def run_bot() -> None:
    global _bot
    bot = Bot(token=settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    set_bot(bot)

    dp = Dispatcher(storage=MemoryStorage())

    from app.bot.middlewares import CallbackProcessingMiddleware, UserContextMiddleware

    dp.message.outer_middleware(UserContextMiddleware())
    dp.callback_query.outer_middleware(UserContextMiddleware())
    dp.callback_query.outer_middleware(CallbackProcessingMiddleware())

    from app.bot.handlers.admin import router as admin_router
    from app.bot.handlers.user import router as user_router

    # روتر کاربر اول؛ روتر ادمین فقط برای command/filterهای صریح خود مطابقت می‌دهد.
    dp.include_router(user_router)
    dp.include_router(admin_router)

    # ثبت نام کاربری بات و کامیندها
    try:
        me = await bot.get_me()
        async with get_session() as session:
            await set_setting(session, "bot_username", me.username or "")
            await session.commit()
        await bot.set_my_commands(
            [
                types_bot_command(name="start", description="شروع / منوی اصلی"),
                types_bot_command(name="admin", description="پنل ادمین (فقط مدیران)"),
            ]
        )
        log.info("bot started as @%s", me.username)
    except Exception as e:
        log.warning("could not register bot info/commands: %s", e)

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    except asyncio.CancelledError:
        pass
    finally:
        try:
            await bot.session.close()
        except Exception:
            pass
        set_bot(None)


# برای جلوگیری از import در بالای فایل
from aiogram.types import BotCommand as types_bot_command  # noqa: E402
