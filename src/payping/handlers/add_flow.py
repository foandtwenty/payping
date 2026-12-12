from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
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
from payping.dates import format_date_ru, format_remind_days_ru
from payping.db import Database, SubscriptionLimitReached
from payping.formatting import esc, format_draft_card, format_subscription_card
from payping.handlers.helpers import (
    display_user_name,
    ensure_chat_space,
    get_bot_username,
    home_screen,
    render_panel,
    render_screen,
    safe_edit_or_send,
    saved_payment_methods,
    space_today,
    try_delete_user_message,
)
from payping.keyboards import (
    add_card_kb,
    group_add_launch_kb,
    main_menu_kb,
    payment_methods_kb,
    quick_hint_kb,
    subscription_card_kb,
)
from payping.models import (
    BillingPeriod,
    Space,
    Subscription,
    default_remind_days,
    format_money,
    format_period_short,
)
from payping.parsing import (
    PAYMENT_METHOD_HINT,
    PERIOD_INPUT_HINT,
    QuickAddDraft,
    parse_amount_and_currency,
    parse_date_input,
    parse_payment_method,
    parse_period_input,
    parse_quick_add,
    parse_remind_days,
)
from payping.permissions import can_edit_space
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


class AddSubStates(StatesGroup):
    card = State()


def _input_field(draft: dict[str, Any]) -> str | None:
    if draft["mode"] != "review":
        return draft["mode"]
    for field, key in (("name", "name"), ("amount", "amount_minor"), ("date", "next_billing_date")):
        if not draft.get(key):
            return field
    return "period" if draft.get("needs_period") else None


def _matches_draft(sub: Subscription, draft: dict[str, Any]) -> bool:
    return (
        " ".join(sub.name.split()).casefold() == " ".join(draft["name"].split()).casefold()
        and sub.amount_minor == draft["amount_minor"]
        and sub.currency == draft["currency"]
        and sub.billing_period == draft["billing_period"]
        and sub.next_billing_date.isoformat() == draft["next_billing_date"]
    )


def _saved_banner(sub) -> str:
    if sub.is_paused or not sub.remind_days:
        return "<i>✓ Сохранено</i>"
    return f"<i>✓ Сохранено. Напомню {format_remind_days_ru(sub.remind_days)}.</i>"


async def _render_card(
    db: Database, message: Message, state: FSMContext, space: Space, *, error: str = ""
) -> None:
    draft = await state.get_data()
    field = _input_field(draft)
    currency = esc(draft["currency"])
    prompts = {
        "name": (
            "<b>Как называется платёж?</b>\nНапример, <code>Netflix</code> или <code>Аренда</code>."
            "\n\nИли напиши всё сразу: <code>Netflix 799 16</code>"
            if draft["mode"] == "review"
            else "<b>Новое название?</b>"
        ),
        "amount": (
            f"<b>Сколько стоит?</b>\nНапример, <code>799</code> или <code>20$</code>. "
            f"Без валюты посчитаю в {currency}."
        ),
        "date": (
            "<b>Когда следующее списание?</b>\nВыбери ниже или напиши: "
            "<code>16</code>, <code>16.12</code>, <code>16 декабря</code>."
        ),
        "period": "<b>Как часто списывается?</b>",
        "period_custom": PERIOD_INPUT_HINT,
        "method": (
            "<b>Чем платишь?</b>\nНапример, <code>Visa 4029</code> или <code>Т-Банк</code>. "
            "Чтобы убрать, отправь <code>-</code>."
        ),
        "note": (
            "<b>Заметка</b>\nНапример, ссылка на отмену подписки. "
            "Чтобы убрать, отправь <code>-</code>."
        ),
        "promo": (
            "<b>До какого числа действует промо-цена?</b>\nНапример, <code>16.02</code>. "
            "Чтобы убрать промо, отправь <code>-</code>."
        ),
        "promo_amount": (
            f"<b>Сколько будет стоить после промо?</b>\nСумма в {currency}, "
            "или <code>-</code>, если не знаешь."
        ),
        "remind_text": (
            "<b>За сколько дней напомнить?</b>\nДо 6 чисел через запятую, "
            "например <code>7, 2, 0</code> (0 — в день оплаты)."
        ),
    }
    methods = await saved_payment_methods(db, space.chat_id) if field == "method" else {}
    hint = error or prompts.get(field or "", "")
    if field == "name" and not draft.get("from_photo") and not error and not space.is_group:
        hint += "\nА ещё можно прислать скриншот подписки — я заполню карточку сам."
    if methods and not error:
        hint = (
            "<b>Чем платишь?</b>\nВыбери из сохранённых или напиши новый. "
            "Чтобы убрать, отправь <code>-</code>."
        )
    if field in prompts and field != "period" and message.chat.type != "private":
        hint += "\n<i>Ответь на это сообщение.</i>"
    text = format_draft_card(draft, space_today(space))
    if draft.get("from_photo"):
        text += "\n\n<i>Заполнено по скриншоту — проверь перед сохранением.</i>"
    choices = draft.get(f"photo_{field}s", []) if field in {"amount", "date"} else []
    if choices and not error:
        hint = (
            f"<b>На скриншоте несколько сумм.</b>\nВыбери нужную или напиши свою (без валюты — {currency})."
            if field == "amount"
            else "<b>На скриншоте несколько дат.</b>\nВыбери дату списания или напиши свою."
        )
    if hint:
        text += f"\n\n{hint}"
    mode = "period" if field == "period" else draft["mode"]
    filled = all(draft.get(k) for k in ("name", "amount_minor", "next_billing_date"))
    markup = add_card_kb(
        mode,
        field,
        draft["billing_period"],
        draft["remind_days"],
        needs_period=bool(draft.get("needs_period")),
        filled=filled,
    )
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
            # Keep back/cancel and the text prompt without unrelated date presets.
            markup.inline_keyboard = markup.inline_keyboard[-1:]
        markup.inline_keyboard[:0] = rows
    if draft["mode"] == "review" and field is None:
        match = next(
            (sub for sub in await db.list_subscriptions(space.chat_id) if _matches_draft(sub, draft)),
            None,
        )
        if match:
            text += "\n\n<i>Похоже, такой платёж уже есть.</i>"
            markup.inline_keyboard.insert(1, [
                InlineKeyboardButton(text="Открыть похожий", callback_data=f"add:dupe:{match.id}")
            ])
    if field == "method":
        markup = payment_methods_kb(methods, "add:method", "add:show:options")
    panel_id = await render_panel(
        db, message, draft.get("panel_id"), text, markup, owner_id=state.key.user_id
    )
    await state.update_data(
        panel_id=panel_id,
        panel_buttons=[button.callback_data for row in markup.inline_keyboard for button in row],
        last_input=time(),
    )


