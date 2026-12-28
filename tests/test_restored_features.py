"""Regression coverage for the recovered trial/coupon features and admin actions."""
import json
import re
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select

from app import texts
from app.bot.handlers import user as user_handlers
from app.config import now_utc
from app.database import get_session
from app.models import Coupon, Order, Payment, Plan, PlanTarget, Server, User, get_setting, set_setting
from app.services import payments as svc
from app.services.zibal import ZibalError
from app.web import create_app


def _client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="https://shop.example.com",
        follow_redirects=False,
    )


async def _login(client):
    response = await client.get("/login")
    token = re.search(r'name="_csrf" value="([^"]+)"', response.text).group(1)
    response = await client.post(
        "/login", data={"username": "admin", "password": "admin1234", "_csrf": token}
    )
    assert response.status_code == 303


def _csrf(html):
    return re.search(r'name="_csrf" value="([^"]+)"', html).group(1)


async def _seed_plan(*, price=100000, balance=500000, user_id=333):
    async with get_session() as session:
        server = Server(
            name="panel", base_url="https://panel.example", username="u", password="p", is_active=True
        )
        session.add(server)
        await session.flush()
        plan = Plan(
            name="plan", price=price, duration_days=30, traffic_gb=5,
            server_id=server.id, inbound_id=1, is_active=True,
        )
        user = User(id=user_id, username=f"u{user_id}", referral_code=f"r{user_id}", balance=balance)
        session.add_all([plan, user])
        await session.commit()
        return server.id, plan.id, user.id


class _Gateway:
    def __init__(self):
        self.requests = []
        self.tracks = {}

    async def request(self, amount_toman, callback_url, order_id=None, description=None, mobile=None):
        track_id = 1000 + len(self.requests)
        self.requests.append({"amount_toman": amount_toman, "order_id": order_id})
        self.tracks[track_id] = {
            "amount": amount_toman * 10,
            "orderId": str(order_id) if order_id is not None else None,
            "trackId": track_id,
        }
        return track_id

    async def verify(self, track_id):
        return {"result": 100, "status": 1, **self.tracks[track_id]}

    async def inquiry(self, track_id):
        return await self.verify(track_id)


@pytest.fixture()
def fake_gateway(monkeypatch):
    gateway = _Gateway()

    async def get_gateway(session):
        return gateway

    monkeypatch.setattr(svc, "get_gateway", get_gateway)
    return gateway


@pytest.mark.asyncio
async def test_header_actions_are_links_and_create_forms_submit():
    server_id, _, _ = await _seed_plan()
    async with _client() as client:
        await _login(client)
        for path, href in (
            ("/plans", "/plans/new"),
            ("/servers", "/servers/new"),
            ("/settings", "/settings/bot-appearance"),
            ("/gateways", "/settings"),
            ("/payments", "/wallet"),
            ("/wallet", "/users"),
            ("/inbounds", "/servers"),
        ):
            response = await client.get(path)
            assert response.status_code == 200, path
            action = re.search(r'<div class="page-action">(.*?)</div>', response.text, re.S)
            assert action is not None, path
            assert f'href="{href}"' in action.group(1), path
            assert "&lt;a" not in action.group(1), path
            assert (await client.get(href)).status_code == 200, href

        response = await client.get("/servers/new")
        response = await client.post(
            "/servers/new",
            data={
                "_csrf": _csrf(response.text), "name": "new-server",
                "base_url": "https://new-panel.example", "username": "admin", "password": "secret",
                "verify_ssl": "on", "is_active": "on",
            },
        )
        assert response.status_code == 303 and response.headers["location"] == "/servers"

        response = await client.get("/plans/new")
        response = await client.post(
            "/plans/new",
            data={
                "_csrf": _csrf(response.text), "name": "new-plan", "price": "25000",
                "duration_days": "30", "traffic_gb": "2", "server_id": str(server_id),
                "inbound_id": "1", "limit_ip": "2", "is_active": "on", "sort_order": "0",
            },
        )
        assert response.status_code == 303 and response.headers["location"] == "/plans"
    async with get_session() as session:
        assert (await session.execute(select(func.count(Server.id)))).scalar_one() == 2
        assert (await session.execute(select(func.count(Plan.id)))).scalar_one() == 2


