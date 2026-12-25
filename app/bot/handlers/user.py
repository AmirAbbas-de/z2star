"""هندلرهای سمت کاربر بات."""
from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, ReplyKeyboardMarkup
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app import keyboards, texts
from app.config import now_utc, settings
from app.database import get_session
from app.models import Order, Payment, Plan, User, get_setting
from app.services import payments as svc
from app.services.xui import XUIError
from app.services.zibal import ZibalError

log = logging.getLogger(__name__)
router = Router(name="user")


class TopupStates(StatesGroup):
    waiting_amount = State()


class SupportStates(StatesGroup):
    waiting_message = State()


class PurchaseStates(StatesGroup):
    waiting_coupon = State()


def _safe_edit(cb: CallbackQuery, text: str, kb=None):
    try:
        if cb.message is None:
            return
        from aiogram.types import Message as _M

        if isinstance(cb.message, _M):
            if kb is None:
                cb.message.edit_text(text)
                return
            cb.message.edit_text(text, reply_markup=kb)
            return
    except TelegramBadRequest:
        pass
    # fallback: پیام جدید
    if cb.message is not None and isinstance(cb.message, Message):
        cb.message.answer(text, reply_markup=kb)
    else:
        from app.bot.runner import get_bot

        bot = get_bot()
        if bot:
            bot.send_message(cb.from_user.id, text, reply_markup=kb)


# ---------------- اجبار عضویت در کانال ----------------

async def _force_channel() -> str:
    async with get_session() as session:
        return (await get_setting(session, "force_channel", "")).strip().lstrip("@")


async def _force_ok(bot: Bot, user_id: int) -> bool:
    """بررسی عضویت کاربر در کانال اجباری (اگر تنظیم شده باشد)."""
    channel = await _force_channel()
    if not channel:
        return True
    try:
        member = await bot.get_chat_member(chat_id=f"@{channel}", user_id=user_id)
    except Exception as e:
        # کانال نامعتبر یا بات ادمین کانال نیست؛ کاربر را بلاک نمی‌کنیم
        log.warning("force-channel check failed for @%s: %s", channel, e)
        return True
    status = member.status
    if status == "restricted":
        return bool(getattr(member, "is_member", True))
    return status in ("member", "administrator", "creator")


async def _gate(bot: Bot, message: Message, target: str) -> bool:
    """اگر کاربر عضو کانال اجباری نباشد پیام عضویت می‌فرستد و False برمی‌گرداند."""
    if await _force_ok(bot, message.from_user.id):
        return True
    channel = await _force_channel()
    await message.answer(texts.force_join(channel), reply_markup=keyboards.force_join_kb(channel, target))
    return False


async def _trial_menu_enabled() -> bool:
    async with get_session() as session:
        if (await get_setting(session, "trial_enabled", "0")) != "1":
            return False
        trial_plan = (await session.execute(select(Plan.id).where(Plan.is_trial == True))).first()  # noqa: E712
        return trial_plan is not None


async def _menu() -> ReplyKeyboardMarkup:
    return keyboards.main_menu(trial=await _trial_menu_enabled())


# ---------------- start ----------------

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext, bot: Bot):
    await state.clear()
    if not await _gate(bot, message, "start"):
        return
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
    await message.answer(texts.welcome(shop, extra), reply_markup=await _menu())


@router.callback_query(F.data == "menu:back")
async def cb_back_to_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    async with get_session() as session:
        shop = await get_setting(session, "shop_name", texts.DEFAULT_SHOP)
    _safe_edit(cb, texts.welcome(shop))


@router.callback_query(F.data.startswith("chkjoin:"))
async def cb_check_join(cb: CallbackQuery, state: FSMContext, bot: Bot):
    target = cb.data.split(":", 1)[1]
    if not await _force_ok(bot, cb.from_user.id):
        await cb.answer(texts.FORCE_STILL, show_alert=True)
        return
    await cb.answer("✅ عضویت شما تایید شد!")
    if cb.message is not None and isinstance(cb.message, Message):
        if target == "buy":
            await show_plans(cb.message)
            return
        if target == "wallet":
            await wallet_menu(cb.message)
            return
        if target == "trial":
            await trial_handler(cb.message, state)
            return
    async with get_session() as session:
        shop = await get_setting(session, "shop_name", texts.DEFAULT_SHOP)
    await cb.message.answer(texts.welcome(shop), reply_markup=await _menu())


