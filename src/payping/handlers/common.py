from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message

from payping.config import Settings
from payping.db import Database
from payping.formatting import esc, format_help_text, format_home_text
from payping.handlers.add_flow import start_add_card
from payping.handlers.helpers import (
    ensure_chat_space,
    get_bot_username,
    render_panel,
    safe_edit_or_send,
    space_today,
)
from payping.keyboards import main_menu_kb
from payping.permissions import can_edit_space

logger = logging.getLogger(__name__)
router = Router(name="common")


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    await state.clear()
    space = await ensure_chat_space(db, message)
    args = (command.args or "").strip()

    # Deep-link from a group chat: /start add_<invite_token>
    if args.startswith("add_") and message.chat.type == "private" and message.from_user:
        token, _, topic = args.removeprefix("add_").partition("_")
        if topic and not (
            topic.isascii() and topic.isdecimal() and len(topic) <= 10 and 0 < int(topic) < 2**31
        ):
            await message.answer("Ссылка на тему устарела. Нажми «Добавить» в группе ещё раз.")
            return
        target_space = await db.get_space_by_token(token)
        if target_space is None or not target_space.is_group or not target_space.is_active:
            await message.answer(
                "Не удалось найти этот групповой чат. Попробуй открыть кнопку добавления из группы ещё раз."
            )
            return
        if not await can_edit_space(bot, target_space, message.from_user.id):
            await message.answer(
                "Не удалось подтвердить право на добавление. Проверь, что ты в группе "
                "и её настройки разрешают тебе менять платежи."
            )
            return
        await start_add_card(message, state, target_space, source_topic=int(topic) if topic else None)
        return

    subs = await db.list_subscriptions(space.chat_id)
    username = await get_bot_username(bot)
    await message.answer(
        format_home_text(space, subs, space_today(space), settings.bot_display_name),
        reply_markup=main_menu_kb(
            space,
            username,
            message.message_thread_id if message.is_topic_message else None,
            active_count=sum(1 for s in subs if not s.is_paused),
        ),
    )


@router.message(Command("help"))
async def cmd_help(
    message: Message,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    space = await ensure_chat_space(db, message)
    subs = await db.list_subscriptions(space.chat_id)
    username = await get_bot_username(bot)
    await message.answer(
        format_help_text(settings.bot_display_name, is_group=space.is_group),
        reply_markup=main_menu_kb(
            space,
            username,
            message.message_thread_id if message.is_topic_message else None,
            active_count=sum(1 for s in subs if not s.is_paused),
        ),
    )


@router.message(StateFilter("*"), Command("cancel"))
async def cmd_cancel(
    message: Message,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    current = await state.get_state()
    panel_id = (await state.get_data()).get("panel_id") if current else None
    await state.clear()
    space = await ensure_chat_space(db, message)
    subs = await db.list_subscriptions(space.chat_id)
    username = await get_bot_username(bot)
    prefix = "Действие отменено.\n\n" if current else ""
    await render_panel(
        message,
        panel_id,
        prefix + format_home_text(space, subs, space_today(space), settings.bot_display_name),
        reply_markup=main_menu_kb(
            space,
            username,
            message.message_thread_id if message.is_topic_message else None,
            active_count=sum(1 for s in subs if not s.is_paused),
        ),
    )


@router.callback_query(StateFilter("*"), F.data == "nav:home")
async def cb_home(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    await state.clear()
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    subs = await db.list_subscriptions(space.chat_id)
    username = await get_bot_username(bot)
    await safe_edit_or_send(
        call,
        format_home_text(space, subs, space_today(space), settings.bot_display_name),
        reply_markup=main_menu_kb(
            space,
            username,
            call.message.message_thread_id if call.message.is_topic_message else None,
            active_count=sum(1 for s in subs if not s.is_paused),
        ),
    )
    await call.answer()


@router.callback_query(StateFilter("*"), F.data == "nav:help")
async def cb_help(
    call: CallbackQuery,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    subs = await db.list_subscriptions(space.chat_id)
    username = await get_bot_username(bot)
    await safe_edit_or_send(
        call,
        format_help_text(settings.bot_display_name, is_group=space.is_group),
        reply_markup=main_menu_kb(
            space,
            username,
            call.message.message_thread_id if call.message.is_topic_message else None,
            active_count=sum(1 for s in subs if not s.is_paused),
        ),
    )
    await call.answer()


@router.callback_query(F.data == "noop")
async def cb_noop(call: CallbackQuery) -> None:
    await call.answer()


@router.message(F.migrate_from_chat_id)
@router.message(F.migrate_to_chat_id)
async def on_group_migrated(message: Message, db: Database) -> None:
    if message.migrate_from_chat_id:
        await db.migrate_chat(message.migrate_from_chat_id, message.chat.id)
        return
    if message.migrate_to_chat_id is None:
        return
    logger.info(
        "Group migrated %s -> %s", message.chat.id, message.migrate_to_chat_id
    )
    await db.migrate_chat(message.chat.id, message.migrate_to_chat_id)


@router.my_chat_member()
async def on_my_chat_member(
    event: ChatMemberUpdated,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    chat = event.chat
    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status

    if new_status in {"left", "kicked"}:
        logger.info("Bot removed/blocked in chat=%s (%s)", chat.id, chat.type)
        existing = await db.get_space(chat.id)
        if existing is not None:
            await db.update_space(chat.id, is_active=0)
        return

    if chat.type == "private" and new_status == "member":
        await db.update_space(chat.id, is_active=1)
        return

    if chat.type in {"group", "supergroup"} and old_status in {"left", "kicked"} and new_status in {
        "member",
        "administrator",
    }:
        space = await db.ensure_space(
            chat_id=chat.id,
            chat_type=chat.type,
            title=chat.title or "",
        )
        username = await get_bot_username(bot)
        text = (
            f"<b>{esc(settings.bot_display_name)}</b>\n"
            "<i>Общий трекер подписок и регулярных оплат для этого чата</i>\n\n"
            "<blockquote>"
            "• Переписку не читаю — реагирую только на команды и кнопки.\n"
            "• Добавление проходит в личке, а сюда приходит одна карточка платежа.\n"
            "• Можно добавить и строкой: <code>/add Spotify 7.49$ 18</code>."
            "</blockquote>\n\n"
            "<i>Часовой пояс и время напоминаний задаются в Настройках.</i>"
        )
        try:
            await bot.send_message(
                chat_id=chat.id,
                text=text,
                reply_markup=main_menu_kb(space, username),
            )
        except TelegramAPIError as exc:
            logger.warning("Failed to send welcome to group %s: %s", chat.id, exc)
