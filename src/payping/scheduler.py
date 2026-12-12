from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from time import monotonic

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardMarkup

from payping.dates import days_until, roll_forward_to_date, space_zone
from payping.db import Database
from payping.formatting import (
    DueReminderItem,
    format_reminder_digest,
    format_snooze_reminder,
)
from payping.keyboards import reminder_actions_kb
from payping.models import Space, Subscription
from payping.monitoring import OwnerAlerts, touch_heartbeat

logger = logging.getLogger(__name__)

SNOOZE_GIVE_UP_AFTER = timedelta(hours=12)

PROMO_REMIND_DAYS = (3, 0)

# Days after the due date to remind again about a payment nobody marked as paid.
OVERDUE_REMIND_DAYS = (1, 3, 7)

# How soon to try a chat again after its processing raised an error.
RETRY_FAILED_SPACE = timedelta(minutes=5)


@dataclass(slots=True)
class SpaceOutcome:
    next_check: datetime
    sent: int = 0
    own_updates: int = 0


class ReminderScheduler:
    def __init__(
        self,
        bot: Bot,
        db: Database,
        interval_seconds: int = 30,
        *,
        alerts: OwnerAlerts | None = None,
        heartbeat_path: Path | None = None,
    ) -> None:
        self._bot = bot
        self._db = db
        self._alerts = alerts
        self._heartbeat_path = heartbeat_path
        self._interval = max(5, interval_seconds)
        self._retry_after: dict[int, float] = {}
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop(), name="payping-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        logger.info("Reminder scheduler started (interval=%ss)", self._interval)
        while not self._stop_event.is_set():
            try:
                await self.run_once()
            except Exception as exc:
                logger.exception("Unhandled error in reminder scheduler tick")
                if self._alerts is not None:
                    await self._alerts.error("напоминания", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
            except TimeoutError:
                pass

    async def run_once(self, now_utc: datetime | None = None) -> int:
        """Process one tick of scheduled and snoozed reminders. Returns messages sent."""
        async with self._db.scheduler_slot() as acquired:
            if not acquired:
                return 0
            sent = await self._tick((now_utc or datetime.now(UTC)).astimezone(UTC))
            if self._heartbeat_path is not None:
                touch_heartbeat(self._heartbeat_path)
            return sent

    async def _tick(self, now: datetime) -> int:
        await self._db.prune_dialogs(int(now.timestamp()))
        sent_count = 0

        # Only chats whose next check time has come; a change to a chat's payments or
        # settings makes it due again (see SCHEDULE_STATEMENTS in db.py).
        for space, generation in await self._db.list_due_spaces(now):
            try:
                outcome = await self._process_space(space, now)
            except Exception as exc:
                logger.exception("Error processing space chat_id=%s", space.chat_id)
                if self._alerts is not None:
                    await self._alerts.error("напоминания чата", exc)
                await self._db.set_next_check(space.chat_id, now + RETRY_FAILED_SPACE, generation)
                continue
            if outcome.sent:
                sent_count += outcome.sent
                await asyncio.sleep(0.05)
            await self._db.set_next_check(
                space.chat_id, outcome.next_check, generation + outcome.own_updates
            )

        sent_count += await self._process_snoozes(now)
        return sent_count

    async def _process_space(self, space: Space, now_utc: datetime) -> SpaceOutcome:
        tz = space_zone(space.timezone)
        now_local = now_utc.astimezone(tz)
        today = now_local.date()
        reminder_dt_today = datetime.combine(
            today,
            time(space.reminder_hour, space.reminder_minute),
            tzinfo=tz,
        )
        # Nothing changes for this chat before its reminder time or the next local midnight.
        next_midnight = datetime.combine(today + timedelta(days=1), time.min, tzinfo=tz)
        outcome = SpaceOutcome(
            next_check=reminder_dt_today if now_local < reminder_dt_today else next_midnight
        )

        subs = await self._db.list_subscriptions(space.chat_id)
        if not subs:
            outcome.next_check = next_midnight
            return outcome

        # 1. Auto-advance recurring subscriptions whose billing date has strictly passed.
        snoozed = await self._db.snoozed_subscriptions(space.chat_id, datetime.combine(today, time.min, tzinfo=tz))
        refreshed_subs: list[Subscription] = []
        for sub in subs:
            if sub.is_paused:
                continue
            if (
                sub.next_billing_date < today
                and sub.id not in snoozed
                and not sub.requires_confirmation
            ):
                new_date = roll_forward_to_date(
                    sub.next_billing_date, sub.billing_period, sub.anchor_day, today
                )
                if new_date < today:
                    continue
                updated = await self._db.update_subscription(
                    sub.id, expected=sub, next_billing_date=new_date
                )
                if updated is None:
                    continue
                outcome.own_updates += 1
                sub = updated
            refreshed_subs.append(sub)

        if not refreshed_subs:
            return outcome

        # 2. Check whether we have reached today's reminder wall-clock time in this space's TZ.
        if now_local < reminder_dt_today:
            return outcome

        # 3. Collect all due billing, overdue & promo reminders not yet sent.
        sent_keys = await self._db.reminders_sent_for_day(space.chat_id, today)
        due_items: list[DueReminderItem] = []
        for sub in refreshed_subs:
            created_local = datetime.fromisoformat(sub.created_at).astimezone(tz)
            # Avoid immediately pinging a subscription created *after* today's reminder slot.
            if created_local >= reminder_dt_today:
                continue

            d_left = days_until(sub.next_billing_date, today)
            if (
                sub.id not in snoozed
                and d_left in sub.remind_days
                and (sub.id, sub.next_billing_date.isoformat(), d_left, "billing") not in sent_keys
            ):
                due_items.append(DueReminderItem(sub=sub, days_before=d_left, kind="billing"))

            # A payment nobody marked as paid: remind again a few days after the due date.
            if (
                sub.requires_confirmation
                and sub.id not in snoozed
                and -d_left in OVERDUE_REMIND_DAYS
                and (sub.id, sub.next_billing_date.isoformat(), d_left, "overdue") not in sent_keys
            ):
                due_items.append(DueReminderItem(sub=sub, days_before=d_left, kind="overdue"))

            if sub.promo_end_date is not None:
                p_left = days_until(sub.promo_end_date, today)
                if (
                    p_left in PROMO_REMIND_DAYS
                    and (sub.id, sub.promo_end_date.isoformat(), p_left, "promo") not in sent_keys
                ):
                    due_items.append(DueReminderItem(sub=sub, days_before=p_left, kind="promo"))

        if not due_items:
            return outcome

        batch: list[DueReminderItem] = []
        for item in due_items:
            if batch and (
                len(batch) >= 20
                or len(format_reminder_digest([*batch, item], today, include_details=not space.is_group).encode("utf-16-le")) > 8192
            ):
                if not await self._deliver_batch(space, batch, today):
                    outcome.next_check = now_utc
                    return outcome
                outcome.sent += 1
                batch = []
            batch.append(item)
        if await self._deliver_batch(space, batch, today):
            outcome.sent += 1
        else:
            outcome.next_check = now_utc
        return outcome

    async def _deliver_batch(self, space: Space, batch: list[DueReminderItem], today: date) -> bool:
        subs = {item.sub.id: item.sub for item in batch}
        billing_ids = {item.sub.id for item in batch if item.kind in {"billing", "overdue"}}
        if not await self._send_safe(
            space,
            format_reminder_digest(batch, today, include_details=not space.is_group),
            reminder_actions_kb(list(subs.values()), billing_ids),
        ):
            return False
        delivered = []
        for item in batch:
            target = item.sub.promo_end_date if item.kind == "promo" else item.sub.next_billing_date
            assert target is not None
            delivered.append((item.sub.id, target, item.days_before, item.kind))
        await self._db.mark_reminders_sent(delivered)
        return True

    async def _process_snoozes(self, now_utc: datetime) -> int:
        sent = 0
        due_snoozes = await self._db.list_due_snoozes(now_utc)
        for snz in due_snoozes:
            space = await self._db.get_space(snz.chat_id)
            if space is None:
                # A concurrent migration can move this row to a new chat for the next tick.
                continue
            if not space.is_active:
                await self._db.mark_snooze_fired(snz.id)
                continue
            sub = await self._db.pending_snooze_subscription(snz)
            if sub is None:
                await self._db.mark_snooze_fired(snz.id)
                continue
            tz = space_zone(space.timezone)
            today = now_utc.astimezone(tz).date()
            text = format_snooze_reminder(sub, today, include_details=not space.is_group)
            delivered = await self._send_safe(
                space,
                text,
                reply_markup=reminder_actions_kb([sub]),
            )
            if delivered:
                await self._db.mark_snooze_fired(snz.id, delivered_at=now_utc)
                sent += 1
                await asyncio.sleep(0.05)
            elif now_utc - snz.fire_at_utc >= SNOOZE_GIVE_UP_AFTER:
                # A snooze that cannot be delivered must not keep the payment out of the
                # regular reminders and auto-advance forever.
                logger.warning("Dropping undeliverable snooze %s in chat %s", snz.id, snz.chat_id)
                await self._db.mark_snooze_fired(snz.id)
        return sent

    async def _send_safe(self, space: Space, text: str, reply_markup: InlineKeyboardMarkup) -> bool:
        chat_id, thread_id = space.chat_id, space.thread_id
        for _ in range(3):
            if self._retry_after.get(chat_id, 0) > monotonic():
                return False
            self._retry_after.pop(chat_id, None)
            try:
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=reply_markup,
                    message_thread_id=thread_id,
                )
                return True
            except TelegramMigrateToChat as exc:
                await self._db.migrate_chat(chat_id, exc.migrate_to_chat_id)
                chat_id = exc.migrate_to_chat_id
                if thread_id is not None:
                    return False
            except TelegramForbiddenError:
                await self._db.update_space(chat_id, is_active=0)
                return False
            except TelegramRetryAfter as exc:
                self._retry_after[chat_id] = monotonic() + exc.retry_after
                return False
            except TelegramBadRequest as exc:
                if "chat not found" in str(exc).lower():
                    logger.warning("Chat %s no longer exists, deactivating", chat_id)
                    await self._db.update_space(chat_id, is_active=0)
                    return False
                await self._report_delivery_failure(chat_id, exc)
                return False
            except TelegramAPIError as exc:
                await self._report_delivery_failure(chat_id, exc)
                return False
        return False

    async def _report_delivery_failure(self, chat_id: int, exc: TelegramAPIError) -> None:
        kind = type(exc).__name__
        logger.warning("Reminder delivery failed for chat %s (%s)", chat_id, kind)
        self._retry_after[chat_id] = monotonic() + RETRY_FAILED_SPACE.total_seconds()
        if self._alerts is not None:
            await self._alerts.send(
                f"reminder_delivery:{kind}",
                "не удалось доставить напоминание",
                f"Чат {chat_id}. Ошибка Telegram: {kind}. Повторю через несколько минут.",
            )