# ---------------- خرید ----------------

@router.message(F.text == texts.BTN_BUY)
async def show_plans(message: Message):
    async with get_session() as session:
        plans = (
            await session.execute(
                select(Plan).where(Plan.is_active == True, Plan.is_trial == False).order_by(Plan.sort_order, Plan.id)  # noqa: E712
            )
        ).scalars().all()
    if not plans:
        await message.answer(texts.NO_PLANS)
        return
    await message.answer(texts.CHOOSE_PLAN, reply_markup=keyboards.plans_kb(plans))


@router.callback_query(F.data == "plans:back")
async def cb_plans_back(cb: CallbackQuery):
    async with get_session() as session:
        plans = (
            await session.execute(
                select(Plan).where(Plan.is_active == True, Plan.is_trial == False).order_by(Plan.sort_order, Plan.id)  # noqa: E712
            )
        ).scalars().all()
    if not plans:
        _safe_edit(cb, texts.NO_PLANS)
        return
    _safe_edit(cb, texts.CHOOSE_PLAN, keyboards.plans_kb(plans))


@router.callback_query(F.data.startswith("buy:"))
async def cb_plan_detail(cb: CallbackQuery, state: FSMContext):
    await state.clear()  # کد تخفیف قبلی پاک شود
    plan_id = int(cb.data.split(":")[1])
    async with get_session() as session:
        plan = await session.get(Plan, plan_id)
        user = await session.get(User, cb.from_user.id)
    if plan is None or not plan.is_active or plan.is_trial:
        _safe_edit(cb, "این پلن دیگر فعال نیست.")
        return
    text = texts.plan_detail(
        name=plan.name,
        description=plan.description or "",
        price=plan.price,
        duration_days=plan.duration_days,
        traffic_gb=plan.traffic_gb,
        limit_ip=plan.limit_ip,
        balance=user.balance if user else 0,
        duration_hours=plan.duration_hours,
    )
    _safe_edit(cb, text + "\n\n" + texts.CHOOSE_METHOD, keyboards.pay_method_kb(plan_id))


# ---------------- کد تخفیف ----------------

@router.callback_query(F.data.startswith("coupon:"))
async def cb_coupon(cb: CallbackQuery, state: FSMContext):
    plan_id = int(cb.data.split(":")[1])
    await state.set_state(PurchaseStates.waiting_coupon)
    await state.update_data(plan_id=plan_id)
    await cb.message.answer(texts.COUPON_PROMPT, reply_markup=keyboards.cancel_kb())


@router.message(PurchaseStates.waiting_coupon)
async def fsm_coupon(message: Message, state: FSMContext):
    code = (message.text or "").strip()
    if code == texts.BTN_CANCEL:
        await state.clear()
        await message.answer(texts.CANCELED, reply_markup=await _menu())
        return
    data = await state.get_data()
    plan_id = data.get("plan_id")
    async with get_session() as session:
        plan = await session.get(Plan, plan_id)
        user = await session.get(User, message.from_user.id)
        if plan is None or user is None:
            await state.clear()
            await message.answer("پلن یافت نشد.", reply_markup=await _menu())
            return
        ok, discount, msg = await svc.validate_coupon(session, code, plan.price)
        if not ok:
            await message.answer("❌ " + msg + "\n\nدوباره تلاش کنید یا «❌ انصراف» را بزنید.")
            return
        await state.update_data(coupon=code.upper(), discount=discount)
        await state.set_state(None)  # خروج از حالت ولی حفظ کد تخفیف
        text = (
            texts.COUPON_APPLIED
            + "\n\n"
            + texts.plan_detail(
                plan.name,
                plan.description or "",
                plan.price,
                plan.duration_days,
                plan.traffic_gb,
                plan.limit_ip,
                user.balance,
                discount=discount,
                duration_hours=plan.duration_hours,
            )
        )
        await message.answer(text, reply_markup=keyboards.pay_method_kb(plan.id))


