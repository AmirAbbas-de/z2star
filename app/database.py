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


async def init_db() -> None:
    from app import models  # noqa: F401  (import برای ثبت مدل‌ها)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


@contextlib.asynccontextmanager
async def get_session() -> AsyncSession:
    async with SessionLocal() as session:
        yield session
