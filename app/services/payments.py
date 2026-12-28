"""لایه پرداخت و فعال‌سازی/تمدید اشتراک: زیبال + 3x-ui + ارسال به کاربر."""
from __future__ import annotations

import asyncio
import logging
import re

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.config import now_utc, settings
from app.database import get_session
from app.models import Coupon, Order, Payment, Plan, PlanTarget, Server, Setting, User, get_setting, set_setting
from app.services.xui import (
    XUIError,
    XUIPanel,
    build_links,
    build_sub_link,
    make_client,
    ms_to_utc_naive,
    new_sub_id,
    now_ms,
)
from app.services.zibal import ZibalError, ZibalGateway

log = logging.getLogger(__name__)


class NotEnoughBalance(Exception):
    pass


class _CheckoutConflict(Exception):
    """The unique checkout key was committed by another worker."""


def open_panel(server: Server) -> XUIPanel:
    """ساخت یک کلاینت احراز هویت‌شده برای سرور؛ نشست در همان instance نگه داشته می‌شود."""
    return XUIPanel(server.base_url, server.username, server.password, verify_ssl=bool(server.verify_ssl))


# ساخت پرداخت غیر idempotent و خرید با کیف پول باید در یک process سریال شوند.
# قفل‌ها فقط از duplicate-click جلوگیری می‌کنند؛ verify با claim اتمی دیتابیس امن است.
_payment_create_lock = asyncio.Lock()
_wallet_purchase_lock = asyncio.Lock()
_order_locks: dict[int, asyncio.Lock] = {}

# توکن checkout برای جلوگیری از replay callback پس از delivered نیز لازم است.
# با جدول settings موجود ذخیره می‌شود؛ بنابراین migration جدید یا تغییر رکوردهای
# مشتریان لازم نیست. مقدار آن فقط شناسه داخلی order/payment است.
_CHECKOUT_PREFIX = "purchase_checkout:"
_CHECKOUT_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{4,32}$")
_ORDER_STATUSES = ("pending", "paid", "delivered", "delivered_disabled", "disabled", "failed", "canceled", "expired")
_PAYMENT_STATUSES = ("pending", "paid", "failed", "canceled", "expired")


def _legacy_checkout(checkout_key: str | None) -> bool:
    """No-key and handler-derived legacy keys include terminal replays."""
    return checkout_key is None or checkout_key.startswith("legacy-")


def _validate_checkout_key(checkout_key: str | None) -> str | None:
    if checkout_key is None:
        return None
    if not isinstance(checkout_key, str) or not _CHECKOUT_KEY_RE.fullmatch(checkout_key):
        raise ZibalError("شناسه درخواست خرید نامعتبر است")
    return checkout_key


async def _checkout_record(session, checkout_key: str | None) -> tuple[str, int] | None:
    checkout_key = _validate_checkout_key(checkout_key)
    if checkout_key is None:
        return None
    row = await session.get(Setting, _CHECKOUT_PREFIX + checkout_key)
    if row is None:
        return None
    try:
        kind, raw_id = row.value.split(":", 1)
        record_id = int(raw_id)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ZibalError("ثبت درخواست خرید ناقص است") from exc
    if kind not in ("order", "payment") or record_id <= 0:
        raise ZibalError("ثبت درخواست خرید نامعتبر است")
    return kind, record_id


async def _checkout_order(session, checkout_key: str | None) -> Order | None:
    record = await _checkout_record(session, checkout_key)
    if record is None:
        return None
    kind, order_id = record
    if kind != "order":
        raise ZibalError("شناسه درخواست با نوع خرید مطابقت ندارد")
    order = await session.get(Order, order_id)
    if order is None:
        raise ZibalError("سفارش مرتبط با این درخواست یافت نشد")
    return order


async def _checkout_payment(session, checkout_key: str | None) -> Payment | None:
    record = await _checkout_record(session, checkout_key)
    if record is None:
        return None
    kind, payment_id = record
    if kind != "payment":
        raise ZibalError("شناسه درخواست با نوع شارژ مطابقت ندارد")
    payment = await session.get(Payment, payment_id)
    if payment is None:
        raise ZibalError("پرداخت مرتبط با این درخواست یافت نشد")
    return payment


def _check_order_context(order: Order, user: User, plan: Plan, renew_for_order_id: int | None) -> None:
    if (
        order.user_id != user.id
        or order.plan_id != plan.id
        or order.renew_for_order_id != renew_for_order_id
    ):
        raise ZibalError("شناسه درخواست با کاربر یا پلن مطابقت ندارد")


async def _remember_checkout(session, checkout_key: str | None, kind: str, record_id: int) -> None:
    if checkout_key is not None:
        # این مقدار فقط پس از flush و در همان transaction سفارش/پرداخت commit می‌شود.
        await set_setting(session, _CHECKOUT_PREFIX + checkout_key, f"{kind}:{record_id}")


async def _checkout_order_payment(session, order: Order, user: User, payment_type: str) -> Payment:
    """A checkout key must never turn an online order into a wallet order."""
    payment = (
        await session.execute(
            select(Payment)
            .where(
                Payment.order_id == order.id,
                Payment.user_id == user.id,
                Payment.type == payment_type,
            )
            .order_by(Payment.id.desc())
            .limit(1)
        )
    ).scalars().first()
    if payment is None or (payment_type == "wallet" and payment.status != "paid"):
        raise ZibalError("شناسه درخواست با روش پرداخت مطابقت ندارد")
    return payment


def _order_lock(order_id: int) -> asyncio.Lock:
    return _order_locks.setdefault(order_id, asyncio.Lock())


def _renewal_filter(order_id: int | None):
    return Order.renew_for_order_id.is_(None) if order_id is None else Order.renew_for_order_id == order_id


