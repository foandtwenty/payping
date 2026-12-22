from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum


class BillingPeriod(StrEnum):
    MONTHLY = "monthly"
    EVERY_30D = "every_30d"
    EVERY_28D = "every_28d"
    WEEKLY = "weekly"
    QUARTERLY = "quarterly"
    YEARLY = "yearly"
    ONCE = "once"


PERIOD_LABELS: dict[str, str] = {
    BillingPeriod.MONTHLY: "Каждый месяц",
    BillingPeriod.EVERY_30D: "Раз в 30 дней",
    BillingPeriod.EVERY_28D: "Раз в 28 дней",
    BillingPeriod.WEEKLY: "Раз в неделю",
    BillingPeriod.QUARTERLY: "Раз в 3 месяца",
    BillingPeriod.YEARLY: "Раз в год",
    BillingPeriod.ONCE: "Разовый платёж",
}

PERIOD_PICKER_PRESETS: tuple[tuple[str, str], ...] = (
    (BillingPeriod.MONTHLY, "Каждый месяц"),
    (BillingPeriod.YEARLY, "Раз в год"),
    (BillingPeriod.QUARTERLY, "Раз в 3 месяца"),
    ("every:6:months", "Раз в 6 месяцев"),
    (BillingPeriod.WEEKLY, "Раз в неделю"),
    (BillingPeriod.EVERY_30D, "Раз в 30 дней"),
)

CUSTOM_PERIOD_LIMITS: dict[str, int] = {
    "days": 3650,
    "weeks": 520,
    "months": 120,
    "years": 10,
}

_FIXED_PERIOD_SPECS: dict[str, tuple[int, str]] = {
    BillingPeriod.MONTHLY: (1, "months"),
    BillingPeriod.QUARTERLY: (3, "months"),
    BillingPeriod.YEARLY: (1, "years"),
    BillingPeriod.WEEKLY: (1, "weeks"),
    BillingPeriod.EVERY_30D: (30, "days"),
    BillingPeriod.EVERY_28D: (28, "days"),
}

_STANDARD_PERIOD_ALIASES: dict[tuple[int, str], str] = {
    spec: code for code, spec in _FIXED_PERIOD_SPECS.items()
}


def period_spec(period: str) -> tuple[int, str] | None:
    """Return (count, unit) for any recurring period, or None for ONCE / invalid."""
    if period in _FIXED_PERIOD_SPECS:
        return _FIXED_PERIOD_SPECS[period]
    if period == BillingPeriod.ONCE:
        return None
    parts = period.split(":")
    if (
        len(parts) == 3
        and parts[0] == "every"
        and len(parts[1]) <= 4
        and parts[1].isascii()
        and parts[1].isdecimal()
    ):
        count, unit = int(parts[1]), parts[2]
        limit = CUSTOM_PERIOD_LIMITS.get(unit)
        if limit is not None and 1 <= count <= limit:
            return count, unit
    return None


def make_custom_period(count: int, unit: str) -> str | None:
    limit = CUSTOM_PERIOD_LIMITS.get(unit)
    if limit is None or not (1 <= count <= limit):
        return None
    return _STANDARD_PERIOD_ALIASES.get((count, unit), f"every:{count}:{unit}")


def is_valid_period(period: str) -> bool:
    return period == BillingPeriod.ONCE or period_spec(period) is not None


def plural_ru(n: int, one: str, few: str, many: str) -> str:
    """The word form for a number: 1 день, 2 дня, 5 дней."""
    mod10, mod100 = n % 10, n % 100
    if mod10 == 1 and mod100 != 11:
        return one
    if 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
        return few
    return many


def format_period_label(period: str) -> str:
    if period in PERIOD_LABELS:
        return PERIOD_LABELS[period]
    spec = period_spec(period)
    if spec is None:
        return period
    count, unit = spec
    if unit == "days":
        if count == 1:
            return "Каждый день"
        return f"Каждые {count} {plural_ru(count, 'день', 'дня', 'дней')}"
    if unit == "weeks":
        if count == 1:
            return "Раз в неделю"
        return f"Раз в {count} {plural_ru(count, 'неделю', 'недели', 'недель')}"
    if unit == "months":
        if count == 1:
            return "Каждый месяц"
        return f"Каждые {count} {plural_ru(count, 'месяц', 'месяца', 'месяцев')}"
    if count == 1:
        return "Раз в год"
    return f"Каждые {count} {plural_ru(count, 'год', 'года', 'лет')}"


