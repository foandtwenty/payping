from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from payping.models import (
    POPULAR_CURRENCIES,
    SERVICE_PRESETS,
    TIMEZONE_PRESETS,
    BillingPeriod,
    Space,
    Subscription,
    currency_symbol,
    format_money,
)

REMINDER_DAY_CHOICES: tuple[tuple[int, str], ...] = (
    (0, "В день оплаты"),
    (1, "За 1 день"),
    (2, "За 2 дня"),
    (3, "За 3 дня"),
    (7, "За 7 дней"),
    (14, "За 14 дней"),
)


def _group_add_url(username: str, space: Space, topic: int | None) -> str:
    payload = f"add_{space.invite_token}"
    if topic:
        payload += f"_{topic}"
    return f"https://t.me/{username}?start={payload}"


def main_menu_kb(space: Space, bot_username: str | None = None, topic: int | None = None) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if space.is_group and bot_username:
        kb.button(
            text="➕ Добавить платёж",
            url=_group_add_url(bot_username, space, topic),
        )
    else:
        kb.button(text="➕ Добавить платёж", callback_data="add:start")
    kb.button(text="📋 Список", callback_data="nav:list:0")
    kb.button(text="📊 Расходы", callback_data="nav:total")
    kb.button(text="⚙️ Настройки", callback_data="nav:settings")
    kb.adjust(1, 2, 1)
    if not space.is_group and bot_username:
        kb.row(
            InlineKeyboardButton(
                text="👥 Добавить в группу",
                url=f"https://t.me/{bot_username}?startgroup=setup",
            )
        )
    kb.row(InlineKeyboardButton(text="❓ Справка", callback_data="nav:help"))
    return kb.as_markup()


def group_add_launch_kb(space: Space, bot_username: str, topic: int | None = None) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(
        text="➕ Добавить в личке",
        url=_group_add_url(bot_username, space, topic),
    )
    kb.button(text="📋 Список чата", callback_data="nav:list:0")
    kb.adjust(1)
    return kb.as_markup()


def add_presets_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for idx, (label, _val) in enumerate(SERVICE_PRESETS):
        kb.button(text=label, callback_data=f"add:preset:{idx}")
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="❌ Отмена", callback_data="add:cancel"))
    return kb.as_markup()


def add_currency_kb(amount_minor: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for code in POPULAR_CURRENCIES:
        kb.button(text=format_money(amount_minor, code), callback_data=f"add:cur:{code}")
    kb.adjust(2)
    kb.row(
        InlineKeyboardButton(text="← Назад", callback_data="add:back:amount"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="add:cancel"),
    )
    return kb.as_markup()


def add_period_kb(*, prefix: str = "add:per", include_back: bool = True, back_cb: str = "add:back:amount") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="📅 Каждый месяц", callback_data=f"{prefix}:{BillingPeriod.MONTHLY}")
    kb.button(text="📱 Раз в 30 дней", callback_data=f"{prefix}:{BillingPeriod.EVERY_30D}")
    kb.button(text="Раз в 28 дней", callback_data=f"{prefix}:{BillingPeriod.EVERY_28D}")
    kb.button(text="🗓 Раз в год", callback_data=f"{prefix}:{BillingPeriod.YEARLY}")
    kb.button(text="📆 Раз в 3 мес", callback_data=f"{prefix}:{BillingPeriod.QUARTERLY}")
    kb.button(text="🔄 Каждую неделю", callback_data=f"{prefix}:{BillingPeriod.WEEKLY}")
    kb.button(text="1️⃣ Разовый платёж", callback_data=f"{prefix}:{BillingPeriod.ONCE}")
    kb.adjust(2)
    if include_back:
        kb.row(
            InlineKeyboardButton(text="← Назад", callback_data=back_cb),
            InlineKeyboardButton(text="❌ Отмена", callback_data="add:cancel"),
        )
    elif prefix.startswith("sub:eper:"):
        kb.row(InlineKeyboardButton(text="← К платежу", callback_data=f"sub:view:{prefix.split(':')[-1]}"))
    return kb.as_markup()


def add_date_quick_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Сегодня", callback_data="add:date:today")
    kb.button(text="Завтра", callback_data="add:date:tomorrow")
    kb.button(text="1-го числа", callback_data="add:date:d1")
    kb.button(text="15-го числа", callback_data="add:date:d15")
    kb.adjust(2)
    kb.row(
        InlineKeyboardButton(text="← Назад", callback_data="add:back:period"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="add:cancel"),
    )
    return kb.as_markup()


