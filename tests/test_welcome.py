"""Welcome image validation, persistence and Telegram fallback tests."""
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from app import texts
from app.bot.handlers import user as user_handlers
from app.database import get_session
from app.models import get_setting, set_setting
from app.services import welcome


def _image_bytes(format_name="PNG", size=(32, 32)):
    output = io.BytesIO()
    Image.new("RGBA" if format_name == "WEBP" else "RGB", size, (37, 99, 235, 255) if format_name == "WEBP" else (37, 99, 235)).save(output, format=format_name)
    return output.getvalue()


def test_image_conversion_and_validation(tmp_path):
    converted, suffix, media_type = welcome.convert_image(_image_bytes("WEBP"))
    assert suffix == ".png"
    assert media_type == "image/png"
    assert converted.startswith(b"\x89PNG")
    with pytest.raises(ValueError):
        welcome.convert_image(b"not an image")
    with pytest.raises(ValueError):
        welcome.convert_image(b"x" * (welcome.MAX_IMAGE_BYTES + 1))


@pytest.mark.asyncio
async def test_welcome_photo_and_file_id_reuse(tmp_path, monkeypatch):
    monkeypatch.setattr(welcome, "UPLOAD_ROOT", tmp_path)
    async with get_session() as session:
        await set_setting(session, "shop_name", "فروشگاه تست")
        await session.commit()
        await welcome.save_welcome_image(session, _image_bytes())
    message = SimpleNamespace(chat=SimpleNamespace(id=42), answer=AsyncMock())
    bot = SimpleNamespace(send_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="telegram-file-id")])) )

    await user_handlers._send_welcome(message, bot)

    bot.send_photo.assert_awaited_once()
    message.answer.assert_not_awaited()
    async with get_session() as session:
        assert await get_setting(session, "welcome_image_file_id") == "telegram-file-id"


def test_welcome_custom_message_is_escaped_for_telegram_html():
    rendered = texts.welcome("فروشگاه", "<b>خطرناک</b>&")
    assert "<b>خطرناک</b>" not in rendered
    assert "&lt;b&gt;خطرناک&lt;/b&gt;&amp;" in rendered
    assert texts.welcome_plain("فروشگاه", "سلام").endswith("از منوی زیر انتخاب کنید 👇")


@pytest.mark.asyncio
async def test_stale_file_id_uses_local_image_and_refreshes_id(tmp_path, monkeypatch):
    monkeypatch.setattr(welcome, "UPLOAD_ROOT", tmp_path)
    async with get_session() as session:
        await set_setting(session, "shop_name", "فروشگاه تست")
        await session.commit()
        await welcome.save_welcome_image(session, _image_bytes())
        await set_setting(session, "welcome_image_file_id", "expired-file-id")
        await session.commit()
    message = SimpleNamespace(chat=SimpleNamespace(id=42), answer=AsyncMock())
    sent = SimpleNamespace(photo=[SimpleNamespace(file_id="fresh-file-id")])
    bot = SimpleNamespace(send_photo=AsyncMock(side_effect=[RuntimeError("expired"), sent]))

    await user_handlers._send_welcome(message, bot)

    assert bot.send_photo.await_count == 2
    message.answer.assert_not_awaited()
    async with get_session() as session:
        assert await get_setting(session, "welcome_image_file_id") == "fresh-file-id"


@pytest.mark.asyncio
async def test_welcome_photo_failure_falls_back_to_text(tmp_path, monkeypatch):
    monkeypatch.setattr(welcome, "UPLOAD_ROOT", tmp_path)
    async with get_session() as session:
        await set_setting(session, "shop_name", "فروشگاه تست")
        await session.commit()
        await welcome.save_welcome_image(session, _image_bytes())
    message = SimpleNamespace(chat=SimpleNamespace(id=42), answer=AsyncMock())
    bot = SimpleNamespace(send_photo=AsyncMock(side_effect=RuntimeError("simulated Telegram outage")))

    await user_handlers._send_welcome(message, bot)

    message.answer.assert_awaited_once()
    assert "خوش آمدید" in message.answer.await_args.args[0]
