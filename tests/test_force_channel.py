"""Mandatory channel membership gate tests."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import texts
from app.bot.handlers import user as user_handlers
from app.database import get_session
from app.models import get_setting, set_setting


class _ChannelBot:
    def __init__(self, status="left", *, is_member=False, error=None):
        self.status = status
        self.is_member = is_member
        self.error = error
        self.calls = []

    async def get_chat_member(self, chat_id, user_id):
        self.calls.append((chat_id, user_id))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(status=self.status, is_member=self.is_member)


async def _set_channel(value="news"):
    async with get_session() as session:
        await set_setting(session, "force_channel", value)
        await session.commit()


def _message(text=texts.BTN_BUY):
    return SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        text=text,
        answer=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_gate_blocks_non_member_and_allows_member():
    await _set_channel()
    message = _message()
    bot = _ChannelBot("left")
    assert not await user_handlers._gate(bot, message, "buy")
    assert bot.calls == [("@news", 123)]
    assert "عضویت" in message.answer.await_args.args[0]
    keyboard = message.answer.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[1][0].callback_data == "chkjoin:buy"

    message = _message()
    bot = _ChannelBot("member")
    assert await user_handlers._gate(bot, message, "buy")
    message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_fails_closed_when_membership_cannot_be_verified():
    await _set_channel()
    message = _message()
    bot = _ChannelBot(error=RuntimeError("Telegram unavailable"))
    assert not await user_handlers._gate(bot, message, "buy")
    message.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_router_middleware_protects_other_user_handlers():
    await _set_channel()
    message = _message()
    bot = _ChannelBot("left")
    handler = AsyncMock()
    result = await user_handlers._force_channel_middleware(handler, message, {"bot": bot})
    assert result is None
    handler.assert_not_awaited()

    message = _message()
    bot = _ChannelBot("administrator")
    handler = AsyncMock(return_value="handled")
    result = await user_handlers._force_channel_middleware(handler, message, {"bot": bot})
    assert result == "handled"
    handler.assert_awaited_once()


@pytest.mark.asyncio
async def test_force_channel_setting_is_normalized():
    from tests.test_restored_features import _client, _csrf, _login

    async with _client() as client:
        await _login(client)
        response = await client.get("/settings")
        response = await client.post(
            "/settings",
            data={"_csrf": _csrf(response.text), "force_channel": "@mychannel"},
        )
        assert response.status_code == 303
    async with get_session() as session:
        assert await get_setting(session, "force_channel") == "mychannel"
