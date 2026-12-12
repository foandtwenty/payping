from __future__ import annotations

from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from payping.config import Settings
from payping.dates import format_date_ru, roll_forward_to_date, space_zone
from payping.db import Database
from payping.formatting import (
    esc,
    format_list_text,
    format_subscription_card,
    format_subscription_menu,
)
from payping.handlers.helpers import (
    ensure_chat_space,
    get_bot_username,
    home_screen,
    input_prompt,
    render_panel,
    safe_edit_or_send,
    saved_payment_methods,
    space_today,
    topic_id,
    try_delete_user_message,
)
from payping.keyboards import (
    delete_confirm_kb,
    edit_cancel_kb,
    home_payment_row,
    payment_methods_kb,
    payment_receipt_kb,
    period_kb,
    remind_days_kb,
    reminder_payment_row,
    subscription_card_kb,
    subscription_manage_kb,
    subscriptions_list_kb,
)
from payping.models import Space, Subscription, format_money
from payping.parsing import (
    PAYMENT_METHOD_HINT,
    PERIOD_INPUT_HINT,
    parse_amount_and_currency,
    parse_date_input,
    parse_payment_method,
    parse_period_input,
    parse_remind_days,
)
from payping.permissions import can_edit_space
from payping.rates import FxRatesService, compute_totals, convert_minor, yearly_equivalent_minor

router = Router(name="subscriptions")
PAGE_SIZE = 6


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


def _is_digest(message: Message) -> bool:
    return bool(message.reply_markup and any(
        button.callback_data == "nav:list:0"
        for row in message.reply_markup.inline_keyboard
        for button in row
    ))


async def _dismiss_reminder(db: Database, message: Message, fallback: str) -> None:
    if message.chat.type != "private" or not message.reply_markup or _is_digest(message):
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
    screen = await db.get_screen(message.chat.id, topic_id(message))
    if screen and screen[0] == message.message_id:
        return
    try:
        await message.delete()
    except TelegramAPIError:
        # Older messages may still be editable. Retire their action buttons.
        try:
            await message.edit_text(esc(fallback), reply_markup=None)
        except TelegramAPIError:
            pass


async def _update_reminder_receipt(
    call: CallbackQuery, db: Database, sub: Subscription, text: str, markup: InlineKeyboardMarkup,
    *, paid: bool,
) -> None:
    assert isinstance(call.message, Message)
    keyboard = call.message.reply_markup
    try:
        if keyboard and _is_digest(call.message):
            target = f"sub:{'paid_rem' if paid else 'undo_rem'}:{sub.id}:"
            rows = [
                reminder_payment_row(sub, paid=paid)
                if any((button.callback_data or "").startswith(target) for button in row)
                else row
                for row in keyboard.inline_keyboard
            ]
            await call.message.edit_reply_markup(
                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
            )
        else:
            await call.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as exc:
        reason = str(exc).lower()
        if "message is not modified" in reason:
            return
        if "message to edit not found" not in reason and "message can't be edited" not in reason:
            raise
        await safe_edit_or_send(db, call, text, reply_markup=markup)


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
        await call.answer("Эта кнопка устарела. Открой платёж через /list.", show_alert=True)
        return
    updated = await db.pay_subscription(sub, call.from_user.id)
    if updated is None:
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return
    today = space_today(space)
    if action == "paid_rem" and call.message.chat.type == "private" and not _is_digest(call.message):
        confirmation = f"✓ {updated.name[:40]} · оплачено"
        if updated.is_recurring and not updated.is_archived:
            confirmation += f" · далее {format_date_ru(updated.next_billing_date, today)}"
        await _answer_after_commit(call, confirmation)
        if await state.get_state():
            # Keep the draft screen and its buttons intact.
            await call.message.edit_text(
                esc(confirmation), reply_markup=payment_receipt_kb(updated, from_reminder=True)
            )
            return
        text, menu = await home_screen(db, space, settings.bot_display_name, fx_service, None)
        menu.inline_keyboard.append(home_payment_row(updated))
        await safe_edit_or_send(db, call, text, reply_markup=menu)
        await _dismiss_reminder(db, call.message, confirmation)
        return
    receipt_date = format_date_ru(sub.next_billing_date, today, full=True)
    banner = f"✓ Оплата за {receipt_date} отмечена"
    if updated.is_recurring and not updated.is_archived:
        banner += f". Следующая — {format_date_ru(updated.next_billing_date, today, full=True)}"
    text = f"<i>{banner}</i>\n\n" + format_subscription_card(updated, today)
    from_reminder = action == "paid_rem"
    markup = payment_receipt_kb(updated, from_reminder=from_reminder)
    if from_reminder:
        await _update_reminder_receipt(call, db, updated, text, markup, paid=True)
    else:
        await safe_edit_or_send(db, call, text, reply_markup=markup)
    await call.answer("Оплата отмечена")


