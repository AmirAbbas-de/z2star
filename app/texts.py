"""متن‌های بات (فارسی)."""
from __future__ import annotations

import html as _html

DEFAULT_SHOP = "فروشگاه اشتراک VPN"

BTN_BUY = "🛒 خرید اشتراک"
BTN_MY_SUBS = "📦 اشتراک‌های من"
BTN_WALLET = "💰 کیف پول"
BTN_REFERRAL = "👥 معرفی به دوستان"
BTN_SUPPORT = "📞 پشتیبانی"
BTN_HELP = "ℹ️ راهنما"
BTN_CANCEL = "❌ انصراف"
BTN_TRIAL = "🎁 اشتراک آزمایشی رایگان"
BTN_COUPON = "🎟 کد تخفیف"
BTN_FORCE_CHECK = "✅ عضو شدم، بررسی کن"

MAIN_MENU = [[BTN_BUY, BTN_MY_SUBS], [BTN_WALLET, BTN_REFERRAL], [BTN_SUPPORT, BTN_HELP]]

TRIAL_OFF = "فعلا اشتراک آزمایشی غیرفعال است."
TRIAL_USED = "⚠️ هر کاربر فقط یک بار می‌تواند اشتراک آزمایشی بگیرد و شما قبلا استفاده کرده‌اید."
COUPON_PROMPT = (
    "🎟 <b>کد تخفیف</b>\n\n"
    "کد تخفیف خود را ارسال کنید.\n"
    "اگر کد ندارید، «❌ انصراف» را بزنید و از دکمه‌های پرداخت استفاده کنید."
)
COUPON_APPLIED = "✅ کد تخفیف با موفقیت اعمال شد!"

FORCE_STILL = "❌ هنوز عضو کانال نشده‌اید. اول عضو شوید و دوباره تلاش کنید."
FORCE_CHECK_ERROR = "⚠️ بررسی عضویت کانال فعلا ممکن نیست؛ لطفا کمی بعد دوباره تلاش کنید."


def force_join(channel: str) -> str:
    return (
        f"⚠️ برای استفاده از ربات، اول باید عضو کانال <b>@{esc(channel)}</b> شوید.\n\n"
        "پس از عضویت، دکمه «بررسی» را بزنید. 👇"
    )


CHOOSE_PLAN = "🛒 <b>یکی از پلن‌های زیر را انتخاب کنید:</b>"
NO_PLANS = "فعلا پلن فعالی برای فروش وجود ندارد. بعدا سر بزنید 🙏"
NO_SUBS = "شما فعلا اشتراک فعالی ندارید.\n\nاز «🛒 خرید اشتراک» می‌توانید پلن دلخواه را تهیه کنید."

CHOOSE_METHOD = "💳 <b>روش پرداخت را انتخاب کنید:</b>"


def esc(v) -> str:
    return _html.escape(str(v if v is not None else ""))


def welcome(shop: str, extra: str = "") -> str:
    text = f"👋 به <b>{esc(shop)}</b> خوش آمدید!\n\nاز منوی زیر انتخاب کنید 👇"
    if extra:
        # پیام مدیریت نباید HTML تلگرام را بشکند یا تگ دلخواه تزریق کند.
        text = f"👋 به <b>{esc(shop)}</b> خوش آمدید!\n\n{esc(extra)}\n\nاز منوی زیر انتخاب کنید 👇"
    return text


def welcome_plain(shop: str, extra: str = "") -> str:
    """نسخه بدون تگ برای پیش‌نمایش وب؛ Jinja خود خروجی را escape می‌کند."""
    text = f"👋 به {shop} خوش آمدید!\n\nاز منوی زیر انتخاب کنید 👇"
    if extra:
        text = f"👋 به {shop} خوش آمدید!\n\n{extra}\n\nاز منوی زیر انتخاب کنید 👇"
    return text


def plan_row(name: str, price: int, duration_days: int, traffic_gb: int) -> str:
    traffic = f"{traffic_gb}GB" if traffic_gb > 0 else "نامحدود"
    return f"{esc(name)} · {duration_days} روز · {traffic} · {price:,} تومان"


def plan_detail(
    name: str,
    description: str,
    price: int,
    duration_days: int,
    traffic_gb: int,
    limit_ip: int,
    balance: int,
    discount: int = 0,
    duration_hours: int | None = None,
) -> str:
    traffic = f"{traffic_gb} گیگابایت" if traffic_gb > 0 else "نامحدود"
    ip = f"{limit_ip} دستگاه" if limit_ip > 0 else "نامحدود"
    duration_txt = f"{duration_hours} ساعت" if duration_hours else f"{duration_days} روز"
    text = (
        f"📦 <b>{esc(name)}</b>\n\n"
        f"💰 قیمت: <b>{price:,} تومان</b>\n"
        f"📅 مدت اعتبار: <b>{duration_txt}</b>\n"
        f"📊 حجم: <b>{traffic}</b>\n"
        f"🔐 تعداد دستگاه: <b>{ip}</b>\n"
        f"👛 موجودی کیف پول شما: <b>{balance:,} تومان</b>"
    )
    if discount > 0:
        text += f"\n🎟 تخفیف: <b>{discount:,} تومان</b> → قابل پرداخت: <b>{price - discount:,} تومان</b>"
    if description:
        text += f"\n\n📝 {esc(description)}"
    return text


def pay_link_text(plan_name: str, price: int, track_id: int) -> str:
    return (
        f"🧾 <b>پرداخت سفارش</b>\n\n"
        f"📦 پلن: {esc(plan_name)}\n"
        f"💰 مبلغ: <b>{price:,} تومان</b>\n"
        f"🆔 شناسه تراکنش: <code>{track_id}</code>\n\n"
        "👇 برای پرداخت روی دکمه زیر بزنید. بعد از پرداخت، اشتراک به‌صورت خودکار فعال و برایتان ارسال می‌شود."
    )


