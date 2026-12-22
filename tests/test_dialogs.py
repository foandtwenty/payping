import re
from datetime import UTC, datetime
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageReplyMarkup,
    EditMessageText,
    SendChatAction,
    SendDocument,
    SendMessage,
)
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from payping.handlers.guards import valid_callback
from payping.models import FxRatesSnapshot
from payping.rates import FxRatesService


class Dialog:
    def __init__(self, dp, db):
        self.dp = dp
        self.db = db
        self.bot = Bot("100:offline")
        self.me = User(id=100, is_bot=True, first_name="PayPing", username="PayPingBot")
        self.user = User(id=15, is_bot=False, first_name="Аня & К")
        self.dm = Chat(id=15, type="private", first_name="Аня")
        self.group = Chat(id=-300, type="supergroup", title="Дом <3", is_forum=True)
        self.messages = []
        self.answers = []
        self.deleted = []
        self.documents = []
        self.ids = count(1000)
        self.fx = FxRatesService(db)
        self.fx.get_rates = AsyncMock(return_value=FxRatesSnapshot("USD", {"USD": 1.0, "RUB": 100.0, "KZT": 500.0}, datetime.now(UTC)))
        self.bot.get_me = AsyncMock(return_value=self.me)
        self.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="administrator"))
        self.bot.session = AsyncMock(side_effect=self.transport)

    def message(self, chat, user, text, **kwargs):
        return Message(
            message_id=next(self.ids),
            date=datetime.now(UTC),
            chat=chat,
            from_user=user,
            text=text,
            message_thread_id=12 if chat.is_forum else None,
            is_topic_message=bool(chat.is_forum),
            **kwargs,
        ).as_(self.bot)

    async def transport(self, bot, method, **kwargs):
        if isinstance(method, AnswerCallbackQuery):
            self.answers.append(method)
            return True
        if isinstance(method, SendChatAction):
            return True
        if isinstance(method, DeleteMessage):
            self.deleted.append(method.message_id)
            return True
        if isinstance(method, SendDocument):
            self.documents.append(method)
            chat = self.dm if method.chat_id == self.dm.id else self.group
            return self.message(chat, self.me, method.caption)
        assert isinstance(method, (SendMessage, EditMessageText, EditMessageReplyMarkup)), type(method)
        chat = self.dm if method.chat_id == self.dm.id else self.group
        message = self.message(chat, self.me, getattr(method, "text", None))
        if isinstance(method, (EditMessageText, EditMessageReplyMarkup)):
            message = message.model_copy(update={"message_id": method.message_id})
        message = message.model_copy(update={"reply_markup": method.reply_markup})
        if "ответь на это сообщение." in (message.text or ""):
            self.prompt = message
        self.messages.append(message)
        return message

    async def feed(self, **event):
        await self.dp.feed_update(
            self.bot,
            Update(update_id=next(self.ids), **event),
            db=self.db,
            fx_service=self.fx,
            settings=SimpleNamespace(bot_display_name="PayPing"),
        )

    async def say(self, text, *, chat=None, reply=None):
        await self.feed(
            message=self.message(chat or self.dm, self.user, text, reply_to_message=reply)
        )
        return self.messages[-1]

    async def tap(self, message, value):
        if value == "add:save" and message.reply_markup:
            value = next(
                (
                    button.callback_data
                    for row in message.reply_markup.inline_keyboard
                    for button in row
                    if (button.callback_data or "").startswith("add:save:")
                ),
                value,
            )
        call = CallbackQuery(
            id=str(next(self.ids)),
            from_user=self.user,
            chat_instance="chat",
            message=message,
            data=value,
        )
        await self.feed(callback_query=call)
        return self.messages[-1]


def _set_today(monkeypatch, today):
    """Pretend that the handlers work on this day."""
    for module in ("add_flow", "settings", "subscriptions", "totals"):
        monkeypatch.setattr(f"payping.handlers.{module}.space_today", lambda _: today)


@pytest.fixture
def dialog(dispatcher, db, monkeypatch):
    monkeypatch.setattr("payping.handlers.add_flow._ocr_recent", {})
    # The dispatcher is shared, so a form left open in one test would leak into the next one.
    dispatcher.fsm.storage.storage.clear()
    return Dialog(dispatcher, db)


async def test_quick_add_stale_save_paid_pause_delete(dialog):
    d = dialog
    first = await d.say("/add Первый 10₽ 15")
    second = await d.say("/add Второй 20₽ 16")
    await d.tap(first, "add:save")
    assert await d.db.list_subscriptions(d.dm.id) == []
    saved = await d.tap(second, "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert sub.name == "Второй"
    assert _buttons(saved) == ["add:start", f"sub:manage:{sub.id}", "nav:home"]
    card = await d.tap(await d.tap(saved, f"sub:manage:{sub.id}"), f"sub:view:{sub.id}")
    pay = next(value for value in _buttons(card) if value.startswith("sub:paid:"))
    paid = await d.tap(card, pay)
    await d.tap(card, pay)
    assert (await d.db.get_subscription(sub.id)).next_billing_date != sub.next_billing_date
    async with d.db.conn.execute("SELECT COUNT(*) FROM payment_history") as cur:
        assert (await cur.fetchone())[0] == 1
    card = await d.tap(paid, f"sub:view:{sub.id}")
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    pause = f"sub:pause:{sub.id}:0"
    paused = await d.tap(manage, pause)
    await d.tap(manage, pause)
    assert (await d.db.get_subscription(sub.id)).is_paused
    manage = await d.tap(paused, f"sub:manage:{sub.id}")
    archived = await d.tap(manage, f"sub:archive:{sub.id}:1")
    assert await d.db.list_subscriptions(d.dm.id) == []
    history = await d.tap(archived, f"sub:history:{sub.id}")
    assert "История" in history.text and "20" in history.text and "Отмечено оплат: 1" in history.text
    archived = await d.tap(history, f"sub:view:{sub.id}")
    confirm = await d.tap(archived, f"sub:del:{sub.id}")
    await d.tap(confirm, f"sub:del_ok:{sub.id}")
    assert await d.db.list_subscriptions(d.dm.id) == []


async def test_deep_link_wizard_group_destination_and_private_return(dialog):
    d = dialog
    launch = await d.say("/add", chat=d.group)
    space = await d.db.get_space(d.group.id)
    assert space.thread_id is None
    link = launch.reply_markup.inline_keyboard[0][0].url
    panel = await d.say("/start " + link.split("start=")[1])
    assert "Дом &lt;3" in panel.text
    await d.say("ChatGPT")
    await d.say("100")
    filled = await d.say("завтра")
    period = await d.tap(filled, "add:show:period")
    await d.tap(period, "add:show:period_custom")
    filled = await d.say("28 дней")
    options = await d.tap(filled, "add:show:options")
    await d.tap(options, "add:show:note")
    confirm = await d.say("<дом>")
    assert confirm.message_id == panel.message_id
    assert "&lt;дом&gt;" in confirm.text
    await d.tap(confirm, "add:save")
    announcement, receipt = d.messages[-2:]
    assert announcement.chat.id == space.chat_id
    assert receipt.chat.id == d.dm.id and "Дом &lt;3" in receipt.text
    listing = await d.say("/list")
    assert "Пока пусто" in listing.text
    (saved,) = await d.db.list_subscriptions(space.chat_id)
    assert saved.billing_period == "every_28d" and saved.note == "<дом>"
    send = next(
        c.args[1]
        for c in reversed(d.bot.session.await_args_list)
        if isinstance(c.args[1], SendMessage) and c.args[1].chat_id == d.group.id
    )
    assert send.message_thread_id == 12


async def test_group_settings_force_reply_and_revoked_permission(dialog):
    d = dialog
    panel = await d.say("/settings", chat=d.group)
    assert (await d.db.get_space(d.group.id)).thread_id is None
    tz = await d.tap(panel, "set:tz")
    await d.tap(tz, "set:tz_custom")
    assert "Аня &amp; К" in d.prompt.text
    await d.say("UTC+5", chat=d.group)
    assert (await d.db.get_space(d.group.id)).timezone == "Europe/Moscow"
    await d.say("UTC+5", chat=d.group, reply=d.prompt)
    assert (await d.db.get_space(d.group.id)).timezone == "Etc/GMT-5"
    tz = await d.tap(panel, "set:tz")
    await d.tap(tz, "set:tz_custom")
    await d.db.update_space(d.group.id, group_edit_policy="admins")
    d.bot.get_chat_member.return_value = SimpleNamespace(status="member")
    await d.say("UTC+1", chat=d.group, reply=d.prompt)
    assert (await d.db.get_space(d.group.id)).timezone == "Etc/GMT-5"
    assert d.messages[-1].text == (
        "<b>Не получилось сохранить.</b> Настройки группы меняют только администраторы."
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("amount", "40 $"),
        ("date", "31"),
        ("promo", "завтра"),
        ("method", "Visa"),
        ("note", "привет"),
        ("remind_custom", "14, 0"),
    ],
)
async def test_group_edit_rechecks_after_role_change(dialog, field, value):
    d = dialog
    panel = await d.say("/add Дом 100₽ 15", chat=d.group)
    card = await d.tap(panel, "add:save")
    (sub,) = await d.db.list_subscriptions(d.group.id)
    card = await d.tap(card, f"sub:manage:{sub.id}")
    if field == "remind_custom":
        rem = await d.tap(card, f"sub:edit:{sub.id}:remind")
        await d.tap(rem, f"sub:eremc:{sub.id}")
    else:
        await d.tap(card, f"sub:edit:{sub.id}:{field}")
    await d.db.update_space(d.group.id, group_edit_policy="admins")
    d.bot.get_chat_member.return_value = SimpleNamespace(status="member")
    await d.say(value, chat=d.group, reply=d.prompt)
    assert await d.db.get_subscription(sub.id) == sub


