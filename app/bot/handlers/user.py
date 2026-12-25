"""هندلرهای سمت کاربر بات."""
from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import keyboards, texts
from app.config import settings
from app.database import get_session
from app.models import Order, Payment, Plan, User, get_setting
from app.services import payments as svc
from app.services.xui import XUIError
from app.services.zibal import ZibalError, payment_page_url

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


def _callback_int(cb: CallbackQuery, prefix: str) -> int | None:
    """پارس امن callback_data؛ ورودی جعلی هرگز exception خاموش تولید نمی‌کند."""
    try:
        raw = cb.data[len(prefix) :]
        if not cb.data.startswith(prefix) or not raw.isdigit():
            return None
        value = int(raw)
        return value if value > 0 else None
    except (AttributeError, TypeError, ValueError):
        return None


def _active_plans_query():
    """فقط پلن‌های فعال روی سرور فعال؛ از خرید پلن بدون اینباند جلوگیری می‌کند."""
    from app.models import Server

    return select(Plan).join(Server, Plan.server_id == Server.id).where(
        Plan.is_active == True,  # noqa: E712
        Server.is_active == True,  # noqa: E712
    )


# ---------------- start ----------------

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext):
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
        shop = await get_setting(session, "shop_name", texts.DEFAULT_SHOP)
        extra = await get_setting(session, "welcome_message", "")
    await message.answer(texts.welcome(shop, extra), reply_markup=keyboards.main_menu())


@router.callback_query(F.data == "menu:back")
async def cb_back_to_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    async with get_session() as session:
        shop = await get_setting(session, "shop_name", texts.DEFAULT_SHOP)
    await _safe_edit(cb, texts.welcome(shop))


# ---------------- خرید ----------------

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
    await _safe_edit(cb, text + "\n\n" + texts.CHOOSE_METHOD, keyboards.pay_method_kb(plan_id))


@router.callback_query(F.data.startswith("pay:"))
async def cb_start_payment(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    parts = cb.data.split(":")
    if len(parts) != 3 or not parts[1].isdigit() or parts[2] not in ("online", "wallet"):
        await _safe_edit(cb, "روش پرداخت نامعتبر است؛ لطفا دوباره روش پرداخت را انتخاب کنید.")
        return
    plan_id = int(parts[1])
    method = parts[2]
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
                payment = await svc.create_online_order_payment(session, user, plan)
            except ZibalError as e:
                await _respond(cb, f"❌ خطا در ایجاد پرداخت:\n{e}")
                return
            link = payment_page_url(payment.track_id)
            await _safe_edit(cb, texts.pay_link_text(plan.name, payment.amount, payment.track_id), keyboards.payment_kb(payment.id, link))
        else:  # wallet
            try:
                order = await svc.buy_with_wallet(session, user, plan)
            except svc.NotEnoughBalance:
                await _respond(cb, texts.INSUFFICIENT)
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
            await _safe_edit(cb, texts.PAYMENT_ALREADY)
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

        if result.get("already") and payment.type == "topup":
            await _safe_edit(cb, texts.PAYMENT_ALREADY)
            return
        if result.get("already") and payment.order_id:
            existing_order = await session.get(Order, payment.order_id)
            if existing_order is not None and existing_order.status == "delivered":
                await _safe_edit(cb, texts.PAYMENT_ALREADY)
                return

        err = await svc.fulfill_paid_payment(session, result["payment"])
        if err:
            await _respond(cb, "⚠️ پرداخت شد اما فعال‌سازی با خطا مواجه شد. پشتیبانی بررسی می‌کند.")
        else:
            plan_name = None
            if payment.order_id:
                order = await session.get(Order, payment.order_id)
                if order:
                    plan = await session.get(Plan, order.plan_id)
                    plan_name = plan.name if plan else None
            await _respond(cb, texts.payment_successful(plan_name))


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
    await _safe_edit(cb, "♻️ <b>تمدید اشتراک</b>\n\n" + text + "\n\n" + texts.CHOOSE_METHOD, keyboards.renew_method_kb(order.id))


@router.callback_query(F.data.startswith("renewpay:"))
async def cb_renew_pay(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    parts = cb.data.split(":")
    if len(parts) != 3 or not parts[1].isdigit() or parts[2] not in ("online", "wallet"):
        await _safe_edit(cb, "درخواست تمدید نامعتبر است؛ لطفا دوباره تلاش کنید.")
        return
    order_id = int(parts[1])
    method = parts[2]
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
                payment = await svc.create_online_order_payment(session, user, plan, renew_for_order_id=order.id)
            except ZibalError as e:
                await _respond(cb, f"❌ خطا در ایجاد پرداخت:\n{e}")
                return
            link = payment_page_url(payment.track_id)
            await _safe_edit(cb, texts.pay_link_text(plan.name, payment.amount, payment.track_id), keyboards.payment_kb(payment.id, link))
        else:
            try:
                renewal = await svc.buy_with_wallet(session, user, plan, renew_for_order_id=order.id)
            except svc.NotEnoughBalance:
                await _respond(cb, texts.INSUFFICIENT)
                return
            try:
                result = await svc.fulfill_wallet_renewal(session, order, renewal)
            except XUIError as e:
                await _respond(cb, "⚠️ خطا در تمدید: " + str(e))
                return
            await _respond(cb, texts.payment_successful(plan.name))
            await svc.send_to_user(user.id, svc._renew_done_text(order, plan=plan, result=result))


# ---------------- کیف پول ----------------

@router.message(F.text == texts.BTN_WALLET)
async def wallet_menu(message: Message):
    async with get_session() as session:
        user = await session.get(User, message.from_user.id)
    await message.answer(texts.wallet_text(user.balance if user else 0), reply_markup=keyboards.wallet_kb())


@router.callback_query(F.data.startswith("topup:"))
async def cb_topup(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    if len(parts) != 2:
        await _safe_edit(cb, "درخواست شارژ کیف پول نامعتبر است.")
        return
    value = parts[1]
    if value == "custom":
        async with get_session() as session:
            min_topup = int(await get_setting(session, "min_topup", "50000") or "50000")
        await state.set_state(TopupStates.waiting_amount)
        await _respond(cb, texts.topup_prompt(min_topup), reply_markup=keyboards.cancel_kb())
        return
    if not value.isdigit() or int(value) <= 0:
        await _safe_edit(cb, "مبلغ شارژ نامعتبر است؛ یکی از مبالغ موجود را انتخاب کنید.")
        return
    await _make_topup(cb, int(value), state)


@router.message(TopupStates.waiting_amount)
async def fsm_topup_amount(message: Message, state: FSMContext):
    raw = fa_digits_to_en(message.text or "").replace(",", "").strip()
    if not raw.isdigit():
        await message.answer("❌ لطفا فقط یک عدد (مبلغ به تومان) ارسال کنید.")
        return
    amount = int(raw)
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
            payment = await svc.create_topup_payment(session, user, amount)
        except ZibalError as e:
            await message.answer(f"❌ خطا در ایجاد پرداخت:\n{e}")
            return
    link = payment_page_url(payment.track_id)
    await message.answer(texts.topup_link_text(amount, payment.track_id), reply_markup=keyboards.payment_kb(payment.id, link))


def fa_digits_to_en(s: str) -> str:
    return s.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789"))


async def _make_topup(cb: CallbackQuery, amount: int, state: FSMContext):
    await state.clear()
    async with get_session() as session:
        user = await session.get(User, cb.from_user.id)
        try:
            payment = await svc.create_topup_payment(session, user, amount)
        except ZibalError as e:
            await _respond(cb, f"❌ خطا در ایجاد پرداخت:\n{e}")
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
