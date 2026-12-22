"""Buttons under a message are level with the message itself, and its lines break tidily."""

import re
from datetime import date

import pytest
from aiogram.methods import DeleteMessage, EditMessageText, SendMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from payping.layout import (
    BLANK,
    buttons_width,
    keep_together,
    level,
    level_buttons,
    text_width,
)
from payping.parsing import parse_quick_add

REMINDER = "<b>Сегодня спишется</b>\n<blockquote><b>VK</b> · 9 ₽ · 5 мая</blockquote>"


def _keyboard(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data="x") for text in row] for row in rows
    ])


def _width(text):
    return max(text_width(re.sub("<[^>]+>", "", line)) for line in text.split("\n"))


@pytest.mark.parametrize(
    "rows", [[["Оплачено", "Позже"]], [["Оплачено"], ["Через 3 часа", "Завтра"]]]
)
def test_short_message_becomes_as_wide_as_its_buttons(rows):
    text, keyboard = "<b>VK</b> · 9 ₽ · 5 мая", _keyboard(*rows)
    result = level(text, keyboard)
    assert _width(text) < buttons_width(keyboard) <= _width(result)
    assert level(result, keyboard) == result


def test_only_invisible_characters_are_added_inside_the_quote():
    result = level(REMINDER, _keyboard(["Через 3 часа", "Завтра"]))
    # The space lets the blanks wrap without the last word if the screen is too narrow.
    assert re.sub(f" {BLANK}+", "", result) == REMINDER
    assert re.search(f"5 мая {BLANK}+</blockquote>$", result)


def test_the_longest_line_is_extended():
    text = "<b>Расходы</b>\n<b>799 ₽</b> в этом месяце\nВсего 2"
    lines = level(text, _keyboard(["Подробнее", "Способы оплаты"])).split("\n")
    assert [line.endswith(BLANK) for line in lines] == [False, True, False]


def test_wide_message_is_left_alone():
    text = "<b>Платежи сегодня и скоро</b>\n" + "Очень длинная строка текста " * 3
    assert level(text, _keyboard(["Напомнить позже"])) == text


def test_text_that_wraps_is_as_wide_as_its_longest_row():
    # On a phone the second line takes two rows, a little wider than the first pair of buttons.
    text = "<b>VK</b>\nСначала скачай экспорт, удалить можно и потом"
    assert level(text, _keyboard(["Способ оплаты", "Автосписание"])) == text
    title, body = level(text, _keyboard(["Подробнее", "Способы оплаты"])).split("\n")
    assert title.endswith(BLANK) and body == text.split("\n")[1]


@pytest.mark.parametrize("room", [15.75, 17.5])
def test_blanks_never_wrap_to_a_row_of_their_own(room):
    keyboard = _keyboard(["Очень длинная подпись", "Очень длинная подпись"])
    for length in range(1, 40):
        line = "ж" * (length % 7) + "п" * length
        for text in (line, f"<b>{line}</b>", f"<blockquote><b>{line}</b> · 9 ₽</blockquote>"):
            result = level(text, keyboard, room=room)
            bold = sum(text_width(part) for part in re.findall("<b>(.*?)</b>", result))
            frame = 2 if "blockquote" in text else 0
            assert result == text or _width(result) + 0.05 * bold + frame <= room


def test_message_never_gets_wider_than_a_phone():
    keyboard = _keyboard(["Очень длинная подпись кнопки"] * 2)
    assert _width(level(REMINDER, keyboard)) <= 17.5
    assert _width(level(REMINDER, keyboard, room=15)) <= 15


async def test_messages_leave_the_bot_level_with_their_buttons():
    sent = []

    async def make_request(bot, method):
        sent.append(method)

    keyboard = _keyboard(["Оплачено"], ["Через 3 часа", "Завтра"])
    send = SendMessage(chat_id=1, text=REMINDER, reply_markup=keyboard)
    edit = EditMessageText(chat_id=1, message_id=2, text=REMINDER, reply_markup=keyboard)
    plain, delete = SendMessage(chat_id=1, text=REMINDER), DeleteMessage(chat_id=1, message_id=2)
    for method in (send, edit, plain, delete):
        await level_buttons(make_request, None, method)
    tidy = keep_together(REMINDER)
    assert sent[0].text == sent[1].text == level(tidy, keyboard)
    assert send.text == REMINDER  # The method itself stays as it was.
    assert sent[2].text == tidy and sent[3] == delete


@pytest.mark.parametrize(
    ("text", "result"),
    [
        ("завтра, 16 декабря 2026", "завтра, 16_декабря 2026"),
        ("за 7 дней и за 2 дня", "за_7_дней и_за_2_дня"),
        ("Netflix · 799 ₽ · 16 дек", "Netflix_· 799 ₽_· 16_дек"),
        ("Напоминания — в настройках", "Напоминания_— в_настройках"),
        ("<b>≈ 200 $</b> в месяц", "<b>≈_200 $</b> в_месяц"),
        ("Он не из дома, а со склада", "Он не_из_дома, а_со_склада"),
        ("Для лета, Visa 4029 Gold", "Для лета, Visa 4029 Gold"),
        ("16-го числа каждый месяц", "16-го_числа каждый месяц"),
        ("или <code>7, 2, 0</code>", "или <code>7,_2,_0</code>"),
        ("<code>/add Netflix 799 16</code>", "<code>/add Netflix_799_16</code>"),
        ("<code>ChatGPT 20$ завтра Visa</code>", "<code>ChatGPT 20$ завтра Visa</code>"),
    ],
)
def test_words_that_belong_together_stay_on_one_line(text, result):
    assert keep_together(text) == result.replace("_", "\u00a0")


@pytest.mark.parametrize(
    "example",
    ["Netflix 799 16", "Домен 1500 раз в год 19 ноября", "Связь 750 25 числа каждые 30 дней"],
)
def test_an_example_copied_from_a_message_is_understood(example):
    today = date(2026, 12, 5)
    copied = keep_together(f"<code>{example}</code>")[6:-7]
    assert parse_quick_add(copied, today, "RUB") == parse_quick_add(example, today, "RUB")
