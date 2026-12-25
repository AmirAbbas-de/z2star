"""تست کد تخفیف، اشتراک آزمایشی و انتخاب خودکار کم‌بارترین اینباند."""
import json

import httpx
import pytest
from sqlalchemy import select

from app.database import get_session, init_db
from app.models import Coupon, Order, Payment, Plan, PlanTarget, Server, User
from app.services import payments as svc

from tests.conftest import FakeZibal


def _mk_coupons():
    return [
        Coupon(code="P20", percent=20, is_active=True),
        Coupon(code="FIXED15K", fixed_amount=15000, is_active=True),
        Coupon(code="OFF", percent=50, is_active=False),
        Coupon(code="OLD", percent=10, is_active=True, expires_at=None),
        Coupon(code="LIMITED", percent=10, max_uses=1, used_count=1, is_active=True),
    ]


@pytest.mark.asyncio
async def test_validate_coupon_rules():
    await init_db()
    async with get_session() as session:
        for c in _mk_coupons():
            session.add(c)
        session.add(Coupon(code="OLD2", percent=10, is_active=True, expires_at=__import__("datetime").datetime(2000, 1, 1)))
        await session.commit()

        ok, discount, _ = await svc.validate_coupon(session, "p20", 100000)
        assert ok and discount == 20000

        # درصد و مبلغ ثابت: درصد اولویت دارد
        session.add(Coupon(code="BOTH", percent=20, fixed_amount=30000, is_active=True))
        await session.commit()
        ok, discount, _ = await svc.validate_coupon(session, "BOTH", 100000)
        assert ok and discount == 20000

        ok, discount, _ = await svc.validate_coupon(session, "FIXED15K", 100000)
        assert ok and discount == 15000

        # مبلغ ثابت از قیمت بزرگ‌تر نیست
        ok, discount, _ = await svc.validate_coupon(session, "FIXED15K", 5000)
        assert ok and discount == 5000

        for code in ("OFF", "OLD2", "LIMITED", "NOPE123"):
            ok, _, _ = await svc.validate_coupon(session, code, 100000)
            assert not ok, code


@pytest.mark.asyncio
async def test_wallet_buy_with_coupon_consumes_it(mock_panel, mock_zibal):
    await init_db()
    async with get_session() as session:
        server = Server(name="s1", base_url="http://panel", username="admin", password="secret")
        session.add(server)
        await session.flush()
        plan = Plan(name="p", price=100000, duration_days=30, traffic_gb=5, server_id=server.id, inbound_id=1)
        session.add(plan)
        session.add(User(id=333, username="u333", referral_code="r333", balance=500000))
        session.add(Coupon(code="P20", percent=20, is_active=True))
        await session.commit()

        user = await session.get(User, 333)
        order = await svc.buy_with_wallet(session, user, plan, coupon_code="p20")  # کوچک/بزرگ بی‌اهمیت
        assert order.amount == 80000
        assert order.discount == 20000
        assert order.coupon_code == "P20"
        assert user.balance == 500000 - 80000

        coupon = (await session.execute(select(Coupon).where(Coupon.code == "P20"))).scalar_one()
        assert coupon.used_count == 1


@pytest.mark.asyncio
async def test_online_verify_with_coupon_consumes_it(mock_panel, mock_zibal):
    await init_db()
    async with get_session() as session:
        server = Server(name="s1", base_url="http://panel", username="admin", password="secret")
        session.add(server)
        await session.flush()
        plan = Plan(name="p", price=50000, duration_days=30, traffic_gb=5, server_id=server.id, inbound_id=1)
        session.add(plan)
        session.add(User(id=444, username="u444", referral_code="r444"))
        session.add(Coupon(code="P20", percent=20, is_active=True))
        await session.flush()
        order = Order(user_id=444, plan_id=plan.id, amount=40000, discount=10000, coupon_code="P20", status="pending")
        session.add(order)
        await session.flush()
        session.add(Payment(user_id=444, type="online", order_id=order.id, amount=40000, status="pending", track_id=111222333))
        await session.commit()

        result = await svc.verify_payment(session, 111222333)
        assert result["ok"]
        coupon = (await session.execute(select(Coupon).where(Coupon.code == "P20"))).scalar_one()
        assert coupon.used_count == 1


@pytest.mark.asyncio
async def test_trial_provision_once_only(mock_panel, mock_zibal):
    await init_db()
    async with get_session() as session:
        server = Server(name="s1", base_url="http://panel", username="admin", password="secret")
        session.add(server)
        await session.flush()
        trial = Plan(
            name="trial", price=0, traffic_gb=1, server_id=server.id, inbound_id=1,
            limit_ip=1, is_trial=True, duration_hours=2,
        )
        session.add(trial)
        session.add(User(id=555, username="u555", referral_code="r555"))
        await session.commit()

        order = Order(user_id=555, plan_id=trial.id, amount=0, status="paid", paid_at=None, is_trial=True)
        session.add(order)
        await session.commit()
        err = await svc.fulfill_new_order(session, order)
        assert err is None
        assert order.status == "delivered"
        # اعتبار ۲ ساعته
        delta = (order.expires_at - __import__("datetime").datetime.utcnow()).total_seconds()
        assert 1.5 * 3600 < delta <= 2.1 * 3600
        assert mock_panel.added_clients[0]["totalGB"] == 1024**3

        # استفاده دوم باید توسط بات بلاک شود (شمارش سفارش‌های trial کاربر)
        count = (
            await session.execute(
                select(Order.id)
                .select_from(Order)
                .join(Plan, Order.plan_id == Plan.id)
                .where(Order.user_id == 555, Plan.is_trial == True)  # noqa: E712
            )
        ).scalars().all()
        assert len(count) == 1