def remind_days_kb(
    selected: list[int],
    *,
    toggle_prefix: str = "add:rem:t",
    custom_cb: str = "add:rem:custom",
    done_cb: str = "add:rem:next",
    back_cb: str | None = "add:back:date",
    cancel_cb: str | None = "add:cancel",
) -> InlineKeyboardMarkup:
    selected_set = set(selected)
    kb = InlineKeyboardBuilder()
    for day, label in REMINDER_DAY_CHOICES:
        mark = "✅ " if day in selected_set else ""
        kb.button(text=f"{mark}{label}", callback_data=f"{toggle_prefix}:{day}")
    # Include any custom selected day outside standard choices
    standard = {d for d, _ in REMINDER_DAY_CHOICES}
    for custom_day in sorted(selected_set - standard, reverse=True):
        kb.button(text=f"✅ За {custom_day} дн.", callback_data=f"{toggle_prefix}:{custom_day}")
    kb.adjust(2)
    kb.row(
        InlineKeyboardButton(text="✏️ Свой интервал", callback_data=custom_cb),
        InlineKeyboardButton(text="✅ Готово", callback_data=done_cb),
    )
    footer: list[InlineKeyboardButton] = []
    if back_cb:
        footer.append(InlineKeyboardButton(text="← Назад", callback_data=back_cb))
    if cancel_cb:
        footer.append(InlineKeyboardButton(text="❌ Отмена", callback_data=cancel_cb))
    if footer:
        kb.row(*footer)
    return kb.as_markup()


def add_confirm_kb(has_method: bool, has_promo: bool, has_note: bool) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="✅ Сохранить платёж", callback_data="add:save"))
    kb.row(
        InlineKeyboardButton(
            text="💳 Изм. карту" if has_method else "💳 Способ оплаты",
            callback_data="add:opt:method",
        ),
        InlineKeyboardButton(
            text="🏷 Изм. промо" if has_promo else "🏷 Промо-цена",
            callback_data="add:opt:promo",
        ),
    )
    kb.row(
        InlineKeyboardButton(
            text="📝 Изм. заметку" if has_note else "📝 Заметка",
            callback_data="add:opt:note",
        ),
        InlineKeyboardButton(text="← Назад", callback_data="add:back:remind"),
    )
    kb.row(InlineKeyboardButton(text="❌ Отмена", callback_data="add:cancel"))
    return kb.as_markup()


def cancel_only_kb(back_cb: str | None = None) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if back_cb:
        kb.button(text="← Назад", callback_data=back_cb)
    kb.button(text="❌ Отмена", callback_data="add:cancel")
    kb.adjust(2)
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
        short_name = sub.name[:22] + ("…" if len(sub.name) > 22 else "")
        kb.row(
            InlineKeyboardButton(
                text=f"{idx}. {prefix}{short_name} · {format_money(sub.amount_minor, sub.currency)}",
                callback_data=f"sub:view:{sub.id}",
            )
        )

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"nav:list:{page - 1}"))
        nav_row.append(
            InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop")
        )
        if page + 1 < total_pages:
            nav_row.append(InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"nav:list:{page + 1}"))
        kb.row(*nav_row)

    add_btn = (
        InlineKeyboardButton(
            text="➕ Добавить",
            url=_group_add_url(bot_username, space, topic),
        )
        if (space.is_group and bot_username)
        else InlineKeyboardButton(text="➕ Добавить", callback_data="add:start")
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
            InlineKeyboardButton(text="✅ Оплачено", callback_data=f"sub:paid:{sub.id}:{sub.next_billing_date.isoformat()}")
        )
    kb.row(
        InlineKeyboardButton(text="💰 Сумма", callback_data=f"sub:edit:{sub.id}:amount"),
        InlineKeyboardButton(text="📅 Дата", callback_data=f"sub:edit:{sub.id}:date"),
        InlineKeyboardButton(text="🔄 Период", callback_data=f"sub:edit:{sub.id}:period"),
    )
    kb.row(
        InlineKeyboardButton(text="🔔 Напоминания", callback_data=f"sub:edit:{sub.id}:remind"),
        InlineKeyboardButton(text="💳 Карта", callback_data=f"sub:edit:{sub.id}:method"),
    )
    kb.row(
        InlineKeyboardButton(text="🏷 Промо", callback_data=f"sub:edit:{sub.id}:promo"),
        InlineKeyboardButton(text="📝 Заметка", callback_data=f"sub:edit:{sub.id}:note"),
    )
    kb.row(InlineKeyboardButton(text="✏️ Название", callback_data=f"sub:edit:{sub.id}:name"))
    pause_label = "▶️ Возобновить" if sub.is_paused else "⏸ Пауза"
    kb.row(
        InlineKeyboardButton(text=pause_label, callback_data=f"sub:pause:{sub.id}:{int(sub.is_paused)}"),
        InlineKeyboardButton(text="🗑 Удалить", callback_data=f"sub:del:{sub.id}"),
    )
    kb.row(InlineKeyboardButton(text="← К списку", callback_data="nav:list:0"))
    return kb.as_markup()


