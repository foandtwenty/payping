from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from payping.db import Database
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
        assert "<b>Сегодня списани" in bot.sent[1]["text"]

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
        assert "Напоминаю ещё раз" in bot.sent[0]["text"]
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


def test_dispatcher_registers_my_chat_member(dispatcher: Dispatcher) -> None:
    used = dispatcher.resolve_used_update_types()
    assert "message" in used
    assert "callback_query" in used
    assert "my_chat_member" in used


async def test_parallel_schedulers_split_large_batches_and_retry(db):
    import asyncio

    space = await db.ensure_space(42, "private")
    for idx in range(14):
        await db.create_subscription(
            chat_id=space.chat_id,
            created_by_user_id=42,
            created_by_name="А",
            name=f"№{idx} <дом>",
            amount_minor=2000,
            currency="USD",
            billing_period="monthly",
            next_billing_date=date(2027, 1, 31),
            anchor_day=31,
            remind_days=[0],
            note="&" * 200,
            payment_method="💳" * 80,
        )
    await db.conn.execute("UPDATE subscriptions SET created_at='2027-01-01T10:00:00+00:00'")
    bot = FakeBot()
    workers = [ReminderScheduler(bot, db) for _ in range(2)]
    now = datetime(2027, 1, 31, 8, tzinfo=UTC)
    ticks = await asyncio.gather(*(worker.run_once(now) for worker in workers))
    assert min(ticks) == 0 and max(ticks) == len(bot.sent) > 1
    assert all(len(msg["text"].encode("utf-16-le")) <= 8192 for msg in bot.sent)
    assert all("&lt;дом&gt;" in msg["text"] for msg in bot.sent)
    assert sum(msg["text"].count("&lt;дом&gt;") for msg in bot.sent) == 14
    await db.update_space(42, timezone="UTC")
    assert await workers[0].run_once(datetime(2027, 1, 31, 12, tzinfo=UTC)) == 0


@pytest.mark.parametrize("period", ["monthly", "once"])
async def test_snooze_across_local_midnight_keeps_original_occurrence(db, period):
    await db.ensure_space(42, "private")
    sub = await db.create_subscription(
        chat_id=42,
        created_by_user_id=42,
        created_by_name="А",
        name="Дом",
        amount_minor=100,
        currency="RUB",
        billing_period=period,
        next_billing_date=date(2027, 1, 31),
        anchor_day=31,
        remind_days=[],
    )
    fire = datetime(2027, 1, 31, 22, tzinfo=UTC)  # 01:00 on February 1 in Moscow
    await db.add_snooze(sub.id, 42, fire)
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    assert await scheduler.run_once(fire) == 1
    assert await scheduler.run_once(fire) == 0
    assert "31 января" in bot.sent[0]["text"]
    assert not (await db.get_subscription(sub.id)).is_paused
    await scheduler.run_once(datetime(2027, 2, 2, 3, tzinfo=UTC))
    rolled = await db.get_subscription(sub.id)
    assert not rolled.is_paused
    assert rolled.next_billing_date == (date(2027, 1, 31) if period == "once" else date(2027, 2, 28))