async def _start_card(
    db: Database,
    message: Message,
    state: FSMContext,
    space: Space,
    *,
    source_topic: int | None = None,
    quick: QuickAddDraft | None = None,
    screenshot: dict[str, Any] | None = None,
) -> None:
    await state.clear()
    await state.update_data(
        target_chat_id=space.chat_id,
        target_chat_title=(space.title or "Группа") if space.is_group else "",
        source_topic=source_topic,
        mode="review",
        currency=space.base_currency,
        billing_period=BillingPeriod.MONTHLY,
        remind_days=default_remind_days(BillingPeriod.MONTHLY),
    )
    if quick is not None:
        await _apply_quick(state, quick)
    if screenshot:
        if "billing_period" in screenshot:
            screenshot["remind_days"] = default_remind_days(screenshot["billing_period"])
        await state.update_data(screenshot, needs_period="billing_period" not in screenshot, from_photo=True)
    await _render_card(db, message, state, space)
    await state.set_state(AddSubStates.card)


async def start_add_card(
    db: Database,
    target: Message | CallbackQuery,
    state: FSMContext,
    target_space: Space,
    source_topic: int | None = None,
) -> None:
    message = target.message if isinstance(target, CallbackQuery) else target
    if isinstance(message, Message):
        await _start_card(
            db,
            message,
            state,
            target_space,
            source_topic=source_topic,
        )


async def _apply_quick(state: FSMContext, quick: QuickAddDraft) -> None:
    values = asdict(quick)
    values["next_billing_date"] = quick.next_billing_date.isoformat()
    data = await state.get_data()
    if quick.currency != data.get("currency"):
        values["promo_after_amount_minor"] = None
    await state.update_data(values)


