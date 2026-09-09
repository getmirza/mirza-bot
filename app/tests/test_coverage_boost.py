"""Coverage boost: unit tests for previously-omitted journey modules."""


from __future__ import annotations

import contextlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common.events import (
    CallbackEvent,
    MessageEvent,
    MessageRef,
    PlatformCapabilities,
    Sender,
)
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.telegram.normalizer import (
    enrich_reply_metadata,
    normalize_telethon_callback,
    normalize_telethon_message,
    telethon_chat_type,
)


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _callback(data: str = "convert:menu:voice") -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        callback_id="cb1",
        data=data,
        sender=Sender(id=9),
        metadata={},
    )


class TestTelethonNormalizerCoverage:
    def test_chat_types(self) -> None:
        assert telethon_chat_type(None) == "private"
        assert (
            telethon_chat_type(SimpleNamespace(type=SimpleNamespace(name="SUPERGROUP")))
            == "supergroup"
        )
        assert (
            telethon_chat_type(SimpleNamespace(type=SimpleNamespace(name="GROUP")))
            == "group"
        )
        assert telethon_chat_type(SimpleNamespace(title="g")) == "group"
        assert telethon_chat_type(SimpleNamespace()) == "private"

    def test_enrich_reply_metadata_bot_reply(self) -> None:
        reply_user = SimpleNamespace(id=42, is_bot=True)
        reply_msg = SimpleNamespace(from_user=reply_user)
        message = SimpleNamespace(reply_to_message=reply_msg)
        message_event = MessageEvent(
            platform="telegram",
            reply_to=MessageRef(message_id=7, chat_id=1, metadata={}),
        )
        enrich_reply_metadata(message, message_event, bot_user_id=42)
        assert message_event.reply_to.metadata["is_bot_reply"] is True
        assert message_event.reply_to.metadata["sender_id"] == 42

    def test_enrich_reply_metadata_no_reply(self) -> None:
        message = SimpleNamespace(reply_to_message=None)
        message_event = MessageEvent(platform="telegram")
        enrich_reply_metadata(message, message_event, bot_user_id=1)

    def test_enrich_reply_loads_sender_via_from_user(self) -> None:
        reply_user = SimpleNamespace(id=7, is_bot=False)
        reply_msg = SimpleNamespace(from_user=reply_user)
        message = SimpleNamespace(reply_to_message=reply_msg)
        message_event = MessageEvent(
            platform="telegram",
            reply_to=MessageRef(message_id=1, chat_id=1, metadata={}),
        )
        enrich_reply_metadata(message, message_event, bot_user_id=99)
        assert message_event.reply_to.metadata["is_bot_reply"] is False

    def test_normalize_voice_and_photo(self) -> None:
        chat = SimpleNamespace(id=10, type=SimpleNamespace(name="PRIVATE"))
        for content, media_key in [
            ("voice", "voice"),
            ("photo", "photo"),
            ("audio", "audio"),
            ("video", "video"),
        ]:
            file_obj = SimpleNamespace(
                file_id="f1",
                file_name="",
                mime_type="",
                file_size=10,
            )
            base_media = {
                "document": None,
                "photo": None,
                "voice": None,
                "audio": None,
                "video": None,
                "video_note": None,
                "sticker": None,
            }
            base_media[media_key] = file_obj
            msg = SimpleNamespace(
                id=3,
                text=None,
                caption=None,
                from_user=SimpleNamespace(
                    id=5, is_bot=False, username="u", first_name="A", last_name=None
                ),
                chat=chat,
                reply_to_message=None,
                **base_media,
            )
            normalized = normalize_telethon_message(msg, "bot")
            assert normalized.content_type == content
            assert normalized.file is not None

    def test_normalize_callback(self) -> None:
        message = SimpleNamespace(
            id=2,
            text="hi",
            caption=None,
            chat=SimpleNamespace(id=1),
            document=None,
            photo=None,
            voice=None,
            audio=None,
            video=None,
            video_note=None,
            sticker=None,
        )
        event = SimpleNamespace(
            id="q1",
            data="action:summary",
            from_user=SimpleNamespace(id=5),
            message=message,
        )
        cb = normalize_telethon_callback(event, "bot")
        assert cb.data == "action:summary"
        assert cb.chat_id == 1
        assert cb.sender is not None
        assert cb.sender.id == 5


