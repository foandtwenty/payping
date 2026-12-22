"""The one message per chat or topic that shows the bot's current screen.

Commands and buttons edit it in place. Handlers and the reminder scheduler share this code, so a
reminder on the main screen looks exactly like the main screen opened by hand.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardMarkup

from payping.dates import days_until, space_zone
from payping.db import Database
from payping.formatting import format_handled_reminder, format_home_text
from payping.keyboards import main_menu_kb, reminder_actions_kb
from payping.models import (
    DueReminderItem,
    ReminderMessage,
    ReminderState,
    Screen,
    Space,
    Subscription,
)
from payping.rates import FxRatesService, compute_totals, month_end_summary

# A group screen more than this many messages above the user's command is re-sent below.
GROUP_SCREEN_MAX_GAP = 5

# A screen somebody is using right now is not replaced under their fingers.
SCREEN_IDLE = timedelta(minutes=30)

# What stays of a message that is too old for Telegram to delete.
MOVED_TEXT = "<i>Экран обновился и теперь ниже</i>"
OUTDATED_REMINDER = "<i>Это напоминание устарело</i>"

# Errors after which the same request is worth repeating later.
TEMPORARY_ERRORS = (TelegramRetryAfter, TelegramNetworkError, TelegramServerError)

_BOT_USERNAME_CACHE: dict[int, str] = {}


async def get_bot_username(bot: Bot) -> str:
    if bot.id in _BOT_USERNAME_CACHE:
        return _BOT_USERNAME_CACHE[bot.id]
    me = await bot.get_me()
    username = me.username or ""
    _BOT_USERNAME_CACHE[bot.id] = username
    return username


def space_today(space: Space) -> date:
    return datetime.now(UTC).astimezone(space_zone(space.timezone)).date()


# ── Telegram messages ───────────────────────────────────────────────────


async def edit_message(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """Edit the bot's message. False when it is gone or can no longer be edited."""
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup
        )
    except TelegramBadRequest as exc:
        reason = str(exc).lower()
        if "message is not modified" in reason:
            return True
        if "message to edit not found" in reason or "message can't be edited" in reason:
            return False
        raise
    return True


async def remove_message(bot: Bot, chat_id: int, message_id: int, leftover: str) -> bool:
    """Delete the bot's message; one older than 48 hours can only be cut down to ``leftover``.

    Returns whether something is still in the chat. Raises only errors worth retrying.
    """
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        return False
    except TEMPORARY_ERRORS:
        raise
    except TelegramAPIError:
        pass
    try:
        return await edit_message(bot, chat_id, message_id, leftover)
    except TEMPORARY_ERRORS:
        raise
    except TelegramAPIError:
        return False


# ── The screen ──────────────────────────────────────────────────────────


async def leave_place(bot: Bot, chat_id: int, screen: Screen) -> int | None:
    """Clear away a screen that was just sent again below.

    Returns the message the screen can go back to later: a message too old to delete can still
    be edited, so it is kept as the usual place instead of piling up in the chat.
    """
    try:
        remains = await remove_message(bot, chat_id, screen.message_id, MOVED_TEXT)
    except TEMPORARY_ERRORS:
        remains = False
    return screen.message_id if remains else screen.anchor_id


def _can_leave(screen: Screen, chat_id: int, owner_id: int | None) -> bool:
    """In a group, announcements and somebody else's unfinished form stay where they are."""
    return chat_id > 0 or (not screen.is_static and screen.owner_id in {None, owner_id})


async def render_screen(
    db: Database,
    bot: Bot,
    chat_id: int,
    topic: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    fallback_id: int | None = None,
    owner_id: int | None = None,
    latest_message_id: int | None = None,
    below: bool = False,
    keep_place: bool = False,
    static: bool = False,
) -> int:
    """Show ``text`` on the chat's screen and return the message id.

    The screen is edited in place. It is sent again as the newest message when ``below`` is set
    or when a busy group has buried it, because an edit far above is invisible. ``keep_place``
    lets the screen return to its old message later if that one is too old to be deleted.
    """
    async with db.screen_lock(chat_id, topic):
        screen = await db.get_screen(chat_id, topic)
        if screen is None and fallback_id is not None:
            screen = Screen(message_id=fallback_id)
        if (
            screen is not None
            and latest_message_id is not None
            and latest_message_id - screen.message_id > GROUP_SCREEN_MAX_GAP
        ):
            below = True
        now = datetime.now(UTC)
        if (
            screen is not None
            and not below
            and await edit_message(bot, chat_id, screen.message_id, text, reply_markup)
        ):
            shown = Screen(
                message_id=screen.message_id, anchor_id=screen.anchor_id, sent_at=screen.sent_at
            )
        else:
            message = await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=reply_markup,
                message_thread_id=topic or None,
            )
            shown = Screen(message_id=message.message_id, sent_at=now)
            if screen is not None and below and _can_leave(screen, chat_id, owner_id):
                place = await leave_place(bot, chat_id, screen)
                shown.anchor_id = place if keep_place else None
        shown.owner_id, shown.is_static, shown.shown_at = owner_id, static, now
        await db.save_screen(chat_id, topic, shown)
        return shown.message_id