def delete_confirm_kb(sub_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🗑 Да, удалить", callback_data=f"sub:del_ok:{sub_id}")
    kb.button(text="← Отмена", callback_data=f"sub:view:{sub_id}")
    kb.adjust(2)
    return kb.as_markup()


def reminder_actions_kb(subs: list[Subscription], billing_ids: set[int] | None = None) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for sub in subs:
        short = sub.name if len(sub.name) <= 18 else sub.name[:17] + "…"
        label = "Карточка" if len(subs) == 1 else short
        card = InlineKeyboardButton(text=f"📋 {label}", callback_data=f"sub:view:{sub.id}")
        if billing_ids is not None and sub.id not in billing_ids:
            kb.row(card)
            continue
        due = sub.next_billing_date.isoformat()
        kb.row(card, InlineKeyboardButton(text="✅ Оплачено", callback_data=f"sub:paid_rem:{sub.id}:{due}"))
        kb.row(
            InlineKeyboardButton(text="⏰ Через 3 ч", callback_data=f"sub:snz:{sub.id}:3h:{due}"),
            InlineKeyboardButton(text="⏰ Завтра", callback_data=f"sub:snz:{sub.id}:1d:{due}"),
        )
    if len(subs) > 1:
        kb.row(InlineKeyboardButton(text="📋 Весь список", callback_data="nav:list:0"))
    return kb.as_markup()


def totals_kb(page: int = 0, pages: int = 1) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if pages > 1:
        if page:
            kb.button(text="← Назад", callback_data=f"nav:total:{page - 1}")
        kb.button(text=f"{page + 1}/{pages}", callback_data="noop")
        if page + 1 < pages:
            kb.button(text="Дальше →", callback_data=f"nav:total:{page + 1}")
        kb.adjust(3)
    kb.row(
        InlineKeyboardButton(text="💱 Валюта пересчёта", callback_data="set:cur"),
        InlineKeyboardButton(text="📋 Список", callback_data="nav:list:0"),
    )
    kb.row(InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"))
    return kb.as_markup()


def settings_kb(space: Space, bot_username: str | None = None, *, is_forum: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="🌍 Часовой пояс", callback_data="set:tz"),
        InlineKeyboardButton(text="⏰ Время", callback_data="set:time"),
    )
    kb.row(InlineKeyboardButton(text="💱 Основная валюта", callback_data="set:cur"))
    if space.is_group:
        new_policy = "admins" if space.group_edit_policy == "all" else "all"
        label = "🔒 Только админам" if new_policy == "admins" else "👥 Разрешить всем"
        kb.row(InlineKeyboardButton(text=label, callback_data=f"set:policy:{new_policy}"))
        if is_forum:
            bound = space.thread_id is not None
            kb.row(
                InlineKeyboardButton(
                    text="🧵 Отвязать тему" if bound else "🧵 Привязать тему",
                    callback_data="set:topic:off" if bound else "set:topic:on",
                )
            )
    elif bot_username:
        kb.row(
            InlineKeyboardButton(
                text="👥 Добавить в группу",
                url=f"https://t.me/{bot_username}?startgroup=setup",
            )
        )
    kb.row(InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"))
    return kb.as_markup()


def timezone_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for label, tz in TIMEZONE_PRESETS:
        kb.button(text=label, callback_data=f"set:tzp:{tz}")
    kb.adjust(2)
    kb.row(
        InlineKeyboardButton(text="✏️ Свой пояс", callback_data="set:tz_custom"),
        InlineKeyboardButton(text="← Настройки", callback_data="nav:settings"),
    )
    return kb.as_markup()


def reminder_hour_kb(current_hour: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for h in range(24):
        mark = "✅ " if h == current_hour else ""
        kb.button(text=f"{mark}{h:02d}:00", callback_data=f"set:hour:{h}")
    kb.adjust(4)
    kb.row(InlineKeyboardButton(text="← Настройки", callback_data="nav:settings"))
    return kb.as_markup()


def base_currency_kb(current: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for code in POPULAR_CURRENCIES:
        mark = "✅ " if code == current else ""
        kb.button(text=f"{mark}{code} ({currency_symbol(code)})", callback_data=f"set:curp:{code}")
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="← Настройки", callback_data="nav:settings"))
    return kb.as_markup()


def edit_currency_kb(sub_id: int, amount_minor: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for code in POPULAR_CURRENCIES:
        kb.button(text=format_money(amount_minor, code), callback_data=f"sub:ecur:{sub_id}:{code}")
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="❌ Отмена", callback_data=f"sub:view:{sub_id}"))
    return kb.as_markup()
