from __future__ import annotations

import csv
from datetime import UTC, date, datetime, time
from io import StringIO

from payping.export import build_subscriptions_csv, build_subscriptions_ics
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


def test_csv_exports_user_fields_as_text() -> None:
    sub = _make_sub(1, "+ Тариф", 10050, "RUB", BillingPeriod.MONTHLY, date(2027, 1, 31))
    sub.payment_method = " ＠карта"
    sub.note = '\tзаметка; "кавычки"\r\nвторая строка'
    plain = _make_sub(2, "Обычное название", 200, "RUB", BillingPeriod.ONCE, date(2027, 1, 31))

    payload = build_subscriptions_csv([sub, plain])
    assert payload.startswith(b"\xef\xbb\xbf")
    row, plain_row = csv.DictReader(StringIO(payload.decode("utf-8-sig"), newline=""), delimiter=";")
    assert row["Название"] == "'" + sub.name
    assert row["Способ оплаты"] == "'" + sub.payment_method
    assert row["Заметка"] == "'" + sub.note
    assert row["Сумма"] == "100,50" and row["Статус"] == "Активен"
    assert plain_row["Название"] == plain.name
    plain.is_paused = plain.is_settled = True
    payload = build_subscriptions_csv([plain]).decode("utf-8-sig")
    (settled_row,) = csv.DictReader(StringIO(payload, newline=""), delimiter=";")
    assert settled_row["Статус"] == "Оплачен"


def test_ics_clamps_month_end_and_changes_price_after_inclusive_promo() -> None:
    sub = _make_sub(1, "Длинное название " * 5, 10000, "RUB", BillingPeriod.MONTHLY, date(2027, 1, 31))
    sub.promo_end_date = date(2027, 2, 28)
    sub.promo_after_amount_minor = 20000
    sub.note = "Строка 1\rСтрока 2"

    payload = build_subscriptions_ics([sub])
    assert all(len(line) <= 75 for line in payload.split(b"\r\n"))
    calendar = payload.decode().replace("\r\n ", "")
    _, promo, regular = calendar.split("BEGIN:VEVENT\r\n")
    rule = "RRULE:FREQ=MONTHLY;BYMONTHDAY=28,29,30,31;BYSETPOS=-1"
    assert "DTSTART;VALUE=DATE:20270131\r\n" in promo
    assert f"{rule};UNTIL=20270228\r\n" in promo
    assert " — 100\u00a0₽\r\n" in promo
    assert "DTSTART;VALUE=DATE:20270331\r\n" in regular
    assert f"{rule}\r\n" in regular
    assert " — 200\u00a0₽\r\n" in regular
    assert "UID:payping-sub-1-1-promo@payping.bot\r\n" in promo
    assert "UID:payping-sub-1-1@payping.bot\r\n" in regular
    for event in (promo, regular):
        assert "Строка 1\\nСтрока 2" in event
        # The calendar rings at the time of the bot's reminders, 10:00 unless it was changed.
        assert "TRIGGER:-P1DT14H\r\n" in event
        assert "TRIGGER:PT10H\r\n" in event
        assert "TRANSP:TRANSPARENT\r\n" in event
    for at, first, last in (
        (time(9, 30), "-P1DT14H30M", "PT9H30M"),
        (time(0, 0), "-P2D", "PT0M"),
        (time(0, 5), "-P1DT23H55M", "PT5M"),
    ):
        calendar = build_subscriptions_ics([sub], remind_at=at).decode()
        assert f"TRIGGER:{first}\r\n" in calendar and f"TRIGGER:{last}\r\n" in calendar


