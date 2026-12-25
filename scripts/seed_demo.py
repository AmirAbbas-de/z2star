"""ساخت دیتای آزمایشی برای مشاهده پنل: python scripts/seed_demo.py"""
import asyncio
import random
import secrets
import sys
import uuid as uuidlib
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import now_utc  # noqa: E402
from app.database import init_db, get_session  # noqa: E402
from app.models import (  # noqa: E402
    DEFAULT_SETTINGS,
    Coupon,
    Order,
    Payment,
    Plan,
    Server,
    User,
    set_setting,
)

PLAN_NAMES = [
    ("یک‌ماهه ۲۰ گیگ", 99000, 30, 20),
    ("یک‌ماهه نامحدود", 169000, 30, 0),
    ("سه‌ماهه ۵۰ گیگ", 249000, 90, 50),
    ("تستی ۱ گیگ", 0, 1, 1),
]
FIRST_NAMES = ["علی", "سارا", "محمد", "نگار", "رضا", "مینا", "امیر", "پریسا", "حسین", "زهرا"]
USERNAMES = ["ali_r", "sara2024", "mohammadx", "negar_k", "reza_vpn", "mina_88", "amirz", "parisa_w", "hossein7", "zahra_t"]


async def main() -> None:
    await init_db()
    async with get_session() as session:
        # تنظیمات پیش‌فرض
        for key, value in DEFAULT_SETTINGS.items():
            await set_setting(session, key, value)
        # کد تخفیف نمونه
        coupon = (
            await session.execute(select(Coupon).where(Coupon.code == "WELCOME10"))
        ).scalar_one_or_none()
        if coupon is None:
            session.add(Coupon(code="WELCOME10", percent=10, is_active=True))
        await session.commit()

        existing = (await session.execute(select(Plan.id))).first()
        if existing:
            print("دیتای آزمایشی قبلا ساخته شده است")
            return

        server = Server(
            name="دبی - سرور اصلی",
            base_url="https://demo-panel.example.com:2053",
            username="demo",
            password="demo-password",
            public_address="connect.example.com",
            sub_base_url="https://demo-panel.example.com/sub",
            is_active=True,
        )
        session.add(server)
        await session.flush()

        plans = []
        for i, (name, price, days, gb) in enumerate(PLAN_NAMES):
            plan = Plan(
                name=name,
                price=price,
                duration_days=days,
                traffic_gb=gb,
                server_id=server.id,
                inbound_id=1,
                limit_ip=2,
                sort_order=i,
                is_active=True,
            )
            session.add(plan)
            plans.append(plan)
        await session.flush()

        users = []
        for i, (fname, uname) in enumerate(zip(FIRST_NAMES, USERNAMES)):
            user = User(
                id=100000000 + i,
                username=uname,
                first_name=fname,
                referral_code=secrets.token_hex(4),
                balance=random.choice([0, 0, 50000, 120000]),
                created_at=now_utc() - timedelta(days=random.randint(1, 60)),
            )
            session.add(user)
            users.append(user)
        await session.flush()

        # سفارش‌ها در ۱۴ روز اخیر برای نمودار
        for i in range(40):
            user = random.choice(users[:7])
            plan = random.choice(plans[:3])
            paid_at = now_utc() - timedelta(days=random.randint(0, 13), hours=random.randint(0, 20))
            order = Order(
                user_id=user.id,
                plan_id=plan.id,
                amount=plan.price,
                status="delivered",
                paid_at=paid_at,
                created_at=paid_at - timedelta(minutes=random.randint(3, 30)),
                expires_at=paid_at + timedelta(days=plan.duration_days),
                remark=f"tg{user.id}o{i + 1}",
                client_uuid=str(uuidlib.uuid4()),
                sub_id=secrets.token_hex(8),
            )
            session.add(order)
            await session.flush()
            ptype = random.choice(["online", "online", "topup", "wallet"])
            session.add(
                Payment(
                    user_id=user.id,
                    type=ptype,
                    order_id=order.id if ptype != "topup" else None,
                    amount=random.choice([50000, 100000, 250000]) if ptype == "topup" else order.amount,
                    track_id=random.randint(10**9, 10**10),
                    status="paid",
                    paid_at=paid_at,
                    created_at=order.created_at,
                )
            )
        await session.commit()
    print("✅ دیتای آزمایشی ساخته شد — ورود به پنل: admin / admin1234 (یا مقادیر .env)")


if __name__ == "__main__":
    asyncio.run(main())