def format_period_button(period: str) -> str:
    """Compact <=15-char label of the current period; › hints that it opens a picker."""
    if period == BillingPeriod.ONCE:
        return "Разово ›"
    spec = period_spec(period)
    if spec is None:
        return format_period_label(period)[:13] + " ›"
    count, unit = spec
    if count == 1:
        word = {
            "days": "Ежедневно",
            "weeks": "Еженедельно",
            "months": "Ежемесячно",
            "years": "Ежегодно",
        }[unit]
        return f"{word} ›"
    short = {"days": "дн.", "weeks": "нед.", "months": "мес.", "years": "г."}[unit]
    label = f"Раз в {count} {short} ›"
    return label if len(label) <= 15 else f"{count} {short} ›"


CURRENCIES: dict[str, str] = {
    "RUB": "₽",
    "USD": "$",
    "EUR": "€",
    "KZT": "₸",
    "BYN": "BYN",
    "RSD": "RSD",
    "TRY": "₺",
    "GBP": "£",
    "UAH": "₴",
    "AED": "AED",
    "GEL": "₾",
    "AMD": "֏",
    "CNY": "¥",
}

ALL_CURRENCIES: tuple[str, ...] = tuple(CURRENCIES.keys())

TIMEZONE_PRESETS: tuple[tuple[str, str], ...] = (
    ("Москва", "Europe/Moscow"),
    ("Минск", "Europe/Minsk"),
    ("Алматы", "Asia/Almaty"),
    ("Белград", "Europe/Belgrade"),
    ("Тбилиси", "Asia/Tbilisi"),
    ("Дубай", "Asia/Dubai"),
)

REMINDER_HOUR_PRESETS: tuple[int, ...] = (8, 9, 10, 11, 12, 15, 18, 20, 21)


def currency_symbol(code: str) -> str:
    return CURRENCIES.get(code.upper(), code.upper())


def format_money(amount_minor: int, currency: str, *, whole: bool = False) -> str:
    """Format integer minor units (x100) nicely for Russian UI, e.g. 2000 -> '20 $'."""
    negative = amount_minor < 0
    abs_minor = abs(amount_minor)
    if whole and abs_minor >= 50:
        rounded_whole = (abs_minor + 50) // 100
        whole_str = f"{rounded_whole:,}".replace(",", "\u00a0")
        sign = "-" if negative else ""
        return f"{sign}{whole_str}\u00a0{currency_symbol(currency)}"
    major, frac = divmod(abs_minor, 100)
    whole_str = f"{major:,}".replace(",", "\u00a0")
    num = whole_str if frac == 0 else f"{whole_str}.{frac:02d}"
    sign = "-" if negative else ""
    return f"{sign}{num}\u00a0{currency_symbol(currency)}"


def default_remind_days(period: str) -> list[int]:
    spec = period_spec(period)
    if spec is None:
        return [2, 0]
    count, unit = spec
    approx_days = count * {"days": 1, "weeks": 7, "months": 30, "years": 365}[unit]
    if approx_days >= 90:
        return [7, 2, 0]
    if approx_days <= 2:
        return [0]
    if approx_days <= 6:
        return [1, 0]
    return [2, 0]


@dataclass(slots=True)
class Space:
    chat_id: int
    chat_type: str
    title: str
    thread_id: int | None
    timezone: str
    reminder_hour: int
    reminder_minute: int
    base_currency: str
    group_edit_policy: str
    is_active: bool
    invite_token: str
    created_at: str
    updated_at: str
    # "home", "separate" or None while the chat keeps the default.
    reminder_mode: str | None = None

    @property
    def is_group(self) -> bool:
        return self.chat_type in {"group", "supergroup"}

    @property
    def reminders_on_home(self) -> bool:
        """Reminders bring the main screen back instead of adding a message of their own.

        A group's screen is shared and gets buried in the conversation, so groups always
        receive a separate message.
        """
        return not self.is_group and self.reminder_mode != "separate"


