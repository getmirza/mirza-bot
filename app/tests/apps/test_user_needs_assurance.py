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


def _msgs(bucket: list[dict], chat_id: str) -> list[str]:
    """Message ids in a bucket for one chat (the test database is shared)."""
    return [i["message_id"] for i in bucket if i["chat_id"] == chat_id]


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
async def test_platform_failure_apology_is_failed_not_stuck(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    chat = "failure-apology-chat"
    when = datetime.now(UTC) - timedelta(minutes=15)
    await _onboarded_user(chat)
    await _link_request(chat, "video-request", when)
    await MessageLog(
        direction="outbound",
        platform="telegram",
        chat_id=chat,
        message_id="error-reply",
        reply_to_message_id="video-request",
        created_at=when + timedelta(seconds=2),
        content="پوزش می‌خواهیم؛ در پردازش این درخواست مشکلی پیش آمد. موضوع به تیم فنی گزارش شد.",
        content_type="text",
    ).save()

    buckets = await _classify_window(when - timedelta(minutes=1))
    assert _msgs(buckets["unmet_failed"], chat) == ["video-request"]
    assert _msgs(buckets["unmet_stuck"], chat) == []


@pytest.mark.asyncio
async def test_request_from_a_user_who_never_onboarded_is_not_a_failure(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    # Past dates keep these rows inside TTL and isolated from other test windows.
    when = datetime.now(UTC) - timedelta(days=5)
    chat = "never-onboarded-chat"
    await _link_request(chat, "p1", when)
    buckets = await _classify_window(when - timedelta(hours=1))

    assert _msgs(buckets["pre_onboarding"], chat) == ["p1"]
    assert _msgs(buckets["unmet_silence"], chat) == []
    assert _msgs(buckets["unmet_stuck"], chat) == []


@pytest.mark.asyncio
async def test_request_sent_before_the_account_existed_is_not_a_failure(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    base = datetime.now(UTC) - timedelta(days=6)
    chat = "onboarded-midway-chat"
    await _onboarded_user(chat, since=base)
    await _link_request(chat, "before", base - timedelta(minutes=5))
    await _link_request(chat, "after", base + timedelta(minutes=5))

    buckets = await _classify_window(base - timedelta(hours=1))

    assert _msgs(buckets["pre_onboarding"], chat) == ["before"]
    assert _msgs(buckets["unmet_silence"], chat) == ["after"]


@pytest.mark.asyncio
async def test_unverified_account_counts_as_not_onboarded(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    when = datetime.now(UTC) - timedelta(days=7)
    chat = "unverified-chat"
    user = await _onboarded_user(chat)
    user.phone_verified = False
    user.usso_user_id = ""  # No account yet: the bot does not serve it.
    await user.save()
    await _link_request(chat, "u1", when)

    buckets = await _classify_window(when - timedelta(hours=1))

    assert _msgs(buckets["pre_onboarding"], chat) == ["u1"]
    assert _msgs(buckets["unmet_silence"], chat) == []


@pytest.mark.asyncio
async def test_telegram_account_without_a_phone_is_watched(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Telegram signs up without a phone; the bot serves it, so we watch it."""
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    when = datetime.now(UTC) - timedelta(days=8)
    chat = "contactless-telegram-chat"
    user = await _onboarded_user(chat)
    user.phone_verified = False
    await user.save()
    await _link_request(chat, "t1", when)

    buckets = await _classify_window(when - timedelta(hours=1))

    assert _msgs(buckets["pre_onboarding"], chat) == []
    assert _msgs(buckets["unmet_silence"], chat) == ["t1"]


@pytest.mark.asyncio
async def test_bale_account_linked_by_code_is_watched(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A one-time code stands in for the phone (account_link.py)."""
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    when = datetime.now(UTC) - timedelta(days=10)
    chat = "linked-by-code-bale-chat"
    user = await _onboarded_user(chat)
    user.phone_verified = False
    user.platform = "bale"
    user.linked_by_code = True
    await user.save()
    await _link_request(chat, "b1", when)

    buckets = await _classify_window(when - timedelta(hours=1))

    assert _msgs(buckets["pre_onboarding"], chat) == []
    assert _msgs(buckets["unmet_silence"], chat) == ["b1"]


@pytest.mark.asyncio
async def test_telegram_account_not_linked_to_usso_is_not_onboarded(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    when = datetime.now(UTC) - timedelta(days=9)
    chat = "unlinked-telegram-chat"
    user = await _onboarded_user(chat)
    user.phone_verified = False
    user.usso_user_id = ""
    await user.save()
    await _link_request(chat, "n1", when)

    buckets = await _classify_window(when - timedelta(hours=1))

    assert _msgs(buckets["pre_onboarding"], chat) == ["n1"]
    assert _msgs(buckets["unmet_silence"], chat) == []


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
    assert not is_content_request(
        content="——————————-", content_type="text", sender_is_bot=False
    )


def test_satisfying_reply_rejects_processing_and_errors() -> None:
    assert not is_satisfying_reply(content="در حال پردازش...", content_type="text")
    assert not is_satisfying_reply(
        content="خطایی رخ داد. لطفاً با ادمین تماس بگیرید.", content_type="text"
    )
    assert is_satisfying_reply(content="", content_type="document", file_name="out.md")
    assert is_satisfying_reply(
        content="<b>چکیده:</b> متن خلاصه بلند برای کاربر اینجا می‌آید.",
        content_type="text",
    )
    assert is_failure_reply(content="خطایی رخ داد. لطفاً با ادمین تماس بگیرید.")
    assert is_failure_reply(
        content="نتونستم این درخواست رو کامل کنم. کمی بعد دوباره تلاش کن."
    )
    apology = (
        "پوزش می‌خواهیم؛ در پردازش این درخواست مشکلی پیش آمد. موضوع به تیم فنی گزارش شد."
    )
    assert not is_satisfying_reply(content=apology, content_type="text")
    assert is_failure_reply(content=apology)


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


async def _file_message(
    chat: str,
    mid: str,
    at: datetime,
    *,
    inbound: bool,
    reply_to: str | None = None,
    content: str = "",
    content_type: str = "document",
    file_name: str | None = None,
) -> None:
    await MessageLog(
        direction="inbound" if inbound else "outbound",
        platform="telegram",
        chat_id=chat,
        message_id=mid,
        reply_to_message_id=reply_to,
        created_at=at,
        sender_is_bot=False if inbound else None,
        content=content,
        content_type=content_type,
        file_name=file_name,
    ).save()


@pytest.mark.asyncio
async def test_failed_file_sent_again_and_answered_is_met(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The user sent the same PDF again after a failure and got the result.

    The first send must not keep the admin alerted for 24 hours
    (2026-10-31: «The Shepherd Wizard» PDF, answered on the second send).
    """
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    chat = "resent-file-chat"
    name = "[025] The Shepherd Wizard.pdf"
    when = datetime.now(UTC) + timedelta(days=3)
    await _onboarded_user(chat)
    await _file_message(chat, "first", when, inbound=True, file_name=name)
    await _file_message(
        chat,
        "apology",
        when + timedelta(minutes=7),
        inbound=False,
        reply_to="first",
        content_type="text",
        content="هنوز نتونستم این درخواستت رو کامل کنم؛ مشکل از سمت ما بود، نه تو.",
    )
    await _file_message(
        chat, "second", when + timedelta(minutes=8), inbound=True, file_name=name
    )
    await _file_message(
        chat,
        "result",
        when + timedelta(minutes=90),
        inbound=False,
        reply_to="second",
        file_name="result.docx",
    )

    buckets = await _classify_window(when - timedelta(hours=1))

    assert sorted(_msgs(buckets["met"], chat)) == ["first", "second"]
    for name_ in ("unmet_stuck", "unmet_failed", "unmet_silence"):
        assert _msgs(buckets[name_], chat) == []


@pytest.mark.asyncio
async def test_different_file_answered_later_keeps_the_first_unmet(
    db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apps.ai import pending_tasks

    monkeypatch.setattr(pending_tasks, "all_pending", AsyncMock(return_value=[]))
    chat = "other-file-chat"
    when = datetime.now(UTC) + timedelta(days=4)
    await _onboarded_user(chat)
    await _file_message(chat, "a", when, inbound=True, file_name="a.pdf")
    await _file_message(
        chat, "b", when + timedelta(minutes=5), inbound=True, file_name="b.pdf"
    )
    await _file_message(
        chat,
        "b-result",
        when + timedelta(minutes=9),
        inbound=False,
        reply_to="b",
        file_name="b.docx",
    )

    buckets = await _classify_window(when - timedelta(hours=1))

    assert _msgs(buckets["met"], chat) == ["b"]
    assert _msgs(buckets["unmet_silence"], chat) == ["a"]