@router.callback_query(F.data.startswith(("sub:undo:", "sub:undo_rem:")))
async def cb_undo_payment(call: CallbackQuery, db: Database, bot: Bot, state: FSMContext) -> None:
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
    today = space_today(space)
    text = "<i>Отметка об оплате снята</i>\n\n" + format_subscription_card(updated, today)
    markup = subscription_card_kb(updated, today=today)
    if (
        action == "undo_rem"
        and call.message.chat.type == "private"
        and not _is_digest(call.message)
        and await state.get_state()
    ):
        await _answer_after_commit(call, "Отметка снята")
        await _dismiss_reminder(db, call.message, "Отметка снята")
        return
    if action == "undo_rem":
        await _update_reminder_receipt(call, db, updated, text, markup, paid=False)
    else:
        await safe_edit_or_send(db, call, text, reply_markup=markup)
    await call.answer("Отметка снята")


@router.callback_query(F.data.startswith("sub:snz:"))
async def cb_snooze(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    parts = (call.data or "").split(":")
    if len(parts) != 5 or not parts[2].isdigit():
        await call.answer()
        return
    sub_id = int(parts[2])
    duration = parts[3]
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять напоминания в этом чате", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if (
        sub is None
        or sub.is_archived
        or sub.is_paused
        or sub.next_billing_date.isoformat() != parts[4]
    ):
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return

    now_utc = datetime.now(UTC)
    if duration == "3h":
        fire_at = now_utc + timedelta(hours=3)
        label = "через 3 часа"
    else:
        fire_at = now_utc.astimezone(space_zone(space.timezone)) + timedelta(days=1)
        label = "завтра в это же время"

    if not await db.add_snooze(sub.id, space.chat_id, fire_at, sub.next_billing_date):
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return
    confirmation = f"Напомню {label}"
    await _answer_after_commit(call, confirmation)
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
        await call.answer("Статус уже изменился. Открой платёж через /list.", show_alert=True)
        return
    if sub.is_paused and not sub.is_recurring:
        await state.set_state(EditSubStates.date)
        await state.update_data(
            edit_sub_id=sub.id,
            edit_chat_id=space.chat_id,
            edit_version=sub.updated_at,
            resume_once=True,
        )
        await input_prompt(
            db,
            call,
            state,
            "<b>Когда оплатить?</b>\nНапиши новую дату, например <code>16.12</code>.",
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
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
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
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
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

    await state.clear()
    await state.update_data(
        edit_sub_id=sub.id, edit_chat_id=space.chat_id, edit_version=sub.updated_at
    )

    if field == "period":
        await safe_edit_or_send(
            db,
            call,
            f"<b>{esc(sub.name)} · период</b>\nКак часто списывается?",
            reply_markup=period_kb(
                f"sub:eper:{sub.id}", f"sub:manage:{sub.id}", f"sub:eper:{sub.id}:custom"
            ),
        )
        await call.answer()
        return

    if field == "remind":
        await safe_edit_or_send(
            db,
            call,
            f"<b>{esc(sub.name)} · напоминания</b>\n"
            "За сколько дней до списания напомнить? Можно выбрать несколько.",
            reply_markup=remind_days_kb(
                sub.remind_days,
                toggle_prefix=f"sub:erem:{sub.id}",
                custom_cb=f"sub:eremc:{sub.id}",
                done_cb=f"sub:manage:{sub.id}",
            ),
        )
        await call.answer()
        return

    prompts = {
        "name": (
            EditSubStates.name,
            f"<b>{esc(sub.name)} · название</b>\nНапиши новое название, до 80 символов.",
        ),
        "amount": (
            EditSubStates.amount,
            (f"<b>{esc(sub.name)} · сумма</b>\nНапиши новую сумму, например <code>650</code> или "
            f"<code>20$</code>. Без валюты оставлю {esc(sub.currency)}."),
        ),
        "date": (
            EditSubStates.date,
            (f"<b>{esc(sub.name)} · дата списания</b>\nКогда следующее списание? Например, "
            "<code>16</code>, <code>16.12</code> или <code>19.11.2027</code>."),
        ),
        "method": (
            EditSubStates.method,
            (f"<b>{esc(sub.name)} · способ оплаты</b>\nНапример, <code>Visa 4029</code>. "
            "Чтобы убрать, отправь <code>-</code>."),
        ),
        "note": (
            EditSubStates.note,
            (f"<b>{esc(sub.name)} · заметка</b>\nНапример, ссылка на отмену подписки. "
            "Чтобы убрать, отправь <code>-</code>."),
        ),
        "promo": (
            EditSubStates.promo_date,
            (f"<b>{esc(sub.name)} · промо-цена</b>\nДо какого числа действует? Например, "
            "<code>16.02</code>. Чтобы убрать промо, отправь <code>-</code>."),
        ),
    }
    if field not in prompts:
        await call.answer()
        return
    target_state, prompt_text = prompts[field]
    await state.set_state(target_state)
    back = f"sub:manage:{sub.id}"
    markup = edit_cancel_kb(back)
    if field == "method":
        methods = await saved_payment_methods(db, space.chat_id)
        markup = payment_methods_kb(methods, f"sub:method:{sub.id}", back)
        if methods:
            prompt_text = (
                f"<b>{esc(sub.name)} · способ оплаты</b>\n"
                "Выбери из сохранённых или напиши новый. Чтобы убрать, отправь <code>-</code>."
            )
    await input_prompt(
        db,
        call,
        state,
        prompt_text,
        cancel_markup=markup,
    )
    await call.answer()


@router.callback_query(EditSubStates.method, F.data.startswith("sub:method:"))
async def cb_select_payment_method(
    call: CallbackQuery, db: Database, bot: Bot, state: FSMContext
) -> None:
    assert isinstance(call.message, Message) and call.data
    _, _, sub_id, token = call.data.split(":")
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id))
    draft = await state.get_data()
    if (
        sub is None or sub.is_archived or sub.id != draft.get("edit_sub_id")
        or sub.updated_at != draft.get("edit_version")
    ):
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return
    methods = await saved_payment_methods(db, space.chat_id)
    if token not in methods:
        await call.answer("Этот способ оплаты больше недоступен.", show_alert=True)
        return
    updated = await db.update_subscription(sub.id, expected=sub, payment_method=methods[token])
    if updated is None:
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return
    await state.clear()
    today = space_today(space)
    await safe_edit_or_send(
        db,
        call,
        format_subscription_card(updated, today),
        reply_markup=subscription_card_kb(updated, today=today),
    )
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
        await call.answer("Нет прав", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None or sub.is_archived:
        await call.answer("Платёж не найден", show_alert=True)
        return
    if period == "custom":
        await state.set_state(EditSubStates.period_custom)
        await state.update_data(
            edit_sub_id=sub.id, edit_chat_id=space.chat_id, edit_version=sub.updated_at
        )
        await input_prompt(
            db,
            call,
            state,
            PERIOD_INPUT_HINT,
            cancel_markup=edit_cancel_kb(f"sub:edit:{sub.id}:period"),
        )
        await call.answer()
        return
    changes = {}
    if period.startswith("repair:"):
        period = period.removeprefix("repair:")
        if parse_period_input(sub.payment_method) != period:
            await call.answer("Эта кнопка устарела. Открой платёж через /list.", show_alert=True)
            return
        changes["payment_method"] = ""
    updated = await db.update_subscription(sub.id, expected=sub, billing_period=period, **changes)
    if updated is None:
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return
    today = space_today(space)
    await safe_edit_or_send(
        db,
        call,
        format_subscription_card(updated, today),
        reply_markup=subscription_card_kb(updated, today=today),
    )
    await call.answer("Период обновлён")


@router.callback_query(F.data.startswith("sub:erem:"))
async def cb_edit_remind_toggle(call: CallbackQuery, db: Database, bot: Bot) -> None:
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
        await call.answer("Нет прав", show_alert=True)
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
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return
    await safe_edit_or_send(
        db,
        call,
        f"<b>{esc(updated.name)} · напоминания</b>\n"
        "За сколько дней до списания напомнить? Можно выбрать несколько.",
        reply_markup=remind_days_kb(
            updated.remind_days,
            toggle_prefix=f"sub:erem:{updated.id}",
            custom_cb=f"sub:eremc:{updated.id}",
            done_cb=f"sub:manage:{updated.id}",
        ),
    )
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
        await call.answer("Платёж недоступен. Открой список через /list.", show_alert=True)
        return
    await state.set_state(EditSubStates.remind_custom)
    await state.update_data(
        edit_sub_id=sub.id, edit_chat_id=space.chat_id, edit_version=sub.updated_at
    )
    await input_prompt(
        db,
        call,
        state,
        "<b>Свой срок</b>\nЗа сколько дней напомнить? До 6 чисел через запятую, "
        "например <code>10, 2, 0</code> (0 — в день оплаты).",
        cancel_markup=edit_cancel_kb(f"sub:edit:{sub.id}:remind"),
    )
    await call.answer()


async def _finish_edit(
    message: Message, state: FSMContext, db: Database, sub: Subscription, **changes: Any
) -> None:
    data = await state.get_data()
    panel_id = data.get("panel_id") if message.chat.type == "private" else None
    await state.clear()
    updated = await db.update_subscription(sub.id, expected=sub, **changes)
    if updated is None:
        await render_panel(db, message, panel_id, "Платёж уже изменился. Открой его через /list.")
        return
    space = await ensure_chat_space(db, message)
    today = space_today(space)
    await render_panel(
        db,
        message,
        panel_id,
        "<i>✓ Сохранено</i>\n\n" + format_subscription_card(updated, today),
        reply_markup=subscription_card_kb(updated, today=today),
    )
    await try_delete_user_message(message)


@router.message(EditSubStates.period_custom, F.text, ~F.text.startswith("/"))
async def msg_edit_period_custom(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription
) -> None:
    period = parse_period_input(message.text or "")
    if period is None:
        await try_delete_user_message(message)
        await input_prompt(
            db,
            message,
            state,
            PERIOD_INPUT_HINT,
            cancel_markup=edit_cancel_kb(f"sub:edit:{edit_sub.id}:period"),
        )
        return
    await _finish_edit(message, state, db, edit_sub, billing_period=period)


@router.message(EditSubStates.remind_custom, F.text, ~F.text.startswith("/"))
async def msg_edit_remind_custom(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription
) -> None:
    parsed = parse_remind_days(message.text or "")
    if parsed is None:
        await try_delete_user_message(message)
        await input_prompt(
            db,
            message,
            state,
            "<b>Не понял.</b> Напиши до 6 чисел от 0 до 365 через запятую, "
            "например <code>7, 2, 0</code>.",
            cancel_markup=edit_cancel_kb(f"sub:edit:{edit_sub.id}:remind"),
        )
        return
    await _finish_edit(message, state, db, edit_sub, remind_days=parsed)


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


@router.message(EditSubStates.amount, F.text, ~F.text.startswith("/"))
async def msg_edit_amount(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription
) -> None:
    parsed = parse_amount_and_currency(message.text or "")
    if parsed is None:
        await try_delete_user_message(message)
        await input_prompt(
            db,
            message,
            state,
            "<b>Не понял сумму.</b> Напиши, например, <code>650</code> или <code>20$</code>.",
            cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
        )
        return
    minor, currency = parsed
    # A bare number keeps the payment's currency: changing currency needs an explicit sign.
    currency = currency or edit_sub.currency
    await _finish_edit(message, state, db, edit_sub, **_amount_changes(edit_sub, minor, currency))


@router.callback_query(EditSubStates.amount, F.data.startswith("sub:ecur:"))
async def cb_edit_currency_apply(
    call: CallbackQuery,
    bot: Bot,
    state: FSMContext,
    db: Database,
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    parts = (call.data or "").split(":")
    if len(parts) != 5 or not parts[2].isdigit() or not parts[3].isdigit():
        await call.answer()
        return
    sub_id, expected_minor, currency = int(parts[2]), int(parts[3]), parts[4]
    data = await state.get_data()
    minor = data.get("pending_amount_minor")
    space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if minor is not None and int(minor) != expected_minor:
        await call.answer(
            "Эта кнопка устарела. Выбери валюту под последней суммой.", show_alert=True
        )
        return
    if (
        sub is None
        or sub.is_archived
        or minor is None
        or data.get("edit_sub_id") != sub_id
        or data.get("edit_chat_id") != space.chat_id
        or data.get("edit_version") != sub.updated_at
        or not await can_edit_space(bot, space, call.from_user.id)
    ):
        await state.clear()
        await call.answer("Платёж изменился или доступ закрыт. Открой /list.", show_alert=True)
        return
    await state.clear()
    updated = await db.update_subscription(
        sub.id, expected=sub, **_amount_changes(sub, int(minor), currency)
    )
    if updated is None:
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return
    today = space_today(space)
    await safe_edit_or_send(
        db,
        call,
        "<i>✓ Сумма обновлена</i>\n\n" + format_subscription_card(updated, today),
        reply_markup=subscription_card_kb(updated, today=today),
    )
    await call.answer("Обновлено")


@router.message(EditSubStates.date, F.text, ~F.text.startswith("/"))
async def msg_edit_date(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription
) -> None:
    space = await ensure_chat_space(db, message)
    resume = (await state.get_data()).get("resume_once")
    back = "view" if resume else "manage"
    parsed = parse_date_input(message.text or "", space_today(space))
    if parsed is None:
        await try_delete_user_message(message)
        await input_prompt(
            db,
            message,
            state,
            "Напиши дату, например <code>16</code>, <code>16.12</code> или <code>19.11.2027</code>.",
            cancel_markup=edit_cancel_kb(f"sub:{back}:{edit_sub.id}"),
        )
        return
    picked, anchor = parsed
    changes = {"next_billing_date": picked, "anchor_day": anchor}
    if resume:
        if picked < space_today(space) or await db.was_paid(edit_sub.id, picked):
            await try_delete_user_message(message)
            await input_prompt(
                db,
                message,
                state,
                "Выбери сегодняшнюю или будущую дату, за которую ещё не отмечена оплата.",
                cancel_markup=edit_cancel_kb(f"sub:view:{edit_sub.id}"),
            )
            return
        changes["is_paused"] = False
    await _finish_edit(message, state, db, edit_sub, **changes)


@router.message(EditSubStates.name, F.text, ~F.text.startswith("/"))
@router.message(EditSubStates.method, F.text, ~F.text.startswith("/"))
@router.message(EditSubStates.note, F.text, ~F.text.startswith("/"))
async def msg_edit_text(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription
) -> None:
    field, limit = {
        EditSubStates.name.state: ("name", 80),
        EditSubStates.note.state: ("note", 200),
        EditSubStates.method.state: ("payment_method", 80),
    }[await state.get_state()]
    value = (message.text or "").strip()
    if field == "payment_method":
        method = parse_payment_method(value)
        if method is None:
            await try_delete_user_message(message)
            await input_prompt(
                db,
                message,
                state,
                PAYMENT_METHOD_HINT,
                cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
            )
            return
        value = method
    if field == "name" and not value:
        await try_delete_user_message(message)
        await input_prompt(
            db,
            message,
            state,
            "Напиши название платежа.",
            cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
        )
        return
    if len(value) > limit:
        await try_delete_user_message(message)
        await input_prompt(
            db,
            message,
            state,
            f"Сократи текст до {limit} символов.",
            cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
        )
        return
    await _finish_edit(
        message, state, db, edit_sub, **{field: "" if field != "name" and value == "-" else value}
    )


@router.message(EditSubStates.promo_date, F.text, ~F.text.startswith("/"))
async def msg_edit_promo_date(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription
) -> None:
    raw = (message.text or "").strip()
    if raw == "-":
        await _finish_edit(
            message, state, db, edit_sub, promo_end_date=None, promo_after_amount_minor=None
        )
        return
    space = await ensure_chat_space(db, message)
    parsed = parse_date_input(raw, space_today(space))
    if parsed is None or parsed[0] < space_today(space):
        await try_delete_user_message(message)
        await input_prompt(
            db,
            message,
            state,
            "<b>Нужна будущая дата.</b> Например, <code>16.02</code>, "
            "или отправь <code>-</code>, чтобы убрать промо.",
            cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
        )
        return
    await try_delete_user_message(message)
    promo_dt, _ = parsed
    await state.update_data(promo_end_date=promo_dt.isoformat())
    await state.set_state(EditSubStates.promo_after)
    await input_prompt(
        db,
        message,
        state,
        f"<b>Сколько будет стоить после {format_date_ru(promo_dt, full=True)}?</b>\n"
        f"Сумма в {esc(edit_sub.currency)}, или <code>-</code>, если не знаешь.",
        cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
    )


@router.message(EditSubStates.promo_after, F.text, ~F.text.startswith("/"))
async def msg_edit_promo_after(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription
) -> None:
    raw = (message.text or "").strip()
    after_minor = None
    if raw != "-":
        parsed = parse_amount_and_currency(raw)
        if parsed is None or parsed[1] not in {None, edit_sub.currency}:
            await try_delete_user_message(message)
            await input_prompt(
                db,
                message,
                state,
                f"Введи сумму в {esc(edit_sub.currency)} или <code>-</code>.",
                cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
            )
            return
        after_minor = parsed[0]
    data = await state.get_data()
    await _finish_edit(
        message,
        state,
        db,
        edit_sub,
        promo_end_date=data["promo_end_date"],
        promo_after_amount_minor=after_minor,
    )
