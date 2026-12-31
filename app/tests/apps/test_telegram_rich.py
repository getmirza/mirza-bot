"""Telegram rich messages: eligibility, fallback, renderer call and audit proxy."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common import delivery
from apps.bots.common import keyboards as kb
from apps.bots.common.delivery import is_mostly_rtl, rich_eligible
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.message_log import LoggingRenderer
from apps.bots.telegram.renderer import KurigramEventRenderer


class RichRenderer:
    platform = "telegram"

    def __init__(self, *, rich_error: Exception | None = None) -> None:
        self.rich: list[dict] = []
        self.inline: list[tuple] = []
        self.rich_error = rich_error

    async def send_rich_text(self, chat_id, markdown, reply_to=None, inline_keyboard=None, *, is_rtl=False):
        if self.rich_error:
            raise self.rich_error
        self.rich.append(
            {"chat": chat_id, "md": markdown, "reply_to": reply_to,
             "kb": inline_keyboard, "rtl": is_rtl}
        )
        return SimpleNamespace(id=777)

    async def send_inline_text(self, chat_id, text_value, inline_keyboard, reply_to=None):
        self.inline.append((chat_id, text_value))
        return SimpleNamespace(id=555)

    async def send_text(self, chat_id, text_value, reply_to=None, reply_keyboard=None):
        self.inline.append((chat_id, text_value))
        return SimpleNamespace(id=556)

    async def delete_message(self, chat_id, message_id) -> None:
        pass

    async def send_document(self, **kwargs):
        self.document = kwargs
        return SimpleNamespace(id=888)


def _on(**overrides: object):
    values = {"telegram_rich_enabled": True, "telegram_rich_max_bytes": 30000, **overrides}
    return patch.multiple(delivery.Settings, **values)


# --- eligibility ------------------------------------------------------------


def test_disabled_by_default_flag() -> None:
    with _on(telegram_rich_enabled=False):
        assert not rich_eligible(RichRenderer(), "hello")


def test_only_telegram_renderers_with_rich_support() -> None:
    bale = RichRenderer()
    bale.platform = "bale"
    plain = SimpleNamespace(platform="telegram")
    with _on():
        assert rich_eligible(RichRenderer(), "hello")
        assert not rich_eligible(bale, "hello")
        assert not rich_eligible(plain, "hello")


def test_limit_is_utf8_bytes_not_characters() -> None:
    persian = "سلام" * 5000  # 20,000 characters, 2 bytes each = 40,000 bytes
    assert len(persian) < 30000 < len(persian.encode())
    with _on():
        assert not rich_eligible(RichRenderer(), persian)
        assert rich_eligible(RichRenderer(), "a" * 30000)
        assert not rich_eligible(RichRenderer(), "a" * 30001)
        assert not rich_eligible(RichRenderer(), "")


def test_free_fallback_results_keep_the_html_path() -> None:
    with _on():
        assert not rich_eligible(RichRenderer(), "hello", free_fallback=True)


def test_rtl_detection() -> None:
    assert is_mostly_rtl("این یک متن فارسی طولانی برای آزمون است و فقط one word انگلیسی دارد")
    assert not is_mostly_rtl("This is mostly English text with a single یک کلمه")
    assert not is_mostly_rtl("12345 !!!")


# --- delivery ---------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "a"])
async def test_utf8_boundary_selects_rich_or_one_markdown_file(suffix):
    renderer = RichRenderer()
    body = "س" * 15000 + suffix
    with _on(), patch.object(
        delivery.MediaClient, "upload_with_id", AsyncMock(return_value=("u", "f"))
    ):
        outcome = await delivery.deliver_result(
            renderer, chat_id=1, message_id=9, result=body,
            content_type="voice", user_id="u1",
        )
    assert renderer.inline == []
    if suffix:
        assert renderer.rich == []
        assert renderer.document["file_data"] == body.encode("utf-8")
        assert renderer.document["file_name"].endswith(".md")
        assert renderer.document["reply_to"] == 9
        assert outcome.message_id == 888
    else:
        assert renderer.rich[0]["md"] == body
        assert outcome.message_id == 777


@pytest.mark.asyncio
async def test_long_telegram_result_goes_out_as_one_rich_message_not_a_file() -> None:
    renderer = RichRenderer()
    text_value = "## جلسه\n" + ("متن طولانی " * 1000)  # well over 4096 characters
    assert len(text_value) > delivery.FILE_THRESHOLD
    with (
        _on(),
        patch.object(delivery.MediaClient, "upload_with_id", AsyncMock(return_value=("u", "f"))),
    ):
        outcome = await delivery.deliver_result(
            renderer, chat_id=1, message_id=9, result=text_value,
            content_type="voice", user_id="u1", processing_message_id=3,
        )
    assert renderer.inline == []
    sent = renderer.rich[0]
    assert sent["md"] == text_value and sent["reply_to"] == 9 and sent["rtl"] is True
    assert any(b.callback_data == "note:save" for r in sent["kb"].rows for b in r)
    assert outcome.message_id == 777 and outcome.media_url == "u"


@pytest.mark.asyncio
async def test_rich_failure_falls_back_to_html_path() -> None:
    renderer = RichRenderer(rich_error=RuntimeError("METHOD_NOT_SUPPORTED"))
    with _on(), patch.object(delivery.MediaClient, "upload_with_id", AsyncMock(return_value=("u", "f"))):
        outcome = await delivery.deliver_result(
            renderer, chat_id=1, message_id=9, result="short answer\n\n| a |\n|---|\n| 1 |",
            content_type="text", user_id="u1",
        )
    assert renderer.rich == []
    assert renderer.inline and "short answer" in renderer.inline[0][1]
    assert outcome.message_id == 555


@pytest.mark.asyncio
async def test_flag_off_keeps_existing_behaviour() -> None:
    renderer = RichRenderer()
    with _on(telegram_rich_enabled=False), patch.object(
        delivery.MediaClient, "upload_with_id", AsyncMock(return_value=("u", "f"))
    ):
        await delivery.deliver_result(
            renderer, chat_id=1, message_id=9, result="short answer",
            content_type="text", user_id="u1",
        )
    assert renderer.rich == [] and renderer.inline


@pytest.mark.asyncio
async def test_viewer_upload_failure_does_not_lose_the_sent_message() -> None:
    renderer = RichRenderer()
    with _on(), patch.object(
        delivery.MediaClient, "upload_with_id", AsyncMock(side_effect=RuntimeError("media down"))
    ):
        outcome = await delivery.deliver_result(
            renderer, chat_id=1, message_id=9, result="| a |\n|---|\n| 1 |",
            content_type="text", user_id="u1",
        )
    assert outcome.message_id == 777 and outcome.media_url is None


# --- renderer and audit proxy -------------------------------------------------


@pytest.mark.asyncio
async def test_kurigram_renderer_calls_send_rich_message_with_markdown() -> None:
    client = MagicMock()
    client.send_rich_message = AsyncMock(return_value=SimpleNamespace(id=1))
    renderer = KurigramEventRenderer(client)
    keyboard = InlineKeyboard(rows=[[InlineButton("x", callback_data="note:save")]])
    await renderer.send_rich_text("42", "# T\n\n| a | b |\n|---|---|\n| 1 | 2 |", reply_to=9,
                                  inline_keyboard=keyboard, is_rtl=True)
    args, kwargs = client.send_rich_message.await_args
    assert args[0] == 42
    assert args[1].markdown.startswith("# T") and args[1].is_rtl is True
    assert kwargs["reply_parameters"].message_id == 9
    assert kwargs["reply_markup"] is not None


@pytest.mark.asyncio
async def test_logging_proxy_audits_rich_sends_only_on_success() -> None:
    inner = RichRenderer()
    proxy = LoggingRenderer(inner, platform="telegram", bot_name="bot")
    with patch("apps.bots.common.message_log.log_outbound", AsyncMock()) as audit:
        await proxy.send_rich_text(1, "hello", reply_to=9)
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["content"] == "hello"

    failing = LoggingRenderer(RichRenderer(rich_error=RuntimeError("x")), platform="telegram", bot_name="bot")
    with patch("apps.bots.common.message_log.log_outbound", AsyncMock()) as audit, pytest.raises(RuntimeError):
        await failing.send_rich_text(1, "hello", reply_to=9)
    audit.assert_not_awaited()


# --- audio chapters button ----------------------------------------------------


def _buttons(platform: str, source: str, derived: bool) -> list[str]:
    renderer = RichRenderer()
    renderer.platform = platform
    delivery._set_button_facts(
        result="سلام " * 200, content_type="voice", derived=derived,
        source_kind=source, quiz_button=False, action_name=None,
        auto_structured=False, duration_seconds=0.0, provider_meta=None,
        task_uid=None, platform=renderer.platform,
    )
    keyboard = delivery._actions_keyboard("voice")
    return [b.callback_data for row in keyboard.rows for b in row]


def test_chapters_button_only_under_a_voice_transcript() -> None:
    assert "action:outline" in _buttons("telegram", "voice", derived=False)
    assert "action:outline" in _buttons("telegram", "audio", derived=False)
    # Bale has no tap-to-play, but the timed text is still worth delivering.
    assert "action:outline" in _buttons("bale", "voice", derived=False)
    assert "action:highlights" in _buttons("bale", "audio", derived=False)
    assert "action:outline" not in _buttons("telegram", "voice", derived=True)
    assert "action:outline" not in _buttons("telegram", "pdf", derived=False)


def test_key_moments_button_follows_the_chapters_button() -> None:
    for platform, kind, derived in [
        ("telegram", "voice", False),
        ("telegram", "audio", False),
        ("bale", "voice", False),
        ("telegram", "voice", True),
        ("telegram", "pdf", False),
    ]:
        buttons = _buttons(platform, kind, derived=derived)
        assert ("action:highlights" in buttons) == ("action:outline" in buttons)
    assert "action:highlights" in _buttons("telegram", "voice", derived=False)


def _layout(**kwargs) -> list[list[str]]:
    keyboard = kb.md_result_keyboard("promptic", **kwargs)
    return [[b.callback_data or "url" for b in row] for row in keyboard.rows]


def test_video_keyboard_groups_buttons_by_meaning() -> None:
    assert _layout(
        has_original=False,
        minutes_button=True,
        outline_button=True,
        highlights_button=True,
        audio_button=True,
        subtitle_button=True,
    ) == [
        ["action:summarize", "action:excerpt"],
        ["action:outline", "action:highlights"],
        ["action:structure", "action:minutes"],
        ["action:tree", "action:translate"],
        ["audio:get", "subtitle:menu"],
        ["convert:menu:promptic", "note:save"],
    ]


def test_voice_keyboard_text_rows_pair_up_and_translate_ends_them() -> None:
    rows = _layout(
        has_original=False,
        minutes_button=True,
        outline_button=True,
        highlights_button=True,
    )
    assert rows[1] == ["action:outline", "action:highlights"]
    assert rows[2:4] == [
        ["action:structure", "action:minutes"],
        ["action:tree", "action:translate"],
    ]
