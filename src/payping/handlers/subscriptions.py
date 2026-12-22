from __future__ import annotations

import json
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from payping.config import Settings
from payping.dates import (
    date_examples_ru,
    format_date_ru,
    format_moment_ru,
    roll_forward_to_date,
    space_zone,
)
from payping.db import Database
from payping.formatting import (
    esc,
    format_edit_question,
    format_list_text,
    format_subscription_menu,
)
from payping.handlers.answers import parse_answer
from payping.handlers.helpers import (
    METHOD_GONE,
    TOO_MANY_REMINDERS,
    Words,
    ask_again,
    ensure_chat_space,
    get_bot_username,
    input_prompt,
    on_screen,
    payment_card,
    render_panel,
    safe_edit_or_send,
    saved_payment_methods,
    show_home,
    space_today,
    try_delete_user_message,
)
from payping.keyboards import (
    delete_confirm_kb,
    edit_cancel_kb,
    payment_methods_kb,
    payment_receipt_kb,
    period_kb,
    remind_days_kb,
    subscription_card_kb,
    subscription_manage_kb,
    subscriptions_list_kb,
    way_out_kb,
)
from payping.models import (
    ReminderMessage,
    Space,
    Subscription,
    currency_symbol,
    format_money,
)
from payping.parsing import PERIOD_INPUT_HINT, REMIND_QUESTION, parse_period_input
from payping.permissions import can_edit_space, edit_refusal
from payping.rates import FxRatesService, compute_totals, convert_minor, yearly_equivalent_minor
from payping.screens import (
    OUTDATED_REMINDER,
    SCREEN_IDLE,
    ReminderRow,
    current_reminder,
    edit_message,
    reminder_content,
    reminder_items,
)

router = Router(name="subscriptions")
PAGE_SIZE = 6
CHANGED = "Платёж уже изменился. Открой его заново."
GONE = "Этого платежа больше нет. Открой список заново."


class EditSubStates(StatesGroup):
    name = State()
    amount = State()
    date = State()
    method = State()
    note = State()
    promo_date = State()
    promo_after = State()
    remind_custom = State()
    period_custom = State()


async def _load_owned_sub(
    db: Database,
    chat_id: int,
    sub_id: int,
) -> Subscription | None:
    sub = await db.get_subscription(sub_id)
    if sub is None or sub.chat_id != chat_id:
        return None
    return sub


async def _editable_space(call: CallbackQuery, db: Database, bot: Bot) -> Space | None:
    """Return the chat's space if the user may change it; otherwise answer the button."""
    assert isinstance(call.message, Message)
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer(edit_refusal(space), show_alert=True)
        return None
    return space


async def _editable_sub(
    call: CallbackQuery, db: Database, bot: Bot, sub_id: int,
) -> tuple[Space, Subscription] | None:
    """Return an active payment of this chat that the user may change; otherwise answer."""
    space = await _editable_space(call, db, bot)
    if space is None:
        return None
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None or sub.is_archived:
        await call.answer(CHANGED if sub else GONE, show_alert=True)
        return None
    return space, sub


async def _render_list(
    target: Message | CallbackQuery,
    db: Database,
    bot: Bot,
    space: Space,
    page: int = 0,
    *,
    archived: bool = False,
    sort_by: str = "date",
    fx_service: FxRatesService | None = None,
) -> None:
    subs = await db.list_subscriptions(space.chat_id, archived=archived)
    today = space_today(space)
    username = await get_bot_username(bot)
    archived_count = 0 if archived else await db.count_archived_subscriptions(space.chat_id)
    monthly_total: int | None = None
    approximate = False
    if not archived and subs:
        needs_fx = any(not s.is_paused and s.currency != space.base_currency for s in subs)
        fx = await fx_service.get_rates() if (fx_service and needs_fx) else None
        report = compute_totals(subs, space.base_currency, today, fx)
        monthly_total = report.total_base_monthly
        approximate = any(cur != space.base_currency for cur in report.monthly_by_currency)
        if sort_by == "cost":
            rates = fx.rates if fx else {}

            def _cost_key(sub: Subscription) -> tuple[int, int, str, int]:
                amount = sub.amount_on(sub.next_billing_date)
                base = (
                    yearly_equivalent_minor(amount, sub.billing_period)
                    if sub.is_recurring
                    else amount * 12
                )
                converted = convert_minor(base, sub.currency, space.base_currency, rates)
                value = converted if converted is not None else base
                return (int(sub.is_paused), -value, sub.next_billing_date.isoformat(), sub.id)

            subs = sorted(subs, key=_cost_key)

    text = format_list_text(
        subs,
        space,
        page,
        PAGE_SIZE,
        archived=archived,
        sort_by=sort_by,
        monthly_total=monthly_total,
        approximate=approximate,
    )
    message = target.message if isinstance(target, CallbackQuery) else target
    topic = (
        message.message_thread_id
        if isinstance(message, Message) and message.is_topic_message
        else None
    )
    kb = subscriptions_list_kb(
        subs,
        space,
        page,
        PAGE_SIZE,
        username,
        topic,
        archived=archived,
        today=today,
        sort_by=sort_by,
        archived_count=archived_count,
    )
    if isinstance(target, CallbackQuery):
        await safe_edit_or_send(db, target, text, reply_markup=kb)
    else:
        await render_panel(db, target, None, text, reply_markup=kb)


