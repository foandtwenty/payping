from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramRetryAfter,
)

from payping.dates import days_until, roll_forward_to_date
from payping.db import Database
from payping.formatting import (
    DueReminderItem,
    format_reminder_digest,
    format_snooze_reminder,
)
from payping.keyboards import reminder_actions_kb
from payping.models import Space, Subscription

logger = logging.getLogger(__name__)

PROMO_REMIND_DAYS = (3, 0)


def _safe_zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("Europe/Moscow")


class ReminderScheduler:
    def __init__(self, bot: Bot, db: Database, interval_seconds: int = 30) -> None:
        self._bot = bot
        self._db = db
        self._interval = max(5, interval_seconds)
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
            except Exception:
                logger.exception("Unhandled error in reminder scheduler tick")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
            except TimeoutError:
                pass

    async def run_once(self, now_utc: datetime | None = None) -> int:
        """Process one tick of scheduled and snoozed reminders. Returns messages sent."""
        now = (now_utc or datetime.now(UTC)).astimezone(UTC)
        sent_count = 0

        spaces = await self._db.list_active_spaces()
        for space in spaces:
            try:
                if await self._process_space(space, now):
                    sent_count += 1
                    await asyncio.sleep(0.05)
            except Exception:
                logger.exception("Error processing space chat_id=%s", space.chat_id)

        sent_count += await self._process_snoozes(now)
        return sent_count

    async def _process_space(self, space: Space, now_utc: datetime) -> bool:
        tz = _safe_zone(space.timezone)
        now_local = now_utc.astimezone(tz)
        today = now_local.date()

        subs = await self._db.list_subscriptions(space.chat_id)
        if not subs:
            return False

        # 1. Auto-advance recurring subscriptions whose billing date has strictly passed.
        refreshed_subs: list[Subscription] = []
        for sub in subs:
            if sub.is_paused:
                continue
            if sub.next_billing_date < today:
                if sub.is_recurring:
                    new_date = roll_forward_to_date(
                        sub.next_billing_date,
                        sub.billing_period,
                        sub.anchor_day,
                        today,
                    )
                    updated = await self._db.update_subscription(
                        sub.id, next_billing_date=new_date
                    )
                    if updated:
                        sub = updated
                else:
                    # One-time payment in the past: pause automatically so it doesn't linger.
                    await self._db.update_subscription(sub.id, is_paused=True)
                    continue
            refreshed_subs.append(sub)

        if not refreshed_subs:
            return False

        # 2. Check whether we have reached today's reminder wall-clock time in this space's TZ.
        reminder_dt_today = datetime.combine(
            today,
            time(space.reminder_hour, space.reminder_minute),
            tzinfo=tz,
        )
        if now_local < reminder_dt_today:
            return False

        # 3. Collect all due billing & promo reminders not yet sent.
        due_items: list[DueReminderItem] = []
        for sub in refreshed_subs:
            created_local = datetime.fromisoformat(sub.created_at).astimezone(tz)
            # Avoid immediately pinging a subscription created *after* today's reminder slot.
            if created_local >= reminder_dt_today:
                continue

            d_left = days_until(sub.next_billing_date, today)
            if d_left in sub.remind_days:
                already = await self._db.was_reminder_sent(
                    sub.id, sub.next_billing_date, d_left, kind="billing"
                )
                if not already:
                    due_items.append(
                        DueReminderItem(sub=sub, days_before=d_left, kind="billing")
                    )

            if sub.promo_end_date is not None:
                p_left = days_until(sub.promo_end_date, today)
                if p_left in PROMO_REMIND_DAYS:
                    already_p = await self._db.was_reminder_sent(
                        sub.id, sub.promo_end_date, p_left, kind="promo"
                    )
                    if not already_p:
                        due_items.append(
                            DueReminderItem(sub=sub, days_before=p_left, kind="promo")
                        )

        if not due_items:
            return False

        text = format_reminder_digest(due_items, today)
        unique_subs: list[Subscription] = []
        seen_ids: set[int] = set()
        for item in due_items:
            if item.sub.id not in seen_ids:
                seen_ids.add(item.sub.id)
                unique_subs.append(item.sub)

        delivered = await self._send_safe(
            space,
            text,
            reply_markup=reminder_actions_kb(unique_subs),
        )
        if delivered:
            for item in due_items:
                target_date = (
                    item.sub.promo_end_date
                    if (item.kind == "promo" and item.sub.promo_end_date is not None)
                    else item.sub.next_billing_date
                )
                await self._db.mark_reminder_sent(
                    item.sub.id, target_date, item.days_before, kind=item.kind
                )
        return delivered

    async def _process_snoozes(self, now_utc: datetime) -> int:
        sent = 0
        due_snoozes = await self._db.list_due_snoozes(now_utc)
        for snz in due_snoozes:
            sub = await self._db.get_subscription(snz.subscription_id)
            space = await self._db.get_space(snz.chat_id)
            if sub is None or space is None or not space.is_active or sub.is_paused:
                await self._db.mark_snooze_fired(snz.id)
                continue
            tz = _safe_zone(space.timezone)
            today = now_utc.astimezone(tz).date()
            text = format_snooze_reminder(sub, today)
            delivered = await self._send_safe(
                space,
                text,
                reply_markup=reminder_actions_kb([sub]),
            )
            if delivered:
                await self._db.mark_snooze_fired(snz.id)
                sent += 1
                await asyncio.sleep(0.05)
        return sent

    async def _send_safe(self, space: Space, text: str, reply_markup: object) -> bool:
        kwargs: dict[str, object] = {
            "chat_id": space.chat_id,
            "text": text,
            "reply_markup": reply_markup,
        }
        if space.thread_id is not None:
            kwargs["message_thread_id"] = space.thread_id

        try:
            await self._bot.send_message(**kwargs)  # type: ignore[arg-type]
            return True
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after)
            try:
                await self._bot.send_message(**kwargs)  # type: ignore[arg-type]
                return True
            except TelegramAPIError as retry_exc:
                logger.warning("Retry send failed for chat=%s: %s", space.chat_id, retry_exc)
                return False
        except TelegramMigrateToChat as exc:
            new_id = exc.migrate_to_chat_id
            logger.info("Migrating chat %s -> %s", space.chat_id, new_id)
            await self._db.migrate_chat(space.chat_id, new_id)
            kwargs["chat_id"] = new_id
            kwargs.pop("message_thread_id", None)
            try:
                await self._bot.send_message(**kwargs)  # type: ignore[arg-type]
                return True
            except TelegramAPIError as mig_exc:
                logger.warning("Send after migration failed for chat=%s: %s", new_id, mig_exc)
                return False
        except TelegramForbiddenError:
            logger.info("Bot blocked/removed in chat=%s; deactivating space", space.chat_id)
            await self._db.update_space(space.chat_id, is_active=0)
            return False
        except TelegramBadRequest as exc:
            if space.thread_id is not None and "thread" in str(exc).lower():
                logger.info("Clearing invalid thread_id for chat=%s", space.chat_id)
                await self._db.update_space(space.chat_id, thread_id=None)
                kwargs.pop("message_thread_id", None)
                try:
                    await self._bot.send_message(**kwargs)  # type: ignore[arg-type]
                    return True
                except TelegramAPIError:
                    return False
            logger.warning("TelegramBadRequest for chat=%s: %s", space.chat_id, exc)
            return False
        except TelegramAPIError as exc:
            logger.warning("Unexpected send failure for chat=%s: %s", space.chat_id, exc)
            return False
