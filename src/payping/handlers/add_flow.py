from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import date
from io import BytesIO
from time import monotonic, time
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.chat_action import ChatActionSender

from payping.config import Settings
from payping.dates import (
    date_examples_ru,
    format_date_ru,
    roll_forward_to_date,
    timezone_label,
)
from payping.db import Database, SubscriptionLimitReached
from payping.formatting import (
    CHOOSE_FIELD,
    NOTE_QUESTION,
    REMIND_CHOICE,
    esc,
    format_draft_card,
    format_misread,
    promo_question,
)
from payping.handlers.answers import parse_answer, period_changes
from payping.handlers.helpers import (
    METHOD_GONE,
    ONLY_TEXT,
    TOO_MANY_REMINDERS,
    Words,
    display_user_name,
    ensure_chat_space,
    get_bot_username,
    payment_card,
    render_panel,
    render_screen,
    safe_edit_or_send,
    saved_payment_methods,
    show_home,
    space_today,
    try_delete_user_message,
)
from payping.keyboards import (
    add_card_kb,
    group_add_launch_kb,
    payment_methods_kb,
    quick_hint_kb,
    saved_payment_kb,
    subscription_card_kb,
    way_out_kb,
)
from payping.models import (
    BillingPeriod,
    Space,
    Subscription,
    currency_symbol,
    default_remind_days,
    format_money,
    format_period_label,
)
from payping.parsing import (
    PERIOD_INPUT_HINT,
    REMIND_QUESTION,
    QuickAddDraft,
    parse_date_input,
    parse_quick_add,
)
from payping.permissions import can_edit_space, edit_refusal
from payping.rates import FxRatesService
from payping.screenshot import (
    MAX_PHOTO_BYTES,
    MAX_PHOTO_PIXELS,
    RecognitionUnavailable,
    merge_screenshot_fields,
    recognize_photo,
    screenshot_fields,
    supported_document_image,
)

logger = logging.getLogger(__name__)
router = Router(name="add_flow")
_ocr_lock = asyncio.Lock()
_ocr_recent: dict[int, float] = {}
OCR_COOLDOWN = 15
MAX_LINES = 20
MAX_NAME_SUGGESTION = 24
EXAMPLE = "<code>Netflix 799 16</code>"
TOO_LARGE_PHOTO = (
    "<b>Эту картинку не прочитаю.</b> Пришли обычный скриншот: PNG или JPEG до 4 МБ."
)
TOO_MANY_PAYMENTS = "В одном чате помещается 100 платежей. Удали ненужные из архива."


class AddSubStates(StatesGroup):
    card = State()


def _input_field(draft: dict[str, Any]) -> str | None:
    if draft["mode"] != "review":
        return draft["mode"]
    for field, key in (("name", "name"), ("amount", "amount_minor"), ("date", "next_billing_date")):
        if not draft.get(key):
            return field
    return "period" if draft.get("needs_period") else None


def _due_date(draft: dict[str, Any], today: date) -> date:
    """The next charge: an automatic payment entered with a past date is already on its way."""
    return roll_forward_to_date(
        date.fromisoformat(draft["next_billing_date"]),
        draft["billing_period"],
        draft["anchor_day"],
        today,
    )


def _name_key(name: str) -> str:
    return " ".join(name.split()).casefold()


def _matches_draft(sub: Subscription, draft: dict[str, Any], today: date) -> bool:
    return (
        _name_key(sub.name) == _name_key(draft["name"])
        and sub.amount_minor == draft["amount_minor"]
        and sub.currency == draft["currency"]
        and sub.billing_period == draft["billing_period"]
        and sub.next_billing_date == _due_date(draft, today)
    )


async def _similar_payment(
    db: Database, chat_id: int, draft: dict[str, Any], today: date
) -> tuple[Subscription | None, str]:
    """A payment the new one may repeat, and a note about it."""
    name = _name_key(draft["name"])
    subs = [sub for sub in await db.list_subscriptions(chat_id) if _name_key(sub.name) == name]
    for sub in subs:
        if _matches_draft(sub, draft, today):
            return sub, "Похоже, такой платёж уже есть."
    for sub in subs:
        if not sub.is_settled:
            amount = esc(format_money(sub.amount_on(sub.next_billing_date), sub.currency))
            due = format_date_ru(sub.next_billing_date, today, full=True)
            return sub, f"«{esc(sub.name)}» уже есть: {amount}, {due}."
    return None, ""