@pytest.mark.asyncio
async def test_coupon_rules_wallet_and_online_verification(fake_gateway):
    _, plan_id, user_id = await _seed_plan()
    async with get_session() as session:
        session.add_all([
            Coupon(code="P20", percent=20, is_active=True),
            Coupon(code="FIXED", fixed_amount=15000, is_active=True),
            Coupon(code="BOTH", percent=20, fixed_amount=30000, is_active=True),
            Coupon(code="OFF", percent=50, is_active=False),
            Coupon(code="LIMIT", percent=10, max_uses=1, used_count=1, is_active=True),
            Coupon(code="OLD", percent=10, expires_at=datetime(2000, 1, 1), is_active=True),
        ])
        await session.commit()
        plan = await session.get(Plan, plan_id)
        user = await session.get(User, user_id)
        ok, discount, _ = await svc.validate_coupon(session, "p20", plan.price)
        assert ok and discount == 20000
        ok, discount, _ = await svc.validate_coupon(session, "FIXED", 5000)
        assert ok and discount == 5000
        ok, discount, _ = await svc.validate_coupon(session, "BOTH", plan.price)
        assert ok and discount == 20000  # percent takes precedence over fixed_amount
        for code in ("OFF", "LIMIT", "OLD", "MISSING"):
            assert not (await svc.validate_coupon(session, code, plan.price))[0], code

        order = await svc.buy_with_wallet(session, user, plan, coupon_code="p20")
        assert order.amount == 80000 and order.discount == 20000 and order.coupon_code == "P20"
        assert user.balance == 420000
        coupon = (await session.execute(select(Coupon).where(Coupon.code == "P20"))).scalar_one()
        assert coupon.used_count == 1

    # آنلاین با کد دیگر؛ مصرف فقط پس از verify و فقط یک بار.
    async with get_session() as session:
        session.add(User(id=444, username="u444", referral_code="r444"))
        await session.commit()
        plan = await session.get(Plan, plan_id)
        user = await session.get(User, 444)
        payment = await svc.create_online_order_payment(
            session, user, plan, coupon_code="FIXED", checkout_key="coupon-online"
        )
        assert payment.amount == 85000
        result = await svc.verify_payment(session, payment.track_id)
        assert result["ok"] is True
        repeated = await svc.verify_payment(session, payment.track_id)
        assert repeated["already"] is True
        coupon = (await session.execute(select(Coupon).where(Coupon.code == "FIXED"))).scalar_one()
        assert coupon.used_count == 1
        assert len(fake_gateway.requests) == 1


@pytest.mark.asyncio
async def test_invalid_coupon_never_falls_back_to_full_price(fake_gateway):
    _, plan_id, user_id = await _seed_plan()
    async with get_session() as session:
        session.add_all([
            Coupon(code="OFF", percent=20, is_active=False),
            Coupon(code="LIMIT", percent=20, max_uses=1, used_count=1, is_active=True),
            Coupon(code="OLD", percent=20, expires_at=datetime(2000, 1, 1), is_active=True),
        ])
        await session.commit()
        user = await session.get(User, user_id)
        plan = await session.get(Plan, plan_id)
        for index, code in enumerate(("MISSING", "OFF", "LIMIT", "OLD")):
            with pytest.raises(ZibalError):
                await svc.buy_with_wallet(
                    session, user, plan, checkout_key=f"invalid-wallet-{index}", coupon_code=code
                )
            with pytest.raises(ZibalError):
                await svc.create_online_order_payment(
                    session, user, plan, checkout_key=f"invalid-online-{index}", coupon_code=code
                )
        assert user.balance == 500000
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 0
        assert (await session.execute(select(func.count(Payment.id)))).scalar_one() == 0
    assert fake_gateway.requests == []


@pytest.mark.asyncio
async def test_full_discount_creates_free_order_without_gateway(fake_gateway):
    _, plan_id, user_id = await _seed_plan(price=100000, balance=0)
    async with get_session() as session:
        session.add(Coupon(code="FREE", percent=100, is_active=True))
        await session.commit()
        payment = await svc.create_online_order_payment(
            session,
            await session.get(User, user_id),
            await session.get(Plan, plan_id),
            coupon_code="FREE",
            checkout_key="free-checkout",
        )
        assert payment.status == "paid" and payment.amount == 0 and payment.track_id is None
        order = await session.get(Order, payment.order_id)
        assert order.discount == 100000 and order.coupon_code == "FREE"
        coupon = (await session.execute(select(Coupon).where(Coupon.code == "FREE"))).scalar_one()
        assert coupon.used_count == 1
        assert fake_gateway.requests == []


class _TrialPanel:
    def __init__(self):
        self.clients = []
        self.inbound = {
            "id": 1, "remark": "trial", "protocol": "vless", "port": 443,
            "settings": json.dumps({"clients": self.clients}),
            "streamSettings": json.dumps({"network": "tcp", "security": "none"}),
        }

    async def get_inbounds(self):
        self.inbound["settings"] = json.dumps({"clients": self.clients})
        return [self.inbound]

    async def add_client(self, inbound_id, client):
        assert inbound_id == 1
        self.clients.append(client)

    async def close(self):
        return None


