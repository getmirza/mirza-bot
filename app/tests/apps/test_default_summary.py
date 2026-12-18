"""A user whose default is «summarize» gets a summary first, in the input language (owner, 14 Dec 2026)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common.auto_structure import should_default_summarize
from apps.bots.common.delivery_types import DeliveryOutcome


@pytest.mark.parametrize(
    ("default_action", "content_type", "seconds", "prompt", "expected"),
    [
        ("summarize", "youtube", 0.0, "", True),
        ("summarize", "youtube", 5000.0, "", True),
        ("summarize", "voice", 600.0, "", True),
        ("summarize", "voice", 60.0, "", True),
        ("summarize", "voice", 40.0, "", False),  # a short voice stays text
        ("summarize", "voice", 0.0, "", False),  # unknown length: stays text
        ("summarize", "youtube", 100.0, "translate it", False),  # own prompt wins
        ("summarize", "document", 900.0, "", False),
        (None, "youtube", 900.0, "", False),  # everybody else: unchanged
        ("other", "youtube", 900.0, "", False),
    ],
)
def test_who_gets_the_default_summary(
    default_action: str | None, content_type: str, seconds: float, prompt: str, expected: bool
) -> None:
    assert (
        should_default_summarize(
            default_action=default_action,
            content_type=content_type,
            duration_seconds=seconds,
            user_prompt=prompt,
        )
        is expected
    )


def _meta(bot: str, **extra: object) -> dict:
    return {
        "chat_id": 1,
        "bot_name": bot,
        "message_id": 2,
        "user_id": "u1",
        "platform_user_id": "56762102",
        "locale": "fa",
        "file_name_hint": "video.mp4",
        "reply_to_message_id": 1,
        "workspace_id": "ws-1",
        **extra,
    }


async def _deliver(
    content_type: str,
    seconds: int,
    default_action: str | None,
    provider_extra: dict | None = None,
    result: str = "raw transcript text",
    **meta_extra: object,
):
    from apps.ai.routes import TaskWebhookPayload, _deliver_result_inner
    from apps.bots.common.renderer_registry import register_renderer

    register_renderer("bot-default-summary", AsyncMock())
    meta = _meta("bot-default-summary", **meta_extra)
    payload = TaskWebhookPayload(
        uid="t-1",
        task_status="completed",
        result=result,
        provider_meta={"usage": {"audio_duration_seconds": seconds}, **(provider_extra or {})},
        meta_data={},
    )
    user = type("U", (), {"default_action": default_action})()
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value={"meta_data": meta})),
        patch("apps.bots.common.onboarding.get_bot_user", AsyncMock(return_value=user)),
        patch(
            "apps.ai.routes.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=9)),
        ) as md_result,
        patch(
            "apps.bots.common.actions.run_promptic_action",
            AsyncMock(return_value={"uid": "pr-1"}),
        ) as promptic,
    ):
        await _deliver_result_inner(payload, content_type)
    return promptic, md_result


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["raw transcript text", "متن خام پیاده‌شده از ویدیو"])
async def test_a_youtube_result_for_this_user_chains_a_summary(text: str) -> None:
    promptic, md_result = await _deliver("youtube", 1800, "summarize", result=text)
    promptic.assert_awaited_once()
    md_result.assert_not_awaited()  # the raw transcript is not sent first
    kwargs = promptic.await_args.kwargs
    assert kwargs["prompt_name"] == "summarize"
    assert kwargs["target_language"] == "auto"  # follows the input language
    assert kwargs["content"] == text
    meta = kwargs["meta_data"]
    assert meta["action_name"] == "summarize"
    assert meta["raw_transcript_artifact_id"]  # the original stays one tap away
    assert meta["auto_structure_source_uid"] == "t-1"


@pytest.mark.asyncio
async def test_an_x_video_link_for_this_user_chains_a_summary() -> None:
    # An X video is a short clip with a known length, yet it is a link: it is
    # summarised like a YouTube link, whatever its length.
    promptic, md_result = await _deliver("voice", 20, "summarize", source_type="x_video")
    promptic.assert_awaited_once()
    md_result.assert_not_awaited()
    assert promptic.await_args.kwargs["prompt_name"] == "summarize"


@pytest.mark.asyncio
async def test_an_x_video_link_for_other_users_is_unchanged() -> None:
    promptic, _ = await _deliver("voice", 20, None, source_type="x_video")
    promptic.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"source": "x_post"}, {"has_video": False}])
async def test_an_x_post_without_video_is_not_summarised(extra: dict) -> None:
    promptic, _ = await _deliver("voice", 0, "summarize", extra, source_type="x_video")
    promptic.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_short_voice_for_this_user_is_not_summarised() -> None:
    promptic, _ = await _deliver("voice", 40, "summarize")
    promptic.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_users_are_not_changed() -> None:
    promptic, _ = await _deliver("youtube", 1800, None)
    promptic.assert_not_awaited()


def _payload() -> object:
    from apps.ai.routes import TaskWebhookPayload

    return TaskWebhookPayload(
        uid="sum-1", task_status="completed", result="the summary", meta_data={}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flag", "expected_content"),
    [("auto_summary", "the summary"), ("auto_structured", "the full transcript")],
)
async def test_a_summary_is_its_own_content_notes_keep_the_transcript(
    flag: str, expected_content: str
) -> None:
    """Translate/convert/listen act on the summary; notes (جزوه) hold the transcript."""
    from apps.ai import routes

    meta = {"auto_structure_source_uid": "t-1", "raw_transcript_artifact_id": "a1", flag: True}
    with patch.object(routes, "_original_transcript", AsyncMock(return_value="the full transcript")):
        shown, stored = await routes._transform_completed_result(
            payload=_payload(),
            content_type="promptic",
            meta=meta,
            result="the summary",
            user_prompt="",
            locale="fa",
            renderer=AsyncMock(),
            chat_id=1,
            user_id="u1",
        )
    assert shown == "the summary"
    assert stored == expected_content


@pytest.mark.asyncio
async def test_when_the_summary_fails_the_transcript_is_not_labelled_a_summary() -> None:
    from apps.ai import routes

    meta = {
        **_meta("b"),
        "auto_structure_source_uid": "t-1",
        "raw_transcript_artifact_id": "a1",
        "action_name": "summarize",
        "derived": True,
        "auto_summary": True,
        "transcript_file_name_hint": "video.mp4",
    }
    from unittest.mock import MagicMock

    collection = MagicMock()
    collection.update_one = AsyncMock()
    deliver = AsyncMock()
    renderer = AsyncMock()
    with (
        patch.object(routes, "_original_transcript", AsyncMock(return_value="full text")),
        patch.object(routes, "_deliver_completed_content", deliver),
        patch("apps.ai.delivery_ledger.collection", return_value=collection),
        patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=None)),
    ):
        await routes._deliver_original_after_notes_failure(
            _payload(), meta, renderer, raw_error="boom", insufficient=False
        )
    sent_meta = deliver.await_args.kwargs["meta"]
    assert "action_name" not in sent_meta and "derived" not in sent_meta
    assert sent_meta["auto_summary"] is False and sent_meta["auto_structured"] is False
    assert deliver.await_args.kwargs["result"] == "full text"