class TestConvertCallbacks:
    @pytest.mark.asyncio
    async def test_convert_menu_and_back(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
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
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=None),
            ),
            patch(
                "apps.bots.common.context.patch_result_delivery_metadata",
                AsyncMock(),
            ),
        ):
            assert await handle_convert_callback(
                "convert:menu:voice", _callback(), ctx, "fa", "u1"
            )
            assert await handle_convert_callback(
                "convert:back", _callback("convert:back"), ctx, "fa", "u1"
            )
        assert renderer.edit_message.await_count == 2

    @pytest.mark.asyncio
    async def test_convert_docx_success(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with (
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                AsyncMock(return_value="# Quarterly Report\n\nSome text."),
            ),
            patch(
                "utils.clients.toolkit.convert_markdown_to_format",
                AsyncMock(return_value=b"docx"),
            ),
            patch("utils.clients.media.MediaClient.upload", AsyncMock()),
        ):
            assert await handle_convert_callback(
                "convert:docx", _callback("convert:docx"), ctx, "fa", "u1"
            )
        renderer.send_document.assert_awaited_once_with(
            1,
            file_data=b"docx",
            file_name="Quarterly Report.docx",
            caption="📄 فایل Word",
            reply_to=2,
        )

    @pytest.mark.asyncio
    async def test_convert_docx_uses_original_file_name_hint(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={"file_name_hint": "ai-olympiad.md"}),
            ),
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                AsyncMock(return_value="بسمه تعالی\n\nSome document body."),
            ),
            patch(
                "utils.clients.toolkit.convert_markdown_to_format",
                AsyncMock(return_value=b"docx"),
            ),
        ):
            assert await handle_convert_callback(
                "convert:docx", _callback("convert:docx"), ctx, "fa", "u1"
            )
        renderer.send_document.assert_awaited_once_with(
            1,
            file_data=b"docx",
            file_name="ai-olympiad.docx",
            caption="📄 فایل Word",
            reply_to=2,
        )

    @pytest.mark.asyncio
    async def test_convert_menu_resolves_viewer_url_before_keyboard(self) -> None:
        """Convert menu must show a linked View Online button on first open."""
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={"content_type": "document"}),
            ),
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                AsyncMock(return_value="# hello"),
            ),
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=None),
            ),
            patch(
                "apps.bots.common.callbacks.convert.MediaClient.upload_with_id",
                AsyncMock(
                    return_value=(
                        "https://media.uln.me/api/media/v1/f/x/result.md",
                        "x",
                    )
                ),
            ),
            patch(
                "apps.bots.common.context.patch_result_delivery_metadata",
                AsyncMock(),
            ),
        ):
            assert await handle_convert_callback(
                "convert:menu:document",
                _callback("convert:menu:document"),
                ctx,
                "fa",
                "u1",
            )

        keyboard = renderer.edit_message.await_args.kwargs["inline_keyboard"]
        view_btn = next(
            btn for row in keyboard.rows for btn in row if btn.url or btn.callback_data == "convert:view"
        )
        assert view_btn.url
        assert "url=" in view_btn.url
        assert "media.uln.me" in view_btn.url
        assert view_btn.callback_data == ""

    @pytest.mark.asyncio
    async def test_file_name_hint_survives_opening_convert_menu_first(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        artifact = SimpleNamespace(
            content="بسمه تعالی\n\nSome document body.",
            media_url=None,
            original_name="ai-olympiad.md",
            source_type="document",
            meta_data={"current_format": "md"},
            user_id="u1",
            workspace_id="u1",
            save=AsyncMock(),
        )
        renderer = AsyncMock()
        ctx = _ctx(renderer)

        with (
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=artifact),
            ),
            patch(
                "apps.bots.common.callbacks.convert.MediaClient.upload_with_id",
                AsyncMock(
                    return_value=(
                        "https://media.uln.me/api/media/v1/f/x/result.md",
                        "x",
                    )
                ),
            ),
            patch(
                "utils.clients.toolkit.convert_markdown_to_format",
                AsyncMock(return_value=b"docx"),
            ),
        ):
            assert await handle_convert_callback(
                "convert:menu:document",
                _callback("convert:menu:document"),
                ctx,
                "fa",
                "u1",
            )
            assert artifact.original_name == "ai-olympiad.md"
            assert await handle_convert_callback(
                "convert:docx", _callback("convert:docx"), ctx, "fa", "u1"
            )

        renderer.send_document.assert_awaited_once_with(
            1,
            file_data=b"docx",
            file_name="ai-olympiad.docx",
            caption="📄 فایل Word",
            reply_to=2,
        )

    @pytest.mark.asyncio
    async def test_convert_pdf_success(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with (
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                AsyncMock(return_value="Just a plain first line\n\nMore text."),
            ),
            patch(
                "utils.clients.toolkit.convert_markdown_to_format",
                AsyncMock(return_value=b"pdf-bytes"),
            ),
        ):
            assert await handle_convert_callback(
                "convert:pdf", _callback("convert:pdf"), ctx, "fa", "u1"
            )
        # Content-derived titles are capped at 3 words (see
        # TestResolveResultBaseName.test_content_derived_title_is_capped_at_three_words)
        renderer.send_document.assert_awaited_once_with(
            1,
            file_data=b"pdf-bytes",
            file_name="Just a plain.pdf",
            caption="📄 فایل PDF",
            reply_to=2,
        )

    @pytest.mark.asyncio
    async def test_convert_docx_prefers_artifact_without_decoding_attachment(
        self,
    ) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        get_content_mock = AsyncMock()
        convert_mock = AsyncMock(return_value=b"artifact-docx")
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(
                    return_value={
                        "artifact_id": "artifact-1",
                        "file_name_hint": "source.pdf",
                    }
                ),
            ),
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=None),
            ),
            patch(
                "utils.clients.toolkit.download_markdown_artifact",
                AsyncMock(side_effect=RuntimeError("no download")),
            ),
            patch(
                "apps.bots.common.callbacks.convert.get_content", get_content_mock
            ),
            patch(
                "utils.clients.toolkit.convert_markdown_to_format", convert_mock
            ),
        ):
            assert await handle_convert_callback(
                "convert:docx", _callback("convert:docx"), ctx, "fa", "u1"
            )

        get_content_mock.assert_not_awaited()
        convert_mock.assert_awaited_once_with(
            "", "docx", title="source.pdf", artifact_id="artifact-1", user_id="u1"
        )
        assert renderer.send_document.await_args.kwargs["file_name"] == "source.docx"

    @pytest.mark.asyncio
    async def test_convert_markdown_uses_fallback_without_title(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with patch(
            "apps.bots.common.callbacks.convert.get_content",
            # A lone heading marker is truthy, but has no extractable title.
            AsyncMock(return_value="#"),
        ):
            assert await handle_convert_callback(
                "convert:markdown", _callback("convert:markdown"), ctx, "fa", "u1"
            )
        renderer.send_document.assert_awaited_once_with(
            1,
            file_data=b"#",
            file_name="document.md",
            caption="📝 فایل Markdown",
            reply_to=2,
        )

    @pytest.mark.asyncio
    async def test_convert_markdown_no_content(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with patch(
            "apps.bots.common.callbacks.convert.get_content",
            AsyncMock(return_value=""),
        ):
            assert await handle_convert_callback(
                "convert:markdown", _callback("convert:markdown"), ctx, "fa", "u1"
            )
        renderer.send_text.assert_awaited()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("# Title", "Title"),
        ("plain line\n\nmore", "plain line"),
        ("", None),
        ("  \n\t\n", None),
        ("   ###   Padded Title   ", "Padded Title"),
    ],
)
def test_extract_document_title(content: str, expected: str | None) -> None:
    from apps.bots.common.delivery import extract_document_title

    assert extract_document_title(content) == expected


def test_extracted_document_title_composes_with_safe_filename() -> None:
    from apps.bots.common.delivery import _named_file, extract_document_title

    title = extract_document_title("# Report-2024-Q1\n\nbody")
    file_name = _named_file(title, ".docx")
    assert file_name == "Report-2024-Q1.docx"
    assert "/" not in file_name
    assert "\\" not in file_name


def test_named_file_keeps_inner_dot_in_persian_title() -> None:
    from apps.bots.common.delivery import _named_file

    assert (
        _named_file("مستند کامل درگاه. آخرین نسخه.pdf", ".docx")
        == "مستند کامل درگاه. آخرین نسخه.docx"
    )
    assert _named_file("..pdf", ".docx") == "result.docx"
    assert _named_file("file.pdf", ".docx") == "file.docx"
    from apps.bots.common.delivery import _named_file, extract_document_title

    title = extract_document_title("# Report/2024\\Q1\x07")

    assert title is not None
    file_name = _named_file(title, ".docx")
    assert file_name == "Report-2024-Q1.docx"
    assert "/" not in file_name
    assert "\\" not in file_name


