from __future__ import annotations

import calendar
import re
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from payping.models import period_spec, plural_ru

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
    """«16 дек» or, when ``full``, «16 декабря».

    The year is added unless ``today`` makes it obvious: in December «5 января» is the next one.
    """
    text = f"{d.day} {(MONTHS_GENITIVE_RU if full else MONTHS_SHORT_RU)[d.month]}"
    if today is not None and (d.year == today.year or abs(days_until(d, today)) <= 180):
        return text
    return f"{text} {d.year}"


def format_days_left_ru(days: int) -> str:
    """«сегодня», «завтра», «через 5 дней», «вчера», «3 дня назад»."""
    named = {-1: "вчера", 0: "сегодня", 1: "завтра", 2: "послезавтра"}
    if days in named:
        return named[days]
    count = abs(days)
    amount = f"{count} {plural_ru(count, 'день', 'дня', 'дней')}"
    return f"через {amount}" if days > 0 else f"{amount} назад"


def format_day_ru(d: date, today: date) -> str:
    """A relative word never goes without the date: «завтра, 17 декабря»."""
    return f"{format_days_left_ru(days_until(d, today))}, {format_date_ru(d, today, full=True)}"


def format_moment_ru(moment: datetime, today: date | None = None) -> str:
    """«в 15:05» for a local time of ``today``, «23 декабря в 10:00» for any other day."""
    if today is None or moment.date() != today:
        return f"{format_date_ru(moment.date(), today or moment.date(), full=True)} в {moment:%H:%M}"
    return f"в {moment:%H:%M}"


def date_examples_ru(today: date) -> str:
    """How a date can be typed. The examples are ahead, so any of them is a good answer."""
    day = next_occurrence_for_day_of_month(16, today)
    return (
        f"<code>16</code>, <code>{day:%d.%m}</code> или "
        f"<code>{format_date_ru(day, today, full=True)}</code>"
    )


def format_remind_days_ru(days_list: list[int]) -> str:
    """«за 7 дней, за 2 дня и в день оплаты»."""
    if not days_list:
        return "выключены"
    *first, last = (
        "в день оплаты" if d == 0 else f"за {d} {plural_ru(d, 'день', 'дня', 'дней')}"
        for d in sorted(set(days_list), reverse=True)
    )
    return f"{', '.join(first)} и {last}" if first else last


_UTC_OFFSET_RE = re.compile(
    r"^(?:(?:utc|gmt|утц|мск|msk)\s*)?([+-])\s*(\d{1,2})(?::(\d{2}))?$", re.IGNORECASE
)

