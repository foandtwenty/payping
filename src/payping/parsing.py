from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from payping.dates import next_occurrence_for_day_of_month
from payping.models import BillingPeriod, default_remind_days, make_custom_period

CURRENCY_ALIASES: dict[str, str] = {
    "₽": "RUB",
    "р": "RUB",
    "р.": "RUB",
    "руб": "RUB",
    "руб.": "RUB",
    "рублей": "RUB",
    "рубля": "RUB",
    "рубль": "RUB",
    "rub": "RUB",
    "$": "USD",
    "usd": "USD",
    "дол": "USD",
    "долл": "USD",
    "доллар": "USD",
    "доллара": "USD",
    "долларов": "USD",
    "бакс": "USD",
    "баксов": "USD",
    "€": "EUR",
    "eur": "EUR",
    "евро": "EUR",
    "₸": "KZT",
    "тг": "KZT",
    "тг.": "KZT",
    "тенге": "KZT",
    "kzt": "KZT",
    "byn": "BYN",
    "бр": "BYN",
    "бел": "BYN",
    "бел.руб": "BYN",
    "rsd": "RSD",
    "дин": "RSD",
    "динар": "RSD",
    "динаров": "RSD",
    "₺": "TRY",
    "try": "TRY",
    "лир": "TRY",
    "лиры": "TRY",
    "лира": "TRY",
    "£": "GBP",
    "gbp": "GBP",
    "фунт": "GBP",
    "фунтов": "GBP",
    "₴": "UAH",
    "uah": "UAH",
    "грн": "UAH",
    "aed": "AED",
    "дирхам": "AED",
    "₾": "GEL",
    "gel": "GEL",
    "лари": "GEL",
    "֏": "AMD",
    "amd": "AMD",
    "драм": "AMD",
    "¥": "CNY",
    "cny": "CNY",
    "юань": "CNY",
    "юаней": "CNY",
}

MONTH_NAMES_RU: dict[str, int] = {
    "янв": 1,
    "январь": 1,
    "января": 1,
    "jan": 1,
    "january": 1,
    "фев": 2,
    "февр": 2,
    "февраль": 2,
    "февраля": 2,
    "feb": 2,
    "february": 2,
    "мар": 3,
    "март": 3,
    "марта": 3,
    "mar": 3,
    "march": 3,
    "апр": 4,
    "апрель": 4,
    "апреля": 4,
    "apr": 4,
    "april": 4,
    "май": 5,
    "мая": 5,
    "may": 5,
    "июн": 6,
    "июнь": 6,
    "июня": 6,
    "jun": 6,
    "june": 6,
    "июл": 7,
    "июль": 7,
    "июля": 7,
    "jul": 7,
    "july": 7,
    "авг": 8,
    "август": 8,
    "августа": 8,
    "aug": 8,
    "august": 8,
    "сен": 9,
    "сент": 9,
    "сентябрь": 9,
    "сентября": 9,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "окт": 10,
    "октябрь": 10,
    "октября": 10,
    "oct": 10,
    "october": 10,
    "ноя": 11,
    "нояб": 11,
    "ноябрь": 11,
    "ноября": 11,
    "nov": 11,
    "november": 11,
    "дек": 12,
    "декабрь": 12,
    "декабря": 12,
    "dec": 12,
    "december": 12,
}

PERIOD_KEYWORDS: dict[str, str] = {
    "ежедневно": "every:1:days",
    "день": "every:1:days",
    "daily": "every:1:days",
    "мес": BillingPeriod.MONTHLY,
    "месяц": BillingPeriod.MONTHLY,
    "ежемесячно": BillingPeriod.MONTHLY,
    "monthly": BillingPeriod.MONTHLY,
    "нед": BillingPeriod.WEEKLY,
    "неделя": BillingPeriod.WEEKLY,
    "неделю": BillingPeriod.WEEKLY,
    "еженедельно": BillingPeriod.WEEKLY,
    "weekly": BillingPeriod.WEEKLY,
    "квартал": BillingPeriod.QUARTERLY,
    "quarterly": BillingPeriod.QUARTERLY,
    "полгода": "every:6:months",
    "полугодие": "every:6:months",
    "год": BillingPeriod.YEARLY,
    "ежегодно": BillingPeriod.YEARLY,
    "yearly": BillingPeriod.YEARLY,
    "раз": BillingPeriod.ONCE,
    "разово": BillingPeriod.ONCE,
    "разовый": BillingPeriod.ONCE,
    "once": BillingPeriod.ONCE,
}

_PERIOD_UNIT_MAP: dict[str, str] = {
    "д": "days",
    "дн": "days",
    "день": "days",
    "дня": "days",
    "дней": "days",
    "d": "days",
    "day": "days",
    "days": "days",
    "н": "weeks",
    "нед": "weeks",
    "неделя": "weeks",
    "неделю": "weeks",
    "недели": "weeks",
    "недель": "weeks",
    "w": "weeks",
    "wk": "weeks",
    "week": "weeks",
    "weeks": "weeks",
    "м": "months",
    "мес": "months",
    "месяц": "months",
    "месяца": "months",
    "месяцев": "months",
    "mo": "months",
    "mon": "months",
    "month": "months",
    "months": "months",
    "г": "years",
    "год": "years",
    "года": "years",
    "лет": "years",
    "y": "years",
    "yr": "years",
    "year": "years",
    "years": "years",
}