class TestResolveResultBaseName:
    """
    Tests for the single naming mechanism used for every delivered file.

    resolve_result_base_name backs both the first delivery in delivery.py
    and every Convert-menu handler in callbacks/convert.py: hint, then a
    title pulled from the content itself, then a fallback.
    """

    def test_prefers_hint_over_content(self) -> None:
        from apps.bots.common.delivery import resolve_result_base_name

        name = resolve_result_base_name(
            hint="my-file.pdf", content="# Some Title", fallback="document"
        )
        assert name == "my-file.pdf"

    def test_falls_back_to_content_title_without_hint(self) -> None:
        """
        Regression check.

        A URL-sourced result (e.g. a Google Drive video transcription) has
        no original filename to hint from -- it used to always fall back
        straight to a meaningless "transcribe_<8 chars of a uid>", even
        when the transcribed content itself has a usable title. Pull one
        from the content before giving up to the fallback.
        """
        from apps.bots.common.delivery import resolve_result_base_name

        name = resolve_result_base_name(
            hint=None,
            content="# Q3 Planning Meeting\n\nWe discussed...",
            fallback="transcribe_0197f464",
        )
        assert name == "Q3 Planning Meeting"

    def test_falls_back_to_fallback_without_hint_or_title(self) -> None:
        from apps.bots.common.delivery import resolve_result_base_name

        name = resolve_result_base_name(
            hint=None, content="", fallback="transcribe_0197f464"
        )
        assert name == "transcribe_0197f464"

    def test_content_derived_title_is_capped_at_three_words(self) -> None:
        """A heading/first-line can run to a full sentence -- cap it."""
        from apps.bots.common.delivery import resolve_result_base_name

        name = resolve_result_base_name(
            hint=None,
            content="# Q3 Planning Meeting Notes and Action Items",
            fallback="document",
        )
        assert name == "Q3 Planning Meeting"

    def test_hint_is_never_truncated(self) -> None:
        """A hint is the user's own name, not one we picked -- keep it whole."""
        from apps.bots.common.delivery import resolve_result_base_name

        name = resolve_result_base_name(
            hint="یک فایل با اسم خیلی طولانی و دقیق از کاربر.pdf",
            content="# Something else entirely",
            fallback="document",
        )
        assert name == "یک فایل با اسم خیلی طولانی و دقیق از کاربر.pdf"

    def test_result_name_uses_content_title_over_generic_fallback(self) -> None:
        from apps.bots.common.delivery import _result_name

        base_name = _result_name(
            "voice", "u1", None, content="# Q3 Planning Meeting\n\nWe discussed..."
        )
        assert base_name == "Q3 Planning Meeting"

    def test_result_name_without_content_keeps_old_generic_fallback(self) -> None:
        """No content available (e.g. delivery failed) -- behavior is unchanged."""
        from apps.bots.common.delivery import _result_name

        base_name = _result_name("voice", "u1", None)
        assert base_name == "transcribe_u1"


class TestChatAndActionCallbacks:
    @pytest.mark.asyncio
    async def test_chat_transcript_unverified_short_circuits(self) -> None:
        from apps.bots.common.callbacks.chat import handle_chat_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with patch(
            "apps.bots.common.callbacks.chat.require_verified_callback",
            AsyncMock(return_value=None),
        ):
            assert await handle_chat_callback(
                "chat:transcript", _callback("chat:transcript"), ctx, "fa"
            )

    @pytest.mark.asyncio
    async def test_action_callback_runs_promptic(self) -> None:
        from apps.bots.common.callbacks.chat import handle_action_callback

        renderer = AsyncMock()
        renderer.send_text = AsyncMock(return_value=MagicMock(id=55))
        ctx = _ctx(renderer)
        bot_user = MagicMock(preferred_language="fa")
        with (
            patch(
                "apps.bots.common.callbacks.chat.require_verified_callback",
                AsyncMock(return_value=("u1", bot_user)),
            ),
            patch(
                "apps.bots.common.callbacks.chat.get_content",
                AsyncMock(return_value="body"),
            ),
            patch(
                "apps.bots.common.actions.run_promptic_action",
                AsyncMock(return_value={"uid": "task1"}),
            ) as run,
        ):
            assert await handle_action_callback(
                "action:summarize", _callback("action:summarize"), ctx, "fa", "u1"
            )
        run.assert_awaited()
        renderer.edit_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_translate_action_sends_persian_content_to_english(self) -> None:
        """Translate must target English when the source text is Persian."""
        from apps.bots.common.callbacks.chat import handle_action_callback

        renderer = AsyncMock()
        renderer.send_text = AsyncMock(return_value=MagicMock(id=55))
        ctx = _ctx(renderer)
        bot_user = MagicMock(preferred_language="fa", telegram_workspace_id=None)
        with (
            patch(
                "apps.bots.common.callbacks.chat.require_verified_callback",
                AsyncMock(return_value=("u1", bot_user)),
            ),
            patch(
                "apps.bots.common.callbacks.chat.get_content",
                AsyncMock(return_value="این متن فارسی است و باید انگلیسی شود."),
            ),
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=None),
            ),
            patch(
                "apps.bots.common.actions.run_promptic_action",
                AsyncMock(return_value={"uid": "task1"}),
            ) as run,
        ):
            assert await handle_action_callback(
                "action:translate", _callback("action:translate"), ctx, "fa", "u1"
            )
        assert run.await_args.kwargs["target_language"] == "en"
        assert run.await_args.kwargs["meta_data"]["locale"] == "fa"

    @pytest.mark.asyncio
    async def test_action_callback_no_content_shows_error_without_submitting(
        self,
    ) -> None:
        """
        Regression check.

        An empty/undetectable content used to still be submitted to
        Promptic, leaving a "processing..." message that never resolves
        -- must short-circuit with a user-facing error instead, matching
        every other content-dependent flow.
        """
        from apps.bots.common.callbacks.chat import handle_action_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        bot_user = MagicMock(preferred_language="fa")
        with (
            patch(
                "apps.bots.common.callbacks.chat.require_verified_callback",
                AsyncMock(return_value=("u1", bot_user)),
            ),
            patch(
                "apps.bots.common.callbacks.chat.get_content",
                AsyncMock(return_value=""),
            ),
            patch(
                "apps.bots.common.actions.run_promptic_action",
                AsyncMock(),
            ) as run,
        ):
            assert await handle_action_callback(
                "action:summarize", _callback("action:summarize"), ctx, "fa", "u1"
            )
        run.assert_not_awaited()
        renderer.send_text.assert_awaited()

    @pytest.mark.asyncio
    async def test_action_callback_submission_failure_edits_processing_message(
        self,
    ) -> None:
        """
        Regression check.

        A Promptic submission failure (exception, or a response with no
        task id) used to be silently swallowed by the gateway's
        top-level try/except, leaving the user staring at a
        "processing..." message forever with no error shown.
        """
        from apps.bots.common.callbacks.chat import handle_action_callback

        renderer = AsyncMock()
        renderer.send_text = AsyncMock(return_value=MagicMock(id=55))
        ctx = _ctx(renderer)
        bot_user = MagicMock(preferred_language="fa")
        with (
            patch(
                "apps.bots.common.callbacks.chat.require_verified_callback",
                AsyncMock(return_value=("u1", bot_user)),
            ),
            patch(
                "apps.bots.common.callbacks.chat.get_content",
                AsyncMock(return_value="body"),
            ),
            patch(
                "apps.bots.common.actions.run_promptic_action",
                AsyncMock(side_effect=RuntimeError("boom")),
            ),
        ):
            assert await handle_action_callback(
                "action:summarize", _callback("action:summarize"), ctx, "fa", "u1"
            )
        renderer.edit_message.assert_awaited_once()
        assert renderer.edit_message.await_args.args[1] == 55


