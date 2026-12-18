from datetime import UTC, datetime, timedelta

import pytest

from apps.bots.common import context, models
from apps.bots.common.events import MessageEvent, MessageRef


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "other_user",
        "workspace",
        "old",
        "group",
        "reply",
        "different_bot",
        "normal",
        "newer",
    ],
)
async def test_followup_only_uses_the_recent_private_summary(case):
    event = MessageEvent(
        chat_id=case,
        message_id="5",
        chat_type="group" if case == "group" else "private",
    )
    if case == "reply":
        event.reply_to = MessageRef("1")
    msg, _ = await context.store_artifact_message(
        platform="telegram",
        platform_chat_id=case,
        platform_message_id="3",
        reply_to_platform_message_id=None,
        user_id="u",
        workspace_id="w",
        source_type="promptic",
        artifact_content="summary body",
        meta_data={"action_name": "summarize", "bot_name": "bot"},
    )
    if case == "old":
        await models.Message.get_pymongo_collection().update_one(
            {"_id": msg.id},
            {"$set": {"created_at": datetime.now(UTC) - timedelta(hours=1)}},
        )
    if case == "newer":
        await context.store_message(
            platform="telegram",
            platform_chat_id=case,
            platform_message_id="4",
            user_id="u",
            workspace_id="w",
            role="assistant",
            content="later",
        )
    answer = await context.recent_summary(
        event,
        "سلام" if case == "normal" else "پیام کلی‌اش چه بود؟",
        "other" if case == "different_bot" else "bot",
        "x" if case == "other_user" else "u",
        "y" if case == "workspace" else "w",
    )
    assert answer == ("summary body" if case == "ok" else None)