@pytest.mark.asyncio
async def test_trial_is_hour_based_and_only_once(monkeypatch):
    async with get_session() as session:
        server = Server(
            name="trial-panel", base_url="https://panel.example", username="u", password="p",
            public_address="vpn.example", is_active=True,
        )
        session.add(server)
        await session.flush()
        trial = Plan(
            name="trial", price=0, duration_hours=2, traffic_gb=1, server_id=server.id,
            inbound_id=1, limit_ip=1, is_trial=True, is_active=True,
        )
        session.add_all([trial, User(id=555, username="u555", referral_code="r555")])
        await set_setting(session, "trial_enabled", "1")
        await session.commit()
        trial_id = trial.id
    panel = _TrialPanel()
    monkeypatch.setattr(svc, "open_panel", lambda server: panel)
    message = SimpleNamespace(from_user=SimpleNamespace(id=555), answer=AsyncMock())
    state = SimpleNamespace(clear=AsyncMock())
    await user_handlers.trial_handler(message, state)

    async with get_session() as session:
        order = (await session.execute(select(Order).where(Order.user_id == 555))).scalar_one()
        assert order.status == "delivered" and order.is_trial is True and order.amount == 0
        delta = (order.expires_at - datetime.utcnow()).total_seconds()
        assert 1.5 * 3600 < delta <= 2.1 * 3600
        assert panel.clients[0]["totalGB"] == 1024**3
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 1

    second_message = SimpleNamespace(from_user=SimpleNamespace(id=555), answer=AsyncMock())
    await user_handlers.trial_handler(second_message, SimpleNamespace(clear=AsyncMock()))
    assert texts.TRIAL_USED in second_message.answer.await_args.args[0]
    async with get_session() as session:
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 1
    assert len(panel.clients) == 1


@pytest.mark.asyncio
async def test_coupon_admin_and_trial_settings_routes():
    server_id, _, _ = await _seed_plan()
    async with _client() as client:
        response = await client.get("/coupons")
        assert response.status_code == 303 and response.headers["location"] == "/login"
        await _login(client)
        response = await client.get("/coupons")
        token = _csrf(response.text)
        response = await client.post(
            "/coupons/new",
            data={
                "_csrf": token, "code": "welcome10", "percent": "10", "fixed_amount": "0",
                "max_uses": "2", "is_active": "on",
            },
        )
        assert response.status_code == 303
        response = await client.get("/coupons")
        assert "WELCOME10" in response.text and "10٪" in response.text
        async with get_session() as session:
            coupon = (await session.execute(select(Coupon).where(Coupon.code == "WELCOME10"))).scalar_one()
            coupon_id = coupon.id
        response = await client.post(f"/coupons/{coupon_id}/toggle", data={"_csrf": token})
        assert response.status_code == 303
        async with get_session() as session:
            assert (await session.get(Coupon, coupon_id)).is_active is False
        response = await client.post(f"/coupons/{coupon_id}/delete", data={"_csrf": token})
        assert response.status_code == 303

        response = await client.get("/settings")
        token = _csrf(response.text)
        response = await client.post(
            "/settings/trial",
            data={
                "_csrf": token, "enabled": "on", "traffic_gb": "1", "duration_hours": "2",
                "server_id": str(server_id), "inbound_id": "1",
            },
        )
        assert response.status_code == 303
        async with get_session() as session:
            trial = (await session.execute(select(Plan).where(Plan.is_trial == True))).scalar_one()  # noqa: E712
            assert trial.duration_hours == 2 and trial.price == 0
            assert await get_setting(session, "trial_enabled") == "1"
        response = await client.get("/settings")
        assert 'action="/settings/trial"' in response.text


@pytest.mark.asyncio
async def test_multi_server_targets_are_manageable_in_admin():
    server_id, plan_id, _ = await _seed_plan()
    async with get_session() as session:
        second = Server(
            name="second", base_url="https://second.example", username="u", password="p", is_active=True
        )
        session.add(second)
        session.add(PlanTarget(plan_id=plan_id, server_id=server_id, inbound_id=1, sort_order=0))
        await session.commit()
        second_id = second.id
    async with _client() as client:
        await _login(client)
        response = await client.get(f"/plans/{plan_id}")
        assert response.status_code == 200
        token = _csrf(response.text)
        response = await client.post(
            f"/plans/{plan_id}/targets",
            data={"_csrf": token, "server_id": str(second_id), "inbound_id": "1"},
        )
        assert response.status_code == 303
        async with get_session() as session:
            targets = (await session.execute(select(PlanTarget).where(PlanTarget.plan_id == plan_id))).scalars().all()
            assert len(targets) == 2
            target_id = next(target.id for target in targets if target.server_id == second_id)
        response = await client.post(
            f"/plans/{plan_id}",
            data={
                "_csrf": token, "name": "plan", "price": "100000", "duration_days": "30",
                "traffic_gb": "5", "server_id": str(server_id), "inbound_id": "1", "limit_ip": "2",
                "auto_pick": "on", "is_active": "on", "sort_order": "0",
            },
        )
        assert response.status_code == 303
        async with get_session() as session:
            assert (await session.get(Plan, plan_id)).auto_pick is True
        response = await client.post(
            f"/plans/{plan_id}/targets/{target_id}/delete", data={"_csrf": token}
        )
        assert response.status_code == 303
        async with get_session() as session:
            assert (await session.execute(select(func.count(PlanTarget.id)).where(PlanTarget.plan_id == plan_id))).scalar_one() == 1
        response = await client.post(f"/plans/{plan_id}/delete", data={"_csrf": token})
        assert response.status_code == 303
        async with get_session() as session:
            assert await session.get(Plan, plan_id) is None
            assert (await session.execute(select(func.count(PlanTarget.id)).where(PlanTarget.plan_id == plan_id))).scalar_one() == 0
