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
from apps.bots.common.models import BotUser, MessageLog


async def _onboarded_user(chat_id: str, *, since: datetime | None = None) -> BotUser:
    """A verified account whose onboarding finished at ``since`` (default: long ago)."""
    user = BotUser(
        user_id=f"usso-{chat_id}",
        usso_user_id=f"usso-{chat_id}",
        platform_user_id=chat_id,
        telegram_user_id=chat_id,
        phone_verified=True,
        created_at=since or datetime(2020, 1, 1, tzinfo=UTC),
    )
    await user.save()
    return user


async def _link_request(chat_id: str, message_id: str, at: datetime) -> None:
    await MessageLog(
        direction="inbound",
        platform="telegram",
        chat_id=chat_id,
        message_id=message_id,
        created_at=at,
        sender_is_bot=False,
        content="https://www.instagram.com/reel/abc/",
        content_type="text",
    ).save()


@pytest.mark.asyncio
async def test_request_from_a_user_who_never_onboarded_is_not_a_failure(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    when = datetime.now(UTC) + timedelta(days=3)
    await _link_request("never-onboarded-chat", "p1", when)

    buckets = await _classify_window(when - timedelta(hours=1))

    assert [i["message_id"] for i in buckets["pre_onboarding"]] == ["p1"]
    assert buckets["unmet_silence"] == []
    assert buckets["unmet_stuck"] == []


@pytest.mark.asyncio
async def test_request_sent_before_the_account_existed_is_not_a_failure(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    base = datetime.now(UTC) + timedelta(days=4)
    await _onboarded_user("onboarded-midway-chat", since=base)
    await _link_request("onboarded-midway-chat", "before", base - timedelta(minutes=5))
    await _link_request("onboarded-midway-chat", "after", base + timedelta(minutes=5))

    buckets = await _classify_window(base - timedelta(hours=1))

    assert [i["message_id"] for i in buckets["pre_onboarding"]] == ["before"]
    assert [i["message_id"] for i in buckets["unmet_silence"]] == ["after"]


@pytest.mark.asyncio
async def test_unverified_account_counts_as_not_onboarded(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    when = datetime.now(UTC) + timedelta(days=5)
    user = await _onboarded_user("unverified-chat")
    user.phone_verified = False
    await user.save()
    await _link_request("unverified-chat", "u1", when)

    buckets = await _classify_window(when - timedelta(hours=1))

    assert [i["message_id"] for i in buckets["pre_onboarding"]] == ["u1"]
    assert buckets["unmet_silence"] == []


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

    await _onboarded_user("human-chat")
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

    await _onboarded_user("real-chat")
    buckets = await _classify_window(when - timedelta(hours=1))

    assert [i["message_id"] for i in buckets["spam"]] == ["s1"]
    assert len(buckets["inbound_chats"]) == 3
    assert set(buckets["inbound_chats"]) == {"spam-chat", "real-chat"}
    assert [i["message_id"] for i in buckets["unmet_silence"]] == ["r2"]