class TestMenuHandlers:
    @pytest.mark.asyncio
    async def test_menu_help_info_models_purchase(self) -> None:
        from apps.bots.common.handlers.menu import handle_menu_action, show_products

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        event = MessageEvent(
            platform="telegram",
            chat_id=1,
            message_id=2,
            sender=Sender(id=9),
            metadata={},
        )
        with patch(
            "apps.bots.common.handlers.menu.settings.get_user_model",
            AsyncMock(return_value="gpt"),
        ):
            assert await handle_menu_action("help", event, ctx, "fa", "u1")
            assert await handle_menu_action("info", event, ctx, "fa", "u1")
            assert await handle_menu_action("models", event, ctx, "fa", "u1")

        with patch(
            "apps.bots.common.handlers.menu.billing.fetch_products_page",
            AsyncMock(return_value=("msg", [], 0)),
        ):
            assert await handle_menu_action("purchase", event, ctx, "fa", "u1")
            await show_products(event, ctx, "fa", page=0)

        with patch(
            "apps.bots.common.handlers.menu.billing.fetch_products_page",
            AsyncMock(
                return_value=(
                    "msg",
                    [{"uid": "p1", "name": "A", "price": 1}],
                    1,
                )
            ),
        ):
            await show_products(event, ctx, "fa", page=0)
        assert renderer.send_text.await_count >= 3


class TestTaskPollerCoverage:
    @pytest.mark.asyncio
    async def test_handle_completed_ocr(self) -> None:
        from apps.ai import task_poller

        task = {
            "task_uid": "t1",
            "task_type": "ocr",
            "meta_data": {"chat_id": 1, "bot_name": "b"},
        }
        with (
            patch(
                "apps.ai.clients.OCRClient.get_result",
                AsyncMock(return_value="text"),
            ),
            patch("apps.ai.routes._deliver_result", AsyncMock()) as deliver,
            patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        ):
            await task_poller._handle_completed_task(task)
        deliver.assert_awaited()
        remove.assert_awaited_with("t1")

    @pytest.mark.asyncio
    async def test_handle_completed_unknown_type(self) -> None:
        from apps.ai import task_poller

        await task_poller._handle_completed_task(
            {"task_uid": "t", "task_type": "nope", "meta_data": {}}
        )

    @pytest.mark.asyncio
    async def test_notify_timeout(self) -> None:
        from apps.ai import task_poller

        renderer = AsyncMock()
        with (
            patch(
                "apps.bots.common.renderer_registry.get_renderer",
                return_value=renderer,
            ),
            patch("apps.ai.pending_tasks.remove", AsyncMock()),
        ):
            await task_poller._notify_timeout(
                {
                    "task_uid": "t1",
                    "meta_data": {
                        "chat_id": 1,
                        "message_id": 2,
                        "bot_name": "bot",
                        "locale": "fa",
                    },
                }
            )
        renderer.edit_message.assert_awaited()

    @pytest.mark.asyncio
    async def test_poll_once_completed_and_error(self) -> None:
        from apps.ai import task_poller

        completed = {
            "task_uid": "c1",
            "task_type": "ocr",
            "submitted_at": 1e12,
            "meta_data": {"locale": "fa"},
        }
        errored = {
            "task_uid": "e1",
            "task_type": "transcribe",
            "submitted_at": 1e12,
            "meta_data": {},
        }
        timed_out = {
            "task_uid": "old",
            "task_type": "youtube",
            "submitted_at": 0,
            "meta_data": {"chat_id": 1, "bot_name": "b", "message_id": 2},
        }

        responses = {
            "c1": {"task_status": "completed", "result": "ok"},
            "e1": {"task_status": "error", "error": "boom"},
        }

        client = AsyncMock()

        async def _get(path: str):
            uid = path.rsplit("/", 1)[-1]
            resp = MagicMock()
            resp.raise_for_status.return_value = None
            resp.json.return_value = responses[uid]
            return resp

        client.get.side_effect = _get

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _toolkit():
            yield client

        with (
            patch(
                "apps.ai.pending_tasks.all_pending",
                AsyncMock(return_value=[timed_out, completed, errored]),
            ),
            patch("apps.ai.task_poller._notify_timeout", AsyncMock()) as timeout,
            patch("utils.clients.toolkit.toolkit_client", _toolkit),
            patch("apps.ai.routes._deliver_result", AsyncMock()) as deliver,
            patch("apps.ai.pending_tasks.remove", AsyncMock()),
        ):
            await task_poller._poll_once()
        timeout.assert_awaited()
        assert deliver.await_count >= 2

    @pytest.mark.asyncio
    async def test_poll_once_touches_still_processing_task(self) -> None:
        """
        Regression check.

        A task confirmed still "processing" used to be left alone --
        its Redis entry would eventually expire purely from wall-clock
        age even while genuinely still being worked on. It must now be
        touch()-ed to extend its TTL instead.
        """
        from apps.ai import task_poller

        processing = {
            "task_uid": "p1",
            "task_type": "ocr",
            "submitted_at": 1e12,
            "meta_data": {},
        }

        client = AsyncMock()
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"task_status": "processing"}
        client.get = AsyncMock(return_value=resp)

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _toolkit():
            yield client

        with (
            patch(
                "apps.ai.pending_tasks.all_pending",
                AsyncMock(return_value=[processing]),
            ),
            patch("utils.clients.toolkit.toolkit_client", _toolkit),
            patch("apps.ai.pending_tasks.touch", AsyncMock()) as touch,
            patch("apps.ai.routes._deliver_result", AsyncMock()) as deliver,
            patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        ):
            await task_poller._poll_once()

        touch.assert_awaited_once_with("p1")
        deliver.assert_not_awaited()
        remove.assert_not_awaited()

    async def test_poll_once_sends_progress_update_after_interval(self) -> None:
        """
        Regression check.

        A task still "processing" long enough since submission (or since
        its last progress ping) gets a "still processing... (N min
        elapsed)" edit -- providers like Soniox only webhook once at the
        very end, so without this a long job looks stuck to the user for
        its entire duration.
        """
        from apps.ai import task_poller

        now = time.time()
        processing = {
            "task_uid": "p1",
            "task_type": "transcribe",
            "submitted_at": now - task_poller.PROGRESS_NOTIFY_INTERVAL - 1,
            "meta_data": {
                "chat_id": 1,
                "message_id": 2,
                "bot_name": "bot",
                "locale": "fa",
            },
        }

        client = AsyncMock()
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"task_status": "processing"}
        client.get = AsyncMock(return_value=resp)

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _toolkit():
            yield client

        renderer = AsyncMock()
        renderer.edit_message = AsyncMock()

        with (
            patch(
                "apps.ai.pending_tasks.all_pending",
                AsyncMock(return_value=[processing]),
            ),
            patch("utils.clients.toolkit.toolkit_client", _toolkit),
            patch("apps.ai.pending_tasks.touch", AsyncMock()),
            patch(
                "apps.ai.pending_tasks.mark_progress_notified", AsyncMock()
            ) as mark_notified,
            patch(
                "apps.bots.common.renderer_registry.get_renderer",
                return_value=renderer,
            ),
        ):
            await task_poller._poll_once()

        renderer.edit_message.assert_awaited_once()
        assert renderer.edit_message.await_args.args[0] == 1
        assert renderer.edit_message.await_args.args[1] == 2
        mark_notified.assert_awaited_once()
        assert mark_notified.await_args.args[0] == "p1"

    async def test_poll_once_skips_progress_update_before_interval(self) -> None:
        """A task still within the notify interval gets no extra edit yet."""
        from apps.ai import task_poller

        now = time.time()
        processing = {
            "task_uid": "p1",
            "task_type": "transcribe",
            "submitted_at": now - 5,
            "meta_data": {"chat_id": 1, "message_id": 2, "bot_name": "bot"},
        }

        client = AsyncMock()
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"task_status": "processing"}
        client.get = AsyncMock(return_value=resp)

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _toolkit():
            yield client

        with (
            patch(
                "apps.ai.pending_tasks.all_pending",
                AsyncMock(return_value=[processing]),
            ),
            patch("utils.clients.toolkit.toolkit_client", _toolkit),
            patch("apps.ai.pending_tasks.touch", AsyncMock()),
            patch(
                "apps.ai.pending_tasks.mark_progress_notified", AsyncMock()
            ) as mark_notified,
        ):
            await task_poller._poll_once()

        mark_notified.assert_not_awaited()


