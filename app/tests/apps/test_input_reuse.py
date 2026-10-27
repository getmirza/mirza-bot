"""Identical inputs share processing, never account scope or delivery routing."""

import asyncio
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from apps.ai import input_reuse
from apps.bots.common import media_flow
from apps.bots.common.events import MessageEvent


async def test_concurrent_claims_have_one_owner_and_survive_new_reads():
    user = str(uuid4())
    claims = await asyncio.gather(*[
        input_reuse.claim(b"same audio", user, "workspace", "transcribe")
        for _ in range(20)
    ])
    assert sum(created for _, created in claims) == 1
    record_id = claims[0][0]
    assert {uid for uid, _ in claims} == {record_id}
    await input_reuse.bind(record_id, "source-task")
    assert await input_reuse.source_task(record_id, user, "workspace") == "source-task"
    assert await input_reuse.source_task(record_id, "other", "workspace") is None
    assert await input_reuse.source_task(record_id, user, "other") is None


async def test_content_scope_and_processing_options_change_identity():
    user = str(uuid4())
    base, _ = await input_reuse.claim(b"one", user, "workspace", "transcribe")
    for body, owner, workspace, kind in [
        (b"two", user, "workspace", "transcribe"),
        (b"one", "other", "workspace", "transcribe"),
        (b"one", user, "another", "transcribe"),
        (b"one", user, "workspace", "ocr"),
    ]:
        other, created = await input_reuse.claim(body, owner, workspace, kind)
        assert created and other != base


async def test_different_prompt_or_language_does_not_reuse_text_result():
    from apps.bots.common import actions

    user = str(uuid4())
    with (
        patch.object(actions.PrompticClient, "execute", AsyncMock(
            side_effect=[{"uid": "summary-" + user}, {"uid": "translation-" + user}]
        )) as execute,
        patch("apps.ai.pending_tasks.add", AsyncMock()),
        patch("apps.ai.task_poller._poll_task", AsyncMock()),
    ):
        common = {"content": "same text", "user_id": user, "target_language": "fa",
                  "meta_data": {"chat_id": 1, "message_id": 2}}
        first = await actions.run_promptic_action(prompt_name="summarize", **common)
        again = await actions.run_promptic_action(prompt_name="summarize", **common)
        other = await actions.run_promptic_action(prompt_name="translate", **common)
    assert execute.await_count == 2
    assert again["reused_input"] and first["uid"] != again["uid"]
    assert other["uid"] != first["uid"]


async def test_failed_processing_can_be_retried_without_retargeting_old_waiters():
    user = str(uuid4())
    old, _ = await input_reuse.claim(b"audio", user, "workspace", "transcribe")
    await input_reuse.bind(old, "failed-task")
    await input_reuse.observe("failed-task", "error")
    fresh, created = await input_reuse.claim(b"audio", user, "workspace", "transcribe")
    assert created and fresh != old
    assert await input_reuse.source_task(old, user, "workspace") == "failed-task"


async def test_renamed_file_is_submitted_once_and_gets_independent_delivery():
    user = str(uuid4())
    kwargs = dict(bot_name="bot", file_bytes=b"same recording", content_type="voice",
                  user_id=user, workspace_id="workspace")
    with (
        patch.object(media_flow, "upload_bytes", AsyncMock(return_value="https://media/file")) as upload,
        patch.object(media_flow, "submit_transcribe_url", AsyncMock(return_value="source-" + user)) as submit,
        patch("apps.ai.pending_tasks.add", AsyncMock()) as register,
        patch.object(media_flow, "_record_job_received", AsyncMock()),
        patch("apps.ai.task_poller._poll_task", AsyncMock()),
    ):
        first = await media_flow.submit_file_bytes(
            event=MessageEvent(chat_id=1, message_id=10), file_name="original.ogg",
            response_message_id=11, **kwargs,
        )
        second = await media_flow.submit_file_bytes(
            event=MessageEvent(chat_id=1, message_id=20), file_name="renamed.ogg",
            response_message_id=21, **kwargs,
        )
    upload.assert_awaited_once()
    submit.assert_awaited_once()
    assert first != second
    second_meta = register.await_args.kwargs["meta_data"]
    assert second_meta["reply_to_message_id"] == 20
    assert second_meta["message_id"] == 21
    assert second_meta["reused_input"] is True


async def test_failed_upload_releases_claim_but_uncertain_submission_does_not():
    user = str(uuid4())
    kwargs = dict(event=MessageEvent(chat_id=1, message_id=10), bot_name="bot",
                  file_bytes=b"audio", file_name="a.ogg", response_message_id=11,
                  content_type="voice", user_id=user, workspace_id="workspace")
    with patch.object(media_flow, "upload_bytes", AsyncMock(side_effect=TimeoutError)):
        with pytest.raises(TimeoutError):
            await media_flow.submit_file_bytes(**kwargs)
    options = {"locale": "fa", "user_prompt": "", "caption_metadata": "", "bot_name": "bot"}
    fresh, created = await input_reuse.claim(b"audio", user, "workspace", "transcribe", options)
    assert created
    await input_reuse.abandon_upload(fresh)
    with (
        patch.object(media_flow, "upload_bytes", AsyncMock(return_value="https://media/file")),
        patch.object(media_flow, "submit_transcribe_url", AsyncMock(side_effect=TimeoutError)),
    ):
        with pytest.raises(TimeoutError):
            await media_flow.submit_file_bytes(**kwargs)
    _, created = await input_reuse.claim(b"audio", user, "workspace", "transcribe", options)
    assert not created
