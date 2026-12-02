"""Extended coverage tests for redesigned bot modules."""


from __future__ import annotations

import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.ai.clients import CompletionClient, WebpageClient, YoutubeClient
from apps.bots.common import context, media_flow, onboarding
from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.events import (
    CallbackEvent,
    FileRef,
    MessageEvent,
    MessageRef,
    PlatformCapabilities,
    Sender,
)
from apps.bots.common.handler import (
    BotRuntimeContext,
    handle_contact_event,
    handle_message_event,
)
from apps.bots.common.models import Artifact, BotUser


def _patch_toolkit(client: AsyncMock):
    return patch(
        "apps.ai.clients.toolkit_client",
        side_effect=lambda *args, **kwargs: _client_ctx(client),
    )


@asynccontextmanager
async def _client_ctx(client: AsyncMock) -> AsyncGenerator[AsyncMock]:
    yield client


def _response(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


class FakeRenderer:
    def __init__(self) -> None:
        self.sent: list[tuple] = []
        self.contact_requests: list[tuple] = []
        self.typing: list = []
        self.events: list[str] = []

    async def send_typing(self, chat_id: int | str) -> None:
        self.typing.append(chat_id)

    async def send_text(self, chat_id, text_value, reply_to=None, reply_keyboard=None):
        self.sent.append((chat_id, text_value, reply_to))
        return MagicMock(id=99)

    async def send_inline_text(
        self, chat_id, text_value, inline_keyboard, reply_to=None
    ):
        self.sent.append((chat_id, text_value, reply_to, inline_keyboard))
        return MagicMock(id=99)

    async def edit_message(
        self, chat_id, message_id, text, inline_keyboard=None
    ) -> None:
        self.events.append("edit_message")

    async def answer_inline_query(self, query_id, text_value, raw_event=None) -> None:
        self.events.append("answer_inline_query")

    async def answer_callback(self, callback_id, text_value="", raw_event=None) -> None:
        pass

    async def send_contact_request(self, chat_id, text_value) -> None:
        self.contact_requests.append((chat_id, text_value))

    async def download_attached_file(self, event):
        if event.file and event.file.file_name.endswith(".txt"):
            return b"plain text content", "notes.txt"
        return b"%PDF", "doc.pdf"

    async def download_document(self, chat_id, message_id):
        return b"document body"


def _ctx(renderer: FakeRenderer) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(
            max_text_chars=4096,
            supports_inline_query=True,
        ),
    )


def _verified_user() -> BotUser:
    return BotUser(
        user_id="u1",
        telegram_user_id="tg1",
        usso_user_id="u1",
        phone_verified=True,
        preferred_language="fa",
    )


@pytest.mark.asyncio
async def test_completion_client() -> None:
    client = AsyncMock()
    client.post = AsyncMock(
        return_value=_response({"choices": [{"message": {"content": "hi"}}]})
    )
    with _patch_toolkit(client):
        result = await CompletionClient.complete([{"role": "user", "content": "x"}])
    assert result == "hi"


@pytest.mark.asyncio
async def test_youtube_client_submit_and_get() -> None:
    client = AsyncMock()
    client.post = AsyncMock(return_value=_response({"uid": "yt-1"}))
    client.get = AsyncMock(
        return_value=_response({"task_status": "completed", "result": "transcript"})
    )
    with _patch_toolkit(client):
        created = await YoutubeClient.submit("abc", "u1")
        result = await YoutubeClient.get_result("yt-1")
    assert created["uid"] == "yt-1"
    assert result == "transcript"


@pytest.mark.asyncio
async def test_webpage_client_submit() -> None:
    client = AsyncMock()
    client.post = AsyncMock(return_value=_response({"uid": "wp-1"}))
    with _patch_toolkit(client):
        result = await WebpageClient.submit(
            "https://example.com",
            "u1",
            "https://bot/hook",
            meta_data={"chat_id": 1},
        )
    assert result["uid"] == "wp-1"
    client.post.assert_awaited_once()


@pytest.mark.asyncio
async def test_build_reply_chain_messages() -> None:
    parent = await context.store_message(
        platform="telegram",
        platform_chat_id="1",
        platform_message_id="1",
        role="user",
        content="first",
        user_id="u1",
    )
    event = MessageEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        reply_to=MessageRef(message_id="1"),
    )
    messages = await context.build_reply_chain_messages(event, "second")
    assert messages[0]["content"] == "first"
    assert messages[-1]["content"] == "second"
    assert parent.uid


@pytest.mark.asyncio
async def test_build_reply_chain_with_artifact() -> None:
    artifact = Artifact(user_id="u1", source_type="ocr", content="OCR BODY")
    await artifact.save()
    await context.store_message(
        platform="telegram",
        platform_chat_id="9",
        platform_message_id="11",
        role="assistant",
        content="see attachment",
        user_id="u1",
        artifact_id=str(artifact.id),
    )
    event = MessageEvent(
        platform="telegram",
        chat_id=9,
        message_id=12,
        reply_to=MessageRef(message_id="11"),
    )
    messages = await context.build_reply_chain_messages(event, "follow up")
    assert "OCR BODY" in messages[0]["content"]


@pytest.mark.asyncio
async def test_onboarding_create_bot_user_from_contact() -> None:
    event = MessageEvent(
        platform="telegram",
        sender=Sender(id=555, username="ali"),
        metadata={"language_code": "en"},
    )
    mock_user = MagicMock(uid="usso-555")
    with patch(
        "apps.bots.common.onboarding.usso_accounts_client",
    ) as mock_ctx:
        mock_client = AsyncMock()
        mock_client.get_user_by_identifier = AsyncMock(return_value=None)
        mock_client.get_or_create_user_by_identifier = AsyncMock(return_value=mock_user)
        mock_client.ensure_identifier = AsyncMock()
        mock_ctx.return_value.__aenter__.return_value = mock_client
        bot_user, is_new = await onboarding.get_or_create_bot_user_from_contact(
            event, "+989121234567"
        )
    assert is_new is True
    assert bot_user.phone_verified
    assert bot_user.usso_user_id == "usso-555"
    assert bot_user.usso_synced is True
    assert mock_client.ensure_identifier.await_count == 2
    messenger_call = mock_client.ensure_identifier.await_args_list[0]
    assert messenger_call.args == ("usso-555", "telegram_id", "555")
    assert messenger_call.kwargs == {"meta_data": {"username": "ali"}}


@pytest.mark.asyncio
async def test_onboarding_falls_back_locally_when_usso_unavailable() -> None:
    """Onboarding must not block the user when USSO is unreachable."""

    event = MessageEvent(
        platform="telegram",
        sender=Sender(id=556),
        metadata={"language_code": "en"},
    )
    with patch(
        "apps.bots.common.onboarding.usso_accounts_client",
        side_effect=Exception("usso unreachable"),
    ):
        bot_user, is_new = await onboarding.get_or_create_bot_user_from_contact(
            event, "+989121234567"
        )
    assert is_new is True
    assert bot_user.phone_verified
    assert bot_user.usso_user_id == ""
    assert bot_user.usso_synced is False
    assert bot_user.user_id == "556"


@pytest.mark.asyncio
async def test_media_flow_submit_url_webpage_uses_toolkit() -> None:
    """Webpages use the metered async AI Toolkit path."""

    event = MessageEvent(chat_id=1, message_id=2, sender=Sender(id=3))
    with (
        patch(
            "apps.bots.common.media_flow.WebpageClient.submit",
            AsyncMock(return_value={"uid": "wp-2"}),
        ) as submit_mock,
        patch("apps.ai.pending_tasks.add", AsyncMock()) as add_pending,
    ):
        uid = await media_flow.submit_url(
            event=event,
            bot_name="bot",
            url="https://example.com/article",
            response_message_id=2,
            user_id="u1",
        )
    assert uid == "wp-2"
    submit_mock.assert_awaited_once()
    add_pending.assert_awaited_once()


@pytest.mark.asyncio
async def test_media_flow_submit_url_x_video_uses_soniox_path() -> None:
    event = MessageEvent(chat_id=1, message_id=2, sender=Sender(id=3))
    with (
        patch(
            "apps.bots.common.media_flow.submit_transcribe_url",
            AsyncMock(return_value="x-1"),
        ) as submit_mock,
        patch("apps.ai.pending_tasks.add", AsyncMock()) as add_pending,
    ):
        uid = await media_flow.submit_url(
            event=event,
            bot_name="bot",
            url="https://x.com/example/status/123456789?ref=share",
            response_message_id=2,
            user_id="u1",
        )
    assert uid == "x-1"
    submit_mock.assert_awaited_once()
    add_pending.assert_awaited_once()


@pytest.mark.asyncio
async def test_media_flow_submit_url_gdrive_routes_to_ocr() -> None:
    event = MessageEvent(chat_id=1, message_id=2, sender=Sender(id=3))
    with (
        patch(
            "apps.bots.common.media_flow.probe_gdrive_content_kind",
            AsyncMock(return_value="ocr"),
        ),
        patch(
            "apps.bots.common.media_flow.submit_ocr_url",
            AsyncMock(return_value="ocr-1"),
        ) as submit_mock,
        patch("apps.ai.pending_tasks.add", AsyncMock()) as add_pending,
    ):
        uid = await media_flow.submit_url(
            event=event,
            bot_name="bot",
            url="https://drive.google.com/file/d/abc/view",
            response_message_id=2,
            user_id="u1",
        )
    assert uid == "ocr-1"
    submit_mock.assert_awaited_once()
    add_pending.assert_awaited_once()


@pytest.mark.asyncio
async def test_media_flow_submit_url_gdrive_routes_to_transcribe() -> None:
    event = MessageEvent(chat_id=1, message_id=2, sender=Sender(id=3))
    with (
        patch(
            "apps.bots.common.media_flow.probe_gdrive_content_kind",
            AsyncMock(return_value="transcribe"),
        ),
        patch(
            "apps.bots.common.media_flow.submit_transcribe_url",
            AsyncMock(return_value="tr-1"),
        ) as submit_mock,
        patch("apps.ai.pending_tasks.add", AsyncMock()) as add_pending,
    ):
        uid = await media_flow.submit_url(
            event=event,
            bot_name="bot",
            url="https://drive.google.com/file/d/xyz/view",
            response_message_id=2,
            user_id="u1",
        )
    assert uid == "tr-1"
    submit_mock.assert_awaited_once()
    add_pending.assert_awaited_once()


@pytest.mark.asyncio
async def test_media_flow_submit_file_bytes_transcribe() -> None:
    event = MessageEvent(chat_id=1, message_id=2, sender=Sender(id=3))
    with (
        patch(
            "apps.bots.common.media_flow.upload_bytes",
            AsyncMock(return_value="https://media/file.ogg"),
        ),
        patch(
            "apps.bots.common.media_flow.submit_transcribe_url",
            AsyncMock(return_value="tr-1"),
        ),
        patch("apps.ai.pending_tasks.add", AsyncMock()),
    ):
        uid = await media_flow.submit_file_bytes(
            event=event,
            bot_name="bot",
            file_bytes=b"audio",
            file_name="voice.ogg",
            response_message_id=2,
            content_type="voice",
            user_id="u1",
        )
    assert uid == "tr-1"


@pytest.mark.asyncio
async def test_handler_txt_file_inline_extraction() -> None:
    renderer = FakeRenderer()
    event = MessageEvent(
        chat_id=1,
        message_id=5,
        sender=Sender(id="tg1"),
        file=FileRef(file_id="f1", file_name="notes.txt"),
    )
    with patch(
        "apps.bots.common.handlers.messages.require_verified_user",
        AsyncMock(return_value=("usso-1", _verified_user())),
    ):
        await handle_message_event(event, _ctx(renderer))
    assert len(renderer.sent) >= 1


@pytest.mark.asyncio
async def test_handler_url_message_dispatches() -> None:
    renderer = FakeRenderer()
    event = MessageEvent(
        chat_id=1,
        message_id=5,
        sender=Sender(id="tg1"),
        text="https://youtu.be/abc123",
    )
    with (
        patch(
            "apps.bots.common.handlers.messages.require_verified_user",
            AsyncMock(return_value=("usso-1", _verified_user())),
        ),
        patch(
            "apps.bots.common.urls.media_flow.submit_url",
            AsyncMock(return_value="yt-1"),
        ) as submit_mock,
    ):
        await handle_message_event(event, _ctx(renderer))
    submit_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_handler_balance_command() -> None:
    renderer = FakeRenderer()
    event = MessageEvent(
        chat_id=1, message_id=5, sender=Sender(id="tg1"), text="/balance"
    )
    with (
        patch(
            "apps.bots.common.handlers.messages.require_verified_user",
            AsyncMock(return_value=("usso-1", _verified_user())),
        ),
        patch(
            "apps.bots.common.handlers.menu.billing.fetch_balance",
            AsyncMock(return_value="balance: 10"),
        ),
    ):
        await handle_message_event(event, _ctx(renderer))
    assert renderer.sent


@pytest.mark.asyncio
async def test_handle_contact_event_success() -> None:
    renderer = FakeRenderer()
    event = MessageEvent(chat_id=1, message_id=5, sender=Sender(id=42))
    bot_user = MagicMock(usso_user_id="")
    with patch(
        "apps.bots.common.handlers.contact.get_or_create_bot_user_from_contact",
        AsyncMock(return_value=(bot_user, True)),
    ):
        await handle_contact_event(
            event,
            _ctx(renderer),
            phone_number="+1",
            contact_user_id=42,
        )
    assert renderer.sent


@pytest.mark.asyncio
async def test_handle_contact_event_onboarding_failure_notifies_user() -> None:
    renderer = FakeRenderer()
    event = MessageEvent(chat_id=1, message_id=5, sender=Sender(id=42))
    with patch(
        "apps.bots.common.handlers.contact.get_or_create_bot_user_from_contact",
        AsyncMock(side_effect=Exception("usso unreachable")),
    ):
        await handle_contact_event(
            event,
            _ctx(renderer),
            phone_number="+1",
            contact_user_id=42,
        )
    assert len(renderer.sent) == 1
    assert renderer.sent[0][0] == 1


@pytest.mark.asyncio
async def test_task_poller_poll_once_timeout() -> None:
    import time

    from apps.ai import task_poller

    old_task = {
        "task_uid": "old-1",
        "task_type": "youtube",
        "submitted_at": time.time() - (task_poller.MAX_TASK_AGE_SECONDS + 1),
        "meta_data": {"chat_id": 1, "bot_name": "b", "message_id": 2},
    }
    with (
        patch("apps.ai.pending_tasks.all_pending", AsyncMock(return_value=[old_task])),
        patch("apps.ai.task_poller._notify_timeout", AsyncMock()) as timeout_mock,
    ):
        await task_poller._poll_once()
    timeout_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_deliver_result_error_status() -> None:
    from apps.ai.routes import TaskWebhookPayload, _deliver_result

    payload = TaskWebhookPayload(
        uid="e1",
        task_status="error",
        meta_data={"chat_id": 1, "bot_name": "b", "message_id": 2},
        error="boom",
    )
    record = {"task_type": "document", "user_id": "u1", "meta_data": payload.meta_data}
    with (
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value=record)),
        patch("apps.ai.routes._notify_task_error", AsyncMock()) as notify,
    ):
        await _deliver_result(payload, "document")
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_deliver_result_routes_processing_progress_to_notify_progress() -> None:
    from apps.ai.routes import TaskWebhookPayload, _deliver_result

    payload = TaskWebhookPayload(
        uid="p1",
        task_status="processing",
        task_progress=30,
        task_report="30/100 pages processed",
        meta_data={"chat_id": 1, "bot_name": "b", "message_id": 2},
    )
    with patch("apps.ai.routes._notify_task_progress", AsyncMock()) as notify:
        await _deliver_result(payload, "document")
    notify.assert_awaited_once_with(payload)


