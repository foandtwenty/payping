from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date
from typing import Any

from payping.dates import (
    MONTHS_NOMINATIVE_RU,
    days_until,
    format_date_ru,
    format_days_left_ru,
    format_remind_days_ru,
    timezone_label,
)
from payping.models import (
    BillingPeriod,
    Space,
    Subscription,
    TotalsReport,
    currency_symbol,
    format_money,
    format_period_label,
)
from payping.parsing import parse_payment_method, parse_period_input
from payping.rates import yearly_equivalent_minor


def esc(text: str) -> str:
    return html.escape(text, quote=False)


def _money_html(amount: int, code: str, *, whole: bool = False) -> str:
    return esc(format_money(amount, code, whole=whole))


def _join_currency_map(by_currency: dict[str, int], *, whole: bool = False) -> str:
    if not by_currency:
        return "0"
    return " + ".join(
        _money_html(val, cur, whole=whole) for cur, val in sorted(by_currency.items())
    )


def _quote(lines: list[str]) -> str:
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def _monthly_equiv_note(sub: Subscription) -> str:
    if not sub.is_recurring or sub.billing_period == BillingPeriod.MONTHLY:
        return ""
    amount = sub.amount_on(sub.next_billing_date)
    monthly = round(yearly_equivalent_minor(amount, sub.billing_period) / 12)
    if monthly <= 0:
        return ""
    return f" <i>(≈ {_money_html(monthly, sub.currency, whole=True)}/мес)</i>"


def format_home_text(
    space: Space,
    subs: list[Subscription],
    today: date,
    bot_name: str,
    *,
    monthly_total: int | None = None,
    month_end_total: int | None = None,
    base_currency: str | None = None,
    approximate: bool = False,
    month_end_approximate: bool = False,
    has_month_end_items: bool = False,
) -> str:
    currency = base_currency or space.base_currency
    context = esc(space.title or "Группа") if space.is_group else "Личные платежи"
    title = f"<b>{esc(bot_name)} · {context}</b>"
    if not subs:
        if space.is_group:
            guide = [
                "Общий трекер подписок и регулярных оплат.",
                "",
                "Как добавить первый платёж:",
                "· кнопкой ниже — в личке без спама в чате",
                "· одной строкой: <code>/add Spotify 7.49$ 18</code>",
            ]
        else:
            guide = [
                "Трекер подписок и регулярных оплат с напоминаниями.",
                "",
                "Как добавить первый платёж:",
                "· одной строкой: <code>ChatGPT 20$ 16</code>",
                "· скриншотом — пришли фото или файл PNG/JPEG",
                "· кнопкой ниже — шаг за шагом",
            ]
        return f"{title}\n\n{_quote(guide)}"

    active = sorted(
        (sub for sub in subs if not sub.is_paused and not sub.is_archived),
        key=lambda sub: (sub.next_billing_date, sub.id),
    )
    lines = [title]

    summary_parts: list[str] = []
    if any(sub.is_recurring for sub in active):
        if monthly_total is None:
            summary_parts.append("В среднем за месяц · курс недоступен")
        else:
            marker = "≈ " if approximate else ""
            summary_parts.append(
                f"В среднем <b>{marker}{_money_html(monthly_total, currency, whole=approximate)}</b>/мес"
            )
    if has_month_end_items and month_end_total is not None:
        rem_marker = "≈ " if month_end_approximate else ""
        summary_parts.append(
            f"до конца мес. <b>{rem_marker}{_money_html(month_end_total, currency, whole=month_end_approximate)}</b>"
        )
    if summary_parts:
        lines.append(" · ".join(summary_parts))

    attention = [
        sub for sub in active if sub.requires_confirmation and sub.next_billing_date < today
    ]
    upcoming = [sub for sub in active if sub not in attention]

    for heading, items, limit in (
        ("Нужно проверить", attention, 2),
        ("Ближайшие платежи", upcoming, 3),
    ):
        if not items:
            continue
        rows: list[str] = []
        for sub in items[:limit]:
            d_left = days_until(sub.next_billing_date, today)
            bullet = "●" if d_left <= 0 else "·"
            label = format_days_left_ru(d_left)
            amount = _money_html(sub.amount_on(sub.next_billing_date), sub.currency)
            date_s = (
                "сегодня"
                if d_left == 0
                else f"{format_date_ru(sub.next_billing_date, today)} <i>({label})</i>"
            )
            rows.append(f"{bullet} <b>{esc(sub.name)}</b> · {amount} · {date_s}")
        if len(items) > len(rows):
            rows.append(f"<i>Ещё {len(items) - len(rows)} в списке</i>")
        lines.extend(["", f"<b>{heading}</b>", _quote(rows)])

    if not active:
        paused_count = sum(1 for sub in subs if sub.is_paused and not sub.is_archived)
        note = (
            f"Активных платежей нет · на паузе: {paused_count}"
            if paused_count
            else "Активных платежей пока нет."
        )
        lines.extend(["", f"<i>{note}</i>"])
    return "\n".join(lines)


