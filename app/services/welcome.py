"""مدیریت امن تصویر و متن خوش‌آمدگویی ربات."""
from __future__ import annotations

import io
import os
import secrets
import warnings
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from app.models import get_setting, set_setting

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
UPLOAD_ROOT = Path(os.getenv("WELCOME_UPLOAD_DIR", "data/uploads/welcome")).resolve()
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}


def _ensure_root() -> None:
    UPLOAD_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        UPLOAD_ROOT.chmod(0o700)
    except OSError:
        pass


def resolve_image(relative_path: str) -> Path | None:
    """فقط فایل‌های داخل upload root قابل خواندن/حذف هستند."""
    if not relative_path:
        return None
    try:
        candidate = (UPLOAD_ROOT / relative_path).resolve()
        candidate.relative_to(UPLOAD_ROOT)
    except (OSError, ValueError):
        return None
    return candidate if candidate.is_file() else None


async def appearance_settings(session) -> dict:
    return {
        "enabled": (await get_setting(session, "welcome_image_enabled", "0")) == "1",
        "message": await get_setting(session, "welcome_message", ""),
        "image": await get_setting(session, "welcome_image_path", ""),
        "file_id": await get_setting(session, "welcome_image_file_id", ""),
    }


def _detect_format(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    return None


def convert_image(data: bytes) -> tuple[bytes, str, str]:
    """اعتبارسنجی magic/Pillow و تبدیل به فرمت مورد قبول Telegram."""
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("حجم تصویر باید بین ۱ بایت و ۵ مگابایت باشد")
    detected = _detect_format(data)
    if detected is None:
        raise ValueError("فقط تصاویر JPEG، PNG و WebP مجاز هستند")
    try:
        # ابعاد را قبل از load بررسی می‌کنیم تا یک PNG فشرده با ابعاد غول‌پیکر
        # منابع پردازش را مصرف نکند. warning نیز به خطا تبدیل می‌شود.
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.format not in ALLOWED_FORMATS or image.format != detected:
                    raise ValueError("نوع تصویر با محتوای فایل مطابقت ندارد")
                if image.width <= 0 or image.height <= 0 or image.width * image.height > MAX_IMAGE_PIXELS:
                    raise ValueError("ابعاد تصویر بیش از حد مجاز است")
                image.load()
                has_alpha = "A" in image.getbands() or "transparency" in image.info
                output = io.BytesIO()
                if image.format == "JPEG":
                    image.convert("RGB").save(output, format="JPEG", quality=90, optimize=True)
                    suffix = ".jpg"
                    media_type = "image/jpeg"
                else:
                    converted = image.convert("RGBA" if has_alpha else "RGB")
                    # WebP به PNG تبدیل می‌شود؛ PNG اصلی هم نگه داشته می‌شود.
                    converted.save(output, format="PNG", optimize=True)
                    suffix = ".png"
                    media_type = "image/png"
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("تصویر خوانا یا معتبر نیست") from exc
    result = output.getvalue()
    if not result or len(result) > MAX_IMAGE_BYTES:
        raise ValueError("تصویر پس از تبدیل از حد مجاز بزرگ‌تر است")
    return result, suffix, media_type


async def save_welcome_image(session, data: bytes) -> str:
    converted, suffix, _ = convert_image(data)
    previous = await get_setting(session, "welcome_image_path", "")
    _ensure_root()
    filename = f"{secrets.token_hex(16)}{suffix}"
    destination = UPLOAD_ROOT / filename
    temporary = UPLOAD_ROOT / f".{filename}.tmp"
    try:
        temporary.write_bytes(converted)
        temporary.chmod(0o600)
        temporary.replace(destination)
        await set_setting(session, "welcome_image_path", filename)
        await set_setting(session, "welcome_image_file_id", "")
        await set_setting(session, "welcome_image_enabled", "1")
        await session.commit()
    except Exception:
        await session.rollback()
        destination.unlink(missing_ok=True)
        temporary.unlink(missing_ok=True)
        raise
    # فقط پس از commit موفق، فایل نسخه قبلی را پاک می‌کنیم؛ rollback تصویر قبلی
    # را حفظ می‌کند. مسیر تصادفی جدید با مسیر قبلی یکسان نیست.
    if previous and previous != filename:
        old_path = resolve_image(previous)
        if old_path is not None:
            try:
                old_path.unlink()
            except OSError:
                pass
    return filename


async def remove_welcome_image(session) -> None:
    current = await get_setting(session, "welcome_image_path", "")
    await set_setting(session, "welcome_image_path", "")
    await set_setting(session, "welcome_image_file_id", "")
    await set_setting(session, "welcome_image_enabled", "0")
    await session.commit()
    path = resolve_image(current)
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass


async def restore_defaults(session) -> None:
    await remove_welcome_image(session)
    await set_setting(session, "welcome_message", "")
    await session.commit()


async def remember_file_id(session, file_id: str) -> None:
    if file_id:
        await set_setting(session, "welcome_image_file_id", file_id)
        await session.commit()


def read_welcome_image(relative_path: str) -> tuple[bytes, str] | None:
    path = resolve_image(relative_path)
    if path is None:
        return None
    suffix = path.suffix.lower()
    media_type = "image/jpeg" if suffix in (".jpg", ".jpeg") else "image/png" if suffix == ".png" else None
    if media_type is None:
        return None
    try:
        if path.stat().st_size > MAX_IMAGE_BYTES:
            return None
        return path.read_bytes(), media_type
    except OSError:
        return None
