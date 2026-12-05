from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from payping.db import Database
from payping.handlers import register_routers
from payping.models import BillingPeriod
from payping.scheduler import ReminderScheduler


class FakeBot:
    def __init__(self, *, fail_forbidden: bool = False) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail_forbidden = fail_forbidden

    async def send_message(self, **kwargs: Any) -> None:
        if self.fail_forbidden:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=kwargs["chat_id"], text=kwargs["text"]),
                message="Forbidden: bot was blocked by the user",
            )
        self.sent.append(kwargs)


@pytest.mark.asyncio
async def test_scheduler_batches_reminders_and_is_idempotent(tmp_path: Path) -> None:
    db = Database(tmp_path / "sched.db")
    await db.connect()
    try:
        space = await db.ensure_space(42, "private", "Kirill")
        # Create two subs due on 2026-12-16 with remind_days=[2, 0]
        s1 = await db.create_subscription(
            chat_id=space.chat_id,
            created_by_user_id=42,
            created_by_name="Kirill",
            name="ChatGPT",
            amount_minor=2000,
            currency="USD",
            billing_period=BillingPeriod.MONTHLY,
            next_billing_date=date(2026, 12, 16),
            anchor_day=16,
            remind_days=[2, 0],
            payment_method="Card A",
        )
        s2 = await db.create_subscription(
            chat_id=space.chat_id,
            created_by_user_id=42,
            created_by_name="Kirill",
            name="Google One",
            amount_minor=99000,
            currency="KZT",
            billing_period=BillingPeriod.MONTHLY,
            next_billing_date=date(2026, 12, 16),
            anchor_day=16,
            remind_days=[2, 0],
            promo_end_date=date(2026, 12, 17),
            promo_after_amount_minor=999000,
        )
        # Backdate created_at so they aren't treated as newly added after today's 10:00 slot
        await db.conn.execute(
            "UPDATE subscriptions SET created_at = '2026-12-01T00:00:00+00:00' WHERE id IN (?, ?)",
            (s1.id, s2.id),
        )
        await db.conn.commit()

        bot = FakeBot()
        sched = ReminderScheduler(bot=bot, db=db)  # type: ignore[arg-type]

        # 2026-12-14 09:59 MSK (= 06:59 UTC): too early
        assert await sched.run_once(datetime(2026, 12, 14, 6, 59, tzinfo=UTC)) == 0
        assert len(bot.sent) == 0

        # 2026-12-14 10:00 MSK (= 07:00 UTC): 2 days before Dec 16 + 3 days before promo Dec 17 -> 1 batched msg!
        assert await sched.run_once(datetime(2026, 12, 14, 7, 0, tzinfo=UTC)) == 1
        assert len(bot.sent) == 1
        body = bot.sent[0]["text"]
        assert "ChatGPT" in body
        assert "Google One" in body
        assert "Заканчивается промо-цена" in body

        # Running again at 10:05 MSK must NOT duplicate
        assert await sched.run_once(datetime(2026, 12, 14, 7, 5, tzinfo=UTC)) == 0
        assert len(bot.sent) == 1

        # On Dec 16 at 10:00 MSK (day-of reminder): fires again cleanly
        assert await sched.run_once(datetime(2026, 12, 16, 7, 0, tzinfo=UTC)) == 1
        assert "Сегодня:" in bot.sent[1]["text"]

        # On Dec 17 at 08:00 MSK: overdue Dec 16 subs auto-advance to Jan 16, 2027!
        await sched.run_once(datetime(2026, 12, 17, 5, 0, tzinfo=UTC))
        updated_s1 = await db.get_subscription(s1.id)
        assert updated_s1 is not None
        assert updated_s1.next_billing_date == date(2027, 1, 16)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_scheduler_snooze_and_blocked_deactivation(tmp_path: Path) -> None:
    db = Database(tmp_path / "snz.db")
    await db.connect()
    try:
        space = await db.ensure_space(99, "private", "User")
        sub = await db.create_subscription(
            chat_id=space.chat_id,
            created_by_user_id=99,
            created_by_name="User",
            name="Claude",
            amount_minor=2000,
            currency="USD",
            billing_period=BillingPeriod.MONTHLY,
            next_billing_date=date(2026, 12, 23),
            anchor_day=23,
            remind_days=[2, 0],
        )
        # Simulate the regular 2-day reminder having already been sent before user tapped Snooze
        await db.mark_reminder_sent(sub.id, date(2026, 12, 23), 2, kind="billing")
        fire_at = datetime(2026, 12, 21, 13, 0, tzinfo=UTC)
        await db.add_snooze(sub.id, space.chat_id, fire_at)

        bot = FakeBot()
        sched = ReminderScheduler(bot=bot, db=db)  # type: ignore[arg-type]
        assert await sched.run_once(datetime(2026, 12, 21, 12, 59, tzinfo=UTC)) == 0
        assert await sched.run_once(datetime(2026, 12, 21, 13, 1, tzinfo=UTC)) == 1
        assert "Отложенное напоминание" in bot.sent[0]["text"]
        assert await sched.run_once(datetime(2026, 12, 21, 13, 2, tzinfo=UTC)) == 0

        # Blocked bot deactivates the space
        await db.add_snooze(sub.id, space.chat_id, datetime(2026, 12, 21, 14, 0, tzinfo=UTC))
        blocked_bot = FakeBot(fail_forbidden=True)
        sched2 = ReminderScheduler(bot=blocked_bot, db=db)  # type: ignore[arg-type]
        await sched2.run_once(datetime(2026, 12, 21, 14, 1, tzinfo=UTC))
        reloaded = await db.get_space(space.chat_id)
        assert reloaded is not None
        assert reloaded.is_active is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_scheduler_skips_same_day_ping_for_newly_created_sub(tmp_path: Path) -> None:
    db = Database(tmp_path / "newsub.db")
    await db.connect()
    try:
        space = await db.ensure_space(77, "private", "NewUser")
        sub = await db.create_subscription(
            chat_id=space.chat_id,
            created_by_user_id=77,
            created_by_name="NewUser",
            name="Spotify",
            amount_minor=749,
            currency="USD",
            billing_period=BillingPeriod.MONTHLY,
            next_billing_date=date(2026, 12, 16),
            anchor_day=16,
            remind_days=[2, 0],
        )
        # Created at 14:00 MSK (= 11:00 UTC) on Dec 14, after 10:00 MSK reminder slot
        await db.conn.execute(
            "UPDATE subscriptions SET created_at = '2026-12-14T11:00:00+00:00' WHERE id = ?",
            (sub.id,),
        )
        await db.conn.commit()

        bot = FakeBot()
        sched = ReminderScheduler(bot=bot, db=db)  # type: ignore[arg-type]
        assert await sched.run_once(datetime(2026, 12, 14, 11, 5, tzinfo=UTC)) == 0
        # Still fires normally on Dec 16 at 10:00 MSK
        assert await sched.run_once(datetime(2026, 12, 16, 7, 0, tzinfo=UTC)) == 1
    finally:
        await db.close()


def test_dispatcher_registers_my_chat_member() -> None:
    dp = Dispatcher()
    register_routers(dp)
    used = dp.resolve_used_update_types()
    assert "message" in used
    assert "callback_query" in used
    assert "my_chat_member" in used
