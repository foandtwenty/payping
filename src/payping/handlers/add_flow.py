from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from payping.config import Settings
from payping.dates import format_date_ru, format_remind_days_ru, next_occurrence_for_day_of_month
from payping.db import Database
from payping.formatting import esc, format_draft_card, format_home_text, format_subscription_card
from payping.handlers.helpers import (
    display_user_name,
    ensure_chat_space,
    get_bot_username,
    safe_edit_or_send,
    space_today,
)
from payping.keyboards import (
    add_confirm_kb,
    add_currency_kb,
    add_date_quick_kb,
    add_period_kb,
    add_presets_kb,
    cancel_only_kb,
    group_add_launch_kb,
    main_menu_kb,
    remind_days_kb,
    subscription_card_kb,
)
from payping.models import (
    PERIOD_SHORT_LABELS,
    SERVICE_PRESETS,
    Space,
    currency_symbol,
    default_remind_days,
    format_money,
)
from payping.parsing import (
    parse_amount_and_currency,
    parse_date_input,
    parse_quick_add,
    parse_remind_days,
)
from payping.permissions import can_edit_space

logger = logging.getLogger(__name__)
router = Router(name="add_flow")


class AddSubStates(StatesGroup):
    name = State()
    amount = State()
    currency = State()
    period = State()
    billing_date = State()
    remind_days = State()
    remind_custom = State()
    confirm = State()
    payment_method = State()
    note = State()
    promo_date = State()
    promo_after_amount = State()


def _name_step_text(target_space: Space) -> str:
    prefix = (
        f"👥 <i>Добавление в чат «{esc(target_space.title or 'Группа')}»</i>\n\n"
        if target_space.is_group
        else ""
    )
    return (
        f"{prefix}📝 <b>Шаг 1 из 4 · Что оплачиваем?</b>\n\n"
        "Выбери популярный сервис кнопкой или напиши своё название — "
        "например, <code>Мобильный МТС</code>, <code>Аренда</code> или <code>VPS-сервер</code>."
    )


def _amount_step_text(name: str, base_currency: str) -> str:
    return (
        f"💰 <b>Шаг 2 из 4 · Сколько стоит «{esc(name)}»?</b>\n\n"
        f"Напиши сумму и валюту, например: <code>20 $</code>, <code>7.49 USD</code>, "
        f"<code>990 ₸</code> или просто число <code>650</code> (предложу выбрать валюту; "
        f"по умолчанию {base_currency} {currency_symbol(base_currency)})."
    )


def _period_step_text(name: str, amount_minor: int, currency: str) -> str:
    return (
        f"🔄 <b>Шаг 3 из 4 · Как часто оплачиваешь «{esc(name)}»?</b>\n"
        f"Сумма: <b>{format_money(amount_minor, currency)}</b>\n\n"
        "Выбери периодичность:"
    )


def _date_step_text(name: str) -> str:
    return (
        f"📅 <b>Шаг 3 из 4 · Когда ближайшая оплата «{esc(name)}»?</b>\n\n"
        "Напиши дату в любом виде или нажми кнопку ниже:\n"
        "• просто число месяца: <code>16</code>\n"
        "• день и месяц: <code>16.12</code> или <code>16 декабря</code>\n"
        "• полная дата: <code>19.11.2027</code>"
    )


def _remind_step_text(name: str, remind_days: list[int]) -> str:
    return (
        f"🔔 <b>Шаг 4 из 4 · Когда напоминать про «{esc(name)}»?</b>\n\n"
        f"Сейчас выбрано: <b>{format_remind_days_ru(remind_days)}</b>\n"
        "Нажимай на кнопки, чтобы включить или выключить дни, затем нажми <b>«✅ Готово →»</b>."
    )


async def start_add_wizard(
    target: Message | CallbackQuery,
    state: FSMContext,
    target_space: Space,
) -> None:
    await state.clear()
    await state.set_state(AddSubStates.name)
    await state.update_data(
        target_chat_id=target_space.chat_id,
        target_chat_title=target_space.title if target_space.is_group else "",
        target_is_group=target_space.is_group,
        base_currency=target_space.base_currency,
        timezone=target_space.timezone,
        payment_method="",
        note="",
        promo_end_date=None,
        promo_after_amount_minor=None,
    )
    text = _name_step_text(target_space)
    if isinstance(target, CallbackQuery):
        await safe_edit_or_send(target, text, reply_markup=add_presets_kb())
    else:
        await target.answer(text, reply_markup=add_presets_kb())


