"""تست انتها-به-انتها: تایید پرداخت زیبال -> فعال‌سازی اشتراک روی 3x-ui (هر دو شبیه‌سازی‌شده)."""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="vpnshop-e2e-")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TMP}/test.db"
os.environ["BASE_URL"] = "https://shop.example.com"
os.environ["SESSION_SECRET"] = "test-secret"

import json  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest.mock import AsyncMock  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.bot.handlers import user as user_handlers  # noqa: E402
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
        self.request_count = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content)
        if path == "/v1/request":
            assert body["amount"] % 10 == 0  # تومان -> ریال
            self.request_count += 1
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

        # A fresh checkout key represents a new purchase, not a replay of the
        # delivered order above; it must still enforce the balance check.
        user.balance = 100
        with pytest.raises(svc.NotEnoughBalance):
            await svc.buy_with_wallet(session, user, plan, checkout_key="new-insufficient-purchase")


async def _seed_checkout(user_id: int, balance: int = 0):
    await init_db()
    async with get_session() as session:
        user = User(id=user_id, username=f"u{user_id}", referral_code=f"ref{user_id}", balance=balance)
        server = Server(name="checkout-panel", base_url="http://panel", username="admin", password="secret")
        session.add_all([user, server])
        await session.flush()
        plan = Plan(
            name="checkout-plan", price=99000, duration_days=30, traffic_gb=20,
            server_id=server.id, inbound_id=1, limit_ip=2, is_active=True,
        )
        session.add(plan)
        await session.commit()
        return user_id, plan.id


@pytest.mark.asyncio
async def test_bot_online_purchase_journey_with_simulated_gateway_and_panel(
    mock_panel, mock_zibal, monkeypatch
):
    user_id, plan_id = await _seed_checkout(333)
    safe_edit = AsyncMock()
    respond = AsyncMock()
    monkeypatch.setattr(user_handlers, "_safe_edit", safe_edit)
    monkeypatch.setattr(user_handlers, "_respond", respond)
    state = SimpleNamespace(clear=AsyncMock())

    # انتخاب پلن -> جزئیات -> ایجاد پرداخت آنلاین.
    message = SimpleNamespace(answer=AsyncMock())
    await user_handlers.show_plans(message, state)
    plans_markup = message.answer.await_args.kwargs["reply_markup"]
    assert plans_markup.inline_keyboard[0][0].callback_data == f"buy:{plan_id}"
    cb = SimpleNamespace(data=f"buy:{plan_id}", from_user=SimpleNamespace(id=user_id))
    await user_handlers.cb_plan_detail(cb, state)
    method_markup = safe_edit.await_args.args[2]
    payment_callback = method_markup.inline_keyboard[0][0].callback_data
    assert payment_callback.startswith(f"pay:{plan_id}:online:")

    cb = SimpleNamespace(data=payment_callback, from_user=SimpleNamespace(id=user_id))
    await user_handlers.cb_start_payment(cb, state)
    payment_markup = safe_edit.await_args.args[2]
    payment_url = payment_markup.inline_keyboard[0][0].url
    assert payment_url.startswith("https://gateway.zibal.ir/start/")

    async with get_session() as session:
        payment = (await session.execute(select(Payment))).scalars().one()
        payment_id = payment.id
        track_id = payment.track_id
    cb = SimpleNamespace(data=f"chk:{payment_id}", from_user=SimpleNamespace(id=user_id))
    await user_handlers.cb_check_payment(cb)

    async with get_session() as session:
        order = (await session.execute(select(Order))).scalars().one()
        assert order.status == "delivered"
        assert (await session.get(Payment, payment_id)).status == "paid"
    assert len(mock_panel.added_clients) == 1
    assert track_id == 987654321
    assert respond.await_count >= 1

    # همان callback بعد از delivered نیز نباید سفارش یا پرداخت دوم بسازد.
    replay = SimpleNamespace(data=payment_callback, from_user=SimpleNamespace(id=user_id))
    await user_handlers.cb_start_payment(replay, state)
    async with get_session() as session:
        assert len((await session.execute(select(Order))).scalars().all()) == 1
        assert len((await session.execute(select(Payment))).scalars().all()) == 1
    assert len(mock_zibal.tracks) == 1


@pytest.mark.asyncio
async def test_bot_topup_journey_and_duplicate_check(mock_zibal, monkeypatch):
    user_id, _ = await _seed_checkout(444)
    safe_edit = AsyncMock()
    respond = AsyncMock()
    monkeypatch.setattr(user_handlers, "_safe_edit", safe_edit)
    monkeypatch.setattr(user_handlers, "_respond", respond)
    state = SimpleNamespace(clear=AsyncMock())
    cb = SimpleNamespace(data="topup:100000", from_user=SimpleNamespace(id=user_id))

    await user_handlers.cb_topup(cb, state)
    payment_markup = respond.await_args.kwargs["reply_markup"]
    assert payment_markup.inline_keyboard[0][0].url.startswith("https://gateway.zibal.ir/start/")
    async with get_session() as session:
        payment = (await session.execute(select(Payment))).scalars().one()
        payment_id = payment.id
    cb = SimpleNamespace(data=f"chk:{payment_id}", from_user=SimpleNamespace(id=user_id))
    await user_handlers.cb_check_payment(cb)
    await user_handlers.cb_check_payment(cb)

    async with get_session() as session:
        assert (await session.get(User, user_id)).balance == 100000
        assert (await session.get(Payment, payment_id)).status == "paid"