def test_ics_preserves_leap_day_anchor_and_custom_monthly_intervals() -> None:
    yearly = _make_sub(1, "Год", 100, "RUB", BillingPeriod.YEARLY, date(2027, 2, 28))
    yearly.anchor_day = 29
    quarterly = _make_sub(2, "Квартал", 100, "RUB", BillingPeriod.QUARTERLY, date(2027, 4, 30))
    quarterly.anchor_day = 31
    once = _make_sub(3, "Разово", 100, "RUB", BillingPeriod.ONCE, date(2027, 4, 30))
    paused = _make_sub(4, "На паузе", 100, "RUB", BillingPeriod.MONTHLY, date(2027, 4, 30))
    paused.is_paused = True

    calendar = build_subscriptions_ics([yearly, quarterly, once, paused]).replace(b"\r\n ", b"").decode()
    _, annual, custom, single = calendar.split("BEGIN:VEVENT\r\n")
    assert "DTSTART;VALUE=DATE:20270228\r\n" in annual
    assert "RRULE:FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=28,29;BYSETPOS=-1\r\n" in annual
    assert "RRULE:FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=28,29,30,31;BYSETPOS=-1\r\n" in custom
    assert "RRULE" not in single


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
    assert format_money(749, "USD") == "7,49\u00a0$"
    assert format_money(2000, "USD") == "20\u00a0$"


async def test_rate_outage_single_fetch_fallback_and_stale_cache(db):
    import asyncio
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from payping.rates import FxRatesService

    service = FxRatesService(db)
    service._fetch_live_rates = AsyncMock(return_value=None)
    snapshots = await asyncio.gather(*(service.get_rates() for _ in range(5)))
    assert all(s.is_fallback for s in snapshots)
    service._fetch_live_rates.assert_awaited_once()
    old = FxRatesSnapshot("USD", {"USD": 1.0, "RUB": 80.0}, datetime.now(UTC) - timedelta(days=3))
    await db.save_fx_rates(old)
    service = FxRatesService(db)
    service._fetch_live_rates = AsyncMock(return_value=None)
    assert await service.get_rates() == old
    assert await service.get_rates() == old
    service._fetch_live_rates.assert_awaited_once()


async def test_rates_in_use_are_renewed_before_they_expire(db):
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from payping.rates import FxRatesService

    def rates(hours_ago):
        return FxRatesSnapshot(
            "USD", {"USD": 1.0, "RUB": 90.0}, datetime.now(UTC) - timedelta(hours=hours_ago)
        )

    old, new = rates(23.5), rates(0)
    await db.save_fx_rates(old)
    service = FxRatesService(db)
    service._fetch_live_rates = AsyncMock(return_value=new)
    await service.refresh_ahead()  # Nobody needs the rates yet.
    assert await service.get_rates() == old
    service._fetch_live_rates.assert_not_awaited()
    await service.refresh_ahead()
    await service.refresh_ahead()
    assert await service.get_rates() == new
    service._fetch_live_rates.assert_awaited_once()


async def test_totals_pages_escape_and_retain_every_method(db):
    from payping.formatting import format_totals_pages

    today = date(2027, 2, 1)
    subs = [
        _make_sub(
            i, "Дом", 100, "RUB", BillingPeriod.WEEKLY, date(2027, 1, 31), f"#{i} " + "<&>" * 25
        )
        for i in range(80)
    ]
    report = compute_totals(subs, "RUB", today, None)
    assert report.upcoming_7d.count == 80
    pages = format_totals_pages(report, await db.ensure_space(-10, "group", "<Дом>"))
    assert len(pages) > 1
    assert all(len(page.encode("utf-16-le")) <= 8192 for page in pages)
    assert sum(page.count("&lt;&amp;&gt;") for page in pages) == 80 * 25