async def _show_confirm(
    target: Message | CallbackQuery,
    state: FSMContext,
    db: Database,
) -> None:
    data = await state.get_data()
    target_space = await db.get_space(data["target_chat_id"])
    today = space_today(target_space) if target_space else date.today()
    await state.set_state(AddSubStates.confirm)
    text = format_draft_card(data, today)
    kb = add_confirm_kb(
        has_method=bool(data.get("payment_method")),
        has_promo=bool(data.get("promo_end_date")),
        has_note=bool(data.get("note")),
    )
    if isinstance(target, CallbackQuery):
        await safe_edit_or_send(target, text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


# ── Entry points: /add and button ───────────────────────────────────────


@router.message(Command("add"))
async def cmd_add(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    space = await ensure_chat_space(db, message)
    if message.from_user and not await can_edit_space(bot, space, message.from_user.id):
        await message.answer("В этом чате добавлять платежи могут только администраторы.")
        return

    raw_args = (command.args or "").strip()
    if raw_args:
        today = space_today(space)
        quick = parse_quick_add(raw_args, today, space.base_currency)
        if quick is None:
            await message.answer(
                "Не получилось разобрать строку. Попробуй так:\n"
                "<code>/add ChatGPT 20$ 16</code>\n"
                "<code>/add Spotify Duo 7.49$ 18.12 Основная карта</code>\n"
                "<code>/add Домен 11.84$ 19.11.2027 год</code>\n\n"
                "Или просто напиши /add без аргументов для пошагового ввода."
            )
            return
        await state.clear()
        await state.update_data(
            target_chat_id=space.chat_id,
            target_chat_title=space.title if space.is_group else "",
            target_is_group=space.is_group,
            base_currency=space.base_currency,
            timezone=space.timezone,
            name=quick.name,
            amount_minor=quick.amount_minor,
            currency=quick.currency,
            billing_period=quick.billing_period,
            next_billing_date=quick.next_billing_date.isoformat(),
            anchor_day=quick.anchor_day,
            remind_days=quick.remind_days,
            payment_method=quick.payment_method,
            note="",
            promo_end_date=None,
            promo_after_amount_minor=None,
        )
        await _show_confirm(message, state, db)
        return

    if space.is_group:
        username = await get_bot_username(bot)
        await message.answer(
            "➕ <b>Добавление платежа в этот чат</b>\n\n"
            "Чтобы не засорять переписку шагами, нажми кнопку ниже — мастер откроется в личке, "
            "а после сохранения сюда придёт одна аккуратная карточка.\n\n"
            "<i>Или добавь одной строкой прямо здесь:</i>\n"
            "<code>/add Spotify 7.49$ 18</code>",
            reply_markup=group_add_launch_kb(space, username),
        )
        return

    await start_add_wizard(message, state, space)


@router.callback_query(StateFilter("*"), F.data == "add:start")
async def cb_add_start(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if space.is_group:
        username = await get_bot_username(bot)
        await safe_edit_or_send(
            call,
            "➕ Нажми кнопку ниже, чтобы добавить платёж в этот чат через личку без спама в группе:",
            reply_markup=group_add_launch_kb(space, username),
        )
        await call.answer()
        return
    await start_add_wizard(call, state, space)
    await call.answer()


@router.callback_query(StateFilter("*"), F.data == "add:cancel")
async def cb_add_cancel(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    await state.clear()
    if not isinstance(call.message, Message):
        await call.answer("Отменено")
        return
    space = await ensure_chat_space(db, call.message)
    subs = await db.list_subscriptions(space.chat_id)
    username = await get_bot_username(bot)
    await safe_edit_or_send(
        call,
        format_home_text(space, subs, space_today(space), settings.bot_display_name),
        reply_markup=main_menu_kb(space, username),
    )
    await call.answer("Отменено")


# ── Step 1: Name ────────────────────────────────────────────────────────


@router.callback_query(AddSubStates.name, F.data.startswith("add:preset:"))
async def cb_add_preset(call: CallbackQuery, state: FSMContext) -> None:
    idx_str = (call.data or "").removeprefix("add:preset:")
    if not idx_str.isdigit() or not (0 <= int(idx_str) < len(SERVICE_PRESETS)):
        await call.answer("Неизвестный пресет", show_alert=True)
        return
    name = SERVICE_PRESETS[int(idx_str)][1]
    data = await state.get_data()
    await state.update_data(name=name)
    await state.set_state(AddSubStates.amount)
    await safe_edit_or_send(
        call,
        _amount_step_text(name, data.get("base_currency", "RUB")),
        reply_markup=cancel_only_kb(back_cb="add:back:name"),
    )
    await call.answer()


@router.message(AddSubStates.name, F.text)
async def msg_add_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not name or name.startswith("/"):
        await message.answer("Напиши название текстом (например, <code>ChatGPT</code> или <code>Интернет</code>).")
        return
    if len(name) > 80:
        await message.answer("Слишком длинное название — давай короче 80 символов.")
        return
    data = await state.get_data()
    await state.update_data(name=name)
    await state.set_state(AddSubStates.amount)
    await message.answer(
        _amount_step_text(name, data.get("base_currency", "RUB")),
        reply_markup=cancel_only_kb(back_cb="add:back:name"),
    )


# ── Step 2: Amount & Currency ───────────────────────────────────────────


@router.message(AddSubStates.amount, F.text)
async def msg_add_amount(message: Message, state: FSMContext) -> None:
    parsed = parse_amount_and_currency(message.text or "")
    if parsed is None:
        await message.answer(
            "Не понял сумму. Напиши, например: <code>20 $</code>, <code>990 ₸</code>, "
            "<code>7.49 USD</code> или просто <code>650</code>.",
            reply_markup=cancel_only_kb(back_cb="add:back:name"),
        )
        return
    minor, currency = parsed
    data = await state.get_data()
    name = data["name"]
    await state.update_data(amount_minor=minor)
    if currency is None:
        await state.set_state(AddSubStates.currency)
        await message.answer(
            f"💱 Выбери валюту для «<b>{esc(name)}</b>»:",
            reply_markup=add_currency_kb(minor),
        )
        return
    await state.update_data(currency=currency)
    await state.set_state(AddSubStates.period)
    await message.answer(
        _period_step_text(name, minor, currency),
        reply_markup=add_period_kb(),
    )


@router.callback_query(AddSubStates.currency, F.data.startswith("add:cur:"))
async def cb_add_currency(call: CallbackQuery, state: FSMContext) -> None:
    currency = (call.data or "").removeprefix("add:cur:")
    data = await state.get_data()
    await state.update_data(currency=currency)
    await state.set_state(AddSubStates.period)
    await safe_edit_or_send(
        call,
        _period_step_text(data["name"], data["amount_minor"], currency),
        reply_markup=add_period_kb(),
    )
    await call.answer()


# ── Step 3: Period & Next Billing Date ──────────────────────────────────


@router.callback_query(AddSubStates.period, F.data.startswith("add:per:"))
async def cb_add_period(call: CallbackQuery, state: FSMContext) -> None:
    period = (call.data or "").removeprefix("add:per:")
    data = await state.get_data()
    await state.update_data(
        billing_period=period,
        remind_days=default_remind_days(period),
    )
    await state.set_state(AddSubStates.billing_date)
    await safe_edit_or_send(
        call,
        _date_step_text(data["name"]),
        reply_markup=add_date_quick_kb(),
    )
    await call.answer()


@router.callback_query(AddSubStates.billing_date, F.data.startswith("add:date:"))
async def cb_add_date_quick(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
) -> None:
    choice = (call.data or "").removeprefix("add:date:")
    data = await state.get_data()
    target_space = await db.get_space(data["target_chat_id"])
    today = space_today(target_space) if target_space else date.today()

    if choice == "today":
        picked, anchor = today, today.day
    elif choice == "tomorrow":
        picked = today + timedelta(days=1)
        anchor = picked.day
    elif choice == "d1":
        picked, anchor = next_occurrence_for_day_of_month(1, today), 1
    elif choice == "d15":
        picked, anchor = next_occurrence_for_day_of_month(15, today), 15
    else:
        await call.answer("Неизвестная дата", show_alert=True)
        return

    await state.update_data(next_billing_date=picked.isoformat(), anchor_day=anchor)
    await state.set_state(AddSubStates.remind_days)
    remind_days = data.get("remind_days", [2, 0])
    await safe_edit_or_send(
        call,
        _remind_step_text(data["name"], remind_days),
        reply_markup=remind_days_kb(remind_days),
    )
    await call.answer()


@router.message(AddSubStates.billing_date, F.text)
async def msg_add_date(
    message: Message,
    state: FSMContext,
    db: Database,
) -> None:
    data = await state.get_data()
    target_space = await db.get_space(data["target_chat_id"])
    today = space_today(target_space) if target_space else date.today()

    parsed = parse_date_input(message.text or "", today)
    if parsed is None:
        await message.answer(
            "Не получилось разобрать дату. Попробуй: <code>16</code>, <code>16.12</code>, "
            "<code>16 декабря</code> или <code>19.11.2027</code>.",
            reply_markup=add_date_quick_kb(),
        )
        return

    picked, anchor = parsed
    await state.update_data(next_billing_date=picked.isoformat(), anchor_day=anchor)
    await state.set_state(AddSubStates.remind_days)
    remind_days = data.get("remind_days", [2, 0])
    await message.answer(
        _remind_step_text(data["name"], remind_days),
        reply_markup=remind_days_kb(remind_days),
    )


# ── Step 4: Reminder Days Multi-Select ──────────────────────────────────


@router.callback_query(AddSubStates.remind_days, F.data.startswith("add:rem:t:"))
async def cb_toggle_remind_day(call: CallbackQuery, state: FSMContext) -> None:
    day_str = (call.data or "").removeprefix("add:rem:t:")
    if not day_str.isdigit():
        await call.answer()
        return
    day = int(day_str)
    data = await state.get_data()
    current = set(data.get("remind_days", [2, 0]))
    if day in current:
        current.remove(day)
    else:
        current.add(day)
    updated = sorted(current, reverse=True)
    await state.update_data(remind_days=updated)
    await safe_edit_or_send(
        call,
        _remind_step_text(data["name"], updated),
        reply_markup=remind_days_kb(updated),
    )
    await call.answer()


@router.callback_query(AddSubStates.remind_days, F.data == "add:rem:custom")
async def cb_remind_custom(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddSubStates.remind_custom)
    await safe_edit_or_send(
        call,
        "✏️ Напиши через запятую или пробел, за сколько дней напоминать (от 0 до 365).\n"
        "Например: <code>10, 3, 0</code> (где <code>0</code> — в день оплаты).",
        reply_markup=cancel_only_kb(back_cb="add:back:remind"),
    )
    await call.answer()


@router.message(AddSubStates.remind_custom, F.text)
async def msg_remind_custom(message: Message, state: FSMContext) -> None:
    parsed = parse_remind_days(message.text or "")
    if parsed is None:
        await message.answer(
            "Введи до 6 целых чисел от 0 до 365, например: <code>7, 2, 0</code>.",
            reply_markup=cancel_only_kb(back_cb="add:back:remind"),
        )
        return
    data = await state.get_data()
    await state.update_data(remind_days=parsed)
    await state.set_state(AddSubStates.remind_days)
    await message.answer(
        _remind_step_text(data["name"], parsed),
        reply_markup=remind_days_kb(parsed),
    )


@router.callback_query(AddSubStates.remind_days, F.data == "add:rem:next")
async def cb_remind_next(call: CallbackQuery, state: FSMContext, db: Database) -> None:
    await _show_confirm(call, state, db)
    await call.answer()


# ── Back Navigation ─────────────────────────────────────────────────────


@router.callback_query(StateFilter(AddSubStates), F.data.startswith("add:back:"))
async def cb_add_back(call: CallbackQuery, state: FSMContext, db: Database) -> None:
    dest = (call.data or "").removeprefix("add:back:")
    data = await state.get_data()
    if dest == "name":
        target_space = await db.get_space(data["target_chat_id"])
        if target_space:
            await state.set_state(AddSubStates.name)
            await safe_edit_or_send(call, _name_step_text(target_space), reply_markup=add_presets_kb())
    elif dest == "amount":
        await state.set_state(AddSubStates.amount)
        await safe_edit_or_send(
            call,
            _amount_step_text(data["name"], data.get("base_currency", "RUB")),
            reply_markup=cancel_only_kb(back_cb="add:back:name"),
        )
    elif dest == "period":
        await state.set_state(AddSubStates.period)
        await safe_edit_or_send(
            call,
            _period_step_text(data["name"], data["amount_minor"], data["currency"]),
            reply_markup=add_period_kb(),
        )
    elif dest == "date":
        await state.set_state(AddSubStates.billing_date)
        await safe_edit_or_send(
            call,
            _date_step_text(data["name"]),
            reply_markup=add_date_quick_kb(),
        )
    elif dest == "remind":
        await state.set_state(AddSubStates.remind_days)
        rem = data.get("remind_days", [2, 0])
        await safe_edit_or_send(
            call,
            _remind_step_text(data["name"], rem),
            reply_markup=remind_days_kb(rem),
        )
    elif dest == "confirm":
        await _show_confirm(call, state, db)
    await call.answer()


# ── Optional Fields on Confirm Screen (Payment Method, Note, Promo) ─────


@router.callback_query(AddSubStates.confirm, F.data == "add:opt:method")
async def cb_opt_method(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddSubStates.payment_method)
    await safe_edit_or_send(
        call,
        "💳 <b>Способ оплаты</b>\n\n"
        "Напиши, с какой карты или аккаунта списывается платёж — например:\n"
        "<code>Основная карта</code>, <code>Зарубежная карта</code>, <code>Тинькофф</code>.\n"
        "Отправь <code>-</code> чтобы очистить.",
        reply_markup=cancel_only_kb(back_cb="add:back:confirm"),
    )
    await call.answer()


@router.message(AddSubStates.payment_method, F.text)
async def msg_opt_method(message: Message, state: FSMContext, db: Database) -> None:
    raw = (message.text or "").strip()
    val = "" if raw == "-" else raw[:80]
    await state.update_data(payment_method=val)
    await _show_confirm(message, state, db)


@router.callback_query(AddSubStates.confirm, F.data == "add:opt:note")
async def cb_opt_note(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddSubStates.note)
    await safe_edit_or_send(
        call,
        "📝 <b>Заметка</b>\n\n"
        "Напиши короткий комментарий (например, чей аккаунт или что проверить перед оплатой).\n"
        "Отправь <code>-</code> чтобы очистить.",
        reply_markup=cancel_only_kb(back_cb="add:back:confirm"),
    )
    await call.answer()


@router.message(AddSubStates.note, F.text)
async def msg_opt_note(message: Message, state: FSMContext, db: Database) -> None:
    raw = (message.text or "").strip()
    val = "" if raw == "-" else raw[:200]
    await state.update_data(note=val)
    await _show_confirm(message, state, db)


@router.callback_query(AddSubStates.confirm, F.data == "add:opt:promo")
async def cb_opt_promo(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AddSubStates.promo_date)
    await safe_edit_or_send(
        call,
        "🏷 <b>Промо-период / смена цены</b>\n\n"
        "Напиши дату, когда закончится льготная цена — например: <code>16.02.2027</code>.\n"
        "Бот заранее (за 3 дня и в этот день) предупредит о подорожании.\n"
        "Отправь <code>-</code> чтобы убрать промо.",
        reply_markup=cancel_only_kb(back_cb="add:back:confirm"),
    )
    await call.answer()


@router.message(AddSubStates.promo_date, F.text)
async def msg_opt_promo_date(message: Message, state: FSMContext, db: Database) -> None:
    raw = (message.text or "").strip()
    if raw == "-":
        await state.update_data(promo_end_date=None, promo_after_amount_minor=None)
        await _show_confirm(message, state, db)
        return
    data = await state.get_data()
    target_space = await db.get_space(data["target_chat_id"])
    today = space_today(target_space) if target_space else date.today()
    parsed = parse_date_input(raw, today)
    if parsed is None:
        await message.answer(
            "Не понял дату. Попробуй, например: <code>16.02.2027</code> или <code>16 февраля</code>.",
            reply_markup=cancel_only_kb(back_cb="add:back:confirm"),
        )
        return
    promo_dt, _ = parsed
    await state.update_data(promo_end_date=promo_dt.isoformat())
    await state.set_state(AddSubStates.promo_after_amount)
    await message.answer(
        f"Сколько будет стоить после <b>{format_date_ru(promo_dt, today, full=True)}</b>?\n"
        f"Напиши сумму (в {data['currency']}) или отправь <code>-</code>, чтобы пропустить.",
        reply_markup=cancel_only_kb(back_cb="add:back:confirm"),
    )


@router.message(AddSubStates.promo_after_amount, F.text)
async def msg_opt_promo_after(message: Message, state: FSMContext, db: Database) -> None:
    raw = (message.text or "").strip()
    if raw == "-":
        await state.update_data(promo_after_amount_minor=None)
        await _show_confirm(message, state, db)
        return
    parsed = parse_amount_and_currency(raw)
    if parsed is None:
        await message.answer(
            "Введи число (например, <code>9990</code>) или <code>-</code> чтобы пропустить.",
            reply_markup=cancel_only_kb(back_cb="add:back:confirm"),
        )
        return
    await state.update_data(promo_after_amount_minor=parsed[0])
    await _show_confirm(message, state, db)


# ── Save Subscription ───────────────────────────────────────────────────


@router.callback_query(AddSubStates.confirm, F.data == "add:save")
async def cb_add_save(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    data = await state.get_data()
    if "target_chat_id" not in data or "name" not in data:
        await state.clear()
        await call.answer("Сессия истекла, нажми /add заново", show_alert=True)
        return

    target_space = await db.get_space(data["target_chat_id"])
    if target_space is None:
        await state.clear()
        await call.answer("Чат больше не найден", show_alert=True)
        return

    if call.from_user and not await can_edit_space(bot, target_space, call.from_user.id):
        await state.clear()
        await call.answer("Нет прав добавлять платежи в этот чат", show_alert=True)
        return

    user_name = display_user_name(call.from_user)
    sub = await db.create_subscription(
        chat_id=target_space.chat_id,
        created_by_user_id=call.from_user.id if call.from_user else 0,
        created_by_name=user_name,
        name=data["name"],
        amount_minor=int(data["amount_minor"]),
        currency=str(data["currency"]),
        billing_period=str(data["billing_period"]),
        next_billing_date=date.fromisoformat(data["next_billing_date"]),
        anchor_day=int(data["anchor_day"]),
        remind_days=list(data.get("remind_days", [2, 0])),
        payment_method=str(data.get("payment_method", "")),
        note=str(data.get("note", "")),
        promo_end_date=(
            date.fromisoformat(data["promo_end_date"]) if data.get("promo_end_date") else None
        ),
        promo_after_amount_minor=data.get("promo_after_amount_minor"),
    )
    await state.clear()

    today = space_today(target_space)
    is_cross_chat = (
        isinstance(call.message, Message) and call.message.chat.id != target_space.chat_id
    )

    if is_cross_chat:
        # Saved from DM for a group chat -> confirm in DM and send one tidy announcement to the group.
        dm_space = await db.get_space(call.message.chat.id)  # type: ignore[union-attr]
        username = await get_bot_username(bot)
        await safe_edit_or_send(
            call,
            f"✅ Платёж <b>{esc(sub.name)}</b> добавлен в чат "
            f"«<b>{esc(target_space.title or 'Группа')}</b>»!",
            reply_markup=main_menu_kb(dm_space, username) if dm_space else None,
        )
        period_s = PERIOD_SHORT_LABELS.get(sub.billing_period, sub.billing_period)
        group_msg = (
            f"➕ <b>{esc(user_name)}</b> добавил(а) платёж:\n"
            f"<b>{esc(sub.name)}</b> — <b>{format_money(sub.amount_minor, sub.currency)}</b>/{period_s} "
            f"· ближайшая оплата {format_date_ru(sub.next_billing_date, today, full=True)}"
        )
        if sub.payment_method:
            group_msg += f"\n💳 {esc(sub.payment_method)}"
        send_kwargs: dict[str, Any] = {
            "chat_id": target_space.chat_id,
            "text": group_msg,
            "reply_markup": subscription_card_kb(sub),
        }
        if target_space.thread_id is not None:
            send_kwargs["message_thread_id"] = target_space.thread_id
        try:
            await bot.send_message(**send_kwargs)
        except TelegramAPIError as exc:
            logger.warning("Failed to announce new sub in group %s: %s", target_space.chat_id, exc)
    else:
        await safe_edit_or_send(
            call,
            "✅ <b>Платёж сохранён!</b>\n\n" + format_subscription_card(sub, today),
            reply_markup=subscription_card_kb(sub),
        )
    await call.answer("Сохранено!")
