"""مدل‌های دیتابیس فروشگاه."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.config import now_utc
from app.database import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)  # آی‌دی تلگرام
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    first_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    balance: Mapped[int] = mapped_column(Integer, default=0)  # تومان
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    referral_code: Mapped[str] = mapped_column(String(16), unique=True)
    referred_by_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    first_purchase_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)

    orders: Mapped[list["Order"]] = relationship(back_populates="user")

    @property
    def full_name(self) -> str:
        return " ".join(x for x in [self.first_name, self.last_name] if x) or "—"


class Server(Base):
    """یک پنل 3x-ui."""

    __tablename__ = "servers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64))
    base_url: Mapped[str] = mapped_column(String(255))  # مثل https://panel.example.com:2053
    username: Mapped[str] = mapped_column(String(64))
    password: Mapped[str] = mapped_column(String(128))
    public_address: Mapped[str | None] = mapped_column(String(255), nullable=True)  # آدرس اتصال کاربران (اگر خالی باشد از دامنه پنل استفاده می‌شود)
    sub_base_url: Mapped[str | None] = mapped_column(String(255), nullable=True)  # مثل https://panel.example.com/sub
    verify_ssl: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)

    plans: Mapped[list["Plan"]] = relationship(back_populates="server")


class Plan(Base):
    """پلن فروش."""

    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    price: Mapped[int] = mapped_column(Integer, default=0)  # تومان
    duration_days: Mapped[int] = mapped_column(Integer, default=30)
    duration_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)  # اگر ست شود بر days اولویت دارد (برای اشتراک آزمایشی)
    traffic_gb: Mapped[int] = mapped_column(Integer, default=10)  # 0 = نامحدود
    server_id: Mapped[int] = mapped_column(ForeignKey("servers.id"))
    inbound_id: Mapped[int] = mapped_column(Integer)  # id اینباند در 3x-ui
    limit_ip: Mapped[int] = mapped_column(Integer, default=2)
    is_trial: Mapped[bool] = mapped_column(Boolean, default=False)  # پلن اشتراک آزمایشی رایگان
    auto_pick: Mapped[bool] = mapped_column(Boolean, default=False)  # انتخاب خودکار کم‌بارترین اینباند بین تارگت‌ها
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)

    server: Mapped[Server] = relationship(back_populates="plans")
    targets: Mapped[list["PlanTarget"]] = relationship(
        back_populates="plan", cascade="all, delete-orphan", order_by="PlanTarget.sort_order"
    )
    orders: Mapped[list["Order"]] = relationship(back_populates="plan")


class PlanTarget(Base):
    """اینباندهای یک پلن روی سرورها (برای فروش چندسروره خودکار)."""

    __tablename__ = "plan_targets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"))
    server_id: Mapped[int] = mapped_column(ForeignKey("servers.id"))
    inbound_id: Mapped[int] = mapped_column(Integer)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    plan: Mapped[Plan] = relationship(back_populates="targets")
    server: Mapped[Server] = relationship()


class Coupon(Base):
    """کد تخفیف."""

    __tablename__ = "coupons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True)
    percent: Mapped[int] = mapped_column(Integer, default=0)  # ۰ تا ۱۰۰
    fixed_amount: Mapped[int] = mapped_column(Integer, default=0)  # تومان (با درصد جمع نمی‌شود - اولویت با درصد)
    max_uses: Mapped[int] = mapped_column(Integer, default=0)  # 0 = نامحدود
    used_count: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)


class Order(Base):
    """سفارش اشتراک."""

    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"))
    # pending | paid | delivered | failed | canceled
    status: Mapped[str] = mapped_column(String(16), default="pending")
    amount: Mapped[int] = mapped_column(Integer, default=0)
    # اگر این سفارش «تمدید» یک سفارش قبلی باشد، آی‌دی سفارش اصلی
    renew_for_order_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # سرور/اینباندی که این سفارش روی آن فعال شده (برای فروش چندسروره و تمدید درست)
    server_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inbound_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # تخفیف
    discount: Mapped[int] = mapped_column(Integer, default=0)
    coupon_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_trial: Mapped[bool] = mapped_column(Boolean, default=False)
    remark: Mapped[str | None] = mapped_column(String(64), nullable=True)  # ایمیل کلاینت در 3x-ui
    client_uuid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sub_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reminded: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    user: Mapped[User] = relationship(back_populates="orders")
    plan: Mapped[Plan] = relationship(back_populates="orders")

    @property
    def is_subscription(self) -> bool:
        return self.status in ("delivered",) and self.client_uuid is not None


class Payment(Base):
    """پرداخت‌ها: آنلاین برای سفارش، شارژ کیف پول، یا پرداخت از کیف پول."""

    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    # online = پرداخت آنلاین سفارش | topup = شارژ کیف پول | wallet = پرداخت سفارش از کیف پول
    type: Mapped[str] = mapped_column(String(16))
    order_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    amount: Mapped[int] = mapped_column(Integer, default=0)
    track_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # trackId زیبال
    # pending | paid | canceled | failed
    status: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now_utc)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


DEFAULT_SETTINGS: dict[str, str] = {
    "shop_name": "فروشگاه اشتراک VPN",
    "welcome_message": "",
    "support_username": "",
    "channel_username": "",
    "referral_percent": "10",
    "zibal_merchant": "zibal",
    "zibal_test_mode": "1",
    "min_topup": "50000",
    "bot_username": "",
    "force_channel": "",  # یوزرنیم کانال بدون @؛ خالی = اجبار عضویت خاموش
    "trial_enabled": "0",  # 1 = اشتراک آزمایشی رایگان فعال
}


async def get_setting(session: AsyncSession, key: str, default: str = "") -> str:
    row = await session.get(Setting, key)
    if row is not None:
        return row.value or ""
    return DEFAULT_SETTINGS.get(key, default)


async def set_setting(session: AsyncSession, key: str, value: str) -> None:
    row = await session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value
