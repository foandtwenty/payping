from __future__ import annotations

from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from payping.dates import format_date_ru, format_remind_days_ru, roll_forward_to_date, space_zone
from payping.db import Database
from payping.formatting import esc, format_list_text, format_subscription_card
from payping.handlers.helpers import (
    ensure_chat_space,
    get_bot_username,
    input_prompt,
    render_panel,
    safe_edit_or_send,
    space_today,
    try_delete_user_message,
)
from payping.keyboards import (
    delete_confirm_kb,
    edit_cancel_kb,
    edit_currency_kb,
    period_kb,
    remind_days_kb,
    subscription_card_kb,
    subscription_manage_kb,
    subscriptions_list_kb,
)
from payping.models import Space, Subscription
from payping.parsing import parse_amount_and_currency, parse_date_input, parse_remind_days
from payping.permissions import can_edit_space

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
    message = target.message if isinstance(target, CallbackQuery) else target
    topic = (
        message.message_thread_id
        if isinstance(message, Message) and message.is_topic_message
        else None
    )
    kb = subscriptions_list_kb(subs, space, page, PAGE_SIZE, username, topic)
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
@router.callback_query(F.data.startswith("sub:manage:"))
async def cb_view_sub(call: CallbackQuery, state: FSMContext, db: Database) -> None:
    await state.clear()
    if not isinstance(call.message, Message):
        await call.answer()
        return
    _, action, sub_id_s = (call.data or "").split(":")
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
        reply_markup=subscription_manage_kb(sub) if action == "manage" else subscription_card_kb(sub),
    )
    await call.answer()


# ── Mark Paid / Snooze / Pause / Delete ─────────────────────────────────


