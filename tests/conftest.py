"""Test isolation: never use the developer/production SQLite database."""
import os
import tempfile
from pathlib import Path

import pytest

_TEST_DIR = Path(tempfile.mkdtemp(prefix="z2star-tests-"))
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TEST_DIR / 'shop.db'}"
os.environ["BASE_URL"] = "https://shop.example.com"
os.environ["SESSION_SECRET"] = "test-only-secret"
os.environ["BOT_TOKEN"] = ""
os.environ["WEB_ONLY"] = "1"

from app.database import Base, engine  # noqa: E402
from app import models  # noqa: F401,E402


@pytest.fixture(autouse=True)
async def fresh_database():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield
