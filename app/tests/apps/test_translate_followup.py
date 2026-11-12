"""
Text in one message, «ترجمه …» in the next (Trello card 54).

Observed in the bot's Message store (19 cases, 5 chats, Oct-Nov 2026): the
user sends a short text, the bot answers it as chat within 2-5 s, and 5-16 s
later the user sends «ترجمه انگلیسی» (usually as a reply to their own text,
sometimes as a plain next message). The user must end up with the translation
only, not the off-topic chat answer as well.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common import translate_followup
from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.handlers.messages import _handle_chat_text

NOW = datetime(2026, 11, 12, 6, 0, tzinfo=UTC)


def _msg(mid: str, role: str, content: str, *, at: datetime, reply_to=None):
    return SimpleNamespace(
        platform_message_id=mid,
        role=role,
        content=content,
        content_type="text",
        created_at=at,
        reply_to_platform_message_id=reply_to,
    )


SOURCE = _msg("100", "user", "خسته نباشی عزیزم", at=NOW - timedelta(seconds=9))
OFF_TOPIC = _msg(
    "101", "assistant", "مرسی، لطف داری", at=NOW - timedelta(seconds=6), reply_to="100"
)


def _event(*, reply_to_id: str | None):
    return SimpleNamespace(
        platform="telegram",
        chat_id=7,
        chat_type="private",
        message_id=102,
        reply_to=SimpleNamespace(message_id=reply_to_id) if reply_to_id else None,
        sender=SimpleNamespace(id=1),
    )


async def _run(event, instruction: str):
    renderer = MagicMock(send_text=AsyncMock(), delete_message=AsyncMock())
    ctx = SimpleNamespace(bot_username="bot", renderer=renderer)
    with (
        patch(
            "apps.bots.common.handlers.messages.context.store_message",
            new=AsyncMock(),
        ),
        patch(
            "apps.bots.common.handlers.messages.context.chat_completion",
            new=AsyncMock(return_value="Well done, dear"),
        ) as chat,
        patch(
            "apps.bots.common.handlers.messages.deliver_md_result",
            new=AsyncMock(return_value=DeliveryOutcome(message_id=103)),
        ),
        patch(
            "apps.bots.common.handlers.messages.strip_bot_mention",
            side_effect=lambda t, *_a, **_k: t,
        ),
        patch.object(
            translate_followup,
            "_get_message",
            new=AsyncMock(return_value=SOURCE),
        ),
        patch.object(
            translate_followup,
            "_latest_user_message",
            new=AsyncMock(return_value=SOURCE),
        ),
        patch.object(
            translate_followup,
            "_answer_to",
            new=AsyncMock(return_value=OFF_TOPIC),
        ),
        patch.object(translate_followup, "_now", return_value=NOW),
    ):
        await _handle_chat_text(
            event,
            ctx,
            usso_uid="u1",
            locale="fa",
            text_value=instruction,
            workspace_id=None,
        )
    return chat, renderer


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_to_id", ["100", None])
async def test_translate_followup_removes_off_topic_answer(reply_to_id) -> None:
    chat, renderer = await _run(_event(reply_to_id=reply_to_id), "ترجمه انگلیسی")

    # The off-topic chat answer to the source text is removed ...
    renderer.delete_message.assert_awaited_once_with(7, "101")
    # ... and the model translates the earlier text, not the bare instruction.
    messages = chat.await_args.kwargs["messages"]
    assert [m["content"] for m in messages] == ["خسته نباشی عزیزم", "ترجمه انگلیسی"]


@pytest.mark.asyncio
async def test_plain_chat_text_keeps_previous_answers() -> None:
    chat, renderer = await _run(_event(reply_to_id=None), "حالت چطوره؟")

    renderer.delete_message.assert_not_awaited()
    assert "messages" not in chat.await_args.kwargs


@pytest.mark.asyncio
async def test_old_answer_is_not_deleted() -> None:
    """Only an answer sent moments before the instruction counts as premature."""
    with (
        patch.object(translate_followup, "_now", return_value=NOW + timedelta(hours=1)),
        patch.object(
            translate_followup, "_answer_to", new=AsyncMock(return_value=OFF_TOPIC)
        ),
    ):
        old = await translate_followup._premature_answer(
            SimpleNamespace(platform="telegram", chat_id=7), SOURCE
        )
    assert old is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("ترجمه", True),
        ("ترجمه کن", True),
        ("ترجمه انگلیسی", True),
        ("ترجمه به فارسی", True),
        ("ترجمه اش کن به انگلیسی", True),
        ("translate", True),
        ("ترجمه انگلیسی: خسته ای؟", False),
        ("ترجمه این کلمه چی میشه baby", False),
        ("حالت چطوره؟", False),
    ],
)
def test_is_translate_instruction(value: str, expected: bool) -> None:
    assert translate_followup.is_translate_instruction(value) is expected