@router.callback_query(F.data.startswith("sub:paid:"))
@router.callback_query(F.data.startswith("sub:paid_rem:"))
async def cb_mark_paid(call: CallbackQuery, db: Database, bot: Bot) -> None:
    assert isinstance(call.message, Message) and call.data
    _, source, sub_id, due = call.data.split(":")
    space = await ensure_chat_space(db, call.message)
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id))
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав отмечать оплату в этом чате.", show_alert=True)
        return
    if sub is None or sub.is_paused or sub.next_billing_date.isoformat() != due:
        await call.answer("Эта кнопка устарела. Открой платёж через /list.", show_alert=True)
        return
    updated = await db.pay_subscription(sub, call.from_user.id)
    if updated is None:
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return
    text = "<i>✓ Оплата отмечена</i>\n\n" + format_subscription_card(updated, space_today(space))
    if source == "paid_rem":
        # Other payments in a shared digest retain their actions.
        await call.message.answer(text, reply_markup=subscription_card_kb(updated))
    else:
        await safe_edit_or_send(call, text, reply_markup=subscription_card_kb(updated))
    await call.answer("Оплата отмечена")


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
    if sub is None or sub.is_paused or sub.next_billing_date.isoformat() != parts[4]:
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
    await call.answer(f"Напомню {label}", show_alert=True)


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
    if sub is None:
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
            call,
            state,
            "Когда напомнить о разовом платеже? Напиши новую дату.",
            cancel_markup=edit_cancel_kb(f"sub:view:{sub.id}"),
        )
        await call.answer()
        return
    next_date = (
        roll_forward_to_date(
            sub.next_billing_date, sub.billing_period, sub.anchor_day, space_today(space)
        )
        if sub.is_paused
        else sub.next_billing_date
    )
    updated = await db.update_subscription(
        sub.id, expected=sub, is_paused=not sub.is_paused, next_billing_date=next_date
    )
    if updated is None:
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return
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
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав удалять платежи этого чата.", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, int(sub_id_s))
    if sub is None:
        await call.answer("Платёж уже удалён", show_alert=True)
        return
    await safe_edit_or_send(
        call,
        f"<b>Удалить платёж?</b>\n\n<blockquote><b>{esc(sub.name)}</b>\nЭто действие нельзя отменить.</blockquote>",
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
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять платежи этого чата.", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None:
        await call.answer("Платёж не найден", show_alert=True)
        return

    await state.clear()
    await state.update_data(edit_sub_id=sub.id, edit_chat_id=space.chat_id, edit_version=sub.updated_at)

    if field == "period":
        await safe_edit_or_send(
            call,
            f"<b>Период · {esc(sub.name)}</b>\n<i>Выбери, как часто списывается платёж</i>",
            reply_markup=period_kb(f"sub:eper:{sub.id}", f"sub:manage:{sub.id}"),
        )
        await call.answer()
        return

    if field == "remind":
        await safe_edit_or_send(
            call,
            f"<b>Напоминания · {esc(sub.name)}</b>\n"
            f"<i>Сейчас: {format_remind_days_ru(sub.remind_days)}</i>",
            reply_markup=remind_days_kb(
                sub.remind_days,
                toggle_prefix=f"sub:erem:{sub.id}",
                custom_cb=f"sub:eremc:{sub.id}",
                done_cb=f"sub:view:{sub.id}",
            ),
        )
        await call.answer()
        return

    prompts = {
        "name": (EditSubStates.name, f"<b>Название</b>\n<i>Введи новое название для «{esc(sub.name)}» (до 80 символов)</i>"),
        "amount": (
            EditSubStates.amount,
            f"<b>Сумма · {esc(sub.name)}</b>\n<i>Например: <code>20 $</code>, <code>990 ₸</code> или <code>650</code></i>",
        ),
        "date": (
            EditSubStates.date,
            f"<b>Дата оплаты · {esc(sub.name)}</b>\n<i>Например: <code>16</code>, <code>16.12</code> или <code>19.11.2027</code></i>",
        ),
        "method": (
            EditSubStates.method,
            f"<b>Способ оплаты · {esc(sub.name)}</b>\n<i>Напиши карту или отправь <code>-</code>, чтобы очистить</i>",
        ),
        "note": (
            EditSubStates.note,
            f"<b>Заметка · {esc(sub.name)}</b>\n<i>Напиши текст или отправь <code>-</code>, чтобы очистить</i>",
        ),
        "promo": (
            EditSubStates.promo_date,
            f"<b>Промо-цена · {esc(sub.name)}</b>\n<i>Дата окончания, например <code>16.02.2027</code>, или <code>-</code> чтобы убрать</i>",
        ),
    }
    if field not in prompts:
        await call.answer()
        return
    target_state, prompt_text = prompts[field]
    await state.set_state(target_state)
    await input_prompt(
        call,
        state,
        prompt_text,
        cancel_markup=edit_cancel_kb(f"sub:manage:{sub.id}"),
    )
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
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None:
        await call.answer("Платёж не найден", show_alert=True)
        return
    updated = await db.update_subscription(sub.id, expected=sub, billing_period=period)
    if updated is None:
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return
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
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав", show_alert=True)
        return
    sub = await _load_owned_sub(db, space.chat_id, sub_id)
    if sub is None:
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
        call,
        f"<b>Напоминания · {esc(updated.name)}</b>\n"
        f"<i>Сейчас: {format_remind_days_ru(updated.remind_days)}</i>",
        reply_markup=remind_days_kb(
            updated.remind_days,
            toggle_prefix=f"sub:erem:{updated.id}",
            custom_cb=f"sub:eremc:{updated.id}",
            done_cb=f"sub:view:{updated.id}",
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
    if sub is None or not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Платёж недоступен. Открой список через /list.", show_alert=True)
        return
    await state.set_state(EditSubStates.remind_custom)
    await state.update_data(
        edit_sub_id=sub.id, edit_chat_id=space.chat_id, edit_version=sub.updated_at
    )
    await input_prompt(
        call,
        state,
        "<b>Свой интервал</b>\n<i>Введи дни напоминаний через запятую, например <code>10, 2, 0</code></i>",
        cancel_markup=edit_cancel_kb(f"sub:edit:{sub.id}:remind"),
    )
    await call.answer()


async def _finish_edit(
    message: Message, state: FSMContext, db: Database, sub: Subscription, **changes: Any
) -> None:
    data = await state.get_data()
    panel_id = data.get("panel_id") if message.chat.type == "private" else None
    await state.clear()
    await try_delete_user_message(message)
    updated = await db.update_subscription(sub.id, expected=sub, **changes)
    if updated is None:
        await render_panel(message, panel_id, "Платёж уже изменился. Открой его через /list.")
        return
    space = await ensure_chat_space(db, message)
    await render_panel(
        message,
        panel_id,
        "<i>✓ Изменения сохранены</i>\n\n" + format_subscription_card(updated, space_today(space)),
        reply_markup=subscription_card_kb(updated),
    )


@router.message(EditSubStates.remind_custom, F.text, ~F.text.startswith("/"))
async def msg_edit_remind_custom(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription
) -> None:
    parsed = parse_remind_days(message.text or "")
    if parsed is None:
        await try_delete_user_message(message)
        await input_prompt(
            message,
            state,
            "Введи до 6 целых чисел от 0 до 365, например <code>7, 2, 0</code>.",
            cancel_markup=edit_cancel_kb(f"sub:edit:{edit_sub.id}:remind"),
        )
        return
    await _finish_edit(message, state, db, edit_sub, remind_days=parsed)


@router.message(EditSubStates.amount, F.text, ~F.text.startswith("/"))
async def msg_edit_amount(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription
) -> None:
    parsed = parse_amount_and_currency(message.text or "")
    if parsed is None:
        await try_delete_user_message(message)
        await input_prompt(
            message,
            state,
            "Напиши сумму, например <code>20 $</code>, <code>990 ₸</code> или <code>650</code>.",
            cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
        )
        return
    minor, currency = parsed
    if currency is None:
        await try_delete_user_message(message)
        data = await state.get_data()
        panel_id = data.get("panel_id") if message.chat.type == "private" else None
        new_id = await render_panel(
            message,
            panel_id,
            f"Выбери валюту для новой суммы (сейчас {esc(edit_sub.currency)}):",
            reply_markup=edit_currency_kb(edit_sub.id, minor),
        )
        await state.update_data(panel_id=new_id, pending_amount_minor=minor, last_input=monotonic())
        return
    await _finish_edit(message, state, db, edit_sub, amount_minor=minor, currency=currency)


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
        await call.answer("Эта кнопка устарела. Выбери валюту под последней суммой.", show_alert=True)
        return
    if (
        sub is None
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
        sub.id, expected=sub, amount_minor=int(minor), currency=currency
    )
    if updated is None:
        await call.answer("Платёж уже изменился. Открой его через /list.", show_alert=True)
        return
    await safe_edit_or_send(
        call,
        "<i>✓ Сумма обновлена</i>\n\n" + format_subscription_card(updated, space_today(space)),
        reply_markup=subscription_card_kb(updated),
    )
    await call.answer("Обновлено")


@router.message(EditSubStates.date, F.text, ~F.text.startswith("/"))
async def msg_edit_date(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription
) -> None:
    space = await ensure_chat_space(db, message)
    parsed = parse_date_input(message.text or "", space_today(space))
    if parsed is None:
        await try_delete_user_message(message)
        await input_prompt(
            message,
            state,
            "Напиши дату, например <code>16</code>, <code>16.12</code> или <code>19.11.2027</code>.",
            cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
        )
        return
    picked, anchor = parsed
    changes = {"next_billing_date": picked, "anchor_day": anchor}
    if (await state.get_data()).get("resume_once"):
        if picked < space_today(space) or await db.was_paid(edit_sub.id, picked):
            await try_delete_user_message(message)
            await input_prompt(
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
    if field == "name" and not value:
        await try_delete_user_message(message)
        await input_prompt(
            message,
            state,
            "Напиши название платежа.",
            cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
        )
        return
    if len(value) > limit:
        await try_delete_user_message(message)
        await input_prompt(
            message,
            state,
            f"Сократи текст до {limit} символов.",
            cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
        )
        return
    await _finish_edit(message, state, db, edit_sub, **{field: "" if field != "name" and value == "-" else value})


@router.message(EditSubStates.promo_date, F.text, ~F.text.startswith("/"))
async def msg_edit_promo_date(
    message: Message, state: FSMContext, db: Database, edit_sub: Subscription
) -> None:
    raw = (message.text or "").strip()
    if raw == "-":
        await _finish_edit(message, state, db, edit_sub, promo_end_date=None, promo_after_amount_minor=None)
        return
    space = await ensure_chat_space(db, message)
    parsed = parse_date_input(raw, space_today(space))
    if parsed is None:
        await try_delete_user_message(message)
        await input_prompt(
            message,
            state,
            "Напиши дату, например <code>16.02.2027</code>, или <code>-</code>.",
            cancel_markup=edit_cancel_kb(f"sub:manage:{edit_sub.id}"),
        )
        return
    await try_delete_user_message(message)
    promo_dt, _ = parsed
    await state.update_data(promo_end_date=promo_dt.isoformat())
    await state.set_state(EditSubStates.promo_after)
    await input_prompt(
        message,
        state,
        f"Сколько будет стоить после {format_date_ru(promo_dt, full=True)}? "
        f"Напиши сумму в {esc(edit_sub.currency)} или <code>-</code>, чтобы пропустить.",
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