# Zones by the name shown in settings. Every name can also be typed, along with the aliases.
_ZONES: dict[str, tuple[str, ...]] = {
    "Europe/Moscow": (
        "Москва", "мск", "msk", "moscow", "Санкт-Петербург", "спб", "питер", "Казань",
        "Нижний Новгород", "Ростов-на-Дону", "Ростов", "Краснодар", "Сочи", "Воронеж", "Россия",
    ),
    "Europe/Kaliningrad": ("Калининград",),
    "Europe/Samara": ("Самара", "Ижевск", "Тольятти"),
    "Europe/Saratov": ("Саратов",),
    "Europe/Ulyanovsk": ("Ульяновск",),
    "Europe/Astrakhan": ("Астрахань",),
    "Europe/Volgograd": ("Волгоград",),
    "Asia/Yekaterinburg": ("Екатеринбург", "екб", "Уфа", "Челябинск", "Пермь", "Тюмень", "Сургут"),
    "Asia/Omsk": ("Омск",),
    "Asia/Novosibirsk": ("Новосибирск", "нск"),
    "Asia/Tomsk": ("Томск",),
    "Asia/Barnaul": ("Барнаул",),
    "Asia/Novokuznetsk": ("Новокузнецк", "Кемерово"),
    "Asia/Krasnoyarsk": ("Красноярск",),
    "Asia/Irkutsk": ("Иркутск", "Улан-Удэ"),
    "Asia/Chita": ("Чита",),
    "Asia/Yakutsk": ("Якутск", "Благовещенск"),
    "Asia/Vladivostok": ("Владивосток", "Хабаровск"),
    "Asia/Magadan": ("Магадан",),
    "Asia/Sakhalin": ("Южно-Сахалинск", "Сахалин"),
    "Asia/Kamchatka": ("Петропавловск-Камчатский", "Камчатка"),
    "Europe/Minsk": ("Минск", "Беларусь"),
    "Europe/Kyiv": ("Киев", "Київ", "Украина", "Одесса", "Львов", "Харьков"),
    "Europe/Chisinau": ("Кишинёв", "Молдова"),
    "Asia/Almaty": ("Алматы", "Астана", "Казахстан", "almaty"),
    "Asia/Tashkent": ("Ташкент", "Узбекистан", "Самарканд"),
    "Asia/Bishkek": ("Бишкек", "Киргизия", "Кыргызстан"),
    "Asia/Dushanbe": ("Душанбе", "Таджикистан"),
    "Asia/Ashgabat": ("Ашхабад", "Туркменистан"),
    "Asia/Tbilisi": ("Тбилиси", "Грузия", "Батуми", "tbilisi"),
    "Asia/Yerevan": ("Ереван", "Армения", "yerevan"),
    "Asia/Baku": ("Баку", "Азербайджан"),
    "Europe/Belgrade": ("Белград", "Сербия", "Нови-Сад", "belgrade"),
    "Europe/Podgorica": ("Подгорица", "Черногория", "Будва"),
    "Europe/Istanbul": ("Стамбул", "Турция", "Анталья", "istanbul"),
    "Asia/Nicosia": ("Кипр", "Лимассол", "Никосия"),
    "Europe/Athens": ("Афины", "Греция"),
    "Europe/Sofia": ("София", "Болгария"),
    "Europe/Bucharest": ("Бухарест", "Румыния"),
    "Europe/Riga": ("Рига", "Латвия"),
    "Europe/Vilnius": ("Вильнюс", "Литва"),
    "Europe/Tallinn": ("Таллин", "Эстония"),
    "Europe/Helsinki": ("Хельсинки", "Финляндия"),
    "Europe/Warsaw": ("Варшава", "Польша"),
    "Europe/Prague": ("Прага", "Чехия"),
    "Europe/Budapest": ("Будапешт", "Венгрия"),
    "Europe/Vienna": ("Вена", "Австрия"),
    "Europe/Berlin": ("Берлин", "Германия", "berlin"),
    "Europe/Zurich": ("Цюрих", "Женева", "Швейцария"),
    "Europe/Amsterdam": ("Амстердам", "Нидерланды"),
    "Europe/Brussels": ("Брюссель", "Бельгия"),
    "Europe/Paris": ("Париж", "Франция", "paris"),
    "Europe/Rome": ("Рим", "Милан", "Италия"),
    "Europe/Madrid": ("Мадрид", "Барселона", "Валенсия", "Испания"),
    "Europe/Lisbon": ("Лиссабон", "Португалия"),
    "Europe/Stockholm": ("Стокгольм", "Швеция"),
    "Europe/Oslo": ("Осло", "Норвегия"),
    "Europe/Copenhagen": ("Копенгаген", "Дания"),
    "Europe/Dublin": ("Дублин", "Ирландия"),
    "Europe/London": ("Лондон", "Англия", "london"),
    "Asia/Jerusalem": ("Тель-Авив", "Израиль", "Иерусалим"),
    "Asia/Dubai": ("Дубай", "ОАЭ", "Абу-Даби", "dubai"),
    "Asia/Kolkata": ("Дели", "Индия", "Гоа", "Мумбаи"),
    "Asia/Colombo": ("Шри-Ланка", "Коломбо"),
    "Asia/Bangkok": ("Бангкок", "Таиланд", "Пхукет", "Паттайя", "bangkok"),
    "Asia/Ho_Chi_Minh": ("Хошимин", "Вьетнам", "Нячанг", "Дананг"),
    "Asia/Jakarta": ("Джакарта",),
    "Asia/Makassar": ("Бали",),
    "Asia/Shanghai": ("Пекин", "Шанхай", "Китай"),
    "Asia/Hong_Kong": ("Гонконг",),
    "Asia/Singapore": ("Сингапур",),
    "Asia/Seoul": ("Сеул",),
    "Asia/Tokyo": ("Токио", "Япония"),
    "Australia/Sydney": ("Сидней",),
    "America/New_York": ("Нью-Йорк", "Майами", "Бостон", "new york"),
    "America/Toronto": ("Торонто",),
    "America/Chicago": ("Чикаго",),
    "America/Los_Angeles": ("Лос-Анджелес", "Сан-Франциско", "Сиэтл"),
    "America/Mexico_City": ("Мехико",),
    "America/Argentina/Buenos_Aires": ("Буэнос-Айрес", "Аргентина"),
    "America/Sao_Paulo": ("Сан-Паулу",),
}