async def test_commands_exit_edit_and_do_not_become_note(dialog):
    d = dialog
    card = await d.tap(await d.say("/add Дом 10₽ 16"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:edit:{sub.id}:note")
    report = await d.say("/total")
    assert "<b>Расходы</b>" in report.text
    await d.say("не заметка")
    assert (await d.db.get_subscription(sub.id)).note == ""


@pytest.mark.parametrize(
    "value",
    [
        "sub:view:999999999999999999999",
        "sub:edit:²:amount",
        "sub:snz:1:soon:2026-12-05",
        "sub:erem:1:366",
        "sub:paid:1",
        "set:curp:<b>",
        "set:tzp:../city",
        "sub:eper:1:x",
        "add:cur:<b>",
        "add:per:x",
        "add:rem:t:999",
        "sub:ecur:1:<b>",
    ],
)
def test_invalid_callbacks(value):
    assert not valid_callback(value)


async def test_edit_amount_keeps_currency_unless_typed_and_cancel(dialog):
    d = dialog
    card = await d.tap(await d.say("/add Дом 10₽ 16"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:edit:{sub.id}:amount")
    card = await d.say("15")
    kept = await d.db.get_subscription(sub.id)
    assert (kept.amount_minor, kept.currency) == (1500, "RUB")
    assert "Сохранено" in card.text
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:edit:{sub.id}:amount")
    card = await d.say("25$")
    updated = await d.db.get_subscription(sub.id)
    assert (updated.amount_minor, updated.currency) == (2500, "USD")
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:edit:{sub.id}:note")
    await d.say("/cancel")
    await d.say("это уже не заметка")
    assert await d.db.get_subscription(sub.id) == updated


async def test_group_scope_and_admin_controls(dialog):
    d = dialog
    saved = await d.tap(await d.say("/add Личный 10₽ 16"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(saved, f"sub:manage:{sub.id}")
    card = await d.tap(manage, f"sub:view:{sub.id}")
    listing = await d.say("/list")
    await d.tap(listing.model_copy(update={"chat": d.group}), f"sub:view:{sub.id}")
    assert d.answers[-1].show_alert
    for key, screen in (
        ("archive", manage), ("pause", manage),
        ("manual", manage), ("edit", manage),
        ("paid", card), ("manage", card),
    ):
        other_chat_card = screen.model_copy(update={"chat": d.group})
        button = next(
            b.callback_data
            for row in screen.reply_markup.inline_keyboard
            for b in row
            if b.callback_data.startswith(f"sub:{key}:")
        )
        await d.tap(other_chat_card, button)
        assert await d.db.get_subscription(sub.id) == sub
        assert d.answers[-1].show_alert
    settings = await d.say("/settings", chat=d.group)
    d.bot.get_chat_member.return_value = SimpleNamespace(status="member")
    await d.tap(settings, "set:policy:admins")
    assert (await d.db.get_space(d.group.id)).group_edit_policy == "all"
    d.bot.get_chat_member.return_value = SimpleNamespace(status="administrator")
    settings = await d.tap(settings, "set:policy:admins")
    await d.tap(settings, "set:topic:on")
    assert (await d.db.get_space(d.group.id)).thread_id == 12


async def test_group_reminder_of_the_previous_release_keeps_working(dialog):
    from datetime import timedelta

    d = dialog
    for name in ("А", "Б"):
        panel = await d.say(f"/add {name} 10₽ 16", chat=d.group)
        card = await d.tap(panel, "add:save")
    subs = await d.db.list_subscriptions(d.group.id)
    sub = subs[0]
    due = sub.next_billing_date.isoformat()
    canonical_id = card.message_id
    digest = d.message(d.group, d.me, "Напоминание", reply_markup=_keyboard(
        *(
            [(f"✓ {s.name}", f"sub:paid_rem:{s.id}:{due}"), ("Позже", f"sub:snz:{s.id}:1d:{due}")]
            for s in subs
        ),
        [("Все платежи", "nav:list:0")],
    ))
    await d.tap(digest, f"sub:snz:{sub.id}:3h:{due}")
    await d.tap(digest, f"sub:snz:{sub.id}:1d:{due}")
    assert len(await d.db.list_due_snoozes(datetime.now(UTC) + timedelta(days=2))) == 1
    marked = await d.tap(digest, f"sub:paid_rem:{sub.id}:{due}")
    assert marked.message_id == digest.message_id and marked.message_id != canonical_id
    assert not any(key.startswith((f"sub:paid_rem:{sub.id}:", f"sub:snz:{sub.id}:")) for key in _buttons(marked))
    assert await d.db.list_due_snoozes(datetime.now(UTC) + timedelta(days=2)) == []
    undo = next(key for key in _buttons(marked) if key.startswith(f"sub:undo_rem:{sub.id}:"))
    unmarked = await d.tap(marked, undo)
    assert unmarked.message_id == digest.message_id
    assert f"sub:paid_rem:{sub.id}:{due}" in _buttons(unmarked)
    marked = await d.tap(unmarked, f"sub:paid_rem:{sub.id}:{due}")
    await d.tap(marked, f"sub:paid_rem:{subs[1].id}:{due}")
    assert all(
        s.next_billing_date > sub.next_billing_date
        for s in await d.db.list_subscriptions(d.group.id)
    )


async def test_restricted_former_member_cannot_open_deep_link(dialog):
    d = dialog
    space = await d.db.ensure_space(d.group.id, "supergroup", "Дом")
    d.bot.get_chat_member.return_value = SimpleNamespace(status="restricted", is_member=False)
    denied = await d.say(f"/start add_{space.invite_token}")
    assert "Не получилось проверить, что ты участник этой группы" in denied.text
    d.bot.get_chat_member.return_value = SimpleNamespace(status="restricted", is_member=True)
    wizard = await d.say(f"/start add_{space.invite_token}")
    assert "Новый платёж" in wizard.text


async def test_resume_one_time_requires_unpaid_date_and_supports_rename(dialog):
    d = dialog
    card = await d.tap(await d.say("/add Дом 100₽ сегодня разово"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    details = await d.tap(manage, f"sub:details:{sub.id}")
    await d.tap(details, f"sub:edit:{sub.id}:name")
    card = await d.say("Дом & сад")
    assert "Дом &amp; сад" in card.text
    paid = await d.tap(card, f"sub:paid:{sub.id}:{sub.next_billing_date}")
    assert (await d.db.get_subscription(sub.id)).is_paused
    manage = await d.tap(paid, f"sub:manage:{sub.id}")
    card = await d.tap(manage, f"sub:view:{sub.id}")
    await d.tap(card, f"sub:pause:{sub.id}:1")
    await d.say("сегодня")
    assert (await d.db.get_subscription(sub.id)).is_paused
    await d.say("завтра")
    assert not (await d.db.get_subscription(sub.id)).is_paused


async def test_card_edit_keeps_values_and_discards_unfinished_promo(dialog):
    d = dialog
    panel = await d.say("/add Дом 20₽ 16")
    options = await d.tap(panel, "add:show:options")
    await d.tap(options, "add:show:amount")
    draft = await d.say("15 EUR")
    options = await d.tap(draft, "add:show:options")
    await d.tap(options, "add:show:promo")
    amount = await d.say("завтра")
    options = await d.tap(amount, "add:show:options")
    confirm = await d.tap(options, "add:show:review")
    assert confirm.message_id == panel.message_id
    await d.tap(confirm, "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert sub.promo_end_date is None
    assert (sub.amount_minor, sub.currency) == (1500, "EUR")


async def test_abandoned_edit_expires(dialog, monkeypatch):
    from time import time

    d = dialog
    card = await d.tap(await d.say("/add Дом 100₽ 16"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    details = await d.tap(manage, f"sub:details:{sub.id}")
    await d.tap(details, f"sub:edit:{sub.id}:note")
    monkeypatch.setattr("payping.handlers.guards.time", lambda: time() + 86401)
    notice = await d.say("текст на следующий день")
    assert "Прошли сутки" in notice.text
    assert (await d.db.get_subscription(sub.id)).note == ""


async def test_cannot_save_group_draft_after_loss_of_membership(dialog):
    d = dialog
    draft = await d.say("/add Дом 100₽ 16", chat=d.group)
    d.bot.get_chat_member.return_value = SimpleNamespace(status="left")
    await d.tap(draft, "add:save")
    assert not await d.db.list_subscriptions(d.group.id)
    assert d.answers[-1].show_alert


async def test_group_reply_in_different_topic_and_private_reply_to_any_message(dialog):
    d = dialog
    card = await d.tap(await d.say("/add Дом 100₽ 16", chat=d.group), "add:save")
    (sub,) = await d.db.list_subscriptions(d.group.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    details = await d.tap(manage, f"sub:details:{sub.id}")
    await d.tap(details, f"sub:edit:{sub.id}:note")
    wrong_topic = d.message(d.group, d.user, "другая тема", reply_to_message=d.prompt)
    await d.feed(message=wrong_topic.model_copy(update={"message_thread_id": 88}))
    assert (await d.db.get_subscription(sub.id)).note == ""
    await d.say("семья", chat=d.group, reply=d.prompt)
    assert (await d.db.get_subscription(sub.id)).note == "семья"
    first = d.message(d.dm, d.me, "Старый вопрос")
    current = await d.say("/add")
    answered = await d.say("Spotify", reply=first)
    assert answered.message_id == current.message_id
    assert "<b>Spotify</b>" in answered.text and "Сколько стоит?" in answered.text


async def _reminder(d, *subs, kind="billing", tracked=True):
    """A reminder about these payments, exactly as the scheduler leaves it in the chat."""
    from payping.formatting import format_reminder_digest
    from payping.keyboards import reminder_actions_kb
    from payping.models import DueReminderItem, ReminderMessage
    from payping.screens import reminder_content, space_today

    space = await d.db.get_space(subs[0].chat_id)
    today = space_today(space)
    items = [DueReminderItem(sub, 0, kind) for sub in subs]
    for item in items:
        item.days_before = (item.due - today).days
    text = format_reminder_digest(items, today, include_details=not space.is_group)
    message = d.message(
        d.group if space.is_group else d.dm, d.me, text, reply_markup=reminder_actions_kb(items)
    )
    if tracked:
        rows = [(item.sub.id, item.due.isoformat(), kind) for item in items]
        content = reminder_content(rows, today, text)
        await d.db.save_reminder_message(
            ReminderMessage(space.chat_id, message.message_id, datetime.now(UTC), content)
        )
    return message


def _keyboard(*rows):
    """Buttons of a message sent by an earlier release: rows of (text, callback)."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows
    ])


def _buttons(message):
    return [
        "add:save" if (button.callback_data or "").startswith("add:save:") else button.callback_data
        for row in message.reply_markup.inline_keyboard
        for button in row
    ]


async def test_one_line_from_menu_updates_original_card_and_saves_in_one_tap(dialog):
    d = dialog
    home = await d.say("/start")
    panel = await d.tap(home, "add:start")
    assert panel.message_id == home.message_id
    assert _buttons(panel) == ["add:cancel"]
    draft = await d.say("ChatGPT 20$ 16")
    assert "<b>ChatGPT</b>" in draft.text and "20\u00a0$" in draft.text
    assert draft.message_id == panel.message_id
    assert not await d.db.list_subscriptions(d.dm.id)
    assert _buttons(draft)[:1] == ["add:save"]
    saved = await d.tap(draft, "add:save")
    assert saved.message_id == home.message_id
    assert [len(row) for row in saved.reply_markup.inline_keyboard] == [1, 2]
    card = await d.tap(await d.say("/list"), "sub:view:1")
    history_button = next(button for button in _buttons(card) if button.startswith("sub:history:"))
    history = await d.tap(card, history_button)
    back = await d.tap(history, _buttons(history)[0])
    assert back.message_id == saved.message_id
    assert _buttons(back) == _buttons(card)
    assert len(d.deleted) == 3
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert (sub.amount_minor, sub.currency, sub.anchor_day, sub.billing_period) == (
        2000,
        "USD",
        16,
        "monthly",
    )
    assert sum(isinstance(c.args[1], SendMessage) for c in d.bot.session.await_args_list) == 1


async def test_guided_input_and_errors_keep_the_same_panel(dialog):
    d = dialog
    space = await d.db.ensure_space(d.dm.id, "private")
    await d.db.update_space(space.chat_id, base_currency="EUR")
    panel = await d.say("/add")
    screens = [
        await d.say(value) for value in ("Интернет", "бесплатно", "20", "31.04", "16 декабря")
    ]
    assert all(screen.message_id == panel.message_id for screen in screens)
    assert "Без валюты считаю в €" in screens[0].text
    assert "Не понял «бесплатно»." in screens[1].text
    assert "20\u00a0€" in screens[2].text
    assert "Не понял «31.04»." in screens[3].text
    assert "add:save" in _buttons(screens[4])
    cancelled = await d.say("/cancel")
    assert cancelled.message_id == panel.message_id
    await d.tap(screens[4], "add:save")
    assert not await d.db.list_subscriptions(d.dm.id)
    assert sum(isinstance(c.args[1], SendMessage) for c in d.bot.session.await_args_list) == 1


async def test_group_fast_add_uses_reply_to_same_card_for_corrections(dialog):
    d = dialog
    panel = await d.say("/add Дом 100₽ 16", chat=d.group)
    options = await d.tap(panel, "add:show:options")
    await d.tap(panel, "add:save")  # Old version of the same message.
    assert not await d.db.list_subscriptions(d.group.id)
    amount = await d.tap(options, "add:show:amount")
    assert "Ответь на это сообщение" in amount.text
    await d.say("200₽", chat=d.group)
    assert d.messages[-1] == amount
    changed = await d.say("300₽", chat=d.group, reply=amount)
    assert changed.message_id == panel.message_id
    await d.tap(changed, "add:save")
    (sub,) = await d.db.list_subscriptions(d.group.id)
    assert sub.amount_minor == 30000
    assert sum(isinstance(c.args[1], SendMessage) for c in d.bot.session.await_args_list) == 1


async def test_deleted_draft_recovers_once_with_a_new_card(dialog):
    from aiogram.exceptions import TelegramBadRequest

    d = dialog
    panel = await d.say("/add")

    async def transport(bot, method, **kwargs):
        if isinstance(method, EditMessageText) and method.message_id == panel.message_id:
            raise TelegramBadRequest(method=method, message="message to edit not found")
        return await d.transport(bot, method, **kwargs)

    d.bot.session.side_effect = transport
    recovered = await d.say("Spotify")
    assert recovered.message_id != panel.message_id
    await d.say("20$")
    draft = await d.say("16")
    assert draft.message_id == recovered.message_id
    assert "add:save" in _buttons(draft)


async def test_custom_reminders_remain_on_card_after_period_change(dialog):
    d = dialog
    panel = await d.say("/add Spotify 10$ 16")
    options = await d.tap(panel, "add:show:options")
    reminders = await d.tap(options, "add:show:reminders")
    await d.tap(reminders, "add:show:remind_text")
    reminders = await d.say("21, 0")
    reminders = await d.tap(reminders, "add:rem:t:0")
    draft = await d.tap(reminders, "add:show:review")
    period = await d.tap(draft, "add:show:period")
    draft = await d.tap(period, "add:per:yearly")
    assert draft.message_id == panel.message_id
    assert "за 21 день" in draft.text
    await d.tap(draft, "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert (sub.remind_days, sub.billing_period) == ([21], "yearly")


async def test_group_announcement_failure_is_shown_on_private_card(dialog):
    from aiogram.exceptions import TelegramForbiddenError

    d = dialog
    group = await d.db.ensure_space(d.group.id, "supergroup", "Дом")
    panel = await d.say(f"/start add_{group.invite_token}")
    draft = await d.say("Spotify 10$ 16")

    async def transport(bot, method, **kwargs):
        if isinstance(method, SendMessage) and method.chat_id == d.group.id:
            raise TelegramForbiddenError(method=method, message="bot was removed")
        return await d.transport(bot, method, **kwargs)

    d.bot.session.side_effect = transport
    receipt = await d.tap(draft, "add:save")
    assert receipt.message_id == panel.message_id and receipt.chat.id == d.dm.id
    assert "Написать туда не получилось, но в общем списке платёж есть" in receipt.text
    assert len(await d.db.list_subscriptions(d.group.id)) == 1


async def test_direct_private_quick_add_and_single_card_edit(dialog):
    d = dialog
    draft = await d.say("Spotify Duo 7.49$ 18")
    assert "<b>Spotify Duo</b>" in draft.text
    assert "add:save" in _buttons(draft)
    assert len(d.deleted) == 1
    card = await d.tap(draft, "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert sub.amount_minor == 749 and sub.currency == "USD"

    # Single-card edit in DM updates the same message without sending new ones.
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    prompt = await d.tap(manage, f"sub:edit:{sub.id}:amount")
    assert prompt.message_id == card.message_id
    updated_card = await d.say("9.99$")
    assert updated_card.message_id == card.message_id
    assert (await d.db.get_subscription(sub.id)).amount_minor == 999
    assert sum(isinstance(c.args[1], SendMessage) for c in d.bot.session.await_args_list) == 1


async def test_custom_reminder_time_and_plain_text_hint(dialog):
    d = dialog
    hint = await d.say("когда платить за 2 квартиры?")
    assert "ChatGPT 20$ 16" in hint.text
    settings = await d.say("/settings")
    time_panel = await d.tap(settings, "set:time")
    assert len(_buttons(time_panel)) == 12  # 9 presets + off + custom + back
    prompt = await d.tap(time_panel, "set:time_custom")
    assert prompt.message_id == settings.message_id
    updated = await d.say("09:30")
    assert updated.message_id == settings.message_id
    assert "Время сохранено" in updated.text and "<b>в 09:30</b>" in updated.text
    space = await d.db.get_space(d.dm.id)
    assert (space.reminder_hour, space.reminder_minute) == (9, 30)


async def test_custom_period_add_edit_and_mark_paid(dialog, monkeypatch):
    from datetime import date, timedelta

    _set_today(monkeypatch, date(2026, 12, 14))
    d = dialog
    draft = await d.say("/add StealthSurf VPN 990₽ 21.12 180д")
    assert "раз в 180 дней" in draft.text
    periods = await d.tap(draft, "add:show:period")
    draft = await d.tap(periods, "add:per:every:6:months")
    assert draft.message_id == periods.message_id
    assert "раз в 6 месяцев" in draft.text
    card = await d.tap(draft, "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert sub.billing_period == "every:6:months"

    manage = await d.tap(card, f"sub:manage:{sub.id}")
    edit = await d.tap(manage, f"sub:edit:{sub.id}:period")
    await d.tap(edit, f"sub:eper:{sub.id}:custom")
    hint = await d.say("0 дней")
    assert "180 дней" in hint.text
    assert (await d.db.get_subscription(sub.id)).billing_period == "every:6:months"
    card = await d.say("180 дней")
    assert card.message_id == edit.message_id
    assert "раз в 180 дней" in card.text
    await d.tap(card, f"sub:paid:{sub.id}:{sub.next_billing_date.isoformat()}")
    updated = await d.db.get_subscription(sub.id)
    assert updated.next_billing_date == date(2026, 12, 21) + timedelta(days=180)


async def test_manual_overdue_and_undo_updates_report_and_same_card(dialog, monkeypatch):
    d = dialog
    card = await d.tap(await d.say("/add Интернет 100₽ завтра"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:manual:{sub.id}:1")
    await d.db.update_subscription(
        sub.id, next_billing_date=sub.next_billing_date.replace(year=2025)
    )
    home = await d.say("/start")
    assert home.text.startswith("<b>Не оплачено</b>") and "Интернет" in home.text
    listing = await d.tap(home, "nav:list:0")
    card = await d.tap(listing, f"sub:view:{sub.id}")
    overdue = await d.db.get_subscription(sub.id)
    receipt = await d.tap(card, f"sub:paid:{sub.id}:{overdue.next_billing_date}")
    assert "Оплата за" in receipt.text and "отмечена" in receipt.text
    report = await d.say("/total")
    assert "Отмечено оплат в " in report.text and "<b>100\u00a0₽</b>" in report.text
    undo = next(value for value in _buttons(receipt) if value.startswith("sub:undo:"))
    restored = await d.tap(receipt, undo)
    assert restored.message_id == receipt.message_id
    assert "Отметка об оплате снята" in restored.text
    fresh = await d.db.get_subscription(sub.id)
    assert fresh.next_billing_date == overdue.next_billing_date
    answered = len(d.answers)
    await d.tap(receipt, undo)  # An accidental second tap needs no explanation.
    assert len(d.answers) == answered + 1 and not d.answers[-1].show_alert
    monkeypatch.setattr("payping.handlers.guards.DOUBLE_TAP", 0)
    await d.tap(receipt, undo)
    assert d.answers[-1].show_alert


async def test_archive_roundtrip_and_group_settings_are_admin_only(dialog):
    d = dialog
    card = await d.tap(await d.say("/add Дом 100₽ завтра", chat=d.group), "add:save")
    (sub,) = await d.db.list_subscriptions(d.group.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    details = await d.tap(manage, f"sub:details:{sub.id}")
    actions = await d.tap(details, f"sub:actions:{sub.id}")
    archived = await d.tap(actions, f"sub:archive:{sub.id}:1")
    assert await d.db.list_subscriptions(d.group.id) == []
    listing = await d.tap(archived, "nav:archive:0")
    card = await d.tap(listing, f"sub:view:{sub.id}")
    await d.tap(card, f"sub:archive:{sub.id}:0")
    restored = await d.db.get_subscription(sub.id)
    assert not restored.is_archived and not restored.is_paused
    settings = await d.say("/settings", chat=d.group)
    d.bot.get_chat_member.return_value = SimpleNamespace(status="member")
    await d.tap(settings, "set:topic:on")
    assert (await d.db.get_space(d.group.id)).thread_id is None
    assert d.answers[-1].show_alert


async def test_one_screen_for_commands_typed_add_and_help_navigation(dialog):
    d = dialog
    home = await d.say("/start")
    draft = await d.say("Spotify 20$ 16")
    saved = await d.tap(draft, "add:save")
    listing = await d.say("/list")
    totals = await d.say("/total")
    settings = await d.say("/settings")
    help_page = await d.tap(settings, "nav:help:settings")
    assert set(_buttons(help_page)) == {"nav:settings", "nav:home"}
    back = await d.tap(help_page, "nav:settings")
    help_command = await d.say("/help")
    assert _buttons(help_command) == ["nav:home"]
    final = await d.tap(help_command, "nav:home")
    assert all(
        panel.message_id == home.message_id
        for panel in (draft, saved, listing, totals, settings, help_page, back, help_command, final)
    )
    assert sum(isinstance(c.args[1], SendMessage) for c in d.bot.session.await_args_list) == 1
    assert "<b>≈ 2\u00a0000\u00a0₽</b> в месяц" in final.text


async def test_home_shows_one_ruble_total_and_list_has_no_duplicate_rows(dialog):
    d = dialog
    for value in ("ChatGPT 20$ 16", "Google One 990₸ 18", "VPN 990₽ 21"):
        await d.tap(await d.say(f"/add {value}"), "add:save")
    home = await d.say("/start")
    total = next(line for line in home.text.splitlines() if "в месяц" in line)
    assert "<b>≈ 3\u00a0188\u00a0₽</b> в месяц" in total
    listing = await d.say("/list")
    assert "ChatGPT" not in listing.text and "Google One" not in listing.text
    rows = [
        row
        for row in listing.reply_markup.inline_keyboard
        if (row[0].callback_data or "").startswith("sub:view:")
    ]
    assert len(rows) == 3 and all(len(row) == 1 for row in rows)
    assert rows[0][0].text.startswith("ChatGPT · 20\u00a0$")
    assert rows[1][0].text.startswith("Google One · 990\u00a0₸")


async def test_group_displaced_draft_cannot_save_another_users_card(dialog):
    d = dialog
    first = await d.say("/add Первый 10₽ 16", chat=d.group)
    user = d.user
    d.user = User(id=17, is_bot=False, first_name="Борис")
    second = await d.say("/add Второй 20₽ 17", chat=d.group)
    assert first.message_id == second.message_id
    d.user = user
    await d.tap(first, "add:save")
    assert await d.db.list_subscriptions(d.group.id) == []
    d.user = User(id=17, is_bot=False, first_name="Борис")
    await d.tap(second, "add:save")
    (sub,) = await d.db.list_subscriptions(d.group.id)
    assert sub.name == "Второй"
    assert sum(isinstance(c.args[1], SendMessage) for c in d.bot.session.await_args_list) == 1


async def test_group_settings_reply_edits_the_topic_screen(dialog):
    d = dialog
    settings = await d.say("/settings", chat=d.group)
    timezone = await d.tap(settings, "set:tz")
    prompt = await d.tap(timezone, "set:tz_custom")
    assert "ответь на это сообщение" in prompt.text
    result = await d.say("UTC+5", chat=d.group, reply=prompt)
    assert result.message_id == settings.message_id
    assert (await d.db.get_space(d.group.id)).timezone == "Etc/GMT-5"
    assert sum(isinstance(c.args[1], SendMessage) for c in d.bot.session.await_args_list) == 1


async def test_missing_rate_does_not_show_partial_ruble_total(dialog):
    d = dialog
    await d.tap(await d.say("/add Google One 990₸ 18"), "add:save")
    d.fx.get_rates.return_value = FxRatesSnapshot(
        "USD", {"USD": 1.0, "RUB": 100.0}, datetime.now(UTC)
    )
    home = await d.say("/start")
    assert "Итог за месяц появится, когда загрузится курс валют" in home.text
    assert "990\u00a0₸" in home.text


async def test_edit_menu_and_reminders_reuse_payment_panel(dialog):
    d = dialog
    card = await d.tap(await d.say("/add Кинопаб 700₽ 05.01.2027 90д"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    assert [len(row) for row in manage.reply_markup.inline_keyboard] == [2, 2, 2, 2, 2, 2]
    assert "Выбери, что изменить" in manage.text
    reminders = await d.tap(manage, f"sub:edit:{sub.id}:remind")
    rows = reminders.reply_markup.inline_keyboard
    assert all(len(row) <= 2 for row in rows)
    assert rows[0][0].text == "✓ В день"
    assert rows[1][0].text == "✓ 2 дня"
    updated = await d.tap(reminders, f"sub:erem:{sub.id}:3")
    assert updated.reply_markup.inline_keyboard[1][1].text == "✓ 3 дня"
    assert (await d.db.get_subscription(sub.id)).remind_days == [7, 3, 2, 0]
    back = await d.tap(updated, f"sub:manage:{sub.id}")
    assert "за 3 дня" in back.text
    assert all(panel.message_id == card.message_id for panel in (manage, reminders, updated, back))


@pytest.mark.parametrize("private", [True, False])
async def test_add_command_cleanup_follows_render_and_is_private(dialog, private):
    d = dialog
    chat = d.dm if private else d.group
    home = await d.say("/start", chat=chat)
    command = d.message(chat, d.user, "/add Кинопаб 700₽ 05.01.2027 90д")
    d.bot.session.reset_mock()
    await d.feed(message=command)
    methods = [call.args[1] for call in d.bot.session.await_args_list]
    assert "Кинопаб" in d.messages[-1].text
    if private:
        assert len(methods) == 2
        assert isinstance(methods[0], EditMessageText) and methods[0].message_id == home.message_id
        assert isinstance(methods[1], DeleteMessage) and methods[1].message_id == command.message_id
    else:
        assert not any(isinstance(method, DeleteMessage) for method in methods)


async def test_payment_method_input_rejects_billing_interval(dialog):
    d = dialog
    card = await d.tap(await d.say("/add VPN 990₽ завтра 180д"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    details = await d.tap(manage, f"sub:details:{sub.id}")
    prompt = await d.tap(details, f"sub:edit:{sub.id}:method")
    rejected = await d.say("180д")
    assert "Похоже на период" in rejected.text
    assert (await d.db.get_subscription(sub.id)).payment_method == ""
    saved = await d.say("Visa    4029")
    assert saved.message_id == prompt.message_id == card.message_id
    updated = await d.db.get_subscription(sub.id)
    assert updated.payment_method == "Visa 4029"
    assert updated.billing_period == "every:180:days"


async def test_saved_payment_method_and_legacy_period_repair(dialog):
    d = dialog
    await d.tap(await d.say("/add Карта 10₽ завтра | Visa 4029"), "add:save")
    draft = await d.say("/add VPN 990₽ завтра")
    options = await d.tap(draft, "add:show:options")
    methods = await d.tap(options, "add:show:method")
    key = next(value for value in _buttons(methods) if value.startswith("add:method:"))
    chosen = await d.tap(methods, key)
    assert "Visa 4029" in chosen.text
    card = await d.tap(chosen, "add:save")
    sub = next(sub for sub in await d.db.list_subscriptions(d.dm.id) if sub.name == "VPN")
    assert sub.payment_method == "Visa 4029"

    await d.db.update_subscription(sub.id, payment_method="180д")
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    card = await d.tap(manage, f"sub:view:{sub.id}")
    repair = next(value for value in _buttons(card) if ":repair:" in value)
    fixed = await d.tap(card, repair)
    updated = await d.db.get_subscription(sub.id)
    assert updated.billing_period == "every:180:days" and updated.payment_method == ""
    assert updated.next_billing_date == sub.next_billing_date
    assert fixed.message_id == card.message_id

    manage = await d.tap(fixed, f"sub:manage:{sub.id}")
    details = await d.tap(manage, f"sub:details:{sub.id}")
    methods = await d.tap(details, f"sub:edit:{sub.id}:method")
    key = next(value for value in _buttons(methods) if value.startswith("sub:method:"))
    await d.tap(methods, key)
    assert (await d.db.get_subscription(sub.id)).payment_method == "Visa 4029"


async def test_month_end_expenses_and_details(dialog, monkeypatch):
    from datetime import date

    monkeypatch.setattr("payping.handlers.totals.space_today", lambda _: date(2026, 12, 27))
    d = dialog
    await d.tap(await d.say("/add Подписка 700₽ 28.12.2026 90д"), "add:save")
    await d.tap(await d.say("/add Разовый 200₽ 01.01.2027 разово"), "add:save")
    overview = await d.say("/total")
    assert "До конца " in overview.text and " · 700" in overview.text
    assert "Подписка" in overview.text and "Разовый" not in overview.text
    details = await d.tap(overview, "nav:total:1")
    assert "<b>Скоро спишется</b>" in details.text
    assert details.message_id == overview.message_id


async def test_settings_remove_payment_method_from_active_and_archived_only_in_own_chat(dialog):
    d = dialog
    await d.tap(await d.say("/add Первый 10₽ завтра | Visa 4029"), "add:save")
    await d.tap(await d.say("/add Второй 20₽ завтра | visa   4029"), "add:save")
    await d.tap(await d.say("/add Семья 30₽ завтра | Visa 4029", chat=d.group), "add:save")
    active, archived = await d.db.list_subscriptions(d.dm.id)
    await d.db.update_subscription(archived.id, is_archived=True)
    (group_sub,) = await d.db.list_subscriptions(d.group.id)

    expenses = await d.say("/total")
    methods = await d.tap(expenses, "set:methods:0:total")
    (key,) = [value for value in _buttons(methods) if value.startswith("set:method:")]
    card = await d.tap(methods, key)
    confirm = await d.tap(card, key.replace("set:method:", "set:method_remove:"))
    assert "в 2 платежах, включая архив" in confirm.text
    delete = next(value for value in _buttons(confirm) if value.startswith("set:method_del:"))
    await d.db.update_subscription(archived.id, payment_method="VISA 4029")
    await d.tap(confirm, delete)
    assert (await d.db.get_subscription(active.id)).payment_method == "Visa 4029"
    assert d.answers[-1].show_alert

    methods = await d.tap(await d.say("/total"), "set:methods:0:total")
    card = await d.tap(methods, key)
    confirm = await d.tap(card, key.replace("set:method:", "set:method_remove:"))
    delete = next(value for value in _buttons(confirm) if value.startswith("set:method_del:"))
    result = await d.tap(confirm, delete)
    assert "Пока пусто. Способ оплаты" in result.text
    assert result.message_id == expenses.message_id
    assert (await d.db.get_subscription(active.id)).payment_method == ""
    saved_archive = await d.db.get_subscription(archived.id)
    assert saved_archive.payment_method == "" and saved_archive.is_archived
    assert await d.db.get_subscription(group_sub.id) == group_sub

    group_methods = await d.tap(await d.say("/total", chat=d.group), "set:methods:0:total")
    card = await d.tap(group_methods, key)
    confirm = await d.tap(card, key.replace("set:method:", "set:method_remove:"))
    delete = next(value for value in _buttons(confirm) if value.startswith("set:method_del:"))
    d.bot.get_chat_member.return_value = SimpleNamespace(status="member")
    await d.tap(confirm, delete)
    assert d.answers[-1].show_alert
    assert await d.db.get_subscription(group_sub.id) == group_sub


async def test_promo_forecast_card_rename_and_duplicate_preview(dialog, monkeypatch):
    from datetime import date

    today = date(2026, 12, 5)
    _set_today(monkeypatch, today)
    d = dialog
    await d.tap(await d.say("/add VPN 100₽ 18.12.2026 | Visa"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    await d.db.update_subscription(
        sub.id, promo_end_date=date(2026, 12, 15), promo_after_amount_minor=30000
    )
    forecast = await d.say("/total")
    assert " · 300\u00a0₽</b>" in forecast.text
    methods = await d.tap(await d.say("/total"), "set:methods:0:total")
    key = next(value for value in _buttons(methods) if value.startswith("set:method:"))
    card = await d.tap(methods, key)
    assert " · 300\u00a0₽</b>" in card.text
    await d.tap(card, key.replace("set:method:", "set:method_rename:"))
    renamed = await d.say("Основная")
    assert "✓ Теперь это «Основная»" in renamed.text
    assert renamed.reply_markup.inline_keyboard[0][0].text == "Основная · 1 платёж"
    updated = await d.db.get_subscription(sub.id)
    assert updated.payment_method == "Основная"
    assert updated.amount_on(date(2026, 12, 15)) == 10000

    draft = await d.say("/add VPN 100₽ 18.12.2026")
    assert "такой платёж уже есть" in draft.text
    preview = await d.tap(draft, f"add:dupe:{sub.id}")
    assert "Основная" in preview.text
    draft = await d.tap(preview, "add:show:review")
    await d.tap(draft, "add:save")
    assert len(await d.db.list_subscriptions(d.dm.id)) == 2


async def test_photo_creates_draft_and_requires_period(dialog, monkeypatch):
    from aiogram.types import PhotoSize

    d = dialog
    d.bot.download = AsyncMock()
    monkeypatch.setattr(
        "payping.handlers.add_flow.recognize_photo",
        AsyncMock(return_value="Яндекс Плюс\n1500 баллов\n4 490 ₽\nСпишется 18 января 2027 года"),
    )
    photo = d.message(d.dm, d.user, None, photo=[PhotoSize(
        file_id="photo", file_unique_id="photo", width=600, height=800,
    )])
    await d.feed(message=photo)
    draft = d.messages[-1]
    assert "Яндекс Плюс" in draft.text and "4\u00a0490\u00a0₽" in draft.text
    assert "выбери период" in draft.text
    assert "add:save" not in _buttons(draft)
    assert "add:cancel" in _buttons(draft)
    options = await d.tap(draft, "add:show:options")
    draft = await d.tap(options, "add:show:review")
    assert "выбери период" in draft.text and draft.message_id == options.message_id
    period = next(value for value in _buttons(draft) if value == "add:per:yearly")
    draft = await d.tap(draft, period)
    await d.tap(draft, "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert sub.next_billing_date.isoformat() == "2027-01-18"
    assert sub.amount_minor == 449000 and sub.billing_period == "yearly"


async def test_screenshot_keeps_what_was_typed_before_it(dialog, monkeypatch):
    from aiogram.types import PhotoSize

    d = dialog
    d.bot.download = AsyncMock()
    monkeypatch.setattr(
        "payping.handlers.add_flow.recognize_photo",
        AsyncMock(return_value="Яндекс Плюс\n4 490 ₽\nСпишется 18 января 2027 года"),
    )
    photo = [PhotoSize(file_id="photo", file_unique_id="photo", width=600, height=800)]
    card = await d.say("/add")
    await d.say("Подписка мамы")
    await d.feed(message=d.message(d.dm, d.user, None, photo=photo))
    draft = d.messages[-1]
    assert draft.message_id == card.message_id
    assert "<b>Подписка мамы</b>" in draft.text and "4\u00a0490\u00a0₽" in draft.text

    # A finished card is not overwritten by the next screenshot.
    draft = await d.tap(draft, "add:per:yearly")
    monkeypatch.setattr("payping.handlers.add_flow._ocr_recent", {})
    await d.feed(message=d.message(d.dm, d.user, None, photo=photo))
    assert "Сначала закончи с этим платежом" in d.messages[-1].text
    await d.tap(d.messages[-1], "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert (sub.name, sub.billing_period) == ("Подписка мамы", "yearly")


def test_screenshot_parser_handles_noisy_currency_and_invoice_history():
    from datetime import date

    from payping.screenshot import screenshot_fields

    today = date(2026, 12, 5)
    yandex = screenshot_fields(
        "Яндекс Плюс © Заморозить Плюс\n1500 баллов\nМультиподписка\n4490 P\nСпишется 18 января 2027 года", today
    )
    assert yandex == {
        "name": "Яндекс Плюс", "amount_minor": 449000, "currency": "RUB",
        "next_billing_date": "2027-01-18", "anchor_day": 18,
    }
    vpn = screenshot_fields(
        "Баланс\nНидерланды 990Р\nКаждые 180 дн. - следующее 21 декабря\nВ месяц 165 Р\nПополнить 625Р",
        today, "StealthSurf VPN",
    )
    assert (vpn["amount_minor"], vpn["billing_period"]) == (99000, "every:180:days")
    invoices = screenshot_fields(
        "Мои счета\nСБП 700 руб. 07.10.26 оплачен _) 07.10.26 05.01.27 (+90 дн)\n"
        "СБП 1300 руб. 09.10.25 оплачен ) 09.10.25 07.04.26 (+180 дн)",
        today,
    )
    assert (invoices["amount_minor"], invoices["billing_period"]) == (70000, "every:90:days")
    assert invoices["next_billing_date"] == "2027-01-05" and "name" not in invoices


async def test_photo_retries_and_resolves_amount_and_date_in_same_card(dialog, monkeypatch):
    from datetime import date

    from aiogram.types import PhotoSize

    d = dialog
    d.bot.download = AsyncMock()
    monkeypatch.setattr("payping.handlers.add_flow.space_today", lambda _: date(2026, 12, 5))
    ocr = AsyncMock(side_effect=[
        "Acme\nStandard $12\nPremium $15\nDue 01/02/2027",
        "Acme\nAmount due $12\nDue 2027-02-01\nMonthly",
    ])
    monkeypatch.setattr("payping.handlers.add_flow.recognize_photo", ocr)
    photo = d.message(d.dm, d.user, None, photo=[PhotoSize(
        file_id="photo", file_unique_id="photo", width=600, height=800,
    )])
    await d.feed(message=photo)
    draft = d.messages[-1]
    assert ocr.await_count == 2 and ocr.await_args.kwargs == {"sparse": True}
    assert "несколько сумм" in draft.text and "add:save" not in _buttons(draft)
    dates = await d.tap(draft, "add:photo:amount:1")
    assert dates.message_id == draft.message_id
    assert "несколько дат" in dates.text and "add:save" not in _buttons(dates)
    ready = await d.tap(dates, "add:photo:date:1")
    assert ready.message_id == draft.message_id
    await d.tap(ready, "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert sub.amount_minor == 1500 and sub.next_billing_date == date(2027, 2, 1)


async def test_expense_currency_returns_to_original_page(dialog):
    d = dialog
    await d.tap(await d.say("/add Интернет 100₽ завтра"), "add:save")
    overview = await d.say("/total")
    details = await d.tap(overview, "nav:total:1")
    currency = await d.tap(details, "set:cur:total:1")
    assert "nav:total:1" in _buttons(currency)
    back = await d.tap(currency, "nav:total:1")
    assert back.text == details.text
    currency = await d.tap(back, "set:cur:total:1")
    updated = await d.tap(currency, "set:curp:USD:1")
    assert "<b>По валютам, в месяц</b>" in updated.text
    assert updated.message_id == overview.message_id
    assert (await d.db.get_space(d.dm.id)).base_currency == "USD"


async def test_promo_amount_matches_card_history_and_currency_change(dialog, monkeypatch):
    from datetime import date

    _set_today(monkeypatch, date(2026, 12, 5))
    d = dialog
    card = await d.tap(await d.say("/add VPN 10$ 18.12.2026"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    await d.db.update_subscription(
        sub.id, promo_end_date=date(2026, 12, 15), promo_after_amount_minor=3000
    )
    listing = await d.say("/list")
    assert "30\u00a0$" in listing.reply_markup.inline_keyboard[0][0].text
    card = await d.tap(listing, f"sub:view:{sub.id}")
    assert "<b>30\u00a0$</b>" in card.text
    await d.tap(card, f"sub:paid:{sub.id}:{sub.next_billing_date}")
    assert await d.db.recent_payments(sub.id, d.dm.id) == [(date(2026, 12, 18), 3000, "USD")]

    listing = await d.say("/list")
    card = await d.tap(listing, f"sub:view:{sub.id}")
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:edit:{sub.id}:amount")
    same_currency = await d.say("35$")
    updated = await d.db.get_subscription(sub.id)
    assert updated.promo_after_amount_minor == 3500 and updated.amount_minor == 1000
    manage = await d.tap(same_currency, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:edit:{sub.id}:amount")
    await d.say("500 ₽")
    updated = await d.db.get_subscription(sub.id)
    assert updated.currency == "RUB" and updated.amount_minor == 50000
    assert updated.promo_after_amount_minor is None


async def test_screenshot_as_png_document(dialog, monkeypatch):
    from asyncio import Event, wait_for

    from aiogram.types import Document
    from PIL import Image

    d = dialog
    typing = Event()

    async def mark_typing(**kwargs):
        typing.set()

    d.bot.send_chat_action = AsyncMock(side_effect=mark_typing)

    async def download(file, *, destination, timeout):
        await wait_for(typing.wait(), timeout=1)
        Image.new("RGB", (20, 20)).save(destination, format="PNG")

    d.bot.download = AsyncMock(side_effect=download)
    monkeypatch.setattr(
        "payping.handlers.add_flow.recognize_photo",
        AsyncMock(return_value="Сервис\nUSD 19.90\nRenews Jan. 18, 2027\nMonthly"),
    )
    message = d.message(d.dm, d.user, None, document=Document(
        file_id="png", file_unique_id="png", file_name="image.png", file_size=100,
        mime_type="image/png",
    ))
    await d.feed(message=message)
    assert "19,90\u00a0$" in d.messages[-1].text
    assert "add:save" in _buttons(d.messages[-1])
    d.bot.send_chat_action.assert_awaited()
    await d.feed(message=message)
    assert "Сначала закончи с этим платежом" in d.messages[-1].text
    assert "19,90\u00a0$" in d.messages[-1].text
    d.bot.download.assert_awaited_once()


async def test_archive_restores_fresh_date_only_for_automatic_subscription(dialog, monkeypatch):
    from datetime import date

    d = dialog
    today = date(2026, 12, 6)
    _set_today(monkeypatch, today)
    await d.tap(await d.say("/add Авто 10₽ 18.11.2026"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert sub.next_billing_date == date(2026, 12, 18)  # The past charge is already over.
    await d.db.update_subscription(sub.id, next_billing_date=date(2026, 11, 18))
    await d.db.update_subscription(sub.id, is_archived=True, is_paused=True)
    listing = await d.say("/list")
    archive = await d.tap(listing, "nav:archive:0")
    card = await d.tap(archive, f"sub:view:{sub.id}")
    await d.tap(card, f"sub:archive:{sub.id}:0")
    restored = await d.db.get_subscription(sub.id)
    assert restored.next_billing_date == date(2026, 12, 18)
    assert not restored.is_archived and not restored.is_paused


async def test_paid_reminder_vanishes_and_the_main_screen_offers_to_undo(dialog):
    from payping.dates import format_date_ru
    from payping.screens import space_today

    d = dialog
    card = await d.tap(await d.say("/add Интернет 100₽ завтра"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    reminder = await _reminder(d, sub)
    assert _buttons(reminder) == [f"sub:paid_rem:{sub.id}:{sub.next_billing_date}", "rem:later"]
    home = await d.tap(reminder, _buttons(reminder)[0])
    assert home.message_id == card.message_id
    assert d.deleted[-1] == reminder.message_id
    assert await d.db.get_reminder_message(d.dm.id) is None
    assert home.text.startswith("<b>Мои платежи</b>")
    assert "Интернет" in d.answers[-1].text and not d.answers[-1].show_alert
    updated = await d.db.get_subscription(sub.id)
    today = space_today(await d.db.get_space(d.dm.id))
    assert format_date_ru(updated.next_billing_date, today) in home.text
    undo = home.reply_markup.inline_keyboard[-1]
    assert [button.text for button in undo] == ["Отменить оплату · Интернет"]
    reverted = await d.tap(home, undo[0].callback_data)
    assert reverted.message_id == card.message_id
    assert reverted.text.startswith("<b>Завтра спишется</b>")
    assert not any("undo" in key for key in _buttons(reverted))
    assert (await d.db.get_subscription(sub.id)).next_billing_date == sub.next_billing_date


@pytest.mark.parametrize("with_draft", [False, True])
async def test_reminder_payment_survives_expired_callback(dialog, with_draft):
    from aiogram.exceptions import TelegramBadRequest

    d = dialog
    card = await d.tap(await d.say("/add Интернет 100₽ завтра"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    reminder = await _reminder(d, sub)
    if with_draft:
        draft = await d.say("/add Телефон 200₽ завтра")

    async def transport(bot, method, **kwargs):
        if isinstance(method, AnswerCallbackQuery):
            raise TelegramBadRequest(method=method, message="query is too old")
        return await d.transport(bot, method, **kwargs)

    d.bot.session.side_effect = transport
    result = await d.tap(reminder, f"sub:paid_rem:{sub.id}:{sub.next_billing_date}")
    d.bot.session.side_effect = d.transport
    assert await d.db.was_paid(sub.id, sub.next_billing_date)
    if with_draft:
        # The form keeps the screen, so the reminder itself becomes the receipt.
        assert result.message_id == reminder.message_id
        assert result.text.startswith("<b>Оплачено</b>")
        (undo,) = _buttons(result)
        unpaid = await d.tap(result, undo)
        assert not await d.db.was_paid(sub.id, sub.next_billing_date)
        assert unpaid.message_id == reminder.message_id
        assert (unpaid.text, _buttons(unpaid)) == (reminder.text, _buttons(reminder))
        await d.tap(draft, "add:save")
        assert {item.name for item in await d.db.list_subscriptions(d.dm.id)} == {"Интернет", "Телефон"}
    else:
        assert reminder.message_id in d.deleted
        assert result.message_id == card.message_id


@pytest.mark.parametrize("action", ["rem:3h", "rem:1d", "sub:view", "sub:archive"])
async def test_private_reminder_dismissed_after_action(dialog, action):
    from datetime import date

    d = dialog
    card = await d.tap(await d.say("/add Интернет 100₽ завтра"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    if action.startswith("rem:"):
        reminder = await d.tap(await _reminder(d, sub), "rem:later")
    else:
        sub = await d.db.update_subscription(sub.id, promo_end_date=date(2099, 1, 1))
        reminder = await _reminder(d, sub, kind="promo")
        assert "Промо-цена заканчивается" in reminder.text
    key = next(key for key in _buttons(reminder) if key.startswith(action))
    panel = await d.tap(reminder, key)
    assert panel.message_id == card.message_id
    assert reminder.message_id in d.deleted and card.message_id not in d.deleted
    assert await d.db.get_reminder_message(d.dm.id) is None
    assert not d.answers[-1].show_alert


async def test_later_offers_the_times_in_the_same_message(dialog):
    d = dialog
    for name in ("Интернет", "Телефон", "Аренда"):
        await d.tap(await d.say(f"/add {name} 100₽ завтра"), "add:save")
    subs = await d.db.list_subscriptions(d.dm.id)
    pay = [f"sub:paid_rem:{sub.id}:{sub.next_billing_date}" for sub in subs]
    reminder = await _reminder(d, *subs)
    assert _buttons(reminder) == [*pay, "rem:later"]
    choice = await d.tap(reminder, "rem:later")
    assert (choice.message_id, choice.text) == (reminder.message_id, reminder.text)
    assert _buttons(choice) == [*pay, "rem:3h", "rem:1d"]

    home = await d.tap(choice, "rem:1d")
    moment = d.answers[-1].text.removeprefix("Напомню ")
    assert re.fullmatch(r"\d+ [а-я]+ в \d\d:\d\d", moment)
    assert d.deleted[-1] == reminder.message_id
    assert home.text.startswith("<b>Мои платежи</b>")
    assert home.text.count(f"напомню {moment}") == 3
    assert set((await d.db.reminder_state(d.dm.id)).snoozed) == {sub.id for sub in subs}
    # A reminder that has nothing left to put off says so and goes away.
    leftover = await _reminder(d, subs[0], tracked=False)
    await d.tap(leftover, "rem:later")
    assert d.answers[-1].text.startswith("Платёж уже изменился")
    assert d.deleted[-1] == leftover.message_id


async def test_snooze_preserves_open_draft(dialog):
    d = dialog
    await d.tap(await d.say("/add Интернет 100₽ завтра"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    reminder = await _reminder(d, sub)
    draft = await d.say("/add Телефон 200₽ завтра")
    await d.tap(await d.tap(reminder, "rem:later"), "rem:3h")
    assert d.deleted[-1] == reminder.message_id
    await d.tap(draft, "add:save")
    assert {s.name for s in await d.db.list_subscriptions(d.dm.id)} == {"Интернет", "Телефон"}


async def test_private_reminder_shrinks_to_what_is_left(dialog):
    from payping.scheduler import ReminderScheduler

    d = dialog
    for name in ("Интернет", "Телефон"):
        await d.tap(await d.say(f"/add {name} 100₽ завтра"), "add:save")
    first, second = await d.db.list_subscriptions(d.dm.id)
    reminder = await _reminder(d, first, second)
    home = await d.tap(reminder, f"sub:paid_rem:{first.id}:{first.next_billing_date}")
    left = d.messages[-2]
    assert left.message_id == reminder.message_id and reminder.message_id not in d.deleted
    assert left.text.startswith("<b>Завтра спишется</b>") and "Интернет" not in left.text
    assert _buttons(left) == [f"sub:paid_rem:{second.id}:{second.next_billing_date}", "rem:later"]

    # The scheduler follows the changes made anywhere else.
    scheduler = ReminderScheduler(d.bot, d.db)
    await d.tap(home, next(key for key in _buttons(home) if key.startswith("sub:undo_rem:")))
    await scheduler.run_once()
    back = d.messages[-1]
    assert (back.message_id, back.text) == (reminder.message_id, reminder.text)
    assert _buttons(back) == _buttons(reminder)
    for sub in await d.db.list_subscriptions(d.dm.id):
        await d.db.pay_subscription(sub, d.user.id)
    await scheduler.run_once()
    assert reminder.message_id in d.deleted
    assert await d.db.get_reminder_message(d.dm.id) is None


async def test_old_reminder_delete_failure_retires_buttons(dialog):
    from aiogram.exceptions import TelegramBadRequest

    d = dialog
    await d.tap(await d.say("/add Интернет 100₽ завтра"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    reminder = await _reminder(d, sub)

    async def transport(bot, method, **kwargs):
        if isinstance(method, DeleteMessage):
            raise TelegramBadRequest(method=method, message="message can't be deleted")
        return await d.transport(bot, method, **kwargs)

    d.bot.session.side_effect = transport
    await d.tap(reminder, f"sub:paid_rem:{sub.id}:{sub.next_billing_date}")
    closed = next(m for m in reversed(d.messages) if m.message_id == reminder.message_id)
    assert "оплачено" in closed.text and closed.reply_markup is None
    assert (await d.db.get_subscription(sub.id)).next_billing_date > sub.next_billing_date


@pytest.mark.parametrize("action", ["paid_rem", "snz", "view"])
async def test_private_reminder_of_the_previous_release_keeps_working(dialog, action):
    d = dialog
    card = await d.tap(await d.say("/add Интернет 100₽ завтра"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    due = sub.next_billing_date
    reminder = d.message(d.dm, d.me, "Завтра списание", reply_markup=_keyboard(
        [("Оплачено", f"sub:paid_rem:{sub.id}:{due}")],
        [("Через 3 часа", f"sub:snz:{sub.id}:3h:{due}"), ("Завтра", f"sub:snz:{sub.id}:1d:{due}")],
        [("Открыть платёж", f"sub:view:{sub.id}")],
    ))
    panel = await d.tap(reminder, next(key for key in _buttons(reminder) if f":{action}:" in key))
    assert panel.message_id == card.message_id and d.deleted[-1] == reminder.message_id
    assert await d.db.was_paid(sub.id, due) == (action == "paid_rem")
    assert bool((await d.db.reminder_state(d.dm.id)).snoozed) == (action == "snz")


async def test_home_respects_base_currency_and_shows_an_overdue_payment(dialog):
    d = dialog
    await d.tap(await d.say("/add Интернет 1000₽ 18"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    await d.db.update_space(d.dm.id, base_currency="USD")
    await d.db.update_subscription(
        sub.id, manual_payment=True, next_billing_date=sub.next_billing_date.replace(year=2025)
    )
    home = await d.say("/start")
    assert "≈ 10\u00a0$" in home.text.split("<b>Мои платежи</b>")[1]
    assert home.text.startswith("<b>Не оплачено</b>")
    assert _buttons(home) == ["add:start", "nav:list:0", "nav:total", "nav:settings"]
    # The main screens of the previous release had buttons for these payments.
    overdue = await d.db.get_subscription(sub.id)
    pay = f"sub:paid_rem:{sub.id}:{overdue.next_billing_date}"
    home = home.model_copy(update={"reply_markup": _keyboard([("Оплачено", pay)])}).as_(d.bot)
    paid = await d.tap(home, pay)
    assert paid.message_id == home.message_id
    assert await d.db.was_paid(sub.id, overdue.next_billing_date)


async def test_list_sort_by_cost_archive_counter_and_yearly_monthly_equiv(dialog):
    d = dialog
    await d.tap(await d.say("/add Дешёвый 100₽ завтра"), "add:save")
    await d.tap(await d.say("/add Дорогой 20$ послезавтра"), "add:save")
    card_year = await d.tap(await d.say("/add Плюс 4490₽ 25 год"), "add:save")
    assert "≈ 374\u00a0₽ в месяц" in card_year.text
    subs = await d.db.list_subscriptions(d.dm.id)
    annual = next(sub for sub in subs if sub.name == "Плюс")
    await d.db.update_subscription(annual.id, is_archived=True, is_paused=True)
    listing = await d.say("/list")
    assert any(
        btn.text == "Архив · 1"
        for row in listing.reply_markup.inline_keyboard
        for btn in row
    )
    assert listing.reply_markup.inline_keyboard[0][0].text.removeprefix("● ").startswith("Дешёвый")  # ● marks a payment due today
    by_cost = await d.tap(listing, "nav:list:0:cost")
    assert by_cost.reply_markup.inline_keyboard[0][0].text.removeprefix("● ").startswith("Дорогой")
    assert "самые дорогие" in by_cost.text


async def test_totals_cards_origin_navigation_and_export_files(dialog):
    d = dialog
    await d.tap(await d.say("/add ChatGPT 20$ 16 | Visa 4029"), "add:save")
    overview = await d.say("/total")
    assert "set:methods:0:total" in _buttons(overview)
    methods = await d.tap(overview, "set:methods:0:total")
    assert "nav:total:0" in _buttons(methods)
    assert "Visa 4029 · 1" in methods.reply_markup.inline_keyboard[0][0].text
    card_cb = next(val for val in _buttons(methods) if val.startswith("set:method:"))
    card = await d.tap(methods, card_cb)
    assert "Платежей: 1" in card.text and "<b>≈ 2\u00a0000\u00a0₽</b> в месяц" in card.text
    back_methods = await d.tap(card, "set:methods:0:total")
    back_totals = await d.tap(back_methods, "nav:total:0")
    assert back_totals.text == overview.text

    settings = await d.say("/settings")
    export_menu = await d.tap(settings, "set:export")
    await d.tap(export_menu, "set:export:csv")
    await d.tap(export_menu, "set:export:ics")
    assert len(d.documents) == 2
    csv_bytes = d.documents[0].document.data
    ics_bytes = d.documents[1].document.data
    assert csv_bytes.startswith(b"\xef\xbb\xbf") and "ChatGPT" in csv_bytes.decode("utf-8-sig")
    ics_text = ics_bytes.decode("utf-8")
    assert "BEGIN:VCALENDAR" in ics_text and "RRULE:FREQ=MONTHLY" in ics_text and "VALARM" in ics_text


async def test_cost_sorted_second_page_survives_return_from_payment_card(dialog):
    d = dialog
    for index in range(7):
        draft = await d.say(f"/add Платёж {index + 1}00₽ {index + 10}")
        await d.tap(draft, "add:save")
    listing = await d.say("/list")
    by_cost = await d.tap(listing, "nav:list:0:cost")
    second_page = await d.tap(by_cost, "nav:list:1:cost")
    view_cb = next(value for value in _buttons(second_page) if value.startswith("sub:view:"))
    card = await d.tap(second_page, view_cb)
    for action, title in (("history", "История"), ("manage", "Изменить")):
        button = next(value for value in _buttons(card) if value.startswith(f"sub:{action}:"))
        detail = await d.tap(card, button)
        assert detail.text.startswith(f"<b>{title}")
        assert view_cb in _buttons(detail)
        card = await d.tap(detail, view_cb)
        assert "nav:list:1:cost" in _buttons(card)
    restored = await d.tap(card, "nav:list:1:cost")
    assert restored.text == second_page.text
    assert restored.reply_markup == second_page.reply_markup


async def test_unexpected_error_answers_the_button(dialog, monkeypatch):
    d = dialog
    help_page = await d.tap(await d.say("/start"), "nav:help")

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("payping.handlers.helpers.home_screen", boom)
    await d.tap(help_page, "nav:home")
    assert d.answers[-1].show_alert and "пошло не так" in d.answers[-1].text


async def test_busy_group_gets_a_fresh_screen_instead_of_an_edit_far_above(dialog):
    d = dialog
    first = await d.say("/list", chat=d.group)
    d.ids = iter(range(first.message_id + 50, first.message_id + 10_000))
    fresh = await d.say("/total", chat=d.group)
    assert fresh.message_id != first.message_id
    assert first.message_id in d.deleted
    again = await d.say("/list", chat=d.group)
    assert again.message_id != first.message_id


async def test_erase_my_data_removes_private_chat_and_unlinks_groups(dialog):
    d = dialog
    card = await d.say("/add Личный 10₽ 15")
    await d.tap(card, "add:save")
    group_card = await d.say("/add Общий 20₽ 16", chat=d.group)
    await d.tap(group_card, "add:save")
    (shared,) = await d.db.list_subscriptions(d.group.id)
    await d.db.pay_subscription(shared, d.user.id)

    settings = await d.say("/settings")
    assert "set:erase" in _buttons(settings)
    confirm = await d.tap(settings, "set:erase")
    assert "Удалить мои данные?" in confirm.text
    assert "(1)" in confirm.text and "без твоего имени" in confirm.text
    assert set(_buttons(confirm)) == {"set:erase:ok", "set:export", "nav:settings"}

    done = await d.tap(confirm, "set:erase:ok")
    assert done.text.startswith("<b>Данные удалены</b>")
    assert await d.db.get_space(d.dm.id) is None
    async with d.db.conn.execute("SELECT COUNT(*) FROM subscriptions WHERE chat_id=?", (d.dm.id,)) as cur:
        assert (await cur.fetchone())[0] == 0
    (kept,) = await d.db.list_subscriptions(d.group.id)
    assert (kept.created_by_user_id, kept.created_by_name) == (0, "")
    async with d.db.conn.execute(
        "SELECT COUNT(*) FROM payment_history WHERE paid_by_user_id=?", (d.user.id,)
    ) as cur:
        assert (await cur.fetchone())[0] == 0
    async with d.db.conn.execute("SELECT COUNT(*) FROM screens WHERE chat_id=?", (d.dm.id,)) as cur:
        assert (await cur.fetchone())[0] == 0

    # Starting again works from a clean slate.
    home = await d.say("/start")
    assert home.text
    assert await d.db.list_subscriptions(d.dm.id) == []


async def test_erase_is_not_offered_in_groups(dialog):
    d = dialog
    settings = await d.say("/settings", chat=d.group)
    assert "set:erase" not in _buttons(settings)
    await d.tap(settings, "set:erase:ok")
    assert d.answers[-1].show_alert
    assert await d.db.get_space(d.group.id) is not None


async def test_main_screen_starts_with_the_nearest_payments(dialog):
    d = dialog
    await d.tap(await d.say("/add Интернет 100₽ завтра"), "add:save")
    home = await d.say("/start")
    assert home.text.startswith("<b>Завтра спишется</b>") and home.text.count("Интернет") == 1
    assert _buttons(home) == ["add:start", "nav:list:0", "nav:total", "nav:settings"]
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    postponed = await d.tap(await d.tap(await _reminder(d, sub), "rem:later"), "rem:3h")
    assert postponed.message_id == home.message_id
    assert postponed.text.startswith("<b>Мои платежи</b>")
    assert "<b>Отложено</b>" in postponed.text and postponed.text.count("Интернет") == 1
    assert _buttons(postponed) == _buttons(home)


@pytest.mark.parametrize("private", [True, False])
async def test_reminders_can_be_switched_off_and_on(dialog, private):
    d = dialog
    chat = d.dm if private else d.group
    await d.tap(await d.say("/add Интернет 100₽ завтра", chat=chat), "add:save")
    (sub,) = await d.db.list_subscriptions(chat.id)
    settings = await d.say("/settings", chat=chat)
    assert "Напоминания · <b>в 10:00</b>" in settings.text
    page = await d.tap(settings, "set:time")
    assert "✓ 10:00" in [b.text for row in page.reply_markup.inline_keyboard for b in row]

    reminder = await _reminder(d, sub)
    await d.db.add_snooze(sub.id, chat.id, datetime.now(UTC), sub.next_billing_date)
    settings = await d.tap(page, "set:remind:off")
    assert "Напоминания · <b>выключены</b>" in settings.text
    assert d.answers[-1].text == "Напоминания выключены"
    assert reminder.message_id in d.deleted
    assert await d.db.get_reminder_message(chat.id) is None
    assert not (await d.db.reminder_state(chat.id)).snoozed
    card = await d.tap(await d.say("/list", chat=chat), f"sub:view:{sub.id}")
    assert "Напоминания · выключены в настройках" in card.text
    leftover = await _reminder(d, sub, tracked=False)
    await d.tap(leftover, "rem:later")
    assert d.answers[-1].show_alert and "выключены" in d.answers[-1].text

    page = await d.tap(await d.say("/settings", chat=chat), "set:time")
    assert page.text.startswith("<b>Напоминания выключены</b>")
    assert "set:remind:off" not in _buttons(page)
    assert not any("✓" in b.text for row in page.reply_markup.inline_keyboard for b in row)
    settings = await d.tap(page, "set:hour:9")
    assert settings.text.startswith("<b>Настройки") and "<b>в 09:00</b>" in settings.text
    assert d.answers[-1].text == "Напоминания включены"
    space = await d.db.get_space(chat.id)
    assert (space.reminder_hour, space.reminders_off) == (9, False)


async def test_only_admins_switch_group_reminders_off(dialog):
    d = dialog
    settings = await d.say("/settings", chat=d.group)
    page = await d.tap(settings, "set:time")
    d.bot.get_chat_member.return_value = SimpleNamespace(status="member")
    await d.tap(page, "set:remind:off")
    assert d.answers[-1].show_alert
    assert not (await d.db.get_space(d.group.id)).reminders_off


async def test_start_always_answers_below_and_other_commands_reuse_the_screen(dialog):
    """After «Clear history» the bot can still edit its old screen, but nobody sees it."""
    d = dialog
    first = await d.say("/start")
    second = await d.say("/start")
    assert second.message_id != first.message_id and first.message_id in d.deleted
    assert (await d.say("/settings")).message_id == second.message_id
    # The command menu offers /menu, which does not leave old screens behind.
    home = await d.say("/menu")
    assert home.message_id == second.message_id and home.text == second.text


async def test_screen_too_old_to_delete_keeps_its_place(dialog):
    from aiogram.exceptions import TelegramBadRequest

    from payping.screens import MOVED_TEXT

    d = dialog
    await d.tap(await d.say("/add Интернет 100₽ завтра"), "add:save")
    home = await d.say("/start")

    async def transport(bot, method, **kwargs):
        if isinstance(method, DeleteMessage) and method.message_id == home.message_id:
            raise TelegramBadRequest(method=method, message="message can't be deleted")
        return await d.transport(bot, method, **kwargs)

    d.bot.session.side_effect = transport
    reminder = await _reminder(d, *await d.db.list_subscriptions(d.dm.id))
    await d.say("/list")
    left = next(m for m in reversed(d.messages) if m.message_id == home.message_id)
    assert left.text == MOVED_TEXT and left.reply_markup is None
    screen = await d.db.get_screen(d.dm.id, 0)
    assert screen.message_id > reminder.message_id and screen.anchor_id == home.message_id


async def test_screen_moves_below_a_reminder_that_stays(dialog):
    from payping.models import ReminderMessage

    d = dialog
    home = await d.say("/start")
    reminder = d.message(d.dm, d.me, "Напоминание")
    await d.db.save_reminder_message(ReminderMessage(
        d.dm.id, reminder.message_id, datetime.now(UTC), '{"day": "", "items": [], "extra": []}'
    ))
    listing = await d.say("/list")
    assert listing.message_id > reminder.message_id and home.message_id in d.deleted
    assert (await d.say("/total")).message_id == listing.message_id


async def _send_sticker(d, chat=None, reply=None):
    from aiogram.types import Sticker

    sticker = Sticker(
        file_id="s", file_unique_id="s", type="regular", width=1, height=1,
        is_animated=False, is_video=False,
    )
    await d.feed(message=d.message(
        chat or d.dm, d.user, None, sticker=sticker, reply_to_message=reply
    ))
    return d.messages[-1]


async def test_several_payments_are_added_one_after_another(dialog):
    d = dialog
    card = await d.say("Spotify 299 завтра\nКофе 5$ завтра\nпотом допишу\nДомен 1500 раз в год 31 апреля")
    assert "потом ещё 2" in card.text and "<b>Spotify</b>" in card.text
    assert "Не понял «потом допишу»." in card.text
    assert {"add:skip", "add:cancel"} <= set(_buttons(card))
    card = await d.tap(card, "add:save")
    assert "Spotify — сохранено" in card.text and "<b>Кофе</b>" in card.text
    assert "потом ещё 1" in card.text
    card = await d.tap(card, "add:skip")
    # The date does not exist, so the card asks for it and keeps everything else.
    assert "<b>Домен</b>" in card.text and "раз в год" in card.text
    assert "Не понял «31 апреля»." in card.text and "add:save" not in str(_buttons(card))
    card = await d.say("завтра")
    saved = await d.tap(card, "add:save")
    assert saved.message_id == card.message_id
    assert [sub.name for sub in await d.db.list_subscriptions(d.dm.id)] == ["Spotify", "Домен"]

    card = await d.say("Один 10 завтра\nДва 20 завтра")
    home = await d.tap(card, "add:cancel")
    assert "<b>Мои платежи</b>" in home.text
    assert len(await d.db.list_subscriptions(d.dm.id)) == 2


async def test_payment_typed_while_a_card_is_open_waits_for_its_turn(dialog):
    d = dialog
    card = await d.say("Spotify 299 завтра")
    card = await d.say("Кофе 5$ завтра")
    assert "<b>Spotify</b>" in card.text and "<b>Записал.</b>" in card.text
    card = await d.tap(card, "add:save")
    assert "<b>Кофе</b>" in card.text
    card = await d.say("просто текст")
    assert "<b>Карточка готова.</b>" in card.text and "<b>Кофе</b>" in card.text


async def test_name_alone_is_offered_as_a_new_payment(dialog):
    d = dialog
    hint = await d.say("Интернет")
    assert "Добавить платёж «Интернет»?" in hint.text
    card = await d.tap(hint, "add:start")
    assert "<b>Интернет</b>" in card.text and "Сколько стоит?" in card.text
    card = await d.say("600 руб в месяц, завтра")
    await d.tap(card, "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert (sub.name, sub.amount_minor, sub.billing_period) == ("Интернет", 60000, "monthly")

    # The name of an existing payment opens it instead of offering a second one.
    for text in ("интернет", "Интер"):
        opened = await d.say(text)
        assert opened.text.startswith("<b>Интернет</b>")
        assert f"sub:manage:{sub.id}" in _buttons(opened)


async def test_buttons_and_commands_can_be_typed_as_words(dialog):
    d = dialog
    for text, start in {
        "Настройки": "<b>Настройки</b>",
        "расходы": "<b>Расходы</b>",
        "мои платежи": "<b>Платежи</b>",
        "помощь!": "<b>Помощь</b>",
        "Добавить платёж": "<b>Новый платёж</b>",
    }.items():
        assert (await d.say(text)).text.startswith(start)
    # The words answer the question while a form is open, except for the way out of it.
    card = await d.say("Настройки")
    assert "Название · <b>Настройки</b>" in card.text
    home = await d.say("отмена")
    assert home.text.startswith("<i>Отменено</i>")
    assert (await d.say("Привет")).text.startswith("<b>Привет! Я PayPing</b>")
    # In a group people talk to each other, not to the bot.
    before = len(d.messages)
    await d.say("настройки", chat=d.group)
    assert len(d.messages) == before


async def test_sticker_or_unknown_command_does_not_lose_the_question(dialog):
    d = dialog
    card = await d.say("/add")
    for send in (lambda: _send_sticker(d), lambda: d.say("/foo")):
        again = await send()
        assert again.message_id == card.message_id
        assert "Как называется платёж?" in again.text and "add:cancel" in _buttons(again)
    card = await d.say("Интернет 600 завтра Visa")
    saved = await d.tap(card, "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)

    manage = await d.tap(saved, f"sub:manage:{sub.id}")
    question = await d.tap(manage, f"sub:edit:{sub.id}:amount")
    assert "Сейчас <b>600\u00a0₽</b>" in question.text
    for send in (lambda: _send_sticker(d), lambda: d.say("/foo"), lambda: d.say("хз")):
        again = await send()
        assert again.message_id == question.message_id
        assert _buttons(again) == _buttons(question)
    assert again.text.startswith("<b>Интернет · сумма</b>\n<b>Не понял «хз».</b>")
    await d.say("650")
    assert (await d.db.get_subscription(sub.id)).amount_minor == 65000

    # Without a question the main screen answers.
    assert "Не знаю такой команды" in (await d.say("/foo")).text
    assert "скриншоты" in (await _send_sticker(d)).text


async def test_group_question_survives_a_sticker_in_reply(dialog):
    d = dialog
    card = await d.say("/add Дом 100 завтра", chat=d.group)
    await d.tap(card, "add:save")
    (sub,) = await d.db.list_subscriptions(d.group.id)
    manage = await d.tap(await d.say("/list", chat=d.group), f"sub:view:{sub.id}")
    manage = await d.tap(manage, f"sub:manage:{sub.id}")
    question = await d.tap(manage, f"sub:edit:{sub.id}:amount")
    before = len(d.messages)
    await _send_sticker(d, chat=d.group)
    assert len(d.messages) == before  # Not an answer to the bot.
    again = await _send_sticker(d, chat=d.group, reply=question)
    assert "Понимаю только текст" in again.text and _buttons(again) == _buttons(question)
    # Ready answers in a group stay on buttons only: any message there may be meant for people.
    periods = await d.tap(await d.tap(again, f"sub:manage:{sub.id}"), f"sub:edit:{sub.id}:period")
    before = len(d.messages)
    await d.say("раз в год", chat=d.group, reply=periods)
    assert len(d.messages) == before


async def test_accidental_second_tap_is_ignored(dialog):
    d = dialog
    card = await d.say("Интернет 600 завтра")
    await d.tap(card, "add:save")
    answered = len(d.answers)
    await d.tap(card, "add:save")
    assert len(d.answers) == answered + 1 and not d.answers[-1].show_alert
    assert len(await d.db.list_subscriptions(d.dm.id)) == 1


async def test_buttons_of_a_lost_draft_lead_to_the_main_screen(dialog):
    d = dialog
    card = await d.say("Интернет 600 завтра")
    await d.db.conn.execute("DELETE FROM dialogs")
    d.dp.fsm.storage.storage.clear()
    home = await d.tap(card, "add:show:options")
    assert d.answers[-1].show_alert and "закрыт" in d.answers[-1].text
    assert home.message_id == card.message_id and home.text.startswith("<b>Привет!")


async def test_optional_details_can_be_removed_on_a_new_card(dialog):
    d = dialog
    card = await d.say("Интернет 600 завтра Visa")
    assert "Способ оплаты · Visa" in card.text
    options = await d.tap(card, "add:show:options")
    question = await d.tap(options, "add:show:method")
    card = await d.tap(question, "add:clear")
    assert "Visa" not in card.text and "add:show:options" in _buttons(card)
    promo = await d.tap(await d.tap(card, "add:show:options"), "add:show:promo")
    assert "add:clear" not in _buttons(promo)
    price = await d.say("16.02")
    assert "Сколько будет стоить после 16 февраля" in price.text
    card = await d.tap(price, "add:clear")
    assert "Промо-цена до 16 февраля" in card.text


async def test_optional_details_can_be_removed_from_a_payment(dialog):
    d = dialog
    saved = await d.tap(await d.say("Интернет 600 завтра Visa"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    question = await d.tap(await d.tap(saved, f"sub:manage:{sub.id}"), f"sub:edit:{sub.id}:method")
    assert "Сейчас Visa." in question.text
    card = await d.tap(question, f"sub:clear:{sub.id}:method")
    assert "✓ Сохранено" in card.text and "Visa" not in card.text
    question = await d.tap(await d.tap(card, f"sub:manage:{sub.id}"), f"sub:edit:{sub.id}:note")
    assert "sub:clear" not in str(_buttons(question))
    card = await d.say("Позвонить <оператору>")
    question = await d.tap(await d.tap(card, f"sub:manage:{sub.id}"), f"sub:edit:{sub.id}:note")
    assert "<blockquote>Позвонить &lt;оператору&gt;</blockquote>" in question.text
    await d.tap(question, f"sub:clear:{sub.id}:note")
    question = await d.tap(await d.tap(card, f"sub:manage:{sub.id}"), f"sub:edit:{sub.id}:promo")
    price = await d.say("16.02")
    await d.tap(price, f"sub:clear:{sub.id}:promo_amount")
    updated = await d.db.get_subscription(sub.id)
    assert (updated.payment_method, updated.note) == ("", "")
    assert updated.promo_end_date and updated.promo_after_amount_minor is None


async def test_answers_can_be_typed_on_screens_with_ready_choices(dialog):
    d = dialog
    saved = await d.tap(await d.say("Интернет 600 завтра"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)

    async def ask(screen, field):
        return await d.tap(await d.tap(screen, f"sub:manage:{sub.id}"), f"sub:edit:{sub.id}:{field}")

    question = await ask(saved, "period")
    assert "Сейчас каждый месяц." in question.text
    card = await d.say("раз в 2 недели")
    assert "раз в 2 недели" in card.text and "✓ Сохранено" in card.text
    await ask(card, "remind")
    card = await d.say("за неделю и за день")
    assert "Напомню · за 7 дней и за 1 день" in card.text

    settings = await d.say("/settings")
    await d.tap(settings, "set:tz")
    settings = await d.say("самара")
    assert "Самара (UTC+4)" in settings.text
    await d.tap(settings, "set:time")
    settings = await d.say("9 вечера")
    assert "<b>в 21:00</b>" in settings.text
    space = await d.db.get_space(d.dm.id)
    assert (space.timezone, space.reminder_hour) == ("Europe/Samara", 21)


async def test_passed_date_of_an_automatic_payment_moves_forward(dialog, monkeypatch):
    from datetime import date

    _set_today(monkeypatch, date(2026, 12, 14))
    d = dialog
    card = await d.say("Интернет 600 5.12")
    assert "Списание · <b>5 января</b>" in card.text
    saved = await d.tap(card, "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert (sub.next_billing_date, sub.anchor_day) == (date(2027, 1, 5), 5)
    await d.tap(await d.tap(saved, f"sub:manage:{sub.id}"), f"sub:edit:{sub.id}:date")
    await d.say("10 декабря")
    assert (await d.db.get_subscription(sub.id)).next_billing_date == date(2027, 1, 10)

    # A payment made by hand stays overdue until somebody marks it.
    await d.db.update_subscription(sub.id, manual_payment=True)
    listing = await d.tap(await d.say("/list"), f"sub:view:{sub.id}")
    await d.tap(await d.tap(listing, f"sub:manage:{sub.id}"), f"sub:edit:{sub.id}:date")
    card = await d.say("10 декабря")
    assert "Нужно было оплатить · <b>4 дня назад, 10 декабря</b>" in card.text


async def test_new_payment_with_a_known_name_offers_to_change_the_old_one(dialog):
    d = dialog
    await d.tap(await d.say("Netflix 799 завтра"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    card = await d.say("netflix 899 завтра")
    assert "«Netflix» уже есть: 799\u00a0₽" in card.text
    preview = await d.tap(card, f"add:dupe:{sub.id}")
    card = await d.tap(preview, "add:show:review")
    assert "899" in card.text
    preview = await d.tap(card, f"add:dupe:{sub.id}")
    menu = await d.tap(preview, f"sub:manage:{sub.id}")
    assert menu.text.startswith("<b>Изменить · Netflix</b>")
    await d.tap(menu, f"sub:edit:{sub.id}:amount")
    await d.say("899")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert sub.amount_minor == 89900


async def test_paid_one_off_payment_can_be_repeated(dialog):
    from datetime import timedelta

    d = dialog
    saved = await d.tap(await d.say("Подарок 5000 завтра разово"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    card = await d.tap(await d.tap(saved, f"sub:manage:{sub.id}"), f"sub:view:{sub.id}")
    receipt = await d.tap(card, f"sub:paid:{sub.id}:{sub.next_billing_date}")
    assert "<b>Подарок</b> · <i>оплачен</i>" in receipt.text
    listing = await d.say("/list")
    assert listing.reply_markup.inline_keyboard[0][0].text == "✓ Подарок · 5\u00a0000\u00a0₽ · оплачен"
    card = await d.tap(listing, f"sub:view:{sub.id}")
    question = await d.tap(card, f"sub:pause:{sub.id}:1")
    assert "когда оплатить?" in question.text
    refused = await d.say("завтра")  # The same date is already paid.
    assert "Эта дата не подходит." in refused.text
    card = await d.say("послезавтра")
    updated = await d.db.get_subscription(sub.id)
    assert not updated.is_paused and not updated.is_settled
    assert updated.next_billing_date == sub.next_billing_date + timedelta(days=1)


async def test_dead_ends_have_a_way_out(dialog):
    d = dialog
    for link in ("add_nope", "add_token_0"):
        refused = await d.say(f"/start {link}")
        assert _buttons(refused) == ["nav:list:0", "nav:home"]
    empty = await d.say("/total")
    assert _buttons(empty) == ["add:start", "nav:home"]


async def _group_reminder(d, *names, tracked=True):
    """A reminder in the group about payments due tomorrow."""
    for name in names:
        await d.tap(await d.say(f"/add {name} 100₽ завтра", chat=d.group), "add:save")
    subs = await d.db.list_subscriptions(d.group.id)
    return await _reminder(d, *subs, tracked=tracked), subs


async def test_reminder_shows_what_is_paid_and_what_is_put_off(dialog):
    d = dialog
    reminder, (water, power) = await _group_reminder(d, "Вода", "Свет")
    due = water.next_billing_date

    paid = await d.tap(reminder, f"sub:paid_rem:{water.id}:{due}")
    assert paid.message_id == reminder.message_id
    todo, done = paid.text.split("<b>Оплачено</b>")
    assert todo.startswith("<b>Завтра спишется</b>") and "Свет" in todo and "Вода" not in todo
    assert "✓ <b>Вода</b>" in done and "завтра" not in done

    assert _buttons(paid)[:2] == [f"sub:paid_rem:{power.id}:{due}", "rem:later"]
    later = await d.tap(await d.tap(paid, "rem:later"), "rem:1d")
    assert later.text.startswith("<b>Отложено</b>")
    assert re.search(r"<i>напомню \d+ [а-я]+ в \d\d:\d\d</i>", later.text)
    undone = await d.tap(later, next(b for b in _buttons(later) if b.startswith("sub:undo_rem:")))
    assert "Оплачено" not in undone.text and "<b>Отложено</b>" in undone.text

    # Paid in full it stays in the chat for good, so it must not speak of «завтра».
    for sub in (water, power):
        undone = await d.tap(undone, f"sub:paid_rem:{sub.id}:{due}")
    assert undone.text.startswith("<b>Оплачено</b>") and undone.text.count("✓") == 2
    assert not {"сегодня", "завтра", "через"} & set(undone.text.lower().split())


async def test_payment_from_a_reminder_renews_the_idle_main_screen(dialog):
    from dataclasses import replace
    from datetime import timedelta

    d = dialog
    reminder, (sub,) = await _group_reminder(d, "Вода")
    ((topic, screen),) = await d.db.list_screens(d.group.id)
    hour_ago = datetime.now(UTC) - timedelta(hours=1)
    # Somebody may be using the screen right now, so only an idle one is replaced.
    for shown_at, renewed in ((datetime.now(UTC), False), (hour_ago, True)):
        await d.db.save_screen(d.group.id, topic, replace(screen, shown_at=shown_at))
        paid = await d.tap(reminder, f"sub:paid_rem:{sub.id}:{sub.next_billing_date}")
        assert ((await d.db.get_screen(d.group.id, topic)).shown_at is None) == renewed
        await d.tap(paid, next(b for b in _buttons(paid) if b.startswith("sub:undo_rem:")))


async def test_replaced_reminder_still_works_and_names_only_dates(dialog):
    from payping.dates import format_date_ru

    d = dialog
    reminder, (water, power) = await _group_reminder(d, "Вода", "Свет", tracked=False)
    due = water.next_billing_date
    paid = await d.tap(reminder, f"sub:paid_rem:{water.id}:{due}")
    for part in ("<b>Не оплачено</b>", "<b>Свет</b>", "<b>Оплачено</b>", "✓ <b>Вода</b>"):
        assert part in paid.text
    assert paid.text.count(format_date_ru(due, due, full=True)) == 2
    paid = await d.tap(paid, f"sub:paid_rem:{power.id}:{due}")
    undo = next(b for b in _buttons(paid) if b.startswith(f"sub:undo_rem:{water.id}:"))
    undone = await d.tap(paid, undo)
    assert undone.text.index("Не оплачено") < undone.text.index("Вода") < undone.text.index("Свет")
    assert "завтра" not in undone.text.lower()


async def test_payment_opens_below_a_reminder_far_from_the_screen(dialog):
    d = dialog
    _, (sub,) = await _group_reminder(d, "Вода")
    sub = await d.db.update_subscription(sub.id, promo_end_date=sub.next_billing_date)
    reminder = await _reminder(d, sub, kind="promo")
    ((_, screen),) = await d.db.list_screens(d.group.id)
    far = reminder.model_copy(update={"message_id": screen.message_id + 100}).as_(d.bot)
    d.ids = iter(range(far.message_id + 50, far.message_id + 10_000))
    card = await d.tap(far, f"sub:view:{sub.id}")
    assert card.message_id > far.message_id and card.text.startswith("<b>Вода</b>")
    assert screen.message_id in d.deleted
    again = await d.tap(card, f"sub:manage:{sub.id}")
    assert again.message_id == card.message_id


@pytest.mark.parametrize(
    ("changes", "following"),
    [
        ({}, "Следующее списание "),
        ({"manual_payment": True}, "Следующая оплата "),
        ({"billing_period": "once"}, ""),
    ],
)
async def test_receipt_of_one_payment_in_a_group(dialog, changes, following):
    from payping.dates import format_date_ru

    d = dialog
    reminder, (sub,) = await _group_reminder(d, "Вода")
    await d.db.update_subscription(sub.id, **changes)
    due = sub.next_billing_date
    receipt = await d.tap(reminder, f"sub:paid_rem:{sub.id}:{due}")
    assert receipt.text.startswith("<b>Оплачено</b>")
    assert f"✓ <b>Вода</b> · 100\u00a0₽ · за {format_date_ru(due, due, full=True)}" in receipt.text
    assert ("Следующ" in receipt.text) == bool(following) and following in receipt.text
    undone = await d.tap(receipt, next(b for b in _buttons(receipt) if "undo_rem" in b))
    assert "Завтра" in undone.text and f"sub:paid_rem:{sub.id}:{due}" in _buttons(undone)


@pytest.mark.parametrize("ended", [True, False])
@pytest.mark.parametrize("answer", ["Убрать", "нет", "Не знаю", "500"])
async def test_without_a_promo_the_price_on_the_page_stays(dialog, monkeypatch, ended, answer):
    from datetime import date

    _set_today(monkeypatch, date(2026, 12, 14))
    d = dialog
    saved = await d.tap(await d.say("Кинопоиск 1₽ 28 декабря"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    # The next charge is already after the promo, so the page shows the usual price.
    end = date(2026, 12, 10) if ended else date(2026, 12, 20)
    await d.db.update_subscription(sub.id, promo_end_date=end, promo_after_amount_minor=44900)
    manage = await d.tap(saved, f"sub:manage:{sub.id}")
    assert "449\u00a0₽" in manage.text
    if answer == "500":
        await d.tap(manage, f"sub:edit:{sub.id}:amount")
        card = await d.say(answer)
    else:
        question = await d.tap(manage, f"sub:edit:{sub.id}:promo")
        assert ("Прошлая закончилась 10 декабря." in question.text) == ended
        if answer == "Убрать":
            card = await d.tap(question, f"sub:clear:{sub.id}:promo")
        else:
            card = await d.say("нет" if answer == "нет" else "16.02")
        if answer == "Не знаю":  # A new promo, and what comes after it is not known.
            card = await d.tap(card, f"sub:clear:{sub.id}:promo_amount")
    updated = await d.db.get_subscription(sub.id)
    price = updated.amount_on(updated.next_billing_date)
    if answer == "500":
        assert price == 50000 and (updated.promo_end_date is None) == ended
    elif answer == "Не знаю":
        assert updated.promo_end_date == date(2027, 2, 16)
        assert price == (44900 if ended else 100)
    else:
        assert price == updated.amount_minor == 44900 and updated.promo_end_date is None
        assert "449\u00a0₽" in card.text and "Промо" not in card.text


async def test_buttons_of_messages_sent_before_the_update_still_work(dialog):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    d = dialog
    await d.tap(await d.say("Интернет 600 завтра Visa"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    old = {
        "set:methods:0": "<b>Способы оплаты</b>",
        f"sub:details:{sub.id}": "<b>Изменить · Интернет</b>",
        f"sub:actions:{sub.id}": "<b>Изменить · Интернет</b>",
        f"sub:view:{sub.id}:0": "<b>Интернет</b>",
        "nav:help": "<b>Помощь</b>",
    }
    for data, start in old.items():
        button = InlineKeyboardButton(text="Старая кнопка", callback_data=data)
        markup = InlineKeyboardMarkup(inline_keyboard=[[button]])
        message = d.message(d.dm, d.me, "Старый экран", reply_markup=markup)
        shown = await d.tap(message, data)
        assert shown.text.startswith(start), data
        assert not d.answers[-1].show_alert


async def test_refusal_says_who_may_change_the_payments_of_a_group(dialog):
    d = dialog
    await d.tap(await d.say("/add Дом 100₽ завтра", chat=d.group), "add:save")
    (sub,) = await d.db.list_subscriptions(d.group.id)
    page = await d.tap(await d.say("/list", chat=d.group), f"sub:view:{sub.id}")
    d.bot.get_chat_member.return_value = SimpleNamespace(status="left")
    assert await d.tap(page, f"sub:manage:{sub.id}") is page
    assert d.answers[-1].show_alert and "что ты участник этой группы" in d.answers[-1].text
    d.bot.get_chat_member.return_value = SimpleNamespace(status="member")
    await d.db.update_space(d.group.id, group_edit_policy="admins")
    assert await d.tap(page, f"sub:paid:{sub.id}:{sub.next_billing_date}") is page
    assert d.answers[-1].text == "Платежи этой группы меняют только администраторы."


async def test_payment_saved_for_a_group_is_confirmed_in_the_private_chat(dialog):
    d = dialog
    group = await d.db.ensure_space(d.group.id, "supergroup", "Дом")
    await d.say(f"/start add_{group.invite_token}")
    receipt = await d.tap(await d.say("Вода 100₽ завтра"), "add:save")
    assert receipt.chat.id == d.dm.id
    assert receipt.text.startswith("<i>✓ Вода — сохранено в чат «Дом»</i>\n\n")


async def test_automatic_payment_put_off_to_the_next_day_is_not_an_upcoming_one(dialog):
    from datetime import date

    from payping.screens import due_soon

    d = dialog
    await d.tap(await d.say("Интернет 600 завтра"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    today = sub.next_billing_date
    (item,) = due_soon([sub], {}, date.fromordinal(today.toordinal() + 1))
    assert (item.kind, item.days_before) == ("billing", -1)
    manual = await d.db.update_subscription(sub.id, manual_payment=True)
    (item,) = due_soon([manual], {}, date.fromordinal(today.toordinal() + 1))
    assert item.kind == "overdue"
