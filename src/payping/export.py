"""Zero-dependency CSV and iCalendar (.ics) export for PayPing subscriptions."""

from __future__ import annotations

import csv
from datetime import UTC, date, datetime, time, timedelta
from io import StringIO

from payping.dates import (
    advance_billing_date,
    clamp_day,
    format_date_ru,
    format_remind_days_ru,
    roll_forward_to_date,
)
from payping.models import Subscription, format_money, format_period_label, period_spec


def _csv_text(value: str) -> str:
    # Keep formula-like input as text when the exported file is opened as a spreadsheet.
    if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(
        ("=", "+", "-", "@", "＝", "＋", "－", "＠")
    ):
        return "'" + value
    return value


def _ics_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\r", "\\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _rrule(spec: tuple[int, str], start: date, anchor_day: int) -> str:
    count, unit = spec
    freq = {"days": "DAILY", "weeks": "WEEKLY", "months": "MONTHLY", "years": "YEARLY"}[unit]
    parts = [f"FREQ={freq}"]
    if count > 1:
        parts.append(f"INTERVAL={count}")
    if unit in {"months", "years"} and anchor_day > 28:
        if unit == "years":
            parts.append(f"BYMONTH={start.month}")
        # Pick the last valid candidate in each occurrence's month.
        days = ",".join(str(day) for day in range(28, anchor_day + 1))
        parts.extend([f"BYMONTHDAY={days}", "BYSETPOS=-1"])
    return "RRULE:" + ";".join(parts)


def _ics_series(sub: Subscription) -> list[tuple[str, date, str | None]]:
    start = sub.next_billing_date
    spec = period_spec(sub.billing_period)
    if spec is None:
        return [("", start, None)]

    series = []
    if spec[1] in {"months", "years"} and start != clamp_day(
        start.year, start.month, sub.anchor_day
    ):
        # DTSTART must match its RRULE. Preserve an exceptional first date separately.
        series.append(("-first", start, None))
        start = advance_billing_date(start, sub.billing_period, sub.anchor_day)

    rule = _rrule(spec, start, sub.anchor_day)
    promo_end = sub.promo_end_date
    if (
        promo_end is not None
        and start <= promo_end
        and sub.promo_after_amount_minor is not None
        and sub.promo_after_amount_minor != sub.amount_minor
    ):
        series.append(("-promo", start, f"{rule};UNTIL={promo_end:%Y%m%d}"))
        start = roll_forward_to_date(
            start, sub.billing_period, sub.anchor_day, promo_end + timedelta(days=1)
        )
    series.append(("", start, rule))
    return series


def _ics_trigger(days_before: int, at: time) -> str:
    """When to ring for an all-day event, which starts at midnight: «-P1DT14H», «PT10H»."""
    minutes = at.hour * 60 + at.minute - days_before * 24 * 60
    sign = "-" if minutes < 0 else ""
    days, rest = divmod(abs(minutes), 24 * 60)
    clock = "".join(f"{value}{unit}" for value, unit in zip(divmod(rest, 60), "HM") if value)
    duration = (f"{days}D" if days else "") + (f"T{clock}" if clock else "")
    return f"{sign}P{duration or 'T0M'}"


def _fold_ics_line(line: str) -> bytes:
    folded = bytearray()
    width = 0
    for char in line:
        encoded = char.encode("utf-8")
        if width + len(encoded) > 75:
            folded.extend(b"\r\n ")
            width = 1
        folded.extend(encoded)
        width += len(encoded)
    return bytes(folded)


def _csv_money(minor: int) -> str:
    # Russian Excel reads «100.50» as text or even as a date.
    return f"{minor / 100:.2f}".replace(".", ",")


def _csv_status(sub: Subscription) -> str:
    if sub.is_archived:
        return "Архив"
    if sub.is_settled:
        return "Оплачен"
    return "Пауза" if sub.is_paused else "Активен"


def build_subscriptions_csv(subs: list[Subscription]) -> bytes:
    """Export subscriptions to UTF-8-BOM CSV (Excel/Numbers-friendly)."""
    buf = StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(
        [
            "Название",
            "Сумма",
            "Валюта",
            "Период",
            "Ближайшая оплата",
            "Режим",
            "Способ оплаты",
            "Напоминания",
            "Промо-цена до",
            "Цена потом",
            "Статус",
            "Заметка",
        ]
    )
    for sub in subs:
        mode = (
            "Разовый"
            if not sub.is_recurring
            else "Оплата вручную"
            if sub.manual_payment
            else "Автосписание"
        )
        after = sub.promo_after_amount_minor
        writer.writerow(
            [
                _csv_text(sub.name),
                _csv_money(sub.amount_on(sub.next_billing_date)),
                sub.currency,
                format_period_label(sub.billing_period),
                sub.next_billing_date.isoformat(),
                mode,
                _csv_text(sub.payment_method),
                format_remind_days_ru(sub.remind_days),
                sub.promo_end_date.isoformat() if sub.promo_end_date else "",
                _csv_money(after) if after is not None else "",
                _csv_status(sub),
                _csv_text(sub.note),
            ]
        )
    return buf.getvalue().encode("utf-8-sig")


def build_subscriptions_ics(
    subs: list[Subscription], *, cal_name: str = "PayPing", remind_at: time = time(10)
) -> bytes:
    """Export active (non-paused, non-archived) subscriptions to an RFC 5545 .ics calendar.

    The calendar reminds at the same time of day as the bot.
    """
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//PayPing//Telegram Subscription Tracker//RU",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{_ics_escape(cal_name)}",
    ]
    for sub in subs:
        if sub.is_paused or sub.is_archived:
            continue
        desc_parts = [f"Период: {format_period_label(sub.billing_period).lower()}"]
        if sub.payment_method:
            desc_parts.append(f"Способ оплаты: {sub.payment_method}")
        if sub.promo_end_date:
            desc_parts.append(f"Промо-цена до {format_date_ru(sub.promo_end_date, full=True)}")
        if sub.note:
            desc_parts.append(f"Заметка: {sub.note}")
        description = _ics_escape("\n".join(desc_parts))
        for suffix, start, rule in _ics_series(sub):
            amount = format_money(sub.amount_on(start), sub.currency)
            summary = _ics_escape(f"{sub.name} — {amount}")
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:payping-sub-{sub.id}-{sub.chat_id}{suffix}@payping.bot",
                    f"DTSTAMP:{stamp}",
                    f"DTSTART;VALUE=DATE:{start:%Y%m%d}",
                    f"SUMMARY:{summary}",
                    f"DESCRIPTION:{description}",
                    # A payment does not make the whole day busy.
                    "TRANSP:TRANSPARENT",
                ]
            )
            if rule:
                lines.append(rule)
            for days_before in sorted(set(sub.remind_days), reverse=True):
                lines.extend(
                    [
                        "BEGIN:VALARM",
                        "ACTION:DISPLAY",
                        f"DESCRIPTION:{summary}",
                        f"TRIGGER:{_ics_trigger(days_before, remind_at)}",
                        "END:VALARM",
                    ]
                )
            lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return b"\r\n".join(_fold_ics_line(line) for line in lines) + b"\r\n"


def export_filename(kind: str, today: date) -> str:
    return f"payping-{today.isoformat()}.{kind}"