# ---------------- پرداخت ----------------

@router.callback_query(F.data.startswith("pay:"))
async def cb_start_payment(cb: CallbackQuery, state: FSMContext):
    _, plan_id_raw, method = cb.data.split(":")
    plan_id = int(plan_id_raw)
    data = await state.get_data()
    coupon_code = (data.get("coupon") or "").strip() or None
    if data.get("plan_id") not in (None, plan_id):
        coupon_code = None  # کد مربوط به پلن دیگری است
    await state.clear()
    async with get_session() as session:
        plan = await session.get(Plan, plan_id)
        user = await session.get(User, cb.from_user.id)
        if plan is None or not plan.is_active or user is None:
            _safe_edit(cb, "این پلن دیگر فعال نیست.")
            return

        if method == "online":
            try:
                payment = await svc.create_online_order_payment(session, user, plan, coupon_code=coupon_code)
            except ZibalError as e:
                await cb.message.answer(f"❌ خطا در ایجاد پرداخت:\n{e}")
                return
            link = f"https://gateway.zibal.ir/{payment.track_id}"
            _safe_edit(cb, texts.pay_link_text(plan.name, payment.amount, payment.track_id), keyboards.payment_kb(payment.id, link))
        else:  # wallet
            try:
                order = await svc.buy_with_wallet(session, user, plan, coupon_code=coupon_code)
            except svc.NotEnoughBalance:
                await cb.message.answer(texts.INSUFFICIENT)
                return
            err = await svc.fulfill_new_order(session, order)
            if err:
                await cb.message.answer("⚠️ خطا در فعال‌سازی اشتراک: " + err + "\nپشتیبانی بررسی می‌کند.")
            else:
                await cb.message.answer(texts.payment_successful(plan.name))


@router.callback_query(F.data.startswith("chk:"))
async def cb_check_payment(cb: CallbackQuery):
    payment_id = int(cb.data.split(":")[1])
    async with get_session() as session:
        payment = await session.get(Payment, payment_id)
        if payment is None or payment.user_id != cb.from_user.id:
            _safe_edit(cb, "پرداخت یافت نشد.")
            return
        if payment.status == "paid":
            _safe_edit(cb, texts.PAYMENT_ALREADY)
            return
        if payment.track_id is None:
            _safe_edit(cb, texts.PAYMENT_FAIL)
            return
        try:
            result = await svc.verify_payment(session, payment.track_id)
        except ZibalError as e:
            await cb.message.answer(f"❌ خطا در بررسی پرداخت:\n{e}")
            return

        if not result["ok"]:
            _safe_edit(cb, texts.PAYMENT_FAIL + f"\n({result.get('message') or ''})")
            return

        if result.get("already"):
            _safe_edit(cb, texts.PAYMENT_ALREADY)
            return

        err = await svc.fulfill_paid_payment(session, result["payment"])
        if err:
            await cb.message.answer("⚠️ پرداخت شد اما فعال‌سازی با خطا مواجه شد. پشتیبانی بررسی می‌کند.")
        else:
            plan_name = None
            if payment.order_id:
                order = await session.get(Order, payment.order_id)
                if order:
                    plan = await session.get(Plan, order.plan_id)
                    plan_name = plan.name if plan else None
            await cb.message.answer(texts.payment_successful(plan_name))


# ---------------- اشتراک آزمایشی رایگان ----------------

