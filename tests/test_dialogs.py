from datetime import UTC, datetime
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, ForceReply, Message, Update, User

from payping.handlers.guards import valid_callback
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
        self.ids = count(1000)
        self.fx = FxRatesService(db)
        self.fx.get_rates = AsyncMock(side_effect=AssertionError("unexpected FX request"))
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
        if isinstance(method, DeleteMessage):
            self.deleted.append(method.message_id)
            return True
        assert isinstance(method, (SendMessage, EditMessageText)), type(method)
        chat = self.dm if method.chat_id == self.dm.id else self.group
        message = self.message(chat, self.me, method.text)
        if isinstance(method, EditMessageText):
            message = message.model_copy(update={"message_id": method.message_id})
        if isinstance(method.reply_markup, ForceReply):
            self.prompt = message
        else:
            message = message.model_copy(update={"reply_markup": method.reply_markup})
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
        call = CallbackQuery(
            id=str(next(self.ids)),
            from_user=self.user,
            chat_instance="chat",
            message=message,
            data=value,
        )
        await self.feed(callback_query=call)
        return self.messages[-1]


@pytest.fixture
def dialog(dispatcher, db):
    return Dialog(dispatcher, db)


async def test_quick_add_stale_save_paid_pause_delete(dialog):
    d = dialog
    first = await d.say("/add Первый 10₽ 15")
    second = await d.say("/add Второй 20₽ 16")
    await d.tap(first, "add:save")
    assert await d.db.list_subscriptions(d.dm.id) == []
    card = await d.tap(second, "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    assert sub.name == "Второй"
    pay = card.reply_markup.inline_keyboard[0][0].callback_data
    paid = await d.tap(card, pay)
    await d.tap(card, pay)
    assert (await d.db.get_subscription(sub.id)).next_billing_date != sub.next_billing_date
    async with d.db.conn.execute("SELECT COUNT(*) FROM payment_history") as cur:
        assert (await cur.fetchone())[0] == 1
    manage = await d.tap(paid, f"sub:manage:{sub.id}")
    pause = f"sub:pause:{sub.id}:0"
    paused = await d.tap(manage, pause)
    await d.tap(manage, pause)
    assert (await d.db.get_subscription(sub.id)).is_paused
    confirm = await d.tap(paused, f"sub:del:{sub.id}")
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
    filled = await d.tap(period, "add:per:every_28d")
    options = await d.tap(filled, "add:show:options")
    await d.tap(options, "add:show:note")
    confirm = await d.say("<дом>")
    assert confirm.message_id == panel.message_id
    assert "&lt;дом&gt;" in confirm.text
    await d.tap(confirm, "add:save")
    announcement, receipt = d.messages[-2:]
    assert announcement.chat.id == space.chat_id
    assert receipt.chat.id == d.dm.id and "Дом &lt;3" in receipt.text
    await d.tap(receipt, "nav:list:0")
    assert "Список пока пуст" in d.messages[-1].text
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
    assert "Доступ" in d.messages[-1].text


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
    assert "Сводка расходов" in report.text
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


async def test_edit_currency_stale_panel_and_cancel(dialog):
    d = dialog
    card = await d.tap(await d.say("/add Дом 10₽ 16"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:edit:{sub.id}:amount")
    old = await d.say("15")
    fresh = await d.say("25")
    await d.tap(old, f"sub:ecur:{sub.id}:1500:USD")
    assert await d.db.get_subscription(sub.id) == sub
    card = await d.tap(fresh, f"sub:ecur:{sub.id}:2500:USD")
    updated = await d.db.get_subscription(sub.id)
    assert (updated.amount_minor, updated.currency) == (2500, "USD")
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:edit:{sub.id}:note")
    await d.say("/cancel")
    await d.say("это уже не заметка")
    assert await d.db.get_subscription(sub.id) == updated


async def test_group_scope_and_admin_controls(dialog):
    d = dialog
    card = await d.tap(await d.say("/add Личный 10₽ 16"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    listing = await d.say("/list")
    await d.tap(listing.model_copy(update={"chat": d.group}), f"sub:view:{sub.id}")
    assert d.answers[-1].show_alert
    for key in ("del", "pause", "paid", "edit", "manage"):
        screen = card if key in {"del", "paid", "manage"} else manage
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


async def test_group_reminder_snooze_and_paid_keep_other_buttons(dialog):
    from payping.keyboards import reminder_actions_kb

    d = dialog
    for name in ("А", "Б"):
        panel = await d.say(f"/add {name} 10₽ 16", chat=d.group)
        card = await d.tap(panel, "add:save")
    subs = await d.db.list_subscriptions(d.group.id)
    sub = subs[0]
    due = sub.next_billing_date.isoformat()
    digest = card.model_copy(update={"reply_markup": reminder_actions_kb(subs)})
    await d.tap(digest, f"sub:snz:{sub.id}:3h:{due}")
    await d.tap(digest, f"sub:snz:{sub.id}:1d:{due}")
    from datetime import timedelta

    assert len(await d.db.list_due_snoozes(datetime.now(UTC) + timedelta(days=2))) == 1
    await d.tap(digest, f"sub:paid_rem:{sub.id}:{due}")
    assert await d.db.list_due_snoozes(datetime.now(UTC) + timedelta(days=2)) == []
    await d.tap(digest, f"sub:paid_rem:{subs[1].id}:{due}")
    assert all(
        s.next_billing_date > sub.next_billing_date
        for s in await d.db.list_subscriptions(d.group.id)
    )


async def test_restricted_former_member_cannot_open_deep_link(dialog):
    d = dialog
    space = await d.db.ensure_space(d.group.id, "supergroup", "Дом")
    d.bot.get_chat_member.return_value = SimpleNamespace(status="restricted", is_member=False)
    denied = await d.say(f"/start add_{space.invite_token}")
    assert "Не удалось подтвердить" in denied.text
    d.bot.get_chat_member.return_value = SimpleNamespace(status="restricted", is_member=True)
    wizard = await d.say(f"/start add_{space.invite_token}")
    assert "Новый платёж" in wizard.text


async def test_resume_one_time_requires_unpaid_date_and_supports_rename(dialog):
    d = dialog
    card = await d.tap(await d.say("/add Дом 100₽ сегодня разово"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:edit:{sub.id}:name")
    card = await d.say("Дом & сад")
    assert "Дом &amp; сад" in card.text
    paid = await d.tap(card, f"sub:paid:{sub.id}:{sub.next_billing_date}")
    assert (await d.db.get_subscription(sub.id)).is_paused
    await d.tap(paid, f"sub:pause:{sub.id}:1")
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
    from time import monotonic

    d = dialog
    card = await d.tap(await d.say("/add Дом 100₽ 16"), "add:save")
    (sub,) = await d.db.list_subscriptions(d.dm.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:edit:{sub.id}:note")
    monkeypatch.setattr("payping.handlers.guards.monotonic", lambda: monotonic() + 86401)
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


async def test_group_reply_in_different_topic_and_private_stale_reply(dialog):
    d = dialog
    card = await d.tap(await d.say("/add Дом 100₽ 16", chat=d.group), "add:save")
    (sub,) = await d.db.list_subscriptions(d.group.id)
    manage = await d.tap(card, f"sub:manage:{sub.id}")
    await d.tap(manage, f"sub:edit:{sub.id}:note")
    wrong_topic = d.message(d.group, d.user, "другая тема", reply_to_message=d.prompt)
    await d.feed(message=wrong_topic.model_copy(update={"message_thread_id": 88}))
    assert (await d.db.get_subscription(sub.id)).note == ""
    await d.say("семья", chat=d.group, reply=d.prompt)
    assert (await d.db.get_subscription(sub.id)).note == "семья"
    first = await d.say("/add")
    await d.say("/add")
    error = await d.say("устаревший ответ", reply=first)
    assert "старый вопрос" in error.text


def _buttons(message):
    return [button.callback_data for row in message.reply_markup.inline_keyboard for button in row]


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
    assert len(_buttons(saved)) == 5
    assert len(d.deleted) == 1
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
    assert "Без валюты — EUR" in screens[0].text
    assert "прочитать сумму" in screens[1].text
    assert "20\u00a0€" in screens[2].text
    assert "прочитать дату" in screens[3].text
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
    assert "Ответь на эту карточку" in amount.text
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
    assert "Платёж уже есть в /list группы" in receipt.text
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
    hint = await d.say("привет")
    assert "ChatGPT 20$ 16" in hint.text
    settings = await d.say("/settings")
    time_panel = await d.tap(settings, "set:time")
    assert len(_buttons(time_panel)) == 11  # 9 presets + custom + back
    prompt = await d.tap(time_panel, "set:time_custom")
    assert prompt.message_id == settings.message_id
    updated = await d.say("09:30")
    assert updated.message_id == settings.message_id
    space = await d.db.get_space(d.dm.id)
    assert (space.reminder_hour, space.reminder_minute) == (9, 30)
