"""Multi-server target selection and failover regression tests."""
import json

import pytest
from sqlalchemy import select

from app.bot.handlers import user as user_handlers
from app.database import get_session
from app.models import Order, Plan, PlanTarget, Server, User
from app.services import payments as svc
from app.services.xui import XUIError


class _MultiPanel:
    def __init__(self, server, state):
        self.server = server
        self.state = state
        self.inbound = {
            "id": 1,
            "remark": f"inbound-{server.id}",
            "protocol": "vless",
            "port": 443,
            "settings": "{}",
            "streamSettings": json.dumps({"network": "tcp", "security": "none"}),
        }

    async def get_inbounds(self):
        if self.server.id in self.state["fail_get"]:
            raise XUIError("panel unavailable")
        self.inbound["settings"] = json.dumps({"clients": self.state["clients"][self.server.id]})
        return [self.inbound]

    async def add_client(self, inbound_id, client):
        assert inbound_id == 1
        if self.server.id in self.state["fail_add"]:
            raise XUIError("add failed")
        self.state["added"].append(self.server.id)
        self.state["clients"][self.server.id].append(client)
        self.inbound["settings"] = json.dumps({"clients": self.state["clients"][self.server.id]})

    async def get_client_traffic(self, email):
        return {"up": 0, "down": 0}

    async def close(self):
        return None


async def _seed(*, auto_pick=False):
    async with get_session() as session:
        first = Server(name="A", base_url="https://a.example", username="u", password="p", is_active=True)
        second = Server(name="B", base_url="https://b.example", username="u", password="p", is_active=True)
        session.add_all([first, second])
        await session.flush()
        plan = Plan(
            name="multi", price=10000, duration_days=30, traffic_gb=5,
            server_id=first.id, inbound_id=1, auto_pick=auto_pick, is_active=True,
        )
        session.add(plan)
        session.add(User(id=666, username="u666", referral_code="r666"))
        await session.flush()
        session.add_all([
            PlanTarget(plan_id=plan.id, server_id=first.id, inbound_id=1, sort_order=0),
            PlanTarget(plan_id=plan.id, server_id=second.id, inbound_id=1, sort_order=1),
        ])
        order = Order(user_id=666, plan_id=plan.id, amount=10000, status="paid")
        session.add(order)
        await session.commit()
        return first.id, second.id, plan.id, order.id


def _state(loads, *, fail_get=(), fail_add=()):
    return {
        "clients": {server_id: [{"email": f"old-{i}"} for i in range(count)] for server_id, count in loads.items()},
        "added": [],
        "fail_get": set(fail_get),
        "fail_add": set(fail_add),
    }


@pytest.mark.asyncio
async def test_bot_plan_query_accepts_an_active_fallback_target():
    first_id, second_id, plan_id, _ = await _seed()
    async with get_session() as session:
        first = await session.get(Server, first_id)
        first.is_active = False
        await session.commit()
        plan = (
            await session.execute(user_handlers._active_plans_query().where(Plan.id == plan_id))
        ).scalar_one_or_none()
        assert plan is not None
        second = await session.get(Server, second_id)
        second.is_active = False
        await session.commit()
        plan = (
            await session.execute(user_handlers._active_plans_query().where(Plan.id == plan_id))
        ).scalar_one_or_none()
        assert plan is None


@pytest.mark.asyncio
async def test_auto_pick_uses_least_loaded_inbound(monkeypatch):
    first_id, second_id, _, order_id = await _seed(auto_pick=True)
    state = _state({first_id: 90, second_id: 3})
    monkeypatch.setattr(svc, "open_panel", lambda server: _MultiPanel(server, state))
    async with get_session() as session:
        order = await session.get(Order, order_id)
        result = await svc.provision_order(session, order)
        assert order.status == "delivered"
        assert order.server_id == second_id
        assert order.inbound_id == 1
        assert result["server"].id == second_id
    assert state["added"] == [second_id]


@pytest.mark.asyncio
async def test_provision_fails_over_to_next_target(monkeypatch):
    first_id, second_id, _, order_id = await _seed(auto_pick=False)
    state = _state({first_id: 0, second_id: 0}, fail_get={first_id})
    monkeypatch.setattr(svc, "open_panel", lambda server: _MultiPanel(server, state))
    async with get_session() as session:
        order = await session.get(Order, order_id)
        await svc.provision_order(session, order)
        assert order.status == "delivered"
        assert order.server_id == second_id
    assert state["added"] == [second_id]


@pytest.mark.asyncio
async def test_live_configs_use_order_target_not_plan_default(monkeypatch):
    first_id, second_id, _, order_id = await _seed(auto_pick=True)
    state = _state({first_id: 0, second_id: 0})
    async with get_session() as session:
        order = await session.get(Order, order_id)
        order.server_id = second_id
        order.inbound_id = 1
        order.client_uuid = "chosen-client"
        order.remark = "tg666o1"
        order.sub_id = "chosen-sub"
        await session.commit()
    state["clients"][second_id] = [{
        "id": "chosen-client", "email": "tg666o1", "expiryTime": 0,
    }]
    monkeypatch.setattr(svc, "open_panel", lambda server: _MultiPanel(server, state))
    async with get_session() as session:
        order = await session.get(Order, order_id)
        result = await svc.order_configs_live(session, order)
        assert result["client"]["id"] == "chosen-client"
        assert result["server"].id == second_id