def payment_successful(plan_name: str | None = None) -> str:
    if plan_name:
        return f"✅ پرداخت شما با موفقیت انجام شد و اشتراک «{esc(plan_name)}» فعال گردید. 🎉"
    return "✅ پرداخت شما با موفقیت انجام شد. 🎉"


PAYMENT_FAIL = "❌ پرداخت تایید نشد. اگر مبلغ کسر شده، طی ۷۲ ساعت به‌صورت خودکار برمی‌گردد."
PAYMENT_ALREADY = "ℹ️ این پرداخت قبلا تایید و پردازش شده است."

INSUFFICIENT = "❌ موجودی کیف پول شما برای این خرید کافی نیست.\nابتدا از بخش «💰 کیف پول» حساب خود را شارژ کنید."


def wallet_text(balance: int) -> str:
    return (
        f"💰 <b>کیف پول</b>\n\n"
        f"موجودی فعلی: <b>{balance:,} تومان</b>\n\n"
        "برای شارژ کیف پول، یکی از مبالغ زیر را انتخاب کنید:"
    )


def topup_prompt(min_topup: int) -> str:
    return f"💸 مبلغ شارژ را به <b>تومان</b> ارسال کنید (حداقل {min_topup:,} تومان).\n\nمثال: <code>200000</code>"


def topup_link_text(amount: int, track_id: int) -> str:
    return (
        f"🧾 <b>شارژ کیف پول</b>\n\n"
        f"💰 مبلغ: <b>{amount:,} تومان</b>\n"
        f"🆔 شناسه تراکنش: <code>{track_id}</code>\n\n"
        "👇 برای پرداخت روی دکمه زیر بزنید."
    )


def referral_text(link: str, invited: int, percent: int) -> str:
    return (
        "👥 <b>معرفی به دوستان</b>\n\n"
        f"با هر خرید دوستانی که با لینک شما وارد می‌شوند، <b>{percent}٪</b> مبلغ خریدشان به‌صورت خودکار به کیف پول شما اضافه می‌شود. 🎁\n\n"
        f"تعداد دوستان دعوت‌شده: <b>{invited}</b>\n\n"
        "🔗 لینک دعوت شما:\n"
        f"<code>{esc(link)}</code>"
    )


HELP = (
    "ℹ️ <b>راهنمای استفاده</b>\n\n"
    "۱. یکی از پلن‌ها را خریداری کنید؛ لینک اشتراک و کانفیگ‌ها به‌صورت خودکار ارسال می‌شود.\n\n"
    "۲. یک اپلیکیشن مناسب نصب کنید:\n"
    "• اندروید: v2rayNG، Nekobox، Hiddify\n"
    "• آیفون/آیپد: Streisand، Shadowrocket، V2Box\n"
    "• ویندوز: Nekoray، Hiddify\n"
    "• مک: V2Box، Hiddify\n\n"
    "۳. در اپلیکیشن از منوی + گزینه «Import from clipboard» را بزنید یا لینک اشتراک را اضافه کنید؛ کانفیگ‌ها به‌صورت خودکار به‌روز می‌شوند.\n\n"
    "💾 حجم و زمان مصرف باقی‌مانده را از بخش «📦 اشتراک‌های من» ببینید."
)


SUPPORT_PROMPT = "✍️ پیام یا مشکل خود را بنویسید و ارسال کنید. به‌زودی توسط پشتیبانی پاسخ می‌گیرید."
SUPPORT_SENT = "✅ پیام شما برای پشتیبانی ارسال شد. منتظر پاسخ بمانید."
SUPPORT_OFF = "برای ارتباط با پشتیبانی با این آی‌دی تماس بگیرید:"

CANCELED = "عملیات لغو شد."


def subs_intro(count: int) -> str:
    return f"📦 <b>اشتراک‌های شما ({count}):</b>\n\nیکی را انتخاب کنید تا جزئیات نمایش داده شود."


def sub_detail(plan_name: str, status_fa: str, expires_at: str, used_text: str) -> str:
    return (
        f"📦 <b>{esc(plan_name)}</b>\n\n"
        f"وضعیت: {status_fa}\n"
        f"📅 انقضا: <b>{expires_at}</b>\n"
        f"📊 مصرف: <b>{used_text}</b>"
    )


def used_text(used_bytes: int, total_gb: int) -> str:
    used_gb = used_bytes / 1024**3
    if total_gb > 0:
        return f"{used_gb:.2f} از {total_gb} گیگابایت"
    return f"{used_gb:.2f} گیگابایت (نامحدود)"


def configs_text(plan_name: str, sub_link: str | None, links: list[str]) -> str:
    parts = [f"⚙️ <b>کانفیگ‌های پلن {esc(plan_name)}</b>", ""]
    if sub_link:
        parts += ["🔗 <b>لینک اشتراک:</b>", f"<code>{_html.escape(sub_link)}</code>", ""]
    if links:
        parts.append("⚡️ <b>کانفیگ‌ها:</b>")
        for link in links:
            parts.append(f"<code>{_html.escape(link)}</code>")
    return "\n".join(parts)


STATUS_FA = {
    "pending": "⏳ در انتظار پرداخت",
    "paid": "✅ پرداخت شده (در حال فعال‌سازی)",
    "delivered": "🟢 فعال",
    "disabled": "⛔️ غیرفعال شده",
    "failed": "⚠️ خطا در فعال‌سازی",
    "canceled": "🚫 لغو شده",
}
