from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from payping.dates import (
    add_months,
    advance_billing_date,
    next_occurrence_for_day_of_month,
    parse_timezone_input,
    roll_forward_to_date,
)
from payping.models import BillingPeriod


def test_add_months_preserves_anchor_day_across_february() -> None:
    jan31 = date(2026, 1, 31)
    feb = add_months(jan31, 1, anchor_day=31)
    assert feb == date(2026, 2, 28)
    mar = add_months(feb, 1, anchor_day=31)
    assert mar == date(2026, 3, 31)


def test_add_months_leap_year() -> None:
    jan31 = date(2028, 1, 31)
    assert add_months(jan31, 1, anchor_day=31) == date(2028, 2, 29)


def test_advance_billing_date_all_periods() -> None:
    d = date(2026, 12, 16)
    assert advance_billing_date(d, BillingPeriod.MONTHLY, 16) == date(2027, 1, 16)
    assert advance_billing_date(d, BillingPeriod.EVERY_30D, 16) == date(2027, 1, 15)
    assert advance_billing_date(d, BillingPeriod.EVERY_28D, 16) == date(2027, 1, 13)
    assert advance_billing_date(d, BillingPeriod.WEEKLY, 16) == date(2026, 12, 23)
    assert advance_billing_date(d, BillingPeriod.QUARTERLY, 16) == date(2027, 3, 16)
    assert advance_billing_date(d, BillingPeriod.YEARLY, 16) == date(2027, 12, 16)
    assert advance_billing_date(d, BillingPeriod.ONCE, 16) == d


def test_roll_forward_overdue_preserves_anchor() -> None:
    rolled = roll_forward_to_date(
        date(2026, 1, 31),
        BillingPeriod.MONTHLY,
        anchor_day=31,
        reference_date=date(2026, 4, 15),
    )
    assert rolled == date(2026, 4, 30)


def test_next_occurrence_for_day_of_month() -> None:
    today = date(2026, 12, 5)
    assert next_occurrence_for_day_of_month(16, today) == date(2026, 12, 16)
    assert next_occurrence_for_day_of_month(5, today) == date(2026, 12, 5)
    assert next_occurrence_for_day_of_month(3, today) == date(2027, 1, 3)


def test_parse_timezone_utc_offset_sign_is_correct() -> None:
    tz_plus3 = parse_timezone_input("UTC+3")
    assert tz_plus3 is not None
    dt = datetime(2026, 12, 5, 12, 0, tzinfo=UTC).astimezone(ZoneInfo(tz_plus3))
    assert dt.utcoffset() == timedelta(hours=3)

    tz_minus5 = parse_timezone_input("-5")
    assert tz_minus5 is not None
    dt2 = datetime(2026, 12, 5, 12, 0, tzinfo=UTC).astimezone(ZoneInfo(tz_minus5))
    assert dt2.utcoffset() == timedelta(hours=-5)

    assert parse_timezone_input("Алматы") == "Asia/Almaty"
    assert parse_timezone_input("Europe/Belgrade") == "Europe/Belgrade"
    assert parse_timezone_input("Mars/Olympus") is None
