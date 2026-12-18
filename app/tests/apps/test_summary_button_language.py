"""
The «خلاصه‌کردن» button sends ``auto`` so the summary follows the input
language (Persian text -> Persian, English text -> English). It must not
use the UI locale.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common.callbacks.chat import handle_action_callback

EN = "The council voted to raise the bus fare."
FA = "شورای شهر درباره افزایش قیمت بلیت اتوبوس رأی داد."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "preferred", "expected", "content"),
    [
        ("summarize", "fa", "auto", EN),
        ("summarize", "en", "auto", EN),
        ("summarize", "en", "auto", FA),
        ("outline", "fa", "auto", EN),
        ("highlights", "fa", "auto", EN),
        ("minutes", "fa", "auto", EN),
        ("format_notes", "fa", "auto", EN),
    ],
)
async def test_action_button_target_language(
    action: str, preferred: str, expected: str, content: str
) -> None:
    renderer = AsyncMock()
    renderer.send_text = AsyncMock(return_value=MagicMock(id=55))
    event = MagicMock(platform="telegram", chat_id=1, message_id=2, metadata={})
    bot_user = MagicMock(preferred_language=preferred, telegram_workspace_id=None)
    chat = "apps.bots.common.callbacks.chat"
    with (
        patch(
            f"{chat}.require_verified_callback",
            AsyncMock(return_value=("u1", bot_user)),
        ),
        patch(
            f"{chat}.get_content",
            AsyncMock(return_value=content),
        ),
        patch(
            "apps.bots.common.context.get_artifact_by_platform_message",
            AsyncMock(return_value=None),
        ),
        patch("apps.bots.common.action_requests.claim", AsyncMock(return_value=True)),
        patch("apps.bots.common.action_requests.submitted", AsyncMock()),
        patch(
            "apps.bots.common.actions.run_promptic_action",
            AsyncMock(return_value={"uid": "task1"}),
        ) as run,
    ):
        assert await handle_action_callback(
            f"action:{action}", event, MagicMock(renderer=renderer), "fa", "u1"
        )
    assert run.await_args.kwargs["target_language"] == expected
    assert run.await_args.kwargs["meta_data"]["target_language"] == expected