@router.message(F.text == texts.BTN_TRIAL)
async def trial_handler(message: Message, state: FSMContext, bot: Bot):
    await state.clear()
    if not await _gate(bot, message, "trial"):
        return
    async with get_session() as session:
        enabled = (await get_setting(session, "trial_enabled", "0")) == "1"
        plan = (
            await session.execute(select(Plan).where(Plan.is_trial == True, Plan.is_active == True))  # noqa: E712
        ).scalars().first()
        if not enabled or plan is None:
            await message.answer(texts.TRIAL_OFF)
            return
        used = (
            await session.execute(
                select(func.count(Order.id))
                .select_from(Order)
                .join(Plan, Order.plan_id == Plan.id)
                .where(Order.user_id == message.from_user.id, Plan.is_trial == True)  # noqa: E712
            )
        ).scalar_one()
        if used:
            await message.answer(texts.TRIAL_USED)
            return
        order = Order(
            user_id=message.from_user.id,
            plan_id=plan.id,
            amount=0,
            status="paid",
            paid_at=now_utc(),
            is_trial=True,
        )
        session.add(order)
        await session.commit()
        err = await svc.fulfill_new_order(session, order)
    if err:
        await message.answer("⚠️ خطا در فعال‌سازی اشتراک آزمایشی: " + err + "\nپشتیبانی بررسی می‌کند.")
    else:
        await message.answer("🎁 اشتراک آزمایشی شما فعال شد! مشخصات در پیام بعدی 👆")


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
        _safe_edit(cb, texts.NO_SUBS)
        return
    _safe_edit(cb, texts.subs_intro(len(orders)), keyboards.subs_kb(orders))


@router.callback_query(F.data.startswith("sub:"))
async def cb_sub_detail(cb: CallbackQuery):
    order_id = int(cb.data.split(":")[1])
    async with get_session() as session:
        order = (
            await session.execute(
                select(Order).where(Order.id == order_id, Order.user_id == cb.from_user.id).options(selectinload(Order.plan))
            )
        ).scalar_one_or_none()
        if order is None or order.status != "delivered":
            _safe_edit(cb, "اشتراک یافت نشد.")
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
        _safe_edit(
            cb,
            texts.sub_detail(plan.name, "🟢 فعال", expiry, used),
            keyboards.sub_detail_kb(order.id),
        )


@router.callback_query(F.data.startswith("cfg:"))
async def cb_send_configs(cb: CallbackQuery):
    order_id = int(cb.data.split(":")[1])
    async with get_session() as session:
        order = (
            await session.execute(
                select(Order).where(Order.id == order_id, Order.user_id == cb.from_user.id).options(selectinload(Order.plan))
            )
        ).scalar_one_or_none()
        if order is None or order.status != "delivered":
            await cb.answer("اشتراک یافت نشد.", show_alert=True)
            return
        try:
            result = await svc.order_configs_live(session, order)
        except XUIError as e:
            await cb.answer(f"خطا: {e}", show_alert=True)
            return
        plan = order.plan
        await cb.message.answer(texts.configs_text(plan.name, result.get("sub_link"), result.get("links") or []))


@router.callback_query(F.data.startswith("renew:"))
async def cb_renew(cb: CallbackQuery):
    order_id = int(cb.data.split(":")[1])
    async with get_session() as session:
        order = (
            await session.execute(
                select(Order).where(Order.id == order_id, Order.user_id == cb.from_user.id).options(selectinload(Order.plan))
            )
        ).scalar_one_or_none()
    if order is None or order.status != "delivered":
        _safe_edit(cb, "اشتراک یافت نشد.")
        return
    plan = order.plan
    if plan is None or not plan.is_active:
        _safe_edit(cb, "پلن این اشتراک دیگر برای تمدید فعال نیست؛ پلن جدیدی تهیه کنید.")
        return
    user = await session.get(User, cb.from_user.id)
    text = texts.plan_detail(
        name=plan.name,
        description=plan.description or "",
        price=plan.price,
        duration_days=plan.duration_days,
        traffic_gb=plan.traffic_gb,
        limit_ip=plan.limit_ip,
        balance=user.balance if user else 0,
        duration_hours=plan.duration_hours,
    )
    _safe_edit(cb, "♻️ <b>تمدید اشتراک</b>\n\n" + text + "\n\n" + texts.CHOOSE_METHOD, keyboards.renew_method_kb(order.id))