# ── The separate reminder ───────────────────────────────────────────────


async def retire_reminder(
    db: Database, bot: Bot, space: Space, reminder: ReminderMessage
) -> bool:
    """Remove a separate reminder that is no longer needed. False: Telegram asked to try later."""
    if not await is_receipt(db, space, reminder):
        try:
            for message_id in (reminder.message_id, *json.loads(reminder.content)["extra"]):
                await remove_message(bot, reminder.chat_id, message_id, OUTDATED_REMINDER)
        except TEMPORARY_ERRORS:
            return False
    await db.forget_reminder_message(reminder.chat_id, reminder.message_id)
    return True


async def is_receipt(db: Database, space: Space, reminder: ReminderMessage) -> bool:
    """A group reminder paid in full tells the others about it, so it stays in the chat."""
    content = json.loads(reminder.content)
    if not space.is_group or content["extra"]:
        return False
    for sub_id, due, kind in content["items"]:
        if kind == "promo" or not await db.was_paid(sub_id, date.fromisoformat(due)):
            return False
    return True


# Payments of a reminder as stored in the database: payment id, date, kind. A reminder read from
# its own buttons may have no date, which means the current one.
ReminderRow = Sequence[int | str | None]


async def reminder_items(
    db: Database,
    chat_id: int,
    rows: Sequence[ReminderRow],
    today: date,
    *,
    with_snoozed: bool = False,
) -> list[DueReminderItem]:
    """Payments of the reminder in the chat that are still worth showing today."""
    subs = {sub.id: sub for sub in await db.list_subscriptions(chat_id)}
    snoozed = (await db.reminder_state(chat_id)).snoozed
    items: list[DueReminderItem] = []
    for sub_id, due, kind in rows:
        sub = subs.get(sub_id)
        if sub is None or sub.is_paused or (sub_id in snoozed and not with_snoozed):
            continue
        target = sub.promo_end_date if kind == "promo" else sub.next_billing_date
        if target is None or due not in {None, target.isoformat()}:
            continue
        left = days_until(target, today)
        if left < 0 and (kind == "promo" or not sub.requires_confirmation):
            continue
        if kind != "promo":
            kind = "overdue" if left < 0 else "billing"
        items.append(DueReminderItem(sub=sub, days_before=left, kind=kind))
    return items


async def handled_reminder(
    db: Database, space: Space, rows: Sequence[ReminderRow], *, fresh: bool
) -> tuple[str, InlineKeyboardMarkup] | None:
    """The reminder after a tap on it: what is still to pay, what was put off and what is paid."""
    today = space_today(space)
    subs = {sub.id: sub for sub in await db.list_subscriptions(space.chat_id)}
    items = await reminder_items(db, space.chat_id, rows, today, with_snoozed=True)
    paid: dict[int, date] = {}
    for sub_id, due, kind in rows:
        if kind != "promo" and due is not None and sub_id in subs:
            day = date.fromisoformat(due)
            if await db.was_paid(sub_id, day):
                paid[sub_id] = day
    if not items and not paid:
        return None
    tz = space_zone(space.timezone)
    snoozed = (await db.reminder_state(space.chat_id)).snoozed
    text = format_handled_reminder(
        items,
        today,
        paid=[(subs[sub_id], day) for sub_id, day in paid.items()],
        postponed={sub_id: at.astimezone(tz) for sub_id, at in snoozed.items()},
        include_details=not space.is_group,
        fresh=fresh,
    )
    shown = {item.sub.id for item in items} | set(paid)
    markup = reminder_actions_kb(
        [subs[sub_id] for sub_id in dict.fromkeys(row[0] for row in rows) if sub_id in shown],
        {item.sub.id for item in items if item.kind != "promo"},
        paid,
    )
    return text, markup


