from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from server.config import Settings

from apps.bots.common.caption_classify import classify_attachment_caption
from apps.bots.common.events import FileRef, MessageEvent, Sender
from apps.bots.common.files import handle_file_event


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caption",
    [
        "این فایل را خلاصه کن",
        "موضوع این PDF چیست؟",
        "Please translate the attached document",
        "What is discussed in this recording?",
    ],
)
async def test_instruction_heuristics(caption: str) -> None:
    with patch(
        "apps.bots.common.caption_classify.CompletionClient.complete", AsyncMock()
    ) as complete:
        result = await classify_attachment_caption(caption, user_id="user-1")

    assert result.kind == "instruction"
    assert result.source == "heuristic"
    complete.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caption",
    [
        "کلاس درس فیزیک",
        "جلسه پنجم اقتصاد کلان",
        "موضوع: معماری نرم‌افزار",
        "Lecture 4 - Linear Algebra",
        "Notes: office hours",
        "1405/05/20",
        (
            "تا پایان آیه 9 سوره اعراف در تفسیر عرائس\n\n"
            "سخنران: مهدی اصفهانی\n"
            "https://www.instagram.com/dr.mahdi.esfahani?r=nametag"
        ),
    ],
)
async def test_metadata_heuristics(caption: str) -> None:
    with patch(
        "apps.bots.common.caption_classify.CompletionClient.complete", AsyncMock()
    ) as complete:
        result = await classify_attachment_caption(caption)

    assert result.kind == "metadata"
    assert result.source == "heuristic"
    complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_url_query_question_mark_is_not_instruction() -> None:
    """Instagram/share URLs contain ``?`` and must not force instruction."""
    from apps.bots.common.caption_classify import _heuristic_kind

    assert _heuristic_kind("https://example.com/x?r=nametag") is None
    assert (
        _heuristic_kind(
            "سخنران: علی\nhttps://www.instagram.com/x?r=nametag"
        )
        == "metadata"
    )


@pytest.mark.asyncio
async def test_ambiguous_caption_uses_llm_and_parses_json() -> None:
    complete = AsyncMock(
        return_value='```json\n{"kind":"instruction"}\n```'
    )
    with patch(
        "apps.bots.common.caption_classify.CompletionClient.complete", complete
    ):
        result = await classify_attachment_caption(
            "This caption contains a detailed description of the attached quarterly recording",
            user_id="user-1",
            workspace_id="workspace-1",
        )

    assert result.kind == "instruction"
    assert result.source == "llm"
    assert complete.await_args.kwargs == {
        "model": Settings.caption_classifier_model,
        "user_id": "user-1",
        "workspace_id": "workspace-1",
        "audit_source": "caption_classify",
    }


@pytest.mark.asyncio
async def test_llm_failure_defaults_to_metadata() -> None:
    with patch(
        "apps.bots.common.caption_classify.CompletionClient.complete",
        AsyncMock(side_effect=RuntimeError("classifier unavailable")),
    ):
        result = await classify_attachment_caption(
            "This is a longer ambiguous caption attached to the recording for later",
            user_id="user-1",
        )

    assert result.kind == "metadata"
    assert result.source == "fallback"


@pytest.mark.asyncio
async def test_handle_file_event_threads_metadata_without_user_prompt() -> None:
    renderer = AsyncMock()
    renderer.download_attached_file.return_value = (b"pdf", "lecture.pdf")
    ctx = SimpleNamespace(renderer=renderer, bot_name="test-bot")
    event = MessageEvent(
        platform="telegram",
        chat_id=10,
        message_id=20,
        sender=Sender(id="sender-1"),
        content_type="document",
        file=FileRef(file_id="file-1", file_name="lecture.pdf"),
    )
    submit = AsyncMock(return_value="task-1")

    with patch("apps.bots.common.files.media_flow.submit_file_bytes", submit):
        await handle_file_event(
            event=event,
            ctx=ctx,
            user_id="user-1",
            locale="fa",
            response_message_id=21,
            caption_metadata="کلاس درس فیزیک",
            workspace_id="workspace-1",
        )

    assert submit.await_args.kwargs["user_prompt"] is None
    assert submit.await_args.kwargs["caption_metadata"] == "کلاس درس فیزیک"


def test_parse_llm_kind_from_bare_kind_string() -> None:
    from apps.bots.common.caption_classify import _parse_llm_kind

    assert _parse_llm_kind('noise "kind": "metadata"') == "metadata"


def test_parse_llm_kind_rejects_invalid_payload() -> None:
    from apps.bots.common.caption_classify import _parse_llm_kind

    with pytest.raises(ValueError, match="invalid JSON"):
        _parse_llm_kind("not json and no kind")
    with pytest.raises(ValueError, match="invalid kind"):
        _parse_llm_kind('{"kind":"other"}')