@router.message(Command("add"))
async def cmd_add(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    space = await ensure_chat_space(db, message)
    if (
        not message.from_user
        or message.sender_chat
        or not await can_edit_space(bot, space, message.from_user.id)
    ):
        await render_panel(
            db, message, None, "Не удалось подтвердить право на добавление. Проверь права в группе."
        )
        return

    raw_args = (command.args or "").strip()
    if raw_args:
        today = space_today(space)
        quick = parse_quick_add(raw_args, today, space.base_currency)
        if quick is None:
            await render_panel(
                db,
                message,
                None,
                "<b>Не понял строку</b>\nНапиши название, сумму и дату, например:\n"
                "<blockquote><code>/add ChatGPT 20$ 16</code>\n"
                "<code>/add Spotify 7.49$ 18.12 | Visa</code>\n"
                "<code>/add Домен 12$ 19.11.2027 год</code></blockquote>\n"
                "Или отправь просто /add — заполним по шагам.",
            )
            return
        await _start_card(db, message, state, space, quick=quick)
        return

    if space.is_group:
        username = await get_bot_username(bot)
        await render_panel(
            db,
            message,
            None,
            "<b>Новый платёж для этого чата</b>\n"
            "Заполни карточку в личке, чтобы не спамить в группе, "
            "или отправь одной строкой прямо здесь:\n"
            "<code>/add Spotify 7.49$ 18</code>",
            reply_markup=group_add_launch_kb(
                space, username, message.message_thread_id if message.is_topic_message else None
            ),
        )
        return

    await start_add_card(db, message, state, space)


@router.callback_query(StateFilter("*"), F.data == "add:start")
async def cb_add_start(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if space.is_group:
        username = await get_bot_username(bot)
        await safe_edit_or_send(
            db,
            call,
            "<b>Новый платёж для этого чата</b>\n"
            "Заполни карточку в личке, чтобы не спамить в группе, "
            "или отправь одной строкой прямо здесь:\n"
            "<code>/add Spotify 7.49$ 18</code>",
            reply_markup=group_add_launch_kb(
                space,
                username,
                call.message.message_thread_id if call.message.is_topic_message else None,
            ),
        )
        await call.answer()
        return
    await start_add_card(db, call, state, space)
    await call.answer()


@router.callback_query(AddSubStates.card, F.data == "add:cancel")
async def cb_add_cancel(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
    fx_service: FxRatesService,
) -> None:
    await state.clear()
    if not isinstance(call.message, Message):
        await call.answer("Отменено")
        return
    await call.answer("Отменено")
    space = await ensure_chat_space(db, call.message)
    username = await get_bot_username(bot)
    topic = call.message.message_thread_id if call.message.is_topic_message else None
    text, kb = await home_screen(db, space, settings.bot_display_name, fx_service, username, topic)
    await safe_edit_or_send(db, call, text, reply_markup=kb)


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
        if sub is None or sub.chat_id != add_space.chat_id or sub.is_archived or not _matches_draft(sub, data):
            await call.answer("Похожий платёж уже изменился.", show_alert=True)
            await _render_card(db, call.message, state, add_space)
            return
        back = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="‹ К новому платежу", callback_data="add:show:review")
        ]])
        panel = await render_panel(
            db, call.message, data["panel_id"],
            format_subscription_card(sub, space_today(add_space)), back, owner_id=state.key.user_id,
        )
        await state.update_data(panel_id=panel, panel_buttons=["add:show:review"], last_input=time())
        await call.answer()
        return
    if action == "show":
        await state.update_data(mode=args[0])
    elif action == "photo":
        field, index = args
        choices = data.get(f"photo_{field}s", [])
        if _input_field(data) != field or int(index) >= len(choices):
            await call.answer("Этот вариант уже недоступен.", show_alert=True)
            return
        selected = {key: value for key, value in choices[int(index)].items() if key != "label"}
        if selected.get("currency", data["currency"]) != data["currency"]:
            selected["promo_after_amount_minor"] = None
        await state.update_data(selected, mode="review")
    elif action == "method":
        methods = await saved_payment_methods(db, add_space.chat_id)
        if args[0] not in methods:
            await call.answer("Этот способ оплаты больше недоступен.", show_alert=True)
            await _render_card(db, call.message, state, add_space)
            return
        await state.update_data(payment_method=methods[args[0]], mode="review")
    elif action == "per":
        period = ":".join(args)
        days = data["remind_days"] if data.get("custom_reminders") else default_remind_days(period)
        await state.update_data(billing_period=period, remind_days=days, mode="review", needs_period=False)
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
            await call.answer("Можно выбрать до 6 интервалов.", show_alert=True)
            return
        await state.update_data(remind_days=sorted(days, reverse=True), custom_reminders=True)
    await call.answer()
    await _render_card(db, call.message, state, add_space)