_CUSTOM_PERIOD_RE = re.compile(
    r"^(?:(?:раз\s+в|каждый|каждые|каждую|через)\s+)?(?:([0-9]+)\s*)?([а-яёa-z]+)\.?$",
    re.IGNORECASE,
)


PERIOD_INPUT_HINT = (
    "Напиши период, например <code>180 дней</code>, <code>3 дня</code>, "
    "<code>2 недели</code>, <code>6 месяцев</code> или <code>2 года</code>."
)


def parse_period_input(text: str) -> str | None:
    """Parse standard or arbitrary period phrases like '180 дней', '3д', 'раз в 6 мес', 'полгода'."""
    raw = text.strip().lower().rstrip(",.;:")
    if not raw or len(raw) > 50:
        return None
    if raw in PERIOD_KEYWORDS:
        return PERIOD_KEYWORDS[raw]
    m = _CUSTOM_PERIOD_RE.fullmatch(raw)
    if not m:
        return None
    num_s, word = m.group(1), m.group(2).rstrip(".")
    if num_s is None:
        if word in PERIOD_KEYWORDS:
            return PERIOD_KEYWORDS[word]
        return None
    unit = _PERIOD_UNIT_MAP.get(word)
    if unit is None or len(num_s) > 4:
        return None
    return make_custom_period(int(num_s), unit)


def _looks_like_period(text: str) -> bool:
    if parse_period_input(text) is not None:
        return True
    match = _CUSTOM_PERIOD_RE.fullmatch(text.lower().rstrip(",.;:"))
    return bool(match and match[1] and match[2].rstrip(".") in _PERIOD_UNIT_MAP)


def parse_payment_method(text: str) -> str | None:
    """Normalize a payment label. None marks input that belongs in a different field."""
    label = " ".join(text.split())
    if label == "-":
        return ""
    if len(label) > 80 or _looks_like_period(label):
        return None
    return label


PAYMENT_METHOD_HINT = (
    "Укажи название, например <code>Visa 4029</code>, до 80 символов. "
    "Интервал списания укажи в поле «Период»."
)


_AMOUNT_RE = re.compile(
    r"^\s*([^\d\s.,-]+)?\s*(\d+(?:[\s\u00a0]\d{3})*(?:[.,]\d{1,2})?)\s*([^\d\s]+)?\s*$"
)
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_DMY_DATE_RE = re.compile(r"^(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2}|\d{4}))?$")
_DAY_ONLY_RE = re.compile(r"^(\d{1,2})(?:-?(?:го|е|ое))?(?:\s+числ[ао])?$", re.IGNORECASE)
_DAY_MONTH_TEXT_RE = re.compile(r"^(\d{1,2})\s+([а-яёa-z]+)\.?(?:\s+(\d{4}))?(?:\s*г\.?)?$", re.IGNORECASE)


def _normalize_currency(token: str | None) -> str | None:
    if not token:
        return None
    cleaned = token.strip().lower().rstrip(",.;:")
    return CURRENCY_ALIASES.get(cleaned)


