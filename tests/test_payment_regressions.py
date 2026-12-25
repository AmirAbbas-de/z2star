"""Payment regression tests; all gateway and panel side effects are simulated."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select

from app.bot.handlers import user as user_handlers
from app.config import now_utc
from app.database import get_session
from app.models import Order, Payment, Plan, Server, User, set_setting
from app.services import payments as svc
from app.services.zibal import ZibalError


class FakeGateway:
    def __init__(self):
        self.requests = []
        self.tracks = {}
        self.verify_override = None
        self.verify_calls = 0
        self.barrier = None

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
        self.verify_calls += 1
        if self.barrier is not None:
            if self.verify_calls == 2:
                self.barrier.set()
            await self.barrier.wait()
        if self.verify_override is not None:
            return self.verify_override(track_id) if callable(self.verify_override) else self.verify_override
        saved = self.tracks.get(track_id, {"amount": 0, "orderId": None, "trackId": track_id})
        return {"result": 100, "status": 1, **saved}

    async def inquiry(self, track_id):
        return await self.verify(track_id)


@pytest.fixture()
def fake_gateway(monkeypatch):
    gateway = FakeGateway()

    async def get_gateway(session):
        return gateway

    monkeypatch.setattr(svc, "get_gateway", get_gateway)
    return gateway


async def seed(balance=0, user_id=42):
    async with get_session() as session:
        user = User(id=user_id, username=f"u{user_id}", referral_code=f"ref{user_id}", balance=balance)
        server = Server(name="server", base_url="https://panel.example", username="admin", password="secret")
        session.add_all([user, server])
        await session.flush()
        plan = Plan(
            name="plan",
            price=1000,
            duration_days=30,
            traffic_gb=10,
            server_id=server.id,
            inbound_id=1,
        )
        session.add(plan)
        await session.commit()
        return user_id, plan.id


@pytest.mark.asyncio
async def test_duplicate_online_click_reuses_pending_payment(fake_gateway):
    user_id, plan_id = await seed()
    async with get_session() as session:
        user = await session.get(User, user_id)
        plan = await session.get(Plan, plan_id)
        first = await svc.create_online_order_payment(session, user, plan)
        second = await svc.create_online_order_payment(session, user, plan)
        assert first.id == second.id
        assert len(fake_gateway.requests) == 1
        orders = (await session.execute(select(func.count(Order.id)))).scalar_one()
        assert orders == 1


@pytest.mark.asyncio
async def test_legacy_online_callback_replay_after_delivery_does_not_create_an_order(
    fake_gateway, monkeypatch
):
    user_id, plan_id = await seed()
    monkeypatch.setattr(user_handlers, "_safe_edit", AsyncMock())
    monkeypatch.setattr(user_handlers, "_respond", AsyncMock())
    state = SimpleNamespace(clear=AsyncMock())
    cb = SimpleNamespace(
        data=f"pay:{plan_id}:online",
        from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(message_id=701),
    )
    await user_handlers.cb_start_payment(cb, state)
    async with get_session() as session:
        payment = (await session.execute(select(Payment))).scalars().one()
        order = await session.get(Order, payment.order_id)
        payment.status = "paid"
        order.status = "delivered"
        await session.commit()

    # This is the old callback format, without a token in callback_data.
    await user_handlers.cb_start_payment(cb, state)
    async with get_session() as session:
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 1
        assert (await session.execute(select(func.count(Payment.id)))).scalar_one() == 1
    assert len(fake_gateway.requests) == 1


@pytest.mark.asyncio
async def test_paid_online_retry_reuses_order_instead_of_charging_twice(fake_gateway):
    user_id, plan_id = await seed()
    async with get_session() as session:
        user = await session.get(User, user_id)
        plan = await session.get(Plan, plan_id)
        first = await svc.create_online_order_payment(session, user, plan)
        first.status = "paid"
        order = await session.get(Order, first.order_id)
        order.status = "paid"
        await session.commit()
        second = await svc.create_online_order_payment(session, user, plan)
        assert second.id == first.id
        assert len(fake_gateway.requests) == 1
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 1


@pytest.mark.asyncio
async def test_duplicate_topup_click_reuses_pending_payment(fake_gateway):
    user_id, _ = await seed()
    async with get_session() as session:
        user = await session.get(User, user_id)
        first = await svc.create_topup_payment(session, user, 100000)
        second = await svc.create_topup_payment(session, user, 100000)
        assert first.id == second.id
        assert len(fake_gateway.requests) == 1


@pytest.mark.asyncio
async def test_legacy_service_replay_after_topup_credit_reuses_payment(fake_gateway):
    user_id, _ = await seed()
    async with get_session() as session:
        user = await session.get(User, user_id)
        first = await svc.create_topup_payment(session, user, 100000)
        await svc.verify_payment(session, first.track_id)
        repeated = await svc.create_topup_payment(session, user, 100000)
        assert repeated.id == first.id
        assert (await session.get(User, user_id)).balance == 100000
        assert len(fake_gateway.requests) == 1


@pytest.mark.asyncio
async def test_legacy_fixed_topup_callback_replay_does_not_credit_twice(
    fake_gateway, monkeypatch
):
    user_id, _ = await seed()
    monkeypatch.setattr(user_handlers, "_respond", AsyncMock())
    monkeypatch.setattr(user_handlers, "_safe_edit", AsyncMock())
    state = SimpleNamespace(clear=AsyncMock())
    cb = SimpleNamespace(
        data="topup:100000",
        from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(message_id=702),
    )
    await user_handlers.cb_topup(cb, state)
    await user_handlers.cb_topup(cb, state)
    async with get_session() as session:
        payment = (await session.execute(select(Payment))).scalars().one()
        await svc.verify_payment(session, payment.track_id)

    # Replaying the old fixed-amount button after the wallet credit is safe.
    await user_handlers.cb_topup(cb, state)
    async with get_session() as session:
        assert (await session.execute(select(func.count(Payment.id)))).scalar_one() == 1
        assert (await session.get(User, user_id)).balance == 100000
    assert len(fake_gateway.requests) == 1


@pytest.mark.asyncio
async def test_checkout_token_replays_topup_without_another_gateway_request(fake_gateway):
    user_id, _ = await seed()
    async with get_session() as session:
        user = await session.get(User, user_id)
        first = await svc.create_topup_payment(session, user, 100000, checkout_key="topup-replay")
        await svc.verify_payment(session, first.track_id)
        await set_setting(session, "min_topup", "200000")
        await session.commit()
        second = await svc.create_topup_payment(session, user, 100000, checkout_key="topup-replay")
        assert second.id == first.id
        assert len(fake_gateway.requests) == 1
        assert (await session.get(User, user_id)).balance == 100000


@pytest.mark.asyncio
async def test_legacy_service_replay_after_delivery_reuses_online_order(fake_gateway):
    user_id, plan_id = await seed()
    async with get_session() as session:
        user = await session.get(User, user_id)
        plan = await session.get(Plan, plan_id)
        first = await svc.create_online_order_payment(session, user, plan)
        order = await session.get(Order, first.order_id)
        first.status = "paid"
        order.status = "delivered"
        await session.commit()
        repeated = await svc.create_online_order_payment(session, user, plan)
        assert repeated.id == first.id
        assert len(fake_gateway.requests) == 1
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 1


@pytest.mark.asyncio
async def test_checkout_token_replays_delivered_online_purchase(fake_gateway):
    user_id, plan_id = await seed()
    async with get_session() as session:
        user = await session.get(User, user_id)
        plan = await session.get(Plan, plan_id)
        first = await svc.create_online_order_payment(session, user, plan, checkout_key="online-replay")
        order = await session.get(Order, first.order_id)
        first.status = "paid"
        order.status = "delivered"
        await session.commit()

        repeated = await svc.create_online_order_payment(
            session, user, plan, checkout_key="online-replay"
        )
        assert repeated.id == first.id
        assert len(fake_gateway.requests) == 1
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 1
        assert (await session.execute(select(func.count(Payment.id)))).scalar_one() == 1


@pytest.mark.asyncio
async def test_fresh_checkout_key_can_start_a_new_purchase_after_delivery(fake_gateway):
    user_id, plan_id = await seed(balance=5000)
    async with get_session() as session:
        user = await session.get(User, user_id)
        plan = await session.get(Plan, plan_id)
        first = await svc.create_online_order_payment(
            session, user, plan, checkout_key="first-online"
        )
        first_order = await session.get(Order, first.order_id)
        first.status = "paid"
        first_order.status = "delivered"
        await session.commit()
        second = await svc.create_online_order_payment(
            session, user, plan, checkout_key="second-online"
        )
        assert second.id != first.id
        assert len(fake_gateway.requests) == 2

        wallet_first = await svc.buy_with_wallet(
            session, user, plan, checkout_key="first-wallet"
        )
        wallet_first.status = "delivered"
        await session.commit()
        wallet_second = await svc.buy_with_wallet(
            session, user, plan, checkout_key="second-wallet"
        )
        assert wallet_second.id != wallet_first.id
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 4


@pytest.mark.asyncio
async def test_checkout_token_cannot_switch_payment_method(fake_gateway):
    user_id, plan_id = await seed(balance=5000)
    async with get_session() as session:
        user = await session.get(User, user_id)
        plan = await session.get(Plan, plan_id)
        payment = await svc.create_online_order_payment(
            session, user, plan, checkout_key="same-checkout"
        )
        with pytest.raises(ZibalError, match="روش پرداخت"):
            await svc.buy_with_wallet(session, user, plan, checkout_key="same-checkout")
        assert user.balance == 5000
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 1
        assert (await session.execute(select(func.count(Payment.id)))).scalar_one() == 1
        assert len(fake_gateway.requests) == 1
        assert payment.status == "pending"


@pytest.mark.asyncio
async def test_topup_enforces_configured_minimum_before_gateway(fake_gateway):
    user_id, _ = await seed()
    async with get_session() as session:
        await set_setting(session, "min_topup", "50000")
        await session.commit()
        user = await session.get(User, user_id)
        with pytest.raises(ZibalError, match="حداقل"):
            await svc.create_topup_payment(session, user, 1000)
        assert (await session.execute(select(func.count(Payment.id)))).scalar_one() == 0
    assert fake_gateway.requests == []


@pytest.mark.asyncio
async def test_duplicate_wallet_retry_reuses_paid_order(fake_gateway):
    user_id, plan_id = await seed(balance=5000)
    async with get_session() as session:
        user = await session.get(User, user_id)
        plan = await session.get(Plan, plan_id)
        first = await svc.buy_with_wallet(session, user, plan)
        second = await svc.buy_with_wallet(session, user, plan)
        assert first.id == second.id
        assert user.balance == 4000
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 1


@pytest.mark.asyncio
async def test_legacy_service_replay_after_wallet_delivery_does_not_debit_again(fake_gateway):
    user_id, plan_id = await seed(balance=5000)
    async with get_session() as session:
        user = await session.get(User, user_id)
        plan = await session.get(Plan, plan_id)
        first = await svc.buy_with_wallet(session, user, plan)
        first.status = "delivered"
        await session.commit()
        balance_after_first = user.balance
        repeated = await svc.buy_with_wallet(session, user, plan)
        assert repeated.id == first.id
        assert user.balance == balance_after_first
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 1


@pytest.mark.asyncio
async def test_checkout_token_replays_delivered_renewal_without_debit(fake_gateway):
    user_id, plan_id = await seed(balance=5000)
    async with get_session() as session:
        user = await session.get(User, user_id)
        plan = await session.get(Plan, plan_id)
        original = Order(
            user_id=user_id, plan_id=plan_id, amount=1000, status="delivered",
            expires_at=now_utc(),
        )
        session.add(original)
        await session.flush()
        renewal = await svc.buy_with_wallet(
            session, user, plan, renew_for_order_id=original.id, checkout_key="renew-replay"
        )
        renewal_id = renewal.id
        renewal.status = "delivered"
        await session.commit()
        balance_after_first = user.balance
        repeated = await svc.buy_with_wallet(
            session, user, plan, renew_for_order_id=original.id, checkout_key="renew-replay"
        )
        assert repeated.id == renewal_id
        assert user.balance == balance_after_first
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 2


@pytest.mark.asyncio
async def test_verify_credits_topup_exactly_once(fake_gateway):
    user_id, _ = await seed()
    async with get_session() as session:
        user = await session.get(User, user_id)
        payment = await svc.create_topup_payment(session, user, 100000)
        first = await svc.verify_payment(session, payment.track_id)
        second = await svc.verify_payment(session, payment.track_id)
        assert first["ok"] is True
        assert second["already"] is True
        assert (await session.get(User, user_id)).balance == 100000
        assert (await session.execute(select(func.count(Payment.id)))).scalar_one() == 1


@pytest.mark.asyncio
async def test_verify_rejects_wrong_amount_without_credit(fake_gateway):
    user_id, _ = await seed()
    async with get_session() as session:
        user = await session.get(User, user_id)
        payment = await svc.create_topup_payment(session, user, 100000)
        fake_gateway.verify_override = {
            "result": 100,
            "status": 1,
            "amount": 1,
            "orderId": f"topup-{payment.id}",
            "trackId": payment.track_id,
        }
        result = await svc.verify_payment(session, payment.track_id)
        assert result["ok"] is False
        assert result["code"] == "verification_mismatch"
        assert (await session.get(User, user_id)).balance == 0
        assert (await session.get(Payment, payment.id)).status == "failed"


@pytest.mark.asyncio
async def test_failed_and_canceled_gateway_status_never_credit(fake_gateway):
    user_id, _ = await seed()
    async with get_session() as session:
        user = await session.get(User, user_id)
        payment = await svc.create_topup_payment(session, user, 100000)
        fake_gateway.verify_override = {"result": 202, "status": 3, "message": "canceled"}
        result = await svc.verify_payment(session, payment.track_id)
        assert result["ok"] is False
        assert (await session.get(User, user_id)).balance == 0
        assert (await session.get(Payment, payment.id)).status == "canceled"


@pytest.mark.asyncio
async def test_concurrent_verify_has_one_atomic_wallet_credit(fake_gateway):
    user_id, _ = await seed()
    async with get_session() as session:
        user = await session.get(User, user_id)
        payment = await svc.create_topup_payment(session, user, 100000)
        track_id = payment.track_id
    fake_gateway.barrier = asyncio.Event()

    async def run_verify():
        async with get_session() as session:
            return await svc.verify_payment(session, track_id)

    results = await asyncio.gather(run_verify(), run_verify())
    assert sum(1 for result in results if result.get("already")) == 1
    async with get_session() as session:
        assert (await session.get(User, user_id)).balance == 100000


@pytest.mark.asyncio
async def test_concurrent_wallet_purchase_cannot_overspend(fake_gateway):
    user_id, plan_id = await seed(balance=1500)
    # دو خرید ۱۰۰۰ تومانی با موجودی ۱۵۰۰: فقط یکی مجاز است.
    async with get_session() as session:
        plan = await session.get(Plan, plan_id)
        plan.price = 1000
        await session.commit()

    async def purchase():
        async with get_session() as session:
            user = await session.get(User, user_id)
            plan = await session.get(Plan, plan_id)
            try:
                order = await svc.buy_with_wallet(session, user, plan)
                return order.id
            except svc.NotEnoughBalance:
                return None

    results = await asyncio.gather(purchase(), purchase())
    # دو retry identical باید یک سفارش و یک debit باشند، نه دو خرید مستقل.
    assert results[0] is not None and results[0] == results[1]
    async with get_session() as session:
        assert (await session.get(User, user_id)).balance == 500
        assert (await session.execute(select(func.count(Order.id)))).scalar_one() == 1


@pytest.mark.asyncio
async def test_fulfillment_is_idempotent(monkeypatch):
    user_id, plan_id = await seed(balance=2000)
    async with get_session() as session:
        user = await session.get(User, user_id)
        plan = await session.get(Plan, plan_id)
        order = await svc.buy_with_wallet(session, user, plan)
        order_id = order.id
    calls = 0

    async def fake_provision(session, order):
        nonlocal calls
        calls += 1
        order.status = "delivered"
        return {"links": [], "sub_link": None}

    monkeypatch.setattr(svc, "provision_order", fake_provision)
    monkeypatch.setattr(svc, "send_to_user", lambda *args, **kwargs: asyncio.sleep(0, result=True))
    monkeypatch.setattr(svc, "_delivery_text", lambda *args, **kwargs: "delivered")
    async with get_session() as session:
        order = await session.get(Order, order_id)
        assert await svc.fulfill_new_order(session, order) is None
        assert await svc.fulfill_new_order(session, order) is None
    assert calls == 1


@pytest.mark.asyncio
async def test_online_renewal_fulfillment_marks_renewal_order_delivered(monkeypatch):
    user_id, plan_id = await seed()
    async with get_session() as session:
        original = Order(
            user_id=user_id,
            plan_id=plan_id,
            amount=1000,
            status="delivered",
            expires_at=now_utc(),
        )
        session.add(original)
        await session.flush()
        renewal = Order(
            user_id=user_id,
            plan_id=plan_id,
            amount=1000,
            status="paid",
            renew_for_order_id=original.id,
        )
        session.add(renewal)
        await session.flush()
        payment = Payment(
            user_id=user_id,
            type="online",
            order_id=renewal.id,
            amount=1000,
            status="paid",
            track_id=777,
        )
        session.add(payment)
        await session.commit()
        renewal_id = renewal.id
        payment_id = payment.id

    extend_calls = 0

    async def fake_extend(session, order):
        nonlocal extend_calls
        extend_calls += 1
        return {"links": [], "sub_link": None}

    monkeypatch.setattr(svc, "extend_subscription", fake_extend)
    monkeypatch.setattr(svc, "send_to_user", lambda *args, **kwargs: asyncio.sleep(0, result=True))
    async with get_session() as session:
        payment = await session.get(Payment, payment_id)
        assert await svc.fulfill_paid_payment(session, payment) is None
        assert (await session.get(Order, renewal_id)).status == "delivered"
        assert await svc.fulfill_paid_payment(session, payment) is None
    assert extend_calls == 1


@pytest.mark.asyncio
async def test_online_and_wallet_renewal_fulfillment_share_one_extension_lock(monkeypatch):
    user_id, plan_id = await seed(balance=5000)
    async with get_session() as session:
        original = Order(
            user_id=user_id, plan_id=plan_id, amount=1000, status="delivered",
            expires_at=now_utc(), client_uuid="client", sub_id="sub",
        )
        session.add(original)
        await session.flush()
        renewal = Order(
            user_id=user_id, plan_id=plan_id, amount=1000, status="paid",
            renew_for_order_id=original.id,
        )
        session.add(renewal)
        await session.flush()
        # Two payment records on one renewal model a repeated/legacy callback;
        # both fulfillment entry points must still extend it only once.
        online_payment = Payment(
            user_id=user_id, type="online", order_id=renewal.id,
            amount=1000, status="paid", track_id=778, paid_at=now_utc(),
        )
        wallet_payment = Payment(
            user_id=user_id, type="wallet", order_id=renewal.id,
            amount=1000, status="paid", paid_at=now_utc(),
        )
        session.add_all([online_payment, wallet_payment])
        await session.commit()
        original_id = original.id
        renewal_id = renewal.id
        online_payment_id = online_payment.id

    extend_calls = 0

    async def fake_extend(session, order):
        nonlocal extend_calls
        extend_calls += 1
        await asyncio.sleep(0.02)
        return {"links": [], "sub_link": None}

    async def no_message(*args, **kwargs):
        return True

    monkeypatch.setattr(svc, "extend_subscription", fake_extend)
    monkeypatch.setattr(svc, "send_to_user", no_message)

    async def online_fulfillment():
        async with get_session() as session:
            payment = await session.get(Payment, online_payment_id)
            return await svc.fulfill_paid_payment(session, payment)

    async def wallet_fulfillment():
        async with get_session() as session:
            original = await session.get(Order, original_id)
            renewal = await session.get(Order, renewal_id)
            return await svc.fulfill_wallet_renewal(session, original, renewal)

    await asyncio.gather(online_fulfillment(), wallet_fulfillment())
    assert extend_calls == 1
    async with get_session() as session:
        assert (await session.get(Order, renewal_id)).status == "delivered"


@pytest.mark.asyncio
async def test_callback_always_verifies_even_when_callback_claims_failure(monkeypatch):
    from app.web import create_app

    user_id, _ = await seed()
    async with get_session() as session:
        session.add(Payment(user_id=user_id, type="topup", amount=100000, status="pending", track_id=888))
        await session.commit()
    verify_calls = 0

    async def fake_verify(session, track_id):
        nonlocal verify_calls
        verify_calls += 1
        return {"ok": False, "message": "not paid", "payment": None}

    monkeypatch.setattr(svc, "verify_payment", fake_verify)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="https://shop.example.com") as client:
        response = await client.get("/payment/callback", params={"trackId": "888", "success": "0", "status": "3"})
    assert response.status_code == 200
    assert verify_calls == 1


@pytest.mark.asyncio
async def test_callback_rejects_mismatched_order_without_verifying(monkeypatch):
    from app.web import create_app

    user_id, _ = await seed()
    async with get_session() as session:
        session.add(
            Payment(user_id=user_id, type="topup", amount=100000, status="pending", track_id=889)
        )
        await session.commit()
        payment_id = (await session.execute(select(Payment.id))).scalar_one()
    verify_calls = 0

    async def fake_verify(session, track_id):
        nonlocal verify_calls
        verify_calls += 1
        return {"ok": True}

    monkeypatch.setattr(svc, "verify_payment", fake_verify)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="https://shop.example.com") as client:
        response = await client.get(
            "/payment/callback",
            params={"trackId": "889", "orderId": f"topup-{payment_id + 1}"},
        )
    assert response.status_code == 200
    assert verify_calls == 0
