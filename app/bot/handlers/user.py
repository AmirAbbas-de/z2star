"""هندلرهای سمت کاربر بات."""
from __future__ import annotations

import hashlib
import logging
import secrets

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import keyboards, texts
from app.config import settings
from app.database import get_session
from app.models import Order, Payment, Plan, User, get_setting
from app.services import payments as svc
from app.services.xui import XUIError
from app.services.zibal import ZibalError, payment_page_url
from app.services.welcome import appearance_settings, read_welcome_image, remember_file_id

log = logging.getLogger(__name__)
router = Router(name="user")


class TopupStates(StatesGroup):
    waiting_amount = State()


class SupportStates(StatesGroup):
    waiting_message = State()


async def _answer_safely(cb: CallbackQuery, text: str | None = None, show_alert: bool = False) -> None:
    """پاسخ callback را بدون نادیده گرفتن خطای Telegram ثبت می‌کند."""
    try:
        await cb.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest as exc:
        # middleware قبلا پاسخ داده یا callback منقضی شده است؛ پیام جایگزین همچنان ارسال می‌شود.
        log.debug("callback answer skipped: %s", exc.__class__.__name__)


async def _send_fallback(cb: CallbackQuery, text: str, kb=None, reply_markup=None) -> None:
    keyboard = reply_markup if reply_markup is not None else kb
    if cb.message is not None and isinstance(cb.message, Message):
        await cb.message.answer(text, reply_markup=keyboard)
        return
    from app.bot.runner import get_bot

    bot = get_bot()
    if bot is None:
        raise RuntimeError("بات تلگرام در دسترس نیست")
    await bot.send_message(cb.from_user.id, text, reply_markup=keyboard)


async def _respond(cb: CallbackQuery, text: str, kb=None, reply_markup=None) -> None:
    """ارسال پیام جایگزین و پاسخ دادن به callback با یک نقطه‌ی واحد."""
    await _answer_safely(cb)
    await _send_fallback(cb, text, kb, reply_markup=reply_markup)


async def _safe_edit(cb: CallbackQuery, text: str, kb=None) -> None:
    """ویرایش ناهم‌زمان پیام؛ در صورت نامعتبر بودن، پیام جدید ارسال می‌شود."""
    await _answer_safely(cb)
    if cb.message is None or not isinstance(cb.message, Message):
        await _send_fallback(cb, text, kb)
        return
    try:
        if kb is None:
            await cb.message.edit_text(text)
        else:
            await cb.message.edit_text(text, reply_markup=kb)
        return
    except TelegramBadRequest as exc:
        if "not modified" in str(exc).lower():
            return
        log.info("callback edit failed; sending a new message: %s", exc.__class__.__name__)
    await _send_fallback(cb, text, kb)


def _positive_int(raw: str) -> int | None:
    if not isinstance(raw, str) or not raw.isdigit():
        return None
    try:
        value = int(raw)
    except ValueError:
        # Python limits extremely long integer strings; treat them as invalid
        # callback input rather than letting a malformed button crash a handler.
        return None
    return value if value > 0 else None


def _callback_int(cb: CallbackQuery, prefix: str) -> int | None:
    """پارس امن callback_data؛ ورودی جعلی هرگز exception خاموش تولید نمی‌کند."""
    try:
        if not cb.data.startswith(prefix):
            return None
        return _positive_int(cb.data[len(prefix) :])
    except (AttributeError, TypeError):
        return None


def _legacy_checkout_key(user_id: int, message_id: int, data: str) -> str:
    raw = f"{user_id}:{message_id}:{data}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"legacy-{digest}"


def _callback_checkout_key(cb: CallbackQuery, supplied_key: str | None = None) -> str:
    """Return a stable idempotency key, including for pre-token callbacks.

    Telegram repeats the same callback on the same message.  A hash of the
    user, message and callback data gives legacy buttons a persistent key
    without changing their callback_data format.  New keyboards already carry
    a random key; that key is never replaced on a replay.
    """
    if supplied_key is not None:
        return supplied_key
    message = getattr(cb, "message", None)
    try:
        message_id = int(getattr(message, "message_id", 0) or 0)
    except (TypeError, ValueError):
        message_id = 0
    user_id = getattr(getattr(cb, "from_user", None), "id", 0)
    return _legacy_checkout_key(user_id, message_id, getattr(cb, "data", ""))


