from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from payping.dates import clamp_day, next_occurrence_for_day_of_month
from payping.models import BillingPeriod, default_remind_days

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
    "мес": BillingPeriod.MONTHLY,
    "месяц": BillingPeriod.MONTHLY,
    "ежемесячно": BillingPeriod.MONTHLY,
    "monthly": BillingPeriod.MONTHLY,
    "30д": BillingPeriod.EVERY_30D,
    "30дн": BillingPeriod.EVERY_30D,
    "30дней": BillingPeriod.EVERY_30D,
    "28д": BillingPeriod.EVERY_28D,
    "28дн": BillingPeriod.EVERY_28D,
    "28дней": BillingPeriod.EVERY_28D,
    "нед": BillingPeriod.WEEKLY,
    "неделя": BillingPeriod.WEEKLY,
    "еженедельно": BillingPeriod.WEEKLY,
    "weekly": BillingPeriod.WEEKLY,
    "квартал": BillingPeriod.QUARTERLY,
    "3мес": BillingPeriod.QUARTERLY,
    "quarterly": BillingPeriod.QUARTERLY,
    "год": BillingPeriod.YEARLY,
    "ежегодно": BillingPeriod.YEARLY,
    "yearly": BillingPeriod.YEARLY,
    "раз": BillingPeriod.ONCE,
    "разово": BillingPeriod.ONCE,
    "разовый": BillingPeriod.ONCE,
    "once": BillingPeriod.ONCE,
}

_AMOUNT_RE = re.compile(
    r"^\s*([^\d\s.,-]+)?\s*(\d+(?:[\s\u00a0]\d{3})*(?:[.,]\d{1,2})?)\s*([^\d\s]+)?\s*$"
)
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_DMY_DATE_RE = re.compile(r"^(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?$")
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
    m = _AMOUNT_RE.match(text)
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
        candidate = clamp_day(today.year, month, day)
        if candidate < today:
            candidate = clamp_day(today.year + 1, month, day)
        return candidate, day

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
        candidate = clamp_day(today.year, month, day)
        if candidate < today:
            candidate = clamp_day(today.year + 1, month, day)
        return candidate, day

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
        if not p.isdigit():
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


def _parse_single_amount_token(token: str) -> tuple[int, str | None] | None:
    if not any(ch.isdigit() for ch in token):
        return None
    return parse_amount_and_currency(token)


def parse_quick_add(text: str, today: date, default_currency: str) -> QuickAddDraft | None:
    """Parse one-liner: 'ChatGPT 20$ 16', 'Spotify Duo 7.49 USD 18.12 Visa 4029'."""
    tokens = text.strip().split()
    if len(tokens) < 3:
        return None

    # Find the amount token (must appear after at least 1 name token).
    amount_idx: int | None = None
    amount_minor: int | None = None
    currency: str | None = None

    # Prefer a token that explicitly contains a currency or is followed by a currency word.
    for idx in range(1, len(tokens)):
        parsed = _parse_single_amount_token(tokens[idx])
        if parsed is None:
            continue
        minor, cur = parsed
        if cur is not None:
            amount_idx, amount_minor, currency = idx, minor, cur
            break
        if idx + 1 < len(tokens) and _normalize_currency(tokens[idx + 1]) is not None:
            amount_idx = idx
            amount_minor = minor
            currency = _normalize_currency(tokens[idx + 1])
            break

    # Fallback: first numeric token after name (excluding date-like tokens with 2 dots or slash)
    if amount_idx is None:
        for idx in range(1, len(tokens) - 1):
            tok = tokens[idx]
            if "/" in tok or "-" in tok or tok.count(".") > 1:
                continue
            parsed = _parse_single_amount_token(tok)
            if parsed is not None:
                amount_idx, amount_minor, currency = idx, parsed[0], None
                break

    if amount_idx is None or amount_minor is None:
        return None

    name = " ".join(tokens[:amount_idx]).strip()
    if not name or len(name) > 80:
        return None

    cursor = amount_idx + 1
    if currency is not None and _parse_single_amount_token(tokens[amount_idx])[1] is None:  # type: ignore[index]
        cursor += 1
    elif currency is None and cursor < len(tokens):
        next_cur = _normalize_currency(tokens[cursor])
        if next_cur is not None:
            currency = next_cur
            cursor += 1

    final_currency = currency or default_currency

    if cursor >= len(tokens):
        return None

    # Try parsing date from 3 tokens ("19 ноября 2027"), 2 tokens ("16 декабря"), or 1 token ("16", "16.12")
    parsed_date: tuple[date, int] | None = None
    date_consumed = 0
    for span in (3, 2, 1):
        if cursor + span <= len(tokens):
            candidate = " ".join(tokens[cursor : cursor + span])
            res = parse_date_input(candidate, today)
            if res is not None:
                parsed_date = res
                date_consumed = span
                break

    if parsed_date is None:
        return None

    next_date, anchor_day = parsed_date
    rest = tokens[cursor + date_consumed :]

    period = BillingPeriod.MONTHLY
    note_tokens: list[str] = []
    for tok in rest:
        period_match = PERIOD_KEYWORDS.get(tok.lower().rstrip(",.;:"))
        if period_match is not None and period == BillingPeriod.MONTHLY:
            period = period_match
        else:
            note_tokens.append(tok)

    payment_method = " ".join(note_tokens).strip()[:80]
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