async def test_rate_limit_does_not_block_other_spaces_and_promo_has_no_payment_button(
    db, monkeypatch
):
    from aiogram.exceptions import TelegramRetryAfter

    clock = [1000.0]
    monkeypatch.setattr("payping.scheduler.monotonic", lambda: clock[0])
    now = datetime(2027, 3, 10, 9, tzinfo=UTC)
    for chat_id in (1, 2):
        await db.ensure_space(chat_id, "private")
        await db.create_subscription(
            chat_id=chat_id,
            created_by_user_id=chat_id,
            created_by_name="А",
            name="Дом",
            amount_minor=100,
            currency="RUB",
            billing_period="monthly",
            next_billing_date=date(2027, 3, 20),
            anchor_day=20,
            remind_days=[],
            promo_end_date=date(2027, 3, 13),
        )
    await db.conn.execute("UPDATE subscriptions SET created_at='2027-01-01T10:00:00+00:00'")

    class BusyBot(FakeBot):
        async def send_message(self, **kwargs):
            if kwargs["chat_id"] == 1 and clock[0] < 1100:
                raise TelegramRetryAfter(
                    method=SendMessage(chat_id=1, text="x"),
                    message="Flood control",
                    retry_after=100,
                )
            await super().send_message(**kwargs)

    bot = BusyBot()
    scheduler = ReminderScheduler(bot, db)
    assert await scheduler.run_once(now) == 1
    assert bot.sent[0]["chat_id"] == 2
    assert await scheduler.run_once(now) == 0
    clock[0] += 101
    assert await scheduler.run_once(now) == 1
    keyboard = bot.sent[-1]["reply_markup"].inline_keyboard
    callbacks = [btn.callback_data for row in keyboard for btn in row]
    assert len(keyboard) == 1 and len(callbacks) == 2
    assert callbacks[0].startswith("sub:view:")
    assert callbacks[1].startswith("sub:archive:")
    assert not any(cb.startswith(("sub:paid", "sub:snz")) for cb in callbacks)


async def test_scheduler_migrates_then_handles_forbidden_on_retry(db):
    from aiogram.exceptions import TelegramMigrateToChat

    from payping.keyboards import totals_kb

    old = await db.ensure_space(-1, "group")

    class MigratedBot(FakeBot):
        async def send_message(self, **kwargs):
            if kwargs["chat_id"] == -1:
                raise TelegramMigrateToChat(
                    method=SendMessage(chat_id=-1, text="x"),
                    message="migrated",
                    migrate_to_chat_id=-100,
                )
            await super().send_message(**kwargs)

    scheduler = ReminderScheduler(MigratedBot(fail_forbidden=True), db)
    assert not await scheduler._send_safe(old, "Напоминание", totals_kb())
    assert await db.get_space(-1) is None
    assert not (await db.get_space(-100)).is_active


async def test_payment_while_loading_due_snoozes_does_not_notify_next_cycle(db, monkeypatch):
    now = datetime(2027, 1, 16, 10, tzinfo=UTC)
    await db.ensure_space(42, "private")
    sub = await db.create_subscription(
        chat_id=42, created_by_user_id=42, created_by_name="А", name="Дом",
        amount_minor=100, currency="RUB", billing_period="monthly",
        next_billing_date=now.date(), anchor_day=16, remind_days=[],
    )
    await db.add_snooze(sub.id, 42, now)
    original = db.list_due_snoozes

    async def pay_after_query(now_utc):
        due = await original(now_utc)
        assert due
        await db.pay_subscription(await db.get_subscription(sub.id), 42)
        return due

    monkeypatch.setattr(db, "list_due_snoozes", pay_after_query)
    bot = FakeBot()
    assert await ReminderScheduler(bot, db).run_once(now) == 0
    assert not bot.sent


async def test_custom_period_rolls_over_and_sends_reminder_once(db):
    await db.ensure_space(42, "private")
    sub = await db.create_subscription(
        chat_id=42,
        created_by_user_id=42,
        created_by_name="А",
        name="Парковка",
        amount_minor=30000,
        currency="RUB",
        billing_period="every:3:days",
        next_billing_date=date(2027, 1, 1),
        anchor_day=1,
        remind_days=[2, 0],
    )
    await db.conn.execute("UPDATE subscriptions SET created_at='2026-12-01T10:00:00+00:00'")
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    jan_5 = datetime(2027, 1, 5, 10, tzinfo=UTC)
    assert await scheduler.run_once(jan_5) == 1
    assert (await db.get_subscription(sub.id)).next_billing_date == date(2027, 1, 7)
    assert "7 янв" in bot.sent[0]["text"]
    assert await scheduler.run_once(jan_5) == 0