def _saved_banner(space: Space, *, first: bool) -> str:
    if not first or space.is_group or space.reminders_off:
        return "<i>✓ Сохранено</i>"
    return (
        "<i>✓ Сохранено. Напоминания приходят в "
        f"{space.reminder_hour:02d}:{space.reminder_minute:02d}, часовой пояс — "
        f"{esc(timezone_label(space.timezone))}. Поменять можно в настройках.</i>"
    )


def _payment_lines(raw: str, space: Space) -> tuple[list[str], str]:
    """(payments of a message, notice about the lines that are left out).

    One payment may also take several lines: a name, then an amount, then a date.
    """
    today = space_today(space)
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    payments = [line for line in lines if parse_quick_add(line, today, space.base_currency)]
    whole = " ".join(lines)
    if len(payments) < 2 and parse_quick_add(whole, today, space.base_currency):
        return [whole], ""
    if len(payments) > MAX_LINES:
        return payments[:MAX_LINES], (
            f"<b>Беру первые {MAX_LINES} платежей.</b> Остальные пришли следующим сообщением."
        )
    left_out = " ".join(line for line in lines if line not in payments)
    return payments, format_misread(left_out, "Пропускаю.") if payments and left_out else ""


def _prompt(
    field: str | None, draft: dict[str, Any], has_methods: bool, today: date, *, private: bool
) -> str:
    currency = esc(currency_symbol(draft["currency"]))
    if field == "name" and draft["mode"] == "review":
        text = (
            "<b>Как называется платёж?</b>\nНапример, <code>Netflix</code>. "
            "Можно сразу с суммой и датой: <code>Netflix 799 16</code>."
        )
        if private and not draft.get("from_photo") and not draft.get("target_chat_title"):
            text += "\n\nИли пришли скриншот подписки — карточку заполню сам."
        return text
    if field in {"amount", "date"} and draft.get(f"photo_{field}s"):
        return (
            "<b>На скриншоте несколько сумм.</b>\nВыбери нужную или напиши свою."
            if field == "amount"
            else "<b>На скриншоте несколько дат.</b>\nВыбери дату списания или напиши свою."
        )
    once = draft["billing_period"] == BillingPeriod.ONCE
    prompts = {
        "options": CHOOSE_FIELD,
        "name": "<b>Новое название?</b>",
        "amount": (
            f"<b>Сколько стоит?</b>\nНапример, <code>799</code> или <code>20$</code>. "
            f"Без валюты считаю в {currency}."
        ),
        "date": (
            f"<b>{'Когда оплатить' if once else 'Когда следующее списание'}?</b>\n"
            f"Выбери ниже или напиши: {date_examples_ru(today)}."
        ),
        "period": "<b>Как часто списывается?</b>",
        "period_custom": f"<b>Свой период</b>\n{PERIOD_INPUT_HINT}",
        "reminders": f"<b>Напоминания</b>\n{REMIND_CHOICE}",
        "method": "<b>Чем платишь?</b>\n"
        + (
            "Выбери из сохранённых или напиши новый."
            if has_methods
            else "Например, <code>Visa 4029</code> или <code>Т-Банк</code>."
        ),
        "note": f"<b>Заметка</b>\n{NOTE_QUESTION}",
        "remind_text": f"<b>Свой срок</b>\n{REMIND_QUESTION}",
    }
    if field == "promo":
        question = promo_question(draft["amount_minor"], draft["currency"], today)
        return f"<b>Промо-цена</b>\n{question}"
    if field == "promo_amount":
        end = format_date_ru(date.fromisoformat(draft["pending_promo_date"]), today, full=True)
        return f"<b>Промо-цена</b>\nСколько будет стоить после {end}? Напиши сумму в {currency}."
    return prompts.get(field or "", "")