async def _existing_online_payment(
    session, user: User, plan: Plan, renew_for_order_id: int | None, include_terminal: bool = False
) -> Payment | None:
    order_statuses = _ORDER_STATUSES if include_terminal else ("pending", "paid")
    payment_statuses = _PAYMENT_STATUSES if include_terminal else ("pending", "paid")
    return (
        await session.execute(
            select(Payment)
            .join(Order, Payment.order_id == Order.id)
            .where(
                Order.user_id == user.id,
                Order.plan_id == plan.id,
                Order.status.in_(order_statuses),
                Payment.user_id == user.id,
                Payment.type == "online",
                Payment.status.in_(payment_statuses),
                _renewal_filter(renew_for_order_id),
            )
            .order_by(Payment.id.desc())
            .limit(1)
        )
    ).scalars().first()


async def _existing_wallet_order(
    session, user: User, plan: Plan, renew_for_order_id: int | None, include_terminal: bool = False
) -> Order | None:
    """Find the existing wallet order before creating another debit."""
    order_statuses = _ORDER_STATUSES if include_terminal else ("paid",)
    payment_statuses = _PAYMENT_STATUSES if include_terminal else ("paid",)
    return (
        await session.execute(
            select(Order)
            .join(Payment, Payment.order_id == Order.id)
            .where(
                Order.user_id == user.id,
                Order.plan_id == plan.id,
                Order.status.in_(order_statuses),
                Payment.user_id == user.id,
                Payment.type == "wallet",
                Payment.status.in_(payment_statuses),
                _renewal_filter(renew_for_order_id),
            )
            .order_by(Order.id.desc())
            .limit(1)
        )
    ).scalars().first()


async def _save_new_payment(
    session, payment: Payment, order: Order | None, gateway_args: dict, checkout_key: str | None = None
) -> Payment:
    """ابتدا pending را commit می‌کنیم تا click تکراری آن را ببیند؛ سپس یک request می‌زنیم."""
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        if checkout_key is not None:
            raise _CheckoutConflict from None
        raise
    try:
        gateway = await get_gateway(session)
        track_id = await gateway.request(**gateway_args)
    except ZibalError:
        payment.status = "failed"
        if order is not None and order.status == "pending":
            order.status = "canceled"
        await session.commit()
        raise
    except Exception:
        # خطای غیرمنتظره هم نباید pending بدون trackId برای retry کور باقی بماند.
        payment.status = "failed"
        if order is not None and order.status == "pending":
            order.status = "canceled"
        try:
            await session.commit()
        except Exception:
            await session.rollback()
        raise
    payment.track_id = track_id
    await session.commit()
    return payment


# ---------- درگاه ----------

async def get_gateway(session) -> ZibalGateway:
    merchant = await get_setting(session, "zibal_merchant") or "zibal"
    if (await get_setting(session, "zibal_test_mode", "0")) == "1":
        merchant = "zibal"  # سندباکس زیبال
    return ZibalGateway(merchant)


# ---------- کد تخفیف ----------


def _normalize_coupon(code: str | None) -> str | None:
    code = (code or "").strip().upper()
    return code or None


async def validate_coupon(session, code: str, price: int) -> tuple[bool, int, str]:
    """بررسی کد و محاسبهٔ تخفیف؛ مصرف کد در این تابع انجام نمی‌شود."""
    code = _normalize_coupon(code)
    if not code:
        return False, 0, "کد تخفیف خالی است"
    coupon = (
        await session.execute(select(Coupon).where(Coupon.code == code))
    ).scalar_one_or_none()
    if coupon is None:
        return False, 0, "کد تخفیف معتبر نیست"
    if not coupon.is_active:
        return False, 0, "این کد تخفیف غیرفعال شده است"
    if coupon.expires_at is not None and coupon.expires_at < now_utc():
        return False, 0, "این کد تخفیف منقضی شده است"
    if coupon.max_uses and int(coupon.used_count or 0) >= int(coupon.max_uses):
        return False, 0, "ظرفیت استفاده از این کد پر شده است"
    try:
        price = int(price)
    except (TypeError, ValueError):
        return False, 0, "مبلغ پلن نامعتبر است"
    if price < 0:
        return False, 0, "مبلغ پلن نامعتبر است"
    if coupon.percent > 0:
        discount = price * int(coupon.percent) // 100
    else:
        discount = min(int(coupon.fixed_amount or 0), price)
    discount = max(0, min(discount, price))
    if discount <= 0:
        return False, 0, "این کد تخفیف روی این پلن اثری ندارد"
    return True, discount, f"کد تخفیف معتبر است: {discount:,} تومان تخفیف"


async def final_price(session, plan: Plan, coupon_code: str | None) -> tuple[int, int]:
    """مبلغ نهایی را می‌سازد؛ کد ارائه‌شده اما نامعتبر هرگز با قیمت کامل خرید نمی‌شود."""
    if coupon_code and coupon_code.strip():
        ok, discount, message = await validate_coupon(session, coupon_code, plan.price)
        if not ok:
            raise ZibalError(message)
        return max(0, int(plan.price) - discount), discount
    return int(plan.price), 0


async def _consume_coupon(session, code: str | None) -> None:
    """یک استفاده را فقط زمانی ثبت می‌کند که پرداخت/خرید موفق قطعی شده باشد."""
    code = _normalize_coupon(code)
    if not code:
        return
    coupon = (
        await session.execute(
            select(Coupon).where(Coupon.code == code).with_for_update()
        )
    ).scalar_one_or_none()
    if coupon is not None:
        coupon.used_count = int(coupon.used_count or 0) + 1


# ---------- ساخت پرداخت ----------

