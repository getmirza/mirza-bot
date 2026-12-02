"""Topical result naming, wrapper cleanup, and the collapsing main menu."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common import keyboards as kb
from apps.bots.common.delivery import deliver_result, strip_wrapping_separators
from apps.bots.common.titles import (
    _clean_title,
    document_h1_title,
    suggest_result_title,
)

_STORY = (
    "دیشب با یکی از دوستانم که در صنعت مرغ فعالیت می‌کند شام می‌خوردم.\n\n"
    "مرغ‌داران مرغ‌هایشان را از کجا می‌آورند؟"
)


class TestCleanTitle:
    def test_strips_quotes_label_and_punctuation(self) -> None:
        assert _clean_title("عنوان: «انحصار جهانی نژاد مرغ».\n") == (
            "انحصار جهانی نژاد مرغ"
        )

    def test_caps_words(self) -> None:
        assert _clean_title("one two three four five six seven eight nine") == (
            "one two three four five six seven eight"
        )

    def test_empty_is_none(self) -> None:
        assert _clean_title("  \n ") is None


class TestDocumentH1Title:
    def test_uses_short_opening_h1(self) -> None:
        assert document_h1_title("# Harness Engineering\n\nbody") == (
            "Harness Engineering"
        )

    def test_ignores_h2_and_plain_openings(self) -> None:
        assert document_h1_title("## Section\n\nbody") is None
        assert document_h1_title(_STORY) is None


class TestSuggestResultTitle:
    async def test_asks_light_model_for_topic(self) -> None:
        complete = AsyncMock(return_value="«انحصار جهانی نژاد مرغ»")
        with patch("apps.bots.common.titles.CompletionClient.complete", complete):
            title = await suggest_result_title(_STORY, user_id="u1")

        assert title == "انحصار جهانی نژاد مرغ"
        assert complete.await_args.kwargs["audit_source"] == "result_title"

    async def test_h1_skips_model(self) -> None:
        complete = AsyncMock()
        with patch("apps.bots.common.titles.CompletionClient.complete", complete):
            title = await suggest_result_title("# Clear Title\n\nbody")

        assert title == "Clear Title"
        complete.assert_not_awaited()

    async def test_model_failure_returns_none(self) -> None:
        complete = AsyncMock(side_effect=RuntimeError("down"))
        with patch("apps.bots.common.titles.CompletionClient.complete", complete):
            assert await suggest_result_title(_STORY) is None

    async def test_no_credits_is_quiet(self) -> None:
        # MIRZA-BOT-1U: a user on the free model has no credits for the paid
        # title call. That is expected, not an error: no ERROR log (alert).
        from apps.ai.clients import InsufficientCreditsError

        complete = AsyncMock(side_effect=InsufficientCreditsError())
        with (
            patch("apps.bots.common.titles.CompletionClient.complete", complete),
            patch("apps.bots.common.titles.logger") as logger,
        ):
            assert await suggest_result_title(_STORY) is None

        logger.exception.assert_not_called()
        logger.error.assert_not_called()


class TestStripWrappingSeparators:
    def test_removes_echoed_prompt_fence(self) -> None:
        assert strip_wrapping_separators("---\nمتن\n\nادامه\n---") == "متن\n\nادامه"

    def test_removes_leading_fence(self) -> None:
        assert strip_wrapping_separators("---\nمتن") == "متن"

    def test_keeps_inner_dividers(self) -> None:
        text = "# T\n\n---\n\nbody"
        assert strip_wrapping_separators(text) == text


def _renderer() -> AsyncMock:
    renderer = AsyncMock()
    renderer.platform = "telegram"
    renderer.send_document.return_value = SimpleNamespace(id=7)
    renderer.send_inline_text.return_value = SimpleNamespace(id=7)
    return renderer


class TestDeliveryNaming:
    @pytest.fixture(autouse=True)
    def _file_path(self):
        """Check the file path; rich Telegram messages would skip it."""
        from apps.bots.common import delivery

        with patch.object(delivery.Settings, "telegram_rich_enabled", False):
            yield

    async def test_long_result_file_gets_topical_name(self) -> None:
        renderer = _renderer()
        long_story = _STORY + ("\n\nادامهٔ ماجرا." * 600)
        with (
            patch(
                "apps.bots.common.titles.suggest_result_title",
                AsyncMock(return_value="انحصار جهانی نژاد مرغ"),
            ),
            patch(
                "apps.bots.common.delivery.MediaClient.upload_with_id",
                AsyncMock(return_value=("https://media/f/1", "1")),
            ),
        ):
            outcome = await deliver_result(
                renderer,
                chat_id=1,
                message_id=2,
                result="---\n" + long_story + "\n---",
                content_type="promptic",
                user_id="u1",
            )

        kwargs = renderer.send_document.await_args.kwargs
        assert kwargs["file_name"] == "انحصار جهانی نژاد مرغ.md"
        assert not kwargs["file_data"].decode().startswith("---")
        assert outcome.base_name == "انحصار جهانی نژاد مرغ"

    async def test_user_hint_wins_without_model_call(self) -> None:
        renderer = _renderer()
        suggest = AsyncMock()
        with (
            patch("apps.bots.common.titles.suggest_result_title", suggest),
            patch(
                "apps.bots.common.delivery.MediaClient.upload_with_id",
                AsyncMock(return_value=("https://media/f/1", "1")),
            ),
        ):
            await deliver_result(
                renderer,
                chat_id=1,
                message_id=2,
                result="x" * 5000,
                content_type="document",
                user_id="u1",
                file_name_hint="گزارش فصل سوم.pdf",
            )

        suggest.assert_not_awaited()
        assert renderer.send_document.await_args.kwargs["file_name"] == (
            "گزارش فصل سوم.md"
        )

    async def test_plain_chat_reply_does_not_call_model(self) -> None:
        renderer = _renderer()
        renderer.send_text.return_value = SimpleNamespace(id=7)
        suggest = AsyncMock()
        with patch("apps.bots.common.titles.suggest_result_title", suggest):
            await deliver_result(
                renderer,
                chat_id=1,
                message_id=2,
                result="short answer",
                content_type="chat",
                user_id="u1",
                include_actions=False,
            )

        suggest.assert_not_awaited()


def test_main_menu_collapses_after_use() -> None:
    assert kb.main_menu_keyboard().one_time is True


@pytest.mark.parametrize("keyboard", [kb.main_menu_keyboard()])
def test_telegram_markup_is_one_time(keyboard: kb.ReplyKeyboard) -> None:
    from apps.bots.telegram.renderer import _reply_markup

    assert _reply_markup(keyboard).one_time_keyboard is True


def test_provider_title_names_transcribed_x_post() -> None:
    from apps.ai.routes import _apply_provider_file_name
    from apps.ai.schemas import TaskWebhookPayload

    meta: dict = {}
    payload = TaskWebhookPayload.model_construct(
        uid="t1", provider_meta={"title": "Harness Engineering"}
    )
    _apply_provider_file_name(meta, payload, "voice")

    assert meta["file_name_hint"] == "Harness Engineering"


def test_voice_without_provider_title_keeps_no_hint() -> None:
    from apps.ai.routes import _apply_provider_file_name
    from apps.ai.schemas import TaskWebhookPayload

    meta: dict = {}
    payload = TaskWebhookPayload.model_construct(uid="t1", provider_meta={})
    _apply_provider_file_name(meta, payload, "voice")

    assert "file_name_hint" not in meta
