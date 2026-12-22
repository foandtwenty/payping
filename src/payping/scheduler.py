from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from time import monotonic
from zlib import crc32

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
from payping.formatting import format_reminder_digest
from payping.keyboards import reminder_actions_kb
from payping.models import DueReminderItem, ReminderMessage, Screen, Space, Subscription
from payping.monitoring import OwnerAlerts, touch_heartbeat
from payping.rates import FxRatesService
from payping.screens import (
    OUTDATED_REMINDER,
    SCREEN_IDLE,
    TEMPORARY_ERRORS,
    current_reminder,
    edit_message,
    get_bot_username,
    home_screen,
    is_receipt,
    reminder_content,
    reminder_items,
    remove_message,
    retire_reminder,
)

logger = logging.getLogger(__name__)

SNOOZE_GIVE_UP_AFTER = timedelta(hours=12)

PROMO_REMIND_DAYS = (3, 0)

# Days after the due date to remind again about a payment nobody marked as paid.
OVERDUE_REMIND_DAYS = (1, 3, 7)

# How soon to try a chat again after its processing raised an error.
RETRY_FAILED_SPACE = timedelta(minutes=5)

# Telegram lets a bot delete its message for 48 hours. A reminder is refreshed at midnight,
# and one that would be too old to delete by the next midnight is removed right away.
MESSAGE_LIFETIME = timedelta(hours=48)
REMINDER_MAX_AGE = timedelta(hours=23)


def _is_time_to_return(screen: Screen, now_utc: datetime) -> bool:
    """Whether a screen sent again below should go back to its usual place."""
    return screen.anchor_id is not None and (
        screen.sent_at is None or now_utc - screen.sent_at >= REMINDER_MAX_AGE
    )


