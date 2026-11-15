"""
Word-first OCR Convert must still yield the original Markdown hub.

After a long OCR result is delivered as Word, Convert → Markdown must send
the source Artifact Markdown (never a UTF-8 decode of the DOCX), and
Convert → PDF must convert that same Markdown. The Convert menu must keep
the Markdown button visible on a Word message even when Artifact metadata
is missing.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common.events import CallbackEvent, FileRef, PlatformCapabilities, Sender
from apps.bots.common.handler_context import BotRuntimeContext


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _callback(
    data: str,
    *,
    file: FileRef | None = None,
    message_text: str | None = None,
) -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        callback_id="cb1",
        data=data,
        sender=Sender(id=9),
        metadata={},
        file=file,
        message_text=message_text,
    )


def _keyboard_callbacks(keyboard: object) -> set[str]:
    return {
        item.callback_data
        for row in keyboard.rows
        for item in row
        if item.callback_data
    }


class TestConvertMenuOnWordFirst:
    @pytest.mark.asyncio
    async def test_missing_metadata_keeps_markdown_and_pdf_on_docx_attachment(
        self,
    ) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        event = _callback(
            "convert:menu:document",
            file=FileRef(file_id="f-docx", file_name="scan.docx"),
        )
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={}),
            ),
            patch(
                "apps.bots.common.callbacks.convert._ensure_viewer_media_url",
                AsyncMock(return_value=(None, None)),
            ),
            patch(
                "apps.bots.common.context.patch_result_delivery_metadata",
                AsyncMock(),
            ),
        ):
            assert await handle_convert_callback(
                "convert:menu:document", event, _ctx(renderer), "fa", "u1"
            )

        keyboard = renderer.edit_message.await_args.kwargs["inline_keyboard"]
        callbacks = _keyboard_callbacks(keyboard)
        assert "convert:markdown" in callbacks
        assert "convert:pdf" in callbacks
        assert "convert:docx" not in callbacks

    @pytest.mark.asyncio
    async def test_missing_metadata_without_file_does_not_hide_markdown(
        self,
    ) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={}),
            ),
            patch(
                "apps.bots.common.callbacks.convert._ensure_viewer_media_url",
                AsyncMock(return_value=(None, None)),
            ),
            patch(
                "apps.bots.common.context.patch_result_delivery_metadata",
                AsyncMock(),
            ),
        ):
            assert await handle_convert_callback(
                "convert:menu:document",
                _callback("convert:menu:document"),
                _ctx(renderer),
                "fa",
                "u1",
            )

        keyboard = renderer.edit_message.await_args.kwargs["inline_keyboard"]
        assert "convert:markdown" in _keyboard_callbacks(keyboard)
        assert "convert:pdf" in _keyboard_callbacks(keyboard)


class TestConvertMarkdownFromWordMessage:
    @pytest.mark.asyncio
    async def test_sends_cached_source_markdown_not_docx_bytes(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        get_content = AsyncMock(return_value="PK\x03garbage")
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(
                    return_value={
                        "artifact_id": "artifact-ocr",
                        "current_format": "docx",
                        "file_name_hint": "report.pdf",
                    }
                ),
            ),
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(
                    return_value=SimpleNamespace(
                        content="# Original OCR\n\nBody",
                        meta_data={},
                    )
                ),
            ),
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                get_content,
            ),
        ):
            assert await handle_convert_callback(
                "convert:markdown",
                _callback(
                    "convert:markdown",
                    file=FileRef(file_id="f-docx", file_name="scan.docx"),
                ),
                _ctx(renderer),
                "fa",
                "u1",
            )

        get_content.assert_not_awaited()
        renderer.send_document.assert_awaited_once()
        sent = renderer.send_document.await_args
        assert sent.kwargs["file_data"] == b"# Original OCR\n\nBody"
        assert sent.kwargs["file_name"] == "report.md"

    @pytest.mark.asyncio
    async def test_downloads_toolkit_markdown_when_local_artifact_misses(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={"artifact_id": "artifact-ocr"}),
            ),
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=None),
            ),
            patch(
                "utils.clients.toolkit.download_markdown_artifact",
                AsyncMock(return_value="# From toolkit artifact"),
            ) as download,
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                AsyncMock(),
            ) as get_content,
        ):
            assert await handle_convert_callback(
                "convert:markdown",
                _callback("convert:markdown"),
                _ctx(renderer),
                "fa",
                "u1",
            )

        download.assert_awaited_once_with("artifact-ocr")
        get_content.assert_not_awaited()
        assert (
            renderer.send_document.await_args.kwargs["file_data"]
            == b"# From toolkit artifact"
        )

    @pytest.mark.asyncio
    async def test_uses_local_artifact_before_toolkit_fallback(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        local = SimpleNamespace(
            content="# Local hub markdown",
            meta_data={"toolkit_artifact_id": "artifact-ocr"},
        )
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={}),
            ),
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=local),
            ),
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                AsyncMock(),
            ) as get_content,
        ):
            assert await handle_convert_callback(
                "convert:markdown",
                _callback("convert:markdown"),
                _ctx(renderer),
                "fa",
                "u1",
            )

        get_content.assert_not_awaited()
        assert (
            renderer.send_document.await_args.kwargs["file_data"]
            == b"# Local hub markdown"
        )


class TestConvertPdfFromWordMessage:
    @pytest.mark.asyncio
    async def test_pdf_uses_toolkit_artifact_id_without_decoding_docx(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        get_content = AsyncMock()
        convert = AsyncMock(return_value=b"%PDF-1.4")
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(
                    return_value={
                        "artifact_id": "artifact-ocr",
                        "current_format": "docx",
                        "file_name_hint": "report.pdf",
                    }
                ),
            ),
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(
                    return_value=SimpleNamespace(
                        content="# Original OCR",
                        meta_data={},
                    )
                ),
            ),
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                get_content,
            ),
            patch(
                "utils.clients.toolkit.convert_markdown_to_format",
                convert,
            ),
        ):
            assert await handle_convert_callback(
                "convert:pdf",
                _callback(
                    "convert:pdf",
                    file=FileRef(file_id="f-docx", file_name="scan.docx"),
                ),
                _ctx(renderer),
                "fa",
                "u1",
            )

        get_content.assert_not_awaited()
        convert.assert_awaited_once_with(
            "# Original OCR",
            "pdf",
            title="report.pdf",
            artifact_id="artifact-ocr",
            user_id="u1",
        )
        assert renderer.send_document.await_args.kwargs["file_data"].startswith(b"%PDF")

    @pytest.mark.asyncio
    async def test_pdf_converts_local_markdown_when_toolkit_id_missing(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        local = SimpleNamespace(content="# Hub", meta_data={})
        convert = AsyncMock(return_value=b"%PDF-local")
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={}),
            ),
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=local),
            ),
            patch(
                "utils.clients.toolkit.convert_markdown_to_format",
                convert,
            ),
        ):
            assert await handle_convert_callback(
                "convert:pdf",
                _callback("convert:pdf"),
                _ctx(renderer),
                "fa",
                "u1",
            )

        convert.assert_awaited_once_with(
            "# Hub", "pdf", title="Hub", artifact_id=None, user_id="u1"
        )


class TestGetContentSkipsBinary:
    @pytest.mark.asyncio
    async def test_does_not_utf8_decode_attached_docx(self) -> None:
        from apps.bots.common.callbacks.content import get_content

        class Renderer:
            async def download_attached_file(self, event):
                return b"PK\x03\x04binary-docx", "scan.docx"

            async def download_document(self, chat_id, message_id):
                return b"PK\x03\x04also-docx"

        event = _callback(
            "convert:markdown",
            file=FileRef(file_id="f-docx", file_name="scan.docx"),
            message_text="caption",
        )
        with patch(
            "apps.bots.common.context.get_artifact_by_platform_message",
            AsyncMock(return_value=None),
        ):
            content = await get_content(event, _ctx(Renderer()))

        # Neither the docx bytes nor the callback caption become content:
        # without a stored artifact nothing is processed again (aea7310).
        assert content == ""


class TestTelegramCallbackCarriesDocumentFile:
    def test_normalize_callback_sets_file_from_message_document(self) -> None:
        from apps.bots.telegram.normalizer import normalize_telethon_callback

        document = SimpleNamespace(
            file_id="tg-file",
            file_name="scan.docx",
            mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            file_size=12,
        )
        msg = SimpleNamespace(
            id=2,
            text="نتیجه سند",
            caption=None,
            chat=SimpleNamespace(id=1),
            document=document,
            voice=None,
            audio=None,
            video=None,
            video_note=None,
            photo=None,
            sticker=None,
        )
        event = SimpleNamespace(
            id="q1",
            data="convert:menu:document",
            from_user=SimpleNamespace(id=5),
            message=msg,
        )
        cb = normalize_telethon_callback(event, "bot")
        assert cb.file is not None
        assert cb.file.file_name == "scan.docx"
        assert cb.file.file_id == "tg-file"


class TestStoreToolkitArtifactId:
    @pytest.mark.asyncio
    async def test_completed_delivery_stores_toolkit_artifact_id(self) -> None:
        from apps.ai.routes import _store_completed_delivery

        with patch(
            "apps.bots.common.context.store_artifact_message",
            AsyncMock(return_value=(MagicMock(), MagicMock())),
        ) as store:
            await _store_completed_delivery(
                meta={"platform": "telegram", "workspace_id": "ws"},
                chat_id="1",
                delivered_message_id="2",
                result="# md",
                user_id="u1",
                content_type="document",
                toolkit_artifact_id="artifact-ocr",
            )

        assert store.await_args.kwargs["meta_data"]["toolkit_artifact_id"] == (
            "artifact-ocr"
        )


class TestConvertHelpersCoverage:
    def test_format_from_attachment_variants(self) -> None:
        from apps.bots.common.callbacks.convert import (
            _format_from_attachment,
            _resolve_current_format,
        )

        assert _format_from_attachment(_callback("convert:menu")) is None
        assert (
            _format_from_attachment(
                _callback("x", file=FileRef(file_id="1", file_name="a.pdf"))
            )
            == "pdf"
        )
        assert (
            _format_from_attachment(
                _callback("x", file=FileRef(file_id="1", file_name="a.md"))
            )
            == "md"
        )
        assert (
            _format_from_attachment(
                _callback("x", file=FileRef(file_id="1", file_name="a.bin"))
            )
            is None
        )
        assert (
            _resolve_current_format(_callback("x"), {"current_format": "docx"})
            == "docx"
        )

    def test_looks_like_decoded_binary_replacement_char(self) -> None:
        from apps.bots.common.callbacks.content import looks_like_decoded_binary

        assert looks_like_decoded_binary("%PDF-1.4")
        assert looks_like_decoded_binary("abc\ufffddef")
        assert not looks_like_decoded_binary("# heading")

    @pytest.mark.asyncio
    async def test_local_artifact_skips_without_user_and_swallows_errors(
        self,
    ) -> None:
        from apps.bots.common.callbacks.convert import _local_artifact_markdown

        empty_user = await _local_artifact_markdown(_callback("x"), None)
        assert empty_user == ("", None)
        with patch(
            "apps.bots.common.context.get_artifact_by_platform_message",
            AsyncMock(side_effect=RuntimeError("mongo down")),
        ):
            assert await _local_artifact_markdown(_callback("x"), "u1") == ("", None)

    @pytest.mark.asyncio
    async def test_ensure_viewer_without_user_id(self) -> None:
        from apps.bots.common.callbacks.convert import _ensure_viewer_media_url

        media_url, file_id = await _ensure_viewer_media_url(
            _callback("convert:menu"),
            _ctx(AsyncMock()),
            {},
            None,
        )
        assert media_url is None
        assert file_id is None

    @pytest.mark.asyncio
    async def test_ensure_viewer_save_metadata_failure_still_returns_url(
        self,
    ) -> None:
        from apps.bots.common.callbacks.convert import _ensure_viewer_media_url

        with (
            patch(
                "apps.bots.common.callbacks.convert._get_source_markdown",
                AsyncMock(return_value=("# md", "artifact-1")),
            ),
            patch(
                "apps.bots.common.callbacks.convert.MediaClient.upload_with_id",
                AsyncMock(return_value=("https://media.uln.me/f/1/result.md", "fid")),
            ),
            patch(
                "apps.bots.common.context.patch_result_delivery_metadata",
                AsyncMock(side_effect=RuntimeError("mongo")),
            ),
        ):
            media_url, file_id = await _ensure_viewer_media_url(
                _callback("convert:menu"),
                _ctx(AsyncMock()),
                {},
                "u1",
            )
        assert media_url == "https://media.uln.me/f/1/result.md"
        assert file_id == "fid"

    @pytest.mark.asyncio
    async def test_convert_menu_viewer_error_still_shows_keyboard(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={"current_format": "docx"}),
            ),
            patch(
                "apps.bots.common.callbacks.convert._ensure_viewer_media_url",
                AsyncMock(side_effect=RuntimeError("viewer")),
            ),
            patch(
                "apps.bots.common.context.patch_result_delivery_metadata",
                AsyncMock(),
            ),
        ):
            assert await handle_convert_callback(
                "convert:menu:document",
                _callback("convert:menu:document"),
                _ctx(renderer),
                "fa",
                "u1",
            )
        renderer.edit_message.assert_awaited()

    @pytest.mark.asyncio
    async def test_convert_pdf_and_docx_report_toolkit_errors(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={"artifact_id": "a1"}),
            ),
            patch(
                "apps.bots.common.callbacks.convert._get_source_markdown",
                AsyncMock(return_value=("# md", "a1")),
            ),
            patch(
                "utils.clients.toolkit.convert_markdown_to_format",
                AsyncMock(side_effect=RuntimeError("boom")),
            ),
        ):
            assert await handle_convert_callback(
                "convert:pdf", _callback("convert:pdf"), _ctx(renderer), "fa", "u1"
            )
            assert await handle_convert_callback(
                "convert:docx", _callback("convert:docx"), _ctx(renderer), "fa", "u1"
            )
        assert renderer.answer_callback.await_count >= 2

    def test_viewer_media_url_rejects_rfs_and_signed_s3(self) -> None:
        from apps.bots.common.callbacks.convert import _viewer_media_url

        assert _viewer_media_url("https://rfs.example/x", None) is None
        assert (
            _viewer_media_url(
                "https://bucket.s3.amazonaws.com/x?AWSAccessKeyId=abc", None
            )
            is None
        )


@pytest.mark.asyncio
async def test_convert_markdown_uses_usso_uid_not_telegram_id() -> None:
    """Convert must look up Mongo artifacts with USSO uid, not messenger id."""
    from apps.bots.common.callbacks.dispatcher import handle_callback_event
    from apps.bots.common.models import BotUser

    renderer = AsyncMock()
    event = _callback("convert:markdown")
    event.sender = Sender(id=47719525)
    artifact = SimpleNamespace(
        content="# OCR markdown\n",
        meta_data={"toolkit_artifact_id": "artifact-ocr"},
        media_url=None,
        original_name="scan.pdf",
        source_type="document",
        user_id="usso-user",
        workspace_id="usso-user",
    )
    with (
        patch(
            "apps.bots.common.callbacks.dispatcher.require_verified_callback",
            AsyncMock(
                return_value=(
                    "usso-user",
                    BotUser(user_id="usso-user", telegram_workspace_id="usso-user"),
                )
            ),
        ),
        patch(
            "apps.bots.common.callbacks.dispatcher.settings.get_user_locale",
            AsyncMock(return_value="fa"),
        ),
        patch(
            "apps.bots.common.context.get_artifact_by_platform_message",
            AsyncMock(return_value=artifact),
        ) as get_artifact,
        patch(
            "apps.bots.common.callbacks.convert.get_content",
            AsyncMock(),
        ) as get_content,
    ):
        await handle_callback_event(event, _ctx(renderer))

    get_content.assert_not_awaited()
    assert get_artifact.await_args.kwargs["user_id"] == "usso-user"
    renderer.send_document.assert_awaited()
    sent = renderer.send_document.await_args
    assert sent.kwargs["file_data"] == b"# OCR markdown\n"


@pytest.mark.asyncio
async def test_convert_markdown_publishes_media_and_sends_original_md() -> None:
    from apps.bots.common.callbacks.convert import handle_convert_callback
    from server.config import Settings

    uid = "01a00d7b-04bf-7c54-91a4-c7b5debf3834"
    url = f"{Settings.media_base_url.rstrip('/')}/f/{uid}"
    renderer = AsyncMock()
    with (
        patch(
            "apps.bots.common.callbacks.convert._result_metadata",
            AsyncMock(return_value={"file_name_hint": "scan.pdf"}),
        ),
        patch(
            "apps.bots.common.context.get_artifact_by_platform_message",
            AsyncMock(
                return_value=SimpleNamespace(
                    content=f"باسمه تعالی\n![logo]({url})\n",
                    meta_data={},
                )
            ),
        ),
        patch(
            "apps.bots.common.markdown_images.MediaClient.set_public_read",
            AsyncMock(),
        ) as set_public_read,
    ):
        assert await handle_convert_callback(
            "convert:markdown",
            _callback("convert:markdown"),
            _ctx(renderer),
            "fa",
            "u1",
        )

    sent = renderer.send_document.await_args.kwargs
    assert sent["file_name"].endswith(".md")
    assert sent["file_data"] == f"باسمه تعالی\n![logo]({url})\n".encode()
    assert not sent["file_data"].startswith(b"PK")
    assert "zip" not in sent["caption"].lower()
    set_public_read.assert_awaited_once_with(uid)


@pytest.mark.asyncio
async def test_convert_pdf_publishes_media_and_keeps_hub_artifact() -> None:
    from apps.bots.common.callbacks.convert import handle_convert_callback
    from server.config import Settings

    uid = "01a00d7b-04bf-7c54-91a4-c7b5debf3834"
    url = f"{Settings.media_base_url.rstrip('/')}/f/{uid}"
    hub_id = "01a012dd-a7a0-7afe-85c1-620731f4c4c2"
    markdown = f"باسمه تعالی\n![logo]({url})\n"
    renderer = AsyncMock()
    convert_mock = AsyncMock(return_value=b"%PDF-1")
    with (
        patch(
            "apps.bots.common.callbacks.convert._result_metadata",
            AsyncMock(
                return_value={
                    "file_name_hint": "scan.pdf",
                    "artifact_id": hub_id,
                }
            ),
        ),
        patch(
            "apps.bots.common.context.get_artifact_by_platform_message",
            AsyncMock(
                return_value=SimpleNamespace(
                    content=markdown,
                    meta_data={"toolkit_artifact_id": hub_id},
                )
            ),
        ),
        patch(
            "apps.bots.common.markdown_images.MediaClient.set_public_read",
            AsyncMock(),
        ) as set_public_read,
        patch(
            "utils.clients.toolkit.convert_markdown_to_format",
            convert_mock,
        ),
    ):
        assert await handle_convert_callback(
            "convert:pdf",
            _callback("convert:pdf"),
            _ctx(renderer),
            "fa",
            "u1",
        )

    set_public_read.assert_awaited_once_with(uid)
    assert convert_mock.await_args.args[0] == markdown
    assert convert_mock.await_args.args[1] == "pdf"
    assert convert_mock.await_args.kwargs["artifact_id"] == hub_id
    assert "data:image" not in convert_mock.await_args.args[0]
    sent = renderer.send_document.await_args.kwargs
    assert sent["file_name"].endswith(".pdf")
    assert sent["file_data"] == b"%PDF-1"
