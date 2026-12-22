from __future__ import annotations

import json
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from payping.config import Settings
from payping.dates import format_date_ru, roll_forward_to_date, space_zone
from payping.db import Database
from payping.formatting import (
    esc,
    format_edit_question,
    format_list_text,
    format_postpone_text,
    format_subscription_card,
    format_subscription_menu,
)
from payping.handlers.answers import parse_answer
from payping.handlers.helpers import (
    Words,
    ask_again,
    ensure_chat_space,
    get_bot_username,
    input_prompt,
    is_digest,
    on_screen,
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
    postpone_kb,
    remind_days_kb,
    reminder_actions_kb,
    subscription_card_kb,
    subscription_manage_kb,
    subscriptions_list_kb,
    way_out_kb,
)
from payping.models import Space, Subscription, format_money
from payping.parsing import PERIOD_INPUT_HINT, REMIND_QUESTION, parse_period_input
from payping.permissions import can_edit_space
from payping.rates import FxRatesService, compute_totals, convert_minor, yearly_equivalent_minor
from payping.screens import SCREEN_IDLE, ReminderRow, edit_message, handled_reminder

router = Router(name="subscriptions")
PAGE_SIZE = 6
CHANGED = "Платёж уже изменился. Открой его заново."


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
async def cb_view_sub(call: CallbackQuery, state: FSMContext, db: Database) -> None:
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
    space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None:
        await call.answer("Платёж не найден или уже удалён", show_alert=True)
        return
    today = space_today(space)
    if action in {"manage", "details", "actions"} and not sub.is_archived:
        text = format_subscription_menu(sub, today, action)
        markup = subscription_manage_kb(sub, action, back_cb=f"sub:view:{':'.join([sub_id_s, *args])}")
    else:
        text = format_subscription_card(sub, today)
        markup = subscription_card_kb(sub, page, today=today, sort_by=sort_by)
    await safe_edit_or_send(db, call, text, reply_markup=markup)
    await call.answer()
    if action == "view":
        await _dismiss_reminder(db, call.message, "Платёж открыт")


@router.callback_query(F.data.startswith("sub:history:"))
async def cb_payment_history(call: CallbackQuery, db: Database) -> None:
    assert isinstance(call.message, Message) and call.data
    _, _, sub_id_s, *args = call.data.split(":")
    space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None:
        await call.answer("Платёж недоступен.", show_alert=True)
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


async def _dismiss_reminder(db: Database, message: Message, fallback: str) -> None:
    """Take a separate reminder about one payment out of a private chat once it is handled."""
    if message.chat.type != "private" or not message.reply_markup or is_digest(message):
        return
    buttons = [b.callback_data or "" for row in message.reply_markup.inline_keyboard for b in row]
    # Promo reminders have only Open and Archive, also on older keyboards.
    promo = (
        len(buttons) == 2
        and buttons[0].startswith("sub:view:")
        and buttons[1].startswith("sub:archive:")
    )
    if not promo and not any(b.startswith(("sub:paid_rem:", "sub:undo_rem:")) for b in buttons):
        return
    if await on_screen(db, message):
        return
    try:
        await message.delete()
    except TelegramAPIError:
        # Older messages may still be editable. Retire their action buttons.
        with suppress(TelegramAPIError):
            await message.edit_text(esc(fallback), reply_markup=None)
    await db.forget_reminder_message(message.chat.id, message.message_id)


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


async def _update_reminder(
    call: CallbackQuery, db: Database, space: Space, sub: Subscription
) -> None:
    """Show on a separate reminder what has just been done with its payment ``sub``."""
    message = call.message
    assert isinstance(message, Message) and message.bot is not None
    # Several people may handle payments of one reminder at the same time.
    async with db.screen_lock(space.chat_id, -1):
        reminder = await db.get_reminder_message(space.chat_id)
        content = json.loads(reminder.content) if reminder else {"items": [], "extra": []}
        current = reminder is not None and reminder.message_id == message.message_id
        view = await handled_reminder(
            db,
            space,
            content["items"]
            if current and not content["extra"]
            else await _rows_from_buttons(db, message),
            fresh=current or message.message_id in content["extra"],
        )
        if view is None:
            text = f"<b>{esc(sub.name)}</b>\n<i>Дата уже прошла, следующая — в платеже.</i>"
            view = text, reminder_actions_kb([sub], billing_ids=set())
        shown = await edit_message(message.bot, message.chat.id, message.message_id, *view)
    if not shown:
        await safe_edit_or_send(db, call, *view)
        return
    # The main screen above the reminder lists the same payment.
    await db.outdate_screens(
        space.chat_id, datetime.now(UTC) - (SCREEN_IDLE if space.is_group else timedelta(0))
    )


