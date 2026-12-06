from __future__ import annotations

import json
import re
from datetime import timedelta
from hashlib import blake2s

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from payping.dates import add_months, format_date_ru, parse_timezone_input, timezone_label
from payping.db import Database
from payping.formatting import esc, format_settings_text
from payping.handlers.helpers import (
    ensure_chat_space,
    get_bot_username,
    input_prompt,
    payment_method_token,
    render_panel,
    safe_edit_or_send,
    space_today,
    try_delete_user_message,
)
from payping.handlers.totals import show_totals_page
from payping.keyboards import (
    base_currency_kb,
    edit_cancel_kb,
    reminder_hour_kb,
    settings_kb,
    timezone_kb,
)
from payping.models import format_money
from payping.parsing import parse_payment_method
from payping.permissions import can_manage_settings, is_group_admin
from payping.rates import FxRatesService, convert_minor, scheduled_payments

router = Router(name="settings")
_TIME_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?$")


class SettingsStates(StatesGroup):
    custom_timezone = State()
    custom_time = State()
    method_name = State()


@router.message(Command("settings"))
async def cmd_settings(message: Message, db: Database, bot: Bot) -> None:
    space = await ensure_chat_space(db, message)
    username = await get_bot_username(bot)
    await render_panel(
        db,
        message,
        None,
        format_settings_text(space),
        reply_markup=settings_kb(space, username, is_forum=bool(message.chat.is_forum)),
    )


@router.callback_query(F.data == "nav:settings")
async def cb_settings(call: CallbackQuery, state: FSMContext, db: Database, bot: Bot) -> None:
    await state.clear()
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    username = await get_bot_username(bot)
    await safe_edit_or_send(
        db,
        call,
        format_settings_text(space),
        reply_markup=settings_kb(space, username, is_forum=bool(call.message.chat.is_forum)),
    )
    await call.answer()


