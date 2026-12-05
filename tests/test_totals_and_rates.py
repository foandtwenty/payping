from __future__ import annotations

from datetime import UTC, date, datetime

from payping.formatting import format_totals_text
from payping.models import BillingPeriod, FxRatesSnapshot, Space, Subscription, format_money
from payping.rates import compute_totals


def _make_sub(
    sub_id: int,
    name: str,
    amount_minor: int,
    currency: str,
    period: str,
    next_date: date,
    payment_method: str = "",
) -> Subscription:
    return Subscription(
        id=sub_id,
        chat_id=1,
        created_by_user_id=1,
        created_by_name="Kirill",
        name=name,
        amount_minor=amount_minor,
        currency=currency,
        billing_period=period,
        next_billing_date=next_date,
        anchor_day=next_date.day,
        remind_days=[2, 0],
        payment_method=payment_method,
        note="",
        promo_end_date=None,
        promo_after_amount_minor=None,
        is_paused=False,
        created_at="2026-12-01T00:00:00+00:00",
        updated_at="2026-12-01T00:00:00+00:00",
    )


def test_compute_totals_multi_currency_portfolio() -> None:
    today = date(2026, 12, 5)
    subs = [
        _make_sub(1, "ChatGPT", 2000, "USD", BillingPeriod.MONTHLY, date(2026, 12, 16), "Card A"),
        _make_sub(2, "Google One", 99000, "KZT", BillingPeriod.MONTHLY, date(2026, 12, 16), "Card A"),
        _make_sub(3, "Spotify Duo", 749, "USD", BillingPeriod.MONTHLY, date(2026, 12, 18), "Card A"),
        _make_sub(4, "Cloud VPS", 430, "USD", BillingPeriod.MONTHLY, date(2026, 12, 18), "Card A"),
        _make_sub(5, "Claude", 2000, "USD", BillingPeriod.MONTHLY, date(2026, 12, 23), "Card B"),
        _make_sub(6, "Домен example.org", 1184, "USD", BillingPeriod.YEARLY, date(2027, 11, 19), ""),
    ]
    fx = FxRatesSnapshot(
        base="USD",
        rates={"USD": 1.0, "RUB": 100.0, "KZT": 500.0},
        fetched_at_utc=datetime(2026, 12, 5, 9, 0, tzinfo=UTC),
    )

    report = compute_totals(subs, "RUB", today, fx)
    assert report.active_recurring_count == 6
    assert report.yearly_by_currency["USD"] == 63332  # $633.32/yr
    assert report.monthly_by_currency["USD"] == 5278  # $52.78/mo
    assert report.monthly_by_currency["KZT"] == 99000  # 990 KZT/mo
    assert report.upcoming_7d.count == 0
    assert report.upcoming_30d.count == 5
    assert report.upcoming_30d.by_currency["USD"] == 5179  # $51.79 in Dec
    assert report.upcoming_30d.by_currency["KZT"] == 99000
    assert report.by_payment_method["Card A"]["USD"] == 3179
    assert report.by_payment_method["Card A"]["KZT"] == 99000
    assert report.by_payment_method["Card B"]["USD"] == 2000
    assert report.total_base_monthly is not None
    assert report.total_base_monthly > 500000  # > 5000 RUB

    space = Space(
        chat_id=1,
        chat_type="private",
        title="User",
        thread_id=None,
        timezone="Europe/Moscow",
        reminder_hour=10,
        reminder_minute=0,
        base_currency="RUB",
        group_edit_policy="all",
        is_active=True,
        invite_token="abc",
        created_at="2026-12-01T00:00:00+00:00",
        updated_at="2026-12-01T00:00:00+00:00",
    )
    rendered = format_totals_text(report, space)
    assert "Card A" in rendered
    assert "Card B" in rendered
    assert format_money(749, "USD") == "7.49\u00a0$"
    assert format_money(2000, "USD") == "20\u00a0$"