@pytest.mark.asyncio
async def test_deliver_result_ignores_processing_status_without_progress() -> None:
    """A "processing" webhook with no task_progress is a no-op, not an edit."""
    from apps.ai.routes import TaskWebhookPayload, _deliver_result

    payload = TaskWebhookPayload(
        uid="p2",
        task_status="processing",
        meta_data={"chat_id": 1, "bot_name": "b", "message_id": 2},
    )
    with patch("apps.ai.routes._notify_task_progress", AsyncMock()) as notify:
        await _deliver_result(payload, "document")
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_notify_task_progress_edits_message_with_page_counts() -> None:
    from apps.ai.routes import TaskWebhookPayload, _notify_task_progress
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-a", renderer)
    meta = {"chat_id": 1, "bot_name": "bot-a", "message_id": 2, "locale": "fa"}
    payload = TaskWebhookPayload(
        uid="p3",
        task_status="processing",
        task_progress=30,
        task_report="30/100 pages processed",
        meta_data={},
    )
    with (
        patch("apps.ai.pending_tasks.touch", AsyncMock()) as touch,
        patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta, "submitted_at": time.time() - 300}),
        ),
        patch("apps.ai.pending_tasks.set_page_progress", AsyncMock()) as stored,
    ):
        await _notify_task_progress(payload)

    renderer.edit_message.assert_awaited_once()
    _, _, text_arg = renderer.edit_message.await_args.args
    # pages, elapsed and time left in one line
    assert "۳۰ از ۱۰۰" in text_arg and "۵ دقیقه" in text_arg and "مونده" in text_arg
    stored.assert_awaited_once_with("p3", 30, 100)
    touch.assert_awaited_once_with("p3")
    remove.assert_not_awaited()


@pytest.mark.asyncio
async def test_notify_task_progress_falls_back_to_percent_without_page_counts() -> None:
    """If task_report doesn't parse as "N/M", fall back to a percent message."""
    from apps.ai.routes import TaskWebhookPayload, _notify_task_progress
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-b", renderer)
    meta = {"chat_id": 1, "bot_name": "bot-b", "message_id": 2, "locale": "en"}
    payload = TaskWebhookPayload(
        uid="p4",
        task_status="processing",
        task_progress=42,
        task_report=None,
        meta_data={},
    )
    with (
        patch("apps.ai.pending_tasks.touch", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
    ):
        await _notify_task_progress(payload)

    _, _, text_arg = renderer.edit_message.await_args.args
    assert "42%" in text_arg


@pytest.mark.asyncio
async def test_deliver_result_uses_renderer_registry() -> None:
    from apps.ai.routes import TaskWebhookPayload, _deliver_result
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-a", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-a",
        "message_id": 2,
        "user_id": "u1",
        "locale": "fa",
        "reply_to_message_id": 1,
    }
    payload = TaskWebhookPayload(
        uid="ok-1",
        task_status="completed",
        result="ocr text",
        meta_data={},
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
    ):
        await _deliver_result(payload, "document")
    renderer.send_inline_text.assert_awaited()


@pytest.mark.asyncio
async def test_deliver_result_webhook_sends_long_completion_as_file() -> None:
    from apps.ai.routes import TaskWebhookPayload, _deliver_result
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    renderer.send_document.return_value = MagicMock(id=101)
    register_renderer("bot-long-result", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-long-result",
        "message_id": 2,
        "user_id": "u1",
        "locale": "fa",
    }
    payload = TaskWebhookPayload(
        uid="long-result-1",
        task_status="completed",
        result="x" * 4097,
        meta_data={},
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=("https://media.test/long.md", "file-long")),
        ),
    ):
        await _deliver_result(payload, "document")

    renderer.send_document.assert_awaited_once()
    renderer.send_text.assert_not_awaited()
    renderer.send_inline_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_deliver_result_skips_when_delivery_already_claimed() -> None:
    """
    A task noticed by both the webhook and the poller delivers only once.

    The second caller must see the deliver-claim already taken and bail
    out before touching the renderer at all -- no duplicate file/message.
    """
    from apps.ai.routes import TaskWebhookPayload, _deliver_result
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-dup", renderer)
    payload = TaskWebhookPayload(
        uid="dup-1",
        task_status="completed",
        result="ocr text",
        meta_data={},
    )
    record = {"task_type": "document", "user_id": "u1", "meta_data": {"bot_name": "bot-dup"}}
    with (
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value=record)),
        patch("apps.ai.delivery_ledger.register", AsyncMock()),
        patch("apps.ai.delivery_ledger.claim", AsyncMock(return_value=None)),
    ):
        await _deliver_result(payload, "document")

    renderer.send_inline_text.assert_not_awaited()
    renderer.send_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_deliver_result_error_status_also_respects_claim() -> None:
    """The same duplicate guard applies to error-status delivery."""
    from apps.ai.routes import TaskWebhookPayload, _deliver_result
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-dup2", renderer)
    payload = TaskWebhookPayload(
        uid="dup-2",
        task_status="error",
        task_report="insufficient_quota",
        meta_data={},
    )
    record = {"task_type": "document", "user_id": "u1", "meta_data": {"bot_name": "bot-dup2"}}
    with (
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value=record)),
        patch("apps.ai.delivery_ledger.register", AsyncMock()),
        patch("apps.ai.delivery_ledger.claim", AsyncMock(return_value=None)),
    ):
        await _deliver_result(payload, "document")

    renderer.edit_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_deliver_result_routes_minutes_action_to_docx_first() -> None:
    """
    Route minutes action through deliver_docx_first_result.

    Other actions use the normal Markdown deliver_md_result path.
    """
    from apps.ai.routes import TaskWebhookPayload, _deliver_result
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-minutes", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-minutes",
        "message_id": 2,
        "user_id": "u1",
        "locale": "fa",
        "reply_to_message_id": 1,
        "action_name": "minutes",
        # Word output is used only when the task asked for it.
        "output_format": "docx",
    }
    payload = TaskWebhookPayload(
        uid="ok-minutes",
        task_status="completed",
        result="# صورت جلسه\nمتن",
        meta_data={},
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "apps.ai.routes.deliver_docx_first_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=1)),
        ) as docx_first,
        patch(
            "apps.ai.routes.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=1)),
        ) as md_result,
    ):
        await _deliver_result(payload, "promptic")

    docx_first.assert_awaited_once()
    md_result.assert_not_awaited()


@pytest.mark.asyncio
async def test_deliver_result_routes_long_ocr_with_docx_to_docx_first() -> None:
    """
    A multi-page OCR (document_intelligence) with a DOCX goes docx-first.

    document_intelligence already renders a real DOCX from its own AST
    (tables, OMML formulas) alongside the Markdown -- when available *and*
    the document is long (more than one page), it must be delivered
    directly instead of Markdown, not re-derived later. Word-first is a
    long-document convenience, not a blanket rule for every OCR result.
    """
    from apps.ai.routes import TaskWebhookPayload, _deliver_result
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-ocr", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-ocr",
        "message_id": 2,
        "user_id": "u1",
        "locale": "fa",
        "output_format": "docx",
    }
    payload = TaskWebhookPayload(
        uid="ok-ocr",
        task_status="completed",
        result="# متن استخراج‌شده",
        meta_data={},
        provider_meta={
            "docx_url": "https://media.example.com/result.docx",
            "artifact_id": "artifact-ocr-long",
            "usage": {"pages": 5},
        },
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "apps.ai.routes.deliver_docx_first_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=1)),
        ) as docx_first,
        patch(
            "apps.ai.routes.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=1)),
        ) as md_result,
    ):
        await _deliver_result(payload, "document")

    docx_first.assert_awaited_once()
    assert docx_first.await_args.kwargs["docx_url"] == (
        "https://media.example.com/result.docx"
    )
    assert docx_first.await_args.kwargs["artifact_id"] == "artifact-ocr-long"
    md_result.assert_not_awaited()


@pytest.mark.asyncio
async def test_deliver_result_routes_single_page_ocr_to_markdown() -> None:
    """
    A single-page OCR still delivers as Markdown, even with a DOCX ready.

    Word-first is only for long (multi-page) documents -- a one-page
    photo/receipt must not switch to Word just because document_
    intelligence happens to always produce one.
    """
    from apps.ai.routes import TaskWebhookPayload, _deliver_result
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-ocr3", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-ocr3",
        "message_id": 2,
        "user_id": "u1",
        "locale": "fa",
    }
    payload = TaskWebhookPayload(
        uid="ok-ocr3",
        task_status="completed",
        result="# متن استخراج‌شده",
        meta_data={},
        provider_meta={
            "docx_url": "https://media.example.com/result.docx",
            "artifact_id": "artifact-ocr-short",
            "usage": {"pages": 1},
        },
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "apps.ai.routes.deliver_docx_first_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=1)),
        ) as docx_first,
        patch(
            "apps.ai.routes.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=1)),
        ) as md_result,
    ):
        await _deliver_result(payload, "document")

    docx_first.assert_not_awaited()
    md_result.assert_awaited_once()
    assert md_result.await_args.kwargs["docx_url"] == (
        "https://media.example.com/result.docx"
    )
    assert md_result.await_args.kwargs["artifact_id"] == "artifact-ocr-short"


