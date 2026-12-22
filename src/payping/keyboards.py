from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import date, datetime
from secrets import token_hex
from typing import Literal

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from payping.dates import format_date_ru, utc_offset_label
from payping.models import (
    ALL_CURRENCIES,
    PERIOD_PICKER_PRESETS,
    REMINDER_HOUR_PRESETS,
    TIMEZONE_PRESETS,
    DueReminderItem,
    Space,
    Subscription,
    format_money,
    format_period_button,
    plural_ru,
)
from payping.parsing import parse_period_input

REMINDER_DAY_CHOICES: tuple[tuple[int, str], ...] = (
    (0, "В день"),
    (1, "1 день"),
    (2, "2 дня"),
    (3, "3 дня"),
    (7, "7 дней"),
    (14, "14 дней"),
)


def _group_add_url(username: str, space: Space, topic: int | None) -> str:
    payload = f"add_{space.invite_token}"
    if topic:
        payload += f"_{topic}"
    return f"https://t.me/{username}?start={payload}"


def main_menu_kb(
    space: Space,
    bot_username: str | None = None,
    topic: int | None = None,
    *,
    active_count: int = 0,
    has_any: bool = True,
    attention: Sequence[DueReminderItem] = (),
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for row in _attention_rows(attention):
        kb.row(*row)
    add = {"text": "+ Добавить платёж", "style": "primary"}
    kb.row(
        InlineKeyboardButton(**add, url=_group_add_url(bot_username, space, topic))
        if space.is_group and bot_username
        else InlineKeyboardButton(**add, callback_data="add:start")
    )
    if not has_any:
        kb.row(InlineKeyboardButton(text="Как это работает", callback_data="nav:help"))
        kb.row(InlineKeyboardButton(text="Настройки", callback_data="nav:settings"))
        return kb.as_markup()

    kb.row(
        InlineKeyboardButton(
            text=f"Платежи · {active_count}" if active_count else "Платежи",
            callback_data="nav:list:0",
        ),
        InlineKeyboardButton(text="Расходы", callback_data="nav:total"),
    )
    kb.row(InlineKeyboardButton(text="Настройки", callback_data="nav:settings"))
    return kb.as_markup()


def _attention_rows(items: Sequence[DueReminderItem]) -> list[list[InlineKeyboardButton]]:
    """Buttons for the payments the main screen starts with, at most three rows."""
    rows = []
    for item in sorted(items, key=lambda item: item.order)[:3]:
        sub = item.sub
        if item.kind == "promo":
            rows.append([_payment_name_button(sub)])
            continue
        alone = len(items) == 1
        due = sub.next_billing_date.isoformat()
        rows.append(
            [
                _paid_button(sub, "Оплачено" if alone else f"✓ {_reminder_name(sub)}"),
                InlineKeyboardButton(
                    text="Напомнить позже" if alone else "Позже",
                    callback_data=f"sub:later:{sub.id}:{due}",
                ),
            ]
        )
    return rows


def postpone_kb(sub: Subscription) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(*_postpone_buttons(sub))
    kb.row(InlineKeyboardButton(text="‹ Назад", callback_data="nav:home"))
    return kb.as_markup()


def help_kb(*, from_settings: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if from_settings:
        kb.button(text="‹ Настройки", callback_data="nav:settings")
    kb.button(text="‹ Главная", callback_data="nav:home")
    return kb.as_markup()


def quick_hint_kb(name: str = "") -> InlineKeyboardMarkup:
    """``name``: words that could be the name of a new payment."""
    add = InlineKeyboardButton(
        text=f"+ Добавить «{name}»" if name else "+ Добавить",
        callback_data="add:start",
        style="primary",
    )
    home = InlineKeyboardButton(text="‹ Главная", callback_data="nav:home")
    return InlineKeyboardMarkup(inline_keyboard=[[add], [home]] if name else [[add, home]])


def way_out_kb() -> InlineKeyboardMarkup:
    """Under a message that would otherwise be a dead end."""
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="Платежи", callback_data="nav:list:0"),
        InlineKeyboardButton(text="‹ Главная", callback_data="nav:home"),
    )
    return kb.as_markup()


