from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from payping.dates import advance_billing_date, next_occurrence_for_day_of_month
from payping.models import BillingPeriod, default_remind_days, make_custom_period

# Looked up without dots and spaces: «бел. руб.» is «белруб».
CURRENCY_ALIASES: dict[str, str] = {
    alias: code
    for code, aliases in {
        "RUB": "₽ р руб рублей рубля рубль рублях rub rur",
        "USD": "$ usd us$ дол долл доллар доллара долларов долларовсша долларсша бакс бакса баксов баксы dollar dollars",
        "EUR": "€ eur евро euro euros",
        "KZT": "₸ kzt тг тенге тнг",
        "BYN": "byn br бр бел белр белруб белрублей белорусскихрублей",
        "RSD": "rsd дин динар динара динаров din",
        "TRY": "₺ try tl лир лира лиры",
        "GBP": "£ gbp фунт фунта фунтов",
        "UAH": "₴ uah грн гривна гривны гривен гривень",
        "AED": "aed дирхам дирхама дирхамов",
        "GEL": "₾ gel лари",
        "AMD": "֏ amd драм драма драмов",
        "CNY": "¥ cny юань юаня юаней",
    }.items()
    for alias in aliases.split()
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
    "через день": "every:2:days",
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
    "ежеквартально": BillingPeriod.QUARTERLY,
    "quarterly": BillingPeriod.QUARTERLY,
    "полгода": "every:6:months",
    "полугодие": "every:6:months",
    "год": BillingPeriod.YEARLY,
    "ежегодно": BillingPeriod.YEARLY,
    "yearly": BillingPeriod.YEARLY,
    "annually": BillingPeriod.YEARLY,
    "раз": BillingPeriod.ONCE,
    "1 раз": BillingPeriod.ONCE,
    "один раз": BillingPeriod.ONCE,
    "одноразово": BillingPeriod.ONCE,
    "единоразово": BillingPeriod.ONCE,
    "разовая": BillingPeriod.ONCE,
    "разовый платеж": BillingPeriod.ONCE,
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

_NUMBER_WORDS: dict[str, int] = {
    "одну": 1,
    "один": 1,
    "два": 2,
    "две": 2,
    "три": 3,
    "четыре": 4,
    "пять": 5,
    "шесть": 6,
    "семь": 7,
    "восемь": 8,
    "девять": 9,
    "десять": 10,
    "двенадцать": 12,
}
_COUNT = rf"[0-9]+|(?:{'|'.join(_NUMBER_WORDS)})(?=\s)"
_NUMBER_WORD_RE = re.compile(rf"(?<!\S)(?:{'|'.join(_NUMBER_WORDS)})(?!\S)")

# «раз в 6 месяцев», «каждые две недели», «в месяц», «на год», «180д».
_PERIOD_RE = re.compile(
    r"^(?:(?P<each>(?:(?:1|один)\s+)?раз\s+в|раз\s+в|в|на|за|кажд[а-яё]+|через|every|per)\s+)?"
    rf"(?:(?P<count>{_COUNT})\s*)?(?P<unit>[а-яёa-z]+)$"
)


PERIOD_INPUT_HINT = (
    "Напиши период, например <code>180 дней</code>, <code>3 дня</code>, "
    "<code>2 недели</code>, <code>6 месяцев</code> или <code>2 года</code>."
)


def _plain(text: str) -> str:
    """Lower case, single ordinary spaces and no punctuation at the ends."""
    return " ".join(text.lower().replace("ё", "е").split()).strip(" ,.;:!")


def _count(text: str) -> int:
    return _NUMBER_WORDS.get(text) or int(text)


def parse_period_input(text: str) -> str | None:
    """Parse standard or arbitrary period phrases like '180 дней', '3д', 'раз в 6 мес', 'полгода'."""
    raw = _plain(text)
    if not raw or len(raw) > 50:
        return None
    if raw in PERIOD_KEYWORDS:
        return PERIOD_KEYWORDS[raw]
    m = _PERIOD_RE.fullmatch(raw)
    if not m:
        return None
    count, word = m["count"], m["unit"]
    if count is None and word in PERIOD_KEYWORDS:
        return PERIOD_KEYWORDS[word]
    unit = _PERIOD_UNIT_MAP.get(word)
    # «месяца» alone says nothing; «каждого месяца» does.
    if unit is None or (count is None and m["each"] is None) or len(count or "") > 10:
        return None
    return make_custom_period(_count(count or "1"), unit)


def _looks_like_period(text: str) -> bool:
    if parse_period_input(text) is not None:
        return True
    match = _PERIOD_RE.fullmatch(_plain(text))
    return bool(match and match["count"] and match["unit"] in _PERIOD_UNIT_MAP)


def parse_payment_method(text: str) -> str | None:
    """Normalize a payment label. None marks input that belongs in a different field."""
    label = " ".join(text.split())
    if label == "-":
        return ""
    if len(label) > 80 or _looks_like_period(label):
        return None
    return label


PERIOD_AS_METHOD_HINT = (
    "Здесь нужна карта или счёт, например <code>Visa 4029</code>. "
    "Как часто платить, выбирают в поле «Период»."
)
PAYMENT_METHOD_HINT = (
    "Напиши название карты или счёта, например <code>Visa 4029</code>, до 80 символов."
)
AMOUNT_HINT = "Напиши сумму, например <code>650</code> или <code>20$</code>."
DATE_HINT = (
    "Напиши дату, например <code>16</code>, <code>16.12</code> или <code>16 декабря</code>."
)
FUTURE_DATE_HINT = "Нужна будущая. Если она в следующем году, напиши и год."
REMIND_QUESTION = (
    "За сколько дней напомнить? До 6 чисел через запятую, "
    "например <code>7, 2, 0</code> (0 — в день оплаты)."
)
REMIND_DAYS_HINT = (
    "Напиши до 6 чисел от 0 до 365 через запятую, например <code>7, 2, 0</code>."
)


_MAX_AMOUNT = Decimal(100_000_000)
# Two digits after the last separator are cents, three are thousands: 1.999, 1,299.00, 1 200,50.
_NUMBER = (
    r"[1-9]\d{0,2}(?:[ '’]\d{3})+(?:[.,]\d{1,2})?"
    r"|[1-9]\d{0,2}(?:,\d{3})+(?:\.\d{1,2})?"
    r"|[1-9]\d{0,2}(?:\.\d{3})+(?:,\d{1,2})?"
    r"|\d+(?:[.,]\d{1,2})?"
)
# «50к», «50 тыс.», «50 т.р.», «1,5 млн»
_MULTIPLIER = r"тысяч[аи]?|тыс\.?|[кk](?![а-яёa-z])|т\.?(?=\s*р|$)|миллион(?:а|ов)?|млн\.?"
_AMOUNT_RE = re.compile(
    rf"^([^\d\s.,-]+)?\s*({_NUMBER})\s*({_MULTIPLIER})?\s*([^\d]+)?$", re.IGNORECASE
)
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
# «19.11.2027 год» is not here: that «год» is how often to pay.
_YEAR_WORD = r"(?:\s*(?:г|года))?"
_DMY_DATE_RE = re.compile(rf"^(\d{{1,2}})[./,-](\d{{1,2}})(?:[./,-](\d{{2}}|\d{{4}}){_YEAR_WORD})?$")
_ORDINAL = r"(?:\s*-?\s*(?:го|ого|ое|е))?"
_DAY_ONLY_RE = re.compile(rf"^(\d{{1,2}}){_ORDINAL}(?:\s+числ[ао])?$")
_DAY_MONTH_TEXT_RE = re.compile(
    rf"^(\d{{1,2}}){_ORDINAL}\s+([а-яa-z]+)\.?(?:\s+(\d{{4}}){_YEAR_WORD})?$"
)
_MONTH_DAY_TEXT_RE = re.compile(r"^([a-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?$")
_DATE_PREPOSITION_RE = re.compile(r"^(?:до|ко?|на|со?|от|по|кажд(?:ое|ого))\s+(?=\S)")
_AFTER_RE = re.compile(rf"^через\s+(?:({_COUNT})\s*)?([а-я]+)$")
_MONTH_END_RE = re.compile(r"^(?:в\s+)?(?:кон(?:ец|це)|последн(?:ий\s+день|ее\s+число))(?:\s+месяца)?$")
_WEEKDAY_RE = re.compile(r"^(?:во?\s+)?(?:(?:следующ|ближайш)[а-я]+\s+|эт(?:от|у|о)\s+)?([а-я]+)$")
_DAY_WORDS = {"позавчера": -2, "вчера": -1, "сегодня": 0, "завтра": 1, "послезавтра": 2}
_WEEKDAYS = {
    name: day
    for day, names in enumerate(
        (
            "понедельник пн",
            "вторник вт",
            "среда среду ср",
            "четверг чт",
            "пятница пятницу пт",
            "суббота субботу сб",
            "воскресенье вс",
        )
    )
    for name in names.split()
}


def _normalize_currency(token: str | None) -> str | None:
    if not token:
        return None
    return CURRENCY_ALIASES.get(re.sub(r"[\s.,;:]", "", token.lower()))


def _to_minor(number: str, multiplier: str | None) -> int | None:
    whole, cents = number, ""
    if match := re.fullmatch(r"(.*)[.,](\d{1,2})", number):
        whole, cents = match.groups()
    try:
        value = Decimal(f"{re.sub(r'[^0-9]', '', whole)}.{cents or 0}")
    except InvalidOperation:
        return None
    if multiplier:
        value *= 1_000_000 if multiplier.lower().startswith(("м", "m")) else 1000
    if not 0 < value <= _MAX_AMOUNT:
        return None
    return int((value * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)) or None


def parse_amount_and_currency(text: str) -> tuple[int, str | None] | None:
    """Parse '20 $', '$7.49', '990 ₸', '1 200,50 руб', '50 тыс. руб.' or bare '650'."""
    text = " ".join(text.split())
    if len(text) > 80:
        return None
    m = _AMOUNT_RE.fullmatch(text)
    if not m:
        return None
    prefix, number, multiplier, suffix = m.groups()
    currencies = {_normalize_currency(sign) for sign in (prefix, suffix) if sign}
    if None in currencies or len(currencies) > 1:
        return None
    minor = _to_minor(number, multiplier)
    if minor is None:
        return None
    return minor, next(iter(currencies), None)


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


def _calendar_date(
    today: date, year: str | None, month: int, day: int, nearest: bool
) -> tuple[date, int] | None:
    """The date with an explicit year, or the next such day and month.

    ``nearest``: a date that has just passed is closer than the same date a year later.
    """
    if year is None:
        found = _next_calendar_date(today, month, day)
        if found and nearest and (month, day) != (2, 29):
            passed = found[0].replace(year=found[0].year - 1)
            if today - passed < found[0] - today:
                return passed, day
        return found
    full_year = int(year) + (2000 if len(year) == 2 else 0)
    if not 2020 <= full_year <= 2100:
        return None
    try:
        return date(full_year, month, day), day
    except ValueError:
        return None


def parse_date_input(
    text: str, today: date, *, nearest: bool = False
) -> tuple[date, int] | None:
    """Parse flexible Russian/ISO date strings and return (next_date, anchor_day).

    With ``nearest`` a day and a month without a year may also be a date that has just passed.
    """
    raw = _plain(text)
    if not raw or len(raw) > 50:
        return None
    if raw in _DAY_WORDS:
        day = today + timedelta(days=_DAY_WORDS[raw])
        return day, day.day
    if m := _AFTER_RE.fullmatch(raw):
        count, word = m.groups()
        if count is None and word == "полгода":
            count, word = "6", "месяцев"
        unit = _PERIOD_UNIT_MAP.get(word)
        period = make_custom_period(_count(count or "1"), unit) if unit else None
        if period is None:
            return None
        day = advance_billing_date(today, period, today.day)
        return day, day.day
    if (m := _WEEKDAY_RE.fullmatch(raw)) and m[1] in _WEEKDAYS:
        # «в пятницу» on a Friday is the next one.
        day = today + timedelta(days=(_WEEKDAYS[m[1]] - today.weekday() - 1) % 7 + 1)
        return day, day.day
    if _MONTH_END_RE.fullmatch(raw):
        return next_occurrence_for_day_of_month(31, today), 31

    raw = _DATE_PREPOSITION_RE.sub("", raw)
    if m := _ISO_DATE_RE.fullmatch(raw):
        return _calendar_date(today, m[1], int(m[2]), int(m[3]), nearest)
    if m := _DMY_DATE_RE.fullmatch(raw):
        return _calendar_date(today, m[3], int(m[2]), int(m[1]), nearest)
    if m := _DAY_ONLY_RE.fullmatch(raw):
        number = int(m[1])
        if not 1 <= number <= 31:
            return None
        return next_occurrence_for_day_of_month(number, today), number
    if m := _DAY_MONTH_TEXT_RE.fullmatch(raw):
        number, word, year = m.groups()
    elif m := _MONTH_DAY_TEXT_RE.fullmatch(raw):
        word, number, year = m.groups()
    else:
        return None
    month = MONTH_NAMES_RU.get(word)
    return _calendar_date(today, year, month, int(number), nearest) if month else None


_TIME_RE = re.compile(
    r"^(?:в\s+)?(\d{1,2})(?:\s*[:.\- ]\s*(\d{2})|(\d{2}))?(?:\s*(?:ч|час|часа|часов))?"
    r"(?:\s+(утра|дня|вечера|ночи))?$"
)


def parse_time_input(text: str) -> tuple[int, int] | None:
    """Parse '9', '9:30', '9.30', '0930' or '9 вечера' into (hour, minute)."""
    m = _TIME_RE.fullmatch(_plain(text))
    if not m:
        return None
    hour, minute, part = int(m[1]), int(m[2] or m[3] or 0), m[4]
    if part and not 1 <= hour <= 12:
        part = None
    if (part in {"дня", "вечера"} and hour < 12) or (part in {"утра", "ночи"} and hour == 12):
        hour = (hour + 12) % 24
    return (hour, minute) if hour <= 23 and minute <= 59 else None


def parse_remind_days(text: str) -> list[int] | None:
    """Parse '7, 2, 0', '3' or 'за 10 дней и в день оплаты' into sorted unique ints."""
    raw = re.sub(r"в (?:сам[а-я]* )?день(?: (?:оплаты|списания))?", " 0 ", _plain(text))
    raw = _NUMBER_WORD_RE.sub(lambda m: str(_NUMBER_WORDS[m[0]]), raw)
    raw = re.sub(r"(?<!\S)(?:за (?:день|сутки)|накануне)(?![а-яa-z])", " 1 ", raw)
    raw = re.sub(r"(?<!\d)(?<!\d )недел[яю]", " 7 ", raw)
    raw = re.sub(r"(\d{1,2}) ?недел[а-я]*", lambda m: f" {int(m[1]) * 7} ", raw)
    raw = re.sub(r"(?<![а-яa-z])(?:за|и|дн|дня|день|дней)(?![а-яa-z])", " ", raw)
    parts = [p for p in re.split(r"[\s,;.]+", raw) if p]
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


# ── One line with everything ────────────────────────────────────────────

_MAX_LINE = 250
_MAX_WORDS = 30
_MAX_NAME = 80
_MAX_SPAN = 5
# Numbers that belong to the name of a service: «Microsoft 365 699 12» costs 699.
_NAME_NUMBERS = {
    "365": {"microsoft", "майкрософт", "office", "офис", "ms"},
    "360": {"яндекс", "yandex"},
}
_CARD_WORDS = {"visa", "mastercard", "mir", "мир", "карта", "карты", "картой", "unionpay"}
# «799 руб/мес» → «799 руб в мес»
_PER_RE = re.compile(rf"\s*/\s*(?=(?:{'|'.join(_PERIOD_UNIT_MAP)})(?![а-яёa-z]))", re.IGNORECASE)
_WORD_COMMA_RE = re.compile(r"(?<=[^\d\s]),(?=\S)|,(?=[^\d\s])")
_SEPARATORS = " ,;:—–-•"


@dataclass(slots=True)
class QuickAddDraft:
    name: str
    amount_minor: int
    currency: str
    billing_period: str
    remind_days: list[int]
    # Missing when the line has no date yet.
    next_billing_date: date | None = None
    anchor_day: int | None = None
    payment_method: str = ""
    # Words that could not be used: a mistyped date or a second period.
    unclear: str = ""


@dataclass(slots=True)
class PaymentTerms:
    """What the words after an amount say, in any order."""

    when: tuple[date, int] | None = None
    period: str | None = None
    rest: list[str] = field(default_factory=list)
    unclear: list[str] = field(default_factory=list)
    # A date is there but it does not exist, like «31 апреля».
    mistyped_date: bool = False
    # Nothing unexplained stands between the amount and the date.
    tidy: bool = True


def _is_mistyped_date(phrase: str, following: list[str]) -> bool:
    """Whether the valid beginning of a wrong date was found: «29 февраля» of «29 февраля 2027»."""
    if not following:
        return False
    word = _plain(following[0])
    if phrase.isdecimal():
        return word in MONTH_NAMES_RU
    return phrase[:1].isdigit() and word.isdecimal() and not _find_period(following)[1]


def _find_date(
    words: list[str], today: date, *, nearest: bool, expected: bool
) -> tuple[tuple[date, int] | None, int]:
    """(date, words used) at the start of ``words``; words without a date are a mistake.

    ``expected``: a date usually stands here, so a bare number that is no day is a mistake too.
    """
    for span in range(min(_MAX_SPAN, len(words)), 0, -1):
        phrase = " ".join(words[:span])
        when = parse_date_input(phrase, today, nearest=nearest)
        if when is None:
            continue
        following = words[span:]
        if _is_mistyped_date(phrase, following):
            return None, span + (2 if len(following) > 1 and following[1].isdecimal() else 1)
        if phrase.isdecimal() and following and following[0].isdecimal():
            # «16 12» is 16 December, but «16 3 месяца» is a date and a period.
            day_month = parse_date_input(f"{phrase}.{following[0]}", today, nearest=nearest)
            if day_month and not _find_period(following)[1]:
                return day_month, 2
        return when, span
    word = _plain(words[0])
    looks_like_date = _DMY_DATE_RE.fullmatch(word) or _ISO_DATE_RE.fullmatch(word)
    return None, int(bool(looks_like_date or (expected and word.isdecimal())))


def _is_day_and_period(words: list[str]) -> bool:
    """«25 год» is the 25th of every year: a period would be «25 лет»."""
    return (
        len(words) > 1
        and words[0].isdecimal()
        and words[0] != "1"
        and _plain(words[1]) in {"неделя", "неделю", "месяц", "квартал", "год"}
    )


def _find_period(words: list[str]) -> tuple[str | None, int]:
    """(period, words used) at the start of ``words``; words without a period are a mistake."""
    if _is_day_and_period(words):
        return None, 0
    for span in range(min(_MAX_SPAN, len(words)), 0, -1):
        phrase = " ".join(words[:span])
        if _looks_like_period(phrase):
            return parse_period_input(phrase), span
    return None, 0


def parse_terms(words: list[str], today: date, period: str = "") -> PaymentTerms:
    """``period`` is what the payment has when the words do not say another one."""
    terms = _read_terms(words, today, nearest=True)
    if (terms.period or period) == BillingPeriod.ONCE:
        # Regular charges go on from a date that has just passed, one payment does not.
        return _read_terms(words, today, nearest=False)
    return terms


def _read_terms(words: list[str], today: date, *, nearest: bool) -> PaymentTerms:
    terms = PaymentTerms()
    while words:
        period, period_span = _find_period(words)
        when, date_span = (None, 0)
        if terms.when is None:
            when, date_span = _find_date(
                words, today, nearest=nearest, expected=not terms.rest
            )
        span = max(date_span, period_span)
        if span == 0:
            if terms.when is not None and not terms.rest and words[0].isdecimal():
                terms.tidy = False
            terms.rest.append(words[0])
            span = 1
        elif date_span == span:
            terms.when = when
            if when is None:
                terms.unclear.extend(words[:span])
                terms.mistyped_date = span > 1 or not words[0].isdecimal()
            readable = when is not None or terms.mistyped_date
            terms.tidy = terms.tidy and readable and not terms.rest
        elif period is None or terms.period is not None:
            terms.unclear.extend(words[:span])
        else:
            terms.period = period
        words = words[span:]
    return terms


def _split_words(text: str) -> tuple[list[str], list[str]]:
    """The words as typed and the same words without the punctuation around them."""
    typed: list[str] = []
    text = _WORD_COMMA_RE.sub(", ", _PER_RE.sub(" в ", text.replace(";", " ")))
    for word in text.split():
        if word.strip(_SEPARATORS):
            typed.append(word)
        elif typed:
            typed[-1] += f" {word}"
    return typed, [word.strip(_SEPARATORS) for word in typed]


def parse_price(
    text: str, today: date, period: str = ""
) -> tuple[int, str | None, PaymentTerms] | None:
    """An answer about the price that may also name the period and the date: «799 руб/мес, 16»."""
    if len(text) > _MAX_LINE:
        return None
    _, words = _split_words(text)
    for width in range(min(_MAX_SPAN, len(words)), 0, -1):
        amount = parse_amount_and_currency(" ".join(words[:width]))
        if amount is not None:
            terms = parse_terms(words[width:], today, period)
            if not terms.rest and not terms.unclear:
                return *amount, terms
    return None


def parse_when(text: str, today: date, period: str = "") -> PaymentTerms | None:
    """An answer about the date that may also name the period: «16 числа каждого месяца»."""
    if len(text) > _MAX_LINE:
        return None
    terms = parse_terms(_split_words(text)[1], today, period)
    return terms if terms.when and not terms.rest and not terms.unclear else None


def _date_in_name(
    words: list[str], today: date, *, nearest: bool
) -> tuple[tuple[date, int] | None, int, int]:
    """(date, first and last word of the name): «Аренда 5 числа 50000», «завтра интернет 600»."""
    count = len(words)
    for span in range(min(4, count - 1), 0, -1):
        for phrase, first, last in ((words[-span:], 0, count - span), (words[:span], span, count)):
            text = _plain(" ".join(phrase))
            if text.isdecimal() or text in _WEEKDAYS:
                continue
            if when := parse_date_input(text, today, nearest=nearest):
                return when, first, last
    return None, 0, count


def _clean_name(words: list[str]) -> str:
    while words and words[-1].lower() in {"за", "по"}:
        words = words[:-1]
    if words and words[0].lower() == "за":
        words = words[1:]
    return " ".join(words).strip(_SEPARATORS)


def _is_part_of_name(words: list[str], index: int) -> bool:
    """A number that is not a price: «Microsoft 365», «Visa 4029»."""
    if not index:
        return False
    word, before = words[index], words[index - 1].lower()
    return before in _NAME_NUMBERS.get(word, ()) or (
        index > 1 and before in _CARD_WORDS and word.isdecimal() and len(word) == 4
    )


def parse_quick_add(text: str, today: date, default_currency: str) -> QuickAddDraft | None:
    """Read a payment written in one line. None when there is no name or no amount.

    Every number is tried as the price and the best reading wins, so numbers in a service name
    stay in its name. The date may be missing: the card asks for it.
    """
    line, separator, method_text = text.partition("|")
    if len(line) > _MAX_LINE:
        return None
    typed, words = _split_words(line)
    if len(words) > _MAX_WORDS:
        return None
    best = None
    for start in range(len(words)):
        if _is_part_of_name(words, start):
            continue
        for end in range(min(start + _MAX_SPAN, len(words)), start, -1):
            amount = parse_amount_and_currency(" ".join(words[start:end]))
            if amount is None:
                continue
            terms = parse_terms(words[end:], today)
            first, last = 0, start
            if start and terms.when is None and not terms.mistyped_date:
                terms.when, first, last = _date_in_name(
                    words[:start], today, nearest=terms.period != BillingPeriod.ONCE
                )
            name = _clean_name(typed[first:last])
            if not start:  # «799 ₽ Netflix 16»
                name, terms.rest, terms.tidy = _clean_name(terms.rest), [], True
            dated = terms.when is not None or terms.mistyped_date
            has_currency = amount[1] is not None
            if (
                not any(char.isalpha() for char in name)
                or len(name) > _MAX_NAME
                or not (start or dated or has_currency)
            ):
                continue
            tidy = terms.tidy and (dated or not terms.rest)
            score = (dated, start > 0, has_currency, tidy, -start, end - start)
            if best is None or score > best[0]:
                best = (score, name, amount, terms, "".join(words[start:end]).isdecimal())
    if best is None:
        return None
    _, name, (amount_minor, currency), terms, bare_number = best
    if terms.when is None and not terms.mistyped_date and bare_number and amount_minor < 1000:
        return None  # «Дом 2» is only a name.

    unclear = list(terms.unclear)
    method_words = method_text.split() if separator else terms.rest
    method = parse_payment_method(" ".join(method_words))
    if method is None or (not separator and terms.when is None and len(method_words) > 3):
        method = ""
        unclear += method_words
    if separator:
        unclear += terms.rest
    period = terms.period or BillingPeriod.MONTHLY
    when, anchor_day = terms.when or (None, None)
    return QuickAddDraft(
        name=name,
        amount_minor=amount_minor,
        currency=currency or default_currency,
        billing_period=period,
        remind_days=default_remind_days(period),
        next_billing_date=when,
        anchor_day=anchor_day,
        payment_method=method,
        unclear=" ".join(unclear),
    )