async def _render_card(
    db: Database,
    message: Message,
    state: FSMContext,
    space: Space,
    *,
    banner: str = "",
    notice: str = "",
    error: str = "",
) -> None:
    """Show the draft with the current question.

    ``banner`` goes above the card, ``notice`` before the question and ``error`` replaces it.
    """
    draft = await state.get_data()
    today = space_today(space)
    field = _input_field(draft)
    private = message.chat.type == "private"
    methods = await saved_payment_methods(db, space.chat_id) if field == "method" else {}
    question = error or _prompt(field, draft, bool(methods), today, private=private)
    if question and not private and field not in {"period", "options", "reminders", None}:
        question += "\n<i>Ответь на это сообщение.</i>"

    shown = draft
    if draft.get("next_billing_date"):
        shown = {**draft, "next_billing_date": _due_date(draft, today).isoformat()}
    card = format_draft_card(shown, today, reminders_off=space.reminders_off)
    text = f"{banner}\n\n{card}" if banner else card
    if draft.get("from_photo"):
        text += "\n\n<i>Заполнено по скриншоту — проверь перед сохранением.</i>"
    if notice:
        text += f"\n\n{notice}"
    if question:
        text += f"\n\n{question}"

    filled = {
        "method": draft.get("payment_method"),
        "note": draft.get("note"),
        "promo": draft.get("promo_end_date"),
    }
    clear = "Не знаю" if field == "promo_amount" else "Убрать" if filled.get(field or "") else ""
    markup = add_card_kb(
        "period" if field == "period" else draft["mode"],
        field,
        draft["billing_period"],
        draft["remind_days"],
        needs_period=bool(draft.get("needs_period")),
        filled=all(draft.get(k) for k in ("name", "amount_minor", "next_billing_date")),
        clear=clear,
        queued=bool(draft.get("queue")),
        has_promo=bool(draft.get("promo_end_date")),
    )
    choices = draft.get(f"photo_{field}s", []) if field in {"amount", "date"} else []
    if choices:
        rows = []
        for index, option in enumerate(choices):
            if field == "amount":
                button_text = format_money(option["amount_minor"], option["currency"])
                if option.get("label"):
                    button_text += f" · {option['label']}"
            else:
                button_text = format_date_ru(date.fromisoformat(option["next_billing_date"]), full=True)
            rows.append([InlineKeyboardButton(
                text=button_text, callback_data=f"add:photo:{field}:{index}",
            )])
        if field == "date":
            # The dates of the screenshot replace the usual ones.
            del markup.inline_keyboard[:2]
        markup.inline_keyboard[:0] = rows
    if draft["mode"] == "review" and field is None:
        similar, note = await _similar_payment(db, space.chat_id, draft, today)
        if similar:
            text += f"\n\n<i>{note}</i>"
            markup.inline_keyboard.insert(1, [
                InlineKeyboardButton(text="Открыть похожий", callback_data=f"add:dupe:{similar.id}")
            ])
    if field == "method":
        markup = payment_methods_kb(
            methods, "add:method", "add:show:options", clear_cb="add:clear" if clear else None
        )
    panel_id = await render_panel(
        db, message, draft.get("panel_id"), text, markup, owner_id=state.key.user_id
    )
    await state.update_data(
        panel_id=panel_id,
        panel_buttons=[button.callback_data for row in markup.inline_keyboard for button in row],
        last_input=time(),
    )


async def repeat_card(db: Database, message: Message, state: FSMContext, notice: str) -> None:
    """Show the card again after a message that cannot be an answer."""
    space = await db.get_space((await state.get_data()).get("target_chat_id", message.chat.id))
    if space is not None:
        await _render_card(db, message, state, space, notice=notice)
    await try_delete_user_message(message)


async def _start_card(
    db: Database,
    message: Message,
    state: FSMContext,
    space: Space,
    *,
    lines: Sequence[str] = (),
    name: str = "",
    prefilled: dict[str, Any] | None = None,
    source_topic: int | None = None,
    banner: str = "",
    notice: str = "",
) -> None:
    """Open a new card. ``lines`` are payments typed at once: they are added one after another."""
    await state.clear()
    await state.update_data(
        target_chat_id=space.chat_id,
        # Named only when the card is filled in a private chat for a group.
        target_chat_title=(space.title or "Группа") if message.chat.id != space.chat_id else "",
        source_topic=source_topic,
        mode="review",
        currency=space.base_currency,
        billing_period=BillingPeriod.MONTHLY,
        remind_days=default_remind_days(BillingPeriod.MONTHLY),
        name=name,
        queue=list(lines[1:]),
    )
    if lines:
        quick = parse_quick_add(lines[0], space_today(space), space.base_currency)
        if quick is not None:
            notice = "\n".join(filter(None, (notice, await _apply_quick(state, quick))))
    await state.update_data(prefilled or {})
    await _render_card(db, message, state, space, banner=banner, notice=notice)
    await state.set_state(AddSubStates.card)