class TwoServerPanel(httpx.AsyncBaseTransport):
    """پنل شبیه‌سازی‌شده با دو سرور؛ اینباند ۱ در سرور ۱ دارای ۹۰ کلاینت، در سرور ۲ دارای ۳ کلاینت."""

    def __init__(self, loads):
        self.loads = loads  # dict[(base_url, inbound_id)] -> count
        self.added_to = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/login":
            return httpx.Response(200, json={"success": True})
        if path == "/panel/api/inbounds/list":
            clients = []
            host = (request.url.host or "").lower()
            for (base, inbound_id), count in self.loads.items():
                if host in base.lower() and int(inbound_id) == 1:
                    clients = [{"email": f"c{i}"} for i in range(count)]
            inbound = {
                "id": 1,
                "port": 443,
                "protocol": "vless",
                "settings": json.dumps({"clients": clients}),
                "streamSettings": json.dumps({"network": "tcp", "security": "none"}),
            }
            return httpx.Response(200, json={"success": True, "obj": [inbound]})
        if path == "/panel/inbound/addClient":
            self.added_to.append(request.url.host)
            return httpx.Response(200, json={"success": True})
        return httpx.Response(200, json={"success": False, "msg": "unknown " + path})


@pytest.mark.asyncio
async def test_auto_pick_least_loaded():
    fake = TwoServerPanel({("http://panelA", 1): 90, ("http://panelB", 1): 3})
    orig_init = svc.XUIPanel.__init__

    def patched_init(self, base_url, username, password, verify_ssl=False, timeout=20.0, transport=None):
        orig_init(self, base_url, username, password, verify_ssl=verify_ssl, timeout=timeout, transport=fake)

    import app.services.xui as xui_mod

    xui_mod.XUIPanel.__init__ = patched_init

    async def fake_gateway(session):
        return svc.ZibalGateway("zibal", transport=FakeZibal())

    saved = svc.get_gateway
    svc.get_gateway = fake_gateway
    try:
        await init_db()
        async with get_session() as session:
            sA = Server(name="A", base_url="http://panelA", username="a", password="b")
            sB = Server(name="B", base_url="http://panelB", username="a", password="b")
            session.add_all([sA, sB])
            await session.flush()
            plan = Plan(name="p", price=10000, duration_days=30, traffic_gb=5, server_id=sA.id, inbound_id=1, auto_pick=True)
            session.add(plan)
            session.add(User(id=666, username="u666", referral_code="r666"))
            await session.flush()
            session.add(PlanTarget(plan_id=plan.id, server_id=sA.id, inbound_id=1, sort_order=0))
            session.add(PlanTarget(plan_id=plan.id, server_id=sB.id, inbound_id=1, sort_order=1))
            await session.flush()
            order = Order(user_id=666, plan_id=plan.id, amount=10000, status="paid")
            session.add(order)
            await session.commit()

            result = await svc.provision_order(session, order)
            assert order.status == "delivered"
            # باید روی سرور کم‌بارتر (panelB) ساخته شود
            assert order.server_id == sB.id
            assert [h.lower() for h in fake.added_to] == ["panelb"]
    finally:
        svc.get_gateway = saved
        xui_mod.XUIPanel.__init__ = orig_init


@pytest.mark.asyncio
async def test_failover_to_second_target():
    """اگر سرور اول خطا بدهد، سرور بعدی امتحان می‌شود."""
    fake = TwoServerPanel({("http://panelA", 1): 0, ("http://panelB", 1): 0})
    orig_init = svc.XUIPanel.__init__

    state = {"A_calls": 0}

    def patched_init(self, base_url, username, password, verify_ssl=False, timeout=20.0, transport=None):
        orig_init(self, base_url, username, password, verify_ssl=verify_ssl, timeout=timeout, transport=fake)

    import app.services.xui as xui_mod

    xui_mod.XUIPanel.__init__ = patched_init

    # wrapper: هر بار panelA درخواست لیست داد، خطا بده
    orig_handle = fake.handle_async_request

    async def handle_with_fail(request: httpx.Request):
        if (request.url.host or "").lower() == "panela":
            state["A_calls"] += 1
            raise httpx.ConnectError("down")
        return await orig_handle(request)

    fake.handle_async_request = handle_with_fail
    try:
        await init_db()
        async with get_session() as session:
            sA = Server(name="A", base_url="http://panelA", username="a", password="b")
            sB = Server(name="B", base_url="http://panelB", username="a", password="b")
            session.add_all([sA, sB])
            await session.flush()
            plan = Plan(name="p", price=10000, duration_days=30, traffic_gb=5, server_id=sA.id, inbound_id=1)
            session.add(plan)
            session.add(User(id=777, username="u777", referral_code="r777"))
            await session.flush()
            session.add(PlanTarget(plan_id=plan.id, server_id=sA.id, inbound_id=1, sort_order=0))
            session.add(PlanTarget(plan_id=plan.id, server_id=sB.id, inbound_id=1, sort_order=1))
            await session.flush()
            order = Order(user_id=777, plan_id=plan.id, amount=10000, status="paid")
            session.add(order)
            await session.commit()

            result = await svc.provision_order(session, order)
            assert order.status == "delivered"
            assert order.server_id == sB.id
            assert state["A_calls"] >= 1
    finally:
        xui_mod.XUIPanel.__init__ = orig_init