@router.message(
    StateFilter(None, AddSubStates.card), F.chat.type == "private",
    F.photo | F.document.mime_type.in_({"image/png", "image/jpeg"}),
)
async def msg_screenshot(message: Message, state: FSMContext, db: Database, bot: Bot) -> None:
    space = await ensure_chat_space(db, message)
    data = await state.get_data()
    if data.get("target_chat_id", space.chat_id) != space.chat_id:
        await message.answer("Сначала закончи добавление в группу. Скриншот можно отправить для личного платежа.")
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
        await message.answer("Пришли изображение до 4 МБ и 8 мегапикселей.")
        return
    if _ocr_lock.locked():
        await message.answer("Сейчас распознаю другой скриншот. Попробуй через несколько секунд.")
        return
    now = monotonic()
    for chat_id, deadline in list(_ocr_recent.items()):
        if deadline <= now:
            del _ocr_recent[chat_id]
    if message.chat.id in _ocr_recent:
        await message.answer("Подожди несколько секунд перед следующим скриншотом.")
        return
    _ocr_recent[message.chat.id] = now + OCR_COOLDOWN
    fields: dict[str, Any] = {}
    async with _ocr_lock, ChatActionSender.typing(chat_id=message.chat.id, bot=bot):
        try:
            image = BytesIO()
            await bot.download(file.file_id, destination=image, timeout=10)
            payload = image.getvalue()
            if len(payload) > MAX_PHOTO_BYTES or (
                document and not await asyncio.to_thread(supported_document_image, payload)
            ):
                await message.answer("Пришли скриншот в PNG или JPEG до 4 МБ и 8 мегапикселей.")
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
            if not fields:
                await message.answer("Распознавание временно недоступно. Платёж можно добавить через /add.")
                return
        except (OSError, TimeoutError, TelegramAPIError) as exc:
            logger.warning("Could not read screenshot (%s)", type(exc).__name__)
    if not fields:
        await message.answer("Не удалось прочитать данные. Пришли скриншот файлом, без сжатия, или добавь платёж через /add.")
        return
    await _start_card(db, message, state, space, screenshot=fields)
    await try_delete_user_message(message)


@router.message(AddSubStates.card, ~F.text | ~F.text.startswith("/"))
async def msg_card_input(
    message: Message, state: FSMContext, add_space: Space, db: Database
) -> None:
    data = await state.get_data()
    field = _input_field(data)
    if not message.text:
        await _render_card(
            db, message, state, add_space, error="Отправь текст или нажми кнопку под карточкой."
        )
        return
    raw = message.text.strip()
    today = space_today(add_space)
    if field == "name" and data["mode"] == "review":
        quick = parse_quick_add(raw, today, add_space.base_currency)
        if quick is not None:
            await _apply_quick(state, quick)
            await _render_card(db, message, state, add_space)
            await try_delete_user_message(message)
            return
    changes, error = _parse_field(field, raw, data, today)
    if changes:
        await state.update_data({"mode": "review", **changes})
    await _render_card(db, message, state, add_space, error=error)
    if changes:
        await try_delete_user_message(message)