def _methods_panel(
    methods: dict[str, tuple[str, list[tuple[int, str]]]], page: int
) -> tuple[str, InlineKeyboardMarkup]:
    ordered = sorted(methods.items(), key=lambda item: item[1][0].casefold())
    page_size = 6
    last_page = max(0, (len(ordered) - 1) // page_size)
    page = min(page, last_page)
    kb = InlineKeyboardBuilder()
    for token, (label, _) in ordered[page * page_size : (page + 1) * page_size]:
        caption = label if len(label) <= 32 else label[:31] + "…"
        kb.row(InlineKeyboardButton(text=caption, callback_data=f"set:method:{token}"))
    nav = []
    if page:
        nav.append(InlineKeyboardButton(text="‹ Назад", callback_data=f"set:methods:{page - 1}"))
    if page < last_page:
        nav.append(InlineKeyboardButton(text="Дальше ›", callback_data=f"set:methods:{page + 1}"))
    if nav:
        kb.row(*nav)
    kb.row(InlineKeyboardButton(text="‹ Настройки", callback_data="nav:settings"))
    hint = "Выбери способ, чтобы посмотреть ближайшие списания." if ordered else "Здесь появятся способы, которые ты укажешь в платежах."
    return f"<b>Способы оплаты</b>\n{hint}", kb.as_markup()


@router.callback_query(F.data.startswith(("set:methods:", "set:method:", "set:method_remove:", "set:method_rename:", "set:method_del:")))
async def cb_payment_methods(
    call: CallbackQuery, db: Database, bot: Bot, state: FSMContext, fx_service: FxRatesService
) -> None:
    assert isinstance(call.message, Message) and call.data
    space = await ensure_chat_space(db, call.message)
    if not space.is_active or not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer("Нет прав менять настройки этого чата.", show_alert=True)
        return
    _, action, token, *args = call.data.split(":")
    methods = {}
    for sub_id, raw in await db.payment_method_rows(space.chat_id):
        label = parse_payment_method(raw)
        if label:
            key = payment_method_token(label)
            _, rows = methods.setdefault(key, (label, []))
            rows.append((sub_id, raw))
    if action == "methods":
        text, markup = _methods_panel(methods, int(token))
        await safe_edit_or_send(db, call, text, reply_markup=markup)
        await call.answer()
        return
    if token not in methods:
        await call.answer("Этот способ уже убран.", show_alert=True)
        return
    label, rows = methods[token]
    snapshot = json.dumps([space.chat_id, rows]).encode()
    stamp = blake2s(snapshot, digest_size=8).hexdigest()
    if action == "method":
        today = space_today(space)
        end = add_months(today.replace(day=1), 1, 1) - timedelta(days=1)
        ids = {sub_id for sub_id, _ in rows}
        subs = [sub for sub in await db.list_subscriptions(space.chat_id) if sub.id in ids]
        scheduled = scheduled_payments(subs, today, end)
        amounts: dict[str, int] = {}
        for due, sub in scheduled:
            amounts[sub.currency] = amounts.get(sub.currency, 0) + sub.amount_on(due)
        needs_conversion = any(currency != space.base_currency for currency in amounts)
        fx = await fx_service.get_rates() if needs_conversion else None
        values = [
            convert_minor(amount, currency, space.base_currency, fx.rates if fx else {})
            for currency, amount in amounts.items()
        ]
        lines = [f"<b>{esc(label)}</b>", ""]
        if not scheduled:
            lines.append("До конца месяца списаний нет.")
        else:
            amount = sum(value for value in values if value is not None)
            marker = "≈ " if needs_conversion else ""
            total = "курс недоступен" if None in values else marker + format_money(amount, space.base_currency)
            lines.extend([f"<b>До конца месяца · {esc(total)}</b>", ""])
            lines.extend(
                f"{format_date_ru(due, today)} · {esc(sub.name)} · "
                f"{esc(format_money(sub.amount_on(due), sub.currency))}"
                for due, sub in scheduled[:5]
            )
            if len(scheduled) > 5:
                lines.append(f"<i>И ещё {len(scheduled) - 5}</i>")
        kb = InlineKeyboardBuilder()
        kb.button(text="Переименовать", callback_data=f"set:method_rename:{token}")
        kb.button(text="Убрать из платежей", callback_data=f"set:method_remove:{token}")
        kb.button(text="‹ Способы оплаты", callback_data="set:methods:0")
        await safe_edit_or_send(db, call, "\n".join(lines), reply_markup=kb.adjust(1).as_markup())
        await call.answer()
        return
    if action == "method_rename":
        await state.set_state(SettingsStates.method_name)
        await state.update_data(method_label=label, method_rows=rows, method_chat_id=space.chat_id)
        await input_prompt(
            db, call, state, f"<b>{esc(label)}</b>\nНапиши новое название способа оплаты.",
            cancel_markup=edit_cancel_kb(f"set:method:{token}"),
        )
        await call.answer()
        return
    if action == "method_remove":
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="Убрать из платежей",
                callback_data=f"set:method_del:{token}:{stamp}",
                style="danger",
            )],
            [InlineKeyboardButton(text="Отмена", callback_data="set:methods:0")],
        ])
        await safe_edit_or_send(
            db, call, f"<b>{esc(label)}</b>\n\n"
            f"Убрать этот способ оплаты? Связанных платежей: {len(rows)}, включая архив. "
            "Сами платежи сохранятся.",
            reply_markup=markup,
        )
        await call.answer()
        return
    if args != [stamp] or not await db.replace_payment_method(space.chat_id, label, rows):
        await call.answer("Список платежей изменился. Открой способ оплаты заново.", show_alert=True)
        text, markup = _methods_panel(methods, 0)
        await safe_edit_or_send(db, call, text, reply_markup=markup)
        return
    del methods[token]
    text, markup = _methods_panel(methods, 0)
    await safe_edit_or_send(db, call, text, reply_markup=markup)
    await call.answer("Способ оплаты убран")


@router.message(SettingsStates.method_name, F.text, ~F.text.startswith("/"))
async def msg_method_name(message: Message, state: FSMContext, db: Database) -> None:
    data = await state.get_data()
    label = parse_payment_method(message.text or "")
    old_label = data["method_label"]
    token = payment_method_token(old_label)
    if not label:
        await try_delete_user_message(message)
        await input_prompt(
            db, message, state, "Напиши название способа оплаты, до 80 символов.",
            cancel_markup=edit_cancel_kb(f"set:method:{token}"),
        )
        return
    rows = [tuple(row) for row in data["method_rows"]]
    updated = await db.replace_payment_method(data["method_chat_id"], old_label, rows, label)
    toast = f"Способ оплаты переименован в «{esc(label)}»." if updated else "Список платежей изменился. Открой способ оплаты заново."
    await state.clear()
    await render_panel(
        db, message, data.get("panel_id"), toast,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="‹ Способы оплаты", callback_data="set:methods:0")
        ]]),
    )
    await try_delete_user_message(message)


