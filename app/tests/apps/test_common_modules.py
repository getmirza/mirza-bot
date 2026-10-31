"""Tests for apps/bots/common modules."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common import (
    actions,
    billing,
    context,
    link_router,
    media_flow,
    onboarding,
    settings,
)
from apps.bots.common.events import MessageEvent, MessageRef, Sender
from apps.bots.common.link_router import LinkKind
from apps.bots.common.models import BotUser


class TestLinkRouter:
    def test_classify_youtube(self) -> None:
        assert link_router.classify_url("https://youtu.be/abc123") == LinkKind.youtube

    def test_classify_gdrive(self) -> None:
        assert (
            link_router.classify_url("https://drive.google.com/file/d/abc/view")
            == LinkKind.gdrive
        )

    def test_classify_file(self) -> None:
        assert link_router.classify_url("https://x.com/doc.pdf") == LinkKind.file

    def test_classify_x_video(self) -> None:
        assert (
            link_router.classify_url("https://x.com/example/status/123456789")
            == LinkKind.social_post
        )

    def test_classify_social_post_urls(self) -> None:
        assert (
            link_router.classify_url("https://www.instagram.com/reel/ABC123/")
            == LinkKind.social_post
        )
        assert (
            link_router.classify_url("https://instagram.com/p/ABC123")
            == LinkKind.social_post
        )
        assert (
            link_router.classify_url("https://twitter.com/example/status/123456789")
            == LinkKind.social_post
        )
        assert (
            link_router.classify_url("https://www.linkedin.com/posts/user_title-123")
            == LinkKind.social_post
        )
        assert (
            link_router.classify_url("https://t.me/channel_name/123")
            == LinkKind.social_post
        )
        assert (
            link_router.classify_url("https://t.me/s/channel_name/123")
            == LinkKind.social_post
        )

    def test_classify_webpage(self) -> None:
        assert (
            link_router.classify_url("https://example.com/article") == LinkKind.webpage
        )

    def test_is_media_file_url(self) -> None:
        assert link_router.is_media_file_url("https://x.com/a.pdf")
        assert not link_router.is_media_file_url(
            "https://drive.google.com/file/d/abc/view"
        )
        assert link_router.is_audio_video_url("https://x.com/a.mp3")


class TestContext:
    def test_should_respond_private(self) -> None:
        event = MessageEvent(chat_type="private", text="hi")
        assert context.should_respond_in_group(event, "bot", 1)

    def test_should_respond_group_mention(self) -> None:
        event = MessageEvent(
            chat_type="supergroup",
            text="@mybot hello",
        )
        assert context.should_respond_in_group(event, "mybot", 99)

    def test_should_not_respond_group_without_mention(self) -> None:
        event = MessageEvent(chat_type="supergroup", text="hello")
        assert not context.should_respond_in_group(event, "mybot", 99)

    def test_should_respond_group_reply_to_bot(self) -> None:
        event = MessageEvent(
            chat_type="supergroup",
            text="hello",
            reply_to=MessageRef(message_id=5, metadata={"sender_id": 42}),
        )
        assert context.should_respond_in_group(event, "mybot", 42)

    def test_should_not_respond_group_reply_to_other_user(self) -> None:
        event = MessageEvent(
            chat_type="group",
            text="hello",
            reply_to=MessageRef(message_id=5, metadata={"sender_id": 7}),
        )
        assert not context.should_respond_in_group(event, "mybot", 42)

    def test_is_media_file_url_excludes_gdrive(self) -> None:
        assert not link_router.is_media_file_url(
            "https://drive.google.com/file/d/abc/view"
        )
        assert link_router.is_media_file_url("https://x.com/a.pdf")

    @pytest.mark.asyncio
    async def test_chat_completion_returns_error_on_failure(self) -> None:
        event = MessageEvent(text="hi")
        with patch(
            "apps.bots.common.context.CompletionClient.complete",
            AsyncMock(side_effect=Exception("down")),
        ):
            result = await context.chat_completion(event, "hi", locale="en")
        assert result

    @pytest.mark.asyncio
    async def test_store_and_fetch_message(self) -> None:
        stored = await context.store_message(
            platform="telegram",
            platform_chat_id="1",
            platform_message_id="10",
            role="user",
            content="hello",
            user_id="u1",
        )
        fetched = await context.get_message_by_platform_id("telegram", "1", "10")
        assert fetched is not None
        assert fetched.content == "hello"
        assert stored.uid == fetched.uid


class TestOnboarding:
    def test_detect_locale_fa_default(self) -> None:
        assert onboarding.detect_locale(None) == "fa"

    def test_detect_locale_en(self) -> None:
        assert onboarding.detect_locale("en-US") == "en"

    def test_typed_phone_rejection(self) -> None:
        assert onboarding.is_typed_phone_rejection("+989121234567")
        assert not onboarding.is_typed_phone_rejection("/start")

    def test_contact_mismatch(self) -> None:
        event = MessageEvent(sender=Sender(id=1))
        assert onboarding.contact_user_id_matches(event, 1)
        assert not onboarding.contact_user_id_matches(event, 2)
        assert not onboarding.contact_user_id_matches(event, 0)
        assert not onboarding.contact_user_id_matches(event, None)
        assert not onboarding.contact_user_id_matches(event, "")

    def test_onboarding_messages(self) -> None:
        assert onboarding.onboarding_success_message("en")
        assert onboarding.contact_mismatch_message("fa")
        assert onboarding.typed_phone_rejection_message("en")


class TestActions:
    def test_map_callback_action(self) -> None:
        assert actions.map_callback_action("summarize") == "summarize"
        assert actions.map_callback_action("unknown") is None

    def test_processing_status_names_the_order(self) -> None:
        from utils.i18n import clear_locale_cache

        clear_locale_cache()
        from utils.i18n import text as i18n_text

        assert actions.processing_status_text("summarize", locale="fa") == i18n_text(
            "messages.processing_named",
            locale="fa",
            action=i18n_text("action_progress.summarize", locale="fa"),
        )
        assert actions.processing_status_text("structure", locale="fa") == i18n_text(
            "messages.processing_named",
            locale="fa",
            action=i18n_text("action_progress.structure", locale="fa"),
        )
        assert actions.processing_text_for_callback("action:quiz", "fa") == i18n_text(
            "messages.processing_named",
            locale="fa",
            action=i18n_text("action_progress.quiz", locale="fa"),
        )
        assert i18n_text("action_progress.summarize", locale="fa") in (
            actions.processing_status_text("summarize", locale="fa", minutes=2)
        )
        assert actions.processing_status_text(None, locale="fa") == i18n_text(
            "messages.processing", locale="fa"
        )

    def test_resolve_translate_target_language_persian_to_english(self) -> None:
        assert (
            actions.resolve_translate_target_language(
                "این یک متن فارسی برای ترجمه است.", "fa"
            )
            == "en"
        )

    def test_resolve_translate_target_language_english_to_persian(self) -> None:
        assert (
            actions.resolve_translate_target_language(
                "This is an English paragraph for translation.", "fa"
            )
            == "fa"
        )

    def test_resolve_translate_target_language_empty_uses_opposite_of_preferred(
        self,
    ) -> None:
        assert actions.resolve_translate_target_language("", "fa") == "en"
        assert actions.resolve_translate_target_language("123 !!!", "en") == "en"

    def test_action_file_name_hint_uses_localized_action_prefix(self) -> None:
        assert (
            actions.action_file_name_hint("structure", "گزارش.md", "fa") == "جزوه-گزارش"
        )
        assert (
            actions.action_file_name_hint("summarize", "lesson.pdf", "en")
            == "summary-lesson.pdf"
        )
        assert actions.action_file_name_hint("quiz", None, "fa") is None

    @pytest.mark.asyncio
    async def test_run_promptic_action(self) -> None:
        with (
            patch(
                "apps.bots.common.actions.PrompticClient.execute",
                AsyncMock(return_value={"uid": "p1"}),
            ) as execute_mock,
            patch("apps.ai.pending_tasks.add", AsyncMock()) as add_mock,
        ):
            result = await actions.run_promptic_action(
                prompt_name="summarize",
                content="text",
                user_id="u1",
                target_language="fa",
                meta_data={"chat_id": 1},
            )
        assert result["uid"] == "p1"
        execute_mock.assert_awaited_once()
        add_mock.assert_awaited_once()


class TestSettings:
    @pytest.mark.asyncio
    async def test_get_user_locale_default(self) -> None:
        assert await settings.get_user_locale("missing-user") == "fa"

    @pytest.mark.asyncio
    async def test_get_user_locale_from_bot_user(self) -> None:
        user = BotUser(
            user_id="u2",
            telegram_user_id="tg2",
            preferred_language="en",
            phone_verified=True,
        )
        await user.save()
        assert await settings.get_user_locale("tg2") == "en"

    @pytest.mark.asyncio
    async def test_set_preferred_language(self) -> None:
        user = BotUser(
            user_id="u1",
            telegram_user_id="tg1",
            usso_user_id="u1",
            preferred_language="fa",
            phone_verified=True,
        )
        await user.save()
        assert not hasattr(settings, "usso_accounts_client")
        updated = await settings.set_preferred_language("tg1", "en")
        assert updated is not None
        assert updated.preferred_language == "en"

    def test_is_allowed_model(self) -> None:
        assert settings.is_allowed_model(settings.DEFAULT_MODEL)
        assert not settings.is_allowed_model("evil/not-a-model")

    @pytest.mark.asyncio
    async def test_set_preferred_model_rejects_non_allowlisted(self) -> None:
        user = BotUser(
            user_id="u-model",
            platform_user_id="tg-model",
            telegram_user_id="tg-model",
            preferred_model=settings.DEFAULT_MODEL,
            phone_verified=True,
        )
        await user.save()
        result = await settings.set_preferred_model("tg-model", "evil/not-a-model")
        assert result is None
        refreshed = await onboarding.get_bot_user("tg-model")
        assert refreshed is not None
        assert refreshed.preferred_model == settings.DEFAULT_MODEL

    @pytest.mark.asyncio
    async def test_get_user_model_falls_back_when_not_allowlisted(self) -> None:
        user = BotUser(
            user_id="u-model2",
            platform_user_id="tg-model2",
            telegram_user_id="tg-model2",
            preferred_model="legacy/disallowed-model",
            phone_verified=True,
        )
        await user.save()
        assert await settings.get_user_model("tg-model2") == settings.DEFAULT_MODEL


class TestBilling:
    @pytest.mark.asyncio
    async def test_fetch_balance(self) -> None:
        with patch(
            "apps.bots.common.billing.SaasClient.get_quota",
            AsyncMock(return_value={"quota": "10", "unit": "coins"}),
        ):
            msg = await billing.fetch_balance("u1", locale="en")
        assert "10" in msg

    @pytest.mark.asyncio
    async def test_fetch_balance_limits_fractional_digits(self) -> None:
        with patch(
            "apps.bots.common.billing.SaasClient.get_quota",
            AsyncMock(return_value={"quota": "12.3456", "unit": "coins"}),
        ):
            msg = await billing.fetch_balance("u1", locale="en")
        assert "12.35" in msg
        assert "12.3456" not in msg

    @pytest.mark.asyncio
    async def test_fetch_balance_error(self) -> None:
        with patch(
            "apps.bots.common.billing.SaasClient.get_quota",
            AsyncMock(side_effect=Exception("down")),
        ):
            msg = await billing.fetch_balance("u1", locale="en")
        assert msg

    @pytest.mark.asyncio
    async def test_fetch_products_page_empty(self) -> None:
        with patch(
            "apps.bots.common.billing.ShopClient.list_products",
            AsyncMock(return_value={"items": [], "total": 0}),
        ):
            msg, products, total = await billing.fetch_products_page(locale="en")
        assert products == []
        assert total == 0
        assert msg

    @pytest.mark.asyncio
    async def test_fetch_products_page_with_items(self) -> None:
        with patch(
            "apps.bots.common.billing.ShopClient.list_products",
            AsyncMock(
                return_value={
                    "items": [{"uid": "p1", "name": "Pack", "unit_price": 10}],
                    "total": 1,
                }
            ),
        ):
            msg, products, total = await billing.fetch_products_page(
                locale="en", page=0
            )
        assert len(products) == 1
        assert total == 1
        assert "1" in msg

    @pytest.mark.asyncio
    async def test_purchase_product(self) -> None:
        with patch(
            "apps.bots.common.billing.ShopClient.purchase",
            AsyncMock(return_value="https://pay.test/checkout"),
        ):
            url = await billing.purchase_product("p1", "u1", "https://t.me/bot")
        assert url.startswith("https://pay")


class TestProductsKeyboard:
    """Regression for the empty-list ReplyMarkupInvalid bug (MIR-54)."""

    def test_empty_products_returns_fallback_row(self) -> None:
        from apps.bots.common.keyboards import products_keyboard

        keyboard = products_keyboard([], 0, 0)
        assert keyboard.rows
        assert all(button.label for row in keyboard.rows for button in row)

    def test_product_label_truncated_to_telegram_limit(self) -> None:
        from apps.bots.common.keyboards import products_keyboard

        keyboard = products_keyboard(
            [{"uid": "p1", "name": "ن" * 100, "unit_price": 10}], 0, 1
        )
        labels = [button.label for row in keyboard.rows for button in row]
        assert labels
        assert all(len(label) <= 64 for label in labels)

    @pytest.mark.asyncio
    async def test_fetch_products_page_builds_nav_for_more_pages(self) -> None:
        from apps.bots.common import billing
        from apps.bots.common.keyboards import products_keyboard

        items = [{"uid": "p1", "name": "P1", "unit_price": 10}]
        with (
            patch(
                "apps.bots.common.billing.ShopClient.list_products",
                AsyncMock(return_value={"items": items, "total": 11}),
            ),
            patch("server.config.Settings.products_per_page", 10),
        ):
            msg, products, total = await billing.fetch_products_page(
                locale="fa", page=0
            )
        keyboard = products_keyboard(products, 0, total)
        callbacks = [b.callback_data for row in keyboard.rows for b in row]
        assert len(products) == 1
        assert "products_page:1" in callbacks
        assert msg


class TestBuyCallback:
    """One-click pay: the buy callback sends the pay URL as an inline button."""

    @staticmethod
    def _ctx(renderer: AsyncMock):
        from apps.bots.common.events import PlatformCapabilities
        from apps.bots.common.handler_context import BotRuntimeContext

        return BotRuntimeContext(
            bot_name="bot",
            platform="telegram",
            renderer=renderer,
            capabilities=PlatformCapabilities(),
        )

    @staticmethod
    def _event():
        from apps.bots.common.events import CallbackEvent

        return CallbackEvent(
            chat_id=1,
            message_id=2,
            callback_id="cb1",
            data="buy:p1",
            sender=Sender(id="tg1"),
        )

    @pytest.mark.asyncio
    async def test_buy_success_sends_pay_url_button(self) -> None:
        from apps.bots.common.callbacks.billing import handle_billing_callback
        from apps.bots.common.keyboards import InlineKeyboard

        renderer = AsyncMock()
        ctx = self._ctx(renderer)
        pay_url = "https://gateway.zibal.ir/start/123"
        with (
            patch(
                "apps.bots.common.callbacks.billing.require_verified_callback",
                AsyncMock(return_value=("u1", MagicMock())),
            ),
            patch(
                "apps.bots.common.callbacks.billing.billing.purchase_product",
                AsyncMock(return_value=pay_url),
            ),
            patch(
                "apps.bots.common.callbacks.billing.bot_return_url",
                return_value="https://t.me/b",
            ),
        ):
            assert await handle_billing_callback("buy:p1", self._event(), ctx, "fa")

        renderer.send_inline_text.assert_awaited()
        keyboard: InlineKeyboard = renderer.send_inline_text.await_args.args[2]
        urls = [b.url for row in keyboard.rows for b in row]
        assert pay_url in urls

    @pytest.mark.asyncio
    async def test_buy_failure_sends_error_text(self) -> None:
        from apps.bots.common.callbacks.billing import handle_billing_callback
        from utils.i18n import text as i18n_text

        renderer = AsyncMock()
        ctx = self._ctx(renderer)
        with (
            patch(
                "apps.bots.common.callbacks.billing.require_verified_callback",
                AsyncMock(return_value=("u1", MagicMock())),
            ),
            patch(
                "apps.bots.common.callbacks.billing.billing.purchase_product",
                AsyncMock(side_effect=RuntimeError("gateway down")),
            ),
            patch(
                "apps.bots.common.callbacks.billing.bot_return_url",
                return_value="https://t.me/b",
            ),
        ):
            assert await handle_billing_callback("buy:p1", self._event(), ctx, "fa")

        renderer.send_inline_text.assert_not_awaited()
        sent = [c.args[1] for c in renderer.send_text.await_args_list]
        assert i18n_text("messages.purchase_error", locale="fa") in sent


class TestSafeFilename:
    """
    Require `_safe_filename` to strip URL-breaking characters.

    Spaces and similar characters break strict URL validators
    (e.g. Soniox's audio_url pattern) once the media service embeds the raw
    filename in a public URL path segment.
    """

    def test_strips_spaces_and_keeps_extension(self) -> None:
        name = media_flow._safe_filename(
            "audio", "War report66 mohammadi 304405 part2.mp3"
        )
        assert " " not in name
        assert name.endswith(".mp3")
        assert name == "War_report66_mohammadi_304405_part2.mp3"

    def test_strips_parens_quotes_and_other_unsafe_chars(self) -> None:
        name = media_flow._safe_filename("document", 'weird (name) "quoted".pdf')
        assert name == "weird_name_quoted.pdf"

    def test_persian_title_with_inner_dot_does_not_become_dotdot_pdf(self) -> None:
        name = media_flow._safe_filename("document", "مستند کامل درگاه. آخرین نسخه.pdf")
        assert name != "..pdf"
        assert not name.startswith("..")
        assert name.startswith("document_")
        assert name.endswith(".pdf")

    def test_attachment_hint_keeps_persian_inner_dot_title(self) -> None:
        original = "مستند کامل درگاه. آخرین نسخه.pdf"
        assert media_flow._attachment_name_hint(original) == original

    def test_attachment_hint_rejects_extension_only_leftovers(self) -> None:
        assert media_flow._attachment_name_hint("..pdf") is None
        assert media_flow._attachment_name_hint(".pdf") is None
        assert media_flow._attachment_name_hint("pdf") is None
        assert media_flow._attachment_name_hint("  .  .pdf") is None

    def test_generates_fallback_name_when_stem_is_entirely_unsafe(self) -> None:
        name = media_flow._safe_filename("photo", "____.jpg")
        assert name.startswith("photo_")
        assert name.endswith(".jpg")

    def test_no_extension_still_sanitized(self) -> None:
        name = media_flow._safe_filename("document", "no extension here")
        assert name == "no_extension_here"

    def test_empty_name_falls_back_to_generated_name(self) -> None:
        name = media_flow._safe_filename("voice", "")
        assert name.startswith("voice_")
        assert name.endswith(".ogg")

    def test_safe_ascii_name_is_left_untouched(self) -> None:
        name = media_flow._safe_filename("document", "report_final-v2.docx")
        assert name == "report_final-v2.docx"


class TestMediaFlow:
    def test_toolkit_task_meta(self) -> None:
        event = MessageEvent(
            chat_id=1,
            message_id=2,
            sender=Sender(id=3),
        )
        meta = media_flow.toolkit_task_meta(
            event=event,
            bot_name="bot",
            response_message_id=2,
            content_type="document",
            user_id="u1",
        )
        assert meta["chat_id"] == 1
        assert meta["bot_name"] == "bot"

    @pytest.mark.asyncio
    async def test_submit_file_bytes_preserves_unicode_attachment_name_hint(
        self,
    ) -> None:
        original_name = "دیدار با آقامرتضی سرهنگی - ۴ مهر ۴۰۴.aac"
        event = MessageEvent(chat_id=1, message_id=2, sender=Sender(id=3))
        with (
            patch(
                "apps.bots.common.media_flow.upload_bytes",
                AsyncMock(return_value="https://media.test/audio.aac"),
            ) as upload,
            patch(
                "apps.bots.common.media_flow.submit_transcribe_url",
                AsyncMock(return_value=None),
            ) as submit,
        ):
            await media_flow.submit_file_bytes(
                event=event,
                bot_name="bot",
                file_bytes=b"audio",
                file_name=original_name,
                response_message_id=2,
                content_type="audio",
                user_id="u1",
                caption_metadata="forwarded audio",
            )

        upload_name = upload.await_args.args[1]
        meta = submit.await_args.args[2]
        assert upload_name.isascii()
        assert upload_name.startswith("audio_")
        assert meta["file_name_hint"] == original_name
        assert meta["caption_metadata"] == "forwarded audio"

    @pytest.mark.asyncio
    async def test_submit_ocr_url(self) -> None:
        with patch(
            "apps.bots.common.media_flow.OCRClient.submit",
            AsyncMock(return_value={"uid": "ocr-1"}),
        ):
            uid = await media_flow.submit_ocr_url(
                "https://x.com/a.pdf", "u1", {"chat_id": 1}
            )
        assert uid == "ocr-1"

    @pytest.mark.asyncio
    async def test_submit_transcribe_url(self) -> None:
        with patch(
            "apps.bots.common.media_flow.TranscribeClient.submit",
            AsyncMock(return_value={"uid": "tr-1"}),
        ):
            uid = await media_flow.submit_transcribe_url(
                "https://x.com/a.ogg", "u1", {"chat_id": 1}
            )
        assert uid == "tr-1"

    @pytest.mark.asyncio
    async def test_webhook_url_for(self) -> None:
        url = media_flow.webhook_url_for("ocr_webhook")
        assert "ocr" in url

    @pytest.mark.asyncio
    async def test_webhook_url_for_uses_internal_origin_when_set(self) -> None:
        with patch.object(
            media_flow.Settings, "internal_webhook_origin", "http://bot:8000"
        ):
            url = media_flow.webhook_url_for("ocr_webhook")
        assert url.startswith("http://bot:8000/api/bot/v1/")
        assert "ocr" in url

    @pytest.mark.asyncio
    async def test_webhook_url_for_defaults_to_public_origin(self) -> None:
        with patch.object(media_flow.Settings, "internal_webhook_origin", ""):
            url = media_flow.webhook_url_for("ocr_webhook")
        assert url.startswith(f"https://{media_flow.Settings.root_url}/")

    @pytest.mark.asyncio
    async def test_submit_youtube_registers_pending(self) -> None:
        with (
            patch(
                "apps.bots.common.media_flow.YoutubeClient.submit",
                AsyncMock(return_value={"uid": "yt-1"}),
            ),
            patch(
                "apps.ai.pending_tasks.add",
                AsyncMock(),
            ) as add_mock,
        ):
            uid = await media_flow.submit_youtube(
                "https://youtu.be/abcdefghijk",
                "u1",
                {"chat_id": 1},
            )
        assert uid == "yt-1"
        add_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_save_artifact(self) -> None:
        artifact = await media_flow.save_artifact(
            user_id="u1",
            source_type="ocr",
            content="extracted",
        )
        assert artifact.content == "extracted"


class TestTaskPoller:
    @pytest.mark.asyncio
    async def test_handle_completed_ocr_task(self) -> None:
        from apps.ai.task_poller import _handle_completed_task

        task = {
            "task_uid": "ocr-1",
            "task_type": "ocr",
            "meta_data": {"chat_id": 1, "bot_name": "b", "message_id": 2},
        }
        with (
            patch(
                "apps.ai.clients.OCRClient.get_result",
                AsyncMock(return_value="text"),
            ),
            patch("apps.ai.routes._deliver_result", AsyncMock()) as deliver,
            patch("apps.ai.pending_tasks.remove", AsyncMock()),
        ):
            await _handle_completed_task(task)
        deliver.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_notify_timeout(self) -> None:
        from apps.ai.task_poller import _notify_timeout

        task = {
            "task_uid": "ocr-2",
            "meta_data": {"chat_id": 1, "bot_name": "b", "message_id": 2},
        }
        renderer = AsyncMock()
        with (
            patch(
                "apps.bots.common.renderer_registry.get_renderer",
                return_value=renderer,
            ),
            patch("apps.ai.pending_tasks.remove", AsyncMock()),
        ):
            await _notify_timeout(task)
        renderer.edit_message.assert_awaited_once()


class TestBale:
    @pytest.mark.asyncio
    async def test_bale_webhook_message(self, client) -> None:
        import asyncio

        payload = {
            "message": {
                "message_id": 1,
                "text": "/help",
                "chat": {"id": 100, "type": "private"},
                "from": {"id": 1, "first_name": "Test"},
            }
        }
        scheduled: list[asyncio.Task] = []

        def schedule(coro: object, **kwargs: object) -> asyncio.Task:
            task = asyncio.get_running_loop().create_task(coro, **kwargs)
            scheduled.append(task)
            return task

        with (
            patch("apps.bots.bale.routes.asyncio.create_task", side_effect=schedule),
            patch(
                "apps.bots.bale.routes.handle_bale_update",
                AsyncMock(),
            ) as handle_mock,
        ):
            resp = await client.post(
                "/bale/webhook/test_bot",
                json=payload,
                headers={"x-api-key": "test-webhook-key"},
            )
            if scheduled:
                await scheduled[0]
        assert resp.status_code == 200
        handle_mock.assert_awaited_once()

    def test_normalize_bale_message(self) -> None:
        from apps.bots.bale.normalizer import normalize_bale_message

        event = normalize_bale_message(
            {
                "message_id": 1,
                "text": "hi",
                "chat": {"id": 10},
                "from": {"id": 2},
            },
            "bot",
        )
        assert event.platform == "bale"
        assert event.text == "hi"


class TestWebhookErrors:
    @pytest.mark.asyncio
    async def test_notify_task_error(self) -> None:
        from apps.ai.routes import TaskWebhookPayload, _notify_task_error

        meta = {"chat_id": 1, "bot_name": "b", "message_id": 2}
        payload = TaskWebhookPayload(
            uid="t1",
            task_status="error",
            meta_data={},
            task_report="failed",
        )
        renderer = AsyncMock()
        with (
            patch("apps.ai.routes.get_renderer", return_value=renderer),
            patch("apps.ai.pending_tasks.remove", AsyncMock()),
            patch(
                "apps.ai.pending_tasks.get",
                AsyncMock(return_value={"meta_data": meta}),
            ),
        ):
            await _notify_task_error(payload)
        renderer.edit_message.assert_awaited_once()
