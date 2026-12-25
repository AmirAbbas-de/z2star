"""اتصال دیتابیس (SQLAlchemy async + SQLite)."""
from __future__ import annotations

import contextlib
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings


def _ensure_sqlite_dir(url: str) -> None:
    """اگر دیتابیس sqlite باشد، مسیر فایل را می‌سازد."""
    if not url.startswith("sqlite"):
        return
    rest = url.split(":///", 1)[-1].split("?", 1)[0]
    if not rest or rest == ":memory:":
        return
    parent = Path(rest).resolve().parent
    if str(parent).startswith(str(Path.cwd())):
        parent.mkdir(parents=True, exist_ok=True)


_ensure_sqlite_dir(settings.database_url)

engine = create_async_engine(settings.database_url, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


class Base(DeclarativeBase):
    pass


# ستون‌هایی که بعدا اضافه شده‌اند؛ برای دیتابیس‌های موجود به‌صورت خودکار ALTER می‌شوند
_MIGRATE_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "orders": [
        ("discount", "INTEGER DEFAULT 0"),
        ("coupon_code", "VARCHAR(32)"),
        ("is_trial", "BOOLEAN DEFAULT 0"),
        ("server_id", "INTEGER"),
        ("inbound_id", "INTEGER"),
    ],
    "plans": [
        ("duration_hours", "INTEGER"),
        ("is_trial", "BOOLEAN DEFAULT 0"),
        ("auto_pick", "BOOLEAN DEFAULT 0"),
    ],
}


async def _automigrate_sqlite(conn) -> None:
    """افزودن ستون‌های جدید به جداول موجود SQLite (create_all ستون جدید نمی‌سازد)."""
    if engine.dialect.name != "sqlite":
        return
    for table, columns in _MIGRATE_COLUMNS.items():
        result = await conn.exec_driver_sql(f"PRAGMA table_info({table})")
        existing = {row[1] for row in result.fetchall()}
        for name, ddl in columns:
            if name not in existing:
                await conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


async def init_db() -> None:
    from app import models  # noqa: F401  (import برای ثبت مدل‌ها)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _automigrate_sqlite(conn)


@contextlib.asynccontextmanager
async def get_session() -> AsyncSession:
    async with SessionLocal() as session:
        yield session