@router.callback_query(F.data == "set:tz")
async def cb_tz_menu(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer("Нет прав менять настройки этого чата.", show_alert=True)
        return
    await safe_edit_or_send(
        db,
        call,
        f"<b>Часовой пояс</b>\n<i>По этому времени приходят напоминания</i>\n\n"
        f"<blockquote>Сейчас  ·  <b>{esc(timezone_label(space.timezone))}</b></blockquote>",
        reply_markup=timezone_kb(),
    )
    await call.answer()


@router.callback_query(F.data.startswith("set:tzp:"))
async def cb_tz_pick(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    tz = (call.data or "").removeprefix("set:tzp:")
    space = await ensure_chat_space(db, call.message)
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer("Настройки группы меняют администраторы.", show_alert=True)
        return
    updated = await db.update_space(space.chat_id, timezone=tz)
    username = await get_bot_username(bot)
    if updated:
        await safe_edit_or_send(
            db,
            call,
            format_settings_text(updated),
            reply_markup=settings_kb(updated, username, is_forum=bool(call.message.chat.is_forum)),
        )
    await call.answer("Часовой пояс сохранён")


@router.callback_query(F.data == "set:tz_custom")
async def cb_tz_custom(call: CallbackQuery, state: FSMContext, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer("Нет прав менять настройки чата.", show_alert=True)
        return
    await state.set_state(SettingsStates.custom_timezone)
    await input_prompt(
        db,
        call,
        state,
        "<b>Часовой пояс</b>\n<i>Напиши город или смещение UTC: <code>UTC+3</code>, <code>Алматы</code> или <code>Europe/Berlin</code></i>",
        cancel_markup=edit_cancel_kb("nav:settings"),
    )
    await call.answer()


@router.message(SettingsStates.custom_timezone, F.text, ~F.text.startswith("/"))
async def msg_tz_custom(
    message: Message,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    parsed = parse_timezone_input(message.text or "")
    if parsed is None:
        await try_delete_user_message(message)
        await input_prompt(
            db,
            message,
            state,
            "Не нашёл такой часовой пояс. Попробуй <code>UTC+3</code>, <code>Алматы</code> "
            "или IANA-формат <code>Europe/Belgrade</code>.",
            cancel_markup=edit_cancel_kb("nav:settings"),
        )
        return
    data = await state.get_data()
    panel_id = data.get("panel_id") if message.chat.type == "private" else None
    await state.clear()
    await try_delete_user_message(message)
    space = await ensure_chat_space(db, message)
    updated = await db.update_space(space.chat_id, timezone=parsed)
    username = await get_bot_username(bot)
    if updated:
        await render_panel(
            db,
            message,
            panel_id,
            "<i>✓ Часовой пояс обновлён</i>\n\n" + format_settings_text(updated),
            reply_markup=settings_kb(updated, username, is_forum=bool(message.chat.is_forum)),
        )


@router.callback_query(F.data == "set:time")
async def cb_time_menu(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer("Нет прав менять настройки этого чата.", show_alert=True)
        return
    await safe_edit_or_send(
        db,
        call,
        f"<b>Время напоминаний</b>\n<i>Выбери удобный час или задай точное время</i>\n\n"
        f"<blockquote>Сейчас  ·  <b>{space.reminder_hour:02d}:{space.reminder_minute:02d}</b> "
        f"({esc(timezone_label(space.timezone))})</blockquote>",
        reply_markup=reminder_hour_kb(space.reminder_hour, space.reminder_minute),
    )
    await call.answer()


@router.callback_query(F.data == "set:time_custom")
async def cb_time_custom(call: CallbackQuery, state: FSMContext, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer("Нет прав менять настройки чата.", show_alert=True)
        return
    await state.set_state(SettingsStates.custom_time)
    await input_prompt(
        db,
        call,
        state,
        "<b>Время напоминаний</b>\n<i>Введи время в формате <code>09:30</code> или просто час <code>7</code></i>",
        cancel_markup=edit_cancel_kb("nav:settings"),
    )
    await call.answer()


@router.message(SettingsStates.custom_time, F.text, ~F.text.startswith("/"))
async def msg_time_custom(
    message: Message,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    m = _TIME_RE.match((message.text or "").strip())
    hour = int(m.group(1)) if m else -1
    minute = int(m.group(2)) if (m and m.group(2) is not None) else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        await try_delete_user_message(message)
        await input_prompt(
            db,
            message,
            state,
            "Не получилось прочитать время. Напиши, например, <code>09:30</code> или <code>19</code>.",
            cancel_markup=edit_cancel_kb("nav:settings"),
        )
        return
    data = await state.get_data()
    panel_id = data.get("panel_id") if message.chat.type == "private" else None
    await state.clear()
    await try_delete_user_message(message)
    space = await ensure_chat_space(db, message)
    updated = await db.update_space(space.chat_id, reminder_hour=hour, reminder_minute=minute)
    username = await get_bot_username(bot)
    if updated:
        await render_panel(
            db,
            message,
            panel_id,
            "<i>✓ Время напоминаний обновлено</i>\n\n" + format_settings_text(updated),
            reply_markup=settings_kb(updated, username, is_forum=bool(message.chat.is_forum)),
        )


@router.callback_query(F.data.startswith("set:hour:"))
async def cb_time_pick(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    h_str = (call.data or "").removeprefix("set:hour:")
    if not h_str.isdigit() or not (0 <= int(h_str) <= 23):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer("Настройки группы меняют администраторы.", show_alert=True)
        return
    updated = await db.update_space(space.chat_id, reminder_hour=int(h_str), reminder_minute=0)
    username = await get_bot_username(bot)
    if updated:
        await safe_edit_or_send(
            db,
            call,
            format_settings_text(updated),
            reply_markup=settings_kb(updated, username, is_forum=bool(call.message.chat.is_forum)),
        )
    await call.answer("Время сохранено")


@router.callback_query(F.data.startswith("set:cur:total:"))
@router.callback_query(F.data == "set:cur")
async def cb_currency_menu(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer("Нет прав менять настройки этого чата.", show_alert=True)
        return
    origin = (call.data or "").split(":")[-1]
    expense_page = int(origin) if origin.isdecimal() else None
    await safe_edit_or_send(
        db,
        call,
        f"<b>Основная валюта</b>\n<i>В неё пересчитывается сводка в «Расходах»</i>\n\n"
        f"<blockquote>Сейчас  ·  <b>{esc(space.base_currency)}</b></blockquote>",
        reply_markup=base_currency_kb(space.base_currency, expense_page=expense_page),
    )
    await call.answer()


@router.callback_query(F.data.startswith("set:curp:"))
async def cb_currency_pick(
    call: CallbackQuery, db: Database, bot: Bot, fx_service: FxRatesService
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    _, _, code, *origin = (call.data or "").split(":")
    space = await ensure_chat_space(db, call.message)
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer("Настройки группы меняют администраторы.", show_alert=True)
        return
    updated = await db.update_space(space.chat_id, base_currency=code)
    if updated and origin:
        await call.answer(f"Валюта сводки · {code}")
        await show_totals_page(call, db, fx_service, updated, int(origin[0]))
        return
    if updated:
        username = await get_bot_username(bot)
        await safe_edit_or_send(
            db,
            call,
            format_settings_text(updated),
            reply_markup=settings_kb(updated, username, is_forum=bool(call.message.chat.is_forum)),
        )
    await call.answer(f"Основная валюта: {code}")


@router.callback_query(F.data.in_({"set:policy:all", "set:policy:admins"}))
async def cb_toggle_policy(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not space.is_group:
        await call.answer()
        return
    if not await is_group_admin(bot, space.chat_id, call.from_user.id):
        await call.answer("Менять права доступа могут только администраторы чата", show_alert=True)
        return
    new_policy = (call.data or "").split(":")[-1]
    updated = await db.update_space(space.chat_id, group_edit_policy=new_policy)
    username = await get_bot_username(bot)
    if updated:
        await safe_edit_or_send(
            db,
            call,
            format_settings_text(updated),
            reply_markup=settings_kb(updated, username, is_forum=bool(call.message.chat.is_forum)),
        )
    await call.answer(
        "Теперь править могут только админы"
        if new_policy == "admins"
        else "Теперь править могут все участники"
    )


@router.callback_query(F.data.in_({"set:topic:on", "set:topic:off"}))
async def cb_toggle_topic(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not space.is_group:
        await call.answer()
        return
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer("Настройки группы меняют администраторы.", show_alert=True)
        return
    if not call.message.chat.is_forum:
        await call.answer("Сначала включи темы в группе.", show_alert=True)
        return
    if call.data == "set:topic:off":
        updated = await db.update_space(space.chat_id, thread_id=None)
        toast = "Привязка к теме снята"
    else:
        tid = call.message.message_thread_id
        if tid is None:
            await call.answer("В этом чате нет активной темы (топика)", show_alert=True)
            return
        updated = await db.update_space(space.chat_id, thread_id=tid)
        toast = f"Напоминания привязаны к теме #{tid}"
    username = await get_bot_username(bot)
    if updated:
        await safe_edit_or_send(
            db,
            call,
            format_settings_text(updated),
            reply_markup=settings_kb(updated, username, is_forum=bool(call.message.chat.is_forum)),
        )
    await call.answer(toast)
