"""Tests for user-needs assurance classification."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from apps.ai.user_needs_assurance import (
    _classify_window,
    is_content_request,
    is_failure_reply,
    is_satisfying_reply,
)
from apps.bots.common.models import MessageLog


def test_content_request_detects_url_and_media() -> None:
    assert is_content_request(
        content="https://x.com/a/status/1", content_type="text", sender_is_bot=False
    )
    assert is_content_request(
        content="", content_type="voice", file_name="a.ogg", sender_is_bot=False
    )
    assert not is_content_request(
        content="/start", content_type="text", sender_is_bot=False
    )
    assert not is_content_request(
        content="⚙️ تنظیمات", content_type="text", sender_is_bot=False
    )
    assert not is_content_request(
        content="advertising bot message", content_type="text", sender_is_bot=True
    )
    assert not is_content_request(
        content="09121234567", content_type="text", sender_is_bot=False
    )


def test_satisfying_reply_rejects_processing_and_errors() -> None:
    assert not is_satisfying_reply(content="در حال پردازش...", content_type="text")
    assert not is_satisfying_reply(
        content="خطایی رخ داد. لطفاً با ادمین تماس بگیرید.", content_type="text"
    )
    assert is_satisfying_reply(
        content="", content_type="document", file_name="out.md"
    )
    assert is_satisfying_reply(
        content="<b>چکیده:</b> متن خلاصه بلند برای کاربر اینجا می‌آید.",
        content_type="text",
    )
    assert is_failure_reply(content="خطایی رخ داد. لطفاً با ادمین تماس بگیرید.")
    assert is_failure_reply(
        content="نتونستم این درخواست رو کامل کنم. کمی بعد دوباره تلاش کن."
    )


def test_satisfying_reply_accepts_concise_answers() -> None:
    assert is_satisfying_reply(content="“Are you asleep?”", content_type="text")
    assert is_satisfying_reply(content="I’m feeling better.", content_type="text")
    assert not is_satisfying_reply(content="باشه عزیزم 😊", content_type="text")


@pytest.mark.asyncio
async def test_classification_skips_bots_and_menu_but_accepts_short_reply(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    test_window = datetime.now(UTC) + timedelta(days=1)
    await MessageLog(
        direction="inbound",
        platform="telegram",
        chat_id="bot-chat",
        message_id="bot-1",
        created_at=test_window,
        sender_is_bot=True,
        content="advertising bot message",
        content_type="text",
    ).save()
    await MessageLog(
        direction="inbound",
        platform="telegram",
        chat_id="legacy-chat",
        message_id="legacy-1",
        created_at=test_window,
        sender_is_bot=None,
        content="legacy bot promo without sender metadata",
        content_type="text",
    ).save()
    await MessageLog(
        direction="inbound",
        platform="telegram",
        chat_id="menu-chat",
        message_id="menu-1",
        created_at=test_window,
        sender_is_bot=False,
        content="⚙️ تنظیمات",
        content_type="text",
    ).save()
    await MessageLog(
        direction="inbound",
        platform="telegram",
        chat_id="human-chat",
        message_id="human-1",
        created_at=test_window,
        sender_is_bot=False,
        content="ترجمه انگلیسی( خوابیدی؟)",
        content_type="text",
    ).save()
    await MessageLog(
        direction="outbound",
        platform="telegram",
        chat_id="human-chat",
        message_id="reply-1",
        created_at=test_window,
        reply_to_message_id="human-1",
        content="“Are you asleep?”",
        content_type="text",
    ).save()

    buckets = await _classify_window(test_window - timedelta(hours=1))

    assert [item["message_id"] for item in buckets["met"]] == ["human-1"]
    assert buckets["unmet_stuck"] == []
    assert buckets["unmet_silence"] == []


@pytest.mark.asyncio
async def test_classification_counts_spam_and_active_users(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    when = datetime.now(UTC) + timedelta(days=2)
    for cid, mid, text in (
        ("spam-chat", "s1", "免费看片 http://x.cn"),
        ("real-chat", "r1", "⚙️ تنظیمات"),
        ("real-chat", "r2", "https://x.com/a/status/1"),
    ):
        await MessageLog(
            direction="inbound",
            platform="telegram",
            chat_id=cid,
            message_id=mid,
            created_at=when,
            sender_is_bot=False,
            content=text,
            content_type="text",
        ).save()

    buckets = await _classify_window(when - timedelta(hours=1))

    assert [i["message_id"] for i in buckets["spam"]] == ["s1"]
    assert len(buckets["inbound_chats"]) == 3
    assert set(buckets["inbound_chats"]) == {"spam-chat", "real-chat"}
    assert [i["message_id"] for i in buckets["unmet_silence"]] == ["r2"]
