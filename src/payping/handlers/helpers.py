from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, User

from payping.db import Database
from payping.models import Space

_BOT_USERNAME_CACHE: dict[int, str] = {}


async def get_bot_username(bot: Bot) -> str:
    if bot.id in _BOT_USERNAME_CACHE:
        return _BOT_USERNAME_CACHE[bot.id]
    me = await bot.get_me()
    username = me.username or ""
    _BOT_USERNAME_CACHE[bot.id] = username
    return username


def space_today(space: Space) -> date:
    try:
        tz = ZoneInfo(space.timezone)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("Europe/Moscow")
    return datetime.now(UTC).astimezone(tz).date()


def display_user_name(user: User | None) -> str:
    if user is None:
        return "Пользователь"
    if user.full_name:
        return user.full_name[:60]
    if user.username:
        return f"@{user.username}"
    return str(user.id)


async def ensure_chat_space(db: Database, message: Message) -> Space:
    chat = message.chat
    title = chat.title or (
        message.from_user.full_name if message.from_user and chat.type == "private" else ""
    )
    thread_id = (
        message.message_thread_id
        if (chat.type == "supergroup" and getattr(chat, "is_forum", False))
        else None
    )
    return await db.ensure_space(
        chat_id=chat.id,
        chat_type=chat.type,
        title=title or "",
        thread_id=thread_id,
    )


async def safe_edit_or_send(
    call: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    msg = call.message
    if not isinstance(msg, Message):
        return
    try:
        await msg.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        await msg.answer(text, reply_markup=reply_markup)