async def _answer_after_commit(call: CallbackQuery, text: str) -> None:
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
        await call.answer("Нет прав отмечать оплату в этом чате.", show_alert=True)
        return
    if sub is None or sub.is_archived or sub.is_paused or sub.next_billing_date.isoformat() != due:
        await call.answer(CHANGED, show_alert=True)
        return
    updated = await db.pay_subscription(sub, call.from_user.id)
    if updated is None:
        await call.answer(CHANGED, show_alert=True)
        return
    today = space_today(space)
    on_home = action == "paid_rem" and await on_screen(db, call.message)
    if on_home or (
        action == "paid_rem" and call.message.chat.type == "private" and not is_digest(call.message)
    ):
        confirmation = f"✓ {updated.name[:40]} · оплачено"
        if updated.is_recurring and not updated.is_archived:
            confirmation += f" · далее {format_date_ru(updated.next_billing_date, today)}"
        await _answer_after_commit(call, confirmation)
        if not on_home and await state.get_state():
            # Keep the draft screen and its buttons intact.
            await call.message.edit_text(
                esc(confirmation), reply_markup=payment_receipt_kb(updated, from_reminder=True)
            )
            return
        await show_home(db, call, settings.bot_display_name, fx_service, paid=updated)
        await _dismiss_reminder(db, call.message, confirmation)
        return
    if action == "paid_rem":
        await _answer_after_commit(call, "Оплата отмечена")
        await _update_reminder(call, db, space, updated)
        return
    receipt_date = format_date_ru(sub.next_billing_date, today, full=True)
    banner = f"✓ Оплата за {receipt_date} отмечена"
    if updated.is_recurring and not updated.is_archived:
        banner += f". Следующая — {format_date_ru(updated.next_billing_date, today, full=True)}"
    text = f"<i>{banner}</i>\n\n" + format_subscription_card(updated, today)
    await safe_edit_or_send(db, call, text, reply_markup=payment_receipt_kb(updated))
    await call.answer("Оплата отмечена")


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
        await call.answer("Эта кнопка устарела.", show_alert=True)
        return
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять оплату.", show_alert=True)
        return
    updated = await db.undo_payment(
        int(sub_id), space.chat_id, call.from_user.id, paid_at.isoformat()
    )
    if updated is None:
        await call.answer(
            "Отменить может автор отметки, пока платёж не изменился.", show_alert=True
        )
        return
    if action == "undo_rem":
        await _answer_after_commit(call, "Отметка снята")
        if await on_screen(db, call.message):
            await show_home(db, call, settings.bot_display_name, fx_service)
        elif call.message.chat.type != "private" or is_digest(call.message):
            await _update_reminder(call, db, space, updated)
        else:
            if not await state.get_state():
                await show_home(db, call, settings.bot_display_name, fx_service)
            await _dismiss_reminder(db, call.message, "Отметка снята")
        return
    today = space_today(space)
    await safe_edit_or_send(
        db,
        call,
        "<i>Отметка об оплате снята</i>\n\n" + format_subscription_card(updated, today),
        reply_markup=subscription_card_kb(updated, today=today),
    )
    await call.answer("Отметка снята")


async def _payment_to_postpone(
    call: CallbackQuery, db: Database, bot: Bot
) -> tuple[Space, Subscription] | None:
    """The payment of the tapped button, or None after telling why it cannot be put off."""
    assert isinstance(call.message, Message) and call.data
    _, _, sub_id, *_, due = call.data.split(":")
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять напоминания в этом чате", show_alert=True)
        return None
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id))
    if (
        sub is None
        or sub.is_archived
        or sub.is_paused
        or sub.next_billing_date.isoformat() != due
    ):
        await call.answer(CHANGED, show_alert=True)
        return None
    return space, sub


