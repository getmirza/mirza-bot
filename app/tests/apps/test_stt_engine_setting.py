"""Speech-to-text engine setting: standard (Soniox) or economy (Shenava)."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.ai.clients import TranscribeClient
from apps.bots.common import keyboards as kb
from apps.bots.common import media_flow, settings
from apps.bots.common.callbacks.prefs import handle_settings_callback
from apps.bots.common.events import CallbackEvent, PlatformCapabilities, Sender
from apps.bots.common.handler_context import BotRuntimeContext


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _callback(data: str) -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        callback_id="cb1",
        data=data,
        sender=Sender(id=9),
        metadata={},
    )


def _labels(keyboard: kb.InlineKeyboard) -> list[str]:
    return [b.label for row in keyboard.rows for b in row]


def _callbacks(keyboard: kb.InlineKeyboard) -> list[str]:
    return [b.callback_data for row in keyboard.rows for b in row]


class TestSettingsKeyboards:
    def test_settings_menu_offers_the_stt_engine(self) -> None:
        keyboard = kb.settings_language_keyboard(current_lang="fa")

        assert "settings:stt:menu" in _callbacks(keyboard)

    def test_stt_keyboard_marks_the_current_engine(self) -> None:
        keyboard = kb.settings_stt_keyboard("economy")

        labels = _labels(keyboard)
        assert labels[0] == "استاندارد"
        assert labels[1].startswith("✅ ")
        assert "settings:stt:standard" in _callbacks(keyboard)
        assert "settings:stt:economy" in _callbacks(keyboard)


class TestSettingsStore:
    @pytest.mark.asyncio
    async def test_unknown_or_missing_user_means_standard(self) -> None:
        with patch.object(settings, "get_bot_user", AsyncMock(return_value=None)):
            assert await settings.get_stt_engine("9") == "standard"
        user = MagicMock(preferred_stt_engine="retired")
        with patch.object(settings, "get_bot_user", AsyncMock(return_value=user)):
            assert await settings.get_stt_engine("9") == "standard"

    @pytest.mark.asyncio
    async def test_saves_a_known_engine_only(self) -> None:
        user = MagicMock(preferred_stt_engine="standard")
        user.save = AsyncMock()
        with patch.object(settings, "get_bot_user", AsyncMock(return_value=user)):
            assert await settings.set_preferred_stt_engine("9", "bogus") is None
            assert await settings.set_preferred_stt_engine("9", "economy") is user

        assert user.preferred_stt_engine == "economy"
        user.save.assert_awaited_once()


class TestSettingsCallbacks:
    @pytest.mark.asyncio
    async def test_menu_shows_the_choice(self) -> None:
        renderer = AsyncMock()
        with patch.object(
            settings, "get_stt_engine", AsyncMock(return_value="standard")
        ):
            assert await handle_settings_callback(
                "settings:stt:menu",
                _callback("settings:stt:menu"),
                _ctx(renderer),
                "fa",
                "u1",
            )

        keyboard = renderer.edit_message.await_args.kwargs["inline_keyboard"]
        assert _labels(keyboard)[0] == "✅ استاندارد"

    @pytest.mark.asyncio
    async def test_choosing_economy_saves_and_confirms(self) -> None:
        renderer = AsyncMock()
        with (
            patch.object(settings, "set_preferred_stt_engine", AsyncMock()) as save,
            patch.object(
                settings, "get_stt_engine", AsyncMock(return_value="economy")
            ),
        ):
            assert await handle_settings_callback(
                "settings:stt:economy",
                _callback("settings:stt:economy"),
                _ctx(renderer),
                "fa",
                "u1",
            )

        save.assert_awaited_once_with("u1", "economy")
        message = renderer.edit_message.await_args.args[2]
        assert "اقتصادی" in message

    @pytest.mark.asyncio
    async def test_unknown_engine_is_ignored(self) -> None:
        renderer = AsyncMock()
        with patch.object(settings, "set_preferred_stt_engine", AsyncMock()) as save:
            assert await handle_settings_callback(
                "settings:stt:bogus",
                _callback("settings:stt:bogus"),
                _ctx(renderer),
                "fa",
                "u1",
            )

        save.assert_not_awaited()


class TestSubmitProvider:
    @pytest.mark.asyncio
    async def test_economy_user_submits_shenava_and_records_it(self) -> None:
        meta: dict = {"platform_user_id": "9"}
        with (
            patch.object(
                settings, "get_stt_engine", AsyncMock(return_value="economy")
            ),
            patch.object(
                media_flow.TranscribeClient,
                "submit",
                AsyncMock(return_value={"uid": "t1"}),
            ) as submit,
        ):
            uid = await media_flow.submit_transcribe_url("https://f/a.ogg", "u", meta)

        assert uid == "t1"
        assert submit.await_args.kwargs["provider"] == "shenava"
        assert meta["transcribe_provider"] == "shenava"

    @pytest.mark.asyncio
    async def test_replay_keeps_the_stored_provider(self) -> None:
        meta: dict = {"platform_user_id": "9", "transcribe_provider": "shenava"}
        with (
            patch.object(
                settings, "get_stt_engine", AsyncMock(return_value="standard")
            ) as lookup,
            patch.object(
                media_flow.TranscribeClient,
                "submit",
                AsyncMock(return_value={"uid": "t1"}),
            ) as submit,
        ):
            await media_flow.submit_transcribe_url("https://f/a.ogg", "u", meta)

        lookup.assert_not_awaited()
        assert submit.await_args.kwargs["provider"] == "shenava"

    @pytest.mark.asyncio
    async def test_failed_lookup_means_standard(self) -> None:
        meta: dict = {"platform_user_id": "9"}
        with (
            patch.object(
                settings, "get_stt_engine", AsyncMock(side_effect=RuntimeError("db"))
            ),
            patch.object(
                media_flow.TranscribeClient,
                "submit",
                AsyncMock(return_value={"uid": "t1"}),
            ) as submit,
        ):
            await media_flow.submit_transcribe_url("https://f/a.ogg", "u", meta)

        assert submit.await_args.kwargs["provider"] == "soniox"


def _client_ctx(client: AsyncMock):  # noqa: ANN202
    @asynccontextmanager
    async def _ctx() -> AsyncGenerator[AsyncMock]:
        yield client

    return _ctx()


class TestClientPayload:
    @pytest.mark.asyncio
    async def test_provider_is_sent_to_ai_toolkit(self) -> None:
        resp = MagicMock()
        resp.json.return_value = {"uid": "t1"}
        resp.raise_for_status.return_value = None
        client = AsyncMock()
        client.post = AsyncMock(return_value=resp)
        with patch("apps.ai.clients.toolkit_client", return_value=_client_ctx(client)):
            await TranscribeClient.submit(
                file_url="https://f/a.ogg",
                user_id="u",
                webhook_url="https://bot/t",
                provider="shenava",
            )

        assert client.post.await_args.kwargs["json"]["provider"] == "shenava"