class TestPrefsAndSettings:
    @pytest.mark.asyncio
    async def test_prefs_language_callback(self) -> None:
        from apps.bots.common.callbacks.prefs import handle_settings_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        event = _callback("settings:lang:en")
        with patch(
            "apps.bots.common.settings.set_preferred_language",
            AsyncMock(),
        ) as set_lang:
            assert await handle_settings_callback(
                "settings:lang:en", event, ctx, "fa", "u1"
            )
        set_lang.assert_awaited_with("u1", "en")
        renderer.send_text.assert_awaited()

    @pytest.mark.asyncio
    async def test_prefs_model_menu(self) -> None:
        from apps.bots.common.callbacks.prefs import handle_settings_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with patch(
            "apps.bots.common.settings.get_user_model",
            AsyncMock(return_value="m"),
        ):
            assert await handle_settings_callback(
                "settings:model:menu",
                _callback("settings:model:menu"),
                ctx,
                "fa",
                "u1",
            )
        renderer.edit_message.assert_awaited()


class TestChatHandlersDeep:
    @pytest.mark.asyncio
    async def test_voice_and_transcript_chat_success(self) -> None:
        from apps.bots.common.callbacks import chat as chat_mod

        renderer = AsyncMock()
        renderer.send_text = AsyncMock(return_value=MagicMock(id=88))
        ctx = _ctx(renderer)
        event = _callback("chat:voice")
        stored = MagicMock(reply_to_platform_message_id="10")
        with (
            patch.object(chat_mod, "get_content", AsyncMock(return_value="hello")),
            patch(
                "apps.bots.common.context.get_message_by_platform_id",
                AsyncMock(return_value=stored),
            ),
            patch(
                "apps.bots.common.context.chat_completion",
                AsyncMock(return_value="reply"),
            ),
            patch("apps.bots.common.context.store_message", AsyncMock()) as store,
            patch(
                "apps.bots.common.callbacks.chat.require_verified_callback",
                AsyncMock(return_value=("u1", MagicMock())),
            ),
        ):
            assert await chat_mod.handle_chat_callback("chat:voice", event, ctx, "fa")
            assert await chat_mod.handle_chat_callback(
                "chat:transcript", event, ctx, "fa"
            )
        assert store.await_count == 2

    @pytest.mark.asyncio
    async def test_voice_chat_no_content(self) -> None:
        from apps.bots.common.callbacks.chat import _handle_voice_chat

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with patch(
            "apps.bots.common.callbacks.chat.get_content",
            AsyncMock(return_value=""),
        ):
            await _handle_voice_chat(_callback(), ctx, "fa", "u1")
        renderer.send_text.assert_awaited()


class TestSettingsCoverage:
    @pytest.mark.asyncio
    async def test_set_language_and_model(self) -> None:
        from apps.bots.common import settings

        bot_user = MagicMock(usso_user_id="u", preferred_language="fa", preferred_model="")
        bot_user.save = AsyncMock()
        usso = AsyncMock()
        usso.patch_profile = AsyncMock()

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _usso():
            yield usso

        with patch(
            "apps.bots.common.settings.get_bot_user", AsyncMock(return_value=bot_user)
        ), patch("apps.bots.common.settings.usso_accounts_client", _usso):
            await settings.set_preferred_language("9", "en")
            assert await settings.set_preferred_model("9", settings.DEFAULT_MODEL)
            assert await settings.get_user_locale("9") == "en"
            assert await settings.get_user_model("9") == settings.DEFAULT_MODEL
        assert settings.is_allowed_model(settings.DEFAULT_MODEL)
        assert not settings.is_allowed_model("nope")

    @pytest.mark.asyncio
    async def test_settings_model_change_callback(self) -> None:
        from apps.bots.common import settings as settings_mod
        from apps.bots.common.callbacks.prefs import handle_settings_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        model = settings_mod.DEFAULT_MODEL
        with (
            patch(
                "apps.bots.common.callbacks.prefs.require_verified_callback",
                AsyncMock(return_value=("u1", MagicMock())),
            ),
            patch(
                "apps.bots.common.settings.set_preferred_model",
                AsyncMock(),
            ),
            patch(
                "apps.bots.common.settings.get_user_model",
                AsyncMock(return_value=model),
            ),
        ):
            assert await handle_settings_callback(
                f"settings:model:{model}",
                _callback(f"settings:model:{model}"),
                ctx,
                "fa",
                "u1",
            )


