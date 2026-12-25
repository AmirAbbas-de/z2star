"""تست انتها-به-انتها: تایید پرداخت زیبال -> فعال‌سازی اشتراک روی 3x-ui (هر دو شبیه‌سازی‌شده)."""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="vpnshop-e2e-")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TMP}/test.db"
os.environ["BASE_URL"] = "https://shop.example.com"
os.environ["SESSION_SECRET"] = "test-secret"

import json  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.database import get_session, init_db  # noqa: E402
from app.models import Order, Payment, Plan, Server, User  # noqa: E402
from app.services import payments as svc  # noqa: E402
from app.services.zibal import payment_page_url  # noqa: E402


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
        if path == "/csrf-token":
            # پنل legacy: این مسیر وجود ندارد
            return httpx.Response(404, content=b"<html>not found</html>")
        if path == "/":
            return httpx.Response(200, content=b"<html>login page</html>", headers={"set-cookie": "3x-ui=session1"})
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
    def __init__(self):
        self.tracks = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content)
        if path == "/v1/request":
            assert body["amount"] % 10 == 0  # تومان -> ریال
            track_id = 987654321
            self.tracks[track_id] = {"amount": body["amount"], "orderId": body.get("orderId")}
            return httpx.Response(200, json={"trackId": track_id, "result": 100})
        if path in ("/v1/verify", "/v1/inquiry"):
            track_id = body["trackId"]
            saved = self.tracks.get(track_id, {"amount": 990000, "orderId": "1"})
            return httpx.Response(
                200,
                json={
                    "result": 100,
                    "status": 1,
                    "amount": saved["amount"],
                    "orderId": saved.get("orderId"),
                    "trackId": track_id,
                    "paidAt": "now",
                },
            )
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


async def _seed(user_id: int, balance: int = 0) -> None:
    await init_db()
    async with get_session() as session:
        server = Server(name="s1", base_url="http://panel", username="admin", password="secret")
        session.add(server)
        await session.flush()
        plan = Plan(
            name="plan-a", price=99000, duration_days=30, traffic_gb=20,
            server_id=server.id, inbound_id=1, limit_ip=2,
        )
        session.add(plan)
        session.add(User(id=user_id, username=f"u{user_id}", referral_code=f"ref{user_id}", balance=balance))
        await session.flush()
        order = Order(user_id=user_id, plan_id=plan.id, amount=99000, status="pending")
        session.add(order)
        await session.flush()
        session.add(
            Payment(user_id=user_id, type="online", order_id=order.id, amount=99000, status="pending", track_id=987654321)
        )
        await session.commit()


@pytest.mark.asyncio
async def test_verify_and_provision_full_flow(mock_panel, mock_zibal):
    await _seed(user_id=111)

    async with get_session() as session:
        result = await svc.verify_payment(session, 987654321)
        assert result["ok"] is True
        assert result["payment"].status == "paid"

        err = await svc.fulfill_paid_payment(session, result["payment"])
        assert err is None
        # تکرار callback/verify نباید client یا credit دوم بسازد.
        repeated = await svc.verify_payment(session, 987654321)
        assert repeated["already"] is True
        assert await svc.fulfill_paid_payment(session, repeated["payment"]) is None
        assert payment_page_url(987654321) == "https://gateway.zibal.ir/start/987654321"

        order = await session.get(Order, result["payment"].order_id)
        assert order.status == "delivered"
        assert order.remark == "tg111o1"
        assert order.client_uuid is not None
        assert order.sub_id is not None
        assert order.expires_at is not None

    # کلاینت واقعا روی پنل شبیه‌سازی‌شده ساخته شده است
    assert len(mock_panel.added_clients) == 1
    client = mock_panel.added_clients[0]
    assert client["email"] == "tg111o1"
    assert client["totalGB"] == 20 * 1024**3
    assert client["flow"] == "xtls-rprx-vision"  # vless + reality
    assert client["tgId"] == 111  # tgId عددی (مطابق model.Client در 3x-ui v3.x)


@pytest.mark.asyncio
async def test_wallet_purchase_and_renew(mock_panel, mock_zibal):
    await _seed(user_id=222, balance=250000)

    async with get_session() as session:
        user = await session.get(User, 222)
        plan = (await session.execute(select(Plan))).scalars().first()

        # موجودی کافی است
        order = await svc.buy_with_wallet(session, user, plan)
        assert user.balance == 250000 - 99000
        err = await svc.fulfill_new_order(session, order)
        assert err is None
        assert order.status == "delivered"

        # تمدید همان اشتراک
        result = await svc.extend_subscription(session, order)
        assert result.get("renewed") is True
        assert len(mock_panel.updated_clients) == 1
        updated = mock_panel.updated_clients[0]
        # اعتبار ۳۰ روز به کلاینت اضافه شده (حداقل ~۲۹ روز از حالا)
        assert updated["expiryTime"] > __import__("time").time() * 1000 + 29 * 86400000
        # حجم ۲۰ گیگ اضافه شده
        assert updated["totalGB"] == 40 * 1024**3

        # کیف پول ناکافی
        user.balance = 100
        with pytest.raises(svc.NotEnoughBalance):
            await svc.buy_with_wallet(session, user, plan)