@router.message(Command("list"))
@router.message(Words("платежи", "мои платежи", "подписки", "мои подписки", "список", "все платежи"))
async def cmd_list(
    message: Message, db: Database, bot: Bot, fx_service: FxRatesService
) -> None:
    space = await ensure_chat_space(db, message)
    await _render_list(message, db, bot, space, page=0, fx_service=fx_service)


@router.callback_query(F.data.startswith("nav:list:"))
@router.callback_query(F.data.startswith("nav:archive:"))
async def cb_list(
    call: CallbackQuery, db: Database, bot: Bot, fx_service: FxRatesService
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    parts = (call.data or "").split(":")
    section, page_s = parts[1], parts[2]
    sort_by = parts[3] if len(parts) == 4 and section == "list" else "date"
    page = int(page_s) if page_s.isdigit() else 0
    space = await ensure_chat_space(db, call.message)
    await _render_list(
        call,
        db,
        bot,
        space,
        page=page,
        archived=section == "archive",
        sort_by=sort_by,
        fx_service=fx_service,
    )
    await call.answer()


@router.callback_query(F.data.startswith("sub:view:"))
@router.callback_query(F.data.startswith(("sub:manage:", "sub:details:", "sub:actions:")))
async def cb_view_sub(call: CallbackQuery, state: FSMContext, db: Database, bot: Bot) -> None:
    await state.clear()
    if not isinstance(call.message, Message):
        await call.answer()
        return
    _, action, sub_id_s, *args = (call.data or "").split(":")
    page = int(args[0]) if args else 0
    sort_by = args[1] if len(args) == 2 else "date"
    if not sub_id_s.isdigit():
        await call.answer()
        return
    changing = action in {"manage", "details", "actions"}
    if changing:  # Better to refuse here than under every button of the menu.
        space = await _editable_space(call, db, bot)
        if space is None:
            return
    else:
        space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None:
        await call.answer(GONE, show_alert=True)
        return
    today = space_today(space)
    if changing and not sub.is_archived:
        text = format_subscription_menu(sub, today, action, reminders_off=space.reminders_off)
        markup = subscription_manage_kb(sub, action, back_cb=f"sub:view:{':'.join([sub_id_s, *args])}")
    else:
        text = payment_card(space, sub, today)
        markup = subscription_card_kb(sub, page, today=today, sort_by=sort_by)
    await safe_edit_or_send(db, call, text, reply_markup=markup)
    await call.answer()
    if action == "view":
        await _dismiss_opened_reminder(db, call.message)


@router.callback_query(F.data.startswith("sub:history:"))
async def cb_payment_history(call: CallbackQuery, db: Database) -> None:
    assert isinstance(call.message, Message) and call.data
    _, _, sub_id_s, *args = call.data.split(":")
    space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None:
        await call.answer(GONE, show_alert=True)
        return
    payments = await db.recent_payments(sub.id, space.chat_id)
    total_count, totals_by_cur = await db.payment_history_summary(sub.id, space.chat_id)
    lines = [f"<b>История оплат · {esc(sub.name)}</b>"]
    if total_count:
        sum_s = " + ".join(
            esc(format_money(val, cur)) for cur, val in sorted(totals_by_cur.items())
        )
        lines.append(f"<i>Отмечено оплат: {total_count} · всего {sum_s}</i>")
        rows = [
            f"{format_date_ru(due, full=True)} · <b>{esc(format_money(amount, currency))}</b>"
            for due, amount, currency in payments
        ]
        if total_count > len(payments):
            rows.append(f"<i>Показаны последние {len(payments)}</i>")
        lines.extend(["", "<blockquote>" + "\n".join(rows) + "</blockquote>"])
    else:
        lines.extend(
            [
                "",
                "<i>Пока пусто. Здесь появятся оплаты, которые ты отметишь кнопкой «Оплачено».</i>",
            ]
        )
    back = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="‹ К платежу", callback_data=f"sub:view:{':'.join([sub_id_s, *args])}"
                )
            ]
        ]
    )
    await safe_edit_or_send(db, call, "\n".join(lines), reply_markup=back)
    await call.answer()


# ── Mark Paid / Snooze / Pause / Delete ─────────────────────────────────


async def _dismiss_reminder(
    db: Database, message: Message, fallback: str = OUTDATED_REMINDER
) -> None:
    """Take a handled reminder out of a private chat or leave ``fallback`` in its place."""
    try:
        await message.delete()
    except TelegramAPIError:
        # Older messages may still be editable. Retire their action buttons.
        with suppress(TelegramAPIError):
            await message.edit_text(fallback, reply_markup=None)
    await db.forget_reminder_message(message.chat.id, message.message_id)


