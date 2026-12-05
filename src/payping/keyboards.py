from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from payping.models import (
    PERIOD_LABELS,
    POPULAR_CURRENCIES,
    REMINDER_HOUR_PRESETS,
    TIMEZONE_PRESETS,
    Space,
    Subscription,
    currency_symbol,
    format_money,
)

REMINDER_DAY_CHOICES: tuple[tuple[int, str], ...] = (
    (0, "В день"),
    (1, "За 1 дн."),
    (2, "За 2 дн."),
    (3, "За 3 дн."),
    (7, "За 7 дн."),
    (14, "За 14 дн."),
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
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if space.is_group and bot_username:
        kb.row(
            InlineKeyboardButton(
                text="➕ Добавить платёж",
                url=_group_add_url(bot_username, space, topic),
                style="primary",
            )
        )
    else:
        kb.row(
            InlineKeyboardButton(
                text="➕ Добавить платёж",
                callback_data="add:start",
                style="primary",
            )
        )

    list_label = f"📋 Платежи · {active_count}" if active_count > 0 else "📋 Платежи"
    kb.row(
        InlineKeyboardButton(text=list_label, callback_data="nav:list:0"),
        InlineKeyboardButton(text="📊 Расходы", callback_data="nav:total"),
    )

    if not space.is_group and bot_username:
        kb.row(
            InlineKeyboardButton(
                text="👥 Семейный чат",
                url=f"https://t.me/{bot_username}?startgroup=setup",
            ),
            InlineKeyboardButton(text="⚙️ Настройки", callback_data="nav:settings"),
        )
    else:
        kb.row(
            InlineKeyboardButton(text="⚙️ Настройки", callback_data="nav:settings"),
            InlineKeyboardButton(text="❓ Справка", callback_data="nav:help"),
        )
    return kb.as_markup()


def quick_hint_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="➕ Добавить платёж", callback_data="add:start", style="primary"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"),
    )
    return kb.as_markup()


def group_add_launch_kb(
    space: Space, bot_username: str, topic: int | None = None
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text="➕ Добавить в личке",
            url=_group_add_url(bot_username, space, topic),
            style="primary",
        )
    )
    kb.row(
        InlineKeyboardButton(text="📋 Платежи чата", callback_data="nav:list:0"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"),
    )
    return kb.as_markup()


def period_kb(prefix: str, back_cb: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for period, label in PERIOD_LABELS.items():
        kb.button(text=label, callback_data=f"{prefix}:{period}")
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="← Назад", callback_data=back_cb))
    return kb.as_markup()


def add_card_kb(
    mode: str, field: str | None, period: str, remind_days: list[int]
) -> InlineKeyboardMarkup:
    if mode == "period":
        return period_kb("add:per", "add:show:review")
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
            InlineKeyboardButton(text="Дата", callback_data="add:show:date"),
        )
        kb.row(
            InlineKeyboardButton(text="🔔 Напоминания", callback_data="add:show:reminders"),
            InlineKeyboardButton(text="💳 Карта", callback_data="add:show:method"),
        )
        kb.row(
            InlineKeyboardButton(text="🏷 Промо", callback_data="add:show:promo"),
            InlineKeyboardButton(text="📝 Заметка", callback_data="add:show:note"),
        )
        kb.row(InlineKeyboardButton(text="← К карточке", callback_data="add:show:review"))
        return kb.as_markup()

    if mode == "review":
        if field is None:
            kb.row(InlineKeyboardButton(text="✅ Сохранить", callback_data="add:save", style="success"))
            kb.row(
                InlineKeyboardButton(text=f"🔄 {PERIOD_LABELS[period]}", callback_data="add:show:period"),
                InlineKeyboardButton(text="⚙️ Ещё поля", callback_data="add:show:options"),
            )
            kb.row(InlineKeyboardButton(text="Отмена", callback_data="add:cancel"))
            return kb.as_markup()

        if field == "date":
            kb.row(
                InlineKeyboardButton(text="Сегодня", callback_data="add:date:today"),
                InlineKeyboardButton(text="Завтра", callback_data="add:date:tomorrow"),
                InlineKeyboardButton(text="1-го", callback_data="add:date:d1"),
                InlineKeyboardButton(text="15-го", callback_data="add:date:d15"),
            )
            kb.row(
                InlineKeyboardButton(text="← Сумма", callback_data="add:show:amount"),
                InlineKeyboardButton(text="Отмена", callback_data="add:cancel"),
            )
            return kb.as_markup()

        if field == "amount":
            kb.row(
                InlineKeyboardButton(text="← Название", callback_data="add:show:name"),
                InlineKeyboardButton(text="Отмена", callback_data="add:cancel"),
            )
            return kb.as_markup()

        kb.row(InlineKeyboardButton(text="Отмена", callback_data="add:cancel"))
        return kb.as_markup()

    back = "reminders" if mode == "remind_text" else "review"
    kb.row(InlineKeyboardButton(text="← Назад", callback_data=f"add:show:{back}"))
    return kb.as_markup()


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
        kb.button(text=f"✓ За {custom_day} дн.", callback_data=f"{toggle_prefix}:{custom_day}")
    kb.adjust(3)
    kb.row(
        InlineKeyboardButton(text="✏️ Свой", callback_data=custom_cb),
        InlineKeyboardButton(text="✅ Готово", callback_data=done_cb, style="primary"),
    )
    return kb.as_markup()