def saved_payment_kb(sub: Subscription) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="+ Добавить ещё", callback_data="add:start", style="primary")
    )
    kb.row(
        InlineKeyboardButton(text="Изменить", callback_data=f"sub:manage:{sub.id}"),
        InlineKeyboardButton(text="‹ Главная", callback_data="nav:home"),
    )
    return kb.as_markup()


def group_add_launch_kb(
    space: Space, bot_username: str, topic: int | None = None
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="+ Добавить в личке",
            url=_group_add_url(bot_username, space, topic),
            style="primary",
        )
    )
    kb.row(
        InlineKeyboardButton(text="Платежи", callback_data="nav:list:0"),
        InlineKeyboardButton(text="‹ Главная", callback_data="nav:home"),
    )
    return kb.as_markup()


def period_kb(prefix: str, back_cb: str, custom_cb: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for period, label in PERIOD_PICKER_PRESETS:
        kb.button(text=label, callback_data=f"{prefix}:{period}")
    kb.adjust(2)
    kb.row(
        InlineKeyboardButton(text="Разовый платёж", callback_data=f"{prefix}:once"),
        InlineKeyboardButton(text="Свой период", callback_data=custom_cb),
    )
    kb.row(InlineKeyboardButton(text="‹ Назад", callback_data=back_cb))
    return kb.as_markup()


def add_card_kb(
    mode: str,
    field: str | None,
    period: str,
    remind_days: list[int],
    *,
    needs_period: bool = False,
    filled: bool = True,
    clear: str = "",
    queued: bool = False,
) -> InlineKeyboardMarkup:
    """``clear`` is the button that answers «nothing»; ``queued``: more payments are waiting."""
    if mode == "period":
        markup = period_kb("add:per", "add:show:review", "add:show:period_custom")
        if needs_period:
            change = InlineKeyboardButton(text="Изменить", callback_data="add:show:options")
            markup.inline_keyboard[-1:] = _leave_rows(queued, change)
        return markup
    if mode == "period_custom":
        return edit_cancel_kb("add:show:period")
    if mode == "reminders":
        return remind_days_kb(
            remind_days,
            toggle_prefix="add:rem:t",
            custom_cb="add:show:remind_text",
            done_cb="add:show:review",
        )
    kb = InlineKeyboardBuilder()
    if mode == "options":
        kb.row(
            InlineKeyboardButton(text="Название", callback_data="add:show:name"),
            InlineKeyboardButton(text="Сумма", callback_data="add:show:amount"),
        )
        kb.row(
            InlineKeyboardButton(text="Дата", callback_data="add:show:date"),
            InlineKeyboardButton(text="Период", callback_data="add:show:period"),
        )
        kb.row(
            InlineKeyboardButton(text="Напоминания", callback_data="add:show:reminders"),
            InlineKeyboardButton(text="Способ оплаты", callback_data="add:show:method"),
        )
        kb.row(
            InlineKeyboardButton(text="Промо-цена", callback_data="add:show:promo"),
            InlineKeyboardButton(text="Заметка", callback_data="add:show:note"),
        )
        kb.row(InlineKeyboardButton(text="‹ К карточке", callback_data="add:show:review"))
        return kb.as_markup()

    if mode == "review":
        if field is None:
            kb.row(
                InlineKeyboardButton(
                    text="Сохранить", callback_data=f"add:save:{token_hex(6)}", style="success"
                )
            )
            kb.row(
                InlineKeyboardButton(
                    text=format_period_button(period), callback_data="add:show:period"
                ),
                InlineKeyboardButton(text="Изменить", callback_data="add:show:options"),
            )
        back = None
        if field == "date":
            _date_rows(kb)
            back = InlineKeyboardButton(text="‹ Сумма", callback_data="add:show:amount")
        elif field == "amount":
            back = InlineKeyboardButton(text="‹ Название", callback_data="add:show:name")
        for row in _leave_rows(queued, back):
            kb.row(*row)
        return kb.as_markup()

    if mode == "date":
        _date_rows(kb)
    if clear:
        kb.row(InlineKeyboardButton(text=clear, callback_data="add:clear"))
    back = "reminders" if mode == "remind_text" else ("options" if filled else "review")
    kb.row(InlineKeyboardButton(text="‹ Назад", callback_data=f"add:show:{back}"))
    return kb.as_markup()


def _leave_rows(
    queued: bool, back: InlineKeyboardButton | None = None
) -> list[list[InlineKeyboardButton]]:
    cancel = InlineKeyboardButton(
        text="Отменить всё" if queued else "Отмена", callback_data="add:cancel"
    )
    if not queued:
        return [[back, cancel] if back else [cancel]]
    skip = InlineKeyboardButton(text="Пропустить", callback_data="add:skip")
    return [[back, skip], [cancel]] if back else [[skip, cancel]]


def _date_rows(kb: InlineKeyboardBuilder) -> None:
    kb.row(
        InlineKeyboardButton(text="Сегодня", callback_data="add:date:today"),
        InlineKeyboardButton(text="Завтра", callback_data="add:date:tomorrow"),
    )
    kb.row(
        InlineKeyboardButton(text="1-го числа", callback_data="add:date:d1"),
        InlineKeyboardButton(text="15-го числа", callback_data="add:date:d15"),
    )


def remind_days_kb(
    selected: list[int],
    *,
    toggle_prefix: str,
    custom_cb: str,
    done_cb: str,
) -> InlineKeyboardMarkup:
    selected_set = set(selected)
    kb = InlineKeyboardBuilder()
    for day, label in REMINDER_DAY_CHOICES:
        mark = "✓ " if day in selected_set else ""
        kb.button(text=f"{mark}{label}", callback_data=f"{toggle_prefix}:{day}")
    standard = {d for d, _ in REMINDER_DAY_CHOICES}
    for custom_day in sorted(selected_set - standard, reverse=True):
        label = f"✓ {custom_day} {plural_ru(custom_day, 'день', 'дня', 'дней')}"
        kb.button(text=label, callback_data=f"{toggle_prefix}:{custom_day}")
    kb.adjust(2)
    kb.row(
        InlineKeyboardButton(text="Свой срок", callback_data=custom_cb),
        InlineKeyboardButton(text="Готово", callback_data=done_cb, style="primary"),
    )
    return kb.as_markup()


def _list_origin(page: int, sort_by: str) -> str:
    if sort_by == "cost":
        return f":{page}:cost"
    return f":{page}" if page else ""


def subscriptions_list_kb(
    subs: list[Subscription],
    space: Space,
    page: int,
    page_size: int,
    bot_username: str | None = None,
    topic: int | None = None,
    *,
    archived: bool = False,
    today: date | None = None,
    sort_by: str = "date",
    archived_count: int = 0,
) -> InlineKeyboardMarkup:
    nav = "nav:archive" if archived else "nav:list"
    sort_suffix = ":cost" if (not archived and sort_by == "cost") else ""
    total_pages = max(1, (len(subs) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    chunk = subs[start : start + page_size]

    kb = InlineKeyboardBuilder()
    for sub in chunk:
        amount = format_money(sub.amount_on(sub.next_billing_date), sub.currency)
        prefix = ""
        if sub.is_archived:
            when = ""
        elif sub.is_settled:
            prefix = "✓ "
            when = "оплачен"
        elif sub.is_paused:
            prefix = "○ "
            when = "пауза"
        elif today is not None and sub.requires_confirmation and sub.next_billing_date < today:
            prefix = "● "
            when = "не оплачен"
        elif today is not None and sub.next_billing_date == today:
            prefix = "● "
            when = "сегодня"
        else:
            when = format_date_ru(sub.next_billing_date, today or sub.next_billing_date)
        suffix = f" · {amount}" + (f" · {when}" if when else "")
        name = " ".join(sub.name.split())
        name_limit = max(6, min(22, 34 - len(prefix) - len(suffix)))
        short = name if len(name) <= name_limit else name[: name_limit - 1].rstrip() + "…"
        kb.row(
            InlineKeyboardButton(
                text=prefix + short + suffix,
                callback_data=f"sub:view:{sub.id}{_list_origin(page, sort_by)}",
            )
        )

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="‹ Назад", callback_data=f"{nav}:{page - 1}{sort_suffix}"
                )
            )
        if page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text="Дальше ›", callback_data=f"{nav}:{page + 1}{sort_suffix}"
                )
            )
        kb.row(*nav_row)

    add_btn = (
        InlineKeyboardButton(
            text="+ Добавить",
            url=_group_add_url(bot_username, space, topic),
            style="primary",
        )
        if (space.is_group and bot_username)
        else InlineKeyboardButton(text="+ Добавить", callback_data="add:start", style="primary")
    )
    if archived:
        kb.row(InlineKeyboardButton(text="‹ Платежи", callback_data="nav:list:0"))
    else:
        if len(subs) >= 2:
            sort_btn = InlineKeyboardButton(
                text="По дате" if sort_by == "cost" else "По цене",
                callback_data="nav:list:0" if sort_by == "cost" else "nav:list:0:cost",
            )
            kb.row(add_btn, sort_btn)
        else:
            kb.row(add_btn)
        home = InlineKeyboardButton(text="‹ Главная", callback_data="nav:home")
        archive = InlineKeyboardButton(
            text=f"Архив · {archived_count}", callback_data="nav:archive:0"
        )
        kb.row(*([archive, home] if archived_count else [home]))
    return kb.as_markup()


