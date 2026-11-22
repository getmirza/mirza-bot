"""Tests for the 30-day inbound/outbound message audit log."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from apps.bots.common.events import MessageEvent, Sender
from apps.bots.common.message_log import (
    MAX_CONTENT_CHARS,
    LoggingRenderer,
    log_inbound,
    log_outbound,
    wrap_logging_renderer,
)
from apps.bots.common.models import MessageLog


@pytest.mark.asyncio
async def test_log_inbound_persists_metadata(db: None) -> None:
    event = MessageEvent(
        platform="telegram",
        chat_id=42,
        chat_type="private",
        message_id=99,
        text="سلام",
        content_type="text",
        sender=Sender(
            id=7,
            username="mahdi",
            first_name="Mahdi",
            last_name="T",
        ),
    )

    await log_inbound(event, bot_name="mirza_bot")

    stored = await MessageLog.find_one({"direction": "inbound", "chat_id": "42"})
    assert stored is not None
    assert stored.platform_user_id == "7"
    assert stored.username == "mahdi"
    assert stored.first_name == "Mahdi"
    assert stored.content == "سلام"
    assert stored.bot_name == "mirza_bot"
    assert stored.message_id == "99"


@pytest.mark.asyncio
async def test_log_inbound_persists_forward_source(db: None) -> None:
    forward_from = {
        "kind": "channel",
        "id": "-1007",
        "username": "news",
        "title": "News",
    }
    event = MessageEvent(
        platform="telegram",
        chat_id=43,
        message_id=101,
        text="https://example.com/story",
        sender=Sender(id=8),
        metadata={"forwarded": True, "forward_from": forward_from},
    )

    await log_inbound(event, bot_name="mirza_bot")

    stored = await MessageLog.find_one({"direction": "inbound", "message_id": "101"})
    assert stored is not None
    assert stored.forward_from == forward_from


@pytest.mark.asyncio
async def test_log_inbound_persists_bot_sender_flag(db: None) -> None:
    event = MessageEvent(
        platform="telegram",
        chat_id=42,
        chat_type="private",
        message_id=100,
        text="bot message",
        sender=Sender(id=8, is_bot=True),
    )

    await log_inbound(event, bot_name="mirza_bot")

    stored = await MessageLog.find_one({"direction": "inbound", "message_id": "100"})
    assert stored is not None
    assert stored.sender_is_bot is True


@pytest.mark.asyncio
async def test_logging_renderer_send_text_persists_outbound(db: None) -> None:
    inner = MagicMock()
    sent = MagicMock()
    sent.id = 555
    inner.send_text = AsyncMock(return_value=sent)

    wrapped = LoggingRenderer(inner, platform="telegram", bot_name="mirza_bot")
    result = await wrapped.send_text(42, "پاسخ بات", reply_to=10)

    assert result is sent
    stored = await MessageLog.find_one({"direction": "outbound", "chat_id": "42"})
    assert stored is not None
    assert stored.content == "پاسخ بات"
    assert stored.message_id == "555"
    assert stored.reply_to_message_id == "10"
    assert stored.bot_name == "mirza_bot"


@pytest.mark.asyncio
async def test_log_inbound_swallows_save_errors(db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(self: MessageLog) -> None:
        raise RuntimeError("mongo down")

    monkeypatch.setattr(MessageLog, "save", boom)

    event = MessageEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        text="x",
        sender=Sender(id=3),
    )
    await log_inbound(event, bot_name="bot")  # must not raise


@pytest.mark.asyncio
async def test_long_content_is_truncated(db: None) -> None:
    long_text = "a" * (MAX_CONTENT_CHARS + 500)
    await log_outbound(
        platform="telegram",
        bot_name="bot",
        chat_id=9,
        content=long_text,
        message_id=1,
    )
    stored = await MessageLog.find_one({"chat_id": "9", "direction": "outbound"})
    assert stored is not None
    assert len(stored.content) <= MAX_CONTENT_CHARS
    assert stored.content.endswith("…[truncated]")


@pytest.mark.asyncio
async def test_wrap_logging_renderer_is_idempotent() -> None:
    inner = MagicMock()
    once = wrap_logging_renderer(inner, platform="telegram", bot_name="b")
    twice = wrap_logging_renderer(once, platform="telegram", bot_name="b")
    assert once is twice
    assert isinstance(once, LoggingRenderer)


@pytest.mark.asyncio
async def test_contact_request_prompt_is_audited(db: None) -> None:
    """The phone-number prompt bypassed the proxy and never reached the log."""
    inner = MagicMock()
    inner.send_contact_request = AsyncMock(return_value=None)
    proxy = LoggingRenderer(inner, platform="telegram", bot_name="mirza_bot")

    await proxy.send_contact_request(
        "contact-prompt-chat", "برای ادامه شماره را بفرستید", reply_to=11
    )

    inner.send_contact_request.assert_awaited_once_with(
        "contact-prompt-chat", "برای ادامه شماره را بفرستید", reply_to=11
    )
    stored = await MessageLog.find_one(
        {"direction": "outbound", "chat_id": "contact-prompt-chat"}
    )
    assert stored is not None
    assert stored.content == "برای ادامه شماره را بفرستید"
    assert stored.reply_to_message_id == "11"


@pytest.mark.asyncio
async def test_failed_contact_request_is_not_logged(db: None) -> None:
    inner = MagicMock()
    inner.send_contact_request = AsyncMock(side_effect=RuntimeError("blocked"))
    proxy = LoggingRenderer(inner, platform="telegram", bot_name="mirza_bot")

    with pytest.raises(RuntimeError):
        await proxy.send_contact_request("contact-fail-chat", "x", reply_to=1)

    assert (
        await MessageLog.find_one(
            {"direction": "outbound", "chat_id": "contact-fail-chat"}
        )
        is None
    )


@pytest.mark.asyncio
async def test_log_inbound_drops_a_third_persons_identity(db: None) -> None:
    for msg_id, raw in (
        (102, {"kind": "user", "id": "5", "username": "u", "title": "T"}),
        (103, {"kind": "hidden", "id": None, "username": None, "title": "Hidden Name"}),
    ):
        event = MessageEvent(
            platform="telegram",
            chat_id=43,
            message_id=msg_id,
            text="hello",
            sender=Sender(id=8),
            metadata={"forwarded": True, "forward_from": raw},
        )
        await log_inbound(event, bot_name="mirza_bot")
        stored = await MessageLog.find_one(
            {"direction": "inbound", "message_id": str(msg_id)}
        )
        assert stored is not None
        assert stored.forward_from == {"kind": raw["kind"]}
