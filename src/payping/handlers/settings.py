from __future__ import annotations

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
    safe_edit_or_send,
)
from payping.keyboards import base_currency_kb, reminder_hour_kb, settings_kb, timezone_kb
from payping.permissions import can_edit_space, is_group_admin

router = Router(name="settings")


class SettingsStates(StatesGroup):
    custom_timezone = State()


@router.message(Command("settings"))
async def cmd_settings(message: Message, db: Database, bot: Bot) -> None:
    space = await ensure_chat_space(db, message)
    username = await get_bot_username(bot)
    await message.answer(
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
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять настройки этого чата.", show_alert=True)
        return
    await safe_edit_or_send(
        call,
        f"🌍 <b>Часовой пояс</b>\nСейчас: <b>{esc(timezone_label(space.timezone))}</b>\n\nВыбери из списка или введи свой:",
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
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав", show_alert=True)
        return
    updated = await db.update_space(space.chat_id, timezone=tz)
    username = await get_bot_username(bot)
    if updated:
        await safe_edit_or_send(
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
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять настройки чата.", show_alert=True)
        return
    await state.set_state(SettingsStates.custom_timezone)
    await input_prompt(call, state,
        "🌍 Напиши город или смещение UTC, например:\n"
        "<code>UTC+3</code>, <code>UTC+5</code>, <code>Белград</code> или <code>Europe/Berlin</code>.\n"
        "Отмена — /cancel.",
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
        await input_prompt(message, state,
            "Не нашёл такой часовой пояс. Попробуй <code>UTC+3</code>, <code>Алматы</code> "
            "или IANA-формат <code>Europe/Belgrade</code>."
        )
        return
    await state.clear()
    space = await ensure_chat_space(db, message)
    updated = await db.update_space(space.chat_id, timezone=parsed)
    username = await get_bot_username(bot)
    if updated:
        await message.answer(
            "✅ Часовой пояс обновлён!\n\n" + format_settings_text(updated),
            reply_markup=settings_kb(updated, username, is_forum=bool(message.chat.is_forum)),
        )


@router.callback_query(F.data == "set:time")
async def cb_time_menu(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять настройки этого чата.", show_alert=True)
        return
    await safe_edit_or_send(
        call,
        f"⏰ <b>Время напоминаний</b>\nСейчас: <b>{space.reminder_hour:02d}:{space.reminder_minute:02d}</b> "
        f"({esc(timezone_label(space.timezone))})\n\nВыбери удобный час:",
        reply_markup=reminder_hour_kb(space.reminder_hour),
    )
    await call.answer()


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
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав", show_alert=True)
        return
    updated = await db.update_space(space.chat_id, reminder_hour=int(h_str), reminder_minute=0)
    username = await get_bot_username(bot)
    if updated:
        await safe_edit_or_send(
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
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав менять настройки этого чата.", show_alert=True)
        return
    await safe_edit_or_send(
        call,
        "💱 <b>Основная валюта</b>\n"
        "В неё будут пересчитываться общие расходы в /total, и она подставляется по умолчанию при быстром вводе:",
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
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав", show_alert=True)
        return
    updated = await db.update_space(space.chat_id, base_currency=code)
    username = await get_bot_username(bot)
    if updated:
        await safe_edit_or_send(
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
            call,
            format_settings_text(updated),
            reply_markup=settings_kb(updated, username, is_forum=bool(call.message.chat.is_forum)),
        )
    await call.answer(
        "Теперь править могут только админы" if new_policy == "admins" else "Теперь править могут все участники"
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
    if not await can_edit_space(bot, space, call.from_user.id):
        await call.answer("Нет прав", show_alert=True)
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
            call,
            format_settings_text(updated),
            reply_markup=settings_kb(updated, username, is_forum=bool(call.message.chat.is_forum)),
        )
    await call.answer(toast)
