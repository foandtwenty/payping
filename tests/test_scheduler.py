from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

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
        self.edited: list[dict[str, Any]] = []
        self.deleted: list[int] = []
        self.fail_forbidden = fail_forbidden

    async def edit_message_text(self, **kwargs: Any) -> None:
        self.edited.append(kwargs)

    async def delete_message(self, *, chat_id: int, message_id: int) -> None:
        self.deleted.append(message_id)

    async def send_message(self, **kwargs: Any) -> Any:
        if self.fail_forbidden:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=kwargs["chat_id"], text=kwargs["text"]),
                message="Forbidden: bot was blocked by the user",
            )
        self.sent.append(kwargs)
        return SimpleNamespace(message_id=len(self.sent))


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
        assert "Промо-цена заканчивается через 3 дня" in body

        # Running again at 10:05 MSK must NOT duplicate
        assert await sched.run_once(datetime(2026, 12, 14, 7, 5, tzinfo=UTC)) == 0
        assert len(bot.sent) == 1

        # On Dec 16 at 10:00 MSK (day-of reminder): fires again cleanly
        assert await sched.run_once(datetime(2026, 12, 16, 7, 0, tzinfo=UTC)) == 1
        assert bot.sent[1]["text"].startswith("<b>Платежи сегодня, 16 декабря</b>")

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
        assert bot.sent[0]["text"].startswith("<b>Послезавтра спишется</b>")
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
            return await super().send_message(**kwargs)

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
            return await super().send_message(**kwargs)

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

    async def pay_after_query(*args):
        due = await original(*args)
        assert due
        await db.pay_subscription(await db.get_subscription(sub.id), 42)
        return due

    monkeypatch.setattr(db, "list_due_snoozes", pay_after_query)
    bot = FakeBot()
    assert await ReminderScheduler(bot, db).run_once(now) == 0
    assert not bot.sent
    assert not await original(now)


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


async def _manual_sub(db, chat_id=42, *, due=date(2027, 1, 10), period="monthly", name="Аренда"):
    await db.ensure_space(chat_id, "private")
    sub = await db.create_subscription(
        chat_id=chat_id,
        created_by_user_id=chat_id,
        created_by_name="А",
        name=name,
        amount_minor=5000000,
        currency="RUB",
        billing_period=period,
        next_billing_date=due,
        anchor_day=due.day,
        remind_days=[0],
    )
    await db.conn.execute(
        "UPDATE subscriptions SET created_at='2026-12-01T10:00:00+00:00', manual_payment=1 WHERE id=?",
        (sub.id,),
    )
    return await db.get_subscription(sub.id)


async def test_unpaid_manual_payment_is_reminded_again_after_due_date(db):
    sub = await _manual_sub(db)
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    # 10:00 MSK on each day from the due date to two weeks later.
    sent_on = []
    for day in range(10, 25):
        now = datetime(2027, 1, day, 7, 0, tzinfo=UTC)
        if await scheduler.run_once(now):
            sent_on.append(day)
        assert await scheduler.run_once(now) == 0  # never twice a day
    assert sent_on == [10, 11, 13, 17]
    overdue = bot.sent[1]
    assert overdue["text"].startswith("<b>Не оплачено</b>")
    assert "вчера, 10 января" in overdue["text"]
    buttons = [b.callback_data for row in overdue["reply_markup"].inline_keyboard for b in row]
    assert buttons == [f"sub:paid_rem:{sub.id}:2027-01-10", "rem:later"]
    # The payment was never moved forward without confirmation.
    assert (await db.get_subscription(sub.id)).next_billing_date == date(2027, 1, 10)


async def test_paid_or_snoozed_overdue_payment_is_not_reminded(db):
    paid = await _manual_sub(db, name="Оплаченный")
    snoozed = await _manual_sub(db, name="Отложенный")
    auto = await _manual_sub(db, name="Автосписание")
    await db.update_subscription(auto.id, manual_payment=False)
    await db.pay_subscription(paid, 42)
    await db.add_snooze(snoozed.id, 42, datetime(2027, 1, 11, 15, tzinfo=UTC), snoozed.next_billing_date)
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    assert await scheduler.run_once(datetime(2027, 1, 11, 7, 0, tzinfo=UTC)) == 0
    assert bot.sent == []


