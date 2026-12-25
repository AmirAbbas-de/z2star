"""تست کلاینت زیبال با ترنسپورت شبیه‌سازی‌شده."""
import json

import httpx
import pytest

from app.services.zibal import SANDBOX_MERCHANT, ZibalError, ZibalGateway, toman_to_rial


def _transport(request_handler):
    return httpx.MockTransport(request_handler)


@pytest.mark.asyncio
async def test_request_success_and_rial_conversion():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["payload"] = request.read()
        return httpx.Response(200, json={"trackId": 123456, "result": 100, "message": "success"})

    gw = ZibalGateway(SANDBOX_MERCHANT, transport=_transport(handler))
    track = await gw.request(99000, "https://shop.example.com/payment/callback", order_id=7)
    assert track == 123456
    body = json.loads(captured["payload"])
    assert body["amount"] == 990000  # تومان -> ریال
    assert body["merchant"] == "zibal"
    assert body["callbackUrl"] == "https://shop.example.com/payment/callback"
    assert body["orderId"] == "7"


@pytest.mark.asyncio
async def test_request_failure_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"trackId": None, "result": 102, "message": "merchant not found"})

    gw = ZibalGateway("bad-merchant", transport=_transport(handler))
    with pytest.raises(ZibalError):
        await gw.request(10000, "https://shop.example.com/cb")


@pytest.mark.asyncio
async def test_verify_success():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        assert body["trackId"] == 123456
        return httpx.Response(
            200,
            json={"paidAt": "2026-01-01T10:00:00", "result": 100, "status": 1, "message": "success", "amount": 990000},
        )

    gw = ZibalGateway(SANDBOX_MERCHANT, transport=_transport(handler))
    res = await gw.verify(123456)
    assert res["result"] == 100
    assert res["status"] == 1


@pytest.mark.asyncio
async def test_verify_network_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    gw = ZibalGateway(SANDBOX_MERCHANT, transport=_transport(handler))
    with pytest.raises(ZibalError):
        await gw.verify(1)


def test_rial_conversion():
    assert toman_to_rial(1) == 10
    assert toman_to_rial(0) == 0
