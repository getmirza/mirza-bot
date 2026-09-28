"""Quality-gate coverage: missed branches in renderer, Bale, clients, inline."""

from __future__ import annotations

from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyrogram.errors import MessageNotModified
from pyrogram.types import Message
from telebot.asyncio_helper import ApiTelegramException

from apps.ai.clients import (
    CompletionClient,
    ContextLimitExceededError,
    InsufficientCreditsError,
    OpenRouterCreditsExhaustedError,
    PrompticClient,
    _payload_indicates_context_limit,
    _raise_for_context_limit,
)
from apps.bots.bale.bot import BaleBot, _as_optional_int
from apps.bots.common.auth_gate import VerifiedUser, VerifiedUserStatus
from apps.bots.common.events import (
    FileRef,
    InlineQueryEvent,
    MessageEvent,
    PlatformCapabilities,
    Sender,
)
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.common.handlers.inline import handle_inline_query_event
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.models import BotUser
from apps.bots.telegram.normalizer import (
    normalize_kurigram_callback,
    normalize_kurigram_message,
)
from apps.bots.telegram.renderer import KurigramEventRenderer, _in_memory_bytes
from server.config import Settings


def _kurigram_message(**kwargs: object) -> Message:
    msg = Message.__new__(Message)
    msg.id = 1
    msg.document = None
    msg.photo = None
    msg.voice = None
    msg.audio = None
    msg.video = None
    msg.video_note = None
    msg.sticker = None
    msg.text = None
    msg.caption = None
    for key, value in kwargs.items():
        setattr(msg, key, value)
    return msg


def _empty_media() -> dict[str, None]:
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


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(supports_inline_query=True),
    )


def _verified() -> VerifiedUser:
    return VerifiedUser(
        usso_uid="u1",
        bot_user=BotUser(
            user_id="u1",
            telegram_user_id="1",
            platform_user_id="1",
            telegram_workspace_id="ws1",
        ),
    )


def _api_error(method: str, description: str) -> ApiTelegramException:
    return ApiTelegramException(
        method,
        None,
        {"error_code": 400, "description": description},
    )


class TestInMemoryBytes:
    def test_bytes_bytesio_list_and_read(self) -> None:
        assert _in_memory_bytes(None) is None
        assert _in_memory_bytes(b"raw") == b"raw"
        assert _in_memory_bytes(BytesIO(b"buf")) == b"buf"
        assert _in_memory_bytes([BytesIO(b"a"), BytesIO(b"b")]) == b"ab"
        assert _in_memory_bytes([None, BytesIO(b"")]) is None
        assert _in_memory_bytes(object()) is None

        class _Reader:
            def read(self) -> bytes:
                return b"from-read"

        class _StrReader:
            def read(self) -> str:
                return "text"

        class _BadReader:
            def read(self) -> int:
                return 1

        assert _in_memory_bytes(_Reader()) == b"from-read"
        assert _in_memory_bytes(_StrReader()) == b"text"
        assert _in_memory_bytes(_BadReader()) is None


class TestKurigramNormalizerEdges:
    def test_message_chat_id_none_becomes_zero(self) -> None:
        sender = SimpleNamespace(
            id=5,
            is_bot=False,
            username="u",
            first_name="A",
            last_name=None,
        )
        message = SimpleNamespace(
            id=11,
            text="hi",
            from_user=sender,
            chat=SimpleNamespace(id=None, type=SimpleNamespace(name="PRIVATE")),
            reply_to_message=None,
            **_empty_media(),
        )
        event = normalize_kurigram_message(message, "bot")
        assert event.chat_id == 0
        assert event.metadata["telegram_chat_id"] == 0

    def test_callback_bytes_data_and_missing_chat_id(self) -> None:
        message = SimpleNamespace(
            id=22,
            text="result",
            chat=SimpleNamespace(id=None),
            **_empty_media(),
        )
        callback = SimpleNamespace(
            id="cb1",
            data=b"settings:lang:fa",
            from_user=SimpleNamespace(id=5),
            message=message,
        )
        event = normalize_kurigram_callback(callback, "bot")
        assert event.data == "settings:lang:fa"
        assert event.chat_id == 0

    def test_callback_empty_data(self) -> None:
        callback = SimpleNamespace(
            id="cb2",
            data=None,
            from_user=None,
            message=None,
        )
        event = normalize_kurigram_callback(callback, "bot")
        assert event.data == ""
        assert event.chat_id == 0