async def test_overdue_and_upcoming_share_one_digest(db):
    await _manual_sub(db, name="Аренда", due=date(2027, 1, 10))
    await _manual_sub(db, name="Интернет", due=date(2027, 1, 11))
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    assert await scheduler.run_once(datetime(2027, 1, 11, 7, 0, tzinfo=UTC)) == 1
    text = bot.sent[0]["text"]
    assert text.startswith("<b>Сегодня нужно оплатить</b>")
    assert text.index("Интернет") < text.index("<b>Не оплачено</b>") < text.index("Аренда")


async def test_scheduler_skips_chats_until_their_next_check(db, monkeypatch):
    for chat_id in (1, 2):
        await _manual_sub(db, chat_id, due=date(2027, 1, 20))
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    visited: list[int] = []
    original = scheduler._process_space

    async def spy(space, now):
        visited.append(space.chat_id)
        return await original(space, now)

    monkeypatch.setattr(scheduler, "_process_space", spy)
    morning = datetime(2027, 1, 15, 5, 0, tzinfo=UTC)  # 08:00 MSK, before reminder time
    await scheduler.run_once(morning)
    assert sorted(visited) == [1, 2]
    visited.clear()
    for minutes in (1, 30, 119):
        await scheduler.run_once(morning + timedelta(minutes=minutes))
    assert visited == []  # nothing to do before 10:00 MSK

    # Changing a payment or the reminder time makes only that chat due again.
    sub = (await db.list_subscriptions(2))[0]
    await db.update_subscription(sub.id, name="Новое имя")
    await scheduler.run_once(morning + timedelta(minutes=120 - 1))
    assert visited == [2]
    visited.clear()
    await db.update_space(1, reminder_hour=9)
    await scheduler.run_once(morning + timedelta(minutes=119))
    assert visited == [1]
    visited.clear()

    # Chat 1 is past its new 09:00 slot and already sleeps until midnight; chat 2 wakes at 10:00.
    await scheduler.run_once(morning + timedelta(hours=2))
    assert visited == [2]
    visited.clear()
    await scheduler.run_once(morning + timedelta(hours=10))
    assert visited == []
    await scheduler.run_once(datetime(2027, 1, 15, 21, 0, tzinfo=UTC))  # 00:00 MSK
    assert sorted(visited) == [1, 2]


async def test_failed_delivery_keeps_chat_due(db):
    await _manual_sub(db, due=date(2027, 1, 15))
    bot = FakeBot(fail_forbidden=True)
    scheduler = ReminderScheduler(bot, db)
    now = datetime(2027, 1, 15, 7, 0, tzinfo=UTC)
    assert await scheduler.run_once(now) == 0
    # Blocked chats are deactivated and no longer visited.
    assert await db.list_due_spaces(now) == []
    await db.ensure_space(42, "private")
    bot.fail_forbidden = False
    assert await scheduler.run_once(now) == 1


async def test_delivery_failure_alerts_owner_and_backs_off(db, monkeypatch):
    from unittest.mock import AsyncMock

    from aiogram.exceptions import TelegramBadRequest

    await _manual_sub(db)
    clock = [1000.0]
    monkeypatch.setattr("payping.scheduler.monotonic", lambda: clock[0])
    bot = FakeBot()
    send = bot.send_message
    bot.send_message = AsyncMock(side_effect=TelegramBadRequest(
        method=SendMessage(chat_id=42, text="private content"), message="private content"
    ))
    alerts = AsyncMock()
    scheduler = ReminderScheduler(bot, db, alerts=alerts)
    now = datetime(2027, 1, 10, 7, tzinfo=UTC)
    assert await scheduler.run_once(now) == 0
    assert await scheduler.run_once(now + timedelta(minutes=1)) == 0
    assert bot.send_message.await_count == 1
    assert alerts.send.await_count == 1
    assert "private content" not in repr(alerts.send.call_args)
    clock[0] += 300
    bot.send_message.side_effect = send
    assert await scheduler.run_once(now + timedelta(minutes=5)) == 1


async def _payment(db, chat_id: int, name: str, due: date, **fields):
    sub = await db.create_subscription(
        chat_id=chat_id, created_by_user_id=1, created_by_name="А", name=name, amount_minor=10000,
        currency="RUB", billing_period="monthly", next_billing_date=due, anchor_day=due.day,
        remind_days=[2, 0],
    )
    await db.conn.execute("UPDATE subscriptions SET created_at='2026-12-01T00:00:00+00:00'")
    return await db.update_subscription(sub.id, **fields) if fields else sub


