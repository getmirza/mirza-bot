"""Audio-as-document routing: Telegram/Bale normalize to audio; safety net."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common import media_flow
from apps.bots.common.attachment_kind import classify_document_kind
from apps.bots.common.events import MessageEvent, Sender


def test_classify_document_kind_audio_mime() -> None:
    assert classify_document_kind("audio/ogg", "voice.bin") == "audio"
    assert classify_document_kind("audio/mpeg", "") == "audio"


def test_classify_document_kind_audio_extension() -> None:
    assert classify_document_kind("", "owner_voice.ogg") == "audio"
    assert classify_document_kind("application/octet-stream", "song.mp3") == "audio"
    assert classify_document_kind("", "track.m4a") == "audio"


def test_classify_document_kind_video() -> None:
    assert classify_document_kind("video/mp4", "clip.bin") == "video"
    assert classify_document_kind("", "movie.mp4") == "video"


def test_classify_document_kind_plain_document() -> None:
    assert classify_document_kind("application/pdf", "notes.pdf") == "document"
    assert classify_document_kind("", "notes.docx") == "document"


def test_telegram_document_ogg_routes_to_audio() -> None:
    from apps.bots.telegram.normalizer import normalize_kurigram_message

    message = SimpleNamespace(
        chat=SimpleNamespace(id=1, type="private"),
        id=1,
        text=None,
        caption=None,
        from_user=SimpleNamespace(id=2, is_bot=False),
        reply_to_message=None,
        document=SimpleNamespace(
            file_id="d1",
            file_name="owner_voice.ogg",
            mime_type="audio/ogg",
            file_size=100,
        ),
        photo=None,
        voice=None,
        audio=None,
        video=None,
        video_note=None,
        sticker=None,
    )
    event = normalize_kurigram_message(message, "tg_bot")
    assert event.content_type == "audio"
    assert event.file is not None
    assert event.file.mime_type == "audio/ogg"


def test_telegram_document_audio_mime_with_other_name_routes_to_audio() -> None:
    from apps.bots.telegram.normalizer import normalize_kurigram_message

    message = SimpleNamespace(
        chat=SimpleNamespace(id=1, type="private"),
        id=1,
        text=None,
        caption=None,
        from_user=SimpleNamespace(id=2, is_bot=False),
        reply_to_message=None,
        document=SimpleNamespace(
            file_id="d2",
            file_name="recording.bin",
            mime_type="audio/mpeg",
            file_size=100,
        ),
        photo=None,
        voice=None,
        audio=None,
        video=None,
        video_note=None,
        sticker=None,
    )
    event = normalize_kurigram_message(message, "tg_bot")
    assert event.content_type == "audio"


def test_telegram_document_pdf_stays_document() -> None:
    from apps.bots.telegram.normalizer import normalize_kurigram_message

    message = SimpleNamespace(
        chat=SimpleNamespace(id=1, type="private"),
        id=1,
        text=None,
        caption=None,
        from_user=SimpleNamespace(id=2, is_bot=False),
        reply_to_message=None,
        document=SimpleNamespace(
            file_id="d3",
            file_name="notes.pdf",
            mime_type="application/pdf",
            file_size=100,
        ),
        photo=None,
        voice=None,
        audio=None,
        video=None,
        video_note=None,
        sticker=None,
    )
    event = normalize_kurigram_message(message, "tg_bot")
    assert event.content_type == "document"


@pytest.mark.asyncio
async def test_submit_file_bytes_document_ogg_routes_to_transcribe() -> None:
    event = MessageEvent(chat_id=1, message_id=2, sender=Sender(id=3))
    with (
        patch(
            "apps.bots.common.media_flow.upload_bytes",
            AsyncMock(return_value="https://media/owner_voice.ogg"),
        ),
        patch(
            "apps.bots.common.media_flow.submit_transcribe_url",
            AsyncMock(return_value="tr-1"),
        ) as transcribe,
        patch(
            "apps.bots.common.media_flow.submit_ocr_url",
            AsyncMock(return_value=None),
        ) as ocr,
        patch("apps.ai.pending_tasks.add", AsyncMock()),
    ):
        uid = await media_flow.submit_file_bytes(
            event=event,
            bot_name="bot",
            file_bytes=b"audio",
            file_name="owner_voice.ogg",
            response_message_id=2,
            content_type="document",
            user_id="u1",
        )

    assert uid == "tr-1"
    transcribe.assert_awaited_once()
    ocr.assert_not_awaited()
    meta = transcribe.await_args.args[2]
    assert meta["content_type"] == "audio"


@pytest.mark.asyncio
async def test_submit_file_bytes_document_pdf_stays_ocr() -> None:
    event = MessageEvent(chat_id=1, message_id=2, sender=Sender(id=3))
    with (
        patch(
            "apps.bots.common.media_flow.upload_bytes",
            AsyncMock(return_value="https://media/notes.pdf"),
        ),
        patch(
            "apps.bots.common.media_flow.submit_transcribe_url",
            AsyncMock(return_value=None),
        ) as transcribe,
        patch(
            "apps.bots.common.media_flow.submit_ocr_url",
            AsyncMock(return_value="ocr-1"),
        ) as ocr,
        patch("apps.ai.pending_tasks.add", AsyncMock()),
    ):
        uid = await media_flow.submit_file_bytes(
            event=event,
            bot_name="bot",
            file_bytes=b"pdf",
            file_name="notes.pdf",
            response_message_id=2,
            content_type="document",
            user_id="u1",
        )

    assert uid == "ocr-1"
    ocr.assert_awaited_once()
    transcribe.assert_not_awaited()