class TestKurigramRendererBranches:
    @pytest.mark.asyncio
    async def test_inline_url_button_and_html_send_reraise(self) -> None:
        client = AsyncMock()
        client.send_message = AsyncMock(return_value=MagicMock(id=1))
        renderer = KurigramEventRenderer(client, "bot")
        keyboard = InlineKeyboard(
            rows=[[InlineButton("Site", url="https://example.com")]]
        )
        await renderer.send_inline_text(1, "go", keyboard)
        markup = client.send_message.await_args.kwargs["reply_markup"]
        assert markup is not None

        client.send_message = AsyncMock(side_effect=RuntimeError("network down"))
        with pytest.raises(RuntimeError, match="network down"):
            await renderer.send_text(1, "hi")

        client.send_message = AsyncMock(
            side_effect=[Exception("Can't parse entities"), MagicMock(id=3)]
        )
        await renderer.send_text(1, "<b>hi")
        client.send_message = AsyncMock(return_value=MagicMock(id=4))
        await renderer.send_upload_action(1)
        await renderer.send_contact_request(1, "share")
        await renderer.delete_message(1, 2)

    @pytest.mark.asyncio
    async def test_edit_message_keyboard_only_and_html_fallback(self) -> None:
        client = AsyncMock()
        renderer = KurigramEventRenderer(client, "bot")
        keyboard = InlineKeyboard(rows=[[InlineButton("OK", callback_data="ok")]])

        await renderer.edit_message(1, 2, None, inline_keyboard=keyboard)
        client.edit_message_reply_markup.assert_awaited_once()

        client.edit_message_text = AsyncMock(
            side_effect=[Exception("Can't parse entities"), MagicMock()]
        )
        await renderer.edit_message(1, 2, "<b>x</b>", inline_keyboard=keyboard)
        assert client.edit_message_text.await_count == 2
        assert "parse_mode" not in client.edit_message_text.await_args.kwargs

        client.edit_message_text = AsyncMock(
            side_effect=[Exception("Can't parse entities"), MagicMock()]
        )
        await renderer.edit_message(1, 2, "<b>plain")
        assert client.edit_message_text.await_count == 2

        client.edit_message_text = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            await renderer.edit_message(1, 2, "x")

        client.edit_message_text = AsyncMock(side_effect=MessageNotModified())
        await renderer.edit_message(1, 2, "same")

    @pytest.mark.asyncio
    async def test_download_document_none_text_and_in_memory_shapes(self) -> None:
        client = AsyncMock()
        renderer = KurigramEventRenderer(client, "bot")
        client.get_messages = AsyncMock(return_value=None)
        assert await renderer.download_document(1, 2) is None

        client.get_messages = AsyncMock(return_value=_kurigram_message(text="plain"))
        assert await renderer.download_document(1, 2) == b"plain"

        client.get_messages = AsyncMock(return_value=_kurigram_message(text=None))
        assert await renderer.download_document(1, 2) is None

        media = _kurigram_message(document=SimpleNamespace(file_id="f"))
        client.get_messages = AsyncMock(return_value=media)
        client.download_media = AsyncMock(return_value=BytesIO(b"doc"))
        assert await renderer.download_document(1, 2) == b"doc"

    @pytest.mark.asyncio
    async def test_send_document_reply_and_markup_branches(self) -> None:
        client = AsyncMock()
        client.send_document = AsyncMock(return_value=MagicMock(id=9))
        renderer = KurigramEventRenderer(client, "bot")
        keyboard = InlineKeyboard(rows=[[InlineButton("A", callback_data="a")]])

        await renderer.send_document(1, b"d", "a.bin")
        await renderer.send_document(1, b"d", "a.bin", reply_to=5)
        await renderer.send_document(1, b"d", "a.bin", inline_keyboard=keyboard)
        await renderer.send_document(
            1, b"d", "a.bin", caption="c", reply_to=5, inline_keyboard=keyboard
        )
        assert client.send_document.await_count == 4

    @pytest.mark.asyncio
    async def test_answer_callback_sync_and_non_callable(self) -> None:
        renderer = KurigramEventRenderer(AsyncMock(), "bot")

        class _Sync:
            def __init__(self) -> None:
                self.seen: str | None = None

            def answer(self, text: str | None) -> str | None:
                self.seen = text
                return text

        sync = _Sync()
        await renderer.answer_callback("id", "ok", raw_event=sync)
        assert sync.seen == "ok"

        await renderer.answer_callback(
            "id", "x", raw_event=SimpleNamespace(answer="nope")
        )
        await renderer.answer_callback("id", "ok")

    @pytest.mark.asyncio
    async def test_download_attached_file_message_paths(self) -> None:
        client = AsyncMock()
        client.download_media = AsyncMock(return_value=b"file-bytes")
        renderer = KurigramEventRenderer(client, "bot")

        assert (
            await renderer.download_attached_file(
                MessageEvent(platform="telegram", raw=SimpleNamespace(id=1))
            )
            is None
        )

        nested_empty = _kurigram_message()
        assert (
            await renderer.download_attached_file(
                MessageEvent(
                    platform="telegram",
                    raw=SimpleNamespace(message=nested_empty),
                )
            )
            is None
        )

        media = _kurigram_message(photo=SimpleNamespace(file_id="p"))
        event = MessageEvent(
            platform="telegram",
            raw=media,
            file=FileRef(file_id="f", file_name="pic.jpg"),
        )
        result = await renderer.download_attached_file(event)
        assert result == (b"file-bytes", "pic.jpg")
        client.download_media.assert_awaited()


