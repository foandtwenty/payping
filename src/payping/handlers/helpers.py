from __future__ import annotations

from datetime import UTC, date, datetime
from time import monotonic

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardMarkup, Message, User

from payping.dates import space_zone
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
    return datetime.now(UTC).astimezone(space_zone(space.timezone)).date()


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
        chat.full_name if chat.type == "private" else ""
    )
    return await db.ensure_space(
        chat_id=chat.id,
        chat_type=chat.type,
        title=title or "",
    )


async def safe_edit_or_send(
    call: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    msg = call.message
    if not isinstance(msg, Message):
        return
    try:
        edited = await msg.edit_text(text, reply_markup=reply_markup)
        return edited if isinstance(edited, Message) else msg
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return msg
        return await msg.answer(text, reply_markup=reply_markup)


async def input_prompt(target: Message | CallbackQuery, state: FSMContext, text: str) -> None:
    message = target.message if isinstance(target, CallbackQuery) else target
    if not isinstance(message, Message):
        return
    await state.update_data(last_input=monotonic())
    if message.chat.type == "private":
        prompt = await message.answer(text)
        await state.update_data(reply_id=prompt.message_id, panel_id=None)
        return
    user = target.from_user
    if user is None:
        return
    prompt = await message.answer(
        f"{user.mention_html()}, {text}",
        reply_markup=ForceReply(selective=True, input_field_placeholder="Ответь на это сообщение"),
    )
    await state.update_data(reply_id=prompt.message_id)