@router.callback_query(F.data.startswith("sub:later:"))
async def cb_later(call: CallbackQuery, db: Database, bot: Bot) -> None:
    """Ask when to remind again about a payment on the main screen."""
    found = await _payment_to_postpone(call, db, bot)
    if found is None:
        return
    space, sub = found
    await safe_edit_or_send(
        db, call, format_postpone_text(sub, space_today(space)), reply_markup=postpone_kb(sub)
    )
    await call.answer()


@router.callback_query(F.data.startswith("sub:snz:"))
async def cb_snooze(
    call: CallbackQuery, db: Database, bot: Bot, settings: Settings, fx_service: FxRatesService
) -> None:
    found = await _payment_to_postpone(call, db, bot)
    if found is None:
        return
    assert isinstance(call.message, Message) and call.data
    space, sub = found
    now_utc = datetime.now(UTC)
    if call.data.split(":")[3] == "3h":
        fire_at = now_utc + timedelta(hours=3)
        label = "через 3 часа"
    else:
        fire_at = now_utc.astimezone(space_zone(space.timezone)) + timedelta(days=1)
        label = "завтра в это же время"
    if not await db.add_snooze(sub.id, space.chat_id, fire_at, sub.next_billing_date):
        await call.answer(CHANGED, show_alert=True)
        return
    confirmation = f"Напомню {label}"
    await _answer_after_commit(call, confirmation)
    if await on_screen(db, call.message):
        await show_home(db, call, settings.bot_display_name, fx_service)
    elif call.message.chat.type != "private" or is_digest(call.message):
        await _update_reminder(call, db, space, sub)
    else:
        await _dismiss_reminder(db, call.message, confirmation)


@router.callback_query(F.data.startswith("sub:pause:"))
async def cb_pause(call: CallbackQuery, db: Database, bot: Bot, state: FSMContext) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    sub_id_s, previous = (call.data or "").removeprefix("sub:pause:").split(":")
    if not sub_id_s.isdigit():
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять платежи этого чата.", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None or sub.is_archived:
        await call.answer("Платёж не найден", show_alert=True)
        return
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
            "Напиши дату: <code>16</code>, <code>16.12</code> или <code>16 декабря</code>.",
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
    banner = (
        "<i>Платёж на паузе — напоминаний не будет, в расходах он не считается.</i>"
        if updated.is_paused
        else "<i>✓ Платёж снова активен</i>"
    )
    await safe_edit_or_send(
        db,
        call,
        banner + "\n\n" + format_subscription_card(updated, today),
        reply_markup=subscription_card_kb(updated, today=today),
    )
    await call.answer("На паузе" if updated.is_paused else "Возобновлено")


@router.callback_query(F.data.startswith("sub:archive:"))
@router.callback_query(F.data.startswith("sub:manual:"))
async def cb_subscription_preference(call: CallbackQuery, db: Database, bot: Bot) -> None:
    assert isinstance(call.message, Message) and call.data
    _, action, sub_id, value = call.data.split(":")
    space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id))
    if sub is None or not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Платёж недоступен.", show_alert=True)
        return
    if action == "manual" and (sub.is_archived or not sub.is_recurring):
        await call.answer("Этот режим доступен для активных регулярных платежей.", show_alert=True)
        return
    field = "is_archived" if action == "archive" else "manual_payment"
    enabled = value == "1"
    if getattr(sub, field) == enabled:
        await call.answer("Уже обновлено")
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
            "✓ Буду ждать, пока ты отметишь оплату кнопкой «Оплачено»"
            if updated.manual_payment
            else "✓ Дата будет сама переходить на следующую после списания"
        )
        toast = "Сохранено"
    elif updated.is_archived:
        banner, toast = "✓ Перенесено в архив. История оплат сохранена.", "В архиве"
    else:
        banner, toast = "✓ Платёж снова активен", "Возвращено из архива"
    await safe_edit_or_send(
        db,
        call,
        f"<i>{banner}</i>\n\n" + format_subscription_card(updated, today),
        reply_markup=subscription_card_kb(updated, today=today),
    )
    await call.answer(toast)
    if action == "archive" and enabled:
        await _dismiss_reminder(db, call.message, toast)