@router.callback_query(F.data.startswith("renewpay:"))
async def cb_renew_pay(cb: CallbackQuery):
    _, order_id_raw, method = cb.data.split(":")
    order_id = int(order_id_raw)
    async with get_session() as session:
        order = (
            await session.execute(
                select(Order).where(Order.id == order_id, Order.user_id == cb.from_user.id).options(selectinload(Order.plan))
            )
        ).scalar_one_or_none()
        if order is None or order.status != "delivered":
            _safe_edit(cb, "اشتراک یافت نشد.")
            return
        plan = order.plan
        user = await session.get(User, cb.from_user.id)
        if plan is None or not plan.is_active:
            _safe_edit(cb, "پلن این اشتراک دیگر فعال نیست.")
            return

        if method == "online":
            try:
                payment = await svc.create_online_order_payment(session, user, plan, renew_for_order_id=order.id)
            except ZibalError as e:
                await cb.message.answer(f"❌ خطا در ایجاد پرداخت:\n{e}")
                return
            link = f"https://gateway.zibal.ir/{payment.track_id}"
            _safe_edit(cb, texts.pay_link_text(plan.name, payment.amount, payment.track_id), keyboards.payment_kb(payment.id, link))
        else:
            try:
                await svc.buy_with_wallet(session, user, plan, renew_for_order_id=order.id)
            except svc.NotEnoughBalance:
                await cb.message.answer(texts.INSUFFICIENT)
                return
            try:
                result = await svc.extend_subscription(session, order)
            except XUIError as e:
                await cb.message.answer("⚠️ خطا در تمدید: " + str(e))
                return
            await session.commit()
            await cb.message.answer(texts.payment_successful(plan.name))
            await svc.send_to_user(user.id, svc._renew_done_text(order, plan=plan, result=result))


# ---------------- کیف پول ----------------

@router.message(F.text == texts.BTN_WALLET)
async def wallet_menu(message: Message, bot: Bot):
    if not await _gate(bot, message, "wallet"):
        return
    async with get_session() as session:
        user = await session.get(User, message.from_user.id)
    await message.answer(texts.wallet_text(user.balance if user else 0), reply_markup=keyboards.wallet_kb())


@router.callback_query(F.data.startswith("topup:"))
async def cb_topup(cb: CallbackQuery, state: FSMContext):
    value = cb.data.split(":")[1]
    if value == "custom":
        async with get_session() as session:
            min_topup = int(await get_setting(session, "min_topup", "50000") or "50000")
        await state.set_state(TopupStates.waiting_amount)
        await cb.message.answer(texts.topup_prompt(min_topup), reply_markup=keyboards.cancel_kb())
        return
    await _make_topup(cb, int(value), state)


@router.message(TopupStates.waiting_amount)
async def fsm_topup_amount(message: Message, state: FSMContext):
    raw_text = (message.text or "").strip()
    if raw_text == texts.BTN_CANCEL:
        await state.clear()
        await message.answer(texts.CANCELED, reply_markup=await _menu())
        return
    raw = fa_digits_to_en(raw_text).replace(",", "").strip()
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
    link = f"https://gateway.zibal.ir/{payment.track_id}"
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
            await cb.message.answer(f"❌ خطا در ایجاد پرداخت:\n{e}")
            return
    link = f"https://gateway.zibal.ir/{payment.track_id}"
    await cb.message.answer(texts.topup_link_text(amount, payment.track_id), reply_markup=keyboards.payment_kb(payment.id, link))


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
    if (message.text or "") == texts.BTN_CANCEL:
        await state.clear()
        await message.answer(texts.CANCELED, reply_markup=await _menu())
        return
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
    await message.answer(texts.SUPPORT_SENT + note, reply_markup=await _menu())


# ---------------- راهنما و انصراف ----------------

@router.message(F.text == texts.BTN_HELP)
async def help_message(message: Message):
    await message.answer(texts.HELP)


@router.message(F.text == texts.BTN_CANCEL)
async def cancel_action(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(texts.CANCELED, reply_markup=await _menu())