@pytest.mark.asyncio
async def test_deliver_result_routes_ocr_without_docx_to_markdown() -> None:
    """
    OCR with no pre-generated DOCX falls back to Markdown delivery.

    E.g. the non-document_intelligence engine, which never produces one.
    """
    from apps.ai.routes import TaskWebhookPayload, _deliver_result
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-ocr2", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-ocr2",
        "message_id": 2,
        "user_id": "u1",
        "locale": "fa",
    }
    payload = TaskWebhookPayload(
        uid="ok-ocr2",
        task_status="completed",
        result="# متن استخراج‌شده",
        meta_data={},
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "apps.ai.routes.deliver_docx_first_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=1)),
        ) as docx_first,
        patch(
            "apps.ai.routes.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=1)),
        ) as md_result,
    ):
        await _deliver_result(payload, "document")

    docx_first.assert_not_awaited()
    md_result.assert_awaited_once()


@pytest.mark.asyncio
async def test_notify_task_error_insufficient_credits_renderer() -> None:
    from apps.ai.routes import TaskWebhookPayload, _notify_task_error
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-b", renderer)
    meta = {"chat_id": 1, "bot_name": "bot-b", "message_id": 2, "locale": "fa"}
    payload = TaskWebhookPayload(
        uid="err-1",
        task_status="error",
        meta_data={},
        error="Insufficient credits",
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
    ):
        await _notify_task_error(payload)
    renderer.edit_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_notify_task_error_upstream_credits_alerts_admin_and_not_user_balance(
) -> None:
    """Upstream provider credit failures must not be presented as user quota failures."""
    from apps.ai.routes import TaskWebhookPayload, _notify_task_error
    from apps.bots.common.renderer_registry import register_renderer
    from utils.i18n import text as i18n_text

    renderer = AsyncMock()
    register_renderer("bot-upstream-credit", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-upstream-credit",
        "message_id": 2,
        "locale": "fa",
        "user_id": "u1",
    }
    payload = TaskWebhookPayload(
        uid="err-upstream-credit",
        task_status="error",
        meta_data={},
        task_report=(
            "Upstream HTTP 402: This request requires more credits, or fewer max_tokens."
        ),
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "apps.ai.routes.Settings.admin_chat_id",
            99,
        ),
        patch(
            "apps.bots.common.context.notify_admin_openrouter_credits_exhausted",
            AsyncMock(),
        ) as notify_admin,
    ):
        await _notify_task_error(payload)

    assert renderer.edit_message.await_args.args[2] == i18n_text(
        "messages.openrouter_unavailable", locale="fa"
    )
    assert renderer.edit_message.await_args.kwargs["inline_keyboard"] is None
    wrapped_renderer = notify_admin.await_args.args[0]
    assert wrapped_renderer._renderer is renderer
    notify_admin.assert_awaited_once_with(wrapped_renderer, 1)


@pytest.mark.asyncio
async def test_notify_task_error_translates_raw_insufficient_quota_code() -> None:
    """
    Raw error codes must be translated, not shown verbatim.

    task_report/error are raw codes from the processing service (e.g.
    "insufficient_quota"), not user-facing text -- showing that verbatim
    is meaningless. Must be swapped for a real, translated explanation
    that includes the user's actual current balance.
    """
    from apps.ai.routes import TaskWebhookPayload, _notify_task_error
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-c", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-c",
        "message_id": 2,
        "locale": "fa",
        "user_id": "u1",
    }
    payload = TaskWebhookPayload(
        uid="err-2",
        task_status="error",
        meta_data={},
        task_report="insufficient_quota",
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "utils.clients.finance.SaasClient.get_quota",
            AsyncMock(return_value={"quota": 12, "unit": "سکه"}),
        ),
    ):
        await _notify_task_error(payload)

    sent_text = renderer.edit_message.await_args.args[2]
    assert "insufficient_quota" not in sent_text
    assert "12" in sent_text
    keyboard = renderer.edit_message.await_args.kwargs["inline_keyboard"]
    assert keyboard is not None


@pytest.mark.asyncio
async def test_notify_task_error_insufficient_quota_rounds_to_two_decimals() -> None:
    """The reported balance must be capped at two decimal places."""
    from apps.ai.routes import TaskWebhookPayload, _notify_task_error
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-d", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-d",
        "message_id": 2,
        "locale": "fa",
        "user_id": "u1",
    }
    payload = TaskWebhookPayload(
        uid="err-3",
        task_status="error",
        meta_data={},
        task_report="insufficient_quota",
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "utils.clients.finance.SaasClient.get_quota",
            AsyncMock(
                return_value={
                    "quota": "208.17362933333332728919",
                    "unit": "سکه",
                }
            ),
        ),
    ):
        await _notify_task_error(payload)

    sent_text = renderer.edit_message.await_args.args[2]
    assert "208.17" in sent_text
    assert "208.1736" not in sent_text


@pytest.mark.asyncio
async def test_notify_task_error_insufficient_quota_uses_workspace_balance() -> None:
    """
    Report the balance of the account that was actually charged.

    When the failed task ran under an active workspace, the message must
    show the workspace's shared balance -- not the user's unrelated
    personal balance, which is what was actually checked and found short.
    """
    from apps.ai.routes import TaskWebhookPayload, _notify_task_error
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-e", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-e",
        "message_id": 2,
        "locale": "fa",
        "user_id": "u1",
        "workspace_id": "ws-1",
    }
    payload = TaskWebhookPayload(
        uid="err-4",
        task_status="error",
        meta_data={},
        task_report="insufficient_quota",
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "utils.clients.finance.SaasClient.get_quota",
            AsyncMock(return_value={"quota": "3.5", "unit": "سکه"}),
        ) as mock_quota,
    ):
        await _notify_task_error(payload)

    mock_quota.assert_awaited_once_with("coin", "u1", workspace_id="ws-1")
    sent_text = renderer.edit_message.await_args.args[2]
    assert "3.5" in sent_text


@pytest.mark.asyncio
async def test_notify_task_error_insufficient_quota_shows_shortfall_when_known() -> (
    None
):
    """
    When the processing service embeds how much the task needed, show it.

    Not every task type embeds this yet (bare "insufficient_quota" is
    still a valid, older shape) -- only when the detailed
    "insufficient_quota:{had}:{needed}" code is present should the
    message name the exact top-up amount instead of just the balance.
    """
    from apps.ai.routes import TaskWebhookPayload, _notify_task_error
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-f", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-f",
        "message_id": 2,
        "locale": "fa",
        "user_id": "u1",
    }
    payload = TaskWebhookPayload(
        uid="err-5",
        task_status="error",
        meta_data={},
        task_report="insufficient_quota:12.18:53",
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "utils.clients.finance.SaasClient.get_quota",
            AsyncMock(return_value={"quota": "12.18", "unit": "سکه"}),
        ),
    ):
        await _notify_task_error(payload)

    sent_text = renderer.edit_message.await_args.args[2]
    assert "12.18" in sent_text
    assert "53" in sent_text
    assert "40.82" in sent_text  # 53 - 12.18 shortfall


@pytest.mark.asyncio
async def test_notify_task_error_insufficient_quota_falls_back_without_detail() -> (
    None
):
    """A bare "insufficient_quota" code (no embedded amounts) still works."""
    from apps.ai.routes import TaskWebhookPayload, _notify_task_error
    from apps.bots.common.renderer_registry import register_renderer

    renderer = AsyncMock()
    register_renderer("bot-g", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-g",
        "message_id": 2,
        "locale": "fa",
        "user_id": "u1",
    }
    payload = TaskWebhookPayload(
        uid="err-6",
        task_status="error",
        meta_data={},
        task_report="insufficient_quota",
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch(
            "utils.clients.finance.SaasClient.get_quota",
            AsyncMock(return_value={"quota": "12.18", "unit": "سکه"}),
        ),
    ):
        await _notify_task_error(payload)

    sent_text = renderer.edit_message.await_args.args[2]
    assert "12.18" in sent_text