def _undo_payment_button(sub: Subscription, *, from_reminder: bool) -> InlineKeyboardButton:
    timestamp = datetime.fromisoformat(sub.updated_at).strftime("%Y%m%d%H%M%S%f")
    action = "undo_rem" if from_reminder else "undo"
    return InlineKeyboardButton(
        text="Отменить оплату", callback_data=f"sub:{action}:{sub.id}:{timestamp}"
    )


def home_payment_row(sub: Subscription) -> list[InlineKeyboardButton]:
    """Shown on the main screen after a payment, until the screen changes."""
    return [_undo_payment_button(sub, from_reminder=True), _payment_name_button(sub)]


def payment_receipt_kb(sub: Subscription, *, from_reminder: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if sub.is_recurring:
        kb.row(
            InlineKeyboardButton(
                text="Изменить следующую дату", callback_data=f"sub:edit:{sub.id}:date"
            )
        )
    kb.row(
        _undo_payment_button(sub, from_reminder=from_reminder),
        InlineKeyboardButton(text="‹ К платежу", callback_data=f"sub:view:{sub.id}"),
    )
    return kb.as_markup()


def payment_methods_kb(
    methods: dict[str, str], prefix: str, back_cb: str, *, clear_cb: str | None = None
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for token, label in methods.items():
        caption = label if len(label) <= 32 else label[:31] + "…"
        kb.button(text=caption, callback_data=f"{prefix}:{token}")
    if clear_cb:
        kb.button(text="Убрать", callback_data=clear_cb)
    kb.button(text="‹ Назад", callback_data=back_cb)
    return kb.adjust(1).as_markup()


def subscription_card_kb(
    sub: Subscription, page: int = 0, *, today: date | None = None, sort_by: str = "date"
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    origin = _list_origin(page, sort_by)
    history = InlineKeyboardButton(text="История", callback_data=f"sub:history:{sub.id}{origin}")
    if sub.is_archived:
        kb.row(
            InlineKeyboardButton(
                text="Вернуть из архива", callback_data=f"sub:archive:{sub.id}:0", style="primary"
            )
        )
        kb.row(
            history,
            InlineKeyboardButton(text="Удалить", callback_data=f"sub:del:{sub.id}"),
        )
        kb.row(InlineKeyboardButton(text="‹ Архив", callback_data=f"nav:archive:{page}"))
        return kb.as_markup()

    edit = InlineKeyboardButton(text="Изменить", callback_data=f"sub:manage:{sub.id}{origin}")
    back_cb = f"nav:list:{page}" + (":cost" if sort_by == "cost" else "")
    back = InlineKeyboardButton(text="‹ Платежи", callback_data=back_cb)

    period = parse_period_input(sub.payment_method)
    if period:
        kb.row(
            InlineKeyboardButton(
                text=format_period_button(period),
                callback_data=f"sub:eper:{sub.id}:repair:{period}",
            )
        )
    if sub.is_settled:
        # Resuming a paid one-off payment asks for a new date.
        kb.row(
            InlineKeyboardButton(text="Повторить платёж", callback_data=f"sub:pause:{sub.id}:1")
        )
        kb.row(edit, history)
        kb.row(
            InlineKeyboardButton(text="В архив", callback_data=f"sub:archive:{sub.id}:1"), back
        )
        return kb.as_markup()
    if sub.is_paused:
        kb.row(
            InlineKeyboardButton(
                text="Возобновить", callback_data=f"sub:pause:{sub.id}:1", style="primary"
            )
        )
        kb.row(edit, history)
        kb.row(back)
        return kb.as_markup()

    urgent = sub.requires_confirmation or (today is None or sub.next_billing_date <= today)
    paid_cb = f"sub:paid:{sub.id}:{sub.next_billing_date.isoformat()}"
    if urgent:
        kb.row(InlineKeyboardButton(text="Оплачено", callback_data=paid_cb, style="success"))
        kb.row(edit, history)
        kb.row(back)
    else:
        kb.row(edit, InlineKeyboardButton(text="Оплачено", callback_data=paid_cb))
        kb.row(history, back)
    return kb.as_markup()


def subscription_manage_kb(
    sub: Subscription,
    section: Literal["manage", "details", "actions"] = "manage",
    *,
    back_cb: str | None = None,
) -> InlineKeyboardMarkup:
    del section  # Flattened into one clear edit screen.
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="Сумма", callback_data=f"sub:edit:{sub.id}:amount"),
        InlineKeyboardButton(text="Дата", callback_data=f"sub:edit:{sub.id}:date"),
    )
    kb.row(
        InlineKeyboardButton(text="Период", callback_data=f"sub:edit:{sub.id}:period"),
        InlineKeyboardButton(text="Напоминания", callback_data=f"sub:edit:{sub.id}:remind"),
    )
    kb.row(
        InlineKeyboardButton(text="Название", callback_data=f"sub:edit:{sub.id}:name"),
        InlineKeyboardButton(text="Способ оплаты", callback_data=f"sub:edit:{sub.id}:method"),
    )
    kb.row(
        InlineKeyboardButton(text="Промо-цена", callback_data=f"sub:edit:{sub.id}:promo"),
        InlineKeyboardButton(text="Заметка", callback_data=f"sub:edit:{sub.id}:note"),
    )
    pause_btn = InlineKeyboardButton(
        text="Повторить" if sub.is_settled else "Возобновить" if sub.is_paused else "Пауза",
        callback_data=f"sub:pause:{sub.id}:{int(sub.is_paused)}",
    )
    archive_btn = InlineKeyboardButton(text="В архив", callback_data=f"sub:archive:{sub.id}:1")
    back_btn = InlineKeyboardButton(
        text="‹ К платежу", callback_data=back_cb or f"sub:view:{sub.id}"
    )
    if sub.is_recurring:
        mode_btn = InlineKeyboardButton(
            text="○ Автосписание" if sub.manual_payment else "✓ Автосписание",
            callback_data=f"sub:manual:{sub.id}:{int(not sub.manual_payment)}",
        )
        kb.row(mode_btn, pause_btn)
        kb.row(archive_btn, back_btn)
    else:
        kb.row(pause_btn, archive_btn)
        kb.row(back_btn)
    return kb.as_markup()


def edit_cancel_kb(
    back_cb: str, *, clear_cb: str | None = None, clear_text: str = "Убрать"
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if clear_cb:
        kb.row(InlineKeyboardButton(text=clear_text, callback_data=clear_cb))
    kb.row(InlineKeyboardButton(text="‹ Отмена", callback_data=back_cb))
    return kb.as_markup()


def delete_confirm_kb(sub_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="Да, удалить", callback_data=f"sub:del_ok:{sub_id}", style="danger"
        ),
        InlineKeyboardButton(text="Отмена", callback_data=f"sub:view:{sub_id}"),
    )
    return kb.as_markup()


def reminder_actions_kb(
    subs: list[Subscription],
    billing_ids: set[int] | None = None,
    paid_ids: Collection[int] = (),
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if len(subs) == 1:
        sub = subs[0]
        if sub.id in paid_ids:
            return payment_receipt_kb(sub, from_reminder=True)
        card = InlineKeyboardButton(text="Открыть платёж", callback_data=f"sub:view:{sub.id}")
        if billing_ids is not None and sub.id not in billing_ids:
            kb.row(
                card,
                InlineKeyboardButton(text="В архив", callback_data=f"sub:archive:{sub.id}:1"),
            )
            return kb.as_markup()
        kb.row(_paid_button(sub, "Оплачено"))
        kb.row(*_postpone_buttons(sub))
        kb.row(card)
        return kb.as_markup()

    for sub in subs:
        if sub.id in paid_ids:
            kb.row(*reminder_payment_row(sub, paid=True))
        elif billing_ids is not None and sub.id not in billing_ids:
            kb.row(_payment_name_button(sub))
        else:
            kb.row(*reminder_payment_row(sub))
    kb.row(InlineKeyboardButton(text="Все платежи", callback_data="nav:list:0"))
    return kb.as_markup()


def _reminder_name(sub: Subscription) -> str:
    name = " ".join(sub.name.split())
    return name if len(name) <= 11 else name[:10] + "…"


def _payment_name_button(sub: Subscription) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=_reminder_name(sub), callback_data=f"sub:view:{sub.id}")


def _paid_button(sub: Subscription, text: str) -> InlineKeyboardButton:
    due = sub.next_billing_date.isoformat()
    return InlineKeyboardButton(
        text=text, callback_data=f"sub:paid_rem:{sub.id}:{due}", style="success"
    )


def _postpone_buttons(sub: Subscription) -> list[InlineKeyboardButton]:
    due = sub.next_billing_date.isoformat()
    return [
        InlineKeyboardButton(text="Через 3 часа", callback_data=f"sub:snz:{sub.id}:3h:{due}"),
        InlineKeyboardButton(text="Завтра", callback_data=f"sub:snz:{sub.id}:1d:{due}"),
    ]


def reminder_payment_row(sub: Subscription, *, paid: bool = False) -> list[InlineKeyboardButton]:
    if paid:
        return [_payment_name_button(sub), _undo_payment_button(sub, from_reminder=True)]
    due = sub.next_billing_date.isoformat()
    return [
        _paid_button(sub, f"✓ {_reminder_name(sub)}"),
        InlineKeyboardButton(text="Позже", callback_data=f"sub:snz:{sub.id}:1d:{due}"),
    ]


def totals_kb(page: int = 0, pages: int = 1) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if pages == 1:  # There is nothing to count yet.
        kb.row(
            InlineKeyboardButton(text="+ Добавить", callback_data="add:start", style="primary"),
            InlineKeyboardButton(text="‹ Главная", callback_data="nav:home"),
        )
        return kb.as_markup()
    if page == 0:
        kb.row(
            InlineKeyboardButton(text="Подробнее", callback_data="nav:total:1"),
            InlineKeyboardButton(text="Способы оплаты", callback_data="set:methods:0:total"),
        )
    else:
        back_label = "‹ Обзор" if page == 1 else "‹ Назад"
        nav = [InlineKeyboardButton(text=back_label, callback_data=f"nav:total:{page - 1}")]
        if page + 1 < pages:
            nav.append(InlineKeyboardButton(text="Дальше ›", callback_data=f"nav:total:{page + 1}"))
        kb.row(*nav)
        kb.row(
            InlineKeyboardButton(text="Валюта итогов", callback_data=f"set:cur:total:{page}")
        )
    kb.row(InlineKeyboardButton(text="‹ Главная", callback_data="nav:home"))
    return kb.as_markup()


def settings_kb(
    space: Space, bot_username: str | None = None, *, is_forum: bool = False
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="Напоминания", callback_data=reminder_settings_cb(space)),
        InlineKeyboardButton(text="Часовой пояс", callback_data="set:tz"),
    )
    kb.row(
        InlineKeyboardButton(text="Способы оплаты", callback_data="set:methods:0"),
        InlineKeyboardButton(text="Валюта", callback_data="set:cur"),
    )
    if space.is_group:
        new_policy = "admins" if space.group_edit_policy == "all" else "all"
        label = "Менять: все" if space.group_edit_policy == "all" else "Менять: админы"
        policy = InlineKeyboardButton(text=label, callback_data=f"set:policy:{new_policy}")
        if is_forum:
            bound = space.thread_id is not None
            kb.row(
                policy,
                InlineKeyboardButton(
                    text="Отвязать тему" if bound else "Привязать тему",
                    callback_data="set:topic:off" if bound else "set:topic:on",
                ),
            )
            kb.row(
                InlineKeyboardButton(text="Экспорт", callback_data="set:export"),
                InlineKeyboardButton(text="Помощь", callback_data="nav:help:settings"),
            )
            kb.row(InlineKeyboardButton(text="‹ Главная", callback_data="nav:home"))
            return kb.as_markup()
        kb.row(policy, InlineKeyboardButton(text="Экспорт", callback_data="set:export"))
    else:
        kb.row(
            InlineKeyboardButton(text="Экспорт", callback_data="set:export"),
            InlineKeyboardButton(text="Помощь", callback_data="nav:help:settings"),
        )
        if bot_username:
            kb.row(
                InlineKeyboardButton(
                    text="Добавить в группу",
                    url=f"https://t.me/{bot_username}?startgroup=setup",
                )
            )
        kb.row(InlineKeyboardButton(text="Удалить мои данные", callback_data="set:erase"))
        kb.row(InlineKeyboardButton(text="‹ Главная", callback_data="nav:home"))
        return kb.as_markup()

    kb.row(
        InlineKeyboardButton(text="Помощь", callback_data="nav:help:settings"),
        InlineKeyboardButton(text="‹ Главная", callback_data="nav:home"),
    )
    return kb.as_markup()


