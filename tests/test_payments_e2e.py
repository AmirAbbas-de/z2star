"""تست انتها-به-انتها: تایید پرداخت زیبال -> فعال‌سازی اشتراک روی 3x-ui (هر دو شبیه‌سازی‌شده).

دیتابیس موقت و پاک‌سازی خودکار در tests/conftest.py انجام می‌شود.
"""
import json  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.database import get_session, init_db  # noqa: E402
from app.models import Order, Payment, Plan, Server, User  # noqa: E402
from app.services import payments as svc  # noqa: E402

from tests.conftest import Fake3XUI, FakeZibal  # noqa: E402,F401  (برای استفاده احتمالی)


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
    assert client["tgId"] == "111"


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