def _active_plans_query():
    """فقط پلن‌های فعال روی سرور فعال؛ از خرید پلن بدون اینباند جلوگیری می‌کند."""
    from app.models import Server

    return select(Plan).join(Server, Plan.server_id == Server.id).where(
        Plan.is_active == True,  # noqa: E712
        Server.is_active == True,  # noqa: E712
    )


# ---------------- start ----------------

async def _send_welcome(message: Message, bot: Bot) -> None:
    """ارسال photo با fallback متن؛ هیچ خطای تصویر کاربر را از منو محروم نمی‌کند."""
    async with get_session() as session:
        shop = await get_setting(session, "shop_name", texts.DEFAULT_SHOP)
        appearance = await appearance_settings(session)
    text = texts.welcome(shop, appearance["message"])
    if len(text) > 1000:
        await message.answer(text, reply_markup=keyboards.main_menu())
        return
    if appearance["enabled"] and appearance["image"]:
        asset = read_welcome_image(appearance["image"])
        candidates = []
        if appearance["file_id"]:
            candidates.append(("file_id", appearance["file_id"]))
        if asset is not None:
            data, media_type = asset
            extension = ".jpg" if media_type == "image/jpeg" else ".png"
            # اگر file_id ذخیره شده معتبر نباشد، در تلاش دوم از فایل محلی استفاده می‌شود.
            candidates.append(("local", BufferedInputFile(data, filename=f"welcome{extension}")))
        for source, candidate in candidates:
            try:
                sent = await bot.send_photo(
                    message.chat.id,
                    photo=candidate,
                    caption=text,
                    reply_markup=keyboards.main_menu(),
                )
            except Exception as exc:
                log.info("welcome photo fallback: %s", exc.__class__.__name__)
                continue
            # file_id متعلق به بات و تصویر فعلی است. اگر فایل محلی fallback شد،
            # file_id قدیمی را نیز با شناسه جدید به‌روز می‌کنیم.
            if source == "local" or not appearance["file_id"]:
                photos = getattr(sent, "photo", None)
                file_id = photos[-1].file_id if photos else ""
                if file_id:
                    try:
                        async with get_session() as session:
                            current_path = await get_setting(session, "welcome_image_path", "")
                            if current_path == appearance["image"]:
                                await remember_file_id(session, file_id)
                    except Exception:
                        # ارسال عکس موفق است؛ خطای ذخیره file_id نباید کاربر را
                        # دوباره به متن بفرستد یا عکس دوم بسازد.
                        log.exception("could not persist welcome file_id")
            return
    await message.answer(text, reply_markup=keyboards.main_menu())


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext, bot: Bot):
    await state.clear()
    payload = (command.args or "").strip()
    async with get_session() as session:
        user = await session.get(User, message.from_user.id)
        if user is not None and payload.startswith("ref_"):
            code = payload[4:]
            if not user.referred_by_id:
                referrer = (
                    await session.execute(select(User).where(User.referral_code == code))
                ).scalar_one_or_none()
                if referrer is not None and referrer.id != user.id:
                    user.referred_by_id = referrer.id
                    await session.commit()
    await _send_welcome(message, bot)


@router.callback_query(F.data == "menu:back")
async def cb_back_to_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    async with get_session() as session:
        shop = await get_setting(session, "shop_name", texts.DEFAULT_SHOP)
    await _safe_edit(cb, texts.welcome(shop))


# ---------------- خرید ----------------

async def _fulfillment_response(cb: CallbackQuery, session, payment: Payment, already: bool = False) -> None:
    """پس از تایید، فعال‌سازی را از سر می‌گیرد؛ پرداخت paid نباید لینک پرداخت دوم بسازد."""
    if payment.type == "topup":
        if already:
            await _safe_edit(cb, texts.PAYMENT_ALREADY)
        else:
            error = await svc.fulfill_paid_payment(session, payment)
            if error:
                await _respond(cb, "⚠️ پرداخت انجام شد اما اعلام شارژ کیف پول ناموفق بود.")
            else:
                await _respond(cb, texts.payment_successful())
        return
    order = await session.get(Order, payment.order_id) if payment.order_id is not None else None
    if order is None:
        await _respond(cb, "⚠️ پرداخت ثبت شد اما سفارش مرتبط یافت نشد؛ پشتیبانی بررسی می‌کند.")
        return
    if already and order.status in ("delivered", "delivered_disabled", "disabled"):
        await _safe_edit(cb, texts.PAYMENT_ALREADY)
        return
    error = await svc.fulfill_paid_payment(session, payment)
    if error:
        await _respond(cb, "⚠️ پرداخت انجام شد اما فعال‌سازی اشتراک با خطا مواجه شد. پشتیبانی بررسی می‌کند.")
        return
    plan = await session.get(Plan, order.plan_id)
    await _respond(cb, texts.payment_successful(plan.name if plan else None))