async def test_reminder_in_chat_follows_the_calendar(db):
    """«Послезавтра» must not stay in the chat once it is «завтра»."""
    await db.ensure_space(1, "private")
    await _payment(db, 1, "Netflix", date(2026, 12, 18))
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)

    await scheduler.run_once(datetime(2026, 12, 16, 7, 0, tzinfo=UTC))  # 10:00 in Moscow
    assert "Послезавтра" in bot.sent[0]["text"] and "18 декабря" in bot.sent[0]["text"]

    await scheduler.run_once(datetime(2026, 12, 16, 21, 0, tzinfo=UTC))  # Midnight, 17 December
    (edit,) = bot.edited
    assert edit["message_id"] == 1 and len(bot.sent) == 1
    assert "Завтра" in edit["text"] and "ослезавтра" not in edit["text"]
    assert "18 декабря" in edit["text"] and edit["reply_markup"].inline_keyboard

    await scheduler.run_once(datetime(2026, 12, 17, 21, 0, tzinfo=UTC))  # Midnight, 18 December
    assert bot.deleted == [1]
    await scheduler.run_once(datetime(2026, 12, 18, 7, 0, tzinfo=UTC))
    assert len(bot.sent) == 2 and "Сегодня" in bot.sent[1]["text"]

    await scheduler.run_once(datetime(2026, 12, 18, 21, 0, tzinfo=UTC))  # Charged, 19 December
    assert bot.deleted == [1, 2] and len(bot.edited) == 1
    assert await db.get_reminder_message(1) is None


async def test_new_reminder_replaces_the_previous_one_and_keeps_its_payments(db):
    await db.ensure_space(1, "private")
    await _payment(db, 1, "Netflix", date(2026, 12, 18))
    await _payment(db, 1, "Spotify", date(2026, 12, 19))
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    await scheduler.run_once(datetime(2026, 12, 16, 7, 0, tzinfo=UTC))
    assert "Spotify" not in bot.sent[0]["text"]
    await scheduler.run_once(datetime(2026, 12, 17, 7, 0, tzinfo=UTC))
    assert bot.deleted == [1]
    text = bot.sent[1]["text"]
    assert "завтра, 18 декабря" in text and "послезавтра, 19 декабря" in text


async def test_paid_group_reminder_stays_as_a_receipt(db):
    await db.ensure_space(-1, "group")
    await db.ensure_space(1, "private")
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    for chat_id in (-1, 1):
        await _payment(db, chat_id, "Дом", date(2026, 12, 16), manual_payment=True)
    await scheduler.run_once(datetime(2026, 12, 16, 7, 0, tzinfo=UTC))
    for chat_id in (-1, 1):
        (sub,) = await db.list_subscriptions(chat_id)
        assert await db.pay_subscription(sub, 1)
    await scheduler.run_once(datetime(2026, 12, 16, 21, 0, tzinfo=UTC))
    private = next(i for i, kw in enumerate(bot.sent, 1) if kw["chat_id"] == 1)
    assert bot.deleted == [private] and not bot.edited
    # It can still be undone from the group, until the next reminder takes its place.
    receipt = await db.get_reminder_message(-1)
    assert receipt.message_id != private and await db.get_reminder_message(1) is None
    await _payment(db, -1, "Вода", date(2026, 12, 18))
    await scheduler.run_once(datetime(2026, 12, 18, 7, 0, tzinfo=UTC))
    assert (await db.get_reminder_message(-1)).message_id > receipt.message_id
    assert bot.deleted == [private]


async def test_temporary_telegram_error_postpones_the_refresh(db):
    from aiogram.exceptions import TelegramRetryAfter

    await _chat_with_screen(db)
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    await scheduler.run_once(datetime(2026, 12, 16, 7, 0, tzinfo=UTC))
    edit, seen = bot.edit_message_text, len(bot.edited)
    bot.edit_message_text = AsyncMock(side_effect=TelegramRetryAfter(
        method=SendMessage(chat_id=1, text="x"), message="Too Many Requests", retry_after=5
    ))
    await scheduler.run_once(datetime(2026, 12, 16, 21, 0, tzinfo=UTC))
    bot.edit_message_text = edit
    await scheduler.run_once(datetime(2026, 12, 16, 21, 6, tzinfo=UTC))
    later = bot.edited[seen:]
    assert {message["message_id"] for message in later} == {1, 500}
    assert all(message["text"].startswith("<b>Завтра") for message in later)


