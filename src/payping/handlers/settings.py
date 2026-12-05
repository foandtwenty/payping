from __future__ import annotations

import re

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from payping.dates import parse_timezone_input, timezone_label
from payping.db import Database
from payping.formatting import esc, format_settings_text
from payping.handlers.helpers import (
    ensure_chat_space,
    get_bot_username,
    input_prompt,
    render_panel,
    safe_edit_or_send,
    try_delete_user_message,
)
from payping.keyboards import (
    base_currency_kb,
    edit_cancel_kb,
    reminder_hour_kb,
    settings_kb,
    timezone_kb,
)
from payping.permissions import can_manage_settings, is_group_admin

router = Router(name="settings")
_TIME_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?$")


class SettingsStates(StatesGroup):
    custom_timezone = State()
    custom_time = State()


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


@router.callback_query(F.data == "set:cur")
async def cb_currency_menu(call: CallbackQuery, db: Database, bot: Bot) -> None:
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
        f"<b>Основная валюта</b>\n<i>В неё пересчитывается сводка в «Расходах»</i>\n\n"
        f"<blockquote>Сейчас  ·  <b>{esc(space.base_currency)}</b></blockquote>",
        reply_markup=base_currency_kb(space.base_currency),
    )
    await call.answer()


@router.callback_query(F.data.startswith("set:curp:"))
async def cb_currency_pick(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    code = (call.data or "").removeprefix("set:curp:")
    space = await ensure_chat_space(db, call.message)
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer("Настройки группы меняют администраторы.", show_alert=True)
        return
    updated = await db.update_space(space.chat_id, base_currency=code)
    username = await get_bot_username(bot)
    if updated:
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