# Offsets that are not whole hours have no Etc/GMT zone.
_FRACTIONAL_OFFSETS: dict[int, str] = {
    210: "Asia/Tehran",
    270: "Asia/Kabul",
    330: "Asia/Kolkata",
    345: "Asia/Kathmandu",
    390: "Asia/Yangon",
    570: "Australia/Darwin",
}


def _city_key(name: str) -> str:
    return " ".join(name.lower().replace("ё", "е").replace("-", " ").split())


_CITY_ALIASES: dict[str, str] = {
    _city_key(name): zone for zone, names in _ZONES.items() for name in names
}


def _known_zone(name: str) -> str | None:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    return name


def parse_timezone_input(raw: str) -> str | None:
    text = raw.strip()
    if not text or len(text) > 128:
        return None
    low = text.lower()
    city = _CITY_ALIASES.get(_city_key(text))
    if city:
        return city
    if low in {"utc", "gmt", "utc+0", "utc-0", "0"}:
        return "UTC"
    m = _UTC_OFFSET_RE.match(text)
    if m:
        minutes = int(m.group(2)) * 60 + int(m.group(3) or 0)
        if m.group(1) == "-":
            minutes = -minutes
        if low.startswith(("мск", "msk")):
            minutes += 180
        if minutes % 60:
            return _FRACTIONAL_OFFSETS.get(minutes)
        hours = minutes // 60
        if hours == 0:
            return "UTC"
        if not -12 <= hours <= 14:
            return None
        # POSIX Etc/GMT uses the inverted sign: Etc/GMT-3 == UTC+3
        return _known_zone(f"Etc/GMT{-hours:+d}")
    if not re.fullmatch(r"[A-Za-z0-9_+/-]+", text):
        return None
    return _known_zone(text)


def space_zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return ZoneInfo("Europe/Moscow")


def utc_offset_label(tz_name: str, at: datetime | None = None) -> str:
    """The current offset of a zone: «+3», «+5:30»; empty for UTC itself."""
    moment = (at or datetime.now(UTC)).astimezone(space_zone(tz_name))
    minutes = int((moment.utcoffset() or timedelta(0)).total_seconds() // 60)
    if not minutes:
        return ""
    hours, rest = divmod(abs(minutes), 60)
    return f"{'+' if minutes > 0 else '-'}{hours}" + (f":{rest:02d}" if rest else "")


def timezone_label(tz_name: str, at: datetime | None = None) -> str:
    """«Самара (UTC+4)» for known cities, otherwise the zone name with its offset."""
    offset = f"UTC{utc_offset_label(tz_name, at)}"
    if tz_name == "UTC" or tz_name.startswith("Etc/GMT"):
        return offset
    names = _ZONES.get(tz_name)
    return f"{names[0] if names else tz_name} ({offset})"
