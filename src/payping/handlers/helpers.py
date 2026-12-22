from __future__ import annotations

from hashlib import blake2s
from time import time

from aiogram.exceptions import TelegramAPIError
from aiogram.filters import BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, User

from payping.db import Database
from payping.keyboards import home_payment_row
from payping.models import Space, Subscription
from payping.parsing import parse_payment_method
from payping.rates import FxRatesService
from payping.screens import (
    get_bot_username,
    home_screen,
    render_screen,
    retire_reminder,
    space_today,
)

__all__ = [
    "ONLY_TEXT",
    "Words",
    "ask_again",
    "display_user_name",
    "ensure_chat_space",
    "get_bot_username",
    "input_prompt",
    "is_digest",
    "on_screen",
    "payment_method_token",
    "render_panel",
    "render_screen",
    "safe_edit_or_send",
    "saved_payment_methods",
    "show_home",
    "space_today",
    "topic_id",
    "try_delete_user_message",
]


ONLY_TEXT = "<b>Понимаю только текст и кнопки.</b>"


class Words(BaseFilter):
    """A button or a command written as plain words in a private chat: «настройки», «отмена».

    While the bot waits for an answer the words are that answer, unless ``any_state`` is set.
    """

    def __init__(self, *words: str, any_state: bool = False) -> None:
        self.words = frozenset(words)
        self.any_state = any_state

    async def __call__(
        self, message: Message, raw_state: str | None = None
    ) -> bool | dict[str, bool]:
        if message.chat.type != "private" or (raw_state and not self.any_state):
            return False
        text = " ".join((message.text or "").lower().replace("ё", "е").split()).strip(" !.,")
        return {"typed_words": True} if text in self.words else False


def payment_method_token(label: str) -> str:
    return blake2s(label.casefold().encode(), digest_size=8).hexdigest()


async def saved_payment_methods(db: Database, chat_id: int) -> dict[str, str]:
    methods = {}
    for sub in await db.list_subscriptions(chat_id):
        label = parse_payment_method(sub.payment_method)
        if label:
            token = payment_method_token(label)
            methods.setdefault(token, label)
            if len(methods) == 5:
                break
    return methods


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
    return await db.ensure_space(chat_id=chat.id, chat_type=chat.type, title=chat.title or "")


async def try_delete_user_message(message: Message) -> None:
    """Keep private chats spotless by deleting intermediate user input once applied to a card."""
    if message.chat.type != "private":
        return
    try:
        await message.delete()
    except TelegramAPIError:
        return


def topic_id(message: Message) -> int:
    return (message.message_thread_id or 0) if message.is_topic_message else 0


async def on_screen(db: Database, message: Message) -> bool:
    """Whether the message is the chat's current screen rather than a separate reminder."""
    screen = await db.get_screen(message.chat.id, topic_id(message))
    return screen is not None and screen.message_id == message.message_id


def is_digest(message: Message) -> bool:
    """A separate reminder about several payments. The main screen has the same button."""
    return bool(message.reply_markup) and any(
        button.callback_data == "nav:list:0"
        for row in message.reply_markup.inline_keyboard
        for button in row
    )


def _from_bot(message: Message) -> bool:
    return bool(message.from_user and message.from_user.is_bot)


def _starts_over(message: Message) -> bool:
    return message.chat.type == "private" and (message.text or "").startswith("/start")


async def _is_out_of_sight(db: Database, message: Message) -> bool:
    """Whether a change to the private screen would go unnoticed where the screen is now."""
    if message.chat.type != "private":
        return False
    if _starts_over(message):
        # The history may have been cleared: the bot still finds its screen, the owner does not.
        return True
    screen = await db.get_screen(message.chat.id, 0)
    if screen is None:
        return False
    if _from_bot(message):
        # Buttons of a long reminder, which stays in the chat under the screen.
        return is_digest(message) and screen.message_id < message.message_id
    reminder = await db.get_reminder_message(message.chat.id)
    return reminder is not None and screen.message_id < reminder.message_id


async def render_panel(
    db: Database,
    message: Message,
    panel_id: int | None,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    owner_id: int | None = None,
    below: bool = False,
) -> int:
    assert message.bot is not None
    private = message.chat.type == "private"
    return await render_screen(
        db,
        message.bot,
        message.chat.id,
        topic_id(message),
        text,
        reply_markup,
        fallback_id=panel_id,
        owner_id=owner_id,
        latest_message_id=(
            None if private or message.reply_to_message is not None else message.message_id
        ),
        below=below or await _is_out_of_sight(db, message),
        keep_place=private and not _starts_over(message),
    )


async def safe_edit_or_send(
    db: Database,
    call: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if isinstance(call.message, Message):
        await render_panel(db, call.message, None, text, reply_markup)


async def show_home(
    db: Database,
    target: Message | CallbackQuery,
    bot_name: str,
    fx_service: FxRatesService,
    *,
    panel_id: int | None = None,
    notice: str = "",
    paid: Subscription | None = None,
) -> None:
    """Open the main screen. ``paid`` is a payment just marked: its row offers to undo that."""
    message = target.message if isinstance(target, CallbackQuery) else target
    if not isinstance(message, Message):
        return
    assert message.bot is not None
    space = await ensure_chat_space(db, message)
    username = await get_bot_username(message.bot) if space.is_group else None
    text, markup = await home_screen(
        db, space, bot_name, fx_service, username, topic_id(message) or None
    )
    if paid is not None:
        markup.inline_keyboard.append(home_payment_row(paid))
    await render_panel(db, message, panel_id, notice + text, markup)
    if space.reminders_on_home:
        reminder = await db.get_reminder_message(space.chat_id)
        # A reminder that came during an unfinished form: the main screen now says the same.
        if reminder is not None and reminder.message_id != message.message_id:
            await retire_reminder(db, message.bot, space, reminder)


async def input_prompt(
    db: Database,
    target: Message | CallbackQuery,
    state: FSMContext,
    text: str,
    *,
    cancel_markup: InlineKeyboardMarkup | None = None,
    optional: bool = False,
) -> None:
    """Ask a question on the screen and remember it for ``ask_again``.

    ``optional``: the buttons are enough, so the screen may be replaced without an answer.
    """
    await state.update_data(
        question=text,
        question_kb=cancel_markup and cancel_markup.model_dump_json(exclude_none=True),
        optional=optional,
    )
    await _show_question(db, target, state, text, cancel_markup)


async def ask_again(
    db: Database, message: Message, state: FSMContext, error: str = "", *, notice: str = ""
) -> None:
    """Repeat the question after an answer that does not fit; ``error`` is shown instead of it."""
    data = await state.get_data()
    keyboard = data.get("question_kb")
    await _show_question(
        db,
        message,
        state,
        error or "\n\n".join(filter(None, (notice, data.get("question")))),
        InlineKeyboardMarkup.model_validate_json(keyboard) if keyboard else None,
    )
    await try_delete_user_message(message)


async def _show_question(
    db: Database,
    target: Message | CallbackQuery,
    state: FSMContext,
    text: str,
    cancel_markup: InlineKeyboardMarkup | None,
) -> None:
    message = target.message if isinstance(target, CallbackQuery) else target
    if not isinstance(message, Message):
        return
    data = await state.get_data()
    owner_id = None
    if message.chat.type != "private" and target.from_user:
        owner_id = target.from_user.id
        text = f"{target.from_user.mention_html()}, ответь на это сообщение.\n\n{text}"
    new_id = await render_panel(
        db, message, data.get("panel_id"), text, cancel_markup, owner_id=owner_id
    )
    await state.update_data(last_input=time(), reply_id=new_id, panel_id=new_id)