@pytest.mark.asyncio
async def test_notify_task_error_non_credit_error_is_sanitized() -> None:
    """Non-credit raw errors stay off the user chat and go to the admin."""
    from apps.ai.routes import TaskWebhookPayload, _notify_task_error
    from apps.bots.common.renderer_registry import register_renderer
    from utils.i18n import text as i18n_text

    renderer = AsyncMock()
    register_renderer("bot-d", renderer)
    meta = {
        "chat_id": 1,
        "bot_name": "bot-d",
        "message_id": 2,
        "locale": "fa",
        "user_id": "u-9",
        "action_name": "structure",
        "platform": "telegram",
    }
    payload = TaskWebhookPayload(
        uid="err-3",
        task_status="error",
        meta_data={},
        task_report='Upstream HTTP 404: {"error":{"message":"No active credentials"}}',
    )
    with (
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": meta}),
        ),
        patch("apps.ai.routes.Settings.admin_chat_id", 99),
        patch("apps.ai.recovery.auto_retry", AsyncMock(return_value=False)),
    ):
        await _notify_task_error(payload)

    # The automatic retry failed, so the user gets an apology that promises
    # the result instead of being asked to try again.
    user_text = renderer.edit_message.await_args.args[2]
    assert user_text.startswith("هنوز نتونستم این درخواستت")
    assert "کد پیگیری: " in user_text and "{ref}" not in user_text
    assert "Upstream HTTP" not in user_text
    assert "credentials" not in user_text
    assert renderer.edit_message.await_args.kwargs["inline_keyboard"] is None
    # The admin alert carries the replay button, so it goes out inline.
    renderer.send_inline_text.assert_awaited_once()
    admin_text = renderer.send_inline_text.await_args.args[1]
    assert renderer.send_inline_text.await_args.args[0] == 99
    replay_button = renderer.send_inline_text.await_args.args[2].rows[0][0]
    assert replay_button.callback_data == "replay:err-3"
    assert "err-3" in admin_text
    assert "No active credentials" in admin_text
    assert "structure" in admin_text


@pytest.mark.asyncio
async def test_empty_task_result_is_reported_to_admin() -> None:
    from apps.ai.routes import TaskWebhookPayload, _empty_result_error
    from apps.bots.common.renderer_registry import register_renderer
    from utils.i18n import text as i18n_text

    renderer = AsyncMock()
    register_renderer("empty-result-bot", renderer)
    meta = {
        "chat_id": 11,
        "bot_name": "empty-result-bot",
        "message_id": 12,
        "locale": "fa",
        "user_id": "u-empty",
        "platform": "telegram",
    }
    payload = TaskWebhookPayload(
        uid="empty-result-1",
        task_status="completed",
        meta_data=meta,
    )
    with (
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value={"meta_data": meta})),
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch("apps.ai.routes.Settings.admin_chat_id", 99),
        patch("apps.ai.recovery.auto_retry", AsyncMock(return_value=False)),
    ):
        await _empty_result_error(payload, meta)

    shown = renderer.edit_message.await_args.args[2]
    assert shown.startswith("هنوز نتونستم این درخواستت")
    assert "کد پیگیری: " in shown and "{ref}" not in shown
    assert renderer.send_inline_text.await_args.args[0] == 99
    assert "completed_without_result" in renderer.send_inline_text.await_args.args[1]


@pytest.mark.asyncio
async def test_empty_transcription_is_told_as_no_speech() -> None:
    # MIRZA-BOT-1V: a silent 10 s screen recording came back from speech to
    # text as an empty (correct) transcript, and the user was told "our
    # fault, forward this to support". Empty speech is an answer, not a fault.
    from apps.ai.routes import TaskWebhookPayload, _deliver_result_inner
    from apps.bots.common.renderer_registry import register_renderer
    from utils.i18n import text as i18n_text

    renderer = AsyncMock()
    register_renderer("no-speech-bot", renderer)
    meta = {
        "chat_id": 11,
        "bot_name": "no-speech-bot",
        "message_id": 12,
        "locale": "fa",
        "user_id": "u-silent",
        "platform": "telegram",
    }
    payload = TaskWebhookPayload(
        uid="silent-1", task_status="completed", meta_data=meta
    )
    with (
        patch("apps.ai.routes._handle_delivery_status", AsyncMock(return_value=False)),
        patch("apps.ai.routes._fetch_task_result", AsyncMock(return_value="")),
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value={"meta_data": meta})),
        patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        patch("apps.ai.routes.Settings.admin_chat_id", 99),
        patch("apps.ai.recovery.auto_retry", AsyncMock(return_value=False)),
    ):
        await _deliver_result_inner(payload, "voice")

    shown = renderer.edit_message.await_args.args[2]
    assert shown == i18n_text("messages.transcribe_no_speech", locale="fa")
    # i18n returns the key itself when the line is missing: that must fail
    assert shown != "messages.transcribe_no_speech"
    renderer.send_inline_text.assert_not_awaited()  # no admin alert
    remove.assert_awaited_with("silent-1")


@pytest.mark.asyncio
async def test_failed_result_fetch_is_not_told_as_no_speech() -> None:
    # Review of MIRZA-BOT-1V: a failed fetch of the transcript (None) is not an
    # empty transcript. A file with real speech must not get "no speech".
    from apps.ai.routes import TaskWebhookPayload, _deliver_result_inner
    from apps.bots.common.renderer_registry import register_renderer
    from utils.i18n import text as i18n_text

    renderer = AsyncMock()
    register_renderer("fetch-failed-bot", renderer)
    meta = {
        "chat_id": 11,
        "bot_name": "fetch-failed-bot",
        "message_id": 12,
        "locale": "fa",
        "user_id": "u-fetch",
        "platform": "telegram",
    }
    payload = TaskWebhookPayload(
        uid="fetch-1", task_status="completed", meta_data=meta
    )
    with (
        patch("apps.ai.routes._handle_delivery_status", AsyncMock(return_value=False)),
        patch("apps.ai.routes._fetch_task_result", AsyncMock(return_value=None)),
        patch("apps.ai.pending_tasks.get", AsyncMock(return_value={"meta_data": meta})),
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch("apps.ai.routes.Settings.admin_chat_id", 99),
        patch("apps.ai.recovery.auto_retry", AsyncMock(return_value=False)),
    ):
        await _deliver_result_inner(payload, "voice")

    shown = renderer.edit_message.await_args.args[2]
    assert shown != i18n_text("messages.transcribe_no_speech", locale="fa")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ct", "report"),
    [("voice", "no_speech"), ("document", "completed_without_result")],
)
async def test_poller_empty_result_matches_webhook(ct: str, report: str) -> None:
    # When the webhook is missed, the poller must give the same answer for a
    # silent file as the webhook does (MIRZA-BOT-1V).
    from apps.ai import task_poller

    with (
        patch("apps.ai.routes._deliver_result", AsyncMock()) as deliver,
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
    ):
        await task_poller._handle_poll_completed(
            {"task_uid": "t", "meta_data": {}}, {"result": ""}, "STT", ct
        )
    assert deliver.call_args.args[0].task_report == report


@pytest.mark.asyncio
async def test_deliver_md_result_short_text() -> None:
    from apps.bots.common.delivery import deliver_md_result

    renderer = AsyncMock()
    await deliver_md_result(
        renderer,
        chat_id=1,
        message_id=2,
        result="short",
        content_type="document",
        user_id="u1",
        locale="fa",
        include_actions=False,
    )
    renderer.send_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_deliver_md_result_converts_markdown_for_inline_send() -> None:
    """
    Regression: renderers use parse_mode="html"; AI results are Markdown.

    Without conversion, users see literal "**" instead of bold text.
    """
    from apps.bots.common.delivery import deliver_md_result

    renderer = AsyncMock()
    await deliver_md_result(
        renderer,
        chat_id=1,
        message_id=2,
        result="**خلاصه:** این *مهم* است.",
        content_type="promptic",
        user_id="u1",
        locale="fa",
        include_actions=False,
    )
    sent_text = renderer.send_text.await_args.args[1]
    assert "**" not in sent_text
    assert "<b>خلاصه:</b>" in sent_text
    assert "<i>مهم</i>" in sent_text