# ── The main screen ─────────────────────────────────────────────────────


def live_reminders(
    subs: Sequence[Subscription], state: ReminderState, space: Space, today: date
) -> list[DueReminderItem]:
    """Payments the main screen puts first: unpaid ones and those already reminded about.

    A reminder made a week ahead steps back after a day and returns two days before the payment.
    """
    items: list[DueReminderItem] = []
    for sub in subs:
        if sub.is_paused or sub.is_archived or sub.id in state.snoozed:
            continue
        left = days_until(sub.next_billing_date, today)
        if sub.requires_confirmation and left < 0:
            items.append(DueReminderItem(sub=sub, days_before=left, kind="overdue"))
        elif space.reminders_on_home and _reminded(state, sub, sub.next_billing_date, left, False):
            items.append(DueReminderItem(sub=sub, days_before=left, kind="billing"))
        if space.reminders_on_home and sub.promo_end_date is not None:
            left = days_until(sub.promo_end_date, today)
            if _reminded(state, sub, sub.promo_end_date, left, True):
                items.append(DueReminderItem(sub=sub, days_before=left, kind="promo"))
    return items


def _reminded(state: ReminderState, sub: Subscription, due: date, left: int, promo: bool) -> bool:
    """Whether the chat got a reminder about this date that still matters ``left`` days before it.

    After the date only a reminder put off until today still does.
    """
    return any(
        sub_id == sub.id
        and day == due.isoformat()
        and (kind == "promo") == promo
        and (days_before == left if left < 0 else left <= 2 or days_before - left <= 1)
        for sub_id, day, days_before, kind in state.sent
    )


def merge_reminders(
    first: Sequence[DueReminderItem], second: Sequence[DueReminderItem]
) -> list[DueReminderItem]:
    """Both lists without repeats; an item of ``first`` wins."""
    known = {(item.sub.id, item.kind == "promo") for item in first}
    return [*first, *(i for i in second if (i.sub.id, i.kind == "promo") not in known)]


async def home_attention(db: Database, space: Space, today: date) -> list[DueReminderItem]:
    subs = await db.list_subscriptions(space.chat_id)
    return live_reminders(subs, await db.reminder_state(space.chat_id), space, today)


async def home_text(
    space: Space,
    subs: list[Subscription],
    bot_name: str,
    fx_service: FxRatesService,
    *,
    attention: Sequence[DueReminderItem] = (),
    postponed: Mapping[int, datetime] | None = None,
    today: date | None = None,
) -> str:
    today = today or space_today(space)
    needs_rates = any(not sub.is_paused and sub.currency != space.base_currency for sub in subs)
    rates = await fx_service.get_rates() if needs_rates else None
    report = compute_totals(subs, space.base_currency, today, rates)
    scheduled, month_end_total, month_end_approx = month_end_summary(
        subs, space.base_currency, today, rates
    )
    return format_home_text(
        space,
        subs,
        today,
        bot_name,
        attention=attention,
        postponed=postponed,
        monthly_total=report.total_base_monthly,
        month_end_total=month_end_total,
        approximate=any(cur != space.base_currency for cur in report.monthly_by_currency),
        month_end_approximate=month_end_approx,
        has_month_end_items=bool(scheduled),
    )


async def home_screen(
    db: Database,
    space: Space,
    bot_name: str,
    fx_service: FxRatesService,
    bot_username: str | None,
    topic: int | None = None,
    *,
    due: Sequence[DueReminderItem] = (),
    today: date | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """The main screen. ``due`` are the payments a reminder is being sent about right now."""
    today = today or space_today(space)
    tz = space_zone(space.timezone)
    subs = await db.list_subscriptions(space.chat_id)
    state = await db.reminder_state(space.chat_id)
    attention = merge_reminders(due, live_reminders(subs, state, space, today))
    text = await home_text(
        space,
        subs,
        bot_name,
        fx_service,
        attention=attention,
        postponed={sub_id: at.astimezone(tz) for sub_id, at in state.snoozed.items()},
        today=today,
    )
    has_any = bool(subs) or await db.count_archived_subscriptions(space.chat_id) > 0
    kb = main_menu_kb(
        space,
        bot_username,
        topic,
        active_count=sum(1 for sub in subs if not sub.is_paused),
        has_any=has_any,
        attention=attention,
    )
    return text, kb
