from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date
from typing import Any

from payping.dates import (
    days_until,
    format_date_ru,
    format_days_left_ru,
    format_remind_days_ru,
    timezone_label,
)
from payping.models import (
    PERIOD_LABELS,
    PERIOD_SHORT_LABELS,
    Space,
    Subscription,
    TotalsReport,
    currency_symbol,
    format_money,
)
from payping.rates import yearly_equivalent_minor


def esc(text: str) -> str:
    return html.escape(text, quote=False)


def _money_html(amount: int, code: str) -> str:
    return esc(format_money(amount, code))


def _join_currency_map(by_currency: dict[str, int]) -> str:
    if not by_currency:
        return "0"
    return " + ".join(_money_html(val, cur) for cur, val in sorted(by_currency.items()))


def format_home_text(
    space: Space,
    subs: list[Subscription],
    today: date,
    bot_name: str,
) -> str:
    active = [s for s in subs if not s.is_paused]
    paused = [s for s in subs if s.is_paused]

    if space.is_group:
        header = f"🔔 <b>{esc(bot_name)}</b> · «{esc(space.title or 'Группа')}»"
    else:
        header = f"🔔 <b>{esc(bot_name)}</b>"

    lines = [header, ""]

    if not active and not paused:
        if space.is_group:
            lines.extend(
                [
                    "Общий трекер подписок и регулярных оплат для этого чата.",
                    "• Напоминаю заранее и в день списания",
                    "• Считаю общие расходы в рублях или любой валюте",
                    "• Переписку не читаю — отвечаю только на команды и кнопки",
                    "",
                    "Добавь первый платёж кнопкой ниже или командой:",
                    "<code>/add Spotify 7.49$ 18</code>",
                ]
            )
        else:
            lines.extend(
                [
                    "Напоминаю об оплате подписок, связи, интернета и любых регулярных платежей — и считаю, сколько уходит в месяц.",
                    "",
                    "<b>Как добавить платёж за 5 секунд:</b>",
                    "Просто напиши прямо сюда одной строкой:",
                    "<code>ChatGPT 20$ 16</code>  или  <code>Связь 750 25</code>",
                    "",
                    "<i>Или нажми «➕ Добавить платёж» — проведу по полям в одной карточке.</i>",
                ]
            )
    else:
        by_cur_yearly: dict[str, int] = {}
        for sub in active:
            if sub.is_recurring:
                by_cur_yearly[sub.currency] = (
                    by_cur_yearly.get(sub.currency, 0)
                    + yearly_equivalent_minor(sub.amount_minor, sub.billing_period)
                )
        if by_cur_yearly:
            by_cur_monthly = {cur: round(val / 12) for cur, val in by_cur_yearly.items()}
            lines.append(f"💸 В месяц: <b>{_join_currency_map(by_cur_monthly)}</b>")
        count_line = f"📌 Активных: <b>{len(active)}</b>"
        if paused:
            count_line += f" · на паузе: {len(paused)}"
        lines.append(count_line)

        if active:
            lines.append("")
            lines.append("<b>Ближайшие оплаты:</b>")
            for sub in active[:3]:
                d_left = days_until(sub.next_billing_date, today)
                badge = "🔴" if d_left <= 0 else ("🟡" if d_left <= 3 else "•")
                lines.append(
                    f"{badge} <b>{esc(sub.name)}</b> — {_money_html(sub.amount_minor, sub.currency)} "
                    f"· {format_date_ru(sub.next_billing_date, today)} "
                    f"<i>({format_days_left_ru(d_left)})</i>"
                )
            if len(active) > 3:
                lines.append(f"<i>…и ещё {len(active) - 3} в списке</i>")

    lines.append("")
    lines.append(
        f"⏰ {space.reminder_hour:02d}:{space.reminder_minute:02d} · "
        f"{esc(timezone_label(space.timezone))}"
    )
    return "\n".join(lines)