@pytest.mark.asyncio
async def test_deliver_md_result_long_text_uploads_md_file() -> None:
    from apps.bots.common import media_flow
    from apps.bots.common.delivery import deliver_md_result

    renderer = AsyncMock()
    renderer.platform = "telegram"
    renderer.send_document.return_value = MagicMock(id=100)
    # Past the rich-message limit a Telegram result goes out as a file; below it
    # it stays in the chat as a rich message.
    from server.config import Settings

    long_text = "x" * (
        max(media_flow.MD_FILE_THRESHOLD_CHARS, Settings.telegram_rich_max_bytes) + 1
    )
    with patch(
        "apps.bots.common.delivery.MediaClient.upload_with_id",
        AsyncMock(return_value=("https://media.test/r.md", "file-0")),
    ):
        await deliver_md_result(
            renderer,
            chat_id=1,
            message_id=2,
            result=long_text,
            content_type="voice",
            user_id="u1",
            locale="en",
        )
    renderer.send_document.assert_awaited_once()
    assert renderer.send_document.await_args.kwargs["file_name"].endswith(".md")
    renderer.send_text.assert_not_awaited()
    renderer.send_inline_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_deliver_md_result_long_text_caches_raw_markdown_too() -> None:
    from apps.bots.common import media_flow
    from apps.bots.common.delivery import deliver_md_result

    renderer = AsyncMock()
    renderer.send_document.return_value = MagicMock(id=777)
    long_text = "x" * (media_flow.MD_FILE_THRESHOLD_CHARS + 1)
    with patch(
        "apps.bots.common.delivery.MediaClient.upload_with_id",
        AsyncMock(return_value=("https://media.test/r.md", "file-0")),
    ):
        outcome = await deliver_md_result(
            renderer,
            chat_id=1,
            message_id=2,
            result=long_text,
            content_type="voice",
            user_id="u1",
            locale="fa",
        )
    assert outcome.message_id == 777
    assert outcome.current_format == "md"
    assert outcome.media_url == "https://media.test/r.md"


@pytest.mark.asyncio
async def test_deliver_md_file_caches_markdown_current_format() -> None:
    from apps.bots.common.delivery import FILE_THRESHOLD, deliver_md_result

    renderer = AsyncMock()
    renderer.send_document.return_value = MagicMock(id=778)
    long_text = "x" * (FILE_THRESHOLD + 1)
    with patch(
        "apps.bots.common.delivery.MediaClient.upload_with_id",
        AsyncMock(return_value=("https://media.test/r.md", "file-1")),
    ):
        outcome = await deliver_md_result(
            renderer,
            chat_id=1,
            message_id=2,
            result=long_text,
            content_type="document",
            user_id="u1",
            artifact_id="artifact-long",
        )

    assert outcome.message_id == 778
    assert outcome.media_url == "https://media.test/r.md"
    assert outcome.media_file_id == "file-1"
    assert outcome.current_format == "md"
    assert outcome.toolkit_artifact_id == "artifact-long"
    assert renderer.send_document.await_args.kwargs["file_name"].endswith(".md")


@pytest.mark.asyncio
async def test_deliver_short_result_caches_file_name_hint_metadata() -> None:
    from apps.bots.common.delivery import deliver_md_result

    renderer = AsyncMock()
    renderer.send_inline_text.return_value = MagicMock(id=779)
    with patch(
        "apps.bots.common.delivery.MediaClient.upload_with_id",
        AsyncMock(return_value=("https://media.test/short.md", "file-short")),
    ):
        outcome = await deliver_md_result(
            renderer,
            chat_id=1,
            message_id=2,
            result="بسمه تعالی\n\nSome document body.",
            content_type="document",
            user_id="u1",
            file_name_hint="ai-olympiad.md",
            artifact_id="artifact-short",
        )

    assert outcome.message_id == 779
    assert outcome.media_url == "https://media.test/short.md"
    assert outcome.media_file_id == "file-short"
    assert outcome.current_format == "md"
    assert outcome.toolkit_artifact_id == "artifact-short"


@pytest.mark.asyncio
async def test_deliver_md_result_caches_raw_markdown_for_convert_buttons() -> None:
    from apps.bots.common.delivery import deliver_md_result

    renderer = AsyncMock()
    renderer.send_text.return_value = MagicMock(id=999)
    outcome = await deliver_md_result(
        renderer,
        chat_id=1,
        message_id=2,
        result="# Heading\n**bold**",
        content_type="promptic",
        user_id="u1",
        locale="fa",
        include_actions=False,
    )
    assert outcome.message_id == 999
    assert outcome.current_format == "md"


@pytest.mark.asyncio
async def test_deliver_md_result_long_text_upload_keeps_raw_markdown() -> None:
    """The uploaded .md file must stay real Markdown, not HTML-converted."""

    from apps.bots.common import media_flow
    from apps.bots.common.delivery import deliver_md_result

    renderer = AsyncMock()
    renderer.send_document.return_value = MagicMock(id=1)
    long_text = "**bold**\n" + "x" * media_flow.MD_FILE_THRESHOLD_CHARS
    upload_mock = AsyncMock(return_value=("https://media.test/r.md", "media-1"))
    with patch("apps.bots.common.delivery.MediaClient.upload_with_id", upload_mock):
        await deliver_md_result(
            renderer,
            chat_id=1,
            message_id=2,
            result=long_text,
            content_type="document",
            user_id="u1",
            workspace_id="w1",
            locale="fa",
        )
    uploaded_bytes = upload_mock.await_args.args[0]
    assert uploaded_bytes == long_text.encode("utf-8")
    assert upload_mock.await_args.kwargs["user_id"] == "u1"
    assert upload_mock.await_args.kwargs["workspace_id"] == "w1"
    assert upload_mock.await_args.args[1].endswith(".md")
    assert renderer.send_document.await_args.kwargs["file_name"].endswith(".md")


def test_is_insufficient_credit_error() -> None:
    from apps.bots.common.delivery import is_insufficient_credit_error

    assert is_insufficient_credit_error("Insufficient quota")
    assert is_insufficient_credit_error("موجودی کافی نیست")
    assert not is_insufficient_credit_error("network timeout")
    assert not is_insufficient_credit_error("Upstream HTTP 402: requires more credits")


def test_renderer_registry() -> None:
    from apps.bots.common.renderer_registry import get_renderer, register_renderer

    renderer = object()
    register_renderer("test-bot", renderer)
    registered_renderer = get_renderer("test-bot")
    assert registered_renderer is not renderer
    assert registered_renderer._renderer is renderer
    assert get_renderer("missing") is None

    from apps.bots.common import keyboards as kb
    from apps.bots.common.menu import resolve_menu_action

    assert kb.main_menu_keyboard().rows
    assert kb.settings_language_keyboard().rows
    assert kb.buy_credits_keyboard().rows
    assert kb.md_result_keyboard("document", media_url="https://x").rows
    keyboard = kb.convert_keyboard(
        content_type="document",
        media_url="https://media.uln.me/api/media/v1/f/abc/note.md",
    )
    assert keyboard.rows[2][0].callback_data == "convert:pdf"
    viewer_button = keyboard.rows[3][0]
    assert "url=" in viewer_button.url
    assert "media.uln.me" in viewer_button.url
    assert "file=" not in viewer_button.url
    assert not viewer_button.callback_data
    callback_keyboard = kb.convert_keyboard(content_type="document")
    assert callback_keyboard.rows[3][0].callback_data == "convert:view"
    assert kb.products_keyboard(
        [{"uid": "p1", "name": "Pack", "unit_price": 10}], 0, 1
    ).rows
    assert resolve_menu_action("/help") == "help"


def _convert_callbacks(current_format: str | None = None) -> set[str]:
    from apps.bots.common import keyboards as kb

    return {
        item.callback_data
        for row in kb.convert_keyboard(current_format=current_format).rows
        for item in row
    }


