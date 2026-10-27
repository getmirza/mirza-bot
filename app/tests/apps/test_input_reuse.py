"""Identical inputs share processing, never account scope or delivery routing."""

import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from apps.ai import input_reuse
from apps.bots.common import media_flow
from apps.bots.common.events import MessageEvent

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_subscriber_fetches_source_but_delivers_to_its_own_message():
    from apps.ai import delivery_ledger, pending_tasks, task_poller
    from apps.bots.common.models import Artifact

    user = str(uuid4())
    record_id, _ = await input_reuse.claim(b"audio", user, "workspace", "transcribe")
    source_uid = "source-" + user
    await input_reuse.bind(record_id, source_uid)
    meta = {
        "chat_id": 1,
        "message_id": 11,
        "reply_to_message_id": 10,
        "workspace_id": "workspace",
        "bot_name": "bot",
        "user_id": user,
    }
    await pending_tasks.add(source_uid, "transcribe", user, meta)
    artifact = Artifact(
        user_id=user, workspace_id="workspace", content="prepared result"
    )
    await artifact.insert()
    await delivery_ledger.collection().update_one(
        {"task_uid": source_uid}, {"$set": {"prepared_artifact_id": str(artifact.id)}}
    )
    alias = "subscriber-" + user
    meta = {
        **meta,
        "message_id": 21,
        "reply_to_message_id": 20,
        "reused_input": True,
        "input_reuse_id": record_id,
    }
    await pending_tasks.add(alias, "transcribe", user, meta)
    client = SimpleNamespace(
        get=AsyncMock(
            return_value=MagicMock(
                json=lambda: {"task_status": "completed", "result": "raw result"}
            )
        ),
        post=AsyncMock(),
    )

    @asynccontextmanager
    async def http_client():
        yield client

    with (
        patch("utils.clients.toolkit.toolkit_client", http_client),
        patch("apps.ai.routes._deliver_result", AsyncMock()) as deliver,
    ):
        await task_poller._poll_task(await pending_tasks.get(alias), time.time())
    client.get.assert_awaited_once_with(f"/transcribes/{source_uid}")
    client.post.assert_not_awaited()
    payload = deliver.await_args.args[0]
    assert payload.uid == alias
    assert payload.meta_data["reply_to_message_id"] == 20
    durable = await delivery_ledger.get(alias)
    assert durable["prepared_artifact_id"] == str(artifact.id)
    from apps.ai.routes import _prepare_completed_result_for_delivery

    with patch("apps.ai.routes._transform_completed_result", AsyncMock()) as transform:
        prepared = await _prepare_completed_result_for_delivery(
            payload=payload,
            content_type="voice",
            meta=meta,
            result="raw result",
            user_prompt="summarize",
            locale="fa",
            renderer=AsyncMock(),
            chat_id=1,
            user_id=user,
        )
    transform.assert_not_awaited()
    assert prepared == ("prepared result", "raw result")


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
        patch.object(
            actions.PrompticClient,
            "execute",
            AsyncMock(
                side_effect=[
                    {"uid": "summary-" + user},
                    {"uid": "translation-" + user},
                    {"uid": "english-" + user},
                ]
            ),
        ) as execute,
        patch("apps.ai.pending_tasks.add", AsyncMock()),
        patch("apps.ai.task_poller._poll_task", AsyncMock()),
    ):
        common = {
            "content": "same text",
            "user_id": user,
            "target_language": "fa",
            "meta_data": {"chat_id": 1, "message_id": 2},
        }
        first = await actions.run_promptic_action(prompt_name="summarize", **common)
        again = await actions.run_promptic_action(prompt_name="summarize", **common)
        other = await actions.run_promptic_action(prompt_name="translate", **common)
        english = await actions.run_promptic_action(
            prompt_name="translate", **{**common, "target_language": "en"}
        )
    assert execute.await_count == 3
    assert again["reused_input"] and first["uid"] != again["uid"]
    assert other["uid"] != first["uid"]
    assert english["uid"] != other["uid"]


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
    kwargs = {
        "bot_name": "bot",
        "file_bytes": b"same recording",
        "content_type": "voice",
        "user_id": user,
        "workspace_id": "workspace",
    }
    with (
        patch.object(
            media_flow, "upload_bytes", AsyncMock(return_value="https://media/file")
        ) as upload,
        patch.object(
            media_flow,
            "submit_transcribe_url",
            AsyncMock(return_value="source-" + user),
        ) as submit,
        patch("apps.ai.pending_tasks.add", AsyncMock()) as register,
        patch.object(media_flow, "_record_job_received", AsyncMock()),
        patch("apps.ai.task_poller._poll_task", AsyncMock()),
    ):
        first = await media_flow.submit_file_bytes(
            event=MessageEvent(chat_id=1, message_id=10),
            file_name="original.ogg",
            response_message_id=11,
            **kwargs,
        )
        second = await media_flow.submit_file_bytes(
            event=MessageEvent(chat_id=1, message_id=20),
            file_name="renamed.ogg",
            response_message_id=21,
            **kwargs,
        )
    upload.assert_awaited_once()
    submit.assert_awaited_once()
    assert first != second
    second_meta = register.await_args.kwargs["meta_data"]
    assert second_meta["reply_to_message_id"] == 20
    assert second_meta["message_id"] == 21
    assert second_meta["reused_input"] is True


