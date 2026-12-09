from __future__ import annotations

import calendar
import re
from datetime import date, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from payping.models import period_spec

MONTHS_SHORT_RU = (
    "",
    "янв",
    "фев",
    "мар",
    "апр",
    "май",
    "июн",
    "июл",
    "авг",
    "сен",
    "окт",
    "ноя",
    "дек",
)

MONTHS_GENITIVE_RU = (
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)

MONTHS_PREPOSITIONAL_RU = (
    "",
    "январе",
    "феврале",
    "марте",
    "апреле",
    "мае",
    "июне",
    "июле",
    "августе",
    "сентябре",
    "октябре",
    "ноябре",
    "декабре",
)

MONTHS_NOMINATIVE_RU = (
    "",
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)


def clamp_day(year: int, month: int, day: int) -> date:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(max(day, 1), last_day))


def add_months(base: date, months: int, anchor_day: int) -> date:
    total_months = (base.year * 12 + (base.month - 1)) + months
    year, month_zero = divmod(total_months, 12)
    return clamp_day(year, month_zero + 1, anchor_day)


def advance_billing_date(current: date, period: str, anchor_day: int) -> date:
    spec = period_spec(period)
    if spec is None:
        return current
    count, unit = spec
    if unit == "days":
        return current + timedelta(days=count)
    if unit == "weeks":
        return current + timedelta(days=count * 7)
    if unit == "months":
        return add_months(current, count, anchor_day)
    return clamp_day(current.year + count, current.month, anchor_day)