def test_convert_keyboard_excludes_markdown_current_format() -> None:
    callbacks = _convert_callbacks("md")

    assert "convert:markdown" not in callbacks
    assert {"convert:docx", "convert:pdf"} <= callbacks


def test_convert_keyboard_excludes_docx_current_format() -> None:
    callbacks = _convert_callbacks("docx")

    assert "convert:docx" not in callbacks
    assert {"convert:markdown", "convert:pdf"} <= callbacks


def test_convert_keyboard_unknown_format_shows_all_targets() -> None:
    callbacks = _convert_callbacks()

    assert {"convert:docx", "convert:markdown", "convert:pdf"} <= callbacks


def test_convert_keyboard_view_online_follows_viewer_configuration() -> None:
    from apps.bots.common import keyboards as kb
    from server.config import Settings

    with patch.object(Settings, "viewer_base_url", "https://viewer.example"):
        callbacks = {
            item.callback_data
            for row in kb.convert_keyboard(content_type="document").rows
            for item in row
        }
        assert "convert:view" in callbacks

    with patch.object(Settings, "viewer_base_url", None):
        callbacks = {
            item.callback_data
            for row in kb.convert_keyboard(content_type="document").rows
            for item in row
        }
        assert "convert:view" not in callbacks


@pytest.mark.asyncio
async def test_handler_promptic_action_callback() -> None:
    from apps.bots.common.handler import handle_callback_event

    renderer = FakeRenderer()
    event = CallbackEvent(
        chat_id=1,
        message_id=2,
        callback_id="cb4",
        data="action:summarize",
        message_text="document content",
        sender=Sender(id="tg1"),
    )
    with (
        patch(
            "apps.bots.common.callbacks.dispatcher.require_verified_callback",
            AsyncMock(return_value=("usso-1", _verified_user())),
        ),
        patch(
            "apps.bots.common.callbacks.chat.require_verified_callback",
            AsyncMock(return_value=("usso-1", _verified_user())),
        ),
        patch(
            "apps.bots.common.callbacks.chat.actions.run_promptic_action",
            AsyncMock(return_value={"uid": "task1"}),
        ) as run_action,
        # The content comes from the stored Artifact, never from the message text.
        patch(
            "apps.bots.common.context.get_artifact_by_platform_message",
            AsyncMock(
                return_value=SimpleNamespace(
                    content="document content",
                    base_name=None,
                    original_name=None,
                    meta_data={},
                    source_type="document",
                )
            ),
        ),
    ):
        await handle_callback_event(event, _ctx(renderer))
    run_action.assert_awaited_once()


@pytest.mark.asyncio
async def test_handler_settings_callback() -> None:
    from apps.bots.common.handler import handle_callback_event

    renderer = FakeRenderer()
    event = CallbackEvent(
        chat_id=1,
        message_id=2,
        callback_id="cb1",
        data="settings:lang:en",
        sender=Sender(id="tg1"),
    )
    with patch(
        "apps.bots.common.callbacks.prefs.settings.set_preferred_language",
        AsyncMock(),
    ):
        await handle_callback_event(event, _ctx(renderer))
    assert renderer.sent


@pytest.mark.asyncio
async def test_handler_products_page_callback() -> None:
    from apps.bots.common.handler import handle_callback_event

    renderer = FakeRenderer()
    event = CallbackEvent(
        chat_id=1,
        message_id=2,
        callback_id="cb2",
        data="products_page:1",
        sender=Sender(id="tg1"),
    )
    with patch(
        "apps.bots.common.callbacks.billing.billing.fetch_products_page",
        AsyncMock(
            return_value=("page 2", [{"uid": "p1", "name": "Pack", "unit_price": 5}], 6)
        ),
    ):
        await handle_callback_event(event, _ctx(renderer))
    assert "edit_message" in renderer.events


@pytest.mark.asyncio
async def test_handler_inline_query() -> None:
    from apps.bots.common.auth_gate import VerifiedUser, VerifiedUserStatus
    from apps.bots.common.events import InlineQueryEvent
    from apps.bots.common.handler import handle_inline_query_event
    from apps.bots.common.models import BotUser

    renderer = FakeRenderer()
    renderer.answer_inline_query = AsyncMock()
    event = InlineQueryEvent(
        platform="telegram",
        query_id="q1",
        text="what is ai?",
        sender=Sender(id=1),
    )
    verified = VerifiedUser(
        usso_uid="u1",
        bot_user=BotUser(user_id="u1", telegram_user_id="1", platform_user_id="1"),
    )
    with (
        patch(
            "apps.bots.common.handlers.inline.resolve_verified_user",
            AsyncMock(return_value=(VerifiedUserStatus.ok, verified)),
        ),
        patch(
            "apps.bots.common.handlers.inline.get_user_locale",
            AsyncMock(return_value="fa"),
        ),
        patch(
            "apps.bots.common.handlers.inline.CompletionClient.complete",
            AsyncMock(return_value="answer"),
        ),
    ):
        await handle_inline_query_event(event, _ctx(renderer))
    renderer.answer_inline_query.assert_awaited_once()


@pytest.mark.asyncio
async def test_deliver_md_result_sends_as_file_when_long() -> None:
    from apps.bots.common.delivery import FILE_THRESHOLD, deliver_md_result

    renderer = AsyncMock()
    long_text = "a" * (FILE_THRESHOLD + 1)
    await deliver_md_result(
        renderer,
        chat_id=1,
        message_id=2,
        result=long_text,
        content_type="document",
        user_id="u1",
        locale="fa",
    )
    assert renderer.send_document.await_count == 1


@pytest.mark.asyncio
async def test_handler_buy_product_callback() -> None:
    from apps.bots.common.handler import handle_callback_event

    renderer = FakeRenderer()
    event = CallbackEvent(
        chat_id=1,
        message_id=2,
        callback_id="cb3",
        data="buy:p1",
        sender=Sender(id="tg1"),
    )
    with (
        patch(
            "apps.bots.common.callbacks.billing.require_verified_callback",
            AsyncMock(return_value=("usso-1", _verified_user())),
        ),
        patch(
            "apps.bots.common.callbacks.billing.billing.purchase_product",
            AsyncMock(return_value="https://pay.test/1"),
        ),
    ):
        await handle_callback_event(event, _ctx(renderer))

    def keyboard_urls(item: tuple) -> list[str]:
        rows = getattr(item[-1], "rows", []) or []
        return [b.url for row in rows for b in row]

    assert any("https://pay.test/1" in keyboard_urls(item) for item in renderer.sent)


@pytest.mark.asyncio
async def test_handler_docx_file_added_to_chat() -> None:
    import io

    from docx import Document

    from apps.bots.common.document_parsers import parse_document
    from apps.bots.common.events import FileRef
    from apps.bots.common.handler import handle_message_event

    def minimal_docx(text: str) -> bytes:
        # A real OOXML package (content types, relationships, ...) --
        # python-docx's own Document() reader (used by the docx parser)
        # needs the full package structure, not just word/document.xml.
        document = Document()
        document.add_paragraph(text)
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    renderer = FakeRenderer()
    event = MessageEvent(
        chat_id=100,
        message_id=10,
        sender=Sender(id="user-1"),
        file=FileRef(file_id="f1", file_name="notes.docx"),
        content_type="document",
    )
    docx_bytes = minimal_docx("docx body")

    async def download(_event: MessageEvent) -> tuple[bytes, str]:
        return docx_bytes, "notes.docx"

    renderer.download_attached_file = download

    with (
        patch(
            "apps.bots.common.handlers.messages.require_verified_user",
            AsyncMock(return_value=("usso-1", _verified_user())),
        ),
        patch(
            "apps.bots.common.files.context.store_message",
            AsyncMock(),
        ) as store_mock,
    ):
        await handle_message_event(event, _ctx(renderer))

    # Two messages get stored for an uploaded docx with no caption/prompt:
    # the user's message (the extracted docx text) and, once the extracted
    # content is delivered back to the user, an assistant-role message
    # linking to the stored artifact (via context.store_artifact_message,
    # which calls store_message itself) so later replies can reference it.
    assert store_mock.await_count == 2
    user_call, artifact_call = store_mock.await_args_list
    assert user_call.kwargs["role"] == "user"
    assert user_call.kwargs["content"] == parse_document(docx_bytes, "docx")
    assert artifact_call.kwargs["role"] == "assistant"
    assert artifact_call.kwargs["artifact_id"]


