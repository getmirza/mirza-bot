"""Every delivered file has a real title (owner's rule, 2026-10-31)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common import actions, notes
from apps.bots.common.context import _delivery_meta_from_artifact
from apps.bots.common.delivery import deliver_result, resolve_result_base_name
from apps.bots.common.meaningful_name import is_meaningful_name
from apps.bots.common.titles import result_title

# Names seen in production or made by phones and messengers. The Qalam app
# keeps the same list; change both together.
MACHINE_NAMES = [
    None,
    "",
    "   ",
    "1_29557804516.mp3",  # the owner's transcription on 2026-10-31
    "1730392022.ogg",
    "2026-10-31 15.10",
    "۱۴۰۵-۰۸-۰۹ ۱۵:۱۰",
    "voice.ogg",
    "voice",
    "voice_2026-10-31_15-10-22.ogg",
    "audio_2026-10-31_15-10-22.mp3",
    "file_12.pdf",
    "document",
    "video",
    "video_20261031_151022.mp4",
    "AUD-20261031-WA0003.opus",
    "PTT-20261031-WA0001.opus",
    "REC20261031151022.m4a",
    "Recording 12.m4a",
    "New Recording.m4a",
    "New Recording 3",
    "WhatsApp Audio 2026-10-31 at 15.10.22.ogg",
    "IMG_20261031_151022.jpg",
    "VID-20190806-WA0007.mp4",
    "Screenshot_20261031-151022_Chrome.png",
    "360p.mp4",
    "3f2a9c1e-4b2a-4d6e-9f10-2c3b4a5d6e7f.mp3",
    "a1b2c3d4e5f6a7b8.ogg",
    "BQACAgQAAxkBAAIBc2ZkX9.ogg",
    "ضبط 2026-10-31 15.10",
    "ضبط ۱۴۰۵-۰۸-۰۹ ۱۵.۱۰.m4a",
    "جزوه-voice",
    "جزوه-1_29557804516",
    "x.pdf",
    "transcript",
    "webpage",
    "youtube_dQw4w9WgXcQ",
    # The Qalam app's cases (mirza-flow FileNames.kt).
    "2026-10-31 15.10.m4a",
    "voice_2026-10-31.oga",
    "file_23.oga",
    "AUD-20261031-WA0004.opus",
    "PTT-20261031-WA0012.opus",
    "WhatsApp Audio 2026-10-31 at 15.10.22.mpeg",
    "New Recording 3.m4a",
    "REC20261031151022.mp3",
    "PXL_20261031_120000.mp4",
    "IMG_4471.jpg",
    "Screenshot_20261031-151022.png",
    "document.pdf",
    "a3f9b2c4d5e6f708.wav",
    "ضبط 2026-10-31 15.10.ogg",
    "ویس ۱۲.ogg",
    "x.m4a",
]

REAL_NAMES = [
    "جلسه با تیم فروش.m4a",
    "جلسه",
    "گزارش فصل سوم.pdf",
    "کتابچه راهنمای کاربران سامانه ضوابط تجاری ایران_v3.1.pdf",
    "98-9-14حقیقیت  نماز ـ جلسه اول.mp3",
    "عفونی - UTI - دکتر سلامی - ۱۴۰۵.۰۷.۰۱.mp4",
    "Mr. Ghane(00989131589703)_20261028212605.mp3",
    "[025] [MW] The Shepherd Wizard [@Manhwa_Weebs].pdf",
    "How Transformers Work - Lecture 3",
    "Oh, oh",
    "ترجمه-Oh, oh",
    "جزوه-جلسه با تیم فروش",
    "پاک‌نویس جلسه",
    "Voice of America interview.mp3",
    "ضبط جلسه هیئت مدیره",
    # The Qalam app's cases (mirza-flow FileNames.kt).
    "کلاس آمار - جلسه ۳.ogg",
    "Team sync notes.m4a",
    "ویس جلسهٔ هیئت مدیره.ogg",
    "Interview with Sara 2026.mp3",
    "درگاه. آخرین نسخه.pdf",
]


@pytest.mark.parametrize("name", MACHINE_NAMES)
def test_machine_made_names_are_not_titles(name: str | None) -> None:
    assert is_meaningful_name(name) is False


@pytest.mark.parametrize("name", REAL_NAMES)
def test_real_names_are_kept(name: str) -> None:
    assert is_meaningful_name(name) is True


_TRANSCRIPT = "۱۲۳۴۵\n\nامروز دربارهٔ بودجهٔ سال بعد و سهم بازاریابی صحبت کردیم."


class TestResultTitle:
    async def test_real_hint_wins_without_model_call(self) -> None:
        suggest = AsyncMock()
        with patch("apps.bots.common.titles.suggest_result_title", suggest):
            title = await result_title(_TRANSCRIPT, hint="جلسه با تیم فروش.m4a")
        assert title == "جلسه با تیم فروش.m4a"
        suggest.assert_not_awaited()

    async def test_machine_hint_gets_model_title(self) -> None:
        suggest = AsyncMock(return_value="بودجه بازاریابی سال بعد")
        with patch("apps.bots.common.titles.suggest_result_title", suggest):
            title = await result_title(_TRANSCRIPT, hint="1_29557804516.mp3")
        assert title == "بودجه بازاریابی سال بعد"

    async def test_model_failure_uses_first_meaningful_line(self) -> None:
        with patch(
            "apps.bots.common.titles.suggest_result_title",
            AsyncMock(return_value=None),
        ):
            title = await result_title(_TRANSCRIPT, hint="1_29557804516.mp3")
        # The opening "۱۲۳۴۵" is skipped: a raw number never shows.
        assert title == "امروز دربارهٔ بودجهٔ"

    async def test_model_timeout_uses_content(self) -> None:
        async def slow(*_args: object, **_kwargs: object) -> str:
            raise TimeoutError

        with patch("apps.bots.common.titles.suggest_result_title", slow):
            title = await result_title(_TRANSCRIPT, hint="voice.ogg")
        assert title == "امروز دربارهٔ بودجهٔ"


def test_sync_fallback_never_returns_a_machine_hint() -> None:
    assert resolve_result_base_name(hint="voice.ogg", content=_TRANSCRIPT) == (
        "امروز دربارهٔ بودجهٔ"
    )
    assert resolve_result_base_name(hint="جلسه.m4a", content=_TRANSCRIPT) == (
        "جلسه.m4a"
    )
    assert resolve_result_base_name(hint=None, content="۱۲۳\n۴۵۶") == "document"


def _renderer() -> AsyncMock:
    renderer = AsyncMock()
    renderer.platform = "telegram"
    renderer.send_document.return_value = SimpleNamespace(id=7)
    renderer.send_inline_text.return_value = SimpleNamespace(id=7)
    renderer.send_rich_text.return_value = SimpleNamespace(id=7)
    return renderer


class TestDeliveryPath:
    async def test_numeric_transcription_name_becomes_topic_title(self) -> None:
        """The owner's case: "1_29557804516.mp3" came back as the title."""
        renderer = _renderer()
        upload = AsyncMock(return_value=("https://media/f/1", "1"))
        with (
            patch(
                "apps.bots.common.titles.suggest_result_title",
                AsyncMock(return_value="بودجه بازاریابی سال بعد"),
            ),
            patch("apps.bots.common.delivery.MediaClient.upload_with_id", upload),
        ):
            outcome = await deliver_result(
                renderer,
                chat_id=1,
                message_id=2,
                result=_TRANSCRIPT + ("\n\nادامه." * 900),
                content_type="voice",
                user_id="u1",
                file_name_hint="1_29557804516.mp3",
            )

        assert outcome.base_name == "بودجه بازاریابی سال بعد"
        uploaded_name = upload.await_args.args[1]
        assert uploaded_name == "بودجه بازاریابی سال بعد.md"

    async def test_short_rich_result_names_its_copy_too(self) -> None:
        renderer = _renderer()
        upload = AsyncMock(return_value=("https://media/f/1", "1"))
        with (
            patch(
                "apps.bots.common.titles.suggest_result_title",
                AsyncMock(return_value="بودجه بازاریابی"),
            ),
            patch("apps.bots.common.delivery.MediaClient.upload_with_id", upload),
        ):
            outcome = await deliver_result(
                renderer,
                chat_id=1,
                message_id=2,
                result=_TRANSCRIPT,
                content_type="voice",
                user_id="u1",
                file_name_hint="voice.ogg",
            )

        assert outcome.base_name == "بودجه بازاریابی"
        assert upload.await_args.args[1] == "بودجه بازاریابی.md"

    async def test_real_name_is_kept(self) -> None:
        renderer = _renderer()
        suggest = AsyncMock()
        upload = AsyncMock(return_value=("https://media/f/1", "1"))
        with (
            patch("apps.bots.common.titles.suggest_result_title", suggest),
            patch("apps.bots.common.delivery.MediaClient.upload_with_id", upload),
        ):
            await deliver_result(
                renderer,
                chat_id=1,
                message_id=2,
                result=_TRANSCRIPT,
                content_type="voice",
                user_id="u1",
                file_name_hint="جلسه با تیم فروش.m4a",
            )

        suggest.assert_not_awaited()
        assert upload.await_args.args[1] == "جلسه با تیم فروش.md"