class TestBaleBotBranches:
    def _bot(self) -> BaleBot:
        bot = object.__new__(BaleBot)
        bot.token = "x" * 51
        bot.me = "bale"
        bot.webhook_route = "bale"
        bot._me_resolved = False
        bot._client_ready = True
        bot._client = AsyncMock()
        bot.lock = MagicMock()
        return bot

    def test_as_optional_int_and_require_client(self) -> None:
        assert _as_optional_int(None) is None
        assert _as_optional_int(3) == 3
        assert _as_optional_int("9") == 9
        bot = self._bot()
        bot._client = None
        with pytest.raises(RuntimeError, match="not configured"):
            bot._require_client()

    @pytest.mark.asyncio
    async def test_resolve_me_logs_failure(self) -> None:
        bot = self._bot()
        bot.get_me = AsyncMock(side_effect=RuntimeError("api down"))
        await bot.resolve_me()
        assert bot._me_resolved is False

    @pytest.mark.asyncio
    async def test_client_passthroughs(self) -> None:
        bot = self._bot()
        client = bot._client
        client.get_me = AsyncMock(return_value=MagicMock(id=7, username="b"))
        client.get_updates = AsyncMock(return_value=[])
        client.process_new_updates = AsyncMock()
        client.send_chat_action = AsyncMock(return_value=True)
        client.delete_message = AsyncMock(return_value=True)
        client.answer_callback_query = AsyncMock(return_value=True)
        client.edit_message_reply_markup = AsyncMock(return_value="ok")
        client.send_document = AsyncMock(return_value="doc")

        assert await bot.get_me() is client.get_me.return_value
        assert await bot.get_updates(offset=1) == []
        await bot.process_new_updates([])
        assert await bot.send_chat_action(1, "typing") is True
        assert await bot.delete_message(1, "12") is True
        assert await bot.answer_callback_query(3, text="ok") is True
        assert await bot.answer_callback_query("4", text="ok") is True
        assert await bot.answer_callback_query("abc") is True
        assert await bot.edit_message_reply_markup(chat_id=1, message_id="2") == "ok"
        assert await bot.get_message(1, 2) is None
        assert await bot.send_document(1, BytesIO(b"d"), visible_file_name="a.bin") == (
            "doc"
        )

    @pytest.mark.asyncio
    async def test_edit_message_text_parse_retry_and_reraise(self) -> None:
        bot = self._bot()
        calls: list[dict] = []

        async def fake_edit(*args: object, **kwargs: object) -> None:
            calls.append(dict(kwargs))
            if kwargs.get("parse_mode") != "":
                raise _api_error("editMessageText", "can't parse entities")

        bot._client.edit_message_text = fake_edit
        await bot.edit_message_text("x", 1, 2, parse_mode="Markdown")
        assert any(call.get("parse_mode") == "" for call in calls)

        async def boom(*args: object, **kwargs: object) -> None:
            raise _api_error("editMessageText", "unexpected failure")

        bot._client.edit_message_text = boom
        with pytest.raises(ApiTelegramException):
            await bot.edit_message_text("x", 1, 2)

    @pytest.mark.asyncio
    async def test_send_message_empty_too_long_and_reraise(self) -> None:
        bot = self._bot()
        with patch("apps.bots.bale.bot.split_text", return_value=[]):
            assert await bot.send_message(1, "") is None

        async def too_long(*args: object, **kwargs: object) -> None:
            raise _api_error("sendMessage", "MESSAGE_TOO_LONG")

        bot._client.send_message = too_long
        with patch("apps.bots.bale.bot.split_text", return_value=["chunk"]):
            assert await bot.send_message(1, "huge") is None

        async def other(*args: object, **kwargs: object) -> None:
            raise _api_error("sendMessage", "forbidden")

        bot._client.send_message = other
        with (
            patch("apps.bots.bale.bot.split_text", return_value=["chunk"]),
            pytest.raises(ApiTelegramException),
        ):
            await bot.send_message(1, "nope")