async def _dismiss_opened_reminder(db: Database, message: Message) -> None:
    """The same after the only payment of a reminder was opened or archived."""
    if message.chat.type != "private" or not message.reply_markup or await on_screen(db, message):
        return
    buttons = [b.callback_data or "" for row in message.reply_markup.inline_keyboard for b in row]
    payments = {data.split(":")[2] for data in buttons if data.startswith("sub:")}
    # Reminders about a promo price have only these two buttons.
    promo = [data.split(":")[1] for data in buttons] == ["view", "archive"]
    if len(payments) == 1 and (
        promo or any(data.startswith(("sub:paid_rem:", "sub:undo_rem:")) for data in buttons)
    ):
        await _dismiss_reminder(db, message)


async def _rows_from_buttons(db: Database, message: Message) -> list[ReminderRow]:
    """Payments of a reminder that is no longer the current one, read from its buttons."""
    rows: dict[int, ReminderRow] = {}
    buttons = message.reply_markup.inline_keyboard if message.reply_markup else []
    for button in (button for row in buttons for button in row):
        _, action, sub_id, *args = f"{button.callback_data or ''}::".split(":")
        if action == "paid_rem":
            rows[int(sub_id)] = (int(sub_id), args[0], "billing")
        elif action == "undo_rem":
            paid_at = datetime.strptime(args[0], "%Y%m%d%H%M%S%f").replace(tzinfo=UTC)
            due = await db.paid_date(int(sub_id), paid_at.isoformat())
            rows[int(sub_id)] = (int(sub_id), due and due.isoformat(), "billing")
        elif action == "view":
            rows.setdefault(int(sub_id), (int(sub_id), None, "promo"))
    return list(rows.values())


async def _reminder_rows(
    db: Database, message: Message
) -> tuple[list[ReminderRow], ReminderMessage | None, bool]:
    """Payments of a tapped reminder, its record and whether it will be renewed at midnight."""
    reminder = await db.get_reminder_message(message.chat.id)
    if reminder is not None:
        content = json.loads(reminder.content)
        if reminder.message_id == message.message_id and not content["extra"]:
            return content["items"], reminder, True
        fresh = message.message_id in {reminder.message_id, *content["extra"]}
        return await _rows_from_buttons(db, message), None, fresh
    return await _rows_from_buttons(db, message), None, False


async def _renew_reminder(
    call: CallbackQuery,
    db: Database,
    space: Space,
    fallback: str,
    *,
    keep_handled: bool = False,
    choosing_time: bool = False,
) -> bool:
    """Show on the tapped reminder what is left to do and return whether anything is.

    ``fallback`` replaces a finished reminder that Telegram doesn't let the bot delete.
    """
    message = call.message
    assert isinstance(message, Message) and message.bot is not None
    # Several people may handle payments of one reminder at the same time.
    async with db.screen_lock(space.chat_id, -1):
        rows, reminder, fresh = await _reminder_rows(db, message)
        keep_handled = (
            keep_handled
            or space.is_group
            or (reminder is not None and json.loads(reminder.content).get("keeps_handled", False))
        )
        today = space_today(space)
        view = await current_reminder(
            db,
            space,
            rows,
            today,
            keep_handled=keep_handled,
            choosing_time=choosing_time,
            fresh=fresh,
        )
        if view is None and not space.is_group:
            await _dismiss_reminder(db, message, esc(fallback))
            return False
        text, markup = view or (OUTDATED_REMINDER, None)
        if not await edit_message(message.bot, message.chat.id, message.message_id, text, markup):
            await safe_edit_or_send(db, call, text, markup)
        elif reminder is not None:
            content = reminder_content(rows, today, text, keeps_handled=keep_handled)
            await db.save_reminder_message(replace(reminder, content=content))
        return view is not None


async def _after_reminder(
    call: CallbackQuery,
    db: Database,
    state: FSMContext,
    settings: Settings,
    fx_service: FxRatesService,
    space: Space,
    done: str,
    *,
    paid: Subscription | None = None,
) -> None:
    """Show what a button of a reminder has ``done``: on the reminder and on the main screen."""
    assert isinstance(call.message, Message)
    if not await on_screen(db, call.message):
        # An unfinished form keeps the screen, so only the reminder can offer to undo a payment.
        form_open = not space.is_group and await state.get_state() is not None
        await _renew_reminder(call, db, space, done, keep_handled=form_open and paid is not None)
        if space.is_group:
            # The main screen above lists the same payment.
            await db.outdate_screens(space.chat_id, datetime.now(UTC) - SCREEN_IDLE)
        if space.is_group or form_open:
            return
    await show_home(db, call, settings.bot_display_name, fx_service, paid=paid)


async def _answer_after_commit(call: CallbackQuery, text: str | None = None) -> None:
    # A callback may expire while the payment is being saved.
    with suppress(TelegramAPIError):
        await call.answer(text)


