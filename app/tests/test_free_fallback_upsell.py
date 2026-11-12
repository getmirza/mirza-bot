"""Grace-tier upsell: notice banner and top-up CTA on delivered results."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.ai.schemas import TaskWebhookPayload
from apps.bots.common import keyboards as kb
from apps.bots.common.delivery import deliver_docx_first_result, deliver_result
from utils.i18n import text

# Conversational copy since 36eaf4c (2026-10-27, owner's bot copy rewrite).
NOTICE = (
    "این نتیجه با مدل پایه و رایگان آماده شده، چون اعتبارت برای مسیر اصلی "
    "کافی نبود. برای استفاده از مسیر اصلی می\u200cتونی حسابت رو شارژ کنی."
)
CTA = "💳 افزایش اعتبار و پرداخت"


def _renderer() -> SimpleNamespace:
    sent = SimpleNamespace(id=7)
    return SimpleNamespace(
        platform="telegram",
        send_inline_text=AsyncMock(return_value=sent),
        send_text=AsyncMock(return_value=sent),
        send_document=AsyncMock(return_value=sent),
        delete_message=AsyncMock(),
    )


def _cta_buttons(keyboard: kb.InlineKeyboard | None) -> list:
    if keyboard is None:
        return []
    return [b for row in keyboard.rows for b in row if b.label == CTA]


async def _deliver(renderer, **kwargs):
    with (
        patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=("http://m/x.md", "fid")),
        ),
        patch(
            "apps.bots.common.titles.suggest_result_title",
            AsyncMock(return_value="title"),
        ),
    ):
        return await deliver_result(
            renderer,
            chat_id=1,
            message_id=2,
            content_type="document",
            user_id="u1",
            **kwargs,
        )


def test_notice_text_matches_spec() -> None:
    assert text("messages.free_fallback_notice", locale="fa") == NOTICE
    assert text("buttons.free_fallback_topup", locale="fa") == CTA


def test_with_topup_cta_appends_row_and_keeps_existing() -> None:
    base = kb.md_result_keyboard("document")
    out = kb.with_topup_cta(base)
    assert len(out.rows) == len(base.rows) + 1
    assert out.rows[-1][0].label == CTA
    assert out.rows[-1][0].callback_data == "menu:purchase"
    assert kb.with_topup_cta(None).rows[0][0].label == CTA


async def test_short_text_gets_notice_and_cta() -> None:
    renderer = _renderer()
    await _deliver(renderer, result="hello", free_fallback=True)
    _, body, keyboard = renderer.send_inline_text.call_args.args[:3]
    assert body.endswith(NOTICE)
    assert _cta_buttons(keyboard)


async def test_short_text_without_actions_still_has_cta() -> None:
    renderer = _renderer()
    await _deliver(renderer, result="hello", free_fallback=True, include_actions=False)
    # CTA forces the inline-keyboard send path.
    _, body, keyboard = renderer.send_inline_text.call_args.args[:3]
    assert body.endswith(NOTICE)
    assert len(keyboard.rows) == 1
    renderer.send_text.assert_not_called()


async def test_paid_result_has_no_notice_or_cta() -> None:
    renderer = _renderer()
    await _deliver(renderer, result="hello")
    _, body, keyboard = renderer.send_inline_text.call_args.args[:3]
    assert NOTICE not in body
    assert not _cta_buttons(keyboard)

    renderer = _renderer()
    await _deliver(renderer, result="hello", include_actions=False)
    assert NOTICE not in renderer.send_text.call_args.args[1]
    renderer.send_inline_text.assert_not_called()


async def test_long_result_file_caption_has_notice_and_cta() -> None:
    renderer = _renderer()
    await _deliver(renderer, result="x" * 5000, free_fallback=True)
    kwargs = renderer.send_document.call_args.kwargs
    assert kwargs["caption"].endswith(NOTICE)
    assert _cta_buttons(kwargs["inline_keyboard"])


async def test_notice_pushing_text_over_limit_switches_to_file() -> None:
    renderer = _renderer()
    await _deliver(renderer, result="x" * 4050, free_fallback=True)
    renderer.send_document.assert_called_once()
    renderer.send_inline_text.assert_not_called()


async def test_docx_first_caption_and_cta() -> None:
    renderer = _renderer()
    with (
        patch(
            "utils.clients.toolkit.convert_markdown_to_docx",
            AsyncMock(return_value=b"docx"),
        ),
        patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=("u", "f")),
        ),
    ):
        await deliver_docx_first_result(
            renderer,
            chat_id=1,
            message_id=2,
            result="r",
            content_type="promptic",
            user_id="u1",
            free_fallback=True,
        )
    kwargs = renderer.send_document.call_args.kwargs
    assert kwargs["caption"].endswith(NOTICE)
    assert _cta_buttons(kwargs["inline_keyboard"])


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, False),
        ({"is_free_fallback": True}, True),
        ({"fallback_tier": "grace"}, True),
        ({"fallback_notice": "n"}, True),
        ({"fallback_tier": "paid"}, False),
    ],
)
def test_payload_detects_grace_tier(fields: dict, expected: bool) -> None:
    payload = TaskWebhookPayload(uid="t", **fields)
    assert payload.ran_on_free_fallback is expected


async def test_webhook_delivery_passes_flag_to_renderer() -> None:
    from apps.ai.routes import _deliver_completed_content

    payload = TaskWebhookPayload(
        uid="t", task_status="completed", is_free_fallback=True
    )
    with patch(
        "apps.ai.routes.deliver_md_result",
        AsyncMock(return_value=SimpleNamespace(message_id=None)),
    ) as deliver, patch("apps.ai.pending_tasks.remove", AsyncMock()):
        await _deliver_completed_content(
            payload=payload,
            content_type="voice",
            meta={},
            renderer=_renderer(),
            chat_id=1,
            response_message_id=2,
            result="r",
            artifact_content="r",
            user_id=None,
            locale="fa",
            user_prompt="",
        )
    assert deliver.call_args.kwargs["free_fallback"] is True


# --- chat completions marker --------------------------------------------------


def _chat_response(
    *, headers: dict | None = None, extra: dict | None = None
) -> httpx.Response:
    body = {"choices": [{"message": {"content": "سلام"}}], **(extra or {})}
    return httpx.Response(
        200,
        json=body,
        headers=headers or {},
        request=httpx.Request("POST", "http://t/openai/v1/chat/completions"),
    )


async def _complete(resp: httpx.Response):
    from contextlib import asynccontextmanager

    from apps.ai.clients import CompletionClient

    client = SimpleNamespace(post=AsyncMock(return_value=resp))

    @asynccontextmanager
    async def _toolkit(*_a: object, **_k: object):
        yield client

    with patch("apps.ai.clients.toolkit_client", _toolkit):
        return await CompletionClient.complete([{"role": "user", "content": "hi"}])


@pytest.mark.parametrize(
    ("headers", "extra", "expected"),
    [
        ({}, {}, False),
        ({"X-Mirza-Fallback-Tier": "grace"}, {}, True),
        ({"X-Mirza-Free-Fallback": "true"}, {}, True),
        ({}, {"is_free_fallback": True}, True),
        ({}, {"fallback_tier": "grace"}, True),
        ({}, {"fallback_notice": "n"}, True),
    ],
)
async def test_completion_reply_carries_grace_marker(
    headers: dict, extra: dict, expected: bool
) -> None:
    reply = await _complete(_chat_response(headers=headers, extra=extra))
    assert reply == "سلام"
    assert reply.free_fallback is expected


async def test_chat_handler_appends_notice_and_cta() -> None:
    from apps.ai.clients import ChatReply
    from apps.bots.common.events import MessageEvent
    from apps.bots.common.handlers import messages as handler

    renderer = _renderer()
    event = MessageEvent(chat_id=1, message_id=2, text="hi")
    ctx = SimpleNamespace(renderer=renderer, bot_name="b", bot_username=None)
    with (
        patch.object(
            handler.context,
            "chat_completion",
            AsyncMock(return_value=ChatReply("answer", free_fallback=True)),
        ),
        patch.object(handler.context, "store_message", AsyncMock()) as store,
    ):
        await handler._handle_chat_text(
            event, ctx, usso_uid="u1", locale="fa", text_value="hi"
        )
    _, body, keyboard = renderer.send_inline_text.call_args.args[:3]
    assert body == "answer" + "\n\n" + NOTICE
    assert _cta_buttons(keyboard)
    # The stored assistant turn must stay free of the banner.
    assert store.call_args_list[-1].kwargs["content"] == "answer"


# --- poller keeps the markers on both paths -------------------------------------


async def test_poll_completed_path_keeps_markers() -> None:
    from apps.ai import task_poller

    data = {
        "result": "r",
        "is_free_fallback": True,
        "fallback_tier": "grace",
        "fallback_state": "completed",
        "fallback_notice": "n",
    }
    with (
        patch("apps.ai.routes._deliver_result", AsyncMock()) as deliver,
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
    ):
        await task_poller._handle_poll_completed(
            {"task_uid": "t", "meta_data": {}}, data, "OCR", "document"
        )
    assert deliver.call_args.args[0].ran_on_free_fallback is True


async def test_result_fetch_path_keeps_markers() -> None:
    from contextlib import asynccontextmanager

    from apps.ai import task_poller

    status = MagicMock()
    status.json.return_value = {"is_free_fallback": True, "fallback_tier": "grace"}
    client = SimpleNamespace(get=AsyncMock(return_value=status))

    @asynccontextmanager
    async def _toolkit(*_a: object, **_k: object):
        yield client

    task = {"task_uid": "t", "task_type": "ocr", "meta_data": {}}
    with (
        patch("utils.clients.toolkit.toolkit_client", _toolkit),
        patch("apps.ai.clients.OCRClient.get_result", AsyncMock(return_value="r")),
        patch("apps.ai.routes._deliver_result", AsyncMock()) as deliver,
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
    ):
        await task_poller._handle_completed_task(task)
    payload = deliver.call_args.args[0]
    assert payload.ran_on_free_fallback is True
    assert payload.fallback_tier == "grace"


async def test_result_fetch_path_survives_missing_status() -> None:
    from apps.ai import task_poller

    with patch(
        "utils.clients.toolkit.toolkit_client", side_effect=RuntimeError("down")
    ):
        fields = await task_poller._fetch_fallback_fields(
            {"task_uid": "t", "task_type": "ocr"}
        )
    assert fields["is_free_fallback"] is False