def format_list_text(
    subs: list[Subscription],
    space: Space,
    page: int,
    page_size: int,
    *,
    archived: bool = False,
    sort_by: str = "date",
    monthly_total: int | None = None,
    approximate: bool = False,
) -> str:
    title = "Архив" if archived else "Платежи"
    if space.is_group:
        title += f" · {esc(space.title or 'Группа')}"
    pages = max(1, (len(subs) + page_size - 1) // page_size)
    if not subs:
        hint = "Архив пока пуст." if archived else "Здесь появятся твои платежи."
        return f"<b>{title}</b>\n\n<i>{hint}</i>"
    page_label = f"  <i>{min(max(page, 0), pages - 1) + 1}/{pages}</i>" if pages > 1 else ""
    header = f"<b>{title}</b>{page_label}"
    if archived:
        return f"{header}\n<i>В архиве: {len(subs)}</i>"
    active_count = sum(1 for sub in subs if not sub.is_paused)
    paused_count = len(subs) - active_count
    meta_parts = [f"Активных: {active_count}"]
    if paused_count:
        meta_parts.append(f"на паузе: {paused_count}")
    if monthly_total is not None and any(sub.is_recurring and not sub.is_paused for sub in subs):
        marker = "≈ " if approximate else ""
        meta_parts.append(
            f"{marker}{_money_html(monthly_total, space.base_currency, whole=approximate)}/мес"
        )
    if sort_by == "cost":
        meta_parts.append("по цене")
    return f"{header}\n<i>{' · '.join(meta_parts)}</i>"


def format_subscription_card(
    sub: Subscription,
    today: date,
    *,
    space_title: str | None = None,
) -> str:
    status = "в архиве" if sub.is_archived else "на паузе" if sub.is_paused else "активен"
    d_left = days_until(sub.next_billing_date, today)
    period_label = format_period_label(sub.billing_period).lower()

    header = f"<b>{esc(sub.name)}</b>" + (
        f" · <i>{status}</i>" if sub.is_archived or sub.is_paused else ""
    )
    lines = [header]
    if space_title:
        lines.append(f"<i>Чат: {esc(space_title)}</i>")

    amount = _money_html(sub.amount_on(sub.next_billing_date), sub.currency)
    lines.append(f"<b>{amount}</b> · {esc(period_label)}{_monthly_equiv_note(sub)}")

    date_label = "Дата оплаты" if sub.is_archived or sub.is_paused else "Оплата"
    date_row = f"{date_label} · <b>{format_date_ru(sub.next_billing_date, today, full=True)}</b>"
    if not sub.is_paused and not sub.is_archived:
        date_row += f" <i>({format_days_left_ru(d_left)})</i>"
    details = [date_row]
    if sub.is_recurring:
        mode_txt = "ручная оплата" if sub.manual_payment else "автосписание"
        details.append(f"Режим · {mode_txt}")
    details.append(f"Напоминания · {format_remind_days_ru(sub.remind_days)}")

    method = parse_payment_method(sub.payment_method)
    if method:
        details.append(f"Способ оплаты · {esc(method)}")
    elif not sub.is_archived and parse_period_input(sub.payment_method):
        details.append(
            f"В способе оплаты указано «{esc(sub.payment_method)}». Если это период, выбери его ниже."
        )
    elif method is None:
        details.append("Способ оплаты · проверь в настройках платежа")

    if sub.promo_end_date:
        promo_line = f"Промо до · <b>{format_date_ru(sub.promo_end_date, today, full=True)}</b>"
        if sub.promo_after_amount_minor:
            promo_line += f" → {_money_html(sub.promo_after_amount_minor, sub.currency)}"
        details.append(promo_line)
    if sub.note:
        details.append(f"Заметка · {esc(sub.note)}")

    lines.extend(["", _quote(details)])
    return "\n".join(lines)


def format_subscription_menu(sub: Subscription, today: date, section: str = "manage") -> str:
    del section  # Kept for signature compatibility; editing now lives on one flat screen.
    name = esc(sub.name)
    period = esc(format_period_label(sub.billing_period).lower())
    money = _money_html(sub.amount_on(sub.next_billing_date), sub.currency)
    next_payment = format_date_ru(sub.next_billing_date, today)
    rows = [f"<b>{money}</b> · {period} · {next_payment}"]
    meta: list[str] = []
    if sub.is_recurring:
        meta.append("ручная оплата" if sub.manual_payment else "автосписание")
    meta.append(f"напоминания: {format_remind_days_ru(sub.remind_days)}")
    rows.append(" · ".join(meta))
    method = parse_payment_method(sub.payment_method)
    if method:
        rows.append(f"Способ оплаты · {esc(method)}")
    return f"<b>Изменить · {name}</b>\n\n{_quote(rows)}"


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
    period_label = (
        "выбери период"
        if draft.get("needs_period")
        else format_period_label(draft["billing_period"]).lower()
    )

    lines = ["<b>Новый платёж</b>"]
    if draft.get("target_chat_title"):
        lines.append(f"<i>В чат «{esc(draft['target_chat_title'])}»</i>")
    if amount is None and not next_dt and not draft.get("name"):
        return "\n".join(lines)
    lines.append("")

    card_rows = [
        f"Название · <b>{esc(draft.get('name', '—'))}</b>",
        f"Сумма · <b>{money}</b> · {esc(period_label)}",
        f"Оплата · <b>{date_label}</b>",
    ]
    if next_dt or draft["mode"] in {"options", "reminders", "remind_text"}:
        card_rows.append(f"Напоминания · {format_remind_days_ru(draft['remind_days'])}")
    if draft.get("payment_method"):
        card_rows.append(f"Способ оплаты · {esc(draft['payment_method'])}")
    if draft.get("promo_end_date"):
        p_dt = date.fromisoformat(draft["promo_end_date"])
        promo_line = f"Промо до · <b>{format_date_ru(p_dt, today, full=True)}</b>"
        if draft.get("promo_after_amount_minor"):
            promo_line += (
                f" → {_money_html(draft['promo_after_amount_minor'], draft['currency'])}"
            )
        card_rows.append(promo_line)
    if draft.get("note"):
        card_rows.append(f"Заметка · {esc(draft['note'])}")

    lines.append(_quote(card_rows))
    return "\n".join(lines)


def _paginate_sections(
    title: str, intro: list[str], sections: list[tuple[str, list[str]]]
) -> list[str]:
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
                cur = f"{title} · <i>продолжение</i>"
                chunk_rows = [row]
                part_heading = heading
            else:
                if cur:
                    pages.append(cur)
                cur = f"{title} · <i>продолжение</i>"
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
                cur = f"{title} · <i>продолжение</i>\n\n{done_block}"

    if cur:
        pages.append(cur)
    return pages


def format_totals_overview(
    report: TotalsReport,
    space: Space,
    today: date,
    scheduled: list[tuple[date, Subscription]],
    *,
    month_end_total: int | None,
    month_end_approximate: bool,
    paid_this_month: dict[str, int] | None = None,
) -> str:
    month_name = MONTHS_NOMINATIVE_RU[today.month]
    title = (
        f"<b>Расходы · {esc(space.title or 'Группа')} · {month_name}</b>"
        if space.is_group
        else f"<b>Расходы · {month_name}</b>"
    )
    lines = [title]
    if report.monthly_by_currency:
        if report.total_base_monthly is None or report.total_base_yearly is None:
            lines.append(
                f"<i>Курс недоступен для {esc(', '.join(report.unconverted_currencies))}</i>"
            )
        else:
            converted = any(cur != report.base_currency for cur in report.monthly_by_currency)
            marker = "≈ " if converted else ""
            month_s = _money_html(
                report.total_base_monthly, report.base_currency, whole=converted
            )
            year_s = _money_html(report.total_base_yearly, report.base_currency, whole=converted)
            lines.append(f"В среднем <b>{marker}{month_s}</b>/мес · <b>{marker}{year_s}</b>/год")

    if not scheduled:
        lines.extend(["", _quote(["До конца месяца платежей нет."])])
    else:
        if month_end_total is None:
            lines.extend(["", "<b>До конца месяца · курс недоступен</b>"])
        else:
            marker = "≈ " if month_end_approximate else ""
            rem = _money_html(month_end_total, space.base_currency, whole=month_end_approximate)
            lines.extend(["", f"<b>До конца месяца · {marker}{rem}</b>"])
        rows = [
            f"{'●' if due == today else '·'} {format_date_ru(due, today)} · {esc(sub.name)} · "
            f"{_money_html(sub.amount_on(due), sub.currency)}"
            for due, sub in scheduled[:5]
        ]
        if len(scheduled) > 5:
            rows.append(f"<i>И ещё {len(scheduled) - 5}</i>")
        lines.append(_quote(rows))

    if paid_this_month:
        lines.extend(["", f"Оплачено в этом месяце · <b>{_join_currency_map(paid_this_month)}</b>"])
    return "\n".join(lines)


def format_totals_pages(
    report: TotalsReport,
    space: Space,
    *,
    paid_this_month: dict[str, int] | None = None,
) -> list[str]:
    title = (
        f"<b>Расходы · {esc(space.title or 'Группа')}</b>"
        if space.is_group
        else "<b>Расходы · Аналитика</b>"
    )
    if (
        report.active_recurring_count == 0
        and report.once_count == 0
        and report.paused_count == 0
        and not paid_this_month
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
    if paid_this_month:
        sections.append(("Отмечено оплаченным в этом месяце", [_join_currency_map(paid_this_month)]))

    if report.monthly_by_currency:
        rate_note = ""
        if report.total_base_monthly is None or report.total_base_yearly is None:
            cur_lines = [f"Курс недоступен для {esc(', '.join(report.unconverted_currencies))}"]
        else:
            converted = any(cur != report.base_currency for cur in report.monthly_by_currency)
            marker = "≈ " if converted else ""
            month = _money_html(report.total_base_monthly, report.base_currency, whole=converted)
            year = _money_html(report.total_base_yearly, report.base_currency, whole=converted)
            cur_lines = [f"<b>{marker}{month}</b> / мес · <b>{marker}{year}</b> / год"]
            if converted:
                cur_lines.append(
                    f"По валютам · {_join_currency_map(report.monthly_by_currency)} / мес"
                )
            if converted and report.rates_is_fallback:
                rate_note = "Ориентировочный курс"
            elif converted and report.rates_date:
                rate_note = f"Курс от {report.rates_date.strftime('%d.%m.%Y')}"
        if rate_note:
            cur_lines.append(f"<i>{rate_note}</i>")
        sections.append(("В среднем за месяц и год", cur_lines))

    upcoming_lines: list[str] = []
    if report.upcoming_7d.count:
        upcoming_lines.append(
            f"За 7 дней ({report.upcoming_7d.count} шт.) · "
            f"<b>{_join_currency_map(report.upcoming_7d.by_currency)}</b>"
        )
    else:
        upcoming_lines.append("За 7 дней · списаний нет")
    if report.upcoming_30d.count:
        upcoming_lines.append(
            f"За 30 дней ({report.upcoming_30d.count} шт.) · "
            f"<b>{_join_currency_map(report.upcoming_30d.by_currency)}</b>"
        )
    else:
        upcoming_lines.append("За 30 дней · списаний нет")
    sections.append(("Ближайшие списания", upcoming_lines))

    if report.monthly_base_by_payment_method:
        method_lines = []
        for method, amount in report.monthly_base_by_payment_method.items():
            value = "курс недоступен"
            if amount is not None:
                currencies = report.by_payment_method[method]
                converted = any(cur != report.base_currency for cur in currencies)
                marker = "≈ " if converted else ""
                value = f"<b>{marker}{_money_html(amount, report.base_currency, whole=converted)}</b>"
            method_lines.append(f"{esc(method)} · {value}")
        sections.append(("По способам оплаты (в месяц)", method_lines))

    return _paginate_sections(title, intro, sections)


def format_totals_text(report: TotalsReport, space: Space) -> str:
    return format_totals_pages(report, space)[0]


def format_payment_method_card(
    label: str,
    space: Space,
    today: date,
    scheduled: list[tuple[date, Subscription]],
    *,
    total_count: int,
    monthly_total: int | None,
    monthly_approximate: bool,
    month_end_total: int | None,
    month_end_approximate: bool,
) -> str:
    lines = [f"<b>{esc(label)}</b>"]
    meta_parts = [f"Платежей: {total_count}"]
    if monthly_total is not None:
        marker = "≈ " if monthly_approximate else ""
        meta_parts.append(
            f"в среднем {marker}{_money_html(monthly_total, space.base_currency, whole=monthly_approximate)}/мес"
        )
    lines.append(f"<i>{' · '.join(meta_parts)}</i>")

    if not scheduled:
        lines.extend(["", _quote(["До конца месяца списаний нет."])])
    else:
        if month_end_total is None:
            header = "<b>До конца месяца · курс недоступен</b>"
        else:
            marker = "≈ " if month_end_approximate else ""
            total_s = _money_html(
                month_end_total, space.base_currency, whole=month_end_approximate
            )
            header = f"<b>До конца месяца · {marker}{total_s}</b>"
        rows = [
            f"{'●' if due == today else '·'} {format_date_ru(due, today)} · {esc(sub.name)} · "
            f"{_money_html(sub.amount_on(due), sub.currency)}"
            for due, sub in scheduled[:5]
        ]
        if len(scheduled) > 5:
            rows.append(f"<i>И ещё {len(scheduled) - 5}</i>")
        lines.extend(["", header, _quote(rows)])
    return "\n".join(lines)


def format_settings_text(space: Space) -> str:
    title = (
        f"<b>Настройки · {esc(space.title or 'Группа')}</b>"
        if space.is_group
        else "<b>Настройки</b>"
    )
    rows = [
        f"Часовой пояс · <b>{esc(timezone_label(space.timezone))}</b>",
        f"Напоминания · <b>{space.reminder_hour:02d}:{space.reminder_minute:02d}</b>",
        f"Основная валюта · <b>{esc(space.base_currency)} ({esc(currency_symbol(space.base_currency))})</b>",
    ]
    if space.is_group:
        policy_txt = (
            "все участники" if space.group_edit_policy == "all" else "только администраторы"
        )
        rows.append(f"Изменение платежей · <b>{policy_txt}</b>")
        if space.thread_id is not None:
            rows.append(f"Тема уведомлений · <b>привязана (#{space.thread_id})</b>")
    return "\n".join([title, "", _quote(rows)])


def format_help_text(bot_name: str, *, is_group: bool) -> str:
    examples = [
        "<code>ChatGPT 20$ 16</code> — 16-го каждый месяц",
        "<code>Spotify Duo 7.49$ 18.12 | Visa</code> — с картой",
        "<code>Домен 11.84$ 19.11.2027 год</code> — раз в год",
        "<code>Связь МТС 750 25 30д</code> — 25-го, раз в 30 дней",
    ]
    if is_group:
        examples = [line.replace("<code>", "<code>/add ", 1) for line in examples]
    commands = [
        "/add — добавить новый платёж",
        "/list — список всех платежей",
        "/total — прогноз и расходы по картам",
        "/settings — пояс, время, валюта и экспорт",
        "/cancel — отменить текущий ввод",
    ]
    extra = (
        "В группе выбери команду из меню или ответь на сообщение бота."
        if is_group
        else "Пришли скриншот подписки как фото или файл PNG/JPEG, чтобы заполнить карточку. Для общих платежей добавь бота в группу через настройки."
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


def format_reminder_digest(
    items: list[DueReminderItem], today: date, *, include_details: bool = True
) -> str:
    due_today = [i for i in items if i.kind == "billing" and i.days_before == 0]
    due_soon = [i for i in items if i.kind == "billing" and i.days_before > 0]
    promo_items = [i for i in items if i.kind == "promo"]

    lines: list[str] = ["<b>Напоминание об оплате</b>"]

    if due_today:
        rows: list[str] = []
        for item in due_today:
            sub = item.sub
            row = (
                f"● <b>{esc(sub.name)}</b> — "
                f"<b>{_money_html(sub.amount_on(sub.next_billing_date), sub.currency)}</b>"
            )
            method = parse_payment_method(sub.payment_method) if include_details else None
            if method:
                row += f" · {esc(method)}"
            if include_details and sub.note:
                row += f"\n   <i>{esc(sub.note)}</i>"
            rows.append(row)
        lines.extend(["", "<b>Сегодня</b>", _quote(rows)])

    if due_soon:
        rows = []
        for item in sorted(due_soon, key=lambda x: x.days_before):
            sub = item.sub
            when = format_days_left_ru(item.days_before)
            dt_s = format_date_ru(sub.next_billing_date, today)
            row = (
                f"· <b>{esc(sub.name)}</b> — "
                f"<b>{_money_html(sub.amount_on(sub.next_billing_date), sub.currency)}</b> "
                f"<i>({when}, {dt_s})</i>"
            )
            method = parse_payment_method(sub.payment_method) if include_details else None
            if method:
                row += f" · {esc(method)}"
            if include_details and sub.note:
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


def format_snooze_reminder(
    sub: Subscription, today: date, *, include_details: bool = True
) -> str:
    d_left = days_until(sub.next_billing_date, today)
    rows = [
        f"<b>{esc(sub.name)}</b> — <b>{_money_html(sub.amount_on(sub.next_billing_date), sub.currency)}</b>",
        (
            f"Оплата · {format_date_ru(sub.next_billing_date, today, full=True)} "
            f"<i>({format_days_left_ru(d_left)})</i>"
        ),
    ]
    method = parse_payment_method(sub.payment_method) if include_details else None
    if method:
        rows.append(f"Способ оплаты · {esc(method)}")
    if include_details and sub.note:
        rows.append(f"Заметка · {esc(sub.note)}")
    return "\n".join(["<b>Отложенное напоминание</b>", "", _quote(rows)])