@router.callback_query(F.data.startswith("sub:paid:"))
@router.callback_query(F.data.startswith("sub:paid_rem:"))
async def cb_mark_paid(
    call: CallbackQuery, db: Database, bot: Bot, settings: Settings, fx_service: FxRatesService,
    state: FSMContext,
) -> None:
    assert isinstance(call.message, Message) and call.data
    _, action, sub_id, due = call.data.split(":")
    space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id))
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer(edit_refusal(space), show_alert=True)
        return
    if sub is None or sub.is_archived or sub.is_paused or sub.next_billing_date.isoformat() != due:
        await call.answer(CHANGED, show_alert=True)
        return
    updated = await db.pay_subscription(sub, call.from_user.id)
    if updated is None:
        await call.answer(CHANGED, show_alert=True)
        return
    today = space_today(space)
    if action == "paid_rem":
        done = f"✓ {updated.name[:40]} · оплачено"
        if updated.is_recurring and not updated.is_archived:
            done += f" · далее {format_date_ru(updated.next_billing_date, today)}"
        await _answer_after_commit(call, done)
        await _after_reminder(call, db, state, settings, fx_service, space, done, paid=updated)
        return
    receipt_date = format_date_ru(sub.next_billing_date, today, full=True)
    banner = f"✓ Оплата за {receipt_date} отмечена"
    if updated.is_recurring and not updated.is_archived:
        banner += f". Следующая — {format_date_ru(updated.next_billing_date, today, full=True)}"
    text = payment_card(space, updated, today, banner)
    await safe_edit_or_send(db, call, text, reply_markup=payment_receipt_kb(updated))
    await _answer_after_commit(call)


@router.callback_query(F.data.startswith(("sub:undo:", "sub:undo_rem:")))
async def cb_undo_payment(
    call: CallbackQuery,
    db: Database,
    bot: Bot,
    state: FSMContext,
    settings: Settings,
    fx_service: FxRatesService,
) -> None:
    assert isinstance(call.message, Message) and call.data
    _, action, sub_id, stamp = call.data.split(":")
    try:
        paid_at = datetime.strptime(stamp, "%Y%m%d%H%M%S%f").replace(tzinfo=UTC)
    except ValueError:
        await call.answer(CHANGED, show_alert=True)
        return
    space = await _editable_space(call, db, bot)
    if space is None:
        return
    updated = await db.undo_payment(
        int(sub_id), space.chat_id, call.from_user.id, paid_at.isoformat()
    )
    if updated is None:
        await call.answer(
            "Отменить может только тот, кто отметил оплату, и пока платёж не изменился.",
            show_alert=True,
        )
        return
    done = "Отметка об оплате снята"
    if action == "undo_rem":
        await _answer_after_commit(call, done)
        await _after_reminder(call, db, state, settings, fx_service, space, done)
        return
    today = space_today(space)
    await safe_edit_or_send(
        db,
        call,
        payment_card(space, updated, today, done),
        reply_markup=subscription_card_kb(updated, today=today),
    )
    await _answer_after_commit(call)


async def _space_to_postpone(call: CallbackQuery, db: Database, bot: Bot) -> Space | None:
    """The chat whose reminder may be put off, or None after telling why it can't be."""
    space = await _editable_space(call, db, bot)
    if space is not None and space.reminders_off:
        await call.answer("Напоминания выключены. Включить их можно в настройках.", show_alert=True)
        return None
    return space


@router.callback_query(F.data == "rem:later")
async def cb_later(call: CallbackQuery, db: Database, bot: Bot) -> None:
    """Offer the times in place of «Позже»."""
    space = await _space_to_postpone(call, db, bot)
    if space is not None:
        left = await _renew_reminder(call, db, space, CHANGED, choosing_time=True)
        await call.answer(None if left else CHANGED)


@router.callback_query(F.data.in_({"rem:3h", "rem:1d"}))
@router.callback_query(F.data.startswith("sub:snz:"))
async def cb_snooze(
    call: CallbackQuery,
    db: Database,
    bot: Bot,
    state: FSMContext,
    settings: Settings,
    fx_service: FxRatesService,
) -> None:
    """Put off the whole reminder. In earlier releases each payment had its own button."""
    assert isinstance(call.message, Message) and call.data
    space = await _space_to_postpone(call, db, bot)
    if space is None:
        return
    rows: list[ReminderRow]
    if call.data.startswith("sub:snz:"):
        _, _, sub_id, delay, due = call.data.split(":")
        rows = [(int(sub_id), due, "billing")]
    else:
        delay = call.data.removeprefix("rem:")
        rows, _, _ = await _reminder_rows(db, call.message)
    # A day later means the same time by the clock of the chat.
    now = datetime.now(UTC).astimezone(space_zone(space.timezone))
    if delay == "3h":
        fire_at = (now.astimezone(UTC) + timedelta(hours=3)).astimezone(now.tzinfo)
    else:
        fire_at = now + timedelta(days=1)
    put_off = [
        await db.add_snooze(item.sub.id, space.chat_id, fire_at, item.due)
        for item in await reminder_items(db, space, rows, space_today(space), with_snoozed=True)
        if item.kind != "promo"
    ]
    if not any(put_off):
        await call.answer(CHANGED, show_alert=True)
        return
    # The day is named even when it is today: this may stay in the chat instead of the reminder.
    done = f"Напомню {format_moment_ru(fire_at)}"
    await _answer_after_commit(call, done)
    await _after_reminder(call, db, state, settings, fx_service, space, done)


