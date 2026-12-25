"""Rendered admin UI, auth/CSRF and welcome-upload smoke tests."""
import io
import json
import re
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from sqlalchemy import select

from app.config import now_utc
from app.database import get_session
from app.models import Order, Payment, Plan, Server, User, get_setting
from app.web import create_app
from app.web import routes as web_routes
from app.services import welcome


def _client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="https://shop.example.com",
        follow_redirects=False,
    )


async def _login(client):
    response = await client.get("/login")
    token = re.search(r'name="_csrf" value="([^"]+)"', response.text).group(1)
    response = await client.post("/login", data={"username": "admin", "password": "admin1234", "_csrf": token})
    assert response.status_code == 303


def _csrf(html):
    return re.search(r'name="_csrf" value="([^"]+)"', html).group(1)


def _image_bytes(format_name="PNG"):
    output = io.BytesIO()
    Image.new("RGB", (32, 32), (37, 99, 235)).save(output, format=format_name)
    return output.getvalue()


async def _seed_operations():
    now = now_utc()
    async with get_session() as session:
        user = User(id=100, username="real-user", first_name="کاربر واقعی", referral_code="real-ref", balance=2500)
        server = Server(
            name="real-server", base_url="https://panel.example", username="u", password="p",
            public_address="vpn.example", sub_base_url="https://panel.example/sub", is_active=True, verify_ssl=True,
        )
        session.add_all([user, server])
        await session.flush()
        plan = Plan(
            name="real-plan", price=5000, duration_days=30, traffic_gb=10,
            server_id=server.id, inbound_id=7, limit_ip=2, is_active=True,
        )
        session.add(plan)
        await session.flush()
        delivered = Order(
            user_id=user.id, plan_id=plan.id, amount=5000, status="delivered",
            paid_at=now, created_at=now, expires_at=now + timedelta(days=20),
            remark="tg100o1", client_uuid="client-uuid", sub_id="sub-id",
        )
        failed = Order(
            user_id=user.id, plan_id=plan.id, amount=9000, status="failed",
            paid_at=now - timedelta(days=1), created_at=now - timedelta(days=1),
        )
        session.add_all([delivered, failed])
        await session.flush()
        session.add_all([
            Payment(user_id=user.id, type="online", order_id=delivered.id, amount=5000, status="paid", track_id=123, paid_at=now),
            Payment(user_id=user.id, type="topup", amount=1000, status="failed", track_id=124),
        ])
        await session.commit()
        return {"user_id": user.id, "server_id": server.id, "plan_id": plan.id, "order_id": delivered.id}


class _FakePanel:
    async def get_inbounds(self):
        return [{
            "id": 7, "remark": "VLESS-TEST", "protocol": "vless", "port": 443,
            "settings": json.dumps({"clients": [{"id": "client-uuid"}]}),
        }]

    async def close(self):
        return None


@pytest.mark.asyncio
async def test_all_admin_pages_render_with_real_rows_and_no_external_cdn(monkeypatch):
    ids = await _seed_operations()
    monkeypatch.setattr(web_routes, "open_panel", lambda server: _FakePanel())
    async with _client() as client:
        response = await client.get("/reports")
        assert response.status_code == 303 and response.headers["location"] == "/login"
        await _login(client)
        paths = [
            "/", "/plans", "/plans/new", f"/plans/{ids['plan_id']}",
            "/servers", "/servers/new", f"/servers/{ids['server_id']}",
            "/users", f"/users/{ids['user_id']}", "/orders", f"/orders/{ids['order_id']}", "/payments",
            "/subscriptions", "/inbounds", "/wallet", "/gateways", "/reports", "/broadcast", "/settings",
            "/settings/bot-appearance", "/settings/bot-appearance/preview",
        ]
        for path in paths:
            response = await client.get(path)
            assert response.status_code == 200, (path, response.status_code, response.text[:500])
            assert "cdn.jsdelivr.net" not in response.text
            assert "fonts.googleapis.com" not in response.text
        for asset in [
            "/static/style.css", "/static/app.js", "/static/vendor/bootstrap/bootstrap.rtl.min.css",
            "/static/vendor/estedad/estedad.css", "/static/vendor/estedad/files/estedad-arabic-400-normal.woff2",
            "/static/vendor/tabler/tabler-icons.min.css", "/static/vendor/tabler/fonts/tabler-icons.core.woff2",
            "/static/vendor/chartjs/chart.umd.js",
        ]:
            assert (await client.get(asset)).status_code == 200, asset


@pytest.mark.asyncio
async def test_welcome_upload_replace_preview_remove_and_csrf(tmp_path, monkeypatch):
    monkeypatch.setattr(welcome, "UPLOAD_ROOT", tmp_path)
    async with _client() as client:
        await _login(client)
        response = await client.get("/settings/bot-appearance")
        token = _csrf(response.text)
        response = await client.post(
            "/settings/bot-appearance/image", data={"_csrf": token},
            files={"image": ("welcome.png", _image_bytes("PNG"), "image/png")},
        )
        assert response.status_code == 303
        async with get_session() as session:
            first = await get_setting(session, "welcome_image_path")
            assert first and (tmp_path / first).is_file()

        response = await client.post(
            "/settings/bot-appearance/image", data={"_csrf": token},
            files={"image": ("welcome.jpg", _image_bytes("JPEG"), "image/jpeg")},
        )
        assert response.status_code == 303
        async with get_session() as session:
            second = await get_setting(session, "welcome_image_path")
            assert second and second != first
            assert (tmp_path / second).is_file()
            assert not (tmp_path / first).exists()
            assert await get_setting(session, "welcome_image_file_id") == ""
        assert (await client.get("/settings/bot-appearance/image/view")).status_code == 200
        preview = await client.get("/settings/bot-appearance/preview")
        assert preview.status_code == 200 and "/settings/bot-appearance/image/view" in preview.text

        response = await client.post("/settings/bot-appearance/image/remove", data={"_csrf": token})
        assert response.status_code == 303
        assert not (tmp_path / second).exists()
        assert (await client.post("/settings", data={"shop_name": "bad"})).status_code == 400


@pytest.mark.asyncio
async def test_dashboard_and_reports_use_database_values():
    await _seed_operations()
    async with _client() as client:
        await _login(client)
        dashboard = await client.get("/")
        assert dashboard.status_code == 200
        assert "5,000 تومان" in dashboard.text
        assert "salesChart" in dashboard.text
        assert "پرداخت ناموفق" in dashboard.text
        reports = await client.get("/reports")
        assert reports.status_code == 200
        assert "reportChart" in reports.text
        assert "real-plan" not in reports.text  # گزارش‌ها فقط aggregateهای واقعی را نشان می‌دهند.


@pytest.mark.asyncio
async def test_disabled_subscription_can_be_reenabled(monkeypatch):
    ids = await _seed_operations()
    async with get_session() as session:
        order = await session.get(Order, ids["order_id"])
        order.status = "delivered_disabled"
        await session.commit()
    toggle = AsyncMock()
    monkeypatch.setattr(web_routes.svc, "admin_toggle_client", toggle)
    async with _client() as client:
        await _login(client)
        token = _csrf((await client.get("/settings")).text)
        response = await client.post(f"/orders/{ids['order_id']}/toggle", data={"_csrf": token})
        assert response.status_code == 303
        toggle.assert_awaited_once()
        assert toggle.await_args.kwargs["enable"] is True
    async with get_session() as session:
        assert (await session.get(Order, ids["order_id"])).status == "delivered"