def roll_forward_to_date(
    current: date,
    period: str,
    anchor_day: int,
    reference_date: date,
) -> date:
    if current >= reference_date:
        return current
    spec = period_spec(period)
    if spec is None:
        return current
    count, unit = spec
    if unit in {"days", "weeks"}:
        interval = count if unit == "days" else count * 7
        days = (reference_date - current).days
        return current + timedelta(days=((days + interval - 1) // interval) * interval)
    months = count if unit == "months" else count * 12
    elapsed = (reference_date.year - current.year) * 12 + reference_date.month - current.month
    candidate = add_months(current, elapsed // months * months, anchor_day)
    return candidate if candidate >= reference_date else add_months(candidate, months, anchor_day)


def next_occurrence_for_day_of_month(day: int, today: date) -> date:
    candidate = clamp_day(today.year, today.month, day)
    if candidate >= today:
        return candidate
    return add_months(today, 1, day)


def days_until(target: date, today: date) -> int:
    return (target - today).days


def format_date_ru(d: date, today: date | None = None, *, full: bool = False) -> str:
    if full:
        return f"{d.day} {MONTHS_GENITIVE_RU[d.month]} {d.year}"
    if today is not None and d.year == today.year:
        return f"{d.day} {MONTHS_SHORT_RU[d.month]}"
    return f"{d.day} {MONTHS_SHORT_RU[d.month]} {d.year}"


def format_days_left_ru(days: int) -> str:
    if days < 0:
        return f"просрочено на {abs(days)} дн."
    if days == 0:
        return "сегодня"
    if days == 1:
        return "завтра"
    if days == 2:
        return "послезавтра"
    return f"через {days} дн."


def format_remind_days_ru(days_list: list[int]) -> str:
    if not days_list:
        return "выключены"
    parts: list[str] = []
    for d in sorted(set(days_list), reverse=True):
        if d == 0:
            parts.append("в день оплаты")
        elif d % 10 == 1 and d % 100 != 11:
            parts.append(f"за {d} день")
        elif 2 <= d % 10 <= 4 and not (12 <= d % 100 <= 14):
            parts.append(f"за {d} дня")
        else:
            parts.append(f"за {d} дней")
    return ", ".join(parts)


_UTC_OFFSET_RE = re.compile(r"^(?:(?:utc|gmt|утц|мск|msk)\s*)?([+-])\s*(\d{1,2})$", re.IGNORECASE)
_CITY_ALIASES: dict[str, str] = {
    "москва": "Europe/Moscow",
    "мск": "Europe/Moscow",
    "msk": "Europe/Moscow",
    "спб": "Europe/Moscow",
    "питер": "Europe/Moscow",
    "минск": "Europe/Minsk",
    "беларусь": "Europe/Minsk",
    "алматы": "Asia/Almaty",
    "астана": "Asia/Almaty",
    "казахстан": "Asia/Almaty",
    "белград": "Europe/Belgrade",
    "сербия": "Europe/Belgrade",
    "тбилиси": "Asia/Tbilisi",
    "ереван": "Asia/Yerevan",
    "дубай": "Asia/Dubai",
    "екатеринбург": "Asia/Yekaterinburg",
    "новосибирск": "Asia/Novosibirsk",
    "владивосток": "Asia/Vladivostok",
    "калининград": "Europe/Kaliningrad",
    "самара": "Europe/Samara",
    "омск": "Asia/Omsk",
    "красноярск": "Asia/Krasnoyarsk",
    "иркутск": "Asia/Irkutsk",
    "лондон": "Europe/London",
    "берлин": "Europe/Berlin",
    "париж": "Europe/Paris",
    "стамбул": "Europe/Istanbul",
    "киев": "Europe/Kyiv",
    "варшава": "Europe/Warsaw",
    "нью-йорк": "America/New_York",
}


def parse_timezone_input(raw: str) -> str | None:
    text = raw.strip()
    if not text or len(text) > 128:
        return None
    low = text.lower()
    if low in _CITY_ALIASES:
        return _CITY_ALIASES[low]
    if low in {"utc", "gmt", "utc+0", "utc-0", "0"}:
        return "UTC"
    m = _UTC_OFFSET_RE.match(text)
    if m:
        sign, hours_s = m.group(1), m.group(2)
        offset = int(hours_s) * (1 if sign == "+" else -1)
        if low.startswith(("мск", "msk")):
            offset += 3
        hours, sign = abs(offset), "+" if offset >= 0 else "-"
        if 0 <= hours <= 14:
            if hours == 0:
                return "UTC"
            # POSIX Etc/GMT uses inverted sign: Etc/GMT-3 == UTC+3
            inverted = "-" if sign == "+" else "+"
            zone = f"Etc/GMT{inverted}{hours}"
            try:
                ZoneInfo(zone)
                return zone
            except (ZoneInfoNotFoundError, ValueError, OSError):
                return None
        return None
    if not re.fullmatch(r"[A-Za-z0-9_+/-]+", text):
        return None
    try:
        ZoneInfo(text)
        return text
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def space_zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return ZoneInfo("Europe/Moscow")


def timezone_label(tz_name: str) -> str:
    for label, preset in (
        ("Москва (UTC+3)", "Europe/Moscow"),
        ("Минск (UTC+3)", "Europe/Minsk"),
        ("Алматы (UTC+5)", "Asia/Almaty"),
        ("Белград", "Europe/Belgrade"),
        ("Тбилиси (UTC+4)", "Asia/Tbilisi"),
        ("Ереван (UTC+4)", "Asia/Yerevan"),
        ("Дубай (UTC+4)", "Asia/Dubai"),
        ("Екатеринбург (UTC+5)", "Asia/Yekaterinburg"),
        ("Новосибирск (UTC+7)", "Asia/Novosibirsk"),
        ("Владивосток (UTC+10)", "Asia/Vladivostok"),
        ("Лондон", "Europe/London"),
        ("Нью-Йорк", "America/New_York"),
    ):
        if tz_name == preset:
            return label
    if tz_name.startswith("Etc/GMT-"):
        return f"UTC+{tz_name.removeprefix('Etc/GMT-')}"
    if tz_name.startswith("Etc/GMT+"):
        return f"UTC-{tz_name.removeprefix('Etc/GMT+')}"
    return tz_name