def reminder_settings_cb(space: Space) -> str:
    """In a group only the time can be changed, so its page opens right away."""
    return "set:time" if space.is_group else "set:remind"


def reminder_settings_kb(space: Space) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    home = space.reminders_on_home
    kb.row(
        InlineKeyboardButton(
            text=("✓ " if home else "") + "На главном экране", callback_data="set:remind:home"
        )
    )
    kb.row(
        InlineKeyboardButton(
            text=("" if home else "✓ ") + "Отдельным сообщением",
            callback_data="set:remind:separate",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text=f"Время · {space.reminder_hour:02d}:{space.reminder_minute:02d}",
            callback_data="set:time",
        ),
        InlineKeyboardButton(text="‹ Настройки", callback_data="nav:settings"),
    )
    return kb.as_markup()


def erase_confirm_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="Удалить навсегда", callback_data="set:erase:ok", style="danger"
        )
    )
    kb.row(
        InlineKeyboardButton(text="Экспорт", callback_data="set:export"),
        InlineKeyboardButton(text="Отмена", callback_data="nav:settings"),
    )
    return kb.as_markup()


def export_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="Таблица CSV", callback_data="set:export:csv"),
        InlineKeyboardButton(text="Календарь ICS", callback_data="set:export:ics"),
    )
    kb.row(InlineKeyboardButton(text="‹ Настройки", callback_data="nav:settings"))
    return kb.as_markup()


