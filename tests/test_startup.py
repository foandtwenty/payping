from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, SendMessage

from payping.__main__ import ignore_late_answers, setup_commands


async def test_late_button_answer_is_not_an_error():
    """After a restart Telegram delivers taps that can no longer be answered."""
    answer = AnswerCallbackQuery(callback_query_id="1")
    late = TelegramBadRequest(
        method=answer,
        message="Bad Request: query is too old and response timeout expired or query ID is invalid",
    )
    assert await ignore_late_answers(AsyncMock(side_effect=late), None, answer) is True
    assert await ignore_late_answers(AsyncMock(return_value="ok"), None, answer) == "ok"

    message = SendMessage(chat_id=1, text="x")
    for method, error in (
        (answer, TelegramBadRequest(method=answer, message="Bad Request: MESSAGE_TOO_LONG")),
        (message, late),
    ):
        with pytest.raises(TelegramBadRequest):
            await ignore_late_answers(AsyncMock(side_effect=error), None, method)


async def test_command_menu_matches_the_handlers(dispatcher):
    from aiogram.filters import Command

    bot = AsyncMock()
    await setup_commands(bot)
    known = {
        command
        for router in dispatcher.chain_tail
        for handler in router.message.handlers
        for item in handler.filters or ()
        if isinstance(item.callback, Command)
        for command in item.callback.commands
    }
    assert bot.set_my_commands.await_count == 2
    for call in bot.set_my_commands.await_args_list:
        commands = call.args[0]
        assert {item.command for item in commands} <= known
        assert all(len(item.description) <= 40 for item in commands)