def subscriptions_list_kb(
    subs: list[Subscription],
    space: Space,
    page: int,
    page_size: int,
    bot_username: str | None = None,
    topic: int | None = None,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(subs) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    chunk = subs[start : start + page_size]

    kb = InlineKeyboardBuilder()
    for idx, sub in enumerate(chunk, start=start + 1):
        prefix = "⏸ " if sub.is_paused else ""
        short_name = sub.name[:13] + ("…" if len(sub.name) > 13 else "")
        kb.button(
            text=f"{idx}. {prefix}{short_name}",
            callback_data=f"sub:view:{sub.id}",
        )
    kb.adjust(2)

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="◀️", callback_data=f"nav:list:{page - 1}"))
        nav_row.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
        if page + 1 < total_pages:
            nav_row.append(InlineKeyboardButton(text="▶️", callback_data=f"nav:list:{page + 1}"))
        kb.row(*nav_row)

    add_btn = (
        InlineKeyboardButton(
            text="➕ Добавить",
            url=_group_add_url(bot_username, space, topic),
            style="primary",
        )
        if (space.is_group and bot_username)
        else InlineKeyboardButton(text="➕ Добавить", callback_data="add:start", style="primary")
    )
    kb.row(
        add_btn,
        InlineKeyboardButton(text="📊 Расходы", callback_data="nav:total"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"),
    )
    return kb.as_markup()


def subscription_card_kb(sub: Subscription) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if not sub.is_paused:
        kb.row(
            InlineKeyboardButton(
                text="✅ Оплачено",
                callback_data=f"sub:paid:{sub.id}:{sub.next_billing_date.isoformat()}",
                style="success",
            )
        )
    else:
        kb.row(
            InlineKeyboardButton(
                text="▶️ Возобновить",
                callback_data=f"sub:pause:{sub.id}:1",
                style="primary",
            )
        )
    kb.row(
        InlineKeyboardButton(text="✏️ Изменить", callback_data=f"sub:manage:{sub.id}"),
        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"sub:del:{sub.id}"),
    )
    kb.row(
        InlineKeyboardButton(text="← Список", callback_data="nav:list:0"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"),
    )
    return kb.as_markup()


def subscription_manage_kb(sub: Subscription) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="Название", callback_data=f"sub:edit:{sub.id}:name"),
        InlineKeyboardButton(text="Сумма", callback_data=f"sub:edit:{sub.id}:amount"),
        InlineKeyboardButton(text="Дата", callback_data=f"sub:edit:{sub.id}:date"),
    )
    kb.row(
        InlineKeyboardButton(text="🔄 Период", callback_data=f"sub:edit:{sub.id}:period"),
        InlineKeyboardButton(text="🔔 Напоминания", callback_data=f"sub:edit:{sub.id}:remind"),
    )
    kb.row(
        InlineKeyboardButton(text="💳 Карта", callback_data=f"sub:edit:{sub.id}:method"),
        InlineKeyboardButton(text="🏷 Промо", callback_data=f"sub:edit:{sub.id}:promo"),
        InlineKeyboardButton(text="📝 Заметка", callback_data=f"sub:edit:{sub.id}:note"),
    )
    pause_label = "▶️ Возобновить" if sub.is_paused else "⏸ Пауза"
    kb.row(
        InlineKeyboardButton(text=pause_label, callback_data=f"sub:pause:{sub.id}:{int(sub.is_paused)}"),
        InlineKeyboardButton(text="← К платежу", callback_data=f"sub:view:{sub.id}"),
    )
    return kb.as_markup()


def edit_cancel_kb(back_cb: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="← Отмена", callback_data=back_cb))
    return kb.as_markup()


def delete_confirm_kb(sub_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"sub:del_ok:{sub_id}", style="danger"),
        InlineKeyboardButton(text="Отмена", callback_data=f"sub:view:{sub_id}"),
    )
    return kb.as_markup()