async def start_add_card(
    db: Database,
    target: Message | CallbackQuery,
    state: FSMContext,
    target_space: Space,
    source_topic: int | None = None,
    name: str = "",
) -> None:
    message = target.message if isinstance(target, CallbackQuery) else target
    if isinstance(message, Message):
        await _start_card(
            db, message, state, target_space, source_topic=source_topic, name=name
        )


async def _apply_quick(state: FSMContext, quick: QuickAddDraft) -> str:
    """Fill the card from one line. Returns a notice about words that could not be used."""
    data = await state.get_data()
    changes: dict[str, Any] = {
        "name": quick.name,
        "amount_minor": quick.amount_minor,
        "currency": quick.currency,
        "billing_period": quick.billing_period,
        "remind_days": quick.remind_days,
    }
    if quick.next_billing_date is not None:
        changes["next_billing_date"] = quick.next_billing_date.isoformat()
        changes["anchor_day"] = quick.anchor_day
    if quick.payment_method:
        changes["payment_method"] = quick.payment_method
    if quick.currency != data.get("currency"):
        changes["promo_after_amount_minor"] = None
    await state.update_data(changes)
    if not quick.unclear:
        return ""
    return format_misread(
        quick.unclear, "Проверь карточку перед сохранением." if quick.next_billing_date else ""
    )


async def _show_group_launcher(db: Database, message: Message, space: Space, username: str) -> None:
    await render_panel(
        db,
        message,
        None,
        "<b>Новый платёж</b>\n"
        "Заполни карточку в личке или напиши прямо здесь: <code>/add Netflix 799 16</code>",
        reply_markup=group_add_launch_kb(
            space, username, message.message_thread_id if message.is_topic_message else None
        ),
    )


@router.message(Command("add"))
@router.message(
    Words("добавить", "добавить платеж", "добавить подписку", "новый платеж", "новая подписка")
)
async def cmd_add(
    message: Message,
    state: FSMContext,
    db: Database,
    bot: Bot,
    command: CommandObject | None = None,
) -> None:
    space = await ensure_chat_space(db, message)
    refusal = ""
    if not message.from_user or message.sender_chat:
        refusal = "Не вижу, кто пишет. Отправь команду от своего имени, а не от имени группы."
    elif not await can_edit_space(bot, space, message.from_user.id):
        refusal = edit_refusal(space)
    if refusal:
        await render_panel(db, message, None, refusal, reply_markup=way_out_kb())
        return

    raw = (command.args or "").strip() if command else ""
    if raw:
        lines, notice = _payment_lines(raw, space)
        name = "" if lines else _name_only(raw)
        if not lines and not name:
            notice = format_misread(raw, "")
        await _start_card(db, message, state, space, lines=lines, name=name, notice=notice)
    elif space.is_group:
        await _show_group_launcher(db, message, space, await get_bot_username(bot))
    else:
        await start_add_card(db, message, state, space)