@router.callback_query(F.data.startswith("sub:pause:"))
async def cb_pause(call: CallbackQuery, db: Database, bot: Bot, state: FSMContext) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    sub_id_s, previous = (call.data or "").removeprefix("sub:pause:").split(":")
    if not sub_id_s.isdigit():
        await call.answer()
        return
    found = await _editable_sub(call, db, bot, int(sub_id_s))
    if found is None:
        return
    space, sub = found
    if int(previous) != sub.is_paused:
        await call.answer(CHANGED, show_alert=True)
        return
    if sub.is_paused and not sub.is_recurring:
        await _start_edit(state, space, sub, EditSubStates.date, resume_once=True)
        await input_prompt(
            db,
            call,
            state,
            f"<b>{esc(sub.name)} · когда оплатить?</b>\n"
            f"Напиши дату: {date_examples_ru(space_today(space))}.",
            cancel_markup=edit_cancel_kb(f"sub:view:{sub.id}"),
        )
        await call.answer()
        return
    next_date = (
        roll_forward_to_date(
            sub.next_billing_date, sub.billing_period, sub.anchor_day, space_today(space)
        )
        if sub.is_paused and not sub.requires_confirmation
        else sub.next_billing_date
    )
    updated = await db.update_subscription(
        sub.id, expected=sub, is_paused=not sub.is_paused, next_billing_date=next_date
    )
    if updated is None:
        await call.answer(CHANGED, show_alert=True)
        return
    today = space_today(space)
    # The page of a paused payment says so itself.
    banner = "" if updated.is_paused else "✓ Платёж снова активен"
    await safe_edit_or_send(
        db,
        call,
        payment_card(space, updated, today, banner),
        reply_markup=subscription_card_kb(updated, today=today),
    )
    await call.answer()


@router.callback_query(F.data.startswith("sub:archive:"))
@router.callback_query(F.data.startswith("sub:manual:"))
async def cb_subscription_preference(call: CallbackQuery, db: Database, bot: Bot) -> None:
    assert isinstance(call.message, Message) and call.data
    _, action, sub_id, value = call.data.split(":")
    space = await _editable_space(call, db, bot)
    if space is None:
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id))
    if sub is None:
        await call.answer(GONE, show_alert=True)
        return
    field = "is_archived" if action == "archive" else "manual_payment"
    enabled = value == "1"
    if getattr(sub, field) == enabled or (
        action == "manual" and (sub.is_archived or not sub.is_recurring)
    ):
        await call.answer(CHANGED, show_alert=True)
        return
    changes = {field: enabled}
    if action == "archive":
        # Pausing also prevents older releases from dispatching archived reminders after rollback.
        changes["is_paused"] = enabled or sub.archived_was_paused
        changes["archived_was_paused"] = sub.is_paused if enabled else False
        if not changes["is_paused"] and not sub.requires_confirmation:
            changes["next_billing_date"] = roll_forward_to_date(
                sub.next_billing_date, sub.billing_period, sub.anchor_day, space_today(space)
            )
    updated = await db.update_subscription(sub.id, expected=sub, **changes)
    if updated is None:
        await call.answer(CHANGED, show_alert=True)
        return
    today = space_today(space)
    if action == "manual":
        banner = (
            "✓ Когда оплатишь, нажми «Оплачено»"
            if updated.manual_payment
            else "✓ После списания дата сама перейдёт на следующую"
        )
    else:
        # The page of an archived payment says so itself. A restored one may still be paused.
        banner = "" if updated.is_archived else "✓ Платёж вернулся из архива"
    await safe_edit_or_send(
        db,
        call,
        payment_card(space, updated, today, banner),
        reply_markup=subscription_card_kb(updated, today=today),
    )
    await call.answer()
    if action == "archive" and enabled:
        await _dismiss_opened_reminder(db, call.message)