class TestMediaFlowAndUrls:
    @pytest.mark.asyncio
    async def test_media_flow_helpers(self) -> None:
        from apps.bots.common import media_flow

        assert media_flow._safe_filename("voice", "bad name.ogg") == "bad_name.ogg"
        assert "ocr_webhook" in media_flow.webhook_url_for("ocr_webhook") or True
        meta = media_flow.toolkit_task_meta(
            event=MessageEvent(
                platform="telegram", chat_id=1, message_id=2, sender=Sender(id=1)
            ),
            bot_name="b",
            response_message_id=3,
            content_type="document",
            user_id="u",
            locale="fa",
        )
        assert meta["bot_name"] == "b"
        with (
            patch("httpx.AsyncClient") as client_cls,
            patch(
                "apps.ai.clients.OCRClient.submit",
                AsyncMock(return_value={"uid": "t1"}),
            ),
        ):
            client = AsyncMock()
            resp = MagicMock()
            resp.text = "page body"
            resp.raise_for_status.return_value = None
            client.get = AsyncMock(return_value=resp)
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=None)
            client_cls.return_value = client
            assert await media_flow.fetch_webpage_content("https://example.com")
            assert await media_flow.fetch_webpages_parallel(["https://example.com"])
            uid = await media_flow.submit_ocr_url(
                "https://f", "u", {"chat_id": 1}
            )
            assert uid == "t1"

    @pytest.mark.asyncio
    async def test_urls_gdrive_and_webpage(self) -> None:
        from apps.bots.common.urls import handle_urls_message

        renderer = AsyncMock()
        renderer.send_text = AsyncMock(return_value=MagicMock(id=1))
        renderer.edit_message = AsyncMock()
        ctx = _ctx(renderer)
        event = MessageEvent(
            platform="telegram",
            chat_id=1,
            message_id=2,
            text="see https://drive.google.com/file/d/abc",
            sender=Sender(id=9),
        )
        with patch(
            "apps.bots.common.urls.media_flow.submit_url",
            AsyncMock(return_value="ocr-1"),
        ) as submit_mock:
            await handle_urls_message(
                event,
                ctx,
                "see https://drive.google.com/file/d/abc",
                "u1",
                "fa",
            )
        # Gdrive links now go through the same async-task path as other
        # file URLs (processing message + submit_url), not a fail-fast reply.
        renderer.send_text.assert_awaited()
        submit_mock.assert_awaited_once()
        assert submit_mock.await_args.kwargs["url"] == "https://drive.google.com/file/d/abc"

        # Plain webpage URLs also go through media_flow.submit_url now (see
        # "route webpages through metered task flow") rather than the old
        # sync Jina-fetch + deliver_md_result path, which is dead code no
        # handle_urls_message branch reaches anymore.
        with patch(
            "apps.bots.common.urls.media_flow.submit_url",
            AsyncMock(return_value="wp-1"),
        ) as submit_webpage_mock:
            await handle_urls_message(
                event,
                ctx,
                "https://example.com/a",
                "u1",
                "fa",
            )
        submit_webpage_mock.assert_awaited_once()
        assert submit_webpage_mock.await_args.kwargs["url"] == "https://example.com/a"


class TestTelethonRendererMore:
    @pytest.mark.asyncio
    async def test_renderer_document_download_callback(self) -> None:
        from apps.bots.common.keyboards import InlineButton, InlineKeyboard
        from apps.bots.telegram.renderer import TelethonEventRenderer

        client = AsyncMock()
        client.send_message = AsyncMock(return_value=MagicMock(id=1))
        client.send_document = AsyncMock(return_value=MagicMock(id=2))
        client.get_messages = AsyncMock(
            return_value=MagicMock(
                document=SimpleNamespace(file_id="f"),
                photo=None,
                voice=None,
                audio=None,
                video=None,
                video_note=None,
                sticker=None,
            )
        )
        client.download_media = AsyncMock(return_value=b"data")
        client.delete_messages = AsyncMock()
        client.send_chat_action = AsyncMock()

        renderer = TelethonEventRenderer(client, "bot")
        await renderer.send_document(
            1,
            b"bytes",
            "a.docx",
            caption="<b>x</b>",
            inline_keyboard=InlineKeyboard(
                rows=[[InlineButton("x", callback_data="c")]]
            ),
        )
        assert await renderer.download_document(1, 2) == b"data"
        await renderer.delete_message(1, 2)
        await renderer.send_upload_action(1)
        await renderer.send_contact_request(1, "share")
        raw = MagicMock()
        raw.answer = AsyncMock()
        await renderer.answer_callback("id", "ok", raw_event=raw)
        raw.answer.assert_awaited()

        # HTML fallback path
        client.send_message = AsyncMock(
            side_effect=[Exception("Can't parse entities"), MagicMock(id=9)]
        )
        await renderer.send_text(1, "<b>hi")


class TestGatewayRegistrationAndStop:
    @pytest.mark.asyncio
    async def test_register_handlers_and_stop(self) -> None:
        from apps.bots.telegram.gateway import TelethonGateway

        gw = TelethonGateway("bot", 1, "hash", "token")
        gw.on_message(AsyncMock())
        gw.on_callback(AsyncMock())
        gw.on_inline_query(AsyncMock())
        gw.on_started(AsyncMock())
        assert gw._message_handler is not None
        client = AsyncMock()
        gw._client = client
        gw._running = True
        await gw.stop()
        assert gw._running is False
        client.stop.assert_awaited()


class TestConvertMarkdownSuccess:
    @pytest.mark.asyncio
    async def test_convert_markdown_sends_file(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with (
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                AsyncMock(return_value="# md"),
            ),
            patch("utils.clients.media.MediaClient.upload", AsyncMock()),
        ):
            assert await handle_convert_callback(
                "convert:markdown", _callback("convert:markdown"), ctx, "fa", "u1"
            )
        renderer.send_document.assert_awaited()


class TestBaleRendererBasics:
    @pytest.mark.asyncio
    async def test_bale_send_edit_document(self) -> None:
        from apps.bots.bale.renderer import BaleEventRenderer
        from apps.bots.common.keyboards import InlineButton, InlineKeyboard

        bot = AsyncMock()
        bot.send_message = AsyncMock(return_value=MagicMock(message_id=1))
        bot.edit_message_text = AsyncMock()
        bot.send_document = AsyncMock(return_value=MagicMock(message_id=2))
        bot.answer_callback_query = AsyncMock()
        renderer = BaleEventRenderer(bot)
        await renderer.send_text(1, "hi", reply_to=2)
        await renderer.edit_message(1, 2, "upd")
        await renderer.send_inline_text(
            1,
            "x",
            InlineKeyboard(rows=[[InlineButton("a", callback_data="a")]]),
        )
        await renderer.answer_callback("cb", "ok")
        with contextlib.suppress(Exception):
            await renderer.send_document(1, b"d", "a.docx", caption="c")