class TestAiClientMisses:
    def test_payload_nested_context_limit(self) -> None:
        assert _payload_indicates_context_limit({
            "error_code": "context_length_exceeded",
        })
        assert _payload_indicates_context_limit({
            "error": {"code": "context_length_exceeded"},
        })
        assert _payload_indicates_context_limit({
            "error": {"message": "prompt is too long"},
        })
        assert _payload_indicates_context_limit({}, "maximum context length")
        assert not _payload_indicates_context_limit({"ok": True}, "")

    def test_raise_for_context_limit_json_and_text_errors(self) -> None:
        class _Broken:
            status_code = 400

            def json(self) -> object:
                raise ValueError("no json")

            @property
            def text(self) -> str:
                raise RuntimeError("no text")

        _raise_for_context_limit(_Broken())

        class _TextMarker:
            status_code = 413

            def json(self) -> object:
                raise ValueError("no json")

            @property
            def text(self) -> str:
                return "prompt too long"

        with pytest.raises(ContextLimitExceededError):
            _raise_for_context_limit(_TextMarker())

    @pytest.mark.asyncio
    async def test_promptic_execute_logs_http_error(self) -> None:
        resp = MagicMock()
        resp.raise_for_status.side_effect = RuntimeError("http 500")
        resp.status_code = 500
        resp.text = "boom"
        client = AsyncMock()
        client.post = AsyncMock(return_value=resp)

        @asynccontextmanager
        async def _toolkit(*_args: object, **_kwargs: object):
            yield client

        with (
            patch("apps.ai.clients.toolkit_client", _toolkit),
            pytest.raises(RuntimeError, match="http 500"),
        ):
            await PrompticClient.execute("p", {"x": 1})

    @pytest.mark.asyncio
    async def test_promptic_execute_retries_sso_502_mapped_to_401(self) -> None:
        import httpx

        transient = MagicMock()
        transient.status_code = 401
        transient.text = (
            "Server error '502 Bad Gateway' for url "
            "'https://sso.getmirza.ir/api/sso/v1/apikeys/verify'"
        )
        transient.raise_for_status.side_effect = httpx.HTTPStatusError(
            "401 Unauthorized", request=MagicMock(), response=transient
        )
        success = MagicMock()
        success.status_code = 201
        success.json.return_value = {"uid": "task-1"}
        client = AsyncMock()
        client.post = AsyncMock(side_effect=[transient, success])

        @asynccontextmanager
        async def _toolkit(*_args: object, **_kwargs: object):
            yield client

        with (
            patch("apps.ai.clients.toolkit_client", _toolkit),
            patch("apps.ai.clients.asyncio.sleep", AsyncMock()),
        ):
            result = await PrompticClient.execute(
                "blog_article", {"topic": "test"}, retry_once=True
            )

        assert result == {"uid": "task-1"}
        assert client.post.await_count == 2

    @pytest.mark.asyncio
    async def test_promptic_execute_does_not_retry_permanent_401(self) -> None:
        import httpx

        response = MagicMock()
        response.status_code = 401
        response.text = '{"detail":"Invalid API key"}'
        response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "401 Unauthorized", request=MagicMock(), response=response
        )
        client = AsyncMock()
        client.post = AsyncMock(return_value=response)

        @asynccontextmanager
        async def _toolkit(*_args: object, **_kwargs: object):
            yield client

        with (
            patch("apps.ai.clients.toolkit_client", _toolkit),
            pytest.raises(httpx.HTTPStatusError),
        ):
            await PrompticClient.execute(
                "blog_article", {"topic": "test"}, retry_once=True
            )

        client.post.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_promptic_execute_stops_after_one_transient_retry(self) -> None:
        import httpx

        response = MagicMock()
        response.status_code = 503
        response.text = "temporary unavailable"
        response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "503 Service Unavailable", request=MagicMock(), response=response
        )
        client = AsyncMock()
        client.post = AsyncMock(side_effect=[response, response])

        @asynccontextmanager
        async def _toolkit(*_args: object, **_kwargs: object):
            yield client

        with (
            patch("apps.ai.clients.toolkit_client", _toolkit),
            patch("apps.ai.clients.asyncio.sleep", AsyncMock()),
            pytest.raises(httpx.HTTPStatusError),
        ):
            await PrompticClient.execute(
                "blog_article", {"topic": "test"}, retry_once=True
            )

        assert client.post.await_count == 2

    @pytest.mark.asyncio
    async def test_completion_402_json_and_bad_json(self) -> None:
        resp = MagicMock()
        resp.status_code = 402
        resp.json.return_value = {"error_code": "nope"}
        resp.text = "pay"
        client = AsyncMock()
        client.post = AsyncMock(return_value=resp)

        @asynccontextmanager
        async def _toolkit(*_args: object, **_kwargs: object):
            yield client

        with (
            patch("apps.ai.clients.toolkit_client", _toolkit),
            patch("apps.ai.clients.logger.info"),
            patch("apps.ai.clients.logger.warning"),
            pytest.raises(InsufficientCreditsError),
        ):
            await CompletionClient.complete([{"role": "user", "content": "hi"}])

        resp.json.side_effect = ValueError("bad")
        with (
            patch("apps.ai.clients.toolkit_client", _toolkit),
            patch("apps.ai.clients.logger.info"),
            patch("apps.ai.clients.logger.warning"),
            pytest.raises(InsufficientCreditsError),
        ):
            await CompletionClient.complete([{"role": "user", "content": "hi"}])