@dataclass(slots=True)
class Subscription:
    id: int
    chat_id: int
    created_by_user_id: int
    created_by_name: str
    name: str
    amount_minor: int
    currency: str
    billing_period: str
    next_billing_date: date
    anchor_day: int
    remind_days: list[int]
    payment_method: str
    note: str
    promo_end_date: date | None
    promo_after_amount_minor: int | None
    is_paused: bool
    created_at: str
    updated_at: str

    is_archived: bool = False
    manual_payment: bool = False
    archived_was_paused: bool = False
    # A one-off payment already marked as paid. It is stored as paused.
    is_settled: bool = False

    def amount_on(self, due: date) -> int:
        if (
            self.promo_end_date is not None
            and due > self.promo_end_date
            and self.promo_after_amount_minor is not None
        ):
            return self.promo_after_amount_minor
        return self.amount_minor

    @property
    def requires_confirmation(self) -> bool:
        return self.manual_payment or not self.is_recurring

    @property
    def is_recurring(self) -> bool:
        return self.billing_period != BillingPeriod.ONCE


@dataclass(slots=True)
class Screen:
    """The one message of a chat (or topic) that commands and buttons keep updating."""

    message_id: int
    owner_id: int | None = None
    # The usual place of the screen while a copy sent below, with a notification, is in use.
    anchor_id: int | None = None
    # Has no relative dates, so it is never refreshed in the background.
    is_static: bool = False
    sent_at: datetime | None = None
    # When the content was written: its «завтра» is wrong on any other day.
    shown_at: datetime | None = None


@dataclass(slots=True)
class ReminderMessage:
    """The current separate reminder of a chat. There is at most one."""

    chat_id: int
    message_id: int
    sent_at: datetime
    # JSON: the day it was written for, its payments and other messages to remove with it.
    content: str


@dataclass(slots=True)
class DueReminderItem:
    sub: Subscription
    days_before: int
    kind: str  # "billing" | "overdue" | "promo"

    @property
    def due(self) -> date:
        day = self.sub.promo_end_date if self.kind == "promo" else self.sub.next_billing_date
        assert day is not None
        return day

    @property
    def order(self) -> tuple[int, int, int]:
        """What comes first in the text and in the buttons under it."""
        kinds = ("billing", "overdue", "promo")
        return kinds.index(self.kind), self.days_before, self.sub.id


@dataclass(slots=True)
class ReminderState:
    # (payment id, date reminded about, days before it, kind) for the current dates only.
    sent: set[tuple[int, str, int, str]] = field(default_factory=set)
    # Payment id → when to repeat the reminder.
    snoozed: dict[int, datetime] = field(default_factory=dict)


@dataclass(slots=True)
class SnoozedReminder:
    id: int
    subscription_id: int
    chat_id: int
    fire_at_utc: datetime
    fired: bool


def validated_rates(raw: object, base: str) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    rates = {
        code.upper(): float(rate)
        for code, rate in raw.items()
        if isinstance(code, str) and type(rate) in (int, float) and 0 < rate <= sys.float_info.max
    }
    return rates if rates.get(base.upper()) == 1 else None


@dataclass(slots=True)
class FxRatesSnapshot:
    base: str
    rates: dict[str, float]
    fetched_at_utc: datetime
    is_fallback: bool = False


@dataclass(slots=True)
class UpcomingBucket:
    count: int = 0
    by_currency: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class TotalsReport:
    active_recurring_count: int
    paused_count: int
    once_count: int
    base_currency: str
    monthly_by_currency: dict[str, int]
    yearly_by_currency: dict[str, int]
    total_base_monthly: int | None
    total_base_yearly: int | None
    unconverted_currencies: list[str]
    upcoming_7d: UpcomingBucket
    upcoming_30d: UpcomingBucket
    by_payment_method: dict[str, dict[str, int]]
    monthly_base_by_payment_method: dict[str, int | None]
    rates_date: date | None
    rates_is_fallback: bool