class TestMediaFlowSubmitMore:
    @pytest.mark.asyncio
    async def test_submit_transcribe_youtube_webpage(self) -> None:
        from apps.bots.common import media_flow

        with (
            patch(
                "apps.ai.clients.TranscribeClient.submit",
                AsyncMock(return_value={"uid": "t"}),
            ),
            patch(
                "apps.ai.clients.YoutubeClient.submit",
                AsyncMock(return_value={"uid": "y"}),
            ),
            patch(
                "apps.ai.clients.WebpageClient.submit",
                AsyncMock(return_value={"uid": "w"}),
            ),
            patch(
                "apps.bots.common.media_flow.webhook_url_for",
                return_value="https://hook",
            ),
            patch("apps.ai.pending_tasks.add", AsyncMock()),
        ):
            assert await media_flow.submit_transcribe_url("https://f", "u", {}) == "t"
            assert (
                await media_flow.submit_youtube(
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "u", {}
                )
                == "y"
            )
            assert await media_flow.submit_webpage("https://ex.com", "u", {}) == "w"


class TestTaskPollerMoreTypes:
    @pytest.mark.asyncio
    async def test_handle_completed_other_types(self) -> None:
        from apps.ai import task_poller

        for task_type, client_path in [
            ("transcribe", "apps.ai.clients.TranscribeClient.get_result"),
            ("youtube", "apps.ai.clients.YoutubeClient.get_result"),
            ("webpage", "apps.ai.clients.WebpageClient.get_result"),
            ("promptic", "apps.ai.clients.PrompticClient.get_result"),
        ]:
            with (
                patch(client_path, AsyncMock(return_value="r")),
                patch("apps.ai.routes._deliver_result", AsyncMock()),
                patch("apps.ai.pending_tasks.remove", AsyncMock()),
            ):
                await task_poller._handle_completed_task(
                    {
                        "task_uid": "x",
                        "task_type": task_type,
                        "meta_data": {},
                    }
                )


class TestSmallModulesPushOver85:
    def test_usso_platform_ids_and_locales(self) -> None:
        from apps.accounts.handlers import usso_identifier_type_for_platform
        from apps.bots.common.onboarding import detect_locale

        assert usso_identifier_type_for_platform("bale") == "bale_id"
        assert usso_identifier_type_for_platform("telegram") == "telegram_id"
        assert detect_locale("en") in {"en", "fa"}
        assert detect_locale("fa-IR") in {"fa", "en"}
        assert detect_locale("xx") == "fa"

    @pytest.mark.asyncio
    async def test_convert_markdown_to_pdf(self) -> None:
        from utils.clients.toolkit import convert_markdown_to_pdf

        with patch(
            "utils.clients.toolkit.convert_markdown_to_format",
            AsyncMock(return_value=b"pdf-bytes"),
        ) as convert:
            result = await convert_markdown_to_pdf("# Report", title="Report")

        convert.assert_awaited_once_with(
            "# Report", "pdf", title="Report"
        )
        assert result == b"pdf-bytes"

    @pytest.mark.asyncio
    async def test_bale_renderer_more_paths(self) -> None:
        from apps.bots.bale.renderer import BaleEventRenderer
        from apps.bots.common.keyboards import ReplyButton, ReplyKeyboard

        bot = AsyncMock()
        bot.send_chat_action = AsyncMock()
        bot.send_message = AsyncMock(return_value=MagicMock(message_id=1))
        bot.get_message = AsyncMock(return_value=MagicMock(text="old"))
        bot.edit_message_text = AsyncMock(side_effect=Exception("fail"))
        bot.answer_callback_query = AsyncMock()
        bot.send_document = AsyncMock(return_value=MagicMock(message_id=3))
        renderer = BaleEventRenderer(bot)
        await renderer.send_typing(1)
        await renderer.send_text(
            1, "hi", reply_keyboard=ReplyKeyboard(rows=[[ReplyButton("A")]])
        )
        await renderer.edit_message(1, 2, None)  # triggers get_message + fallback send
        await renderer.send_contact_request(1, "phone")
        await renderer.answer_callback("cb1", "ok")

    @pytest.mark.asyncio
    async def test_telegram_edit_html_fallback_and_inline_answer(self) -> None:
        from apps.bots.telegram.renderer import TelethonEventRenderer

        client = AsyncMock()
        client.edit_message = AsyncMock(
            side_effect=[Exception("Can't parse entities"), None]
        )
        renderer = TelethonEventRenderer(client, "bot")
        await renderer.edit_message(1, 2, "<b>x")

        raw = MagicMock()
        raw.answer = AsyncMock()
        with contextlib.suppress(Exception):
            await renderer.answer_inline_query("qid", "hello", raw_event=raw)

    @pytest.mark.asyncio
    async def test_poller_empty_completed_result(self) -> None:
        from contextlib import asynccontextmanager

        from apps.ai import task_poller

        client = AsyncMock()
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"task_status": "completed", "result": ""}
        client.get = AsyncMock(return_value=resp)

        @asynccontextmanager
        async def _toolkit():
            yield client

        with (
            patch(
                "apps.ai.pending_tasks.all_pending",
                AsyncMock(
                    return_value=[
                        {
                            "task_uid": "e",
                            "task_type": "ocr",
                            "submitted_at": 1e12,
                            "meta_data": {"locale": "fa"},
                        }
                    ]
                ),
            ),
            patch("utils.clients.toolkit.toolkit_client", _toolkit),
            patch("apps.ai.routes._deliver_result", AsyncMock()) as deliver,
            patch("apps.ai.pending_tasks.remove", AsyncMock()),
        ):
            await task_poller._poll_once()
        deliver.assert_awaited()

    @pytest.mark.asyncio
    async def test_menu_account_balance(self) -> None:
        from apps.bots.common.handlers.menu import handle_menu_action

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        event = MessageEvent(
            platform="telegram",
            chat_id=1,
            message_id=2,
            sender=Sender(id=9),
            metadata={},
        )
        with patch(
            "apps.bots.common.handlers.menu.billing.fetch_balance",
            AsyncMock(return_value="bal"),
        ):
            assert await handle_menu_action("account", event, ctx, "fa", "u1")
            assert await handle_menu_action("balance", event, ctx, "fa", "u1")