async def _chat_with_screen(db, name="Netflix", due=date(2026, 12, 18), **fields):
    """A private chat whose main screen was last used on 15 December."""
    from payping.models import Screen

    await db.ensure_space(1, "private")
    sub = await _payment(db, 1, name, due, **fields)
    shown = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    await db.save_screen(1, 0, Screen(message_id=500, sent_at=shown, shown_at=shown))
    return sub


async def test_reminder_is_separate_and_the_main_screen_stays_in_place(db):
    await _chat_with_screen(db)
    await _payment(db, 1, "Spotify", date(2026, 12, 25))
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)

    def screen():
        return [e["text"] for e in bot.edited if e["message_id"] == 500]

    assert await scheduler.run_once(datetime(2026, 12, 16, 7, 0, tzinfo=UTC)) == 1
    (reminder,) = bot.sent
    assert reminder["text"].startswith("<b>Послезавтра спишется</b>")
    assert "Мои платежи" not in reminder["text"] and "Spotify" not in reminder["text"]
    # The main screen says the same, with no buttons for it.
    (home,) = screen()
    assert home.startswith("<b>Послезавтра спишется</b>")
    assert home.index("Netflix") < home.index("Мои платежи") < home.index("Spotify")
    buttons = [b.callback_data for row in bot.edited[0]["reply_markup"].inline_keyboard for b in row]
    assert buttons == ["add:start", "nav:list:0", "nav:total", "nav:settings"]
    assert await scheduler.run_once(datetime(2026, 12, 16, 7, 1, tzinfo=UTC)) == 0

    await scheduler.run_once(datetime(2026, 12, 16, 21, 0, tzinfo=UTC))  # Midnight, 17 December
    await scheduler.run_once(datetime(2026, 12, 17, 21, 0, tzinfo=UTC))  # Midnight, 18 December
    assert [text.split("</b>")[0] for text in screen()[1:]] == [
        "<b>Завтра спишется", "<b>Сегодня спишется",
    ]
    assert await scheduler.run_once(datetime(2026, 12, 18, 7, 0, tzinfo=UTC)) == 1
    await scheduler.run_once(datetime(2026, 12, 18, 21, 0, tzinfo=UTC))  # Charged
    assert screen()[-1].startswith("<b>Мои платежи</b>")
    # Only the reminders come and go.
    assert bot.deleted == [1, 2] and len(bot.sent) == 2
    assert (await db.get_screen(1, 0)).message_id == 500


async def test_screen_moved_below_a_reminder_goes_back_at_midnight(db):
    from payping.models import Screen

    await _chat_with_screen(db)
    moved = datetime(2026, 12, 15, 13, 0, tzinfo=UTC)
    await db.save_screen(1, 0, Screen(message_id=600, anchor_id=500, sent_at=moved, shown_at=moved))
    bot = FakeBot()
    await ReminderScheduler(bot, db).run_once(datetime(2026, 12, 15, 21, 0, tzinfo=UTC))
    assert [e["message_id"] for e in bot.edited] == [500] and "Мои платежи" in bot.edited[0]["text"]
    assert bot.deleted == [600]
    screen = await db.get_screen(1, 0)
    assert (screen.message_id, screen.anchor_id) == (500, None)


async def test_unfinished_form_is_not_replaced_by_the_main_screen(db):
    await _chat_with_screen(db, manual_payment=True)
    now = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)
    await db.conn.execute(
        "INSERT INTO dialogs(storage_key, state, data, expires_at) VALUES (?,?,?,?)",
        ('{"chat_id": 1}', "AddSubStates:card", "{}", int((now + timedelta(days=1)).timestamp())),
    )
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    await scheduler.run_once(now)
    assert bot.sent[0]["text"].startswith("<b>Послезавтра нужно оплатить</b>")
    assert not bot.edited and not bot.deleted

    # The form is still open at midnight: the reminder stays true, the form stays in place.
    await scheduler.run_once(datetime(2026, 12, 16, 21, 0, tzinfo=UTC))
    assert [e["message_id"] for e in bot.edited] == [1] and not bot.deleted

    await db.conn.execute("DELETE FROM dialogs")
    await scheduler.run_once(datetime(2026, 12, 17, 21, 0, tzinfo=UTC))
    assert bot.deleted == [1] and await db.get_reminder_message(1) is None
    assert bot.edited[-1]["message_id"] == 500
    assert bot.edited[-1]["text"].startswith("<b>Сегодня нужно оплатить</b>")


