from __future__ import annotations

import json
from datetime import time
from hashlib import blake2s

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from payping.dates import parse_timezone_input, timezone_label
from payping.db import Database
from payping.export import build_subscriptions_csv, build_subscriptions_ics, export_filename
from payping.formatting import (
    ERASED_TEXT,
    esc,
    format_erase_confirm_text,
    format_misread,
    format_payment_method_card,
    format_reminder_settings_text,
    format_settings_text,
)
from payping.handlers.helpers import (
    METHOD_GONE,
    Words,
    ask_again,
    ensure_chat_space,
    get_bot_username,
    input_prompt,
    payment_method_token,
    render_panel,
    safe_edit_or_send,
    space_today,
    try_delete_user_message,
)
from payping.handlers.totals import show_totals_page
from payping.keyboards import (
    base_currency_kb,
    edit_cancel_kb,
    erase_confirm_kb,
    export_kb,
    reminder_hour_kb,
    row_label,
    settings_kb,
    timezone_kb,
)
from payping.models import Space, Subscription, currency_symbol, plural_ru
from payping.parsing import PAYMENT_METHOD_HINT, parse_payment_method, parse_time_input
from payping.permissions import (
    MEMBER_REFUSAL,
    SETTINGS_REFUSAL,
    can_edit_space,
    can_manage_settings,
    is_group_member,
)
from payping.rates import FxRatesService, compute_totals, month_end_summary
from payping.screens import retire_reminder

router = Router(name="settings")
METHODS_CHANGED = "Платежи успели измениться. Открой способ оплаты заново."


class SettingsStates(StatesGroup):
    custom_timezone = State()
    custom_time = State()
    method_name = State()


async def _managed_space(call: CallbackQuery, db: Database, bot: Bot) -> Space | None:
    """The chat's space if the user may change its settings; otherwise answer the button."""
    assert isinstance(call.message, Message)
    space = await ensure_chat_space(db, call.message)
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer(SETTINGS_REFUSAL, show_alert=True)
        return None
    return space


async def _visible_space(call: CallbackQuery, db: Database, bot: Bot) -> Space | None:
    """The same for what every member of a group may see."""
    assert isinstance(call.message, Message)
    space = await ensure_chat_space(db, call.message)
    allowed = (
        await is_group_member(bot, space.chat_id, call.from_user.id)
        if space.is_group
        else await can_edit_space(bot, space, call.from_user.id)
    )
    if not allowed:
        await call.answer(MEMBER_REFUSAL, show_alert=True)
        return None
    return space


async def _show_settings(
    db: Database,
    bot: Bot,
    message: Message,
    space: Space,
    *,
    panel_id: int | None = None,
    notice: str = "",
) -> None:
    username = await get_bot_username(bot)
    await render_panel(
        db,
        message,
        panel_id,
        notice + format_settings_text(space),
        reply_markup=settings_kb(space, username, is_forum=bool(message.chat.is_forum)),
    )


@router.message(Command("settings"))
@router.message(Words("настройки", "параметры"))
async def cmd_settings(message: Message, db: Database, bot: Bot) -> None:
    await _show_settings(db, bot, message, await ensure_chat_space(db, message))


@router.callback_query(F.data == "nav:settings")
async def cb_settings(call: CallbackQuery, state: FSMContext, db: Database, bot: Bot) -> None:
    await state.clear()
    if isinstance(call.message, Message):
        await _show_settings(db, bot, call.message, await ensure_chat_space(db, call.message))
    await call.answer()


