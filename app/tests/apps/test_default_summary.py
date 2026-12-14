"""A user whose default is «summarize» gets a Persian summary first (owner, 14 Dec 2026)."""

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


async def _deliver(content_type: str, seconds: int, default_action: str | None):
    from apps.ai.routes import TaskWebhookPayload, _deliver_result_inner
    from apps.bots.common.renderer_registry import register_renderer

    register_renderer("bot-default-summary", AsyncMock())
    meta = _meta("bot-default-summary")
    payload = TaskWebhookPayload(
        uid="t-1",
        task_status="completed",
        result="raw transcript text",
        provider_meta={"usage": {"audio_duration_seconds": seconds}},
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
        patch("apps.ai.routes.deliver_text_result", AsyncMock(return_value=DeliveryOutcome(message_id=9)), create=True),
    ):
        await _deliver_result_inner(payload, content_type)
    return promptic, md_result


@pytest.mark.asyncio
async def test_a_youtube_result_for_this_user_chains_a_persian_summary() -> None:
    promptic, _ = await _deliver("youtube", 1800, "summarize")
    promptic.assert_awaited_once()
    kwargs = promptic.await_args.kwargs
    assert kwargs["prompt_name"] == "summarize"
    assert kwargs["target_language"] == "fa"
    assert kwargs["content"] == "raw transcript text"
    meta = kwargs["meta_data"]
    assert meta["action_name"] == "summarize"
    assert meta["raw_transcript_artifact_id"]  # the original stays one tap away
    assert meta["auto_structure_source_uid"] == "t-1"


@pytest.mark.asyncio
async def test_a_short_voice_for_this_user_is_not_summarised() -> None:
    promptic, _ = await _deliver("voice", 40, "summarize")
    promptic.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_users_are_not_changed() -> None:
    promptic, _ = await _deliver("youtube", 1800, None)
    promptic.assert_not_awaited()
