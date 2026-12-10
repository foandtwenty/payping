from datetime import date

from payping.screenshot import _spatial_lines, merge_screenshot_fields, screenshot_fields

TODAY = date(2026, 12, 5)


def test_english_layout_ignores_balance_and_supports_labels_on_separate_lines():
    fields = screenshot_fields(
        "Acme Plus\nWallet balance\n$50.00\nAmount due\n$12.49\nNext billing date\nJanuary 18, 2027\nEvery 3 months",
        TODAY,
    )
    assert fields == {
        "name": "Acme Plus", "amount_minor": 1249, "currency": "USD",
        "next_billing_date": "2027-01-18", "anchor_day": 18, "billing_period": "quarterly",
    }
    assert screenshot_fields("Баланс\n625 ₽\nСпишется 18.12.2026", TODAY) == {
        "next_billing_date": "2026-12-18", "anchor_day": 18,
    }


def test_conflicting_readings_and_numeric_dates_remain_choices():
    primary = screenshot_fields("Acme\nPlan A $12\nPlan B $15\nDue 01/02/2027", TODAY)
    assert "next_billing_date" not in primary and "amount_minor" not in primary
    assert {option["amount_minor"] for option in primary["photo_amounts"]} == {1200, 1500}
    assert [option["next_billing_date"] for option in primary["photo_dates"]] == [
        "2027-01-02", "2027-02-01",
    ]
    retry = screenshot_fields("Acme\n$13\nDue 2027-01-02", TODAY)
    result = merge_screenshot_fields(primary, retry)
    assert {option["amount_minor"] for option in result["photo_amounts"]} == {1200, 1300, 1500}
    assert result["photo_dates"] == primary["photo_dates"]
    assert "amount_minor" not in result and "next_billing_date" not in result


def test_sparse_ocr_reassembles_words_from_different_blocks_by_position():
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t150\t100\t60\t20\t96\t$12\n"
        "5\t1\t2\t1\t1\t1\t10\t102\t80\t18\t98\tAmount due\n"
        "5\t1\t3\t1\t1\t1\t10\t140\t180\t20\t98\tRenews on 2027-01-18\n"
    )
    lines = _spatial_lines(tsv)
    assert lines == "Amount due $12\nRenews on 2027-01-18"
    assert screenshot_fields(lines, TODAY)["amount_minor"] == 1200


def test_grouped_us_amount_and_unambiguous_us_date():
    fields = screenshot_fields("Acme\nAmount due $1,299.50\nDue 12/18/2026", TODAY)
    assert (fields["amount_minor"], fields["currency"]) == (129950, "USD")
    assert fields["next_billing_date"] == "2026-12-18"


def test_retry_enlarges_dark_images_locally():
    from io import BytesIO

    from PIL import Image

    from payping.screenshot import prepare_image

    original = BytesIO()
    image = Image.new("RGB", (240, 120), color="black")
    image.paste("white", (50, 25, 100, 40))
    image.save(original, format="PNG")
    with Image.open(BytesIO(prepare_image(original.getvalue(), retry=True))) as retry:
        assert retry.size == (720, 360)  # enlarged, but at most 3x
        assert retry.mode == "L"
        assert retry.getpixel((0, 0)) == 255


def test_ocr_preserves_the_year_after_abbreviated_month_and_accepts_currency_prefixes():
    cases = [
        ("US$20.00", "Спишется 18 дек. 2027", 2000, "USD", "2027-12-18"),
        ("USD 19.90", "Renews Jan. 18, 2027", 1990, "USD", "2027-01-18"),
        ("299 рубля", "Спишется 18 дек.", 29900, "RUB", "2026-12-18"),
    ]
    for amount, date_line, minor, currency, due in cases:
        fields = screenshot_fields(f"Acme\n{amount}\n{date_line}", TODAY)
        assert (fields["amount_minor"], fields["currency"], fields["next_billing_date"]) == (
            minor, currency, due,
        )