async def create_online_order_payment(
    session,
    user: User,
    plan: Plan,
    renew_for_order_id: int | None = None,
    checkout_key: str | None = None,
    coupon_code: str | None = None,
) -> Payment:
    if user is None:
        raise ZibalError("کاربر یافت نشد")
    checkout_key = _validate_checkout_key(checkout_key)
    async with _payment_create_lock:
        if checkout_key is not None:
            existing_order = await _checkout_order(session, checkout_key)
            if existing_order is not None:
                _check_order_context(existing_order, user, plan, renew_for_order_id)
                return await _checkout_order_payment(session, existing_order, user, "online")
        existing = await _existing_online_payment(
            session, user, plan, renew_for_order_id, include_terminal=_legacy_checkout(checkout_key)
        )
        if existing is not None:
            if checkout_key is not None and existing.order_id is not None:
                # A new key can still be a retry of an older pending/paid
                # checkout. Bind it instead of creating a second request.
                await _remember_checkout(session, checkout_key, "order", existing.order_id)
                await session.commit()
            return existing

        amount, discount = await final_price(session, plan, coupon_code)
        if amount < 0:
            raise ZibalError("مبلغ پلن نامعتبر است")
        normalized_coupon = _normalize_coupon(coupon_code) if discount else None
        is_free = amount == 0
        paid_at = now_utc() if is_free else None
        order = Order(
            user_id=user.id,
            plan_id=plan.id,
            amount=amount,
            discount=discount,
            coupon_code=normalized_coupon,
            is_trial=bool(plan.is_trial),
            status="paid" if is_free else "pending",
            paid_at=paid_at,
            renew_for_order_id=renew_for_order_id,
        )
        session.add(order)
        await session.flush()
        await _remember_checkout(session, checkout_key, "order", order.id)
        payment = Payment(
            user_id=user.id,
            type="online",
            order_id=order.id,
            amount=amount,
            status="paid" if is_free else "pending",
            paid_at=paid_at,
        )
        session.add(payment)
        await session.flush()
        if is_free:
            # A 100% coupon (or a free plan) must not call the gateway with 0.
            await grant_referral_bonus(session, user, 0)
            await _consume_coupon(session, normalized_coupon)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                if checkout_key is None:
                    raise
                existing_order = await _checkout_order(session, checkout_key)
                if existing_order is None:
                    raise
                await session.refresh(user)
                await session.refresh(plan)
                _check_order_context(existing_order, user, plan, renew_for_order_id)
                return await _checkout_order_payment(session, existing_order, user, "online")
            return payment
        try:
            return await _save_new_payment(
                session,
                payment,
                order,
                {
                    "amount_toman": amount,
                    "callback_url": f"{settings.base_url}/payment/callback",
                    "order_id": order.id,
                    "description": f"خرید اشتراک - سفارش {order.id}",
                },
                checkout_key=checkout_key,
            )
        except _CheckoutConflict:
            # Another worker may have won the unique checkout-key insert.
            # Roll back this worker's uncommitted order/debit and return the
            # committed record instead of making a second gateway request.
            await session.rollback()
            if checkout_key is None:
                raise
            existing_order = await _checkout_order(session, checkout_key)
            if existing_order is None:
                raise
            await session.refresh(user)
            await session.refresh(plan)
            _check_order_context(existing_order, user, plan, renew_for_order_id)
            return await _checkout_order_payment(session, existing_order, user, "online")


