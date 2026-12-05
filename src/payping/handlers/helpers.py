from __future__ import annotations

from datetime import UTC, date, datetime
from time import monotonic

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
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
    title = chat.title or (chat.full_name if chat.type == "private" else "")
    return await db.ensure_space(
        chat_id=chat.id,
        chat_type=chat.type,
        title=title or "",
    )


async def try_delete_user_message(message: Message) -> None:
    """Keep private chats spotless by deleting intermediate user input once applied to a card."""
    if message.chat.type != "private":
        return
    try:
        await message.delete()
    except TelegramAPIError:
        return


async def render_panel(
    message: Message,
    panel_id: int | None,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> int:
    if panel_id is not None:
        assert message.bot is not None
        try:
            await message.bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=panel_id,
                text=text,
                reply_markup=reply_markup,
            )
            return panel_id
        except TelegramBadRequest as exc:
            reason = str(exc).lower()
            if "message is not modified" in reason:
                return panel_id
            if (
                "message to edit not found" not in reason
                and "message can't be edited" not in reason
            ):
                raise
    panel = await message.answer(text, reply_markup=reply_markup)
    return panel.message_id


async def safe_edit_or_send(
    call: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if isinstance(call.message, Message):
        await render_panel(call.message, call.message.message_id, text, reply_markup)


async def input_prompt(
    target: Message | CallbackQuery,
    state: FSMContext,
    text: str,
    *,
    cancel_markup: InlineKeyboardMarkup | None = None,
) -> None:
    message = target.message if isinstance(target, CallbackQuery) else target
    if not isinstance(message, Message):
        return
    data = await state.get_data()
    await state.update_data(last_input=monotonic())
    if message.chat.type == "private":
        panel_id = (
            message.message_id
            if isinstance(target, CallbackQuery)
            else data.get("panel_id")
        )
        new_id = await render_panel(message, panel_id, text, cancel_markup)
        await state.update_data(reply_id=new_id, panel_id=new_id)
        return
    user = target.from_user
    if user is None:
        return
    prompt = await message.answer(
        f"{user.mention_html()}, {text}",
        reply_markup=ForceReply(selective=True, input_field_placeholder="Ответь на это сообщение"),
    )
    await state.update_data(reply_id=prompt.message_id)