def test_retry_caps_large_images_before_tesseract():
    from io import BytesIO

    from PIL import Image

    from payping.screenshot import OCR_PIXEL_BUDGET, prepare_image

    original = BytesIO()
    Image.new("L", (3200, 2500)).save(original, format="PNG")
    with Image.open(BytesIO(prepare_image(original.getvalue(), retry=True))) as retry:
        assert retry.width * retry.height <= OCR_PIXEL_BUDGET


def test_service_name_skips_status_bar_back_button_headers_and_icons():
    text = (
        "9:41 Co\n‹ Назад\nПодписки\n© Apple Music\nИндивидуальная (ежемесячно)\n"
        "Продлится 18 дек. 2026 г.\nСтоимость 169,00 ₽"
    )
    fields = screenshot_fields(text, TODAY)
    assert fields["name"] == "Apple Music"
    assert (fields["amount_minor"], fields["billing_period"]) == (16900, "monthly")
    assert screenshot_fields("9:41\n< Back\nПодписка Иви\n399 ₽\nСледующее списание 21 декабря", TODAY)[
        "name"
    ] == "Иви"


def test_price_with_period_is_the_charge_and_sets_the_period():
    cases = [
        ("Яндекс Плюс\nСледующее списание 18 декабря\nСтоимость 399 ₽ в месяц", 39900, "RUB", "monthly"),
        ("Netflix\nNext billing date: January 18, 2027\nPlan price $15.49/month", 1549, "USD", "monthly"),
        ("YouTube Premium\nСледующий платеж: 18 дек. 2026 г.\n299,00 ₽/месяц", 29900, "RUB", "monthly"),
        ("Kinopoisk\nГодовая подписка\n19 990 Т в год\nДата продления 15 марта 2027", 1999000, "KZT", "yearly"),
    ]
    for text, minor, currency, period in cases:
        fields = screenshot_fields(text, TODAY)
        assert (fields["amount_minor"], fields["currency"], fields["billing_period"]) == (
            minor, currency, period,
        ), text


def test_monthly_equivalent_of_annual_plan_is_not_taken_as_the_charge():
    # OCR often turns "≈" into "=" or drops it entirely.
    for equivalent in ("≈ 1 666 ₸ в месяц", "= 1666 T в месяц", "1666 T в месяц"):
        fields = screenshot_fields(
            f"Kinopoisk\nГодовая подписка\n{equivalent}\nДата продления 15 марта 2027", TODAY,
        )
        assert "amount_minor" not in fields, equivalent
        assert fields["billing_period"] == "yearly"


def test_longer_due_date_labels():
    for label in (
        "Дата следующего списания", "Следующее продление", "Подписка действует до",
        "Your plan auto-renews on", "Renewal date",
    ):
        fields = screenshot_fields(f"Acme\n{label} 25.12.2026\nСумма списания 399 ₽", TODAY)
        assert fields["next_billing_date"] == "2026-12-25", label


def test_spatial_lines_drop_logo_glyphs_and_low_confidence_noise():
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    rows = [
        (10, 100, 40, 134, 93, "6"),  # round logo, much taller than the price
        (90, 140, 80, 56, 93, "399"),
        (180, 141, 30, 53, 91, "P"),
        (10, 300, 30, 30, 22, "Co"),
        (60, 300, 200, 30, 96, "Spotify"),
    ]
    tsv = header + "".join(
        f"5\t1\t1\t1\t1\t1\t{left}\t{top}\t{width}\t{height}\t{conf}\t{text}\n"
        for left, top, width, height, conf, text in rows
    )
    assert _spatial_lines(tsv) == "399 P\nSpotify"


def test_monthly_equivalent_of_multi_month_plan_and_promotional_prices():
    fields = screenshot_fields(
        "Acme\nEvery 6 months\n$60\nPrice per month $10\nRenews January 18, 2027", TODAY,
    )
    assert (fields["amount_minor"], fields["billing_period"]) == (6000, "every:6:months")
    for promo in ("Only $9.99/month", "Just $9.99/month"):
        fields = screenshot_fields(f"Acme\n{promo}\nRenews January 18, 2027", TODAY)
        assert (fields["amount_minor"], fields["billing_period"]) == (999, "monthly"), promo
