"""تنظیمات مشترک تست‌ها: دیتابیس موقت + پاک‌سازی خودکار + شبیه‌سازهای زیبال و 3x-ui."""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="vpnshop-tests-")
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_TMP}/tests.db")
os.environ.setdefault("BASE_URL", "https://shop.example.com")
os.environ.setdefault("SESSION_SECRET", "test-secret")

import json  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import delete  # noqa: E402

from app.services import payments as svc  # noqa: E402


# ---------- شبیه‌ساز 3x-ui ----------

class Fake3XUI(httpx.AsyncBaseTransport):
    def __init__(self):
        self.inbound = {
            "id": 1,
            "port": 443,
            "protocol": "vless",
            "remark": "main",
            "settings": json.dumps({"clients": []}),
            "streamSettings": json.dumps(
                {
                    "network": "tcp",
                    "security": "reality",
                    "realitySettings": {
                        "serverNames": ["yahoo.com"],
                        "privateKey": "P",
                        "shortIds": ["ab"],
                        "settings": {"publicKey": "PUB", "fingerprint": "chrome"},
                    },
                }
            ),
        }
        self.added_clients = []
        self.updated_clients = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/login":
            body = request.content.decode()
            assert "username=admin" in body and "password=secret" in body
            return httpx.Response(200, json={"success": True}, headers={"set-cookie": "3x-ui=session1"})
        if path == "/panel/api/inbounds/list":
            inbound = dict(self.inbound)
            inbound["settings"] = json.dumps({"clients": self.added_clients})
            return httpx.Response(200, json={"success": True, "obj": [inbound]})
        if path == "/panel/inbound/addClient":
            body = json.loads(request.content)
            assert body["id"] == 1
            self.added_clients.extend(json.loads(body["settings"])["clients"])
            return httpx.Response(200, json={"success": True})
        if path.startswith("/panel/inbound/updateClient/"):
            body = json.loads(request.content)
            assert body["id"] == 1
            self.updated_clients.extend(json.loads(body["settings"])["clients"])
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200, json={"success": False, "msg": "unknown path " + path})


# ---------- شبیه‌ساز زیبال ----------

class FakeZibal(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content)
        if path == "/v1/request":
            assert body["amount"] % 10 == 0  # تومان -> ریال
            return httpx.Response(200, json={"trackId": 987654321, "result": 100})
        if path == "/v1/verify":
            return httpx.Response(200, json={"result": 100, "status": 1, "amount": body.get("amount", 0), "paidAt": "now"})
        return httpx.Response(200, json={"result": 500})


@pytest.fixture()
def mock_panel(monkeypatch):
    fake = Fake3XUI()
    orig_init = svc.XUIPanel.__init__

    def patched_init(self, base_url, username, password, verify_ssl=False, timeout=20.0, transport=None):
        orig_init(self, base_url, username, password, verify_ssl=verify_ssl, timeout=timeout, transport=fake)

    monkeypatch.setattr(svc.XUIPanel, "__init__", patched_init)
    return fake


@pytest.fixture()
def mock_zibal(monkeypatch):
    fake = FakeZibal()

    async def fake_gateway(session):
        return svc.ZibalGateway("zibal", transport=fake)

    monkeypatch.setattr(svc, "get_gateway", fake_gateway)
    return fake


@pytest.fixture(autouse=True)
async def _clean_db():
    """پاک‌سازی جدول‌ها بعد از هر تست تا تست‌ها مستقل بمانند."""
    from app.database import init_db

    await init_db()  # اگر تست قبلی DB نساخته باشد، اینجا ساخته می‌شود
    yield
    from app.database import engine
    from app.models import Coupon, Order, Payment, Plan, PlanTarget, Server, User

    async with engine.begin() as conn:
        for model in (Order, Payment, PlanTarget, Plan, Server, User, Coupon):
            await conn.execute(delete(model))