@router.message(StateFilter(None), F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def msg_private_quick_or_hint(message: Message, state: FSMContext, db: Database) -> None:
    space = await ensure_chat_space(db, message)
    raw = (message.text or "").strip()
    quick = parse_quick_add(raw, space_today(space), space.base_currency)
    if quick is not None:
        await _start_card(db, message, state, space, quick=quick)
        await try_delete_user_message(message)
        return
    await render_panel(
        db,
        message,
        None,
        "<b>Не понял, что добавить</b>\n"
        "Напиши название, сумму и дату одной строкой:\n"
        "<code>Netflix 799 16</code> или <code>ChatGPT 20$ 16</code>",
        reply_markup=quick_hint_kb(),
    )


def _parse_field(
    field: str | None,
    raw: str,
    data: dict[str, Any],
    today: date,
) -> tuple[dict[str, Any], str]:
    if field == "period_custom":
        period = parse_period_input(raw)
        if period is None:
            return {}, PERIOD_INPUT_HINT
        days = data["remind_days"] if data.get("custom_reminders") else default_remind_days(period)
        return {"billing_period": period, "remind_days": days, "needs_period": False}, ""
    if field == "method":
        method = parse_payment_method(raw)
        if method is None:
            return {}, PAYMENT_METHOD_HINT
        return {"payment_method": method}, ""
    if field in {"name", "note"}:
        limit = 200 if field == "note" else 80
        if not raw or len(raw) > limit:
            return {}, f"Введи текст до {limit} символов."
        return {field: "" if field != "name" and raw == "-" else raw}, ""
    if field in {"amount", "promo_amount"}:
        if field == "promo_amount" and raw == "-":
            return {
                "promo_end_date": data["pending_promo_date"],
                "promo_after_amount_minor": None,
            }, ""
        amount = parse_amount_and_currency(raw)
        if amount is None:
            return (
                {},
                "<b>Не понял сумму.</b> Напиши, например, <code>650</code> или <code>20$</code>.",
            )
        minor, currency = amount
        if field == "amount":
            changes = {"amount_minor": minor, "currency": currency or data["currency"]}
            if currency and currency != data["currency"]:
                changes["promo_after_amount_minor"] = None
            return changes, ""
        if currency and currency != data["currency"]:
            return {}, f"Укажи цену в {esc(data['currency'])} или отправь <code>-</code>."
        return {"promo_end_date": data["pending_promo_date"], "promo_after_amount_minor": minor}, ""
    if field in {"date", "promo"}:
        if field == "promo" and raw == "-":
            return {"promo_end_date": None, "promo_after_amount_minor": None}, ""
        picked = parse_date_input(raw, today)
        if picked is None:
            return (
                {},
                "<b>Не понял дату.</b> Напиши, например, <code>16</code> или <code>16.12</code>.",
            )
        if field == "date":
            return {"next_billing_date": picked[0].isoformat(), "anchor_day": picked[1]}, ""
        if picked[0] < today:
            return {}, "<b>Нужна будущая дата.</b> Например, <code>16.02</code>."
        return {"pending_promo_date": picked[0].isoformat(), "mode": "promo_amount"}, ""
    if field == "remind_text":
        days = [] if raw == "-" else parse_remind_days(raw)
        if days is None:
            return {}, "Введи до 6 чисел от 0 до 365, например <code>7, 2, 0</code>."
        return {"remind_days": days, "custom_reminders": True, "mode": "reminders"}, ""
    return {}, "Выбери действие под карточкой."


@router.callback_query(AddSubStates.card, F.data.startswith("add:save:"))
async def cb_add_save(
    call: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
    add_space: Space,
) -> None:
    data = await state.get_data()
    if _input_field(data) is not None or data["mode"] != "review":
        await call.answer("Сначала заполни карточку и вернись к просмотру.", show_alert=True)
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
            next_billing_date=date.fromisoformat(data["next_billing_date"]),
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
        await call.answer("В чате уже 100 платежей, включая архив.", show_alert=True)
        return
    await state.clear()
    await call.answer("Платёж сохранён")

    today = space_today(add_space)
    if isinstance(call.message, Message) and call.message.chat.id != add_space.chat_id:
        # Saved from DM for a group chat -> confirm in DM and send one tidy announcement to the group.
        dm_space = await db.get_space(call.message.chat.id)
        username = await get_bot_username(bot)
        receipt = (
            f"✓ <b>{esc(sub.name)}</b> добавлен в чат "
            f"«<b>{esc(add_space.title or 'Группа')}</b>». Участники увидят его в общем списке."
        )
        period_s = format_period_short(sub.billing_period)
        group_rows = [
            f"<b>{esc(sub.name)}</b> — <b>{esc(format_money(sub.amount_on(sub.next_billing_date), sub.currency))}</b>/{esc(period_s)}",
            f"Списание · {format_date_ru(sub.next_billing_date, today, full=True)}",
        ]
        if sub.payment_method:
            group_rows.append(f"Способ оплаты · {esc(sub.payment_method)}")
        group_msg = (
            f"<b>Новый платёж</b> · <i>{esc(user_name)}</i>\n\n"
            "<blockquote>" + "\n".join(group_rows) + "</blockquote>"
        )
        try:
            await render_screen(
                db,
                bot,
                add_space.chat_id,
                add_space.thread_id or data.get("source_topic") or 0,
                group_msg,
                reply_markup=subscription_card_kb(sub, today=today),
                force_new=True,
            )
        except TelegramAPIError as exc:
            receipt += "\n<i>Не смог написать в группу, но платёж сохранён — он есть в /list.</i>"
            logger.warning("Failed to announce new sub in group %s: %s", add_space.chat_id, exc)
        dm_subs = await db.list_subscriptions(dm_space.chat_id) if dm_space else []
        dm_has_any = bool(dm_subs) or (
            dm_space is not None and await db.count_archived_subscriptions(dm_space.chat_id) > 0
        )
        await safe_edit_or_send(
            db,
            call,
            receipt,
            reply_markup=(
                main_menu_kb(
                    dm_space,
                    username,
                    active_count=sum(1 for s in dm_subs if not s.is_paused),
                    has_any=dm_has_any,
                )
                if dm_space
                else None
            ),
        )
    else:
        await safe_edit_or_send(
            db,
            call,
            _saved_banner(sub) + "\n\n" + format_subscription_card(sub, today),
            reply_markup=subscription_card_kb(sub, today=today),
        )