def _decimal_to_minor(num_str: str) -> int | None:
    cleaned = num_str.replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None
    if dec <= 0 or dec > Decimal(100000000):
        return None
    minor = int((dec * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return minor if minor > 0 else None


def parse_amount_and_currency(text: str) -> tuple[int, str | None] | None:
    """Parse '20 $', '$7.49', '990 ₸', '1 200,50 руб', or bare '650'."""
    if len(text) > 80:
        return None
    m = _AMOUNT_RE.fullmatch(text)
    if not m:
        return None
    prefix, num_part, suffix = m.group(1), m.group(2), m.group(3)
    if prefix and suffix:
        return None
    currency: str | None = None
    if prefix:
        currency = _normalize_currency(prefix)
        if currency is None:
            return None
    elif suffix:
        currency = _normalize_currency(suffix)
        if currency is None:
            return None
    minor = _decimal_to_minor(num_part)
    if minor is None:
        return None
    return minor, currency


def _next_calendar_date(today: date, month: int, day: int) -> tuple[date, int] | None:
    for year in range(today.year, min(9999, today.year + 8) + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            if (month, day) != (2, 29):
                return None
            continue
        if candidate >= today:
            return candidate, day
    return None


def parse_date_input(text: str, today: date) -> tuple[date, int] | None:
    """Parse flexible Russian/ISO date strings and return (next_date, anchor_day)."""
    raw = text.strip()
    if not raw:
        return None
    low = raw.lower()
    if low == "сегодня":
        return today, today.day
    if low == "завтра":
        d = today + timedelta(days=1)
        return d, d.day
    if low == "послезавтра":
        d = today + timedelta(days=2)
        return d, d.day

    m_iso = _ISO_DATE_RE.match(raw)
    if m_iso:
        year, month, day = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        if not (2020 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31):
            return None
        try:
            parsed = date(year, month, day)
        except ValueError:
            return None
        return parsed, parsed.day

    m_dmy = _DMY_DATE_RE.match(raw)
    if m_dmy:
        day, month = int(m_dmy.group(1)), int(m_dmy.group(2))
        year_raw = m_dmy.group(3)
        if not (1 <= month <= 12 and 1 <= day <= 31):
            return None
        if year_raw:
            year = int(year_raw)
            if year < 100:
                year += 2000
            if not (2020 <= year <= 2100):
                return None
            try:
                parsed = date(year, month, day)
            except ValueError:
                return None
            return parsed, parsed.day
        return _next_calendar_date(today, month, day)

    m_day = _DAY_ONLY_RE.match(raw)
    if m_day:
        day = int(m_day.group(1))
        if not (1 <= day <= 31):
            return None
        return next_occurrence_for_day_of_month(day, today), day

    m_text = _DAY_MONTH_TEXT_RE.match(raw)
    if m_text:
        day = int(m_text.group(1))
        month_word = m_text.group(2).lower()
        year_raw = m_text.group(3)
        month = MONTH_NAMES_RU.get(month_word)
        if month is None or not (1 <= day <= 31):
            return None
        if year_raw:
            year = int(year_raw)
            if not (2020 <= year <= 2100):
                return None
            try:
                parsed = date(year, month, day)
            except ValueError:
                return None
            return parsed, parsed.day
        return _next_calendar_date(today, month, day)

    return None


def parse_remind_days(text: str) -> list[int] | None:
    """Parse reminder day list like '7, 2, 0' or '3' into sorted unique ints."""
    raw = text.strip()
    if not raw:
        return None
    parts = [p for p in re.split(r"[\s,;]+", raw) if p]
    if not parts or len(parts) > 6:
        return None
    result: set[int] = set()
    for p in parts:
        if not (p.isascii() and p.isdecimal() and len(p) <= 3):
            return None
        val = int(p)
        if not (0 <= val <= 365):
            return None
        result.add(val)
    return sorted(result, reverse=True)


@dataclass(slots=True)
class QuickAddDraft:
    name: str
    amount_minor: int
    currency: str
    billing_period: str
    next_billing_date: date
    anchor_day: int
    remind_days: list[int]
    payment_method: str = ""


def parse_quick_add(text: str, today: date, default_currency: str) -> QuickAddDraft | None:
    """Find a complete amount/date pair so numbers in a service name stay in its name."""
    payment_text, separator, method_text = text.partition("|")
    tokens = payment_text.split()
    best_score = None
    best_match = None
    for idx in range(1, len(tokens) - 1):
        name = " ".join(tokens[:idx])
        if len(name) > 80:
            break
        for width in range(min(5, len(tokens) - idx - 1), 0, -1):
            parsed = parse_amount_and_currency(" ".join(tokens[idx : idx + width]))
            if parsed is None:
                continue
            minor, currency = parsed
            cursor = idx + width
            for span in (3, 2, 1):
                if cursor + span > len(tokens):
                    continue
                parsed_date = parse_date_input(" ".join(tokens[cursor : cursor + span]), today)
                if parsed_date is None:
                    continue
                # A mistyped explicit year/month must not become a payment method.
                rest = tokens[cursor + span :]
                if rest and (
                    rest[0].lower() in MONTH_NAMES_RU
                    or (
                        span == 2
                        and rest[0].isdecimal()
                        and not (
                            len(rest) > 1 and rest[1].lower().rstrip(",.;:") in _PERIOD_UNIT_MAP
                        )
                    )
                ):
                    continue
                score = (currency is not None, not rest or not rest[0].isdecimal(), -idx, width)
                if best_score is None or score > best_score:
                    best_score = score
                    best_match = (name, minor, currency or default_currency, parsed_date, rest)
                break
    if best_match is None:
        return None
    name, amount_minor, final_currency, (next_date, anchor_day), rest = best_match

    period = BillingPeriod.MONTHLY
    method_tokens: list[str] = []
    cursor = 0
    found_period = False
    while cursor < len(rest):
        for span in range(min(4, len(rest) - cursor), 0, -1):
            candidate = " ".join(rest[cursor : cursor + span])
            parsed = parse_period_input(candidate)
            if parsed is None:
                if _looks_like_period(candidate):
                    return None
                continue
            if found_period:
                return None
            period = parsed
            found_period = True
            cursor += span
            break
        else:
            method_tokens.append(rest[cursor])
            cursor += 1

    if separator and method_tokens:
        return None
    payment_method = parse_payment_method(method_text if separator else " ".join(method_tokens))
    if payment_method is None:
        return None
    return QuickAddDraft(
        name=name,
        amount_minor=amount_minor,
        currency=final_currency,
        billing_period=period,
        next_billing_date=next_date,
        anchor_day=anchor_day,
        remind_days=default_remind_days(period),
        payment_method=payment_method,
    )
