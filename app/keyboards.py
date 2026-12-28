"""کیبوردهای بات."""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

from app import texts
from app.models import Order, Plan


def main_menu(trial: bool = False) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text=b) for b in row] for row in texts.MAIN_MENU]
    if trial:
        rows.append([KeyboardButton(text=texts.BTN_TRIAL)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def cancel_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=texts.BTN_CANCEL)]], resize_keyboard=True)


def plans_kb(plans: list[Plan]) -> InlineKeyboardMarkup:
    rows = []
    for p in plans:
        rows.append(
            [InlineKeyboardButton(text=texts.plan_row(p.name, p.price, p.duration_days, p.traffic_gb), callback_data=f"buy:{p.id}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pay_method_kb(plan_id: int, checkout_key: str = "") -> InlineKeyboardMarkup:
    suffix = f":{checkout_key}" if checkout_key else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 پرداخت آنلاین", callback_data=f"pay:{plan_id}:online{suffix}")],
            [InlineKeyboardButton(text=texts.BTN_COUPON, callback_data=f"coupon:{plan_id}")],
            [InlineKeyboardButton(text="👛 پرداخت از کیف پول", callback_data=f"pay:{plan_id}:wallet{suffix}")],
            [InlineKeyboardButton(text="« بازگشت به پلن‌ها", callback_data="plans:back")],
        ]
    )


def force_join_kb(channel: str, target: str = "menu") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"📢 عضویت در @{channel}", url=f"https://t.me/{channel}")],
            [InlineKeyboardButton(text=texts.BTN_FORCE_CHECK, callback_data=f"chkjoin:{target}")],
        ]
    )


def payment_kb(payment_id: int, link: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 پرداخت آنلاین", url=link)],
            [InlineKeyboardButton(text="🔄 بررسی پرداخت", callback_data=f"chk:{payment_id}")],
        ]
    )


def subs_kb(orders: list[Order]) -> InlineKeyboardMarkup:
    rows = []
    for o in orders:
        plan = o.plan
        name = plan.name if plan else "پلن حذف‌شده"
        rows.append([InlineKeyboardButton(text=f"📦 {name}", callback_data=f"sub:{o.id}")])
    rows.append([InlineKeyboardButton(text="🛒 خرید پلن جدید", callback_data="plans:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sub_detail_kb(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📄 دریافت کانفیگ‌ها", callback_data=f"cfg:{order_id}")],
            [InlineKeyboardButton(text="♻️ تمدید اشتراک", callback_data=f"renew:{order_id}")],
            [InlineKeyboardButton(text="« بازگشت", callback_data="subs:back")],
        ]
    )


def renew_method_kb(order_id: int, checkout_key: str = "") -> InlineKeyboardMarkup:
    suffix = f":{checkout_key}" if checkout_key else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 پرداخت آنلاین", callback_data=f"renewpay:{order_id}:online{suffix}")],
            [InlineKeyboardButton(text="👛 پرداخت از کیف پول", callback_data=f"renewpay:{order_id}:wallet{suffix}")],
            [InlineKeyboardButton(text="« بازگشت", callback_data=f"sub:{order_id}")],
        ]
    )


WALLET_AMOUNTS = [100000, 250000, 500000, 1000000]


def wallet_kb(
    checkout_key: str = "", *, checkout_keys: dict[int | str, str] | None = None
) -> InlineKeyboardMarkup:
    # A menu can contain several different purchases.  New handlers provide a
    # key per button; the old single-key API remains compatible for old code.
    keys = checkout_keys or {}
    rows = []
    for amount in WALLET_AMOUNTS:
        key = keys.get(amount, checkout_key)
        suffix = f":{key}" if key else ""
        rows.append([InlineKeyboardButton(text=f"{amount:,} تومان", callback_data=f"topup:{amount}{suffix}")])
    custom_key = keys.get("custom", checkout_key)
    custom_suffix = f":{custom_key}" if custom_key else ""
    rows.append([InlineKeyboardButton(text="✍️ مبلغ دلخواه", callback_data=f"topup:custom{custom_suffix}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_to_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="« بازگشت", callback_data="menu:back")]])