def timezone_kb(current: str = "") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for label, tz in TIMEZONE_PRESETS:
        mark = "✓ " if tz == current else ""
        kb.button(text=f"{mark}{label} {utc_offset_label(tz)}", callback_data=f"set:tzp:{tz}")
    kb.adjust(2)
    kb.row(
        InlineKeyboardButton(text="Другой город", callback_data="set:tz_custom"),
        InlineKeyboardButton(text="‹ Назад", callback_data="nav:settings"),
    )
    return kb.as_markup()


def reminder_hour_kb(
    current_hour: int, current_minute: int = 0, *, back_cb: str = "nav:settings"
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for h in REMINDER_HOUR_PRESETS:
        mark = "✓ " if (h == current_hour and current_minute == 0) else ""
        kb.button(text=f"{mark}{h:02d}:00", callback_data=f"set:hour:{h}")
    kb.adjust(3)
    kb.row(
        InlineKeyboardButton(text="Другое время", callback_data="set:time_custom"),
        InlineKeyboardButton(text="‹ Назад", callback_data=back_cb),
    )
    return kb.as_markup()


def base_currency_kb(current: str, *, expense_page: int | None = None) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    suffix = f":{expense_page}" if expense_page is not None else ""
    for code in ALL_CURRENCIES:
        mark = "✓ " if code == current else ""
        kb.button(text=f"{mark}{code}", callback_data=f"set:curp:{code}{suffix}")
    kb.adjust(4, 4, 3, 2)
    back = f"nav:total:{expense_page}" if expense_page is not None else "nav:settings"
    kb.row(InlineKeyboardButton(text="‹ Назад", callback_data=back))
    return kb.as_markup()
