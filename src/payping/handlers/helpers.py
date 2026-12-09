from __future__ import annotations

from datetime import UTC, date, datetime
from hashlib import blake2s
from time import time

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, User

from payping.dates import space_zone
from payping.db import Database
from payping.formatting import format_home_text
from payping.keyboards import main_menu_kb
from payping.models import Space, Subscription
from payping.parsing import parse_payment_method
from payping.rates import FxRatesService, compute_totals, month_end_summary

_BOT_USERNAME_CACHE: dict[int, str] = {}
# A group screen more than this many messages above the user's command is re-sent below.
GROUP_SCREEN_MAX_GAP = 5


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


async def get_bot_username(bot: Bot) -> str:
    if bot.id in _BOT_USERNAME_CACHE:
        return _BOT_USERNAME_CACHE[bot.id]
    me = await bot.get_me()
    username = me.username or ""
    _BOT_USERNAME_CACHE[bot.id] = username
    return username


def space_today(space: Space) -> date:
    return datetime.now(UTC).astimezone(space_zone(space.timezone)).date()


async def home_text(
    space: Space, subs: list[Subscription], bot_name: str, fx_service: FxRatesService
) -> str:
    today = space_today(space)
    needs_rates = any(
        not sub.is_paused and sub.currency != space.base_currency for sub in subs
    )
    rates = await fx_service.get_rates() if needs_rates else None
    report = compute_totals(subs, space.base_currency, today, rates)
    scheduled, month_end_total, month_end_approx = month_end_summary(
        subs, space.base_currency, today, rates
    )
    monthly_approx = any(
        cur != space.base_currency for cur in report.monthly_by_currency
    )
    return format_home_text(
        space,
        subs,
        today,
        bot_name,
        monthly_total=report.total_base_monthly,
        month_end_total=month_end_total,
        base_currency=space.base_currency,
        approximate=monthly_approx,
        month_end_approximate=month_end_approx,
        has_month_end_items=bool(scheduled),
    )


async def home_screen(
    db: Database,
    space: Space,
    bot_name: str,
    fx_service: FxRatesService,
    bot_username: str | None,
    topic: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    subs = await db.list_subscriptions(space.chat_id)
    today = space_today(space)
    text = await home_text(space, subs, bot_name, fx_service)
    overdue = [
        sub
        for sub in subs
        if not sub.is_paused
        and not sub.is_archived
        and sub.requires_confirmation
        and sub.next_billing_date < today
    ]
    has_any = bool(subs) or (await db.count_archived_subscriptions(space.chat_id) > 0)
    kb = main_menu_kb(
        space,
        bot_username,
        topic,
        active_count=sum(1 for s in subs if not s.is_paused),
        has_any=has_any,
        overdue=overdue,
    )
    return text, kb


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


def topic_id(message: Message) -> int:
    return (message.message_thread_id or 0) if message.is_topic_message else 0


async def render_screen(
    db: Database,
    bot: Bot,
    chat_id: int,
    topic: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    fallback_id: int | None = None,
    owner_id: int | None = None,
    latest_message_id: int | None = None,
    force_new: bool = False,
) -> int:
    async with db.screen_lock(chat_id, topic):
        screen = await db.get_screen(chat_id, topic)
        panel_id = screen[0] if screen else fallback_id
        replaced: int | None = None
        if panel_id is not None and (
            force_new
            or (
                latest_message_id is not None
                and latest_message_id - panel_id > GROUP_SCREEN_MAX_GAP
            )
        ):
            # In a busy group an edit far above is invisible: answer with a fresh message.
            screen_owner = screen[1] if screen else None
            if not force_new and (screen_owner is None or screen_owner == owner_id):
                replaced = panel_id
            panel_id = None
        if panel_id is not None:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=panel_id, text=text, reply_markup=reply_markup
                )
            except TelegramBadRequest as exc:
                reason = str(exc).lower()
                if "message is not modified" not in reason:
                    if (
                        "message to edit not found" not in reason
                        and "message can't be edited" not in reason
                    ):
                        raise
                    panel_id = None
        if panel_id is None:
            panel = await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=reply_markup,
                message_thread_id=topic or None,
            )
            panel_id = panel.message_id
            if replaced is not None:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=replaced)
                except TelegramAPIError:
                    pass
        await db.save_screen(chat_id, topic, panel_id, owner_id)
        return panel_id


async def render_panel(
    db: Database,
    message: Message,
    panel_id: int | None,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    owner_id: int | None = None,
) -> int:
    assert message.bot is not None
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
            message.message_id
            if message.chat.type != "private"
            and message.reply_to_message is None
            and not (message.from_user and message.from_user.is_bot)
            else None
        ),
    )


async def safe_edit_or_send(
    db: Database,
    call: CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if isinstance(call.message, Message):
        await render_panel(db, call.message, None, text, reply_markup)


async def input_prompt(
    db: Database,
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
    owner_id = None
    if message.chat.type != "private" and target.from_user:
        owner_id = target.from_user.id
        text = f"{target.from_user.mention_html()}, ответь на это сообщение.\n\n{text}"
    new_id = await render_panel(
        db, message, data.get("panel_id"), text, cancel_markup, owner_id=owner_id
    )
    await state.update_data(last_input=time(), reply_id=new_id, panel_id=new_id)
