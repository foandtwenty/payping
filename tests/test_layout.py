"""Buttons under a message are level with the message itself."""

import re

import pytest
from aiogram.methods import DeleteMessage, EditMessageText, SendMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from payping.layout import BLANK, buttons_width, level, level_buttons, text_width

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
    plain = [SendMessage(chat_id=1, text=REMINDER), DeleteMessage(chat_id=1, message_id=2)]
    for method in (send, edit, *plain):
        await level_buttons(make_request, None, method)
    assert sent[0].text == sent[1].text == level(REMINDER, keyboard)
    assert send.text == REMINDER and sent[2:] == plain
