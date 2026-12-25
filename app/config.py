"""تنظیمات پروژه - از متغیرهای محیطی یا فایل .env خوانده می‌شود."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _get_list(name: str) -> list[int]:
    raw = os.getenv(name, "") or ""
    ids = []
    for part in raw.replace(" ", "").split(","):
        if part.strip().isdigit():
            ids.append(int(part))
    return ids


class Settings:
    def __init__(self) -> None:
        # تلگرام
        self.bot_token: str = (os.getenv("BOT_TOKEN") or "").strip()
        self.admin_ids: list[int] = _get_list("ADMIN_IDS")

        # پنل وب
        self.admin_username: str = os.getenv("ADMIN_USERNAME", "admin")
        self.admin_password: str = os.getenv("ADMIN_PASSWORD", "admin1234")
        self.base_url: str = (os.getenv("BASE_URL") or "http://localhost:8000").rstrip("/")
        self.port: int = int(os.getenv("PORT", "8000"))
        self.session_secret: str = os.getenv("SESSION_SECRET", "insecure-dev-secret-change-me")

        # دیتابیس و عمومی
        self.database_url: str = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///data/shop.db")
        self.timezone: str = os.getenv("TIMEZONE", "Asia/Tehran")
        self.web_only: bool = (os.getenv("WEB_ONLY", "0") or "0") == "1"


settings = Settings()
TZ = ZoneInfo(settings.timezone)


def now_utc() -> datetime:
    """زمان فعلی به UTC (بدون timezone - برای ذخیره در دیتابیس)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_local(dt: datetime | None) -> datetime | None:
    """تبدیل UTC ذخیره‌شده در دیتابیس به منطقه زمانی محلی (پیش‌فرض تهران)."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(TZ)


def local_day_start_utc() -> datetime:
    """ابتدای روز امروز به وقت محلی، به‌صورت UTC naive برای کوئری‌ها."""
    now_local = datetime.now(TZ)
    start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_local.astimezone(timezone.utc).replace(tzinfo=None)


def fmt_money(n: int | float | None) -> str:
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        n = 0
    return f"{n:,} تومان"


def fmt_date(dt: datetime | None) -> str:
    local = to_local(dt)
    if local is None:
        return "—"
    return local.strftime("%Y-%m-%d %H:%M")
