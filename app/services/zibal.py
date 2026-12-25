"""کلاینت درگاه پرداخت زیبال.

مستندات: https://zibal.ir/docs
- ساخت پرداخت:  POST https://gateway.zibal.ir/v1/request
- تایید پرداخت: POST https://gateway.zibal.ir/v1/verify
- صفحه پرداخت:  https://gateway.zibal.ir/start/{trackId}
- مبالغ به «ریال» هستند؛ در این پروژه همه‌جا «تومان» ذخیره می‌شود (×۱۰).
- مرچنت «zibal» = حالت آزمایشی (سندباکس).
"""
from __future__ import annotations

import httpx

ZIBAL_REQUEST_URL = "https://gateway.zibal.ir/v1/request"
ZIBAL_VERIFY_URL = "https://gateway.zibal.ir/v1/verify"
ZIBAL_INQUIRY_URL = "https://gateway.zibal.ir/v1/inquiry"
ZIBAL_START_URL = "https://gateway.zibal.ir/start/{track_id}"
SANDBOX_MERCHANT = "zibal"
MIN_AMOUNT_RIAL = 1_000
MAX_AMOUNT_RIAL = 4_000_000_000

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
    """نشانی رسمی شروع پرداخت؛ trackId numeric و مثبت الزامی است."""
    if isinstance(track_id, bool) or (isinstance(track_id, float) and not track_id.is_integer()):
        raise ZibalError("شناسه تراکنش زیبال نامعتبر است")
    try:
        value = int(track_id)
    except (TypeError, ValueError) as exc:
        raise ZibalError("شناسه تراکنش زیبال نامعتبر است") from exc
    if value <= 0:
        raise ZibalError("شناسه تراکنش زیبال نامعتبر است")
    return ZIBAL_START_URL.format(track_id=value)


def toman_to_rial(amount_toman: int) -> int:
    return int(amount_toman) * 10


def validate_amount_toman(amount_toman: int) -> int:
    """اعتبارسنجی محدودیت‌های مستند IPG قبل از ارسال درخواست غیر idempotent.

    مبلغ باید یک عدد صحیح باشد؛ تبدیل ضمنی float، مبلغ را بدون اطلاع کاربر
    کوتاه می‌کند و می‌تواند باعث تطابق اشتباه با سفارش شود.
    """
    if isinstance(amount_toman, bool) or isinstance(amount_toman, float):
        raise ZibalError("مبلغ پرداخت باید یک عدد صحیح باشد")
    if isinstance(amount_toman, str):
        amount_toman = amount_toman.strip()
        if not amount_toman.isdigit():
            raise ZibalError("مبلغ پرداخت نامعتبر است")
    try:
        amount = int(amount_toman)
    except (TypeError, ValueError) as exc:
        raise ZibalError("مبلغ پرداخت نامعتبر است") from exc
    rial = toman_to_rial(amount)
    if rial < MIN_AMOUNT_RIAL:
        raise ZibalError("حداقل مبلغ پرداخت ۱۰۰ تومان است")
    if rial > MAX_AMOUNT_RIAL:
        raise ZibalError("مبلغ پرداخت از سقف مجاز درگاه بیشتر است")
    return amount


class ZibalGateway:
    def __init__(self, merchant: str, timeout: float = 25.0, transport: httpx.AsyncBaseTransport | None = None):
        self.merchant = (merchant or "").strip() or SANDBOX_MERCHANT
        self.timeout = timeout
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self.timeout, transport=self._transport)

    async def _post(self, url: str, payload: dict) -> dict:
        async with self._client() as client:
            try:
                resp = await client.post(url, json=payload)
                resp.raise_for_status()
                data = resp.json()
            except httpx.HTTPError as e:
                raise ZibalError(f"ارتباط با درگاه زیبال برقرار نشد: {e.__class__.__name__}") from e
            except (TypeError, ValueError) as e:
                raise ZibalError("پاسخ نامعتبر از درگاه زیبال") from e
        if not isinstance(data, dict):
            raise ZibalError("پاسخ نامعتبر از درگاه زیبال")
        return data

    @staticmethod
    def _track_id(value) -> int:
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ZibalError("شناسه تراکنش زیبال نامعتبر است")
        try:
            track_id = int(value)
        except (TypeError, ValueError) as exc:
            raise ZibalError("شناسه تراکنش زیبال نامعتبر است") from exc
        if track_id <= 0:
            raise ZibalError("شناسه تراکنش زیبال نامعتبر است")
        return track_id

    async def request(
        self,
        amount_toman: int,
        callback_url: str,
        order_id: int | str | None = None,
        description: str | None = None,
        mobile: str | None = None,
    ) -> int:
        """ساخت تراکنش و برگرداندن trackId؛ بدون retry غیر idempotent."""
        amount = validate_amount_toman(amount_toman)
        if not isinstance(callback_url, str) or not callback_url.startswith(("https://", "http://")):
            raise ZibalError("آدرس کال‌بک زیبال نامعتبر است")
        payload: dict = {
            "merchant": self.merchant,
            "amount": toman_to_rial(amount),
            "callbackUrl": callback_url,
        }
        if order_id is not None:
            payload["orderId"] = str(order_id)
        if description:
            payload["description"] = description[:100]
        if mobile:
            payload["mobile"] = mobile

        data = await self._post(ZIBAL_REQUEST_URL, payload)
        result = data.get("result")
        if result != 100 or not data.get("trackId"):
            message = RESULT_MESSAGES.get(result, data.get("message") or "خطای ناشناخته در درگاه")
            raise ZibalError(message, result=result)
        return self._track_id(data["trackId"])

    async def verify(self, track_id: int | str) -> dict:
        """تایید تراکنش؛ خروجی خام زیبال برمی‌گردد (result == 100 یعنی موفق)."""
        payload = {"merchant": self.merchant, "trackId": self._track_id(track_id)}
        return await self._post(ZIBAL_VERIFY_URL, payload)

    async def inquiry(self, track_id: int | str) -> dict:
        """استعلام authoritative برای بازیابی نتیجه verify==201 یا وضعیت تراکنش."""
        payload = {"merchant": self.merchant, "trackId": self._track_id(track_id)}
        return await self._post(ZIBAL_INQUIRY_URL, payload)