async def create_topup_payment(
    session, user: User, amount: int, checkout_key: str | None = None
) -> Payment:
    if user is None:
        raise ZibalError("کاربر یافت نشد")
    checkout_key = _validate_checkout_key(checkout_key)
    # اعتبارسنجی قبل از ساخت رکورد و قبل از هر request به درگاه.
    from app.services.zibal import validate_amount_toman

    amount = validate_amount_toman(amount)
    async with _payment_create_lock:
        if checkout_key is not None:
            existing_checkout = await _checkout_payment(session, checkout_key)
            if existing_checkout is not None:
                if (
                    existing_checkout.user_id != user.id
                    or existing_checkout.type != "topup"
                    or int(existing_checkout.amount) != amount
                ):
                    raise ZibalError("شناسه درخواست با کاربر یا مبلغ شارژ مطابقت ندارد")
                # Replaying an existing request must not depend on a later
                # settings change; it still cannot create a new gateway request.
                return existing_checkout
        try:
            configured_minimum = int(str(await get_setting(session, "min_topup", "50000")).strip())
        except (TypeError, ValueError) as exc:
            raise ZibalError("تنظیم حداقل مبلغ شارژ کیف پول نامعتبر است") from exc
        # حداقل ۱۰۰۰ تومانی فرم تنظیمات فروشگاه حفظ می‌شود؛ حداقل ۱۰۰ تومانی
        # فقط محدودیت عمومی درگاه زیبال است و نباید به جای قاعده فروشگاه استفاده شود.
        configured_minimum = max(1000, configured_minimum)
        if amount < configured_minimum:
            raise ZibalError(f"حداقل مبلغ شارژ {configured_minimum:,} تومان است.")
        topup_statuses = _PAYMENT_STATUSES if _legacy_checkout(checkout_key) else ("pending",)
        existing = (
            await session.execute(
                select(Payment)
                .where(
                    Payment.user_id == user.id,
                    Payment.type == "topup",
                    Payment.amount == amount,
                    Payment.status.in_(topup_statuses),
                )
                .order_by(Payment.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing is not None:
            if checkout_key is not None:
                await _remember_checkout(session, checkout_key, "payment", existing.id)
                await session.commit()
            return existing
        payment = Payment(user_id=user.id, type="topup", amount=amount, status="pending")
        session.add(payment)
        await session.flush()
        await _remember_checkout(session, checkout_key, "payment", payment.id)
        try:
            return await _save_new_payment(
                session,
                payment,
                None,
                {
                    "amount_toman": amount,
                    "callback_url": f"{settings.base_url}/payment/callback",
                    "order_id": f"topup-{payment.id}",
                    "description": "شارژ کیف پول",
                },
                checkout_key=checkout_key,
            )
        except _CheckoutConflict:
            await session.rollback()
            if checkout_key is None:
                raise
            existing_checkout = await _checkout_payment(session, checkout_key)
            if existing_checkout is None:
                raise
            await session.refresh(user)
            if (
                existing_checkout.user_id != user.id
                or existing_checkout.type != "topup"
                or int(existing_checkout.amount) != amount
            ):
                raise ZibalError("شناسه درخواست با کاربر یا مبلغ شارژ مطابقت ندارد")
            return existing_checkout


# ---------- تایید پرداخت ----------

def _expected_gateway_order_id(payment: Payment) -> str | None:
    if payment.type == "topup":
        return f"topup-{payment.id}"
    return str(payment.order_id) if payment.order_id is not None else None


def _verify_match(payment: Payment, result: dict) -> tuple[bool, str]:
    """مبلغ و correlation کال‌بک را با رکورد محلی مقایسه می‌کند."""
    try:
        returned_amount = int(result.get("amount"))
    except (TypeError, ValueError):
        return False, "مبلغ تاییدشده از درگاه دریافت نشد"
    if returned_amount != int(payment.amount) * 10:
        return False, "مبلغ پرداخت با سفارش محلی مطابقت ندارد"
    expected_order = _expected_gateway_order_id(payment)
    returned_order = result.get("orderId")
    if returned_order is not None and expected_order is not None and str(returned_order) != expected_order:
        return False, "شناسه سفارش در پاسخ درگاه مطابقت ندارد"
    returned_track = result.get("trackId")
    if returned_track is not None:
        try:
            if int(returned_track) != int(payment.track_id):
                return False, "شناسه تراکنش در پاسخ درگاه مطابقت ندارد"
        except (TypeError, ValueError):
            return False, "شناسه تراکنش در پاسخ درگاه نامعتبر است"
    status = result.get("status")
    if status is not None:
        try:
            if int(status) != 1:
                return False, "پرداخت هنوز تایید نهایی نشده است"
        except (TypeError, ValueError):
            return False, "وضعیت پرداخت از درگاه نامعتبر است"
    return True, ""


async def _mark_failed_payment(session, payment: Payment, gateway_status=None) -> None:
    if payment.status == "paid":
        return
    payment.status = "canceled" if gateway_status == 3 else "failed"
    if payment.order_id is not None:
        order = await session.get(Order, payment.order_id)
        if order is not None and order.status == "pending":
            order.status = "canceled"
    await session.commit()


async def verify_payment(session, track_id: int | str) -> dict:
    """تایید authoritative و credit اتمی؛ تکرار callback باعث credit دوگانه نمی‌شود."""
    try:
        track_id = int(track_id)
    except (TypeError, ValueError):
        return {"ok": False, "code": "not_found", "message": "شناسه پرداخت نامعتبر است"}
    payment = (
        await session.execute(select(Payment).where(Payment.track_id == track_id))
    ).scalar_one_or_none()
    if payment is None:
        return {"ok": False, "code": "not_found", "message": "پرداخت با این شناسه یافت نشد"}
    if payment.status == "paid":
        return {"ok": True, "already": True, "payment": payment, "message": "این پرداخت قبلا تایید شده است"}
    if payment.status in ("failed", "canceled", "expired"):
        return {"ok": False, "code": payment.status, "message": "این پرداخت ناموفق یا منقضی شده است", "payment": payment}

    user = await session.get(User, payment.user_id)
    order = await session.get(Order, payment.order_id) if payment.order_id is not None else None
    if user is None or (payment.type != "topup" and order is None):
        return {"ok": False, "code": "invalid_local_payment", "message": "رکورد پرداخت ناقص است"}
    if payment.type != "topup" and int(order.amount) != int(payment.amount):
        return {"ok": False, "code": "amount_mismatch", "message": "مبلغ پرداخت و سفارش مطابقت ندارد"}

    gateway = await get_gateway(session)
    res = await gateway.verify(track_id)
    # اگر verify بعد از موفقیت اما قبل از commit محلی تکرار شود، 201 برمی‌گردد.
    # با inquiry مبلغ/orderId را دوباره authoritative می‌خوانیم.
    if res.get("result") == 201:
        res = await gateway.inquiry(track_id)
    if res.get("result") != 100:
        gateway_status = res.get("status")
        try:
            gateway_status = int(gateway_status) if gateway_status is not None else None
        except (TypeError, ValueError):
            gateway_status = None
        if res.get("result") in (202, 203) or gateway_status in (3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 15, 16, 18, -2):
            await _mark_failed_payment(session, payment, gateway_status)
        return {
            "ok": False,
            "code": "unverified",
            "message": res.get("message") or "پرداخت ناموفق بود",
            "payment": payment,
            "gateway_status": gateway_status,
        }

    matches, message = _verify_match(payment, res)
    if not matches:
        # مبلغ/correlation نادرست هرگز credit نمی‌شود و برای بررسی دستی failed می‌ماند.
        await _mark_failed_payment(session, payment)
        return {"ok": False, "code": "verification_mismatch", "message": message, "payment": payment}

    paid_at = now_utc()
    payment_id = payment.id
    # تنها یک transaction می‌تواند pending -> paid را claim کند؛ credit و order در همان transaction.
    claimed = await session.execute(
        update(Payment)
        .where(Payment.id == payment_id, Payment.status == "pending")
        .values(status="paid", paid_at=paid_at)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        await session.rollback()
        fresh = await session.get(Payment, payment_id)
        if fresh is not None and fresh.status == "paid":
            return {"ok": True, "already": True, "payment": fresh, "message": "این پرداخت قبلا پردازش شده است"}
        return {"ok": False, "code": "payment_claim_failed", "message": "وضعیت پرداخت تغییر کرده است", "payment": fresh}

    payment.status = "paid"
    payment.paid_at = paid_at
    if payment.type == "topup":
        await session.execute(
            update(User)
            .where(User.id == user.id)
            .values(balance=User.balance + int(payment.amount))
            .execution_options(synchronize_session=False)
        )
        await session.refresh(user)
    else:
        order.status = "paid"
        order.paid_at = paid_at
        await grant_referral_bonus(session, user, int(order.amount))
        await _consume_coupon(session, order.coupon_code)
    await session.commit()
    await session.refresh(payment)
    return {"ok": True, "payment": payment, "message": "پرداخت با موفقیت تایید شد"}


async def grant_referral_bonus(session, user: User, amount: int) -> None:
    """پورسانت معرف فقط روی اولین خرید و با claim اتمی داده می‌شود."""
    if user.first_purchase_at is not None:
        return
    first_purchase_at = now_utc()
    claimed = await session.execute(
        update(User)
        .where(User.id == user.id, User.first_purchase_at.is_(None))
        .values(first_purchase_at=first_purchase_at)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        return
    user.first_purchase_at = first_purchase_at
    if not user.referred_by_id:
        return
    referrer = await session.get(User, user.referred_by_id)
    if referrer is None or referrer.is_banned:
        return
    try:
        percent = int(await get_setting(session, "referral_percent", "10") or "0")
    except ValueError:
        percent = 0
    bonus = int(amount) * percent // 100
    if bonus <= 0:
        return
    await session.execute(
        update(User)
        .where(User.id == referrer.id)
        .values(balance=User.balance + bonus)
        .execution_options(synchronize_session=False)
    )
    await session.refresh(referrer)
    from app.bot.runner import get_bot

    bot = get_bot()
    if bot:
        try:
            await bot.send_message(
                referrer.id,
                f"🎁 <b>{bonus:,} تومان</b> پورسانت معرفی به حساب شما اضافه شد.",
            )
        except Exception:
            pass


# ---------- پرداخت با کیف پول ----------

async def buy_with_wallet(
    session,
    user: User,
    plan: Plan,
    renew_for_order_id: int | None = None,
    checkout_key: str | None = None,
    coupon_code: str | None = None,
) -> Order:
    if user is None:
        raise NotEnoughBalance("کاربر یافت نشد")
    checkout_key = _validate_checkout_key(checkout_key)
    price = int(plan.price)
    if price < 0:
        raise NotEnoughBalance("مبلغ پلن نامعتبر است")
    async with _wallet_purchase_lock:
        if checkout_key is not None:
            existing_checkout = await _checkout_order(session, checkout_key)
            if existing_checkout is not None:
                _check_order_context(existing_checkout, user, plan, renew_for_order_id)
                await _checkout_order_payment(session, existing_checkout, user, "wallet")
                return existing_checkout
        existing = await _existing_wallet_order(
            session, user, plan, renew_for_order_id, include_terminal=_legacy_checkout(checkout_key)
        )
        if existing is not None:
            if checkout_key is not None:
                await _remember_checkout(session, checkout_key, "order", existing.id)
                await session.commit()
            return existing
        price, discount = await final_price(session, plan, coupon_code)
        if price < 0:
            raise NotEnoughBalance("مبلغ پلن نامعتبر است")
        normalized_coupon = _normalize_coupon(coupon_code) if discount else None
        if user.balance < price:
            raise NotEnoughBalance(f"موجودی کیف پول شما {user.balance:,} تومان است")
        # شرط balance >= price در خود UPDATE؛ از overspend در requests هم‌زمان جلوگیری می‌کند.
        updated = await session.execute(
            update(User)
            .where(User.id == user.id, User.balance >= price)
            .values(balance=User.balance - price)
            .execution_options(synchronize_session=False)
        )
        if updated.rowcount != 1:
            await session.rollback()
            raise NotEnoughBalance("موجودی کیف پول کافی نیست")
        await session.refresh(user)
        paid_at = now_utc()
        order = Order(
            user_id=user.id,
            plan_id=plan.id,
            amount=price,
            discount=discount,
            coupon_code=normalized_coupon,
            is_trial=bool(plan.is_trial),
            status="paid",
            paid_at=paid_at,
            renew_for_order_id=renew_for_order_id,
        )
        session.add(order)
        await session.flush()
        await _remember_checkout(session, checkout_key, "order", order.id)
        payment = Payment(user_id=user.id, type="wallet", order_id=order.id, amount=price, status="paid", paid_at=paid_at)
        session.add(payment)
        await grant_referral_bonus(session, user, price)
        await _consume_coupon(session, normalized_coupon)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            if checkout_key is None:
                raise
            existing_checkout = await _checkout_order(session, checkout_key)
            if existing_checkout is None:
                raise
            await session.refresh(user)
            await session.refresh(plan)
            _check_order_context(existing_checkout, user, plan, renew_for_order_id)
            await _checkout_order_payment(session, existing_checkout, user, "wallet")
            return existing_checkout
        return order


# ---------- فعال‌سازی (ساخت کانفیگ روی 3x-ui) ----------

async def _load_plan_with_server(session, plan_id: int) -> Plan:
    plan = (
        await session.execute(select(Plan).where(Plan.id == plan_id).options(selectinload(Plan.server)))
    ).scalar_one()
    return plan


async def _plan_targets(session, plan: Plan) -> list[tuple[Server, int]]:
    """تمام اینباندهای فعال پلن را برمی‌گرداند؛ ترکیب قدیمی پلن fallback است."""
    rows = (
        await session.execute(
            select(Server, PlanTarget.inbound_id)
            .join(PlanTarget, PlanTarget.server_id == Server.id)
            .where(PlanTarget.plan_id == plan.id, Server.is_active == True)  # noqa: E712
            .order_by(PlanTarget.sort_order, PlanTarget.id)
        )
    ).all()
    targets: list[tuple[Server, int]] = []
    seen: set[tuple[int, int]] = set()
    for server, inbound_id in rows:
        key = (int(server.id), int(inbound_id))
        if key not in seen:
            targets.append((server, int(inbound_id)))
            seen.add(key)
    if targets:
        return targets
    if plan.server is not None and plan.server.is_active:
        return [(plan.server, int(plan.inbound_id))]
    return []


async def _resolve_order_target(session, order: Order, plan: Plan) -> tuple[Server, int]:
    """سرور/اینباندی که این سفارش واقعاً روی آن ساخته شده است."""
    if order.server_id is not None:
        server = await session.get(Server, order.server_id)
        if server is not None:
            return server, int(order.inbound_id if order.inbound_id is not None else plan.inbound_id)
    if plan.server is None:
        raise XUIError("سرور پلن یافت نشد")
    return plan.server, int(plan.inbound_id)


def _order_expiry_ms(plan: Plan) -> int:
    if plan.duration_hours:
        return now_ms() + int(plan.duration_hours) * 3600000
    return now_ms() + int(plan.duration_days) * 86400000


async def _least_loaded_targets(session, targets: list[tuple[Server, int]]) -> list[tuple[Server, int]]:
    """تارگت‌ها را بر اساس تعداد کلاینت هر اینباند، کم‌بارترین اول مرتب می‌کند."""
    del session  # تارگت‌ها از قبل از دیتابیس خوانده شده‌اند؛ signature برای سازگاری نگه داشته شد.
    loads: dict[int, dict[int, int]] = {}
    for server, _ in targets:
        if server.id in loads:
            continue
        panel = None
        try:
            panel = open_panel(server)
            inbounds = await panel.get_inbounds()
            loads[server.id] = {
                int(item.get("id") or 0): len(_clients_of(item)) for item in inbounds
            }
        except Exception as exc:
            # یک پنل از کار افتاده نباید مانع تلاش روی سایر سرورها شود.
            log.warning("could not read loads from panel %s: %s", server.id, exc)
            loads[server.id] = {}
        finally:
            if panel is not None:
                try:
                    await panel.close()
                except Exception:
                    log.debug("could not close load-check panel", exc_info=True)
    return sorted(
        targets,
        key=lambda target: loads.get(target[0].id, {}).get(int(target[1]), 1 << 30),
    )


async def _create_client_on(
    server: Server, inbound_id: int, plan: Plan, order: Order
) -> tuple[dict, dict, str, int, str]:
    """ساخت کلاینت روی یک تارگت مشخص و بستن نشست پنل."""
    panel = open_panel(server)
    try:
        inbounds = await panel.get_inbounds()
        inbound = next(
            (item for item in inbounds if int(item.get("id") or 0) == int(inbound_id)), None
        )
        if inbound is None:
            raise XUIError(f"اینباند شماره {inbound_id} روی سرور «{server.name}» یافت نشد")
        email = f"tg{order.user_id}o{order.id}"
        sub_id = new_sub_id()
        total_bytes = int(plan.traffic_gb) * 1024**3 if int(plan.traffic_gb) > 0 else 0
        expiry_ms = _order_expiry_ms(plan)
        client = make_client(
            inbound,
            email=email,
            total_bytes=total_bytes,
            expiry_ms=expiry_ms,
            limit_ip=int(plan.limit_ip or 0),
            tg_id=order.user_id,
            sub_id=sub_id,
        )
        await panel.add_client(int(inbound_id), client)
        return client, inbound, sub_id, expiry_ms, email
    finally:
        await panel.close()


async def provision_order(session, order: Order) -> dict:
    """ساخت کلاینت روی کم‌بارترین تارگت و failover به تارگت‌های بعدی."""
    plan = await _load_plan_with_server(session, order.plan_id)
    targets = await _plan_targets(session, plan)
    if not targets:
        raise XUIError("هیچ سرور/اینباند فعالی برای این پلن ثبت نشده است")
    if plan.auto_pick and len(targets) > 1:
        targets = await _least_loaded_targets(session, targets)

    last_error: Exception | None = None
    created = None
    chosen: tuple[Server, int] | None = None
    for server, inbound_id in targets:
        try:
            created = await _create_client_on(server, inbound_id, plan, order)
            chosen = (server, inbound_id)
            break
        except Exception as exc:
            last_error = exc
            log.warning("provisioning failed on server %s inbound %s: %s", server.id, inbound_id, exc)
    if chosen is None or created is None:
        raise XUIError(f"هیچ‌کدام از سرورهای این پلن پاسخ ندادند: {last_error}")

    client, inbound, sub_id, expiry_ms, email = created
    server, inbound_id_used = chosen
    order.remark = email
    order.client_uuid = client["id"]
    order.sub_id = sub_id
    order.server_id = server.id
    order.inbound_id = inbound_id_used
    order.status = "delivered"
    order.expires_at = ms_to_utc_naive(expiry_ms)

    server_host = server.public_address or (server.base_url.split("//")[-1].split("/")[0].split(":")[0])
    links = build_links(inbound, client, server_host)
    sub_link = build_sub_link(server.sub_base_url, sub_id)
    return {
        "links": links,
        "sub_link": sub_link,
        "client": client,
        "inbound": inbound,
        "server": server,
    }


async def extend_subscription(session, order: Order) -> dict:
    """تمدید یک اشتراک موجود: تمدید زمان و افزودن حجم روی همان کلاینت پنل."""
    plan = await _load_plan_with_server(session, order.plan_id)
    server, inbound_id = await _resolve_order_target(session, order, plan)
    panel = open_panel(server)
    try:
        inbounds = await panel.get_inbounds()
        inbound = next((i for i in inbounds if int(i.get("id") or 0) == int(inbound_id)), None)
        if inbound is None:
            raise XUIError(f"اینباند شماره {inbound_id} روی سرور «{server.name}» یافت نشد")

        clients = _clients_of(inbound)
        client = next(
            (c for c in clients if c.get("id") == order.client_uuid or c.get("email") == order.remark),
            None,
        )
        if client is None:
            raise XUIError("اشتراک قبلی روی پنل یافت نشد؛ لطفا یک خرید جدید انجام دهید")

        now = now_ms()
        base = max(int(client.get("expiryTime") or 0), now)
        if plan.duration_hours:
            new_expiry = now + int(plan.duration_hours) * 3600000
        else:
            new_expiry = base + int(plan.duration_days) * 86400000
        extra_bytes = int(plan.traffic_gb) * 1024**3 if int(plan.traffic_gb) > 0 else 0
        client["expiryTime"] = new_expiry
        if extra_bytes:
            client["totalGB"] = int(client.get("totalGB") or 0) + extra_bytes
        client["enable"] = True
        await panel.update_client(int(inbound_id), client)
    finally:
        await panel.close()

    order.expires_at = ms_to_utc_naive(new_expiry)
    order.status = "delivered"

    server_host = server.public_address or (server.base_url.split("//")[-1].split("/")[0].split(":")[0])
    links = build_links(inbound, client, server_host)
    sub_link = build_sub_link(server.sub_base_url, order.sub_id)
    return {"links": links, "sub_link": sub_link, "client": client, "inbound": inbound, "server": server, "renewed": True}


async def fulfill_wallet_renewal(session, original: Order, renewal: Order) -> dict | None:
    """تمدید wallet را سریال می‌کند؛ retry پس از تحویل، تمدید مجدد نمی‌سازد."""
    async with _order_lock(original.id):
        await session.refresh(original)
        await session.refresh(renewal)
        if renewal.status in ("delivered", "delivered_disabled", "disabled"):
            return None
        if renewal.status != "paid":
            # failed/canceled renewals are not automatic retry candidates.
            return None
        try:
            result = await extend_subscription(session, original)
        except XUIError:
            # Do not leave a paid renewal eligible for an automatic panel
            # retry after a partial/failed external update.
            renewal.status = "failed"
            await session.commit()
            raise
        renewal.status = "delivered"
        await session.commit()
        return result


def _clients_of(inbound: dict) -> list[dict]:
    import json as _json

    try:
        settings = _json.loads(inbound.get("settings") or "{}")
        return settings.get("clients") or []
    except (TypeError, ValueError):
        return []


# ---------- ارسال پیام به کاربر ----------

async def send_to_user(chat_id: int, text: str) -> bool:
    from app.bot.runner import get_bot

    bot = get_bot()
    if bot is None:
        log.info("BOT disabled - message not sent to %s: %s", chat_id, text[:80])
        return False
    try:
        await bot.send_message(chat_id, text, disable_web_page_preview=True)
        return True
    except Exception as e:
        log.warning("send to %s failed: %s", chat_id, e)
        return False


# ---------- اجرای کامل پس از پرداخت موفق ----------

async def _fulfill_paid_payment_unlocked(session, payment: Payment) -> str | None:
    """فعال‌سازی/تمدید اشتراک یا شارژ کیف پول پس از تایید پرداخت. خطا را برمی‌گرداند (یا None)."""
    user = await session.get(User, payment.user_id)

    if payment.type == "topup":
        await send_to_user(user.id, f"✅ کیف پول شما به مبلغ <b>{payment.amount:,} تومان</b> شارژ شد.")
        return None

    order = await session.get(Order, payment.order_id)
    if order is None:
        return "سفارش مرتبط با این پرداخت یافت نشد"
    if order.status in ("delivered", "delivered_disabled", "disabled"):
        return None
    if order.status != "paid":
        return "سفارش برای فعال‌سازی مجدد آماده نیست؛ پشتیبانی بررسی کند"
    if user is None:
        return "کاربر مرتبط با پرداخت یافت نشد"

    try:
        if order.renew_for_order_id:
            original = await session.get(Order, order.renew_for_order_id)
            if original is None:
                return "اشتراک اصلی برای تمدید یافت نشد"
            result = await extend_subscription(session, original)
            order.status = "delivered"
            await send_to_user(
                user.id,
                _renew_done_text(original, plan=await _load_plan_with_server(session, order.plan_id), result=result),
            )
        else:
            result = await provision_order(session, order)
            plan = await _load_plan_with_server(session, order.plan_id)
            await send_to_user(user.id, _delivery_text(order, plan, result))
        await session.commit()
        return None
    except XUIError as e:
        order.status = "failed"
        await session.commit()
        log.error("provision failed for order %s: %s", order.id, e)
        await send_to_user(
            user.id,
            "⚠️ پرداخت شما ثبت شد اما فعال‌سازی اشتراک با خطا مواجه شد.\n"
            "پشتیبانی به‌زودی رسیدگی می‌کند. خطا: " + str(e),
        )
        return str(e)


async def _fulfill_new_order_unlocked(session, order: Order) -> str | None:
    """فعال‌سازی یک سفارش پرداخت‌شده (مثلا خرید با کیف پول) و ارسال کانفیگ."""
    if order.status in ("delivered", "delivered_disabled", "disabled"):
        return None
    if order.status != "paid":
        return "سفارش پرداخت‌شده نیست"
    try:
        result = await provision_order(session, order)
        plan = await _load_plan_with_server(session, order.plan_id)
        await send_to_user(order.user_id, _delivery_text(order, plan, result))
        await session.commit()
        return None
    except XUIError as e:
        order.status = "failed"
        await session.commit()
        log.error("provision failed for order %s: %s", order.id, e)
        return str(e)


async def fulfill_paid_payment(session, payment: Payment) -> str | None:
    """Serialize fulfillment by the subscription being changed.

    A renewal has its own order row, but both online and wallet renewals must
    use the original order's lock; otherwise two callbacks can extend the same
    panel client concurrently.
    """
    if payment.type == "topup":
        return await _fulfill_paid_payment_unlocked(session, payment)
    order = await session.get(Order, payment.order_id)
    if order is None:
        return "سفارش مرتبط با این پرداخت یافت نشد"
    lock_order = order
    if order.renew_for_order_id is not None:
        original = await session.get(Order, order.renew_for_order_id)
        if original is not None:
            lock_order = original
    async with _order_lock(lock_order.id):
        await session.refresh(order)
        if lock_order.id != order.id:
            await session.refresh(lock_order)
        return await _fulfill_paid_payment_unlocked(session, payment)


async def fulfill_new_order(session, order: Order) -> str | None:
    async with _order_lock(order.id):
        await session.refresh(order)
        return await _fulfill_new_order_unlocked(session, order)


# ---------- متن پیام‌ها ----------

def _delivery_text(order: Order, plan: Plan, result: dict) -> str:
    import html as _html

    parts = [
        "✅ <b>اشتراک شما با موفقیت فعال شد!</b>",
        "",
        f"📦 پلن: <b>{_html.escape(plan.name)}</b>",
        f"📊 حجم: <b>{plan.traffic_gb if plan.traffic_gb > 0 else 'نامحدود'}</b>"
        + (f" گیگابایت" if plan.traffic_gb > 0 else ""),
        f"📅 اعتبار تا: <b>{order.expires_at.strftime('%Y-%m-%d %H:%M')}</b> (تهران)",
        f"🔐 محدودیت دستگاه: <b>{plan.limit_ip if plan.limit_ip > 0 else 'نامحدود'}</b>",
        "",
    ]
    if result.get("sub_link"):
        parts += [
            "🔗 <b>لینک اشتراک (به‌روزرسانی خودکار):</b>",
            f"<code>{_html.escape(result['sub_link'])}</code>",
            "",
        ]
    if result.get("links"):
        parts.append("⚙️ <b>کانفیگ‌ها:</b>")
        for link in result["links"]:
            parts.append(f"<code>{_html.escape(link)}</code>")
        parts.append("")
    parts.append(
        "📌 نحوه استفاده: در اپلیکیشن (v2rayNG / Streisand / Nekobox / Hiddify) از منوی +، گزینه «Import from clipboard» را بزنید یا لینک اشتراک را اضافه کنید."
    )
    return "\n".join(parts)


def _renew_done_text(original: Order, plan: Plan, result: dict) -> str:
    import html as _html

    parts = [
        "♻️ <b>اشتراک شما تمدید شد!</b>",
        "",
        f"📦 پلن: <b>{_html.escape(plan.name)}</b>",
        f"📅 اعتبار جدید تا: <b>{original.expires_at.strftime('%Y-%m-%d %H:%M')}</b> (تهران)",
    ]
    if result.get("sub_link"):
        parts += ["", "🔗 لینک اشتراک شما تغییری نکرده است:", f"<code>{_html.escape(result['sub_link'])}</code>"]
    return "\n".join(parts)


# ---------- ابزارهای پنل مدیریت ----------

async def order_configs_live(session, order: Order) -> dict:
    """دریافت کانفیگ‌های زنده سفارش از پنل (برای ارسال مجدد و نمایش)."""
    plan = await _load_plan_with_server(session, order.plan_id)
    server, inbound_id = await _resolve_order_target(session, order, plan)
    panel = open_panel(server)
    try:
        inbounds = await panel.get_inbounds()
        inbound = next((i for i in inbounds if int(i.get("id") or 0) == int(inbound_id)), None)
        if inbound is None:
            raise XUIError(f"اینباند {inbound_id} یافت نشد")
        clients = _clients_of(inbound)
        client = next(
            (c for c in clients if c.get("id") == order.client_uuid or c.get("email") == order.remark),
            None,
        )
        if client is None:
            raise XUIError("کلاینت روی پنل یافت نشد (حذف شده است)")
        server_host = server.public_address or (server.base_url.split("//")[-1].split("/")[0].split(":")[0])
        links = build_links(inbound, client, server_host)
        sub_link = build_sub_link(server.sub_base_url, order.sub_id)
        traffic = None
        try:
            traffic = await panel.get_client_traffic(order.remark or "")
        except XUIError:
            pass
        return {"links": links, "sub_link": sub_link, "client": client, "traffic": traffic, "plan": plan, "server": server}
    finally:
        await panel.close()


async def admin_toggle_client(session, order: Order, enable: bool) -> None:
    plan = await _load_plan_with_server(session, order.plan_id)
    server, inbound_id = await _resolve_order_target(session, order, plan)
    panel = open_panel(server)
    try:
        inbounds = await panel.get_inbounds()
        inbound = next((i for i in inbounds if int(i.get("id") or 0) == int(inbound_id)), None)
        if inbound is None:
            raise XUIError(f"اینباند {inbound_id} یافت نشد")
        client = next(
            (c for c in _clients_of(inbound) if c.get("id") == order.client_uuid or c.get("email") == order.remark),
            None,
        )
        if client is None:
            raise XUIError("کلاینت روی پنل یافت نشد")
        client["enable"] = enable
        await panel.update_client(int(inbound_id), client)
    finally:
        await panel.close()


async def admin_reset_traffic(session, order: Order) -> None:
    plan = await _load_plan_with_server(session, order.plan_id)
    server, inbound_id = await _resolve_order_target(session, order, plan)
    panel = open_panel(server)
    try:
        await panel.reset_traffic(int(inbound_id), order.remark or "")
    finally:
        await panel.close()


async def admin_delete_client(session, order: Order) -> None:
    plan = await _load_plan_with_server(session, order.plan_id)
    server, inbound_id = await _resolve_order_target(session, order, plan)
    panel = open_panel(server)
    try:
        if order.client_uuid:
            try:
                await panel.delete_client(int(inbound_id), order.client_uuid, email=order.remark)
            except XUIError as e:
                if "not exist" not in str(e).lower():
                    raise
    finally:
        await panel.close()
