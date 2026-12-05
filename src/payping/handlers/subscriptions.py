from __future__ import annotations

from datetime import UTC, datetime, timedelta

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ForceReply, Message

from payping.dates import advance_billing_date, format_date_ru, format_remind_days_ru
from payping.db import Database
from payping.formatting import esc, format_list_text, format_subscription_card
from payping.handlers.helpers import (
    ensure_chat_space,
    get_bot_username,
    safe_edit_or_send,
    space_today,
)
from payping.keyboards import (
    add_period_kb,
    delete_confirm_kb,
    edit_currency_kb,
    remind_days_kb,
    subscription_card_kb,
    subscriptions_list_kb,
)
from payping.models import Space, Subscription
from payping.parsing import parse_amount_and_currency, parse_date_input, parse_remind_days
from payping.permissions import can_edit_space

router = Router(name="subscriptions")
PAGE_SIZE = 6


class EditSubStates(StatesGroup):
    amount = State()
    date = State()
    method = State()
    note = State()
    promo_date = State()
    promo_after = State()
    remind_custom = State()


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
) -> None:
    subs = await db.list_subscriptions(space.chat_id)
    today = space_today(space)
    username = await get_bot_username(bot)
    text = format_list_text(subs, today, space, page, PAGE_SIZE)
    kb = subscriptions_list_kb(subs, space, page, PAGE_SIZE, username)
    if isinstance(target, CallbackQuery):
        await safe_edit_or_send(target, text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


@router.message(Command("list"))
async def cmd_list(message: Message, db: Database, bot: Bot) -> None:
    space = await ensure_chat_space(db, message)
    await _render_list(message, db, bot, space, page=0)


@router.callback_query(F.data.startswith("nav:list:"))
async def cb_list(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    page_s = (call.data or "").removeprefix("nav:list:")
    page = int(page_s) if page_s.isdigit() else 0
    space = await ensure_chat_space(db, call.message)
    await _render_list(call, db, bot, space, page=page)
    await call.answer()


@router.callback_query(F.data.startswith("sub:view:"))
async def cb_view_sub(call: CallbackQuery, state: FSMContext, db: Database) -> None:
    await state.clear()
    if not isinstance(call.message, Message):
        await call.answer()
        return
    sub_id_s = (call.data or "").removeprefix("sub:view:")
    if not sub_id_s.isdigit():
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None:
        await call.answer("Платёж не найден или уже удалён", show_alert=True)
        return
    await safe_edit_or_send(
        call,
        format_subscription_card(sub, space_today(space)),
        reply_markup=subscription_card_kb(sub),
    )
    await call.answer()


# ── Mark Paid / Snooze / Pause / Delete ─────────────────────────────────


async def _mark_sub_paid(
    db: Database,
    sub: Subscription,
    user_id: int,
) -> Subscription:
    paid_for = sub.next_billing_date
    await db.record_payment(sub, user_id, paid_for)
    if sub.is_recurring:
        new_date = advance_billing_date(sub.next_billing_date, sub.billing_period, sub.anchor_day)
        updated = await db.update_subscription(sub.id, next_billing_date=new_date)
    else:
        updated = await db.update_subscription(sub.id, is_paused=True)
    return updated or sub


@router.callback_query(F.data.startswith("sub:paid:"))
async def cb_mark_paid_card(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    sub_id_s = (call.data or "").removeprefix("sub:paid:")
    if not sub_id_s.isdigit():
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if call.from_user and not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Только администраторы могут отмечать оплату в этом чате", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None:
        await call.answer("Платёж не найден", show_alert=True)
        return

    updated = await _mark_sub_paid(db, sub, call.from_user.id if call.from_user else 0)
    today = space_today(space)
    note = (
        f"✅ Оплачено! Следующая дата: {format_date_ru(updated.next_billing_date, today, full=True)}"
        if updated.is_recurring
        else "✅ Разовый платёж отмечен как оплаченный"
    )
    await safe_edit_or_send(
        call,
        f"<i>{note}</i>\n\n" + format_subscription_card(updated, today),
        reply_markup=subscription_card_kb(updated),
    )
    await call.answer("Отмечено как оплачено!")


@router.callback_query(F.data.startswith("sub:paid_rem:"))
async def cb_mark_paid_reminder(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    sub_id_s = (call.data or "").removeprefix("sub:paid_rem:")
    if not sub_id_s.isdigit():
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if call.from_user and not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Только администраторы могут отмечать оплату в этом чате", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None:
        await call.answer("Платёж уже удалён", show_alert=True)
        return

    updated = await _mark_sub_paid(db, sub, call.from_user.id if call.from_user else 0)
    today = space_today(space)
    status_line = (
        f"✅ <b>{esc(updated.name)}</b> отмечено как оплачено · "
        f"следующая оплата: <b>{format_date_ru(updated.next_billing_date, today, full=True)}</b>"
        if updated.is_recurring
        else f"✅ Разовый платёж <b>{esc(updated.name)}</b> оплачен и закрыт."
    )
    existing_html = call.message.html_text or ""
    await safe_edit_or_send(call, f"{existing_html}\n\n{status_line}", reply_markup=None)
    await call.answer("Оплата отмечена!")


@router.callback_query(F.data.startswith("sub:snz:"))
async def cb_snooze(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    parts = (call.data or "").split(":")
    if len(parts) != 4 or not parts[2].isdigit():
        await call.answer()
        return
    sub_id = int(parts[2])
    duration = parts[3]
    space = await ensure_chat_space(db, call.message)
    if call.from_user and not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять напоминания в этом чате", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None:
        await call.answer("Платёж не найден", show_alert=True)
        return

    now_utc = datetime.now(UTC)
    if duration == "3h":
        fire_at = now_utc + timedelta(hours=3)
        label = "через 3 часа"
    else:
        fire_at = now_utc + timedelta(days=1)
        label = "завтра в это же время"

    await db.add_snooze(sub.id, space.chat_id, fire_at)
    await call.answer(f"⏰ Напомню {label}!", show_alert=True)


@router.callback_query(F.data.startswith("sub:pause:"))
async def cb_pause(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    sub_id_s = (call.data or "").removeprefix("sub:pause:")
    if not sub_id_s.isdigit():
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if call.from_user and not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Только администраторы могут менять подписки в этом чате", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None:
        await call.answer("Платёж не найден", show_alert=True)
        return
    updated = await db.update_subscription(sub.id, is_paused=not sub.is_paused)
    if updated:
        await safe_edit_or_send(
            call,
            format_subscription_card(updated, space_today(space)),
            reply_markup=subscription_card_kb(updated),
        )
    await call.answer("На паузе" if (updated and updated.is_paused) else "Возобновлено")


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
    if call.from_user and not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Только администраторы могут удалять подписки в этом чате", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None:
        await call.answer("Платёж уже удалён", show_alert=True)
        return
    await safe_edit_or_send(
        call,
        f"🗑 Удалить платёж <b>{esc(sub.name)}</b>?\nЭто действие нельзя отменить.",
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
    if call.from_user and not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав удалять в этом чате", show_alert=True)
        return
    deleted = await db.delete_subscription(int(sub_id_s), space.chat_id)
    await _render_list(call, db, bot, space, page=0)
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
    if call.from_user and not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Только администраторы могут редактировать в этом чате", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None:
        await call.answer("Платёж не найден", show_alert=True)
        return

    await state.clear()
    await state.update_data(edit_sub_id=sub.id, edit_chat_id=space.chat_id)
    force = ForceReply(selective=True) if space.is_group else None

    if field == "period":
        await safe_edit_or_send(
            call,
            f"🔄 Выбери новый период для <b>{esc(sub.name)}</b>:",
            reply_markup=add_period_kb(prefix=f"sub:eper:{sub.id}", include_back=False),
        )
        await call.answer()
        return

    if field == "remind":
        await safe_edit_or_send(
            call,
            f"🔔 Напоминания для <b>{esc(sub.name)}</b>\n"
            f"Сейчас: <b>{format_remind_days_ru(sub.remind_days)}</b>",
            reply_markup=remind_days_kb(
                sub.remind_days,
                toggle_prefix=f"sub:erem:{sub.id}",
                custom_cb=f"sub:eremc:{sub.id}",
                done_cb=f"sub:view:{sub.id}",
                back_cb=None,
                cancel_cb=None,
            ),
        )
        await call.answer()
        return

    prompts = {
        "amount": (
            EditSubStates.amount,
            (
                f"💰 Напиши новую сумму для <b>{esc(sub.name)}</b> "
                "(например, <code>20 $</code> или <code>990 ₸</code>).\nДля отмены — /cancel."
            ),
        ),
        "date": (
            EditSubStates.date,
            (
                f"📅 Напиши новую дату ближайшей оплаты для <b>{esc(sub.name)}</b> "
                "(например, <code>16</code>, <code>16.12</code>, <code>19.11.2027</code>).\n"
                "Для отмены — /cancel."
            ),
        ),
        "method": (
            EditSubStates.method,
            (
                f"💳 Напиши способ оплаты для <b>{esc(sub.name)}</b> "
                "(или <code>-</code> чтобы очистить).\nДля отмены — /cancel."
            ),
        ),
        "note": (
            EditSubStates.note,
            (
                f"📝 Напиши новую заметку для <b>{esc(sub.name)}</b> "
                "(или <code>-</code> чтобы очистить).\nДля отмены — /cancel."
            ),
        ),
        "promo": (
            EditSubStates.promo_date,
            (
                f"🏷 Напиши дату окончания промо-цены для <b>{esc(sub.name)}</b> "
                "(например, <code>16.02.2027</code>), или <code>-</code> чтобы убрать промо.\n"
                "Для отмены — /cancel."
            ),
        ),
    }
    if field not in prompts:
        await call.answer()
        return
    target_state, prompt_text = prompts[field]
    await state.set_state(target_state)
    await call.message.answer(prompt_text, reply_markup=force)
    await call.answer()


@router.callback_query(F.data.startswith("sub:eper:"))
async def cb_edit_period_apply(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    parts = (call.data or "").split(":")
    if len(parts) != 4 or not parts[2].isdigit():
        await call.answer()
        return
    sub_id, period = int(parts[2]), parts[3]
    space = await ensure_chat_space(db, call.message)
    if call.from_user and not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None:
        await call.answer("Платёж не найден", show_alert=True)
        return
    updated = await db.update_subscription(sub.id, billing_period=period)
    if updated:
        await safe_edit_or_send(
            call,
            format_subscription_card(updated, space_today(space)),
            reply_markup=subscription_card_kb(updated),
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
    if call.from_user and not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None:
        await call.answer("Платёж не найден", show_alert=True)
        return
    current = set(sub.remind_days)
    if day in current:
        current.remove(day)
    else:
        current.add(day)
    updated = await db.update_subscription(sub.id, remind_days=sorted(current, reverse=True))
    if updated:
        await safe_edit_or_send(
            call,
            f"🔔 Напоминания для <b>{esc(updated.name)}</b>\n"
            f"Сейчас: <b>{format_remind_days_ru(updated.remind_days)}</b>",
            reply_markup=remind_days_kb(
                updated.remind_days,
                toggle_prefix=f"sub:erem:{updated.id}",
                custom_cb=f"sub:eremc:{updated.id}",
                done_cb=f"sub:view:{updated.id}",
                back_cb=None,
                cancel_cb=None,
            ),
        )
    await call.answer()


@router.callback_query(F.data.startswith("sub:eremc:"))
async def cb_edit_remind_custom(
    call: CallbackQuery,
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
    await state.set_state(EditSubStates.remind_custom)
    await state.update_data(edit_sub_id=int(sub_id_s), edit_chat_id=space.chat_id)
    force = ForceReply(selective=True) if space.is_group else None
    await call.message.answer(
        "✏️ Напиши дни напоминаний через запятую (например, <code>10, 2, 0</code>). Отмена — /cancel.",
        reply_markup=force,
    )
    await call.answer()


@router.message(EditSubStates.remind_custom, F.text)
async def msg_edit_remind_custom(message: Message, state: FSMContext, db: Database) -> None:
    parsed = parse_remind_days(message.text or "")
    if parsed is None:
        await message.answer("Нужно до 6 целых чисел от 0 до 365, например: <code>7, 2, 0</code>.")
        return
    data = await state.get_data()
    sub = await _load_owned_sub(db, data["edit_chat_id"], data["edit_sub_id"])
    await state.clear()
    if sub is None:
        await message.answer("Платёж не найден.")
        return
    space = await ensure_chat_space(db, message)
    updated = await db.update_subscription(sub.id, remind_days=parsed)
    if updated:
        await message.answer(
            "✅ Напоминания обновлены!\n\n" + format_subscription_card(updated, space_today(space)),
            reply_markup=subscription_card_kb(updated),
        )


@router.message(EditSubStates.amount, F.text)
async def msg_edit_amount(message: Message, state: FSMContext, db: Database) -> None:
    parsed = parse_amount_and_currency(message.text or "")
    if parsed is None:
        await message.answer("Не понял сумму. Пример: <code>20 $</code>, <code>990 ₸</code> или <code>650</code>.")
        return
    minor, currency = parsed
    data = await state.get_data()
    sub = await _load_owned_sub(db, data["edit_chat_id"], data["edit_sub_id"])
    if sub is None:
        await state.clear()
        await message.answer("Платёж не найден.")
        return
    if currency is None:
        await state.update_data(pending_amount_minor=minor)
        await message.answer(
            f"Выбери валюту для новой суммы (сейчас {sub.currency}):",
            reply_markup=edit_currency_kb(sub.id, minor),
        )
        return
    await state.clear()
    space = await ensure_chat_space(db, message)
    updated = await db.update_subscription(sub.id, amount_minor=minor, currency=currency)
    if updated:
        await message.answer(
            "✅ Сумма обновлена!\n\n" + format_subscription_card(updated, space_today(space)),
            reply_markup=subscription_card_kb(updated),
        )


@router.callback_query(F.data.startswith("sub:ecur:"))
async def cb_edit_currency_apply(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    parts = (call.data or "").split(":")
    if len(parts) != 4 or not parts[2].isdigit():
        await call.answer()
        return
    sub_id, currency = int(parts[2]), parts[3]
    data = await state.get_data()
    minor = data.get("pending_amount_minor")
    await state.clear()
    space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None or minor is None:
        await call.answer("Сессия устарела, попробуй ещё раз", show_alert=True)
        return
    updated = await db.update_subscription(sub.id, amount_minor=int(minor), currency=currency)
    if updated:
        await safe_edit_or_send(
            call,
            "✅ Сумма обновлена!\n\n" + format_subscription_card(updated, space_today(space)),
            reply_markup=subscription_card_kb(updated),
        )
    await call.answer("Обновлено")


@router.message(EditSubStates.date, F.text)
async def msg_edit_date(message: Message, state: FSMContext, db: Database) -> None:
    space = await ensure_chat_space(db, message)
    parsed = parse_date_input(message.text or "", space_today(space))
    if parsed is None:
        await message.answer("Не понял дату. Пример: <code>16</code>, <code>16.12</code>, <code>19.11.2027</code>.")
        return
    picked, anchor = parsed
    data = await state.get_data()
    sub = await _load_owned_sub(db, data["edit_chat_id"], data["edit_sub_id"])
    await state.clear()
    if sub is None:
        await message.answer("Платёж не найден.")
        return
    updated = await db.update_subscription(sub.id, next_billing_date=picked, anchor_day=anchor)
    if updated:
        await message.answer(
            "✅ Дата обновлена!\n\n" + format_subscription_card(updated, space_today(space)),
            reply_markup=subscription_card_kb(updated),
        )


@router.message(EditSubStates.method, F.text)
async def msg_edit_method(message: Message, state: FSMContext, db: Database) -> None:
    raw = (message.text or "").strip()
    val = "" if raw == "-" else raw[:80]
    data = await state.get_data()
    sub = await _load_owned_sub(db, data["edit_chat_id"], data["edit_sub_id"])
    await state.clear()
    if sub is None:
        await message.answer("Платёж не найден.")
        return
    space = await ensure_chat_space(db, message)
    updated = await db.update_subscription(sub.id, payment_method=val)
    if updated:
        await message.answer(
            "✅ Способ оплаты обновлён!\n\n" + format_subscription_card(updated, space_today(space)),
            reply_markup=subscription_card_kb(updated),
        )


@router.message(EditSubStates.note, F.text)
async def msg_edit_note(message: Message, state: FSMContext, db: Database) -> None:
    raw = (message.text or "").strip()
    val = "" if raw == "-" else raw[:200]
    data = await state.get_data()
    sub = await _load_owned_sub(db, data["edit_chat_id"], data["edit_sub_id"])
    await state.clear()
    if sub is None:
        await message.answer("Платёж не найден.")
        return
    space = await ensure_chat_space(db, message)
    updated = await db.update_subscription(sub.id, note=val)
    if updated:
        await message.answer(
            "✅ Заметка обновлена!\n\n" + format_subscription_card(updated, space_today(space)),
            reply_markup=subscription_card_kb(updated),
        )


@router.message(EditSubStates.promo_date, F.text)
async def msg_edit_promo_date(message: Message, state: FSMContext, db: Database) -> None:
    raw = (message.text or "").strip()
    data = await state.get_data()
    space = await ensure_chat_space(db, message)
    sub = await _load_owned_sub(db, data["edit_chat_id"], data["edit_sub_id"])
    if sub is None:
        await state.clear()
        await message.answer("Платёж не найден.")
        return
    if raw == "-":
        await state.clear()
        updated = await db.update_subscription(
            sub.id, promo_end_date=None, promo_after_amount_minor=None
        )
        if updated:
            await message.answer(
                "✅ Промо-период убран.\n\n" + format_subscription_card(updated, space_today(space)),
                reply_markup=subscription_card_kb(updated),
            )
        return
    parsed = parse_date_input(raw, space_today(space))
    if parsed is None:
        await message.answer("Не понял дату. Пример: <code>16.02.2027</code> или <code>-</code>.")
        return
    promo_dt, _ = parsed
    await state.update_data(promo_end_date=promo_dt.isoformat())
    await state.set_state(EditSubStates.promo_after)
    force = ForceReply(selective=True) if space.is_group else None
    await message.answer(
        f"Сколько будет стоить после <b>{format_date_ru(promo_dt, space_today(space), full=True)}</b> "
        f"(в {sub.currency})? Напиши число или <code>-</code> чтобы пропустить.",
        reply_markup=force,
    )


@router.message(EditSubStates.promo_after, F.text)
async def msg_edit_promo_after(message: Message, state: FSMContext, db: Database) -> None:
    raw = (message.text or "").strip()
    after_minor: int | None = None
    if raw != "-":
        parsed = parse_amount_and_currency(raw)
        if parsed is None:
            await message.answer("Введи число (например, <code>9990</code>) или <code>-</code>.")
            return
        after_minor = parsed[0]
    data = await state.get_data()
    sub = await _load_owned_sub(db, data["edit_chat_id"], data["edit_sub_id"])
    await state.clear()
    if sub is None:
        await message.answer("Платёж не найден.")
        return
    space = await ensure_chat_space(db, message)
    updated = await db.update_subscription(
        sub.id,
        promo_end_date=data["promo_end_date"],
        promo_after_amount_minor=after_minor,
    )
    if updated:
        await message.answer(
            "✅ Промо-период обновлён!\n\n" + format_subscription_card(updated, space_today(space)),
            reply_markup=subscription_card_kb(updated),
        )
