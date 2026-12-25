"""تست کلاینت زیبال با ترنسپورت شبیه‌سازی‌شده."""
import json

import httpx
import pytest

from app.services.zibal import (
    SANDBOX_MERCHANT,
    ZibalError,
    ZibalGateway,
    payment_page_url,
    toman_to_rial,
    validate_amount_toman,
)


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
    assert validate_amount_toman(100) == 100
    with pytest.raises(ZibalError):
        validate_amount_toman(99)


@pytest.mark.parametrize("value", [100.5, 100.0, True, None])
def test_amount_validation_rejects_non_integer_values(value):
    with pytest.raises(ZibalError):
        validate_amount_toman(value)


def test_payment_page_uses_official_start_path():
    assert payment_page_url(123456) == "https://gateway.zibal.ir/start/123456"
    with pytest.raises(ZibalError):
        payment_page_url("not-a-track")


@pytest.mark.asyncio
async def test_request_rejects_too_small_amount_without_calling_gateway():
    called = False

    def handler(request):
        nonlocal called
        called = True
        return httpx.Response(200, json={"result": 100, "trackId": 1})

    gw = ZibalGateway(SANDBOX_MERCHANT, transport=_transport(handler))
    with pytest.raises(ZibalError):
        await gw.request(99, "https://shop.example.com/callback")
    assert called is False