@pytest.mark.asyncio
async def test_deliver_md_result_upload_failure_still_sends() -> None:
    from apps.bots.common.delivery import FILE_THRESHOLD, deliver_md_result

    renderer = AsyncMock()
    long_text = "x" * (FILE_THRESHOLD + 1)
    with patch(
        "apps.bots.common.delivery.MediaClient.upload_with_id",
        AsyncMock(side_effect=RuntimeError("upload failed")),
    ):
        await deliver_md_result(
            renderer,
            chat_id=1,
            message_id=2,
            result=long_text,
            content_type="document",
            user_id="u1",
            locale="fa",
        )
    renderer.send_document.assert_awaited_once()


@pytest.mark.asyncio
async def test_deliver_docx_first_result_sends_docx_and_caches_markdown() -> None:
    from apps.bots.common.delivery import deliver_docx_first_result

    renderer = AsyncMock()
    renderer.send_document.return_value = MagicMock(id=555)

    with (
        patch(
            "utils.clients.toolkit.convert_markdown_to_docx",
            AsyncMock(return_value=b"docxbytes"),
        ) as convert_mock,
        patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=("https://media.test/minutes.md", "file-md")),
        ),
    ):
        outcome = await deliver_docx_first_result(
            renderer,
            chat_id=1,
            message_id=2,
            result="# صورت جلسه\n**تصمیم**",
            content_type="promptic",
            user_id="u1",
            locale="fa",
            docx_title="صورت جلسه",
            artifact_id="artifact-docx",
        )

    convert_mock.assert_awaited_once_with("# صورت جلسه\n**تصمیم**", title="صورت جلسه")
    renderer.send_document.assert_awaited_once()
    _, kwargs = renderer.send_document.call_args
    assert kwargs["file_data"] == b"docxbytes"
    assert kwargs["file_name"].endswith(".docx")
    assert outcome.message_id == 555
    assert outcome.media_url == "https://media.test/minutes.md"
    assert outcome.media_file_id == "file-md"
    assert outcome.current_format == "docx"
    assert outcome.toolkit_artifact_id == "artifact-docx"


@pytest.mark.asyncio
async def test_deliver_docx_first_result_strips_original_extension_from_hint() -> None:
    """
    Regression: a file_name_hint with its own extension must not double up.

    A hint like "ai-olympiad.md" (from raw document ingest) previously
    ended up doubled onto the .docx one -- the old naive
    f"{base_name}.docx" concatenation only skipped appending when
    base_name already ended in ".docx", so any other original extension
    was left in place and ".docx" tacked on top, producing
    "ai-olympiad.md.docx" (a real user-reported bug)."""
    from apps.bots.common.delivery import deliver_docx_first_result

    renderer = AsyncMock()
    renderer.send_document.return_value = MagicMock(id=556)

    with (
        patch(
            "utils.clients.toolkit.convert_markdown_to_docx",
            AsyncMock(return_value=b"docxbytes"),
        ),
        patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=("https://media.test/x.md", "f1")),
        ),
    ):
        await deliver_docx_first_result(
            renderer,
            chat_id=1,
            message_id=2,
            result="محتوای سند",
            content_type="document",
            user_id="u1",
            locale="fa",
            file_name_hint="ai-olympiad.md",
        )

    _, kwargs = renderer.send_document.call_args
    assert kwargs["file_name"] == "ai-olympiad.docx"


@pytest.mark.asyncio
async def test_deliver_docx_first_result_falls_back_to_markdown_on_conversion_error() -> (
    None
):
    """
    Fall back to Markdown delivery when DOCX conversion fails.

    A toolkit hiccup must not swallow the result.
    """
    from apps.bots.common.delivery import deliver_docx_first_result

    renderer = AsyncMock()
    renderer.send_inline_text.return_value = MagicMock(id=777)

    with patch(
        "utils.clients.toolkit.convert_markdown_to_docx",
        AsyncMock(side_effect=RuntimeError("toolkit down")),
    ):
        await deliver_docx_first_result(
            renderer,
            chat_id=1,
            message_id=2,
            result="plain result text",
            content_type="promptic",
            user_id="u1",
            locale="fa",
        )

    renderer.send_document.assert_not_awaited()
    renderer.send_inline_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_deliver_docx_first_result_uses_pregenerated_docx_url() -> None:
    """
    A pre-generated docx_url (OCR's real AST-based DOCX) is used as-is.

    Must not be re-derived from the flattened Markdown -- that would be
    strictly lower fidelity than the original (tables, OMML formulas).
    """
    from apps.bots.common.delivery import deliver_docx_first_result

    renderer = AsyncMock()
    renderer.send_document.return_value = MagicMock(id=888)

    fetch_response = MagicMock()
    fetch_response.content = b"real-ocr-docx-bytes"
    fetch_response.raise_for_status.return_value = None
    fetch_client = AsyncMock()
    fetch_client.get = AsyncMock(return_value=fetch_response)
    fetch_client.__aenter__ = AsyncMock(return_value=fetch_client)
    fetch_client.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("httpx.AsyncClient", return_value=fetch_client),
        patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=("https://media.test/result.md", "file-md")),
        ),
        patch(
            "utils.clients.toolkit.convert_markdown_to_docx", AsyncMock()
        ) as convert_mock,
    ):
        sent_id = await deliver_docx_first_result(
            renderer,
            chat_id=1,
            message_id=2,
            result="# متن OCR",
            content_type="document",
            user_id="u1",
            locale="fa",
            docx_url="https://media.example.com/result.docx",
        )

    convert_mock.assert_not_awaited()
    fetch_client.get.assert_awaited_once_with("https://media.example.com/result.docx")
    renderer.send_document.assert_awaited_once()
    assert renderer.send_document.call_args.kwargs["file_data"] == b"real-ocr-docx-bytes"
    assert sent_id.message_id == 888
    assert sent_id.current_format == "docx"
    assert sent_id.docx_url == "https://media.example.com/result.docx"


@pytest.mark.asyncio
async def test_deliver_docx_first_result_falls_back_when_docx_url_fetch_fails() -> None:
    """A broken/expired docx_url falls back to fresh conversion, not failure."""
    from apps.bots.common.delivery import deliver_docx_first_result

    renderer = AsyncMock()
    renderer.send_document.return_value = MagicMock(id=999)

    fetch_client = AsyncMock()
    fetch_client.get = AsyncMock(side_effect=RuntimeError("expired link"))
    fetch_client.__aenter__ = AsyncMock(return_value=fetch_client)
    fetch_client.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("httpx.AsyncClient", return_value=fetch_client),
        patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=("https://media.test/result.md", "file-md")),
        ),
        patch(
            "utils.clients.toolkit.convert_markdown_to_docx",
            AsyncMock(return_value=b"converted-bytes"),
        ) as convert_mock,
    ):
        sent_id = await deliver_docx_first_result(
            renderer,
            chat_id=1,
            message_id=2,
            result="# متن OCR",
            content_type="document",
            user_id="u1",
            locale="fa",
            docx_url="https://media.example.com/expired.docx",
            docx_title="نتیجه",
        )

    convert_mock.assert_awaited_once_with("# متن OCR", title="نتیجه")
    assert renderer.send_document.call_args.kwargs["file_data"] == b"converted-bytes"
    assert sent_id.message_id == 999


@pytest.mark.asyncio
async def test_handler_multi_link_webpages_only() -> None:
    renderer = FakeRenderer()
    event = MessageEvent(
        chat_id=100,
        message_id=10,
        text="check https://example.com/a and https://example.com/b",
        sender=Sender(id="user-1"),
    )
    with (
        patch(
            "apps.bots.common.handlers.messages.require_verified_user",
            AsyncMock(return_value=("usso-1", _verified_user())),
        ),
        patch(
            "apps.bots.common.urls.media_flow.submit_url",
            AsyncMock(side_effect=["wp-a", "wp-b"]),
        ) as submit_url,
    ):
        await handle_message_event(event, _ctx(renderer))
    assert submit_url.await_count == 2