@router.callback_query(F.data == "set:remind:off")
async def cb_reminders_off(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await _managed_space(call, db, bot)
    if space is None:
        return
    space = await db.turn_reminders_off(space.chat_id) or space
    await _show_settings(db, bot, call.message, space)
    await call.answer("Напоминания выключены")
    reminder = await db.get_reminder_message(space.chat_id)
    if reminder is not None:
        await retire_reminder(db, bot, space, reminder)


async def _ask_with_choices(
    db: Database,
    call: CallbackQuery,
    state: FSMContext,
    space: Space,
    step: State,
    text: str,
    markup: InlineKeyboardMarkup,
) -> None:
    """Show ready answers. In a private chat the answer can also be typed right away."""
    if space.is_group:
        await safe_edit_or_send(db, call, text, reply_markup=markup)
        return
    await state.set_state(step)
    await input_prompt(db, call, state, text, cancel_markup=markup, optional=True)


# Token → the name of a payment method and the payments that have it, as they are written there.
PaymentMethods = dict[str, tuple[str, list[tuple[int, str]]]]


async def _payment_methods(db: Database, chat_id: int) -> PaymentMethods:
    methods: PaymentMethods = {}
    for sub_id, raw in await db.payment_method_rows(chat_id):
        label = parse_payment_method(raw)
        if label:
            _, rows = methods.setdefault(payment_method_token(label), (label, []))
            rows.append((sub_id, raw))
    return methods


def _methods_panel(
    methods: PaymentMethods, page: int, space: Space, *, from_total: bool = False
) -> tuple[str, InlineKeyboardMarkup]:
    ordered = sorted(methods.items(), key=lambda item: item[1][0].casefold())
    page_size = 6
    last_page = max(0, (len(ordered) - 1) // page_size)
    page = min(page, last_page)
    origin_suffix = ":total" if from_total else ""

    kb = InlineKeyboardBuilder()
    for token, (label, rows) in ordered[page * page_size : (page + 1) * page_size]:
        count = len(rows)
        suffix = f" · {count} {plural_ru(count, 'платёж', 'платежа', 'платежей')}"
        kb.row(
            InlineKeyboardButton(
                text=row_label(label, suffix, group=space.is_group),
                callback_data=f"set:method:{token}{origin_suffix}",
            )
        )
    nav = []
    if page:
        nav.append(
            InlineKeyboardButton(
                text="‹ Назад", callback_data=f"set:methods:{page - 1}{origin_suffix}"
            )
        )
    if page < last_page:
        nav.append(
            InlineKeyboardButton(
                text="Дальше ›", callback_data=f"set:methods:{page + 1}{origin_suffix}"
            )
        )
    if nav:
        kb.row(*nav)
    back_label = "‹ Расходы" if from_total else "‹ Настройки"
    back_cb = "nav:total:0" if from_total else "nav:settings"
    kb.row(InlineKeyboardButton(text=back_label, callback_data=back_cb))
    hint = (
        "Открой любой, чтобы увидеть, сколько с него спишется."
        if ordered
        else "Пока пусто. Способ оплаты можно указать в любом платеже: "
        "«Изменить» → «Способ оплаты»."
    )
    return f"<b>Способы оплаты</b>\n<i>{hint}</i>", kb.as_markup()


@router.callback_query(
    F.data.startswith(
        ("set:methods:", "set:method:", "set:method_remove:", "set:method_rename:", "set:method_del:")
    )
)
async def cb_payment_methods(
    call: CallbackQuery, db: Database, bot: Bot, state: FSMContext, fx_service: FxRatesService
) -> None:
    assert isinstance(call.message, Message) and call.data
    space = await ensure_chat_space(db, call.message)
    parts = call.data.split(":")
    from_total = parts[-1] == "total"
    if from_total:
        parts = parts[:-1]
    _, action, token, *args = parts
    origin_suffix = ":total" if from_total else ""

    can_manage = await can_manage_settings(bot, space, call.from_user.id)
    # Opened from the expenses they are for every member of the group to see.
    read_only = from_total and action in {"methods", "method"}
    allowed = can_manage or (
        read_only
        and space.is_group
        and await is_group_member(bot, space.chat_id, call.from_user.id)
    )
    if not space.is_active or not allowed:
        await call.answer(MEMBER_REFUSAL if read_only else SETTINGS_REFUSAL, show_alert=True)
        return

    methods = await _payment_methods(db, space.chat_id)
    if action == "methods":
        text, markup = _methods_panel(methods, int(token), space, from_total=from_total)
        await safe_edit_or_send(db, call, text, reply_markup=markup)
        await call.answer()
        return
    if token not in methods:
        await call.answer(METHOD_GONE, show_alert=True)
        return
    label, rows = methods[token]
    snapshot = json.dumps([space.chat_id, rows]).encode()
    stamp = blake2s(snapshot, digest_size=8).hexdigest()

    if action == "method":
        today = space_today(space)
        ids = {sub_id for sub_id, _ in rows}
        subs = [sub for sub in await db.list_subscriptions(space.chat_id) if sub.id in ids]
        needs_conversion = any(not s.is_paused and s.currency != space.base_currency for s in subs)
        fx = await fx_service.get_rates() if needs_conversion else None
        report = compute_totals(subs, space.base_currency, today, fx)
        scheduled, month_end_total, month_end_approx = month_end_summary(
            subs, space.base_currency, today, fx
        )
        monthly_total = report.total_base_monthly if report.monthly_by_currency else None
        monthly_approx = any(cur != space.base_currency for cur in report.monthly_by_currency)
        text = format_payment_method_card(
            label,
            space,
            today,
            scheduled,
            total_count=len(rows),
            monthly_total=monthly_total,
            monthly_approximate=monthly_approx,
            month_end_total=month_end_total,
            month_end_approximate=month_end_approx,
        )
        kb = InlineKeyboardBuilder()
        if can_manage:
            kb.row(
                InlineKeyboardButton(
                    text="Переименовать",
                    callback_data=f"set:method_rename:{token}{origin_suffix}",
                ),
                InlineKeyboardButton(
                    text="Убрать",
                    callback_data=f"set:method_remove:{token}{origin_suffix}",
                ),
            )
        kb.row(
            InlineKeyboardButton(
                text="‹ Способы оплаты", callback_data=f"set:methods:0{origin_suffix}"
            )
        )
        await safe_edit_or_send(db, call, text, reply_markup=kb.as_markup())
        await call.answer()
        return

    if action == "method_rename":
        await state.set_state(SettingsStates.method_name)
        await state.update_data(
            method_label=label,
            method_rows=rows,
            method_chat_id=space.chat_id,
            method_origin=origin_suffix,
        )
        await input_prompt(
            db,
            call,
            state,
            f"<b>{esc(label)}</b>\nНапиши новое название — оно поменяется во всех платежах.",
            cancel_markup=edit_cancel_kb(f"set:method:{token}{origin_suffix}"),
        )
        await call.answer()
        return

    if action == "method_remove":
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Убрать из платежей",
                        callback_data=f"set:method_del:{token}:{stamp}{origin_suffix}",
                        style="danger",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="Отмена", callback_data=f"set:method:{token}{origin_suffix}"
                    )
                ],
            ]
        )
        await safe_edit_or_send(
            db,
            call,
            f"<b>Убрать «{esc(label)}» из платежей?</b>\n"
            f"Он указан в {len(rows)} {plural_ru(len(rows), 'платеже', 'платежах', 'платежах')}"
            ", включая архив. Сами платежи останутся.",
            reply_markup=markup,
        )
        await call.answer()
        return

    if args != [stamp] or not await db.replace_payment_method(space.chat_id, label, rows):
        await call.answer(METHODS_CHANGED, show_alert=True)
        text, markup = _methods_panel(methods, 0, space, from_total=from_total)
        await safe_edit_or_send(db, call, text, reply_markup=markup)
        return
    del methods[token]
    text, markup = _methods_panel(methods, 0, space, from_total=from_total)
    await safe_edit_or_send(db, call, text, reply_markup=markup)
    await call.answer("Способ оплаты убран")


