from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message

from payping.config import Settings
from payping.db import Database
from payping.formatting import esc, format_help_text
from payping.handlers.add_flow import start_add_card
from payping.handlers.helpers import (
    Words,
    ensure_chat_space,
    get_bot_username,
    render_panel,
    render_screen,
    safe_edit_or_send,
    show_home,
)
from payping.keyboards import help_kb, main_menu_kb, way_out_kb
from payping.permissions import can_edit_space
from payping.rates import FxRatesService

logger = logging.getLogger(__name__)
router = Router(name="common")


async def _refuse_link(db: Database, message: Message, text: str) -> None:
    await render_panel(db, message, None, text, reply_markup=way_out_kb())


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
    fx_service: FxRatesService,
) -> None:
    await state.clear()
    args = (command.args or "").strip()

    # Deep-link from a group chat: /start add_<invite_token>
    if args.startswith("add_") and message.chat.type == "private" and message.from_user:
        token, _, topic = args.removeprefix("add_").partition("_")
        if topic and not (
            topic.isascii() and topic.isdecimal() and len(topic) <= 10 and 0 < int(topic) < 2**31
        ):
            await _refuse_link(db, message, "Ссылка устарела. Нажми «Добавить» в группе ещё раз.")
            return
        target_space = await db.get_space_by_token(token)
        if target_space is None or not target_space.is_group or not target_space.is_active:
            await _refuse_link(
                db, message, "Не нашёл эту группу. Нажми «Добавить» в группе ещё раз."
            )
            return
        if not await can_edit_space(bot, target_space, message.from_user.id):
            await _refuse_link(
                db,
                message,
                "Не могу добавить платёж в эту группу: проверь, что ты в ней состоишь "
                "и что тебе разрешено менять платежи.",
            )
            return
        await start_add_card(
            db, message, state, target_space, source_topic=int(topic) if topic else None
        )
        return

    await show_home(db, message, settings.bot_display_name, fx_service)


@router.message(Command("menu"))
@router.message(
    Words(
        "привет",
        "здравствуй",
        "здравствуйте",
        "добрый день",
        "добрый вечер",
        "доброе утро",
        "спасибо",
        "меню",
        "главная",
        "главное меню",
        "главный экран",
        "старт",
        "начать",
        "start",
        "hello",
        "hi",
    )
)
async def msg_home(
    message: Message, db: Database, settings: Settings, fx_service: FxRatesService
) -> None:
    await show_home(db, message, settings.bot_display_name, fx_service)


@router.message(Command("help"))
@router.message(Words("помощь", "помоги", "справка", "help", "?", "как это работает", "что ты умеешь"))
async def cmd_help(
    message: Message,
    db: Database,
    settings: Settings,
) -> None:
    space = await ensure_chat_space(db, message)
    await render_panel(
        db,
        message,
        None,
        format_help_text(settings.bot_display_name, is_group=space.is_group),
        reply_markup=help_kb(),
    )


@router.message(StateFilter("*"), Command("cancel"))
@router.message(StateFilter("*"), Words("отмена", "отменить", "cancel", any_state=True))
async def cmd_cancel(
    message: Message,
    db: Database,
    settings: Settings,
    fx_service: FxRatesService,
    raw_state: str | None = None,
) -> None:
    notice = "<i>Отменено</i>\n\n" if raw_state else ""
    await show_home(db, message, settings.bot_display_name, fx_service, notice=notice)


@router.callback_query(StateFilter("*"), F.data == "nav:home")
async def cb_home(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    settings: Settings,
    fx_service: FxRatesService,
) -> None:
    await state.clear()
    await call.answer()
    await show_home(db, call, settings.bot_display_name, fx_service)


@router.callback_query(StateFilter("*"), F.data.in_({"nav:help", "nav:help:settings"}))
async def cb_help(
    call: CallbackQuery,
    db: Database,
    settings: Settings,
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    await safe_edit_or_send(
        db,
        call,
        format_help_text(settings.bot_display_name, is_group=space.is_group),
        reply_markup=help_kb(from_settings=call.data == "nav:help:settings"),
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
    logger.info("Group migrated %s -> %s", message.chat.id, message.migrate_to_chat_id)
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

    if (
        chat.type in {"group", "supergroup"}
        and old_status in {"left", "kicked"}
        and new_status
        in {
            "member",
            "administrator",
        }
    ):
        space = await db.ensure_space(
            chat_id=chat.id,
            chat_type=chat.type,
            title=chat.title or "",
        )
        username = await get_bot_username(bot)
        text = (
            f"<b>Привет! Я {esc(settings.bot_display_name)}</b>\n"
            "Помогу следить за общими подписками и счетами этого чата "
            "и напомню о каждом списании заранее.\n\n"
            "<blockquote>· Добавлять удобно в личке — в группу придёт одна карточка\n"
            "· Или одной строкой: <code>/add Spotify 7.49$ 18</code>\n"
            "· Часовой пояс и время напоминаний — в настройках</blockquote>"
        )
        try:
            await render_screen(
                db,
                bot,
                chat.id,
                0,
                text,
                reply_markup=main_menu_kb(space, username),
            )
        except TelegramAPIError as exc:
            logger.warning("Failed to send welcome to group %s: %s", chat.id, exc)