@router.callback_query(F.data.startswith("sub:del:"))
async def cb_delete_prompt(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    sub_id_s = (call.data or "").removeprefix("sub:del:")
    if not sub_id_s.isdigit():
        await call.answer()
        return
    space = await _editable_space(call, db, bot)
    if space is None:
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None or not sub.is_archived:
        await call.answer("Сначала убери платёж в архив." if sub else GONE, show_alert=True)
        return
    await safe_edit_or_send(
        db,
        call,
        f"<b>Удалить «{esc(sub.name)}» навсегда?</b>\n"
        "Платёж и вся история оплат исчезнут. Это нельзя отменить.",
        reply_markup=delete_confirm_kb(sub.id),
    )
    await call.answer()


@router.callback_query(F.data.startswith("sub:del_ok:"))
async def cb_delete_confirm(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    sub_id_s = (call.data or "").removeprefix("sub:del_ok:")
    if not sub_id_s.isdigit():
        await call.answer()
        return
    space = await _editable_space(call, db, bot)
    if space is None:
        return
    deleted = await db.delete_subscription(int(sub_id_s), space.chat_id, archived_only=True)
    await _render_list(call, db, bot, space, archived=True)
    await call.answer("Удалено" if deleted else "Уже удалено")


# ── Edit Fields ─────────────────────────────────────────────────────────


@router.callback_query(F.data.startswith("sub:edit:"))
async def cb_edit_field(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    parts = (call.data or "").split(":")
    if len(parts) != 4 or not parts[2].isdigit():
        await call.answer()
        return
    sub_id = int(parts[2])
    field = parts[3]
    found = await _editable_sub(call, db, bot, sub_id)
    if found is None:
        return
    space, sub = found

    if field == "period":
        await _ask_period(db, call, state, space, sub)
    elif field == "remind":
        await _ask_reminders(db, call, state, space, sub)
    else:
        await _start_edit(
            state,
            space,
            sub,
            {"promo": EditSubStates.promo_date}.get(field) or getattr(EditSubStates, field),
            # A paid one-off payment gets a new date to be paid again.
            resume_once=field == "date" and sub.is_settled,
        )
        back = f"sub:manage:{sub.id}"
        current = {"method": sub.payment_method, "note": sub.note, "promo": sub.promo_end_date}
        clear = f"sub:clear:{sub.id}:{field}" if current.get(field) else None
        markup = edit_cancel_kb(back, clear_cb=clear)
        methods = {}
        if field == "method":
            methods = await saved_payment_methods(db, space.chat_id)
            markup = payment_methods_kb(methods, f"sub:method:{sub.id}", back, clear_cb=clear)
        text = format_edit_question(sub, field, space_today(space), has_choices=bool(methods))
        await input_prompt(db, call, state, text, cancel_markup=markup)
    await call.answer()


async def _start_edit(
    state: FSMContext, space: Space, sub: Subscription, step: State, *, resume_once: bool = False
) -> None:
    await state.set_state(step)
    await state.update_data(
        edit_sub_id=sub.id,
        edit_chat_id=space.chat_id,
        edit_version=sub.updated_at,
        resume_once=resume_once,
    )


async def _ask_with_choices(
    db: Database,
    call: CallbackQuery,
    state: FSMContext,
    space: Space,
    sub: Subscription,
    step: State,
    text: str,
    markup: InlineKeyboardMarkup,
) -> None:
    """Show ready answers. In a private chat the answer can also be typed right away."""
    if space.is_group:
        await safe_edit_or_send(db, call, text, reply_markup=markup)
        return
    await _start_edit(state, space, sub, step)
    await input_prompt(db, call, state, text, cancel_markup=markup, optional=True)


async def _ask_period(
    db: Database, call: CallbackQuery, state: FSMContext, space: Space, sub: Subscription
) -> None:
    await _ask_with_choices(
        db,
        call,
        state,
        space,
        sub,
        EditSubStates.period_custom,
        format_edit_question(sub, "period", space_today(space)),
        period_kb(f"sub:eper:{sub.id}", f"sub:manage:{sub.id}", f"sub:eper:{sub.id}:custom"),
    )


async def _ask_reminders(
    db: Database, call: CallbackQuery, state: FSMContext, space: Space, sub: Subscription
) -> None:
    await _ask_with_choices(
        db,
        call,
        state,
        space,
        sub,
        EditSubStates.remind_custom,
        format_edit_question(
            sub, "remind", space_today(space), reminders_off=space.reminders_off
        ),
        remind_days_kb(
            sub.remind_days,
            toggle_prefix=f"sub:erem:{sub.id}",
            custom_cb=f"sub:eremc:{sub.id}",
            done_cb=f"sub:manage:{sub.id}",
        ),
    )


async def _show_saved(
    db: Database, call: CallbackQuery, space: Space, sub: Subscription, banner: str = "✓ Сохранено"
) -> None:
    today = space_today(space)
    await safe_edit_or_send(
        db,
        call,
        payment_card(space, sub, today, banner),
        reply_markup=subscription_card_kb(sub, today=today),
    )


@router.callback_query(StateFilter(EditSubStates), F.data.startswith("sub:clear:"))
async def cb_clear_field(
    call: CallbackQuery, db: Database, bot: Bot, state: FSMContext
) -> None:
    """Remove an optional detail, or answer that the price after a promo is not known."""
    assert isinstance(call.message, Message) and call.data
    _, _, sub_id, field = call.data.split(":")
    space = await _editable_space(call, db, bot)
    if space is None:
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id))
    draft = await state.get_data()
    if sub is None or sub.is_archived or sub.id != draft.get("edit_sub_id"):
        await call.answer(CHANGED if sub else GONE, show_alert=True)
        return
    updated = await db.update_subscription(
        sub.id,
        expected=sub,
        **{
            "method": {"payment_method": ""},
            "note": {"note": ""},
            "promo": _without_promo(sub),
            "promo_amount": {
                "amount_minor": sub.amount_on(space_today(space)),
                "promo_end_date": draft.get("promo_end_date"),
                "promo_after_amount_minor": None,
            },
        }[field],
    )
    if updated is None:
        await call.answer(CHANGED, show_alert=True)
        return
    await state.clear()
    await _show_saved(db, call, space, updated)
    await call.answer()


@router.callback_query(EditSubStates.method, F.data.startswith("sub:method:"))
async def cb_select_payment_method(
    call: CallbackQuery, db: Database, bot: Bot, state: FSMContext
) -> None:
    assert isinstance(call.message, Message) and call.data
    _, _, sub_id, token = call.data.split(":")
    space = await _editable_space(call, db, bot)
    if space is None:
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id))
    draft = await state.get_data()
    if (
        sub is None or sub.is_archived or sub.id != draft.get("edit_sub_id")
        or sub.updated_at != draft.get("edit_version")
    ):
        await call.answer(CHANGED, show_alert=True)
        return
    methods = await saved_payment_methods(db, space.chat_id)
    if token not in methods:
        await call.answer(METHOD_GONE, show_alert=True)
        return
    updated = await db.update_subscription(sub.id, expected=sub, payment_method=methods[token])
    if updated is None:
        await call.answer(CHANGED, show_alert=True)
        return
    await state.clear()
    await _show_saved(db, call, space, updated)
    await call.answer()


