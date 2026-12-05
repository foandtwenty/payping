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


def _quote(lines: list[str]) -> str:
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def format_home_text(
    space: Space,
    subs: list[Subscription],
    today: date,
    bot_name: str,
) -> str:
    active = [s for s in subs if not s.is_paused]
    paused = [s for s in subs if s.is_paused]

    if space.is_group:
        header = f"<b>{esc(bot_name)}</b>  ·  {esc(space.title or 'Группа')}"
        subtitle = "<i>Общий трекер подписок и регулярных оплат</i>"
    else:
        header = f"<b>{esc(bot_name)}</b>"
        subtitle = "<i>Трекер подписок и регулярных оплат</i>"

    lines = [header, subtitle, ""]

    if not active and not paused:
        if space.is_group:
            lines.append(
                _quote(
                    [
                        "Напомню заранее и в день списания.",
                        "Посчитаю общие расходы чата в рублях.",
                        "Переписку не читаю — только команды и кнопки.",
                    ]
                )
            )
            lines.extend(
                [
                    "",
                    "Добавь первый платёж кнопкой ниже или командой:",
                    "<code>/add Spotify 7.49$ 18</code>",
                ]
            )
        else:
            lines.append(
                _quote(
                    [
                        "Напомню заранее и в день списания.",
                        "Посчитаю расходы по валютам и в рублях.",
                        "Работает в личке и в семейных чатах.",
                    ]
                )
            )
            lines.extend(
                [
                    "",
                    "Просто напиши платёж сюда одной строкой:",
                    "<code>ChatGPT 20$ 16</code>  ·  <code>Связь 750 25</code>",
                ]
            )
    else:
        summary_lines: list[str] = []
        by_cur_yearly: dict[str, int] = {}
        for sub in active:
            if sub.is_recurring:
                by_cur_yearly[sub.currency] = (
                    by_cur_yearly.get(sub.currency, 0)
                    + yearly_equivalent_minor(sub.amount_minor, sub.billing_period)
                )
        if by_cur_yearly:
            by_cur_monthly = {cur: round(val / 12) for cur, val in by_cur_yearly.items()}
            summary_lines.append(f"В месяц  ·  <b>{_join_currency_map(by_cur_monthly)}</b>")
        count_txt = f"Активных  ·  <b>{len(active)}</b>"
        if paused:
            count_txt += f"  ·  на паузе {len(paused)}"
        summary_lines.append(count_txt)
        summary_lines.append(
            f"Напоминания  ·  <b>{space.reminder_hour:02d}:{space.reminder_minute:02d}</b> "
            f"({esc(timezone_label(space.timezone))})"
        )
        lines.append(_quote(summary_lines))

        if active:
            lines.append("")
            lines.append("<b>Ближайшие списания</b>")
            upcoming_lines: list[str] = []
            for sub in active[:3]:
                d_left = days_until(sub.next_billing_date, today)
                marker = "●" if d_left <= 0 else "·"
                upcoming_lines.append(
                    f"{marker} <b>{esc(sub.name)}</b> — {_money_html(sub.amount_minor, sub.currency)} "
                    f"· {format_date_ru(sub.next_billing_date, today)} "
                    f"<i>({format_days_left_ru(d_left)})</i>"
                )
            if len(active) > 3:
                upcoming_lines.append(f"<i>и ещё {len(active) - 3} в списке</i>")
            lines.append(_quote(upcoming_lines))

    return "\n".join(lines)