class TestInlineHandlerMisses:
    @pytest.mark.asyncio
    async def test_empty_query_and_error_paths(self) -> None:
        renderer = AsyncMock()
        ctx = _ctx(renderer)
        verified = _verified()
        event = InlineQueryEvent(
            platform="telegram",
            query_id="q1",
            text="   ",
            sender=Sender(id=1),
        )
        with (
            patch(
                "apps.bots.common.handlers.inline.resolve_verified_user",
                AsyncMock(return_value=(VerifiedUserStatus.ok, verified)),
            ),
            patch(
                "apps.bots.common.handlers.inline.get_user_locale",
                AsyncMock(return_value="fa"),
            ),
            patch(
                "apps.bots.common.handlers.inline.CompletionClient.complete",
                AsyncMock(),
            ) as complete,
        ):
            await handle_inline_query_event(event, ctx)
        complete.assert_not_awaited()
        renderer.answer_inline_query.assert_awaited()

        event.text = "ask"
        with (
            patch(
                "apps.bots.common.handlers.inline.resolve_verified_user",
                AsyncMock(return_value=(VerifiedUserStatus.ok, verified)),
            ),
            patch(
                "apps.bots.common.handlers.inline.get_user_locale",
                AsyncMock(return_value="fa"),
            ),
            patch(
                "apps.bots.common.handlers.inline.CompletionClient.complete",
                AsyncMock(side_effect=InsufficientCreditsError()),
            ),
            patch(
                "apps.bots.common.context.message_for_credit_failure",
                AsyncMock(return_value="no-coins"),
            ),
        ):
            await handle_inline_query_event(event, ctx)
        assert renderer.answer_inline_query.await_args.args[1] == "no-coins"

        with (
            patch(
                "apps.bots.common.handlers.inline.resolve_verified_user",
                AsyncMock(return_value=(VerifiedUserStatus.ok, verified)),
            ),
            patch(
                "apps.bots.common.handlers.inline.get_user_locale",
                AsyncMock(return_value="fa"),
            ),
            patch(
                "apps.bots.common.handlers.inline.CompletionClient.complete",
                AsyncMock(side_effect=OpenRouterCreditsExhaustedError()),
            ),
            patch(
                "apps.bots.common.context.message_for_credit_failure",
                AsyncMock(return_value="upstream"),
            ),
        ):
            await handle_inline_query_event(event, ctx)
        assert renderer.answer_inline_query.await_args.args[1] == "upstream"

        with (
            patch(
                "apps.bots.common.handlers.inline.resolve_verified_user",
                AsyncMock(return_value=(VerifiedUserStatus.ok, verified)),
            ),
            patch(
                "apps.bots.common.handlers.inline.get_user_locale",
                AsyncMock(return_value="fa"),
            ),
            patch(
                "apps.bots.common.handlers.inline.CompletionClient.complete",
                AsyncMock(side_effect=ContextLimitExceededError()),
            ),
            patch(
                "apps.bots.common.handlers.inline.text",
                return_value="too-long",
            ),
        ):
            await handle_inline_query_event(event, ctx)
        assert renderer.answer_inline_query.await_args.args[1] == "too-long"

        with (
            patch(
                "apps.bots.common.handlers.inline.resolve_verified_user",
                AsyncMock(return_value=(VerifiedUserStatus.ok, verified)),
            ),
            patch(
                "apps.bots.common.handlers.inline.get_user_locale",
                AsyncMock(return_value="fa"),
            ),
            patch(
                "apps.bots.common.handlers.inline.CompletionClient.complete",
                AsyncMock(side_effect=RuntimeError("llm")),
            ),
            patch(
                "apps.bots.common.handlers.inline.text",
                return_value="ai-error",
            ),
        ):
            await handle_inline_query_event(event, ctx)
        assert renderer.answer_inline_query.await_args.args[1] == "ai-error"


class TestLogFormatText:
    def test_text_log_format_uses_brace_style(self) -> None:
        config = Settings.get_log_config(log_format="text")
        formatter = config["formatters"]["standard"]
        assert formatter["style"] == "{"
        assert "levelname" in str(formatter["format"])
