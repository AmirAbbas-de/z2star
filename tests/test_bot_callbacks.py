"""Regression tests for Telegram callback delivery, FSM and duplicate clicks."""
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery, Chat, Message, User as TgUser

from app import texts
from app.bot.handlers import user as user_handlers
from app.bot.middlewares import CallbackProcessingMiddleware, UserContextMiddleware
from app.config import now_utc
from app.database import get_session
from app.models import Order, Payment, Plan, Server, User as DbUser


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


def test_wallet_keyboard_assigns_a_distinct_key_to_each_purchase_button():
    from app import keyboards

    keys = {amount: f"key-{index}" for index, amount in enumerate(keyboards.WALLET_AMOUNTS)}
    keys["custom"] = "key-custom"
    markup = keyboards.wallet_kb(checkout_keys=keys)
    callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert len(callbacks) == len(keys)
    assert len(set(callbacks)) == len(keys)
    assert all(len(data.encode()) <= 64 for data in callbacks)


@pytest.mark.asyncio
async def test_paid_order_check_resumes_unfinished_fulfillment(monkeypatch):
    async with get_session() as session:
        user = DbUser(id=42, username="buyer", referral_code="ref42")
        server = Server(name="panel", base_url="https://panel.example", username="u", password="p")
        session.add_all([user, server])
        await session.flush()
        plan = Plan(name="plan", price=1000, duration_days=30, traffic_gb=10, server_id=server.id, inbound_id=1)
        session.add(plan)
        await session.flush()
        order = Order(user_id=user.id, plan_id=plan.id, amount=1000, status="paid", paid_at=now_utc())
        session.add(order)
        await session.flush()
        payment = Payment(
            user_id=user.id, type="online", order_id=order.id, amount=1000,
            status="paid", track_id=123456, paid_at=now_utc(),
        )
        session.add(payment)
        await session.commit()
        payment_id = payment.id

    fulfill = AsyncMock(return_value=None)
    respond = AsyncMock()
    monkeypatch.setattr(user_handlers.svc, "fulfill_paid_payment", fulfill)
    monkeypatch.setattr(user_handlers, "_respond", respond)
    monkeypatch.setattr(user_handlers, "_safe_edit", AsyncMock())
    cb = SimpleNamespace(data=f"chk:{payment_id}", from_user=SimpleNamespace(id=42))

    await user_handlers.cb_check_payment(cb)

    fulfill.assert_awaited_once()
    respond.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "expected_handler"),
    [
        ("buy:1", "cb_plan_detail"),
        ("pay:1:online", "cb_start_payment"),
        ("pay:1:online:abcdef12", "cb_start_payment"),
        ("pay:1:wallet:abcdef12", "cb_start_payment"),
        ("renew:1", "cb_renew"),
        ("renewpay:1:online", "cb_renew_pay"),
        ("renewpay:1:wallet:abcdef12", "cb_renew_pay"),
        ("topup:100000", "cb_topup"),
        ("topup:100000:abcdef12", "cb_topup"),
        ("topup:custom", "cb_topup"),
        ("topup:custom:abcdef12", "cb_topup"),
        ("chk:1", "cb_check_payment"),
    ],
)
async def test_legacy_and_tokenized_callbacks_reach_their_handlers(data, expected_handler):
    """Filter registration must not silently leave a payment button dead."""
    tg_user = TgUser(id=42, is_bot=False, first_name="Test")
    message = Message(
        message_id=10,
        date=datetime.now(),
        chat=Chat(id=42, type="private"),
        from_user=tg_user,
        text="checkout",
    )
    callback = CallbackQuery(
        id="callback-1",
        from_user=tg_user,
        chat_instance="chat-instance",
        message=message,
        data=data,
    )
    matched = []
    for handler in user_handlers.router.callback_query.handlers:
        ok, _ = await handler.check(callback, cb=callback)
        if ok:
            matched.append(handler.callback.__name__)
    assert matched == [expected_handler]
