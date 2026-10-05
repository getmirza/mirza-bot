"""Long pasted text should get summarize action buttons."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.handlers.messages import (
    _handle_chat_text,
    _is_long_paste_for_actions,
)


def test_long_paste_heuristic() -> None:
    assert _is_long_paste_for_actions("x" * 500)
    assert not _is_long_paste_for_actions("hello")
    thread = "\n".join([f"line {i} of a pasted thread body here" for i in range(6)])
    assert _is_long_paste_for_actions(thread)


@pytest.mark.asyncio
async def test_handle_chat_text_long_paste_uses_actions() -> None:
    event = SimpleNamespace(
        platform="telegram",
        chat_id=1,
        message_id=10,
        reply_to=None,
        sender=SimpleNamespace(id=1),
    )
    ctx = SimpleNamespace(
        bot_username="bot",
        renderer=MagicMock(
            send_text=AsyncMock(),
        ),
    )
    long_text = "توییت بلند " * 80
    delivery = DeliveryOutcome(message_id=99)

    with (
        patch(
            "apps.bots.common.handlers.messages.context.store_message",
            new=AsyncMock(),
        ),
        patch(
            "apps.bots.common.handlers.messages.context.chat_completion",
            new=AsyncMock(),
        ) as chat,
        patch(
            "apps.bots.common.handlers.messages.deliver_md_result",
            new=AsyncMock(return_value=delivery),
        ) as deliver,
        patch(
            "apps.bots.common.handlers.messages.context.store_artifact_message",
            new=AsyncMock(),
        ) as artifact,
        patch(
            "apps.bots.common.handlers.messages.strip_bot_mention",
            side_effect=lambda t, *_a, **_k: t,
        ),
        patch(
            "apps.bots.common.handlers.messages.text",
            return_value="hint",
        ),
    ):
        await _handle_chat_text(
            event,
            ctx,
            usso_uid="u1",
            locale="fa",
            text_value=long_text,
            workspace_id=None,
        )

    chat.assert_not_awaited()
    deliver.assert_awaited_once()
    assert deliver.await_args.kwargs["include_actions"] is True
    artifact.assert_awaited_once()
