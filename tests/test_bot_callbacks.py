"""Regression tests for Telegram callback delivery, FSM and duplicate clicks."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery, Message, User as TgUser

from app import texts
from app.bot.handlers import user as user_handlers
from app.bot.middlewares import CallbackProcessingMiddleware, UserContextMiddleware


def _callback(data: str = "buy:1"):
    message = MagicMock(spec=Message)
    message.edit_text = AsyncMock()
    message.answer = AsyncMock()
    cb = SimpleNamespace(
        data=data,
        message=message,
        from_user=SimpleNamespace(id=42),
        answer=AsyncMock(),
    )
    return cb, message


@pytest.mark.asyncio
async def test_safe_edit_awaits_telegram_edit():
    cb, message = _callback()

    await user_handlers._safe_edit(cb, "purchase confirmation")

    message.edit_text.assert_awaited_once_with("purchase confirmation")
    cb.answer.assert_awaited()


@pytest.mark.asyncio
async def test_safe_edit_falls_back_to_new_message():
    from aiogram.exceptions import TelegramBadRequest

    cb, message = _callback()
    message.edit_text.side_effect = TelegramBadRequest(method=MagicMock(), message="message cannot be edited")

    await user_handlers._safe_edit(cb, "visible fallback", kb="keyboard")

    message.answer.assert_awaited_once_with("visible fallback", reply_markup="keyboard")


@pytest.mark.asyncio
async def test_safe_edit_uses_bot_when_callback_has_no_message(monkeypatch):
    cb, _ = _callback()
    cb.message = None
    bot = SimpleNamespace(send_message=AsyncMock())
    monkeypatch.setattr("app.bot.runner.get_bot", lambda: bot)

    await user_handlers._safe_edit(cb, "still visible")

    bot.send_message.assert_awaited_once_with(42, "still visible", reply_markup=None)


@pytest.mark.asyncio
async def test_malformed_plan_callback_has_visible_error(monkeypatch):
    cb, _ = _callback("buy:not-a-number")
    state = SimpleNamespace(clear=AsyncMock())
    edit = AsyncMock()
    monkeypatch.setattr(user_handlers, "_safe_edit", edit)

    await user_handlers.cb_plan_detail(cb, state)

    edit.assert_awaited_once()
    assert "نامعتبر" in edit.await_args.args[1]


@pytest.mark.asyncio
async def test_duplicate_callback_is_answered_and_handler_runs_once():
    middleware = CallbackProcessingMiddleware(duplicate_window=30)
    handler = AsyncMock()
    first, _ = _callback("pay:1:online")
    second, _ = _callback("pay:1:online")
    first = MagicMock(spec=CallbackQuery)
    second = MagicMock(spec=CallbackQuery)
    for cb in (first, second):
        cb.data = "pay:1:online"
        cb.from_user = SimpleNamespace(id=42)
        cb.message = None
        cb.answer = AsyncMock()

    await middleware(handler, first, {})
    await middleware(handler, second, {})

    handler.assert_awaited_once()
    assert second.answer.await_count == 1
    assert second.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
async def test_main_menu_message_clears_pending_fsm(monkeypatch):
    tg_user = TgUser(id=42, is_bot=False, first_name="Test")
    db_user = SimpleNamespace(
        id=42,
        username=tg_user.username,
        first_name=tg_user.first_name,
        last_name=tg_user.last_name,
        is_admin=False,
        is_banned=False,
    )

    class FakeSession:
        async def get(self, model, user_id):
            return db_user

    @asynccontextmanager
    async def fake_session():
        yield FakeSession()

    monkeypatch.setattr("app.bot.middlewares.get_session", fake_session)
    message = MagicMock(spec=Message)
    message.from_user = tg_user
    message.text = texts.BTN_CANCEL
    message.answer = AsyncMock()
    state = SimpleNamespace(clear=AsyncMock())
    handler = AsyncMock()

    await UserContextMiddleware()(handler, message, {"state": state})

    state.clear.assert_awaited_once()
    handler.assert_awaited_once()


def test_callback_data_generation_stays_within_telegram_limit():
    from app import keyboards
    from app.models import Plan

    plan = Plan(id=123456, name="plan", price=1000, duration_days=30, traffic_gb=10)
    markup = keyboards.plans_kb([plan])
    data = markup.inline_keyboard[0][0].callback_data
    assert data == "buy:123456"
    assert len(data.encode()) <= 64