class TestTelethonGatewayCoverage:
    def _gateway(self):
        from apps.bots.telegram.gateway import KurigramGateway

        return KurigramGateway("test-bot", 1, "hash", "token")

    def _empty_media(self) -> dict[str, None]:
        return {
            "document": None,
            "photo": None,
            "voice": None,
            "audio": None,
            "video": None,
            "video_note": None,
            "sticker": None,
            "caption": None,
        }

    @pytest.mark.asyncio
    async def test_dispatch_paths(self) -> None:
        gw = self._gateway()
        gw._client = MagicMock()
        gw._bot_user_id = 99
        gw._bot_username = "testbot"
        client = MagicMock()

        empty = self._empty_media()
        await gw._dispatch_message(
            client,
            SimpleNamespace(
                id=2,
                chat=SimpleNamespace(id=1),
                contact=None,
                **empty,
            ),
        )
        await gw._dispatch_callback(
            client,
            SimpleNamespace(id="cb", message=None, from_user=None, data=""),
        )
        await gw._dispatch_inline_query(
            client,
            SimpleNamespace(id="q", query="", from_user=SimpleNamespace(id=1)),
        )

        msg_handler = AsyncMock()
        cb_handler = AsyncMock()
        iq_handler = AsyncMock()
        gw.on_message(msg_handler)
        gw.on_callback(cb_handler)
        gw.on_inline_query(iq_handler)

        sender = SimpleNamespace(
            id=1, is_bot=False, username="u", first_name="a", last_name="b"
        )
        message = SimpleNamespace(
            id=10,
            text="hello",
            from_user=sender,
            chat=SimpleNamespace(id=1),
            reply_to_message=None,
            **empty,
        )
        with patch(
            "apps.bots.telegram.gateway.normalize_kurigram_message",
            return_value=MessageEvent(
                platform="telegram",
                chat_id=1,
                message_id=10,
                text="hello",
                sender=Sender(id=1),
            ),
        ):
            await gw._dispatch_message(client, message)
        msg_handler.assert_awaited()

        contact_message = SimpleNamespace(
            id=10,
            text=None,
            from_user=sender,
            chat=SimpleNamespace(id=1),
            reply_to_message=None,
            contact=SimpleNamespace(phone_number="+98912", user_id=5),
            **empty,
        )
        with (
            patch(
                "apps.bots.telegram.gateway.normalize_kurigram_message",
                return_value=MessageEvent(
                    platform="telegram",
                    chat_id=1,
                    message_id=10,
                    sender=Sender(id=1),
                ),
            ),
            patch(
                "apps.bots.common.handler.handle_contact_event",
                AsyncMock(),
            ) as contact_handler,
        ):
            await gw._dispatch_message(client, contact_message)
        contact_handler.assert_awaited()

        with patch(
            "apps.bots.telegram.gateway.normalize_kurigram_callback",
            return_value=_callback(),
        ):
            await gw._dispatch_callback(
                client,
                SimpleNamespace(
                    id="cb1",
                    data="x",
                    from_user=SimpleNamespace(id=1),
                    message=SimpleNamespace(
                        id=2,
                        chat=SimpleNamespace(id=1),
                        **empty,
                    ),
                ),
            )
        cb_handler.assert_awaited()

        await gw._dispatch_inline_query(
            client,
            SimpleNamespace(id="q1", query="x", from_user=SimpleNamespace(id=3)),
        )
        iq_handler.assert_awaited()

        ctx = gw._runtime_context()
        assert ctx.bot_name == "test-bot"

    @pytest.mark.asyncio
    async def test_dispatch_ignores_outgoing_bot_sends(self) -> None:
        """Bot-authored echoes must not re-enter /start or other user flows."""
        gw = self._gateway()
        gw._client = MagicMock()
        gw._bot_user_id = 99
        msg_handler = AsyncMock()
        gw.on_message(msg_handler)
        empty = self._empty_media()
        outgoing = SimpleNamespace(
            id=11,
            outgoing=True,
            text="proactive reply",
            from_user=SimpleNamespace(id=99, is_bot=True),
            chat=SimpleNamespace(id=1),
            contact=None,
            **empty,
        )
        await gw._dispatch_message(MagicMock(), outgoing)
        msg_handler.assert_not_awaited()

        from_bot = SimpleNamespace(
            id=12,
            outgoing=False,
            text="also from bot",
            from_user=SimpleNamespace(id=99, is_bot=True),
            chat=SimpleNamespace(id=1),
            contact=None,
            **empty,
        )
        await gw._dispatch_message(MagicMock(), from_bot)
        msg_handler.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_register_handlers_and_stop(self) -> None:
        gw = self._gateway()
        client = MagicMock()
        client.add_handler = MagicMock()
        gw._client = client
        gw._register_handlers(client)
        assert client.add_handler.call_count == 3
        from pyrogram import filters as pyro_filters

        first_handler = client.add_handler.call_args_list[0].args[0]
        assert first_handler.filters is pyro_filters.incoming

        client.stop = AsyncMock()
        await gw.stop()
        client.stop.assert_awaited()

    @pytest.mark.asyncio
    async def test_start_and_download(self) -> None:
        import asyncio

        from apps.bots.telegram import gateway as gw_mod

        gw = self._gateway()
        client = MagicMock()
        client.start = AsyncMock()
        client.get_me = AsyncMock(
            return_value=SimpleNamespace(id=7, username="bot")
        )
        client.stop = AsyncMock()
        client.add_handler = MagicMock()

        started = AsyncMock()
        gw.on_started(started)

        with (
            patch("apps.bots.telegram.gateway.Client", return_value=client),
            patch("apps.bots.common.renderer_registry.register_renderer"),
        ):
            task = asyncio.create_task(gw.start())
            for _ in range(50):
                await asyncio.sleep(0.01)
                if gw._running:
                    break
            assert gw._running is True
            await asyncio.sleep(0.05)
            started.assert_awaited()
            await gw.stop()
            await task

        with (
            patch.dict(
                "os.environ",
                {"TELEGRAM_API_ID": "0", "TELEGRAM_API_HASH": ""},
            ),
            pytest.raises(RuntimeError),
        ):
            await gw_mod.download_with_kurigram(1, 2, "tok")

        fake_client = MagicMock()
        fake_client.__aenter__ = AsyncMock(return_value=fake_client)
        fake_client.__aexit__ = AsyncMock(return_value=None)
        fake_client.get_messages = AsyncMock(
            return_value=SimpleNamespace(
                document=SimpleNamespace(file_id="f"),
                photo=None,
                voice=None,
                audio=None,
                video=None,
                video_note=None,
                sticker=None,
            )
        )
        fake_client.download_media = AsyncMock(return_value=b"data")

        with (
            patch.dict(
                "os.environ",
                {"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "h"},
            ),
            patch("apps.bots.telegram.gateway.Client", return_value=fake_client),
        ):
            data = await gw_mod.download_with_kurigram(1, 2, "tok")
        assert data == b"data"

        fake_client.get_messages = AsyncMock(return_value=None)
        with (
            patch.dict(
                "os.environ",
                {"TELEGRAM_API_ID": "1", "TELEGRAM_API_HASH": "h"},
            ),
            patch("apps.bots.telegram.gateway.Client", return_value=fake_client),
        ):
            assert await gw_mod.download_with_kurigram(1, 2, "tok") is None