async def test_invalid_cached_and_remote_rates_degrade_without_network(db, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from payping.rates import FxRatesService

    await db.conn.execute("INSERT INTO fx_rates VALUES ('USD', 'broken', 'broken')")
    assert await db.get_fx_rates() is None
    session = MagicMock()
    session.__aenter__.return_value = session
    response = MagicMock(status=200)
    response.json = AsyncMock(
        side_effect=[
            ["unexpected"],
            {"rates": {"USD": True}},
            {"base_code": "EUR", "rates": {"USD": 1}},
            {"rates": {"USD": 1, "RUB": 90, "EUR": float("inf"), "KZT": -1}},
        ]
    )
    session.get.return_value.__aenter__.return_value = response
    monkeypatch.setattr("payping.rates.aiohttp.ClientSession", lambda **kwargs: session)
    service = FxRatesService(db)
    for _ in range(3):
        assert await service._fetch_live_rates() is None
    assert (await service.get_rates()).rates == {"USD": 1.0, "RUB": 90.0}


def test_calendar_horizon_and_monthly_rounding():
    today = date(2027, 1, 1)
    subs = [_make_sub(i, "Дом", 5, "RUB", "yearly", today, "Карта") for i in range(3)]
    subs += [_make_sub(4, "Разово", 100, "RUB", "once", date(2027, 1, 8))]
    report = compute_totals(subs, "RUB", today, None)
    assert report.upcoming_7d.count == 3
    assert report.upcoming_30d.count == 4
    assert report.monthly_by_currency == report.by_payment_method["Карта"] == {"RUB": 1}


def test_custom_periods_count_toward_average_and_upcoming():
    today = date(2027, 1, 1)
    vpn = _make_sub(1, "VPN", 99_000, "RUB", "every:180:days", today)
    report = compute_totals([vpn], "RUB", today, None)
    assert report.monthly_by_currency == {"RUB": 16_729}
    assert report.upcoming_30d.count == 1
    parking = _make_sub(2, "Парковка", 30_000, "RUB", "every:3:days", today)
    report = compute_totals([parking], "RUB", today, None)
    assert report.upcoming_7d.count == 3
    assert report.upcoming_30d.count == 10


async def test_payment_methods_group_labels_and_convert_without_partial_totals(db):
    from dataclasses import replace

    from payping.formatting import format_subscription_card

    today = date(2026, 12, 5)
    first = _make_sub(1, "Spotify", 1200, "USD", "monthly", today, "Visa 4029 (BY)")
    subs = [
        first,
        replace(first, id=2, amount_minor=99000, currency="KZT", payment_method="visa  4029 (by)"),
        replace(first, id=3, amount_minor=10000, currency="RUB", payment_method="180д"),
        replace(first, id=4, amount_minor=9000, currency="RUB", payment_method="Visa 1234"),
    ]
    fx = FxRatesSnapshot("USD", {"USD": 1.0, "RUB": 100.0, "KZT": 500.0}, datetime.now(UTC))
    space = await db.ensure_space(1, "private", "User")
    report = compute_totals(subs, "RUB", today, fx)
    assert report.monthly_base_by_payment_method == {"Visa 1234": 9000, "Visa 4029 (BY)": 139800}
    assert report.total_base_monthly == 158800
    rendered = format_totals_text(report, space).split("По способам оплаты, в месяц")[1]
    assert "Visa 4029 (BY) · <b>≈ 1\u00a0398\u00a0₽</b>" in rendered
    assert "180д" not in rendered and "$" not in rendered and "₸" not in rendered
    assert "В способе оплаты записано «180д»" in format_subscription_card(subs[2], today)

    report = compute_totals(subs, "RUB", today, None)
    rendered = format_totals_text(report, space).split("По способам оплаты, в месяц")[1]
    assert "Visa 1234 · <b>90\u00a0₽</b>" in rendered
    assert "Visa 4029 (BY) · нет курса" in rendered


def test_overdue_manual_payment_is_excluded_from_both_upcoming_buckets():
    from dataclasses import replace
    from datetime import timedelta

    today = date(2026, 12, 5)
    automatic = _make_sub(1, "Авто", 5000, "RUB", "weekly", today - timedelta(days=1))
    manual = replace(automatic, id=2, name="Вручную", manual_payment=True)
    report = compute_totals([automatic, manual], "RUB", today, None)
    automatic_only = compute_totals([automatic], "RUB", today, None)
    assert report.upcoming_7d == automatic_only.upcoming_7d
    assert report.upcoming_30d == automatic_only.upcoming_30d
