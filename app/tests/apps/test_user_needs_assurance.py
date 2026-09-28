"""Tests for user-needs assurance classification."""

from apps.ai.user_needs_assurance import (
    is_content_request,
    is_failure_reply,
    is_satisfying_reply,
)


def test_content_request_detects_url_and_media() -> None:
    assert is_content_request(
        content="https://x.com/a/status/1", content_type="text"
    )
    assert is_content_request(content="", content_type="voice", file_name="a.ogg")
    assert not is_content_request(content="/start", content_type="text")
    assert not is_content_request(content="09121234567", content_type="text")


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