@router.callback_query(StateFilter("*"), F.data == "add:start")
async def cb_add_start(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
    suggested_name: str = "",
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if space.is_group:
        await _show_group_launcher(db, call.message, space, await get_bot_username(bot))
    else:
        await start_add_card(db, call, state, space, name=suggested_name)
    await call.answer()


@router.callback_query(AddSubStates.card, F.data == "add:cancel")
async def cb_add_cancel(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    settings: Settings,
    fx_service: FxRatesService,
) -> None:
    await state.clear()
    await call.answer("Отменено")
    await show_home(db, call, settings.bot_display_name, fx_service)


async def _next_card(
    db: Database,
    call: CallbackQuery,
    state: FSMContext,
    space: Space,
    data: dict[str, Any],
    banner: str = "",
) -> None:
    """Go on with the next of the payments that were typed at once."""
    assert isinstance(call.message, Message)
    await _start_card(
        db,
        call.message,
        state,
        space,
        lines=data["queue"],
        source_topic=data.get("source_topic"),
        banner=banner,
    )


@router.callback_query(AddSubStates.card, F.data == "add:skip")
async def cb_add_skip(
    call: CallbackQuery, state: FSMContext, db: Database, add_space: Space
) -> None:
    await call.answer("Пропущено")
    await _next_card(db, call, state, add_space, await state.get_data())


@router.callback_query(
    AddSubStates.card, F.data.startswith("add:"), ~F.data.startswith("add:save:")
)
async def cb_card_action(
    call: CallbackQuery, state: FSMContext, add_space: Space, db: Database
) -> None:
    assert isinstance(call.message, Message) and call.data
    _, action, *args = call.data.split(":")
    data = await state.get_data()
    if action == "dupe":
        sub = await db.get_subscription(int(args[0]))
        today = space_today(add_space)
        if (
            sub is None
            or sub.chat_id != add_space.chat_id
            or sub.is_archived
            or _name_key(sub.name) != _name_key(data["name"])
        ):
            await call.answer("Похожий платёж уже изменился.", show_alert=True)
            await _render_card(db, call.message, state, add_space)
            return
        rows = [[InlineKeyboardButton(text="‹ К новому платежу", callback_data="add:show:review")]]
        if call.message.chat.id == add_space.chat_id:
            # The draft is not needed when the payment it repeats is changed instead.
            rows.insert(0, [
                InlineKeyboardButton(text="Изменить этот", callback_data=f"sub:manage:{sub.id}")
            ])
        panel = await render_panel(
            db,
            call.message,
            data["panel_id"],
            payment_card(add_space, sub, today),
            InlineKeyboardMarkup(inline_keyboard=rows),
            owner_id=state.key.user_id,
        )
        await state.update_data(panel_id=panel, panel_buttons=["add:show:review"], last_input=time())
        await call.answer()
        return
    if action == "show":
        await state.update_data(mode=args[0])
    elif action == "clear":
        cleared = {
            "method": {"payment_method": ""},
            "note": {"note": ""},
            "promo": {"promo_end_date": None, "promo_after_amount_minor": None},
            "promo_amount": {
                "promo_end_date": data.get("pending_promo_date"),
                "promo_after_amount_minor": None,
            },
        }
        await state.update_data(cleared[data["mode"]], mode="review")
    elif action == "photo":
        field, index = args
        choices = data.get(f"photo_{field}s", [])
        if _input_field(data) != field or int(index) >= len(choices):
            await call.answer("Этого варианта уже нет. Напиши ответ сам.", show_alert=True)
            return
        selected = {key: value for key, value in choices[int(index)].items() if key != "label"}
        if selected.get("currency", data["currency"]) != data["currency"]:
            selected["promo_after_amount_minor"] = None
        await state.update_data(selected, mode="review")
    elif action == "method":
        methods = await saved_payment_methods(db, add_space.chat_id)
        if args[0] not in methods:
            await call.answer(METHOD_GONE, show_alert=True)
            await _render_card(db, call.message, state, add_space)
            return
        await state.update_data(payment_method=methods[args[0]], mode="review")
    elif action == "per":
        await state.update_data(period_changes(":".join(args), data), mode="review")
    elif action == "date":
        date_token = {"today": "сегодня", "tomorrow": "завтра", "d1": "1", "d15": "15"}[args[0]]
        picked = parse_date_input(date_token, space_today(add_space))
        assert picked is not None
        await state.update_data(
            next_billing_date=picked[0].isoformat(), anchor_day=picked[1], mode="review"
        )
    elif action == "rem":
        day = int(args[1])
        days = set(data["remind_days"]) ^ {day}
        if len(days) > 6:
            await call.answer(TOO_MANY_REMINDERS, show_alert=True)
            return
        await state.update_data(remind_days=sorted(days, reverse=True), custom_reminders=True)
    await call.answer()
    await _render_card(db, call.message, state, add_space)


async def _screenshot_problem(
    db: Database, message: Message, state: FSMContext, space: Space, text: str
) -> None:
    if await state.get_state() == AddSubStates.card.state:
        await _render_card(db, message, state, space, notice=text)
    else:
        await render_panel(db, message, None, text, reply_markup=quick_hint_kb())
    await try_delete_user_message(message)


@router.message(
    StateFilter(None, AddSubStates.card), F.chat.type == "private",
    F.photo | F.document.mime_type.in_({"image/png", "image/jpeg"}),
)
async def msg_screenshot(
    message: Message,
    state: FSMContext,
    db: Database,
    bot: Bot,
    add_space: Space | None = None,
) -> None:
    space = add_space or await ensure_chat_space(db, message)
    draft = await state.get_data() if await state.get_state() else {}
    if space.is_group:
        await _screenshot_problem(
            db,
            message,
            state,
            space,
            "<b>Для группы скриншот не подойдёт.</b> Заполни карточку текстом.",
        )
        return
    if draft and (draft["mode"] != "review" or _input_field(draft) in {None, "period"}):
        await _screenshot_problem(
            db,
            message,
            state,
            space,
            "<b>Сначала закончи с этим платежом,</b> потом пришли следующий скриншот.",
        )
        return
    photo = message.photo[-1] if message.photo else None
    document = message.document if not photo else None
    file = photo or document
    assert file
    if (
        (file.file_size or 0) > MAX_PHOTO_BYTES
        or (document and document.file_size is None)
        or (photo and photo.height * photo.width > MAX_PHOTO_PIXELS)
    ):
        await _screenshot_problem(db, message, state, space, TOO_LARGE_PHOTO)
        return
    if _ocr_lock.locked():
        await _screenshot_problem(
            db,
            message,
            state,
            space,
            "<b>Сейчас читаю другой скриншот.</b> Пришли этот ещё раз через несколько секунд.",
        )
        return
    now = monotonic()
    for chat_id, deadline in list(_ocr_recent.items()):
        if deadline <= now:
            del _ocr_recent[chat_id]
    if message.chat.id in _ocr_recent:
        await _screenshot_problem(
            db,
            message,
            state,
            space,
            "<b>Слишком быстро.</b> Пришли скриншот ещё раз через несколько секунд.",
        )
        return
    _ocr_recent[message.chat.id] = now + OCR_COOLDOWN
    if not draft:
        await render_panel(db, message, None, "<i>Читаю скриншот…</i>")
    fields: dict[str, Any] = {}
    problem = (
        "<b>Не получилось прочитать скриншот.</b> Пришли его файлом, без сжатия, "
        f"или напиши платёж текстом: {EXAMPLE}."
    )
    async with _ocr_lock, ChatActionSender.typing(chat_id=message.chat.id, bot=bot):
        try:
            image = BytesIO()
            await bot.download(file.file_id, destination=image, timeout=10)
            payload = image.getvalue()
            if len(payload) > MAX_PHOTO_BYTES or (
                document and not await asyncio.to_thread(supported_document_image, payload)
            ):
                await _screenshot_problem(db, message, state, space, TOO_LARGE_PHOTO)
                return
            today = space_today(space)
            caption = message.caption or ""
            try:
                fields = screenshot_fields(await recognize_photo(payload), today, caption)
            except TimeoutError:
                pass
            if "amount_minor" not in fields or "next_billing_date" not in fields:
                try:
                    retry = await recognize_photo(payload, sparse=True)
                    fields = merge_screenshot_fields(fields, screenshot_fields(retry, today, caption))
                except TimeoutError:
                    pass
        except RecognitionUnavailable:
            problem = (
                "<b>Сейчас не могу читать скриншоты.</b> "
                f"Напиши платёж текстом, например {EXAMPLE}."
            )
        except (OSError, TimeoutError, TelegramAPIError) as exc:
            logger.warning("Could not read screenshot (%s)", type(exc).__name__)
    if not fields:
        await _screenshot_problem(db, message, state, space, problem)
        return
    await _start_card(db, message, state, space, prefilled=_with_typed(fields, draft))
    await try_delete_user_message(message)


def _with_typed(fields: dict[str, Any], draft: dict[str, Any]) -> dict[str, Any]:
    """The card for a screenshot. What was typed before it stays."""
    fields = {**fields, "from_photo": True, "needs_period": "billing_period" not in fields}
    if "billing_period" in fields:
        fields["remind_days"] = default_remind_days(fields["billing_period"])
    if draft.get("name"):
        fields["name"] = draft["name"]
    if draft.get("amount_minor"):
        fields |= {"amount_minor": draft["amount_minor"], "currency": draft["currency"]}
    return {**fields, "queue": draft.get("queue", [])}


@router.message(AddSubStates.card, ~F.text | ~F.text.startswith("/"))
async def msg_card_input(
    message: Message, state: FSMContext, add_space: Space, db: Database
) -> None:
    data = await state.get_data()
    field = _input_field(data)
    raw = (message.text or "").strip()
    if not raw:
        await _render_card(db, message, state, add_space, notice=ONLY_TEXT)
        await try_delete_user_message(message)
        return
    notice = error = ""
    today = space_today(add_space)
    lines: list[str] = []
    if data["mode"] == "review" and field in {"name", None}:
        lines, notice = _payment_lines(raw, add_space)
    if lines and field == "name":
        first, *others = lines
        quick = parse_quick_add(first, today, add_space.base_currency)
        assert quick is not None
        notice = "\n".join(filter(None, (await _apply_quick(state, quick), notice)))
        await state.update_data(queue=[*others, *data.get("queue", [])])
    elif lines:
        await state.update_data(queue=[*data.get("queue", []), *lines][:MAX_LINES])
        notice = "<b>Записал.</b> Сохрани этот платёж, и перейдём к следующему."
    elif field is None:
        error = "<b>Карточка готова.</b> Нажми «Сохранить» или «Изменить»."
    elif field == "options":
        error = "<b>Выбери кнопкой, что изменить.</b>"
    else:
        # The same questions, only without buttons.
        field = {"period_custom": "period", "remind_text": "reminders"}.get(field, field)
        changes, error = parse_answer(field, raw, data, today)
        if changes:
            mode = "reminders" if field == "reminders" else "review"
            if "pending_promo_date" in changes:
                mode = "promo_amount"
            await state.update_data(changes, mode=mode)
    await _render_card(db, message, state, add_space, notice=notice, error=error)
    await try_delete_user_message(message)


def _name_only(raw: str) -> str:
    """A short message without numbers can be the name of a payment."""
    name = " ".join(raw.split())
    has_digits = any(char.isdigit() for char in name)
    return "" if has_digits or "?" in name or len(name) > MAX_NAME_SUGGESTION else name


def _find_payment(subs: list[Subscription], text: str) -> Subscription | None:
    """The payment somebody means by typing its name, whole or in part."""
    text = _name_key(text)
    names = [(_name_key(sub.name), sub) for sub in subs]
    found = [sub for name, sub in names if name == text]
    if not found and len(text) >= 3:
        found = [sub for name, sub in names if text in name]
    return found[0] if len(found) == 1 else None


@router.message(StateFilter(None), F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def msg_private_quick_or_hint(message: Message, state: FSMContext, db: Database) -> None:
    space = await ensure_chat_space(db, message)
    raw = (message.text or "").strip()
    lines, notice = _payment_lines(raw, space)
    sub = _find_payment(await db.list_subscriptions(space.chat_id), raw)
    if sub is not None:
        today = space_today(space)
        await render_panel(
            db,
            message,
            None,
            payment_card(space, sub, today),
            reply_markup=subscription_card_kb(sub, today=today),
        )
        await try_delete_user_message(message)
        return
    if lines:
        await _start_card(db, message, state, space, lines=lines, notice=notice)
        await try_delete_user_message(message)
        return
    name = _name_only(raw)
    await state.update_data(suggested_name=name)
    if name:
        text = (
            f"<b>Добавить платёж «{esc(name)}»?</b>\n"
            "Нажми кнопку — спрошу сумму и дату. Или напиши всё сразу: "
            f"<code>{esc(name)} 799 16</code>"
        )
    else:
        shown = raw if len(raw) <= 200 else raw[:199] + "…"
        text = (
            f"<b>Не понял, что добавить</b>\n<blockquote><code>{esc(shown)}</code></blockquote>\n"
            "Напиши название, сумму и дату одной строкой:\n"
            f"{EXAMPLE} или <code>ChatGPT 20$ 16</code>"
        )
    await render_panel(db, message, None, text, reply_markup=quick_hint_kb(name))
    await try_delete_user_message(message)


@router.callback_query(AddSubStates.card, F.data.startswith("add:save:"))
async def cb_add_save(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
    add_space: Space,
    settings: Settings,
    fx_service: FxRatesService,
) -> None:
    data = await state.get_data()
    if _input_field(data) is not None or data["mode"] != "review":
        await call.answer("Сначала заполни карточку.", show_alert=True)
        return

    user_name = display_user_name(call.from_user)
    try:
        sub = await db.create_subscription(
            chat_id=add_space.chat_id,
            created_by_user_id=call.from_user.id,
            created_by_name=user_name,
            name=data["name"],
            amount_minor=int(data["amount_minor"]),
            currency=str(data["currency"]),
            billing_period=str(data["billing_period"]),
            next_billing_date=_due_date(data, space_today(add_space)),
            anchor_day=int(data["anchor_day"]),
            remind_days=list(data.get("remind_days", [2, 0])),
            payment_method=str(data.get("payment_method", "")),
            max_subscriptions=100,
            note=str(data.get("note", "")),
            promo_end_date=(
                date.fromisoformat(data["promo_end_date"]) if data.get("promo_end_date") else None
            ),
            promo_after_amount_minor=data.get("promo_after_amount_minor"),
        )
    except SubscriptionLimitReached:
        await call.answer(TOO_MANY_PAYMENTS, show_alert=True)
        return
    first = len(await db.list_subscriptions(add_space.chat_id)) == 1
    await state.clear()
    await call.answer()
    if not isinstance(call.message, Message):
        return

    today = space_today(add_space)
    banner = f"✓ {esc(sub.name)} — сохранено"
    in_other_chat = call.message.chat.id != add_space.chat_id
    if in_other_chat:
        # Saved from DM for a group chat: confirm in DM and send one announcement to the group.
        banner += f" в чат «{esc(add_space.title or 'Группа')}»"
        if not await _announce(db, bot, add_space, sub, user_name, data.get("source_topic")):
            banner += ". Написать туда не получилось, но в общем списке платёж есть."
    banner = f"<i>{banner}</i>"
    if data.get("queue"):
        await _next_card(db, call, state, add_space, data, banner)
    elif in_other_chat:
        await show_home(db, call, settings.bot_display_name, fx_service, notice=banner + "\n\n")
    else:
        await safe_edit_or_send(
            db,
            call,
            f"{_saved_banner(add_space, first=first)}\n\n{payment_card(add_space, sub, today)}",
            reply_markup=saved_payment_kb(sub),
        )


async def _announce(
    db: Database, bot: Bot, space: Space, sub: Subscription, author: str, topic: int | None
) -> bool:
    """Tell the group about a payment added from a private chat."""
    today = space_today(space)
    amount = esc(format_money(sub.amount_on(sub.next_billing_date), sub.currency))
    period = esc(format_period_label(sub.billing_period).lower())
    label = "Списание" if sub.is_recurring else "Оплатить"
    due = format_date_ru(sub.next_billing_date, today, full=True)
    rows = [f"<b>{esc(sub.name)}</b> · <b>{amount}</b> · {period}", f"{label} · {due}"]
    if sub.payment_method:
        rows.append(f"Способ оплаты · {esc(sub.payment_method)}")
    quote = "\n".join(rows)
    text = f"<b>Новый платёж</b> · <i>{esc(author)}</i>\n\n<blockquote>{quote}</blockquote>"
    try:
        await render_screen(
            db,
            bot,
            space.chat_id,
            space.thread_id or topic or 0,
            text,
            reply_markup=subscription_card_kb(sub, today=today),
            below=True,
            static=True,
        )
    except TelegramAPIError as exc:
        logger.warning("Failed to announce new sub in group %s: %s", space.chat_id, exc)
        return False
    return True