async def test_group_topic_failure_does_not_send_details_or_fall_back(db):
    from aiogram.exceptions import TelegramBadRequest

    class MissingTopicBot(FakeBot):
        async def send_message(self, **kwargs):
            await super().send_message(**kwargs)
            raise TelegramBadRequest(
                method=SendMessage(chat_id=-5, text="x"), message="message thread not found"
            )

    await db.ensure_space(-5, "supergroup", thread_id=12)
    sub = await db.create_subscription(
        chat_id=-5,
        created_by_user_id=42,
        created_by_name="А",
        name="Интернет",
        amount_minor=100,
        currency="RUB",
        billing_period="monthly",
        next_billing_date=date(2027, 1, 31),
        anchor_day=31,
        remind_days=[0],
        note="Не для рассылки",
        payment_method="Семейная карта",
    )
    await db.conn.execute("UPDATE subscriptions SET created_at='2026-12-01T10:00:00+00:00'")
    bot = MissingTopicBot()
    scheduler = ReminderScheduler(bot, db)
    jan_31 = datetime(2027, 1, 31, 10, tzinfo=UTC)
    assert await scheduler.run_once(jan_31) == 0
    assert await scheduler.run_once(jan_31) == 0
    assert [item["message_thread_id"] for item in bot.sent] == [12]
    assert (
        "Не для рассылки" not in bot.sent[0]["text"] and "Семейная карта" not in bot.sent[0]["text"]
    )
    assert (await db.get_space(-5)).thread_id == 12
    assert not await db.was_reminder_sent(sub.id, sub.next_billing_date, 0)


class BrokenChatBot(FakeBot):
    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    async def send_message(self, **kwargs: Any) -> None:
        from aiogram.exceptions import TelegramBadRequest

        raise TelegramBadRequest(
            method=SendMessage(chat_id=kwargs["chat_id"], text=kwargs["text"]),
            message=self.message,
        )


@pytest.mark.asyncio
async def test_undeliverable_snooze_is_dropped_and_missing_chat_deactivated(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "stuck.db")
    await db.connect()
    try:
        space = await db.ensure_space(-500, "supergroup", "Дом")
        await db.update_space(space.chat_id, thread_id=7)
        sub = await db.create_subscription(
            chat_id=space.chat_id,
            created_by_user_id=1,
            created_by_name="User",
            name="VPN",
            amount_minor=1000,
            currency="RUB",
            billing_period=BillingPeriod.MONTHLY,
            next_billing_date=date(2026, 12, 23),
            anchor_day=23,
            remind_days=[0],
        )
        await db.add_snooze(sub.id, space.chat_id, datetime(2026, 12, 21, 13, 0, tzinfo=UTC))
        sched = ReminderScheduler(
            bot=BrokenChatBot("Bad Request: message thread not found"), db=db  # type: ignore[arg-type]
        )
        await sched.run_once(datetime(2026, 12, 21, 13, 1, tzinfo=UTC))
        assert sub.id in await db.snoozed_subscriptions(
            space.chat_id, datetime(2026, 12, 21, tzinfo=UTC)
        )
        sched._retry_after.clear()
        await sched.run_once(datetime(2026, 12, 22, 2, 0, tzinfo=UTC))
        assert await db.list_due_snoozes(datetime(2026, 12, 23, tzinfo=UTC)) == []

        sched = ReminderScheduler(
            bot=BrokenChatBot("Bad Request: chat not found"), db=db  # type: ignore[arg-type]
        )
        await db.add_snooze(sub.id, space.chat_id, datetime(2026, 12, 22, 13, 0, tzinfo=UTC))
        await sched.run_once(datetime(2026, 12, 22, 13, 1, tzinfo=UTC))
        reloaded = await db.get_space(space.chat_id)
        assert reloaded is not None and not reloaded.is_active
    finally:
        await db.close()