def format_list_text(
    subs: list[Subscription],
    today: date,
    space: Space,
    page: int,
    page_size: int,
) -> str:
    title = (
        f"📋 <b>Платежи чата «{esc(space.title or 'Группа')}»</b>"
        if space.is_group
        else f"📋 <b>Мои платежи ({len(subs)})</b>" if subs else "📋 <b>Мои платежи</b>"
    )
    if not subs:
        return (
            f"{title}\n\n"
            "Список пока пуст.\n"
            "Нажми <b>«➕ Добавить»</b> или напиши прямо в чат:\n"
            "<code>ChatGPT 20$ 16</code>"
        )

    total_pages = max(1, (len(subs) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    chunk = subs[start : start + page_size]

    lines = [title]
    if total_pages > 1:
        lines[0] += f" <i>· стр. {page + 1}/{total_pages}</i>"
    lines.append("")

    for idx, sub in enumerate(chunk, start=start + 1):
        money = _money_html(sub.amount_minor, sub.currency)
        period_s = PERIOD_SHORT_LABELS.get(sub.billing_period, sub.billing_period)
        if sub.is_paused:
            lines.append(f"{idx}. ⏸ <b>{esc(sub.name)}</b> — {money}/{esc(period_s)}")
        else:
            d_left = days_until(sub.next_billing_date, today)
            icon = "🔴" if d_left <= 0 else ("🟡" if d_left <= 2 else "•")
            dt_s = format_date_ru(sub.next_billing_date, today)
            extra = f" · {esc(sub.payment_method)}" if sub.payment_method else ""
            lines.append(
                f"{idx}. {icon} <b>{esc(sub.name)}</b> — {money}/{esc(period_s)} "
                f"· {dt_s} <i>({format_days_left_ru(d_left)})</i>{extra}"
            )

    lines.append("")
    lines.append("<i>Выбери платёж кнопкой ниже, чтобы отметить оплату, изменить или удалить.</i>")
    return "\n".join(lines)


def format_subscription_card(
    sub: Subscription,
    today: date,
    *,
    space_title: str | None = None,
) -> str:
    status = "⏸ На паузе" if sub.is_paused else "✅ Активен"
    d_left = days_until(sub.next_billing_date, today)
    period_label = PERIOD_LABELS.get(sub.billing_period, sub.billing_period)

    lines = [f"<b>{esc(sub.name)}</b>  ·  <i>{status}</i>"]
    if space_title:
        lines.append(f"👥 Чат: {esc(space_title)}")
    lines.append("")
    lines.append(f"💰 Сумма: <b>{_money_html(sub.amount_minor, sub.currency)}</b>")
    lines.append(f"🔄 Период: {esc(period_label)}")
    lines.append(
        f"📅 Ближайшая оплата: <b>{format_date_ru(sub.next_billing_date, today, full=True)}</b> "
        f"<i>({format_days_left_ru(d_left)})</i>"
    )
    lines.append(f"🔔 Напоминания: {format_remind_days_ru(sub.remind_days)}")

    if sub.payment_method:
        lines.append(f"💳 Способ оплаты: {esc(sub.payment_method)}")
    if sub.promo_end_date:
        promo_line = f"🏷 Промо-цена до <b>{format_date_ru(sub.promo_end_date, today, full=True)}</b>"
        if sub.promo_after_amount_minor:
            promo_line += (
                f" → потом {_money_html(sub.promo_after_amount_minor, sub.currency)}"
            )
        lines.append(promo_line)
    if sub.note:
        lines.append(f"📝 Заметка: {esc(sub.note)}")
    return "\n".join(lines)


def format_draft_card(draft: dict[str, Any], today: date) -> str:
    next_dt = draft.get("next_billing_date")
    date_label = format_date_ru(date.fromisoformat(next_dt), today) if next_dt else "—"
    amount = draft.get("amount_minor")
    money = _money_html(amount, draft["currency"]) if amount is not None else "—"
    period_label = PERIOD_LABELS[draft["billing_period"]].lower()

    lines = ["<b>Новый платёж</b>"]
    if draft.get("target_chat_title"):
        lines.append(f"В чат «{esc(draft['target_chat_title'])}»")
    lines.extend(
        (
            "",
            f"Название · <b>{esc(draft.get('name', '—'))}</b>",
            f"Сумма · <b>{money}</b> · {period_label}",
            f"Ближайшая оплата · <b>{date_label}</b>",
        )
    )
    if next_dt or draft["mode"] in {"options", "reminders", "remind_text"}:
        lines.append(f"Напоминания · {format_remind_days_ru(draft['remind_days'])}")

    if draft.get("payment_method"):
        lines.append(f"💳 Способ оплаты: {esc(draft['payment_method'])}")
    if draft.get("promo_end_date"):
        p_dt = date.fromisoformat(draft["promo_end_date"])
        promo_line = f"🏷 Промо до: <b>{format_date_ru(p_dt, today, full=True)}</b>"
        if draft.get("promo_after_amount_minor"):
            promo_line += (
                f" → потом {_money_html(draft['promo_after_amount_minor'], draft['currency'])}"
            )
        lines.append(promo_line)
    if draft.get("note"):
        lines.append(f"📝 Заметка: {esc(draft['note'])}")

    return "\n".join(lines)


def format_totals_pages(report: TotalsReport, space: Space) -> list[str]:
    title = (
        f"📊 <b>Расходы чата «{esc(space.title or 'Группа')}»</b>"
        if space.is_group
        else "📊 <b>Сводка расходов</b>"
    )
    if (
        report.active_recurring_count == 0
        and report.once_count == 0
        and report.paused_count == 0
    ):
        return [f"{title}\n\nПока нечего считать — добавь первый платёж через /add."]

    lines = [title, ""]
    lines.append(
        f"Активных регулярных: <b>{report.active_recurring_count}</b>"
        + (f" · разовых: {report.once_count}" if report.once_count else "")
        + (f" · на паузе: {report.paused_count}" if report.paused_count else "")
    )

    if report.monthly_by_currency:
        lines.append("")
        lines.append("<b>По валютам (в среднем в месяц / за год):</b>")
        for cur, m_val in report.monthly_by_currency.items():
            y_val = report.yearly_by_currency.get(cur, m_val * 12)
            lines.append(
                f"• <b>{_money_html(m_val, cur)}</b> / мес  "
                f"<i>({_money_html(y_val, cur)} / год)</i>"
            )

        if report.total_base_monthly is not None and report.total_base_yearly is not None:
            single_same = (
                len(report.monthly_by_currency) == 1
                and report.base_currency in report.monthly_by_currency
            )
            if not single_same:
                lines.append("")
                rate_note = ""
                if report.rates_is_fallback:
                    rate_note = " <i>(ориентировочный офлайн-курс)</i>"
                elif report.rates_date:
                    rate_note = f" <i>(курсы получены {report.rates_date.strftime('%d.%m.%Y')})</i>"
                lines.append(
                    f"💱 <b>Всего в {esc(report.base_currency)} ({esc(currency_symbol(report.base_currency))}):</b>\n"
                    f"≈ <b>{_money_html(report.total_base_monthly, report.base_currency)}</b> / мес  ·  "
                    f"≈ <b>{_money_html(report.total_base_yearly, report.base_currency)}</b> / год"
                    f"{rate_note}"
                )
        elif report.unconverted_currencies:
            lines.append("")
            lines.append(
                f"<i>Не удалось пересчитать в {esc(report.base_currency)}: "
                f"{esc(', '.join(report.unconverted_currencies))}</i>"
            )

    lines.append("")
    lines.append("<b>Ближайшие списания:</b>")
    if report.upcoming_7d.count:
        lines.append(
            f"• За 7 дней ({report.upcoming_7d.count} шт.): "
            f"<b>{_join_currency_map(report.upcoming_7d.by_currency)}</b>"
        )
    else:
        lines.append("• За 7 дней: списаний нет 🎉")
    if report.upcoming_30d.count:
        lines.append(
            f"• За 30 дней ({report.upcoming_30d.count} шт.): "
            f"<b>{_join_currency_map(report.upcoming_30d.by_currency)}</b>"
        )
    else:
        lines.append("• За 30 дней: списаний нет")

    if report.by_payment_method:
        lines.append("")
        lines.append("<b>По способам оплаты (в мес.):</b>")
        for method, cur_map in report.by_payment_method.items():
            lines.append(f"• {esc(method)}: <b>{_join_currency_map(cur_map)}</b>")

    pages: list[str] = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if current and len(candidate.encode("utf-16-le")) > 8192:
            pages.append(current)
            current = f"{title} · продолжение\n\n{line}"
        else:
            current = candidate
    pages.append(current)
    return pages


def format_totals_text(report: TotalsReport, space: Space) -> str:
    return format_totals_pages(report, space)[0]


def format_settings_text(space: Space) -> str:
    title = (
        f"⚙️ <b>Настройки чата «{esc(space.title or 'Группа')}»</b>"
        if space.is_group
        else "⚙️ <b>Настройки</b>"
    )
    lines = [
        title,
        "",
        f"🌍 Часовой пояс: <b>{esc(timezone_label(space.timezone))}</b>",
        f"⏰ Время напоминаний: <b>{space.reminder_hour:02d}:{space.reminder_minute:02d}</b>",
        f"💱 Основная валюта: <b>{esc(space.base_currency)} ({esc(currency_symbol(space.base_currency))})</b>",
    ]
    if space.is_group:
        policy_txt = (
            "все участники чата"
            if space.group_edit_policy == "all"
            else "только администраторы"
        )
        lines.append(f"👥 Кто может менять платежи: <b>{policy_txt}</b>")
        if space.thread_id is not None:
            lines.append(f"🧵 Тема для напоминаний: <b>привязана (#{space.thread_id})</b>")
    return "\n".join(lines)


def format_help_text(bot_name: str, *, is_group: bool) -> str:
    lines = [
        f"❓ <b>Как пользоваться {esc(bot_name)}</b>",
        "",
        "<b>Команды:</b>",
        "• /add — открыть карточку добавления платежа",
        "• /list — список всех платежей (просмотр, правка, удаление)",
        "• /total — подсчёт общих расходов по валютам и картам",
        "• /settings — часовой пояс, время напоминаний, валюта",
        "• /cancel — отменить текущий ввод",
        "",
        "<b>Быстрое добавление одной строкой:</b>",
        "• <code>/add ChatGPT 20$ 16</code>",
        "• <code>/add Spotify Duo 7.49$ 18.12 Основная карта</code>",
        "• <code>/add Домен 11.84$ 19.11.2027 год</code>",
        "• <code>/add Связь МТС 750 25 30д</code>",
    ]
    if is_group:
        lines.extend(
            [
                "",
                "<b>О приватности в группах:</b>",
                (
                    "Чтобы бот получил команду в группе, выбери её в меню команд. "
                    "Когда бот попросит ввести текст, ответь прямо на его сообщение."
                ),
            ]
        )
    else:
        lines.extend(
            [
                "",
                "<b>Семейный или общий чат:</b>",
                (
                    "Добавь бота в любую группу через кнопку в меню — у чата будет свой общий список "
                    "платежей и напоминания для всех участников."
                ),
            ]
        )
    return "\n".join(lines)


@dataclass(slots=True)
class DueReminderItem:
    sub: Subscription
    days_before: int
    kind: str  # "billing" | "promo"


def format_reminder_digest(items: list[DueReminderItem], today: date) -> str:
    due_today = [i for i in items if i.kind == "billing" and i.days_before == 0]
    due_soon = [i for i in items if i.kind == "billing" and i.days_before > 0]
    promo_items = [i for i in items if i.kind == "promo"]

    lines: list[str] = ["🔔 <b>Напоминание об оплате</b>"]

    if due_today:
        lines.append("")
        lines.append("🔴 <b>Сегодня:</b>")
        for item in due_today:
            sub = item.sub
            line = f"• <b>{esc(sub.name)}</b> — <b>{_money_html(sub.amount_minor, sub.currency)}</b>"
            if sub.payment_method:
                line += f" · {esc(sub.payment_method)}"
            lines.append(line)
            if sub.note:
                lines.append(f"   <i>{esc(sub.note)}</i>")

    if due_soon:
        lines.append("")
        lines.append("🟡 <b>Скоро списание:</b>")
        for item in sorted(due_soon, key=lambda x: x.days_before):
            sub = item.sub
            when = format_days_left_ru(item.days_before)
            dt_s = format_date_ru(sub.next_billing_date, today)
            line = (
                f"• <b>{esc(sub.name)}</b> — <b>{_money_html(sub.amount_minor, sub.currency)}</b> "
                f"({when}, {dt_s})"
            )
            if sub.payment_method:
                line += f" · {esc(sub.payment_method)}"
            lines.append(line)
            if sub.note:
                lines.append(f"   <i>{esc(sub.note)}</i>")

    if promo_items:
        lines.append("")
        lines.append("🏷 <b>Заканчивается промо-цена:</b>")
        for item in promo_items:
            sub = item.sub
            when = format_days_left_ru(item.days_before)
            dt_s = format_date_ru(sub.promo_end_date, today) if sub.promo_end_date else ""
            after_txt = (
                f" → станет <b>{_money_html(sub.promo_after_amount_minor, sub.currency)}</b>"
                if sub.promo_after_amount_minor
                else ""
            )
            lines.append(
                f"• <b>{esc(sub.name)}</b> ({when}, {dt_s}): "
                f"сейчас {_money_html(sub.amount_minor, sub.currency)}{after_txt}"
            )

    return "\n".join(lines)


def format_snooze_reminder(sub: Subscription, today: date) -> str:
    d_left = days_until(sub.next_billing_date, today)
    lines = [
        "⏰ <b>Отложенное напоминание</b>",
        "",
        f"• <b>{esc(sub.name)}</b> — <b>{_money_html(sub.amount_minor, sub.currency)}</b>",
        (
            f"📅 Оплата: {format_date_ru(sub.next_billing_date, today, full=True)} "
            f"<i>({format_days_left_ru(d_left)})</i>"
        ),
    ]
    if sub.payment_method:
        lines.append(f"💳 Способ оплаты: {esc(sub.payment_method)}")
    if sub.note:
        lines.append(f"📝 {esc(sub.note)}")
    return "\n".join(lines)