@router.callback_query(F.data.startswith("sub:eper:"))
async def cb_edit_period_apply(
    call: CallbackQuery, db: Database, bot: Bot, state: FSMContext
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    parts = (call.data or "").split(":")
    if len(parts) < 4 or not parts[2].isdigit():
        await call.answer()
        return
    sub_id, period = int(parts[2]), ":".join(parts[3:])
    found = await _editable_sub(call, db, bot, sub_id)
    if found is None:
        return
    space, sub = found
    if period == "custom":
        await _start_edit(state, space, sub, EditSubStates.period_custom)
        await input_prompt(
            db,
            call,
            state,
            f"<b>{esc(sub.name)} · период</b>\n{PERIOD_INPUT_HINT}",
            cancel_markup=edit_cancel_kb(f"sub:edit:{sub.id}:period"),
        )
        await call.answer()
        return
    changes = {}
    if period.startswith("repair:"):
        period = period.removeprefix("repair:")
        if parse_period_input(sub.payment_method) != period:
            await call.answer(CHANGED, show_alert=True)
            return
        changes["payment_method"] = ""
    updated = await db.update_subscription(sub.id, expected=sub, billing_period=period, **changes)
    if updated is None:
        await call.answer(CHANGED, show_alert=True)
        return
    await _show_saved(db, call, space, updated)
    await call.answer()


@router.callback_query(F.data.startswith("sub:erem:"))
async def cb_edit_remind_toggle(
    call: CallbackQuery, db: Database, bot: Bot, state: FSMContext
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    parts = (call.data or "").split(":")
    if len(parts) != 4 or not parts[2].isdigit() or not parts[3].isdigit():
        await call.answer()
        return
    sub_id, day = int(parts[2]), int(parts[3])
    found = await _editable_sub(call, db, bot, sub_id)
    if found is None:
        return
    space, sub = found
    current = set(sub.remind_days)
    if day in current:
        current.remove(day)
    elif len(current) >= 6:
        await call.answer(TOO_MANY_REMINDERS, show_alert=True)
        return
    else:
        current.add(day)
    updated = await db.update_subscription(
        sub.id, expected=sub, remind_days=sorted(current, reverse=True)
    )
    if updated is None:
        await call.answer(CHANGED, show_alert=True)
        return
    await _ask_reminders(db, call, state, space, updated)
    await call.answer()


@router.callback_query(F.data.startswith("sub:eremc:"))
async def cb_edit_remind_custom(
    call: CallbackQuery,
    bot: Bot,
    state: FSMContext,
    db: Database,
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    sub_id_s = (call.data or "").removeprefix("sub:eremc:")
    if not sub_id_s.isdigit():
        await call.answer()
        return
    found = await _editable_sub(call, db, bot, int(sub_id_s))
    if found is None:
        return
    space, sub = found
    await _start_edit(state, space, sub, EditSubStates.remind_custom)
    await input_prompt(
        db,
        call,
        state,
        f"<b>{esc(sub.name)} · напоминания</b>\n{REMIND_QUESTION}",
        cancel_markup=edit_cancel_kb(f"sub:edit:{sub.id}:remind"),
    )
    await call.answer()


# The question every step asks; answers are read the same way as on a new card.
EDIT_FIELDS = {
    EditSubStates.name.state: "name",
    EditSubStates.amount.state: "amount",
    EditSubStates.date.state: "date",
    EditSubStates.method.state: "method",
    EditSubStates.note.state: "note",
    EditSubStates.promo_date.state: "promo",
    EditSubStates.promo_after.state: "promo_amount",
    EditSubStates.remind_custom.state: "reminders",
    EditSubStates.period_custom.state: "period",
}


@router.message(StateFilter(EditSubStates), F.text, ~F.text.startswith("/"))
async def msg_edit_answer(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription, raw_state: str
) -> None:
    today = space_today(await ensure_chat_space(db, message))
    data = await state.get_data()
    known = {
        "currency": edit_sub.currency,
        "billing_period": edit_sub.billing_period,
        "remind_days": edit_sub.remind_days,
        "custom_reminders": True,  # A new period keeps the reminders as they are.
        "pending_promo_date": data.get("promo_end_date"),
    }
    changes, error = parse_answer(
        EDIT_FIELDS[raw_state], (message.text or "").strip(), known, today
    )
    if error:
        await ask_again(db, message, state, error)
        return
    if promo_end := changes.pop("pending_promo_date", None):
        await state.set_state(EditSubStates.promo_after)
        await state.update_data(promo_end_date=promo_end)
        await input_prompt(
            db,
            message,
            state,
            f"<b>{esc(edit_sub.name)} · промо-цена</b>\n"
            f"Сколько будет стоить после "
            f"{format_date_ru(date.fromisoformat(promo_end), today, full=True)}? "
            f"Напиши сумму в {esc(currency_symbol(edit_sub.currency))}.",
            cancel_markup=edit_cancel_kb(
                f"sub:manage:{edit_sub.id}",
                clear_cb=f"sub:clear:{edit_sub.id}:promo_amount",
                clear_text="Не знаю",
            ),
        )
        await try_delete_user_message(message)
        return
    if "amount_minor" in changes:
        changes |= _amount_changes(
            edit_sub, changes.pop("amount_minor"), changes.pop("currency"), today
        )
    elif "promo_end_date" in changes:
        # A new promo is about the price of today: an earlier one may be over by now.
        changes |= (
            {"amount_minor": edit_sub.amount_on(today)}
            if changes["promo_end_date"]
            else _without_promo(edit_sub)
        )
    if "next_billing_date" in changes:
        picked = date.fromisoformat(changes["next_billing_date"])
        if data.get("resume_once"):
            if picked < today or await db.was_paid(edit_sub.id, picked):
                hint = "Нужна сегодняшняя или будущая, за которую ещё нет отметки об оплате."
                await ask_again(db, message, state, f"<b>Эта дата не подходит.</b> {hint}")
                return
            changes["is_paused"] = False
        if not edit_sub.requires_confirmation:
            # An automatic payment with a past date is already on its way to the next one.
            period = changes.get("billing_period", edit_sub.billing_period)
            picked = roll_forward_to_date(picked, period, changes["anchor_day"], today)
        changes["next_billing_date"] = picked
    await _finish_edit(message, state, db, edit_sub, **changes)


def _without_promo(sub: Subscription) -> dict[str, Any]:
    """Without the promo the price shown on the page stays, not the promo price behind it."""
    return {
        "amount_minor": sub.amount_on(sub.next_billing_date),
        "promo_end_date": None,
        "promo_after_amount_minor": None,
    }


def _amount_changes(
    sub: Subscription, minor: int, currency: str, today: date
) -> dict[str, Any]:
    if sub.promo_end_date is not None and sub.promo_end_date < today:
        return _without_promo(sub) | {"currency": currency, "amount_minor": minor}
    if currency != sub.currency:
        return {"currency": currency, "amount_minor": minor, "promo_after_amount_minor": None}
    if (
        sub.promo_end_date is not None
        and sub.promo_after_amount_minor is not None
        and sub.next_billing_date > sub.promo_end_date
    ):
        return {"promo_after_amount_minor": minor}
    return {"amount_minor": minor}


async def _finish_edit(
    message: Message, state: FSMContext, db: Database, sub: Subscription, **changes: Any
) -> None:
    data = await state.get_data()
    panel_id = data.get("panel_id") if message.chat.type == "private" else None
    await state.clear()
    updated = await db.update_subscription(sub.id, expected=sub, **changes)
    if updated is None:
        text, markup = f"<b>{CHANGED}</b>", way_out_kb()
    else:
        space = await ensure_chat_space(db, message)
        today = space_today(space)
        text = payment_card(space, updated, today, "✓ Сохранено")
        markup = subscription_card_kb(updated, today=today)
    await render_panel(db, message, panel_id, text, reply_markup=markup)
    await try_delete_user_message(message)
