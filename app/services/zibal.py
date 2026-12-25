"""کلاینت درگاه پرداخت زیبال.

مستندات: https://zibal.ir/docs
- ساخت پرداخت:  POST https://gateway.zibal.ir/v1/request
- تایید پرداخت: POST https://gateway.zibal.ir/v1/verify
- صفحه پرداخت:  https://gateway.zibal.ir/{trackId}
- مبالغ به «ریال» هستند؛ در این پروژه همه‌جا «تومان» ذخیره می‌شود (×۱۰).
- مرچنت «zibal» = حالت آزمایشی (سندباکس).
"""
from __future__ import annotations

import httpx

ZIBAL_REQUEST_URL = "https://gateway.zibal.ir/v1/request"
ZIBAL_VERIFY_URL = "https://gateway.zibal.ir/v1/verify"
SANDBOX_MERCHANT = "zibal"

# کدهای نتیجه زیبال -> پیام فارسی
RESULT_MESSAGES: dict[int, str] = {
    100: "پرداخت با موفقیت تایید شد",
    102: "مرچنت یافت نشد",
    103: "مرچنت غیرفعال است",
    104: "مرچنت نامعتبر است",
    105: "مبلغ (amount) یافت نشد",
    106: "آدرس کال‌بک (callbackUrl) یافت نشد",
    113: "مبلغ تراکنش از حد مجاز خارج است",
    201: "این تراکنش قبلا تایید شده است",
    202: "سفارش پرداخت نشده یا ناموفق بوده است",
    203: "تراکنش ناموفق است",
}


class ZibalError(Exception):
    """خطای ارتباط یا پاسخ درگاه زیبال."""

    def __init__(self, message: str, result: int | None = None):
        super().__init__(message)
        self.result = result


def payment_page_url(track_id: int) -> str:
    return f"https://gateway.zibal.ir/{track_id}"


def toman_to_rial(amount_toman: int) -> int:
    return int(amount_toman) * 10


class ZibalGateway:
    def __init__(self, merchant: str, timeout: float = 25.0, transport: httpx.AsyncBaseTransport | None = None):
        self.merchant = (merchant or "").strip() or SANDBOX_MERCHANT
        self.timeout = timeout
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self.timeout, transport=self._transport)

    async def request(
        self,
        amount_toman: int,
        callback_url: str,
        order_id: int | str | None = None,
        description: str | None = None,
        mobile: str | None = None,
    ) -> int:
        """ساخت تراکنش و برگرداندن trackId."""
        payload: dict = {
            "merchant": self.merchant,
            "amount": toman_to_rial(amount_toman),
            "callbackUrl": callback_url,
        }
        if order_id is not None:
            payload["orderId"] = str(order_id)
        if description:
            payload["description"] = description[:100]
        if mobile:
            payload["mobile"] = mobile

        async with self._client() as client:
            try:
                resp = await client.post(ZIBAL_REQUEST_URL, json=payload)
                resp.raise_for_status()
                data = resp.json()
            except httpx.HTTPError as e:
                raise ZibalError(f"ارتباط با درگاه زیبال برقرار نشد: {e.__class__.__name__}") from e
            except ValueError as e:
                raise ZibalError("پاسخ نامعتبر از درگاه زیبال") from e

        result = data.get("result")
        if result != 100 or not data.get("trackId"):
            message = RESULT_MESSAGES.get(result, data.get("message") or "خطای ناشناخته در درگاه")
            raise ZibalError(message, result=result)
        return int(data["trackId"])

    async def verify(self, track_id: int | str) -> dict:
        """تایید تراکنش؛ خروجی خام زیبال برمی‌گردد (result == 100 یعنی موفق)."""
        payload = {"merchant": self.merchant, "trackId": int(track_id)}
        async with self._client() as client:
            try:
                resp = await client.post(ZIBAL_VERIFY_URL, json=payload)
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPError as e:
                raise ZibalError(f"ارتباط با درگاه زیبال برقرار نشد: {e.__class__.__name__}") from e
            except ValueError as e:
                raise ZibalError("پاسخ نامعتبر از درگاه زیبال") from e