def reminder_actions_kb(
    subs: list[Subscription], billing_ids: set[int] | None = None
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if len(subs) == 1:
        sub = subs[0]
        card = InlineKeyboardButton(text="📋 Карточка", callback_data=f"sub:view:{sub.id}")
        if billing_ids is not None and sub.id not in billing_ids:
            kb.row(card)
            return kb.as_markup()
        due = sub.next_billing_date.isoformat()
        kb.row(
            InlineKeyboardButton(
                text="✅ Оплачено",
                callback_data=f"sub:paid_rem:{sub.id}:{due}",
                style="success",
            ),
            card,
        )
        kb.row(
            InlineKeyboardButton(text="⏰ +3 ч", callback_data=f"sub:snz:{sub.id}:3h:{due}"),
            InlineKeyboardButton(text="⏰ Завтра", callback_data=f"sub:snz:{sub.id}:1d:{due}"),
        )
        return kb.as_markup()

    for sub in subs:
        short = sub.name if len(sub.name) <= 14 else sub.name[:13] + "…"
        card = InlineKeyboardButton(text="📋", callback_data=f"sub:view:{sub.id}")
        if billing_ids is not None and sub.id not in billing_ids:
            kb.row(InlineKeyboardButton(text=f"📋 {short}", callback_data=f"sub:view:{sub.id}"))
            continue
        due = sub.next_billing_date.isoformat()
        kb.row(
            InlineKeyboardButton(
                text=f"✅ {short}",
                callback_data=f"sub:paid_rem:{sub.id}:{due}",
                style="success",
            ),
            InlineKeyboardButton(text="⏰ Завтра", callback_data=f"sub:snz:{sub.id}:1d:{due}"),
            card,
        )
    kb.row(InlineKeyboardButton(text="📋 Весь список", callback_data="nav:list:0"))
    return kb.as_markup()


def totals_kb(page: int = 0, pages: int = 1) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page:
            nav.append(InlineKeyboardButton(text="◀️", callback_data=f"nav:total:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton(text="▶️", callback_data=f"nav:total:{page + 1}"))
        kb.row(*nav)
    kb.row(
        InlineKeyboardButton(text="💱 Валюта", callback_data="set:cur"),
        InlineKeyboardButton(text="📋 Платежи", callback_data="nav:list:0"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"),
    )
    return kb.as_markup()


def settings_kb(
    space: Space, bot_username: str | None = None, *, is_forum: bool = False
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🌍 Пояс", callback_data="set:tz"),
        InlineKeyboardButton(text="⏰ Время", callback_data="set:time"),
        InlineKeyboardButton(text="💱 Валюта", callback_data="set:cur"),
    )
    if space.is_group:
        new_policy = "admins" if space.group_edit_policy == "all" else "all"
        label = "🔒 Только админы" if new_policy == "admins" else "👥 Все участники"
        row: list[InlineKeyboardButton] = [
            InlineKeyboardButton(text=label, callback_data=f"set:policy:{new_policy}")
        ]
        if is_forum:
            bound = space.thread_id is not None
            row.append(
                InlineKeyboardButton(
                    text="🧵 Отвязать тему" if bound else "🧵 Эта тема",
                    callback_data="set:topic:off" if bound else "set:topic:on",
                )
            )
        kb.row(*row)
    else:
        row = []
        if bot_username:
            row.append(
                InlineKeyboardButton(
                    text="👥 Семейный чат",
                    url=f"https://t.me/{bot_username}?startgroup=setup",
                )
            )
        row.append(InlineKeyboardButton(text="❓ Справка", callback_data="nav:help"))
        kb.row(*row)
    kb.row(InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"))
    return kb.as_markup()


def timezone_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for label, tz in TIMEZONE_PRESETS:
        kb.button(text=label, callback_data=f"set:tzp:{tz}")
    kb.adjust(2)
    kb.row(
        InlineKeyboardButton(text="✏️ Другой город", callback_data="set:tz_custom"),
        InlineKeyboardButton(text="← Назад", callback_data="nav:settings"),
    )
    return kb.as_markup()


def reminder_hour_kb(current_hour: int, current_minute: int = 0) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for h in REMINDER_HOUR_PRESETS:
        mark = "✓ " if (h == current_hour and current_minute == 0) else ""
        kb.button(text=f"{mark}{h:02d}:00", callback_data=f"set:hour:{h}")
    kb.adjust(3)
    kb.row(
        InlineKeyboardButton(text="✏️ Другое время", callback_data="set:time_custom"),
        InlineKeyboardButton(text="← Назад", callback_data="nav:settings"),
    )
    return kb.as_markup()


def base_currency_kb(current: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for code in POPULAR_CURRENCIES:
        mark = "✓ " if code == current else ""
        sym = currency_symbol(code)
        label = f"{mark}{sym} {code}" if sym != code else f"{mark}{code}"
        kb.button(text=label, callback_data=f"set:curp:{code}")
    kb.adjust(4)
    kb.row(InlineKeyboardButton(text="← Назад", callback_data="nav:settings"))
    return kb.as_markup()


def edit_currency_kb(sub_id: int, amount_minor: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for code in POPULAR_CURRENCIES:
        kb.button(
            text=format_money(amount_minor, code),
            callback_data=f"sub:ecur:{sub_id}:{amount_minor}:{code}",
        )
    kb.adjust(4)
    kb.row(InlineKeyboardButton(text="← Отмена", callback_data=f"sub:view:{sub_id}"))
    return kb.as_markup()