@router.message(F.text == texts.BTN_BUY)
async def show_plans(message: Message, state: FSMContext):
    await state.clear()
    async with get_session() as session:
        plans = (
            await session.execute(_active_plans_query().order_by(Plan.sort_order, Plan.id))
        ).scalars().all()
    if not plans:
        await message.answer(texts.NO_PLANS)
        return
    await message.answer(texts.CHOOSE_PLAN, reply_markup=keyboards.plans_kb(plans))


@router.callback_query(F.data == "plans:back")
async def cb_plans_back(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    async with get_session() as session:
        plans = (
            await session.execute(_active_plans_query().order_by(Plan.sort_order, Plan.id))
        ).scalars().all()
    if not plans:
        await _safe_edit(cb, texts.NO_PLANS)
        return
    await _safe_edit(cb, texts.CHOOSE_PLAN, keyboards.plans_kb(plans))


@router.callback_query(F.data.startswith("buy:"))
async def cb_plan_detail(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    plan_id = _callback_int(cb, "buy:")
    if plan_id is None:
        await _safe_edit(cb, "درخواست خرید نامعتبر است؛ از منوی اصلی دوباره تلاش کنید.")
        return
    async with get_session() as session:
        plan = (
            await session.execute(
                _active_plans_query().where(Plan.id == plan_id).options(selectinload(Plan.server))
            )
        ).scalar_one_or_none()
        user = await session.get(User, cb.from_user.id)
    if plan is None:
        await _safe_edit(cb, "این پلن یا سرور آن دیگر فعال نیست.")
        return
    text = texts.plan_detail(
        name=plan.name,
        description=plan.description or "",
        price=plan.price,
        duration_days=plan.duration_days,
        traffic_gb=plan.traffic_gb,
        limit_ip=plan.limit_ip,
        balance=user.balance if user else 0,
    )
    checkout_key = secrets.token_hex(8)
    await _safe_edit(cb, text + "\n\n" + texts.CHOOSE_METHOD, keyboards.pay_method_kb(plan_id, checkout_key))


@router.callback_query(F.data.startswith("pay:"))
async def cb_start_payment(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    if not isinstance(cb.data, str):
        await _safe_edit(cb, "روش پرداخت نامعتبر است؛ لطفا دوباره روش پرداخت را انتخاب کنید.")
        return
    parts = cb.data.split(":")
    plan_id = _positive_int(parts[1]) if len(parts) in (3, 4) else None
    if plan_id is None or parts[2] not in ("online", "wallet"):
        await _safe_edit(cb, "روش پرداخت نامعتبر است؛ لطفا دوباره روش پرداخت را انتخاب کنید.")
        return
    method = parts[2]
    checkout_key = _callback_checkout_key(cb, parts[3] if len(parts) == 4 else None)
    async with get_session() as session:
        plan = (
            await session.execute(
                _active_plans_query().where(Plan.id == plan_id).options(selectinload(Plan.server))
            )
        ).scalar_one_or_none()
        user = await session.get(User, cb.from_user.id)
        if plan is None or user is None:
            await _safe_edit(cb, "این پلن یا سرور آن دیگر فعال نیست.")
            return

        if method == "online":
            try:
                payment = await svc.create_online_order_payment(session, user, plan, checkout_key=checkout_key)
            except ZibalError as e:
                await _respond(cb, f"❌ خطا در ایجاد پرداخت:\n{e}")
                return
            if payment.status == "paid":
                await _fulfillment_response(cb, session, payment, already=True)
                return
            if payment.status in ("failed", "canceled", "expired"):
                await _respond(cb, texts.PAYMENT_FAIL)
                return
            if payment.track_id is None:
                await _respond(cb, "پرداخت در حال ساخت است؛ لطفا کمی صبر کنید.")
                return
            link = payment_page_url(payment.track_id)
            await _safe_edit(cb, texts.pay_link_text(plan.name, payment.amount, payment.track_id), keyboards.payment_kb(payment.id, link))
        else:  # wallet
            try:
                order = await svc.buy_with_wallet(session, user, plan, checkout_key=checkout_key)
            except svc.NotEnoughBalance:
                await _respond(cb, texts.INSUFFICIENT)
                return
            except ZibalError as e:
                await _respond(cb, f"❌ خطا در ایجاد خرید:\n{e}")
                return
            if order.status in ("delivered", "delivered_disabled", "disabled"):
                await _respond(cb, texts.PAYMENT_ALREADY)
                return
            err = await svc.fulfill_new_order(session, order)
            if err:
                await _respond(cb, "⚠️ خطا در فعال‌سازی اشتراک: " + err + "\nپشتیبانی بررسی می‌کند.")
            else:
                await _respond(cb, texts.payment_successful(plan.name))


@router.callback_query(F.data.startswith("chk:"))
async def cb_check_payment(cb: CallbackQuery):
    payment_id = _callback_int(cb, "chk:")
    if payment_id is None:
        await _safe_edit(cb, "شناسه پرداخت نامعتبر است.")
        return
    async with get_session() as session:
        payment = await session.get(Payment, payment_id)
        if payment is None or payment.user_id != cb.from_user.id:
            await _safe_edit(cb, "پرداخت یافت نشد.")
            return
        if payment.status == "paid":
            # وضعیت paid یعنی پرداخت معتبر است، نه لزوماً فعال‌سازی موفق.
            # اگر فعال‌سازی قبلی ناتمام مانده باشد، همین تلاش دوباره آن را ادامه می‌دهد.
            await _fulfillment_response(cb, session, payment, already=True)
            return
        if payment.track_id is None:
            await _safe_edit(cb, texts.PAYMENT_FAIL)
            return
        try:
            result = await svc.verify_payment(session, payment.track_id)
        except ZibalError as e:
            await _respond(cb, f"❌ خطا در بررسی پرداخت:\n{e}")
            return

        if not result["ok"]:
            await _safe_edit(cb, texts.PAYMENT_FAIL + f"\n({result.get('message') or ''})")
            return

        await _fulfillment_response(cb, session, result["payment"], already=bool(result.get("already")))


# ---------------- اشتراک‌های من ----------------

@router.message(F.text == texts.BTN_MY_SUBS)
async def my_subs(message: Message):
    async with get_session() as session:
        orders = (
            await session.execute(
                select(Order)
                .where(Order.user_id == message.from_user.id, Order.status == "delivered")
                .options(selectinload(Order.plan))
                .order_by(Order.created_at.desc())
            )
        ).scalars().all()
    if not orders:
        await message.answer(texts.NO_SUBS)
        return
    await message.answer(texts.subs_intro(len(orders)), reply_markup=keyboards.subs_kb(orders))


@router.callback_query(F.data == "subs:back")
async def cb_subs_back(cb: CallbackQuery):
    async with get_session() as session:
        orders = (
            await session.execute(
                select(Order)
                .where(Order.user_id == cb.from_user.id, Order.status == "delivered")
                .options(selectinload(Order.plan))
                .order_by(Order.created_at.desc())
            )
        ).scalars().all()
    if not orders:
        await _safe_edit(cb, texts.NO_SUBS)
        return
    await _safe_edit(cb, texts.subs_intro(len(orders)), keyboards.subs_kb(orders))


@router.callback_query(F.data.startswith("sub:"))
async def cb_sub_detail(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    order_id = _callback_int(cb, "sub:")
    if order_id is None:
        await _safe_edit(cb, "شناسه اشتراک نامعتبر است.")
        return
    async with get_session() as session:
        order = (
            await session.execute(
                select(Order).where(Order.id == order_id, Order.user_id == cb.from_user.id).options(selectinload(Order.plan))
            )
        ).scalar_one_or_none()
        if order is None or order.status != "delivered":
            await _safe_edit(cb, "اشتراک یافت نشد.")
            return
        plan = order.plan
        used = ""
        try:
            result = await svc.order_configs_live(session, order)
            traffic = result.get("traffic") or {}
            used = texts.used_text(int(traffic.get("up", 0)) + int(traffic.get("down", 0)), int(plan.traffic_gb or 0))
        except XUIError:
            used = "—"
        expiry = order.expires_at.strftime("%Y-%m-%d %H:%M") if order.expires_at else "—"
        await _safe_edit(
            cb,
            texts.sub_detail(plan.name, "🟢 فعال", expiry, used),
            keyboards.sub_detail_kb(order.id),
        )


@router.callback_query(F.data.startswith("cfg:"))
async def cb_send_configs(cb: CallbackQuery):
    order_id = _callback_int(cb, "cfg:")
    if order_id is None:
        await _safe_edit(cb, "شناسه اشتراک نامعتبر است.")
        return
    async with get_session() as session:
        order = (
            await session.execute(
                select(Order).where(Order.id == order_id, Order.user_id == cb.from_user.id).options(selectinload(Order.plan))
            )
        ).scalar_one_or_none()
        if order is None or order.status != "delivered":
            await _safe_edit(cb, "اشتراک یافت نشد.")
            return
        try:
            result = await svc.order_configs_live(session, order)
        except XUIError as e:
            await _safe_edit(cb, f"خطا در دریافت کانفیگ‌ها: {e}")
            return
        plan = order.plan
        await _respond(cb, texts.configs_text(plan.name, result.get("sub_link"), result.get("links") or []))


@router.callback_query(F.data.startswith("renew:"))
async def cb_renew(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    order_id = _callback_int(cb, "renew:")
    if order_id is None:
        await _safe_edit(cb, "شناسه اشتراک نامعتبر است.")
        return
    async with get_session() as session:
        order = (
            await session.execute(
                select(Order)
                .where(Order.id == order_id, Order.user_id == cb.from_user.id)
                .options(selectinload(Order.plan).selectinload(Plan.server))
            )
        ).scalar_one_or_none()
        user = await session.get(User, cb.from_user.id)
    if order is None or order.status != "delivered":
        await _safe_edit(cb, "اشتراک یافت نشد.")
        return
    plan = order.plan
    if plan is None or not plan.is_active or plan.server is None or not plan.server.is_active:
        await _safe_edit(cb, "پلن یا سرور این اشتراک دیگر برای تمدید فعال نیست؛ پلن جدیدی تهیه کنید.")
        return
    text = texts.plan_detail(
        name=plan.name,
        description=plan.description or "",
        price=plan.price,
        duration_days=plan.duration_days,
        traffic_gb=plan.traffic_gb,
        limit_ip=plan.limit_ip,
        balance=user.balance if user else 0,
    )
    checkout_key = secrets.token_hex(8)
    await _safe_edit(cb, "♻️ <b>تمدید اشتراک</b>\n\n" + text + "\n\n" + texts.CHOOSE_METHOD, keyboards.renew_method_kb(order.id, checkout_key))


@router.callback_query(F.data.startswith("renewpay:"))
async def cb_renew_pay(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    if not isinstance(cb.data, str):
        await _safe_edit(cb, "درخواست تمدید نامعتبر است؛ لطفا دوباره تلاش کنید.")
        return
    parts = cb.data.split(":")
    order_id = _positive_int(parts[1]) if len(parts) in (3, 4) else None
    if order_id is None or parts[2] not in ("online", "wallet"):
        await _safe_edit(cb, "درخواست تمدید نامعتبر است؛ لطفا دوباره تلاش کنید.")
        return
    method = parts[2]
    checkout_key = _callback_checkout_key(cb, parts[3] if len(parts) == 4 else None)
    async with get_session() as session:
        order = (
            await session.execute(
                select(Order)
                .where(Order.id == order_id, Order.user_id == cb.from_user.id)
                .options(selectinload(Order.plan).selectinload(Plan.server))
            )
        ).scalar_one_or_none()
        if order is None or order.status != "delivered":
            await _safe_edit(cb, "اشتراک یافت نشد.")
            return
        plan = order.plan
        user = await session.get(User, cb.from_user.id)
        if plan is None or not plan.is_active or plan.server is None or not plan.server.is_active or user is None:
            await _safe_edit(cb, "پلن یا سرور این اشتراک دیگر فعال نیست.")
            return

        if method == "online":
            try:
                payment = await svc.create_online_order_payment(
                    session, user, plan, renew_for_order_id=order.id, checkout_key=checkout_key
                )
            except ZibalError as e:
                await _respond(cb, f"❌ خطا در ایجاد پرداخت:\n{e}")
                return
            if payment.status == "paid":
                await _fulfillment_response(cb, session, payment, already=True)
                return
            if payment.status in ("failed", "canceled", "expired"):
                await _respond(cb, texts.PAYMENT_FAIL)
                return
            if payment.track_id is None:
                await _respond(cb, "پرداخت در حال ساخت است؛ لطفا کمی صبر کنید.")
                return
            link = payment_page_url(payment.track_id)
            await _safe_edit(cb, texts.pay_link_text(plan.name, payment.amount, payment.track_id), keyboards.payment_kb(payment.id, link))
        else:
            try:
                renewal = await svc.buy_with_wallet(
                    session, user, plan, renew_for_order_id=order.id, checkout_key=checkout_key
                )
            except svc.NotEnoughBalance:
                await _respond(cb, texts.INSUFFICIENT)
                return
            except ZibalError as e:
                await _respond(cb, f"❌ خطا در ایجاد تمدید:\n{e}")
                return
            try:
                result = await svc.fulfill_wallet_renewal(session, order, renewal)
            except XUIError as e:
                await _respond(cb, "⚠️ خطا در تمدید: " + str(e))
                return
            if result is None:
                if renewal.status in ("delivered", "delivered_disabled", "disabled"):
                    await _respond(cb, texts.PAYMENT_ALREADY)
                else:
                    await _respond(cb, "⚠️ این تمدید قبلا ناموفق بوده است؛ پشتیبانی بررسی می‌کند.")
                return
            await _respond(cb, texts.payment_successful(plan.name))
            await svc.send_to_user(user.id, svc._renew_done_text(order, plan=plan, result=result))


# ---------------- کیف پول ----------------

@router.message(F.text == texts.BTN_WALLET)
async def wallet_menu(message: Message):
    async with get_session() as session:
        user = await session.get(User, message.from_user.id)
    checkout_keys = {amount: secrets.token_hex(8) for amount in keyboards.WALLET_AMOUNTS}
    checkout_keys["custom"] = secrets.token_hex(8)
    await message.answer(
        texts.wallet_text(user.balance if user else 0),
        reply_markup=keyboards.wallet_kb(checkout_keys=checkout_keys),
    )


@router.callback_query(F.data.startswith("topup:"))
async def cb_topup(cb: CallbackQuery, state: FSMContext):
    if not isinstance(cb.data, str):
        await _safe_edit(cb, "درخواست شارژ کیف پول نامعتبر است.")
        return
    parts = cb.data.split(":")
    if len(parts) not in (2, 3):
        await _safe_edit(cb, "درخواست شارژ کیف پول نامعتبر است.")
        return
    value = parts[1]
    checkout_key = _callback_checkout_key(cb, parts[2] if len(parts) == 3 else None)
    if value == "custom":
        async with get_session() as session:
            min_topup = int(await get_setting(session, "min_topup", "50000") or "50000")
        await state.set_state(TopupStates.waiting_amount)
        await state.update_data(checkout_key=checkout_key)
        await _respond(cb, texts.topup_prompt(min_topup), reply_markup=keyboards.cancel_kb())
        return
    amount = _positive_int(value)
    if amount is None:
        await _safe_edit(cb, "مبلغ شارژ نامعتبر است؛ یکی از مبالغ موجود را انتخاب کنید.")
        return
    await _make_topup(cb, amount, state, checkout_key)


@router.message(TopupStates.waiting_amount)
async def fsm_topup_amount(message: Message, state: FSMContext):
    state_data = await state.get_data()
    checkout_key = state_data.get("checkout_key")
    if checkout_key is None:
        # State created by an older bot process may not contain the new key.
        # The Telegram message id still makes a repeated update idempotent.
        try:
            message_id = int(getattr(message, "message_id", 0) or 0)
        except (TypeError, ValueError):
            message_id = 0
        checkout_key = _legacy_checkout_key(message.from_user.id, message_id, "topup:custom")
    raw = fa_digits_to_en(message.text or "").replace(",", "").strip()
    if not raw.isdigit():
        await message.answer("❌ لطفا فقط یک عدد (مبلغ به تومان) ارسال کنید.")
        return
    try:
        amount = int(raw)
    except ValueError:
        await message.answer("❌ مبلغ نامعتبر است.")
        return
    await state.clear()
    if amount < 0:
        await message.answer("❌ مبلغ نامعتبر است.")
        return
    async with get_session() as session:
        min_topup = int(await get_setting(session, "min_topup", "50000") or "50000")
        if amount < min_topup:
            await message.answer(f"❌ حداقل مبلغ شارژ {min_topup:,} تومان است.")
            return
        user = await session.get(User, message.from_user.id)
        try:
            payment = await svc.create_topup_payment(session, user, amount, checkout_key=checkout_key)
        except ZibalError as e:
            await message.answer(f"❌ خطا در ایجاد پرداخت:\n{e}")
            return
    if payment.status in ("failed", "canceled", "expired"):
        await message.answer(texts.PAYMENT_FAIL)
        return
    if payment.status == "paid":
        await message.answer(texts.PAYMENT_ALREADY, reply_markup=keyboards.main_menu())
        return
    if payment.track_id is None:
        await message.answer("پرداخت در حال ساخت است؛ لطفا کمی صبر کنید.")
        return
    link = payment_page_url(payment.track_id)
    await message.answer(texts.topup_link_text(amount, payment.track_id), reply_markup=keyboards.payment_kb(payment.id, link))


def fa_digits_to_en(s: str) -> str:
    return s.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))


async def _make_topup(cb: CallbackQuery, amount: int, state: FSMContext, checkout_key: str | None = None):
    await state.clear()
    async with get_session() as session:
        user = await session.get(User, cb.from_user.id)
        try:
            payment = await svc.create_topup_payment(session, user, amount, checkout_key=checkout_key)
        except ZibalError as e:
            await _respond(cb, f"❌ خطا در ایجاد پرداخت:\n{e}")
            return
    if payment.status in ("failed", "canceled", "expired"):
        await _respond(cb, texts.PAYMENT_FAIL)
        return
    if payment.status == "paid":
        await _respond(cb, texts.PAYMENT_ALREADY)
        return
    if payment.track_id is None:
        await _respond(cb, "پرداخت در حال ساخت است؛ لطفا کمی صبر کنید.")
        return
    link = payment_page_url(payment.track_id)
    await _respond(cb, texts.topup_link_text(amount, payment.track_id), reply_markup=keyboards.payment_kb(payment.id, link))


# ---------------- معرفی دوستان ----------------

@router.message(F.text == texts.BTN_REFERRAL)
async def referral(message: Message):
    async with get_session() as session:
        user = await session.get(User, message.from_user.id)
        invited = (
            await session.execute(select(User.id).where(User.referred_by_id == user.id))
        ).scalars().all()
        percent = await get_setting(session, "referral_percent", "10")
        bot_username = await get_setting(session, "bot_username", "")
    if bot_username:
        link = f"https://t.me/{bot_username}?start=ref_{user.referral_code}"
    else:
        link = f"کد معرف: {user.referral_code}"
    await message.answer(texts.referral_text(link, len(invited), int(percent or 0)))


# ---------------- پشتیبانی ----------------

@router.message(F.text == texts.BTN_SUPPORT)
async def support_prompt(message: Message, state: FSMContext):
    await state.set_state(SupportStates.waiting_message)
    async with get_session() as session:
        support_username = await get_setting(session, "support_username", "")
    if support_username:
        await message.answer(
            f"{texts.SUPPORT_PROMPT}\n\nیا مستقیم با آی‌دی پشتیبانی در تماس باشید: @{support_username}",
            reply_markup=keyboards.cancel_kb(),
        )
    else:
        await message.answer(texts.SUPPORT_PROMPT, reply_markup=keyboards.cancel_kb())


@router.message(SupportStates.waiting_message)
async def fsm_support(message: Message, state: FSMContext, bot: Bot):
    await state.clear()
    # ارسال پیام به همه ادمین‌های بات
    async with get_session() as session:
        admins = (await session.execute(select(User.id).where(User.is_admin == True))).scalars().all()  # noqa: E712
    admin_ids = set(admins) | set(settings.admin_ids)
    forwarded = 0
    for admin_id in admin_ids:
        try:
            await bot.copy_message(chat_id=admin_id, from_chat_id=message.chat.id, message_id=message.message_id)
            forwarded += 1
        except Exception:
            pass
    note = ""
    if forwarded == 0:
        note = "\n⚠️ فعلا هیچ ادمینی در دسترس نیست؛ ADMIN_IDS را در فایل .env تنظیم کنید."
    await message.answer(texts.SUPPORT_SENT + note, reply_markup=keyboards.main_menu())


# ---------------- راهنما و انصراف ----------------

@router.message(F.text == texts.BTN_HELP)
async def help_message(message: Message):
    await message.answer(texts.HELP)


@router.message(F.text == texts.BTN_CANCEL)
async def cancel_action(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(texts.CANCELED, reply_markup=keyboards.main_menu())