def format_list_text(
    subs: list[Subscription],
    today: date,
    space: Space,
    page: int,
    page_size: int,
) -> str:
    title = (
        f"<b>Платежи · {esc(space.title or 'Группа')}</b>"
        if space.is_group
        else f"<b>Мои платежи · {len(subs)}</b>" if subs else "<b>Мои платежи</b>"
    )
    if not subs:
        return (
            f"{title}\n"
            "<i>Список пока пуст</i>\n\n"
            "Нажми «+ Добавить» или напиши прямо сюда:\n"
            "<code>ChatGPT 20$ 16</code>  ·  <code>Связь 750 25</code>"
        )

    total_pages = max(1, (len(subs) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    chunk = subs[start : start + page_size]

    header = title
    if total_pages > 1:
        header += f"  <i>({page + 1}/{total_pages})</i>"

    rows: list[str] = []
    for idx, sub in enumerate(chunk, start=start + 1):
        money = _money_html(sub.amount_minor, sub.currency)
        period_s = PERIOD_SHORT_LABELS.get(sub.billing_period, sub.billing_period)
        if sub.is_paused:
            rows.append(f"{idx}. ○ <b>{esc(sub.name)}</b> — {money}/{esc(period_s)} <i>(пауза)</i>")
        else:
            d_left = days_until(sub.next_billing_date, today)
            dt_s = format_date_ru(sub.next_billing_date, today)
            extra = f" · {esc(sub.payment_method)}" if sub.payment_method else ""
            rows.append(
                f"{idx}. <b>{esc(sub.name)}</b> — {money}/{esc(period_s)} "
                f"· {dt_s} <i>({format_days_left_ru(d_left)})</i>{extra}"
            )

    return "\n".join(
        [
            header,
            "<i>Выбери платёж ниже, чтобы открыть или изменить</i>",
            "",
            _quote(rows),
        ]
    )


def format_subscription_card(
    sub: Subscription,
    today: date,
    *,
    space_title: str | None = None,
) -> str:
    status = "на паузе" if sub.is_paused else "активен"
    d_left = days_until(sub.next_billing_date, today)
    period_label = PERIOD_LABELS.get(sub.billing_period, sub.billing_period).lower()

    header = f"<b>{esc(sub.name)}</b>  ·  <i>{status}</i>"
    lines = [header]
    if space_title:
        lines.append(f"<i>Чат: {esc(space_title)}</i>")
    lines.append("")

    details = [
        f"Сумма  ·  <b>{_money_html(sub.amount_minor, sub.currency)}</b> · {esc(period_label)}",
        (
            f"Оплата  ·  <b>{format_date_ru(sub.next_billing_date, today, full=True)}</b> "
            f"<i>({format_days_left_ru(d_left)})</i>"
        ),
        f"Напоминания  ·  {format_remind_days_ru(sub.remind_days)}",
    ]
    if sub.payment_method:
        details.append(f"Способ оплаты  ·  {esc(sub.payment_method)}")
    if sub.promo_end_date:
        promo_line = f"Промо до  ·  <b>{format_date_ru(sub.promo_end_date, today, full=True)}</b>"
        if sub.promo_after_amount_minor:
            promo_line += f" → {_money_html(sub.promo_after_amount_minor, sub.currency)}"
        details.append(promo_line)
    if sub.note:
        details.append(f"Заметка  ·  {esc(sub.note)}")

    lines.append(_quote(details))
    return "\n".join(lines)


def format_draft_card(draft: dict[str, Any], today: date) -> str:
    next_dt = draft.get("next_billing_date")
    if next_dt:
        parsed_dt = date.fromisoformat(next_dt)
        d_left = days_until(parsed_dt, today)
        date_label = f"{format_date_ru(parsed_dt, today)} ({format_days_left_ru(d_left)})"
    else:
        date_label = "—"
    amount = draft.get("amount_minor")
    money = _money_html(amount, draft["currency"]) if amount is not None else "—"
    period_label = PERIOD_LABELS[draft["billing_period"]].lower()

    lines = ["<b>Новый платёж</b>"]
    if draft.get("target_chat_title"):
        lines.append(f"<i>В чат «{esc(draft['target_chat_title'])}»</i>")
    lines.append("")

    card_rows = [
        f"Название  ·  <b>{esc(draft.get('name', '—'))}</b>",
        f"Сумма  ·  <b>{money}</b> · {esc(period_label)}",
        f"Оплата  ·  <b>{date_label}</b>",
    ]
    if next_dt or draft["mode"] in {"options", "reminders", "remind_text"}:
        card_rows.append(f"Напоминания  ·  {format_remind_days_ru(draft['remind_days'])}")
    if draft.get("payment_method"):
        card_rows.append(f"Способ оплаты  ·  {esc(draft['payment_method'])}")
    if draft.get("promo_end_date"):
        p_dt = date.fromisoformat(draft["promo_end_date"])
        promo_line = f"Промо до  ·  <b>{format_date_ru(p_dt, today, full=True)}</b>"
        if draft.get("promo_after_amount_minor"):
            promo_line += f" → {_money_html(draft['promo_after_amount_minor'], draft['currency'])}"
        card_rows.append(promo_line)
    if draft.get("note"):
        card_rows.append(f"Заметка  ·  {esc(draft['note'])}")

    lines.append(_quote(card_rows))
    return "\n".join(lines)


def _paginate_sections(title: str, intro: list[str], sections: list[tuple[str, list[str]]]) -> list[str]:
    """Paginate structured sections without ever leaving an unclosed <blockquote>."""
    pages: list[str] = []
    cur = "\n".join(intro)

    def _fits(base: str, addition: str) -> bool:
        candidate = f"{base}\n\n{addition}" if base else addition
        return len(candidate.encode("utf-16-le")) <= 8192

    for heading, body_lines in sections:
        block = f"<b>{heading}</b>\n{_quote(body_lines)}" if heading else _quote(body_lines)
        if _fits(cur, block):
            cur = f"{cur}\n\n{block}" if cur else block
            continue
        # Section doesn't fit as a whole — split its rows cleanly into balanced quote chunks.
        chunk_rows: list[str] = []
        part_heading = heading
        for row in body_lines:
            test_rows = [*chunk_rows, row]
            test_block = (
                f"<b>{part_heading}</b>\n{_quote(test_rows)}"
                if part_heading
                else _quote(test_rows)
            )
            if _fits(cur, test_block):
                chunk_rows = test_rows
                continue
            if chunk_rows:
                done_block = (
                    f"<b>{part_heading}</b>\n{_quote(chunk_rows)}"
                    if part_heading
                    else _quote(chunk_rows)
                )
                cur = f"{cur}\n\n{done_block}" if cur else done_block
                pages.append(cur)
                cur = f"{title}  <i>· продолжение</i>"
                chunk_rows = [row]
                part_heading = heading
            else:
                if cur:
                    pages.append(cur)
                cur = f"{title}  <i>· продолжение</i>"
                chunk_rows = [row]
                part_heading = heading
        if chunk_rows:
            done_block = (
                f"<b>{part_heading}</b>\n{_quote(chunk_rows)}"
                if part_heading
                else _quote(chunk_rows)
            )
            if _fits(cur, done_block):
                cur = f"{cur}\n\n{done_block}" if cur else done_block
            else:
                if cur:
                    pages.append(cur)
                cur = f"{title}  <i>· продолжение</i>\n\n{done_block}"

    if cur:
        pages.append(cur)
    return pages


def format_totals_pages(report: TotalsReport, space: Space) -> list[str]:
    title = (
        f"<b>Сводка расходов · {esc(space.title or 'Группа')}</b>"
        if space.is_group
        else "<b>Сводка расходов</b>"
    )
    if (
        report.active_recurring_count == 0
        and report.once_count == 0
        and report.paused_count == 0
    ):
        return [
            (
                f"{title}\n<i>Пока нечего считать — добавь первый платёж</i>\n\n"
                "Просто напиши в чат: <code>ChatGPT 20$ 16</code>"
            )
        ]

    meta = (
        f"<i>Активных: {report.active_recurring_count}"
        + (f" · разовых: {report.once_count}" if report.once_count else "")
        + (f" · на паузе: {report.paused_count}" if report.paused_count else "")
        + "</i>"
    )
    intro = [title, meta]
    sections: list[tuple[str, list[str]]] = []

    if report.monthly_by_currency:
        cur_lines: list[str] = []
        for cur, m_val in report.monthly_by_currency.items():
            y_val = report.yearly_by_currency.get(cur, m_val * 12)
            cur_lines.append(
                f"<b>{_money_html(m_val, cur)}</b> / мес  ·  <i>{_money_html(y_val, cur)} / год</i>"
            )
        if report.total_base_monthly is not None and report.total_base_yearly is not None:
            single_same = (
                len(report.monthly_by_currency) == 1
                and report.base_currency in report.monthly_by_currency
            )
            if not single_same:
                rate_note = ""
                if report.rates_is_fallback:
                    rate_note = " · ориентировочный курс"
                elif report.rates_date:
                    rate_note = f" · курс от {report.rates_date.strftime('%d.%m.%Y')}"
                cur_lines.append("")
                cur_lines.append(
                    f"Всего в {esc(report.base_currency)} ({esc(currency_symbol(report.base_currency))})\n"
                    f"<b>≈ {_money_html(report.total_base_monthly, report.base_currency)}</b> / мес  ·  "
                    f"<b>≈ {_money_html(report.total_base_yearly, report.base_currency)}</b> / год"
                )
                if rate_note:
                    cur_lines.append(f"<i>{rate_note.lstrip(' ·')}</i>")
        elif report.unconverted_currencies:
            cur_lines.append("")
            cur_lines.append(
                f"<i>Без пересчёта в {esc(report.base_currency)}: "
                f"{esc(', '.join(report.unconverted_currencies))}</i>"
            )
        sections.append(("По валютам", cur_lines))

    upcoming_lines: list[str] = []
    if report.upcoming_7d.count:
        upcoming_lines.append(
            f"За 7 дней ({report.upcoming_7d.count} шт.)  ·  "
            f"<b>{_join_currency_map(report.upcoming_7d.by_currency)}</b>"
        )
    else:
        upcoming_lines.append("За 7 дней  ·  списаний нет")
    if report.upcoming_30d.count:
        upcoming_lines.append(
            f"За 30 дней ({report.upcoming_30d.count} шт.)  ·  "
            f"<b>{_join_currency_map(report.upcoming_30d.by_currency)}</b>"
        )
    else:
        upcoming_lines.append("За 30 дней  ·  списаний нет")
    sections.append(("Ближайшие списания", upcoming_lines))

    if report.by_payment_method:
        method_lines = [
            f"{esc(method)}  ·  <b>{_join_currency_map(cur_map)}</b>"
            for method, cur_map in report.by_payment_method.items()
        ]
        sections.append(("По способам оплаты (в мес.)", method_lines))

    return _paginate_sections(title, intro, sections)


def format_totals_text(report: TotalsReport, space: Space) -> str:
    return format_totals_pages(report, space)[0]


def format_settings_text(space: Space) -> str:
    title = (
        f"<b>Настройки · {esc(space.title or 'Группа')}</b>"
        if space.is_group
        else "<b>Настройки</b>"
    )
    rows = [
        f"Часовой пояс  ·  <b>{esc(timezone_label(space.timezone))}</b>",
        f"Напоминания  ·  <b>{space.reminder_hour:02d}:{space.reminder_minute:02d}</b>",
        f"Основная валюта  ·  <b>{esc(space.base_currency)} ({esc(currency_symbol(space.base_currency))})</b>",
    ]
    if space.is_group:
        policy_txt = (
            "все участники"
            if space.group_edit_policy == "all"
            else "только администраторы"
        )
        rows.append(f"Изменение платежей  ·  <b>{policy_txt}</b>")
        if space.thread_id is not None:
            rows.append(f"Тема уведомлений  ·  <b>привязана (#{space.thread_id})</b>")
    return "\n".join(
        [
            title,
            "<i>Параметры уведомлений и валюты этого чата</i>",
            "",
            _quote(rows),
        ]
    )


def format_help_text(bot_name: str, *, is_group: bool) -> str:
    examples = [
        "<code>ChatGPT 20$ 16</code>",
        "<code>Spotify Duo 7.49$ 18.12 Основная карта</code>",
        "<code>Домен 11.84$ 19.11.2027 год</code>",
        "<code>Связь МТС 750 25 30д</code>",
    ]
    if is_group:
        examples = [line.replace("<code>", "<code>/add ", 1) for line in examples]
    commands = [
        "/add — добавить новый платёж",
        "/list — список всех платежей",
        "/total — сводка расходов в рублях и по картам",
        "/settings — пояс, время напоминаний и валюта",
        "/cancel — отменить текущий ввод",
    ]
    extra = (
        "В группах бот не читает переписку — выбирай команды из меню или нажимай кнопки."
        if is_group
        else "Чтобы вести общие платежи с семьёй, добавь бота в групповой чат кнопкой в меню."
    )
    return "\n".join(
        [
            f"<b>Справка · {esc(bot_name)}</b>",
            "<i>Быстрые команды и формат ввода одной строкой</i>",
            "",
            "<b>Ввод одной строкой</b>",
            _quote(examples),
            "",
            "<b>Команды</b>",
            _quote(commands),
            "",
            f"<i>{extra}</i>",
        ]
    )


@dataclass(slots=True)
class DueReminderItem:
    sub: Subscription
    days_before: int
    kind: str  # "billing" | "promo"


def format_reminder_digest(items: list[DueReminderItem], today: date) -> str:
    due_today = [i for i in items if i.kind == "billing" and i.days_before == 0]
    due_soon = [i for i in items if i.kind == "billing" and i.days_before > 0]
    promo_items = [i for i in items if i.kind == "promo"]

    lines: list[str] = ["<b>Напоминание об оплате</b>"]

    if due_today:
        rows: list[str] = []
        for item in due_today:
            sub = item.sub
            row = f"● <b>{esc(sub.name)}</b> — <b>{_money_html(sub.amount_minor, sub.currency)}</b>"
            if sub.payment_method:
                row += f" · {esc(sub.payment_method)}"
            if sub.note:
                row += f"\n   <i>{esc(sub.note)}</i>"
            rows.append(row)
        lines.extend(["", "<b>Сегодня:</b>", _quote(rows)])

    if due_soon:
        rows = []
        for item in sorted(due_soon, key=lambda x: x.days_before):
            sub = item.sub
            when = format_days_left_ru(item.days_before)
            dt_s = format_date_ru(sub.next_billing_date, today)
            row = (
                f"· <b>{esc(sub.name)}</b> — <b>{_money_html(sub.amount_minor, sub.currency)}</b> "
                f"<i>({when}, {dt_s})</i>"
            )
            if sub.payment_method:
                row += f" · {esc(sub.payment_method)}"
            if sub.note:
                row += f"\n   <i>{esc(sub.note)}</i>"
            rows.append(row)
        lines.extend(["", "<b>Скоро списание</b>", _quote(rows)])

    if promo_items:
        rows = []
        for item in promo_items:
            sub = item.sub
            when = format_days_left_ru(item.days_before)
            dt_s = format_date_ru(sub.promo_end_date, today) if sub.promo_end_date else ""
            after_txt = (
                f" → <b>{_money_html(sub.promo_after_amount_minor, sub.currency)}</b>"
                if sub.promo_after_amount_minor
                else ""
            )
            rows.append(
                f"· <b>{esc(sub.name)}</b> <i>({when}, {dt_s})</i>: "
                f"{_money_html(sub.amount_minor, sub.currency)}{after_txt}"
            )
        lines.extend(["", "<b>Заканчивается промо-цена</b>", _quote(rows)])

    return "\n".join(lines)


def format_snooze_reminder(sub: Subscription, today: date) -> str:
    d_left = days_until(sub.next_billing_date, today)
    rows = [
        f"<b>{esc(sub.name)}</b> — <b>{_money_html(sub.amount_minor, sub.currency)}</b>",
        (
            f"Оплата  ·  {format_date_ru(sub.next_billing_date, today, full=True)} "
            f"<i>({format_days_left_ru(d_left)})</i>"
        ),
    ]
    if sub.payment_method:
        rows.append(f"Способ оплаты  ·  {esc(sub.payment_method)}")
    if sub.note:
        rows.append(f"Заметка  ·  {esc(sub.note)}")
    return "\n".join(["<b>Отложенное напоминание</b>", "", _quote(rows)])