@router.message(SettingsStates.method_name, F.text, ~F.text.startswith("/"))
async def msg_method_name(message: Message, state: FSMContext, db: Database) -> None:
    data = await state.get_data()
    label = parse_payment_method(message.text or "")
    old_label = data["method_label"]
    origin_suffix = data.get("method_origin", "")
    if not label:
        await ask_again(db, message, state, format_misread(message.text or "", PAYMENT_METHOD_HINT))
        return
    rows = [tuple(row) for row in data["method_rows"]]
    updated = await db.replace_payment_method(data["method_chat_id"], old_label, rows, label)
    notice = f"<i>✓ Теперь это «{esc(label)}»</i>" if updated else f"<b>{METHODS_CHANGED}</b>"
    await state.clear()
    space = await ensure_chat_space(db, message)
    methods = await _payment_methods(db, space.chat_id)
    text, markup = _methods_panel(methods, 0, space, from_total=bool(origin_suffix))
    await render_panel(db, message, data.get("panel_id"), f"{notice}\n\n{text}", markup)
    await try_delete_user_message(message)


def _count(subs: list[Subscription]) -> str:
    return f"{len(subs)} {plural_ru(len(subs), 'платёж', 'платежа', 'платежей')}"


@router.callback_query(F.data == "set:export")
async def cb_export_menu(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await _visible_space(call, db, bot)
    if space is None:
        return
    await safe_edit_or_send(
        db,
        call,
        "<b>Экспорт</b>\n"
        "Пришлю файл сюда, в чат.\n\n"
        "<blockquote><b>Таблица</b> — для Excel, Numbers и Google Таблиц\n"
        "<b>Календарь</b> — для Apple и Google Календаря</blockquote>",
        reply_markup=export_kb(),
    )
    await call.answer()


@router.callback_query(F.data.in_({"set:export:csv", "set:export:ics"}))
async def cb_export_download(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await _visible_space(call, db, bot)
    if space is None:
        return
    kind = (call.data or "").split(":")[-1]
    subs = await db.list_subscriptions(space.chat_id)
    today = space_today(space)
    if kind == "csv":
        archived = await db.list_subscriptions(space.chat_id, archived=True)
        all_subs = [*subs, *archived]
        if not all_subs:
            await call.answer("Пока нечего выгружать. Сначала добавь платёж.", show_alert=True)
            return
        payload = build_subscriptions_csv(all_subs)
        caption = _count(all_subs) + (", включая архив" if archived else "")
    else:
        active = [sub for sub in subs if not sub.is_paused]
        if not active:
            await call.answer("Нет активных платежей для календаря.", show_alert=True)
            return
        cal_name = f"PayPing · {space.title}" if space.is_group and space.title else "PayPing"
        payload = build_subscriptions_ics(
            active,
            cal_name=cal_name,
            remind_at=time(space.reminder_hour, space.reminder_minute),
        )
        caption = f"{_count(active)}. Открой файл, чтобы добавить их в календарь."

    await call.message.answer_document(
        BufferedInputFile(payload, filename=export_filename(kind, today)),
        caption=caption,
    )
    await call.answer()


@router.callback_query(F.data == "set:erase")
async def cb_erase_confirm(call: CallbackQuery, db: Database) -> None:
    if not isinstance(call.message, Message) or call.message.chat.id != call.from_user.id:
        await call.answer("Удалить свои данные можно в личном чате со мной.", show_alert=True)
        return
    own, in_groups = await db.personal_data_summary(call.from_user.id)
    await safe_edit_or_send(
        db, call, format_erase_confirm_text(own, in_groups), reply_markup=erase_confirm_kb()
    )
    await call.answer()


@router.callback_query(F.data == "set:erase:ok")
async def cb_erase(call: CallbackQuery, state: FSMContext, db: Database) -> None:
    if not isinstance(call.message, Message) or call.message.chat.id != call.from_user.id:
        await call.answer("Удалить свои данные можно в личном чате со мной.", show_alert=True)
        return
    await state.clear()
    await db.erase_user_data(call.from_user.id)
    try:
        await call.message.edit_text(ERASED_TEXT, reply_markup=None)
    except TelegramBadRequest:
        await call.message.answer(ERASED_TEXT)
    await call.answer()


@router.callback_query(F.data == "set:tz")
async def cb_tz_menu(call: CallbackQuery, state: FSMContext, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await _managed_space(call, db, bot)
    if space is None:
        return
    await _ask_with_choices(
        db,
        call,
        state,
        space,
        SettingsStates.custom_timezone,
        f"<b>Часовой пояс</b>\nСейчас <b>{esc(timezone_label(space.timezone))}</b>. "
        "По нему считаю даты и время напоминаний.",
        timezone_kb(space.timezone),
    )
    await call.answer()


@router.callback_query(F.data.startswith("set:tzp:"))
async def cb_tz_pick(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    tz = (call.data or "").removeprefix("set:tzp:")
    space = await _managed_space(call, db, bot)
    if space is None:
        return
    updated = await db.update_space(space.chat_id, timezone=tz)
    if updated:
        await _show_settings(db, bot, call.message, updated)
    await call.answer("Часовой пояс сохранён")


@router.callback_query(F.data == "set:tz_custom")
async def cb_tz_custom(call: CallbackQuery, state: FSMContext, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await _managed_space(call, db, bot)
    if space is None:
        return
    await state.set_state(SettingsStates.custom_timezone)
    await input_prompt(
        db,
        call,
        state,
        "<b>Часовой пояс</b>\nНапиши город, например <code>Самара</code>, "
        "или сам пояс: <code>UTC+4</code>.",
        cancel_markup=edit_cancel_kb("set:tz"),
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
        await ask_again(
            db,
            message,
            state,
            format_misread(
                message.text or "",
                "Напиши ближайший крупный, например <code>Самара</code>, "
                "или сам пояс: <code>UTC+4</code>.",
                "Не нашёл такой город.",
            ),
        )
        return
    data = await state.get_data()
    panel_id = data.get("panel_id") if message.chat.type == "private" else None
    await state.clear()
    await try_delete_user_message(message)
    space = await ensure_chat_space(db, message)
    updated = await db.update_space(space.chat_id, timezone=parsed)
    if updated:
        await _show_settings(
            db, bot, message, updated, panel_id=panel_id, notice="<i>✓ Часовой пояс сохранён</i>\n\n"
        )


@router.callback_query(F.data == "set:time")
async def cb_time_menu(call: CallbackQuery, state: FSMContext, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await _managed_space(call, db, bot)
    if space is None:
        return
    await _ask_with_choices(
        db,
        call,
        state,
        space,
        SettingsStates.custom_time,
        format_reminder_settings_text(space),
        reminder_hour_kb(space),
    )
    await call.answer()


@router.callback_query(F.data == "set:time_custom")
async def cb_time_custom(call: CallbackQuery, state: FSMContext, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await _managed_space(call, db, bot)
    if space is None:
        return
    await state.set_state(SettingsStates.custom_time)
    await input_prompt(
        db,
        call,
        state,
        "<b>Время напоминаний</b>\nНапиши время, например <code>9:30</code> или <code>19</code>.",
        cancel_markup=edit_cancel_kb("set:time"),
    )
    await call.answer()


@router.message(SettingsStates.custom_time, F.text, ~F.text.startswith("/"))
async def msg_time_custom(
    message: Message,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    parsed = parse_time_input(message.text or "")
    if parsed is None:
        hint = "Напиши время, например <code>9:30</code> или <code>19</code>."
        await ask_again(db, message, state, format_misread(message.text or "", hint))
        return
    hour, minute = parsed
    data = await state.get_data()
    panel_id = data.get("panel_id") if message.chat.type == "private" else None
    await state.clear()
    await try_delete_user_message(message)
    space = await ensure_chat_space(db, message)
    updated = await db.update_space(
        space.chat_id, reminder_hour=hour, reminder_minute=minute, reminder_mode=None
    )
    if updated:
        await _show_settings(
            db, bot, message, updated, panel_id=panel_id, notice="<i>✓ Время сохранено</i>\n\n"
        )


@router.callback_query(F.data.startswith("set:hour:"))
async def cb_time_pick(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    h_str = (call.data or "").removeprefix("set:hour:")
    if not h_str.isdigit() or not (0 <= int(h_str) <= 23):
        await call.answer()
        return
    space = await _managed_space(call, db, bot)
    if space is None:
        return
    updated = await db.update_space(
        space.chat_id, reminder_hour=int(h_str), reminder_minute=0, reminder_mode=None
    )
    if updated:
        await _show_settings(db, bot, call.message, updated)
    await call.answer("Напоминания включены" if space.reminders_off else "Время сохранено")


@router.callback_query(F.data.startswith("set:cur:total:"))
@router.callback_query(F.data == "set:cur")
async def cb_currency_menu(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await _managed_space(call, db, bot)
    if space is None:
        return
    origin = (call.data or "").split(":")[-1]
    expense_page = int(origin) if origin.isdecimal() else None
    await safe_edit_or_send(
        db,
        call,
        f"<b>Основная валюта</b>\nСейчас <b>{esc(currency_symbol(space.base_currency))}</b>. "
        "В ней считаю итоги и суммы, которые ты пишешь без валюты. "
        "Добавленные платежи не изменятся.",
        reply_markup=base_currency_kb(space.base_currency, expense_page=expense_page),
    )
    await call.answer()


@router.callback_query(F.data.startswith("set:curp:"))
async def cb_currency_pick(
    call: CallbackQuery, db: Database, bot: Bot, fx_service: FxRatesService
) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    _, _, code, *origin = (call.data or "").split(":")
    space = await _managed_space(call, db, bot)
    if space is None:
        return
    updated = await db.update_space(space.chat_id, base_currency=code)
    await call.answer(f"Основная валюта: {currency_symbol(code)}")
    if updated and origin:
        await show_totals_page(call, db, fx_service, updated, int(origin[0]))
    elif updated:
        await _show_settings(db, bot, call.message, updated)


@router.callback_query(F.data.in_({"set:policy:all", "set:policy:admins"}))
async def cb_toggle_policy(call: CallbackQuery, db: Database, bot: Bot) -> None:
    if not isinstance(call.message, Message):
        await call.answer()
        return
    space = await ensure_chat_space(db, call.message)
    if not space.is_group:
        await call.answer()
        return
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer(SETTINGS_REFUSAL, show_alert=True)
        return
    new_policy = (call.data or "").split(":")[-1]
    updated = await db.update_space(space.chat_id, group_edit_policy=new_policy)
    if updated:
        await _show_settings(db, bot, call.message, updated)
    await call.answer(
        "Теперь платежи меняют только администраторы"
        if new_policy == "admins"
        else "Теперь платежи меняют все участники"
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
    if not await can_manage_settings(bot, space, call.from_user.id):
        await call.answer(SETTINGS_REFUSAL, show_alert=True)
        return
    if not call.message.chat.is_forum:
        await call.answer("Сначала включи темы в группе.", show_alert=True)
        return
    if call.data == "set:topic:off":
        updated = await db.update_space(space.chat_id, thread_id=None)
        toast = "Напоминания теперь приходят в общий чат"
    else:
        tid = call.message.message_thread_id
        if tid is None:
            await call.answer("Открой настройки внутри нужной темы.", show_alert=True)
            return
        updated = await db.update_space(space.chat_id, thread_id=tid)
        toast = "Напоминания теперь приходят в эту тему"
    if updated:
        await _show_settings(db, bot, call.message, updated)
    await call.answer(toast)