@router.callback_query(F.data.startswith("sub:del:"))
async def cb_delete_prompt(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    sub_id_s = (call.data or "").removeprefix("sub:del:")
    if not sub_id_s.isdigit():
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав удалять платежи этого чата.", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None or not sub.is_archived:
        await call.answer("Удаление доступно из архива.", show_alert=True)
        return
    await safe_edit_or_send(
        db,
        call,
        f"<b>Удалить «{esc(sub.name)}» насовсем?</b>\n"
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
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав удалять в этом чате", show_alert=True)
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
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять платежи этого чата.", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None or sub.is_archived:
        await call.answer("Платёж не найден", show_alert=True)
        return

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
        format_edit_question(sub, "remind", space_today(space)),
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
        f"<i>{banner}</i>\n\n{format_subscription_card(sub, today)}",
        reply_markup=subscription_card_kb(sub, today=today),
    )


@router.callback_query(StateFilter(EditSubStates), F.data.startswith("sub:clear:"))
async def cb_clear_field(
    call: CallbackQuery, db: Database, bot: Bot, state: FSMContext
) -> None:
    """Remove an optional detail, or answer that the price after a promo is not known."""
    assert isinstance(call.message, Message) and call.data
    _, _, sub_id, field = call.data.split(":")
    space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id))
    draft = await state.get_data()
    if (
        sub is None
        or sub.is_archived
        or sub.id != draft.get("edit_sub_id")
        or not await can_edit_space(bot, space, call.from_user.id)
    ):
        await call.answer("Платёж недоступен.", show_alert=True)
        return
    updated = await db.update_subscription(
        sub.id,
        expected=sub,
        **{
            "method": {"payment_method": ""},
            "note": {"note": ""},
            "promo": {"promo_end_date": None, "promo_after_amount_minor": None},
            "promo_amount": {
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
    await call.answer("Сохранено" if field == "promo_amount" else "Убрано")


@router.callback_query(EditSubStates.method, F.data.startswith("sub:method:"))
async def cb_select_payment_method(
    call: CallbackQuery, db: Database, bot: Bot, state: FSMContext
) -> None:
    assert isinstance(call.message, Message) and call.data
    _, _, sub_id, token = call.data.split(":")
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять платежи этого чата.", show_alert=True)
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
        await call.answer("Этот способ оплаты больше недоступен.", show_alert=True)
        return
    updated = await db.update_subscription(sub.id, expected=sub, payment_method=methods[token])
    if updated is None:
        await call.answer(CHANGED, show_alert=True)
        return
    await state.clear()
    await _show_saved(db, call, space, updated)
    await call.answer("Способ оплаты сохранён")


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
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять платежи этого чата.", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None or sub.is_archived:
        await call.answer("Платёж не найден", show_alert=True)
        return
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
    await call.answer("Период сохранён")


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
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять платежи этого чата.", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None or sub.is_archived:
        await call.answer("Платёж не найден", show_alert=True)
        return
    current = set(sub.remind_days)
    if day in current:
        current.remove(day)
    elif len(current) >= 6:
        await call.answer("Можно выбрать до 6 интервалов.", show_alert=True)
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
    space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None or sub.is_archived or not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Платёж недоступен.", show_alert=True)
        return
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
            f"<b>Сколько будет стоить после "
            f"{format_date_ru(date.fromisoformat(promo_end), today, full=True)}?</b>\n"
            f"Напиши сумму в {esc(edit_sub.currency)}.",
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
            edit_sub, changes.pop("amount_minor"), changes.pop("currency")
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


def _amount_changes(sub: Subscription, minor: int, currency: str) -> dict[str, Any]:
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
        today = space_today(await ensure_chat_space(db, message))
        text = f"<i>✓ Сохранено</i>\n\n{format_subscription_card(updated, today)}"
        markup = subscription_card_kb(updated, today=today)
    await render_panel(db, message, panel_id, text, reply_markup=markup)
    await try_delete_user_message(message)
