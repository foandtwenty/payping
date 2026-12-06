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
        assert retry.size == (1800, 900)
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
