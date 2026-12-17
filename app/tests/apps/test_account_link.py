"""Connecting a Telegram and a Bale chat to one Mirza account with a code."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.bots.common import account_link as al
from apps.bots.common.events import CallbackEvent, MessageEvent, Sender


class FakeRedis:
    def __init__(self):
        self.d = {}

    async def set(self, key, value, nx=False, ex=None, get=False):
        if nx and key in self.d:
            return None
        previous = self.d.get(key)
        self.d[key] = str(value)
        return previous if get else True

    async def get(self, key):
        return self.d.get(key)

    async def getdel(self, key):
        return self.d.pop(key, None)

    async def delete(self, key):
        self.d.pop(key, None)

    async def incr(self, key):
        self.d[key] = str(int(self.d.get(key, 0)) + 1)
        return int(self.d[key])

    async def expire(self, key, seconds, nx=False):
        return True


class FakeUsso:
    def __init__(self):
        self.owners = {}

    async def get_user_by_identifier(self, kind, value):
        uid = self.owners.get((kind, value))
        return SimpleNamespace(uid=uid) if uid else None

    async def ensure_identifier(self, uid, kind, value, meta_data=None):
        owner = self.owners.setdefault((kind, value), uid)
        if owner != uid:
            raise RuntimeError("conflict")


@pytest.fixture
def env(monkeypatch):
    redis, usso = FakeRedis(), FakeUsso()
    users = {}

    @asynccontextmanager
    async def client():
        yield usso

    async def get_bot_user(platform, mid):
        return users.get(mid)

    async def save_linked(event, uid):
        users[str(event.sender.id)] = SimpleNamespace(usso_user_id=uid)

    notify = AsyncMock()
    monkeypatch.setattr(al, "get_redis", lambda: redis)
    monkeypatch.setattr(al, "usso_accounts_client", client)
    monkeypatch.setattr(al, "_get_bot_user", get_bot_user)
    monkeypatch.setattr(al, "_save_linked_bot_user", save_linked)
    monkeypatch.setattr(al, "invalidate_usso_user_cache", AsyncMock())
    monkeypatch.setattr(al, "_notify_source", notify)
    ctx = SimpleNamespace(
        renderer=SimpleNamespace(send_text=AsyncMock(), send_inline_text=AsyncMock()),
        platform="bale",
    )
    return SimpleNamespace(redis=redis, usso=usso, users=users, ctx=ctx, notify=notify)


def _msg(text, platform="bale", chat_type="private", uid=77):
    return MessageEvent(
        platform=platform,
        chat_id=uid,
        chat_type=chat_type,
        message_id=1,
        text=text,
        sender=Sender(id=uid),
    )


def _cb(data, platform="bale", uid=77):
    return CallbackEvent(
        platform=platform, chat_id=uid, message_id=2, data=data, sender=Sender(id=uid)
    )


async def _code(uid="acc-1", platform="telegram"):
    return await al.issue_code(uid, platform, chat_id=5, label="Seyed")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/start link_12345678", "12345678"),
        ("اتصال 12345678", "12345678"),
        ("اتصال ۱۲۳۴۵۶۷۸", "12345678"),
        ("  اتصال  1234 5678 ", "12345678"),
        ("/start", None),
        ("/start ref_abc", None),
        ("اتصال به اینترنت قطع شده", None),
        ("12345678", None),
    ],
)
def test_parse(value, expected):
    assert al.parse_code(value) == expected


@pytest.mark.asyncio
async def test_a_new_code_cancels_the_previous_one(env):
    first = await _code()
    second = await _code()
    assert await al.peek_code(first) is None
    assert (await al.peek_code(second))["uid"] == "acc-1"


@pytest.mark.asyncio
async def test_code_alone_links_nothing_until_confirmed(env):
    code = await _code()
    assert await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    assert env.usso.owners == {}
    env.ctx.renderer.send_inline_text.assert_awaited_once()
    assert await al.has_pending("bale", "77")


@pytest.mark.asyncio
async def test_confirm_links_the_messenger_to_the_source_account(env):
    code = await _code()
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    assert await al.handle_callback(_cb("acctlink:yes"), env.ctx, "fa")
    assert env.usso.owners == {("bale_id", "77"): "acc-1"}
    assert env.users["77"].usso_user_id == "acc-1"
    env.notify.assert_awaited_once()
    assert not await al.has_pending("bale", "77")


@pytest.mark.asyncio
async def test_bale_to_telegram(env):
    env.ctx.platform = "telegram"
    code = await _code(platform="bale")
    await al.handle_message(_msg(f"/start link_{code}", "telegram"), env.ctx, "fa")
    await al.handle_callback(_cb("acctlink:yes", "telegram"), env.ctx, "fa")
    assert env.usso.owners == {("telegram_id", "77"): "acc-1"}


@pytest.mark.asyncio
async def test_a_code_works_once(env):
    code = await _code()
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    await al.handle_message(_msg(f"اتصال {code}", uid=88), env.ctx, "fa")
    await al.handle_callback(_cb("acctlink:yes"), env.ctx, "fa")
    await al.handle_callback(_cb("acctlink:yes", uid=88), env.ctx, "fa")
    assert env.usso.owners == {("bale_id", "77"): "acc-1"}


@pytest.mark.asyncio
async def test_saying_no_links_nothing(env):
    code = await _code()
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    await al.handle_callback(_cb("acctlink:no"), env.ctx, "fa")
    assert env.usso.owners == {}
    assert not await al.has_pending("bale", "77")


@pytest.mark.asyncio
async def test_confirm_without_a_pending_code_does_nothing(env):
    await al.handle_callback(_cb("acctlink:yes"), env.ctx, "fa")
    assert env.usso.owners == {}


@pytest.mark.asyncio
async def test_existing_other_account_is_never_taken_over(env):
    env.usso.owners["bale_id", "77"] = "acc-2"
    code = await _code()
    assert await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    env.ctx.renderer.send_inline_text.assert_not_awaited()
    assert env.usso.owners == {("bale_id", "77"): "acc-2"}


@pytest.mark.asyncio
async def test_local_account_is_never_taken_over(env):
    env.users["77"] = SimpleNamespace(usso_user_id="acc-2")
    code = await _code()
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    env.ctx.renderer.send_inline_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_account_created_between_code_and_confirm_blocks_the_link(env):
    code = await _code()
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    env.usso.owners["bale_id", "77"] = "acc-2"
    await al.handle_callback(_cb("acctlink:yes"), env.ctx, "fa")
    assert env.usso.owners == {("bale_id", "77"): "acc-2"}
    assert "77" not in env.users


@pytest.mark.asyncio
async def test_same_platform_code_is_refused(env):
    code = await _code(platform="bale")
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    env.ctx.renderer.send_inline_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_wrong_guesses_are_limited(env):
    code = await _code()
    for _ in range(al.MAX_FAILURES):
        await al.handle_message(_msg("اتصال 00000000"), env.ctx, "fa")
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    env.ctx.renderer.send_inline_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_groups_are_ignored(env):
    code = await _code()
    assert not await al.handle_message(
        _msg(f"اتصال {code}", chat_type="group"), env.ctx, "fa"
    )


@pytest.mark.asyncio
async def test_ordinary_messages_are_not_consumed(env):
    assert not await al.handle_message(_msg("سلام"), env.ctx, "fa")
    assert not await al.handle_callback(_cb("settings:lang:fa"), env.ctx, "fa")


@pytest.mark.asyncio
async def test_no_account_is_created_while_a_link_waits_for_confirmation(env):
    from apps.bots.common.handler_context import onboard_or_prompt

    code = await _code(platform="bale")
    env.ctx.platform = "telegram"
    event = _msg(f"/start link_{code}", "telegram")
    await al.handle_message(event, env.ctx, "fa")
    env.ctx.renderer.send_text.reset_mock()
    assert not await onboard_or_prompt(env.ctx, _msg("سلام", "telegram"), "fa")
    env.ctx.renderer.send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_label_is_escaped_in_the_confirmation(env):
    code = await al.issue_code("acc-1", "telegram", chat_id=5, label="<b>x</b>")
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    body = env.ctx.renderer.send_inline_text.await_args.args[1]
    assert "<b>x</b>" not in body


def test_linked_bale_user_counts_as_verified():
    from apps.bots.common.auth_gate import _identity_verified

    user = SimpleNamespace(
        phone_verified=False, linked_by_code=True, usso_user_id="acc-1"
    )
    assert _identity_verified(user, "bale")
    user.linked_by_code = False
    assert not _identity_verified(user, "bale")


def test_menu_has_the_products_button():
    from apps.bots.common.keyboards import main_menu_keyboard
    from apps.bots.common.menu import resolve_menu_action
    from utils.i18n import button

    labels = [b.label for row in main_menu_keyboard().rows for b in row]
    assert button("mirza_products") in labels
    assert resolve_menu_action(button("mirza_products")) == "mirza_products"


@pytest.mark.parametrize(
    ("platform", "shown", "hidden"),
    [("telegram", "ble.ir", "t.me"), ("bale", "t.me", "ble.ir")],
)
def test_products_show_the_other_messenger(platform, shown, hidden):
    from apps.bots.common.keyboards import mirza_products_keyboard

    urls = [b.url for row in mirza_products_keyboard(platform).rows for b in row]
    assert any(shown in u for u in urls)
    assert not any(hidden in u for u in urls)


@pytest.mark.asyncio
async def test_a_burst_of_guesses_is_limited(env, monkeypatch):
    import asyncio

    looked = []
    real = al.peek_code

    async def slow_peek(code):
        looked.append(code)
        await asyncio.sleep(0.01)
        return await real(code)

    monkeypatch.setattr(al, "peek_code", slow_peek)
    await asyncio.gather(*[
        al.handle_message(_msg(f"اتصال {n:08d}"), env.ctx, "fa") for n in range(50)
    ])
    assert len(looked) == al.MAX_FAILURES


@pytest.mark.asyncio
async def test_guesses_from_many_accounts_hit_the_global_limit(env, monkeypatch):
    monkeypatch.setattr(al, "MAX_GLOBAL_ATTEMPTS", 3)
    for uid in range(3):
        await al.handle_message(_msg("اتصال 00000000", uid=uid), env.ctx, "fa")
    code = await _code()
    await al.handle_message(_msg(f"اتصال {code}", uid=99), env.ctx, "fa")
    env.ctx.renderer.send_inline_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_is_set_before_the_slow_account_lookup(env, monkeypatch):
    seen = []

    async def lookup(platform, mid):
        seen.append(await al.has_pending(platform, mid))
        return ""

    monkeypatch.setattr(al, "_existing_account", lookup)
    code = await _code()
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    assert seen == [True]


@pytest.mark.asyncio
async def test_pending_stays_while_the_account_is_being_attached(env, monkeypatch):
    seen = []
    key = al._PENDING_KEY.format("bale", "77")

    async def ensure(uid, kind, value, meta_data=None):
        seen.append(key in env.redis.d)

    code = await _code()
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    monkeypatch.setattr(env.usso, "ensure_identifier", ensure)
    await al.handle_callback(_cb("acctlink:yes"), env.ctx, "fa")
    assert seen == [True]
    assert key not in env.redis.d


@pytest.mark.asyncio
async def test_unsynced_phone_account_is_never_taken_over(env):
    env.users["77"] = SimpleNamespace(usso_user_id="", phone_verified=True)
    code = await _code()
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    env.ctx.renderer.send_inline_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_taps_at_once_leave_one_live_code(env):
    import asyncio

    codes = await asyncio.gather(_code(), _code())
    live = [c for c in codes if await al.peek_code(c)]
    assert len(live) == 1


@pytest.mark.asyncio
async def test_pending_for_a_dead_code_does_not_block(env):
    code = await _code()
    await al.handle_message(_msg(f"اتصال {code}"), env.ctx, "fa")
    await _code()
    assert not await al.has_pending("bale", "77")