@pytest.mark.asyncio
async def test_bot_wallet_purchase_replay_after_delivery_does_not_debit_or_provision_twice(
    mock_panel, mock_zibal, monkeypatch
):
    user_id, plan_id = await _seed_checkout(555, balance=250000)
    monkeypatch.setattr(user_handlers, "_safe_edit", AsyncMock())
    monkeypatch.setattr(user_handlers, "_respond", AsyncMock())
    state = SimpleNamespace(clear=AsyncMock())
    cb = SimpleNamespace(
        data=f"pay:{plan_id}:wallet",
        from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(message_id=801),
    )

    await user_handlers.cb_start_payment(cb, state)
    async with get_session() as session:
        order = (await session.execute(select(Order))).scalars().one()
        assert order.status == "delivered"
        assert (await session.get(User, user_id)).balance == 250000 - 99000

    await user_handlers.cb_start_payment(cb, state)
    async with get_session() as session:
        assert len((await session.execute(select(Order))).scalars().all()) == 1
        assert len((await session.execute(select(Payment))).scalars().all()) == 1
        assert (await session.get(User, user_id)).balance == 250000 - 99000
    assert len(mock_panel.added_clients) == 1


@pytest.mark.asyncio
async def test_bot_legacy_custom_topup_replay_does_not_create_or_credit_twice(
    mock_zibal, monkeypatch
):
    user_id, _ = await _seed_checkout(666)
    monkeypatch.setattr(user_handlers, "_respond", AsyncMock())
    monkeypatch.setattr(user_handlers, "_safe_edit", AsyncMock())

    class State:
        def __init__(self):
            self.data = {}

        async def set_state(self, state):
            self.state = state

        async def update_data(self, **values):
            self.data.update(values)

        async def get_data(self):
            return dict(self.data)

        async def clear(self):
            self.data = {}
            self.state = None

    state = State()
    callback = SimpleNamespace(
        data="topup:custom",
        from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(message_id=901),
    )
    await user_handlers.cb_topup(callback, state)
    amount_message = SimpleNamespace(
        text="100000", from_user=SimpleNamespace(id=user_id), message_id=902, answer=AsyncMock()
    )
    await user_handlers.fsm_topup_amount(amount_message, state)
    async with get_session() as session:
        payment = (await session.execute(select(Payment))).scalars().one()
        payment_id = payment.id

    check = SimpleNamespace(
        data=f"chk:{payment_id}",
        from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(message_id=903),
    )
    await user_handlers.cb_check_payment(check)
    # Start the same legacy custom flow again and submit the same amount.
    await user_handlers.cb_topup(callback, state)
    repeated_message = SimpleNamespace(
        text="100000", from_user=SimpleNamespace(id=user_id), message_id=904, answer=AsyncMock()
    )
    await user_handlers.fsm_topup_amount(repeated_message, state)

    async with get_session() as session:
        assert len((await session.execute(select(Payment))).scalars().all()) == 1
        assert (await session.get(User, user_id)).balance == 100000
    assert mock_zibal.request_count == 1


@pytest.mark.asyncio
async def test_bot_online_renewal_replay_does_not_extend_or_create_payment_twice(
    mock_panel, mock_zibal, monkeypatch
):
    user_id, plan_id = await _seed_checkout(777, balance=250000)
    monkeypatch.setattr(user_handlers, "_safe_edit", AsyncMock())
    monkeypatch.setattr(user_handlers, "_respond", AsyncMock())
    state = SimpleNamespace(clear=AsyncMock())

    # Create a delivered original subscription through the wallet flow.
    purchase = SimpleNamespace(
        data=f"pay:{plan_id}:wallet",
        from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(message_id=1001),
    )
    await user_handlers.cb_start_payment(purchase, state)
    async with get_session() as session:
        original = (await session.execute(select(Order))).scalars().one()
        original_id = original.id

    await user_handlers.cb_renew(
        SimpleNamespace(
            data=f"renew:{original_id}",
            from_user=SimpleNamespace(id=user_id),
            message=SimpleNamespace(message_id=1002),
        ),
        state,
    )
    renewal_markup = user_handlers._safe_edit.await_args.args[2]
    renewal_callback = renewal_markup.inline_keyboard[0][0].callback_data
    await user_handlers.cb_renew_pay(
        SimpleNamespace(
            data=renewal_callback,
            from_user=SimpleNamespace(id=user_id),
            message=SimpleNamespace(message_id=1003),
        ),
        state,
    )
    async with get_session() as session:
        renewal_payment = (
            await session.execute(select(Payment).where(Payment.type == "online"))
        ).scalars().one()
        renewal_payment_id = renewal_payment.id

    await user_handlers.cb_check_payment(
        SimpleNamespace(
            data=f"chk:{renewal_payment_id}",
            from_user=SimpleNamespace(id=user_id),
            message=SimpleNamespace(message_id=1004),
        )
    )
    async with get_session() as session:
        renewal = await session.get(Order, renewal_payment.order_id)
        assert renewal.status == "delivered"
        balance_after_renewal = (await session.get(User, user_id)).balance

    # Replay the exact tokenized renewal callback after delivery.
    await user_handlers.cb_renew_pay(
        SimpleNamespace(
            data=renewal_callback,
            from_user=SimpleNamespace(id=user_id),
            message=SimpleNamespace(message_id=1003),
        ),
        state,
    )
    async with get_session() as session:
        assert len((await session.execute(select(Order))).scalars().all()) == 2
        assert len((await session.execute(select(Payment))).scalars().all()) == 2
        assert (await session.get(User, user_id)).balance == balance_after_renewal
    assert len(mock_panel.added_clients) == 1
    assert len(mock_panel.updated_clients) == 1
    assert mock_zibal.request_count == 1