def test_convert_menu_uses_title_when_original_is_machine_made() -> None:
    artifact = SimpleNamespace(
        meta_data={},
        source_type="voice",
        media_url=None,
        original_name="1_29557804516.mp3",
        base_name="بودجه بازاریابی",
    )
    assert _delivery_meta_from_artifact(artifact)["file_name_hint"] == (
        "بودجه بازاریابی"
    )
    artifact.original_name = "جلسه با تیم فروش.m4a"
    assert _delivery_meta_from_artifact(artifact)["file_name_hint"] == (
        "جلسه با تیم فروش.m4a"
    )


def test_action_prefix_needs_a_real_source_name() -> None:
    assert actions.action_file_name_hint("structure", "1_29557804516", "fa") is None
    assert actions.action_file_name_hint("structure", "voice", "fa") is None
    assert actions.action_file_name_hint("structure", "جلسه فروش", "fa") == (
        "جزوه-جلسه فروش"
    )


class TestSavedNoteTitle:
    def test_derive_title_skips_machine_names_and_numbers(self) -> None:
        assert notes.derive_title(_TRANSCRIPT, "voice") == (
            "امروز دربارهٔ بودجهٔ سال بعد و سهم بازاریابی صحبت کردیم."
        )
        assert notes.derive_title("۱۲۳\nجلسه فروش", None) == "جلسه فروش"

    async def test_note_without_real_name_gets_model_title(self) -> None:
        with patch(
            "apps.bots.common.titles.suggest_result_title",
            AsyncMock(return_value="بودجه بازاریابی"),
        ):
            title = await notes.note_title(
                _TRANSCRIPT, "1_29557804516", user_id="u1", workspace_id="u1"
            )
        assert title == "بودجه بازاریابی"

    async def test_note_keeps_real_name(self) -> None:
        suggest = AsyncMock()
        with patch("apps.bots.common.titles.suggest_result_title", suggest):
            title = await notes.note_title(
                _TRANSCRIPT, "جلسه فروش", user_id="u1", workspace_id="u1"
            )
        assert title == "جلسه فروش"
        suggest.assert_not_awaited()
