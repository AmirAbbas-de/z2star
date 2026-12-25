"""میدل‌ور: ساخت/به‌روزرسانی کاربر و مسدودسازی کاربران بن‌شده."""
from __future__ import annotations

import logging
import secrets

from aiogram import BaseMiddleware
from sqlalchemy import select

from app.config import settings
from app.database import get_session
from app.models import User

log = logging.getLogger(__name__)


class UserContextMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        tg_user = getattr(event, "from_user", None)
        if tg_user is None or tg_user.is_bot:
            return await handler(event, data)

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
                    return  # کاربر بن‌شده: نادیده گرفتن

                data["db_user"] = user
        except Exception as e:
            log.exception("user middleware error: %s", e)
            return

        return await handler(event, data)