async def test_concurrent_file_submissions_call_provider_once():
    user = str(uuid4())
    with (
        patch.object(
            media_flow, "upload_bytes", AsyncMock(return_value="https://media/file")
        ) as upload,
        patch.object(
            media_flow,
            "submit_transcribe_url",
            AsyncMock(return_value="source-" + user),
        ) as submit,
        patch("apps.ai.pending_tasks.add", AsyncMock()),
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value=None)),
        patch.object(media_flow, "_record_job_received", AsyncMock()),
    ):
        ids = await asyncio.gather(*[
            media_flow.submit_file_bytes(
                event=MessageEvent(chat_id=1, message_id=n),
                bot_name="bot",
                file_bytes=b"recording",
                file_name=f"file-{n}.ogg",
                response_message_id=n + 100,
                content_type="voice",
                user_id=user,
            )
            for n in range(1, 21)
        ])
    upload.assert_awaited_once()
    submit.assert_awaited_once()
    assert len(set(ids)) == 20


async def test_same_subscriber_update_keeps_one_delivery_identity():
    meta = {
        "chat_id": 1,
        "message_id": 11,
        "reply_to_message_id": 10,
        "bot_name": "bot",
    }
    with (
        patch("apps.ai.pending_tasks.add", AsyncMock()),
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value=None)),
    ):
        first = await input_reuse.subscribe("record", "transcribe", "user", meta)
        second = await input_reuse.subscribe(
            "record", "transcribe", "user", {**meta, "message_id": 99}
        )
    assert first == second


async def test_delivery_recovery_uses_shared_source_not_synthetic_provider_id():
    from apps.ai.task_poller import _handle_completed_task

    task = {
        "task_uid": "reuse-test",
        "task_type": "transcribe",
        "meta_data": {"reused_input": True},
    }
    with patch.object(input_reuse, "poll_subscriber", AsyncMock()) as poll:
        await _handle_completed_task(task)
    assert poll.await_args.args[0] == task


async def test_duplicate_of_original_message_adopts_confirmed_receipt():
    from apps.ai import delivery_ledger, pending_tasks

    user = str(uuid4())
    record_id, _ = await input_reuse.claim(b"audio", user, "workspace", "transcribe")
    source = "source-" + user
    alias = "reuse-" + user
    meta = {
        "chat_id": 1,
        "message_id": 11,
        "reply_to_message_id": 10,
        "workspace_id": "workspace",
        "bot_name": "bot",
    }
    await input_reuse.bind(record_id, source)
    await pending_tasks.add(source, "transcribe", user, meta)
    await delivery_ledger.collection().update_one(
        {"task_uid": source},
        {"$set": {"delivery_state": "delivered", "message_ids": ["99"]}},
    )
    await pending_tasks.add(
        alias,
        "transcribe",
        user,
        {
            **meta,
            "reused_input": True,
            "input_reuse_id": record_id,
        },
    )
    with patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove:
        await input_reuse.poll_subscriber(await delivery_ledger.get(alias), time.time())
    remove.assert_awaited_once_with(alias)
    row = await delivery_ledger.get(alias)
    assert row["delivery_state"] == "delivered" and row["message_ids"] == ["99"]


async def test_failed_upload_releases_claim_but_uncertain_submission_does_not():
    user = str(uuid4())
    kwargs = {
        "event": MessageEvent(chat_id=1, message_id=10),
        "bot_name": "bot",
        "file_bytes": b"audio",
        "file_name": "a.ogg",
        "response_message_id": 11,
        "content_type": "voice",
        "user_id": user,
        "workspace_id": "workspace",
    }
    with (
        patch.object(media_flow, "upload_bytes", AsyncMock(side_effect=TimeoutError)),
        pytest.raises(TimeoutError),
    ):
        await media_flow.submit_file_bytes(**kwargs)
    options = {
        "locale": "fa",
        "user_prompt": "",
        "caption_metadata": "",
        "bot_name": "bot",
    }
    fresh, created = await input_reuse.claim(
        b"audio", user, "workspace", "transcribe", options
    )
    assert created
    await input_reuse.abandon_upload(fresh)
    with (
        patch.object(
            media_flow, "upload_bytes", AsyncMock(return_value="https://media/file")
        ),
        patch.object(
            media_flow, "submit_transcribe_url", AsyncMock(side_effect=TimeoutError)
        ),
        pytest.raises(TimeoutError),
    ):
        await media_flow.submit_file_bytes(**kwargs)
    _, created = await input_reuse.claim(
        b"audio", user, "workspace", "transcribe", options
    )
    assert not created