def _merge(
    first: Sequence[DueReminderItem], second: Sequence[DueReminderItem]
) -> list[DueReminderItem]:
    """Both lists without repeats; an item of ``first`` wins."""
    known = {(item.sub.id, item.kind == "promo") for item in first}
    return [*first, *(i for i in second if (i.sub.id, i.kind == "promo") not in known)]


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
        fx_service: FxRatesService | None = None,
        bot_name: str = "PayPing",
        alerts: OwnerAlerts | None = None,
        heartbeat_path: Path | None = None,
    ) -> None:
        self._bot = bot
        self._db = db
        self._fx_service = fx_service or FxRatesService(db)
        self._bot_name = bot_name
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
                    await self._alerts.error("в напоминаниях", exc)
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
        await self._db.drop_snoozes_of_inactive_chats(now)
        sent_count = 0

        # Only chats whose next check time or put-off reminder has come; a change to a chat's
        # payments or settings makes it due again (see SCHEDULE_STATEMENTS in db.py).
        for space, generation in await self._db.list_due_spaces(now):
            try:
                outcome = await self._process_space(space, now)
            except Exception as exc:
                logger.exception("Error processing space chat_id=%s", space.chat_id)
                if self._alerts is not None:
                    await self._alerts.error("в напоминаниях одного из чатов", exc)
                await self._db.set_next_check(space.chat_id, now + RETRY_FAILED_SPACE, generation)
                continue
            if outcome.sent:
                sent_count += outcome.sent
                await asyncio.sleep(0.05)
            await self._db.set_next_check(
                space.chat_id, outcome.next_check, generation + outcome.own_updates
            )

        await self._fx_service.refresh_ahead()
        return sent_count

    async def _process_space(self, space: Space, now_utc: datetime) -> SpaceOutcome:
        outcome = await self._remind(space, now_utc)
        for retry_at in (
            await self._refresh_reminder(space, now_utc),
            await self._refresh_screens(space, now_utc),
        ):
            if retry_at is not None:
                outcome.next_check = min(outcome.next_check, retry_at)
        return outcome

    async def _remind(self, space: Space, now_utc: datetime) -> SpaceOutcome:
        """Move passed automatic payments forward and send the reminders that are due."""
        tz = space_zone(space.timezone)
        now_local = now_utc.astimezone(tz)
        today = now_local.date()
        reminder_time = datetime.combine(
            today, time(space.reminder_hour, space.reminder_minute), tzinfo=tz
        )
        # Nothing changes for this chat before its reminder time or the next local midnight.
        next_midnight = datetime.combine(today + timedelta(days=1), time.min, tzinfo=tz)
        outcome = SpaceOutcome(
            next_check=reminder_time if now_local < reminder_time else next_midnight
        )

        put_off = await self._db.list_due_snoozes(now_utc, space.chat_id)
        # Repeated today or waiting for a repeat: not part of the regular reminders.
        snoozed = await self._db.snoozed_subscriptions(
            space.chat_id, datetime.combine(today, time.min, tzinfo=tz)
        )
        subs = await self._advance_passed(space, today, snoozed, outcome)
        state = await self._db.reminder_state(space.chat_id)

        due: list[DueReminderItem] = []
        for snooze in put_off:
            sub = subs.get(snooze.subscription_id)
            if sub is not None and sub.id in state.snoozed:
                left = days_until(sub.next_billing_date, today)
                kind = "overdue" if left < 0 and sub.requires_confirmation else "billing"
                due.append(DueReminderItem(sub=sub, days_before=left, kind=kind))
        if now_local >= reminder_time:
            for sub in subs.values():
                # Avoid pinging about a payment created after today's reminder slot.
                if datetime.fromisoformat(sub.created_at) < reminder_time:
                    due = _merge(due, self._due_today(sub, today, state.sent, sub.id in snoozed))
        if space.reminders_off:
            due = []

        delivered = await self._deliver(space, due, today, now_utc, outcome) if due else []
        reached = {item.sub.id for item in delivered}
        repeated = 0
        for snooze in put_off:
            alive = any(item.sub.id == snooze.subscription_id for item in due)
            if snooze.subscription_id in reached:
                await self._db.mark_snooze_fired(snooze.id, delivered_at=now_utc)
            elif not alive or now_utc - snooze.fire_at_utc >= SNOOZE_GIVE_UP_AFTER:
                # A repeat that cannot be delivered must not keep the payment out of the
                # regular reminders and auto-advance forever.
                await self._db.mark_snooze_fired(snooze.id)
            else:
                continue
            repeated += 1
        if repeated:
            # The main screen still says when the reminder is going to be repeated.
            await self._db.outdate_screens(space.chat_id, now_utc - SCREEN_IDLE)
            outcome.own_updates += repeated + 1
        if len(delivered) < len(due):
            outcome.next_check = now_utc
        return outcome

    async def _advance_passed(
        self, space: Space, today: date, snoozed: set[int], outcome: SpaceOutcome
    ) -> dict[int, Subscription]:
        """Active payments, with automatic ones moved past the dates already charged."""
        active: dict[int, Subscription] = {}
        for sub in await self._db.list_subscriptions(space.chat_id):
            if sub.is_paused:
                continue
            if (
                sub.next_billing_date < today
                and sub.id not in snoozed
                and not sub.requires_confirmation
            ):
                next_date = roll_forward_to_date(
                    sub.next_billing_date, sub.billing_period, sub.anchor_day, today
                )
                if next_date < today:
                    continue
                updated = await self._db.update_subscription(
                    sub.id, expected=sub, next_billing_date=next_date
                )
                if updated is None:
                    continue
                outcome.own_updates += 1
                sub = updated
            active[sub.id] = sub
        return active

    @staticmethod
    def _due_today(
        sub: Subscription, today: date, sent: set[tuple[int, str, int, str]], snoozed: bool
    ) -> list[DueReminderItem]:
        """Reminders planned for today that the chat has not received yet."""
        items: list[DueReminderItem] = []
        left = days_until(sub.next_billing_date, today)
        if not snoozed and left in sub.remind_days:
            items.append(DueReminderItem(sub=sub, days_before=left, kind="billing"))
        # A payment nobody marked as paid: remind again a few days after the due date.
        if not snoozed and sub.requires_confirmation and -left in OVERDUE_REMIND_DAYS:
            items.append(DueReminderItem(sub=sub, days_before=left, kind="overdue"))
        if sub.promo_end_date is not None:
            left = days_until(sub.promo_end_date, today)
            if left in PROMO_REMIND_DAYS:
                items.append(DueReminderItem(sub=sub, days_before=left, kind="promo"))
        return [
            item
            for item in items
            if (sub.id, item.due.isoformat(), item.days_before, item.kind) not in sent
        ]

    # ── Delivery ────────────────────────────────────────────────────────

    async def _deliver(
        self,
        space: Space,
        due: list[DueReminderItem],
        today: date,
        now_utc: datetime,
        outcome: SpaceOutcome,
    ) -> list[DueReminderItem]:
        """Send the reminders; return those that reached the chat, recorded as sent.

        The message replaces the previous reminder and repeats what still matters in it.
        """
        current = await self._db.get_reminder_message(space.chat_id)
        rows = json.loads(current.content)["items"] if current else []
        items = _merge(due, await reminder_items(self._db, space, rows, today))
        shown: list[DueReminderItem] = []
        messages: list[tuple[int, str]] = []
        for batch in self._batches(space, items, today):
            text = self._text(space, batch, today)
            message_id = await self._send_safe(space, text, reminder_actions_kb(batch))
            if message_id is None:
                break
            outcome.sent += 1
            messages.append((message_id, text))
            shown.extend(batch)
            fresh = [
                (item.sub.id, item.due, item.days_before, item.kind)
                for item in batch
                if item in due
            ]
            if fresh:
                await self._db.mark_reminders_sent(fresh)
        if messages:
            await self._track_reminder(space, messages, shown, today, now_utc)
        return [item for item in shown if item in due]

    # ── The main screen ─────────────────────────────────────────────────

    async def _refresh_screens(self, space: Space, now_utc: datetime) -> datetime | None:
        """Bring yesterday's screens up to date. Returns when to look at them again, if needed."""
        tz = space_zone(space.timezone)
        today = now_utc.astimezone(tz).date()
        waiting = [
            (topic, screen)
            for topic, screen in await self._db.list_screens(space.chat_id)
            if not screen.is_static
            and (
                screen.shown_at is None
                or screen.shown_at.astimezone(tz).date() < today
                or _is_time_to_return(screen, now_utc)
            )
        ]
        if waiting and not await self._db.list_subscriptions(space.chat_id):
            # Without payments only an abandoned form can become outdated.
            waiting = [(topic, screen) for topic, screen in waiting if screen.owner_id]
        if not waiting:
            return None
        form_expires = await self._db.open_form_until(space.chat_id, now_utc)
        retry_at: list[datetime] = []
        for topic, screen in waiting:
            busy_until = form_expires or (screen.shown_at and screen.shown_at + SCREEN_IDLE)
            if busy_until is not None and busy_until > now_utc:
                retry_at.append(busy_until)
                last_call = screen.sent_at and screen.sent_at + MESSAGE_LIFETIME - RETRY_FAILED_SPACE
                if screen.anchor_id is not None and last_call and now_utc < last_call:
                    retry_at.append(last_call)
                continue
            try:
                await self._refresh_screen(space, topic, screen, today, now_utc)
            except TEMPORARY_ERRORS:
                retry_at.append(now_utc + RETRY_FAILED_SPACE)
            except TelegramForbiddenError:
                await self._db.update_space(space.chat_id, is_active=0)
                return None
            except TelegramAPIError as exc:
                # The next command sends a new screen.
                logger.warning(
                    "Could not refresh a screen in chat %s (%s)", space.chat_id, type(exc).__name__
                )
                await self._db.forget_screen(space.chat_id, topic, screen.message_id)
        return min(retry_at, default=None)

    async def _refresh_screen(
        self, space: Space, topic: int, screen: Screen, today: date, now_utc: datetime
    ) -> None:
        chat_id = space.chat_id
        async with self._db.screen_lock(chat_id, topic):
            if await self._db.get_screen(chat_id, topic) != screen:
                return  # Somebody has just used it.
            username = await get_bot_username(self._bot) if space.is_group else None
            text, markup = await home_screen(
                self._db,
                space,
                self._bot_name,
                self._fx_service,
                username,
                topic or None,
                today=today,
            )
            await self._db.forget_optional_questions(chat_id)
            shown = replace(screen, owner_id=None, shown_at=now_utc)
            # The copy sent below a reminder has done its job: go back to the usual place while
            # Telegram still lets the bot delete the copy.
            if screen.anchor_id is not None:
                shown.anchor_id = None
                if (
                    screen.sent_at is not None
                    and now_utc - screen.sent_at < MESSAGE_LIFETIME
                    and await edit_message(self._bot, chat_id, screen.anchor_id, text, markup)
                ):
                    await remove_message(self._bot, chat_id, screen.message_id, OUTDATED_REMINDER)
                    shown.message_id, shown.sent_at = screen.anchor_id, None
                    await self._db.save_screen(chat_id, topic, shown)
                    return
            if await edit_message(self._bot, chat_id, screen.message_id, text, markup):
                await self._db.save_screen(chat_id, topic, shown)
            else:
                await self._db.forget_screen(chat_id, topic, screen.message_id)

    # ── The reminder in the chat ────────────────────────────────────────

    async def _track_reminder(
        self,
        space: Space,
        messages: list[tuple[int, str]],
        items: list[DueReminderItem],
        today: date,
        now_utc: datetime,
    ) -> None:
        """Remember the reminder just sent and take the previous one out of the chat."""
        if await self._db.get_space(space.chat_id) is None:
            return  # The group has just moved to another chat id.
        message_id, text = messages[-1]
        extra = [message_id for message_id, _ in messages[:-1]]
        previous = await self._db.get_reminder_message(space.chat_id)
        if previous is not None and not await retire_reminder(
            self._db, self._bot, space, previous
        ):
            extra = [previous.message_id, *json.loads(previous.content)["extra"], *extra]
        await self._db.save_reminder_message(
            ReminderMessage(
                chat_id=space.chat_id,
                message_id=message_id,
                sent_at=now_utc,
                content=reminder_content(self._rows(items), today, text, extra=extra),
            )
        )

    async def _refresh_reminder(self, space: Space, now_utc: datetime) -> datetime | None:
        """Keep the reminder in the chat true: yesterday's «послезавтра» is «завтра» today.

        It also follows a payment changed elsewhere, for example marked as paid on its own page.
        Returns when to try again if Telegram asked to wait.
        """
        message = await self._db.get_reminder_message(space.chat_id)
        if message is None:
            return None
        content = json.loads(message.content)
        rows = content["items"]
        keep_handled = space.is_group or content.get("keeps_handled", False)
        today = now_utc.astimezone(space_zone(space.timezone)).date()
        needed = not space.reminders_off
        if content["day"] != today.isoformat():
            items = await reminder_items(self._db, space, rows, today)
            if not items and await is_receipt(self._db, space, message):
                return None  # It has only exact dates, so it never gets outdated.
            rows, keep_handled = self._rows(items), space.is_group
            if content["extra"] or now_utc - message.sent_at >= REMINDER_MAX_AGE:
                needed = False
        elif content["extra"] and needed:
            return None
        view = None
        if needed:
            view = await current_reminder(self._db, space, rows, today, keep_handled=keep_handled)
        retry_at = now_utc + RETRY_FAILED_SPACE
        if view is None:
            retired = await retire_reminder(self._db, self._bot, space, message)
            return None if retired else retry_at
        text, markup = view
        if crc32(text.encode()) != content.get("text"):
            try:
                edited = await edit_message(
                    self._bot, message.chat_id, message.message_id, text, markup
                )
            except TEMPORARY_ERRORS:
                return retry_at
            except TelegramAPIError:
                edited = False
            if not edited:
                await self._db.forget_reminder_message(message.chat_id, message.message_id)
                return None
        renewed = reminder_content(rows, today, text, keeps_handled=keep_handled)
        await self._db.save_reminder_message(replace(message, content=renewed))
        return None

    @staticmethod
    def _rows(items: list[DueReminderItem]) -> list[tuple[int, str, str]]:
        return [(item.sub.id, item.due.isoformat(), item.kind) for item in items]

    @staticmethod
    def _text(space: Space, items: list[DueReminderItem], today: date) -> str:
        return format_reminder_digest(items, today, include_details=not space.is_group)

    @classmethod
    def _batches(
        cls, space: Space, items: list[DueReminderItem], today: date
    ) -> list[list[DueReminderItem]]:
        batches: list[list[DueReminderItem]] = [[]]
        for item in items:
            batch = batches[-1]
            text = cls._text(space, [*batch, item], today)
            if batch and (len(batch) >= 20 or len(text.encode("utf-16-le")) > 8192):
                batches.append([])
            batches[-1].append(item)
        return batches

    async def _send_safe(self, space: Space, text: str, reply_markup: InlineKeyboardMarkup) -> int | None:
        """The id of the message, or None when it was not delivered."""
        chat_id, thread_id = space.chat_id, space.thread_id
        for _ in range(3):
            if self._retry_after.get(chat_id, 0) > monotonic():
                return None
            self._retry_after.pop(chat_id, None)
            try:
                message = await self._bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=reply_markup,
                    message_thread_id=thread_id,
                )
                return message.message_id
            except TelegramMigrateToChat as exc:
                await self._db.migrate_chat(chat_id, exc.migrate_to_chat_id)
                chat_id = exc.migrate_to_chat_id
                if thread_id is not None:
                    return None
            except TelegramForbiddenError:
                await self._db.update_space(chat_id, is_active=0)
                return None
            except TelegramRetryAfter as exc:
                self._retry_after[chat_id] = monotonic() + exc.retry_after
                return None
            except TelegramBadRequest as exc:
                if "chat not found" in str(exc).lower():
                    logger.warning("Chat %s no longer exists, deactivating", chat_id)
                    await self._db.update_space(chat_id, is_active=0)
                    return None
                await self._report_delivery_failure(chat_id, exc)
                return None
            except TelegramAPIError as exc:
                await self._report_delivery_failure(chat_id, exc)
                return None
        return None

    async def _report_delivery_failure(self, chat_id: int, exc: TelegramAPIError) -> None:
        kind = type(exc).__name__
        logger.warning("Reminder delivery failed for chat %s (%s)", chat_id, kind)
        self._retry_after[chat_id] = monotonic() + RETRY_FAILED_SPACE.total_seconds()
        if self._alerts is not None:
            await self._alerts.send(
                f"reminder_delivery:{kind}",
                "Напоминание не доставлено",
                f"Чат {chat_id}, ошибка Telegram: {kind}. Повторю через несколько минут.",
            )