async def test_ready_choices_do_not_hold_the_screen(db):
    """A list of buttons waits for no answer, so the main screen is renewed as usual."""
    await _chat_with_screen(db)
    now = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)
    await db.conn.execute(
        "INSERT INTO dialogs(storage_key, state, data, expires_at) VALUES (?,?,?,?)",
        (
            '{"chat_id": 1}',
            "EditSubStates:period_custom",
            '{"optional": true}',
            int((now + timedelta(days=1)).timestamp()),
        ),
    )
    bot = FakeBot()
    await ReminderScheduler(bot, db).run_once(now)
    assert [e["message_id"] for e in bot.edited] == [500] and "Мои платежи" in bot.edited[0]["text"]
    # The question is gone from the screen, so the next message is not its answer.
    async with db.conn.execute("SELECT COUNT(*) FROM dialogs") as cur:
        assert (await cur.fetchone())[0] == 0


async def test_switched_off_reminders_are_not_sent(db):
    sub = await _chat_with_screen(db)
    await _payment(db, 1, "Spotify", date(2026, 12, 19))
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    await scheduler.run_once(datetime(2026, 12, 16, 7, 0, tzinfo=UTC))
    await db.add_snooze(sub.id, 1, datetime(2026, 12, 16, 10, 0, tzinfo=UTC), sub.next_billing_date)
    await db.turn_reminders_off(1)
    await scheduler.run_once(datetime(2026, 12, 16, 7, 1, tzinfo=UTC))
    assert bot.deleted == [1] and await db.get_reminder_message(1) is None

    for day in (16, 17, 18, 19):
        for hour in (7, 10, 21):
            assert await scheduler.run_once(datetime(2026, 12, day, hour, tzinfo=UTC)) == 0
    # The main screen is still renewed and the passed payment still moves to the next month.
    assert len(bot.sent) == 1
    assert (await db.get_subscription(sub.id)).next_billing_date == date(2027, 1, 18)
    assert {e["message_id"] for e in bot.edited} == {500} and len(bot.edited) == 5

    # Choosing a time turns them on again.
    await db.update_space(1, reminder_hour=12, reminder_minute=0, reminder_mode=None)
    await _payment(db, 1, "Кино", date(2026, 12, 20))
    assert await scheduler.run_once(datetime(2026, 12, 20, 9, 0, tzinfo=UTC)) == 1
    assert "Кино" in bot.sent[-1]["text"]


async def test_main_screen_is_renewed_when_a_postponed_reminder_comes_back(db):
    from dataclasses import replace

    sub = await _chat_with_screen(db)
    postponed = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    await db.mark_reminders_sent([(sub.id, sub.next_billing_date, 2, "billing")])
    await db.add_snooze(sub.id, 1, postponed + timedelta(hours=3), sub.next_billing_date)
    await db.save_screen(1, 0, replace(await db.get_screen(1, 0), shown_at=postponed))
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    assert await scheduler.run_once(postponed + timedelta(hours=2)) == 0 and not bot.edited
    repeated = postponed + timedelta(hours=3)
    assert await scheduler.run_once(repeated) == 1
    (home,) = bot.edited
    assert home["message_id"] == 500 and "Отложено" not in home["text"]
    assert home["text"].startswith("<b>Послезавтра спишется</b>")
    # The chat waits for the next midnight again.
    assert await db.list_due_spaces(repeated + timedelta(minutes=1)) == []


async def test_long_reminder_is_removed_whole_when_switched_off(db):
    from payping.models import ReminderMessage

    sub = await _chat_with_screen(db)
    now = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)
    rows = f'[[{sub.id}, "2026-12-18", "billing"]]'
    content = f'{{"day": "2026-12-16", "items": {rows}, "extra": [7, 8]}}'
    await db.save_reminder_message(ReminderMessage(1, 9, now, content))
    await db.turn_reminders_off(1)
    bot = FakeBot()
    await ReminderScheduler(bot, db).run_once(now)
    assert sorted(bot.deleted) == [7, 8, 9] and not bot.sent


async def test_reminder_of_the_previous_release_gets_the_new_buttons(db):
    from payping.models import ReminderMessage

    sub = await _chat_with_screen(db)
    now = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
    await db.mark_reminders_sent([(sub.id, sub.next_billing_date, 2, "billing")])
    rows = f'[[{sub.id}, "2026-12-18", "billing"]]'
    content = f'{{"day": "2026-12-16", "items": {rows}, "extra": []}}'
    await db.save_reminder_message(ReminderMessage(1, 9, now, content))
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    assert await scheduler.run_once(now) == 0
    (edit,) = [e for e in bot.edited if e["message_id"] == 9]
    buttons = [b.callback_data for row in edit["reply_markup"].inline_keyboard for b in row]
    assert buttons == [f"sub:paid_rem:{sub.id}:2026-12-18", "rem:later"]


async def test_update_redraws_the_screens_once(tmp_path):
    from payping.models import Screen

    now = datetime(2026, 12, 16, 7, 0, tzinfo=UTC)

    async def start(*, previous_release=False):
        """What a start of the bot finds: when the screen was shown and how many chats are due."""
        db = Database(tmp_path / "payping.db")
        await db.connect()
        try:
            await db.ensure_space(1, "private")
            screen = await db.get_screen(1, 0)
            found = screen and screen.shown_at, len(await db.list_due_spaces(now))
            await db.save_screen(1, 0, Screen(message_id=500, sent_at=now, shown_at=now))
            for space, generation in await db.list_due_spaces(now):
                await db.set_next_check(space.chat_id, now + timedelta(hours=5), generation)
            if previous_release:
                await db.conn.execute("PRAGMA user_version = 0")
            return found
        finally:
            await db.close()

    await start(previous_release=True)
    assert await start() == (None, 1)
    assert await start() == (now, 0)


async def test_abandoned_form_gives_way_to_the_main_screen_without_payments(db):
    from payping.models import Screen

    await db.ensure_space(1, "private")
    shown = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    await db.save_screen(1, 0, Screen(message_id=500, owner_id=1, sent_at=shown, shown_at=shown))
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    await scheduler.run_once(datetime(2026, 12, 16, 21, 0, tzinfo=UTC))
    assert [edit["message_id"] for edit in bot.edited] == [500]
    assert bot.edited[0]["text"].startswith("<b>Привет!")
    # The welcome itself never gets outdated.
    await scheduler.run_once(datetime(2026, 12, 17, 21, 0, tzinfo=UTC))
    assert len(bot.edited) == 1 and not bot.sent


async def test_screen_in_use_at_midnight_is_refreshed_later(db):
    from dataclasses import replace

    await _chat_with_screen(db)
    used = datetime(2026, 12, 16, 20, 50, tzinfo=UTC)  # Ten minutes before midnight in Moscow
    await db.save_screen(1, 0, replace(await db.get_screen(1, 0), shown_at=used))
    bot = FakeBot()
    scheduler = ReminderScheduler(bot, db)
    await scheduler.run_once(datetime(2026, 12, 16, 21, 0, tzinfo=UTC))
    assert not bot.edited
    await scheduler.run_once(datetime(2026, 12, 16, 21, 21, tzinfo=UTC))
    assert [e["message_id"] for e in bot.edited] == [500]


async def test_group_announcement_is_not_refreshed(db):
    from payping.models import Screen

    await db.ensure_space(-1, "group")
    await _payment(db, -1, "Дом", date(2026, 12, 30))
    shown = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    for topic, static in ((0, False), (7, True)):
        await db.save_screen(
            -1, topic, Screen(message_id=500 + topic, is_static=static, shown_at=shown)
        )
    bot = FakeBot()
    bot.id, bot.get_me = 1, AsyncMock(return_value=SimpleNamespace(username="PayPingBot"))
    await ReminderScheduler(bot, db).run_once(datetime(2026, 12, 16, 21, 0, tzinfo=UTC))
    assert [edit["message_id"] for edit in bot.edited] == [500]
