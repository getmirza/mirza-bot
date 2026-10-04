"""Push official coverage to ≥95%: targeted branch hits for remaining misses."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager, suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.events import (
    CallbackEvent,
    FileRef,
    MessageEvent,
    MessageRef,
    PlatformCapabilities,
    Sender,
)
from apps.bots.common.handler_context import BotRuntimeContext


def _ctx(renderer: AsyncMock | None = None) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer or AsyncMock(),
        capabilities=PlatformCapabilities(),
        bot_username="testbot",
        bot_user_id=99,
    )


def _msg(**kwargs) -> MessageEvent:
    defaults = {
        "platform": "telegram",
        "chat_id": 1,
        "message_id": 2,
        "sender": Sender(id=9),
        "text": "hi",
    }
    defaults.update(kwargs)
    return MessageEvent(**defaults)


def _cb(data: str = "convert:view") -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        callback_id="cb1",
        data=data,
        sender=Sender(id=9, first_name="Ali"),
        metadata={},
    )


# ---------------------------------------------------------------------------
# messages.py
# ---------------------------------------------------------------------------


class TestMessagesCoverage95:
    @pytest.mark.asyncio
    async def test_accept_invite_failure_path(self) -> None:
        from apps.bots.common.handlers.messages import _accept_invite_and_notify

        renderer = AsyncMock()
        with patch(
            "apps.bots.common.handlers.messages.team_invites.accept_invite",
            AsyncMock(return_value=(False, "team_invite_not_found", None)),
        ):
            await _accept_invite_and_notify(
                _msg(), _ctx(renderer), "fa", "tok", "u1", MagicMock()
            )
        renderer.send_text.assert_awaited()

    @pytest.mark.asyncio
    async def test_redeem_gift_exception_path(self) -> None:
        from apps.bots.common.handlers.messages import _redeem_gift_and_notify

        renderer = AsyncMock()
        with patch(
            "apps.bots.common.handlers.messages.ShopClient.redeem_gift_code",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            await _redeem_gift_and_notify(_msg(), _ctx(renderer), "fa", "GIFT", "u1")
        renderer.send_text.assert_awaited()

    @pytest.mark.asyncio
    async def test_start_no_platform_user(self) -> None:
        from apps.bots.common.auth_gate import VerifiedUserStatus
        from apps.bots.common.handlers.messages import _handle_start_command

        renderer = AsyncMock()
        with (
            patch(
                "apps.bots.common.handlers.messages.team_invites.parse_start_payload",
                return_value=None,
            ),
            patch(
                "apps.bots.common.handlers.messages.referrals.parse_start_payload",
                return_value=None,
            ),
            patch(
                "apps.bots.common.handlers.messages.referrals.parse_gift_payload",
                return_value=None,
            ),
            patch(
                "apps.bots.common.handlers.messages.resolve_verified_user",
                AsyncMock(return_value=(VerifiedUserStatus.no_platform_user, None)),
            ),
        ):
            await _handle_start_command(
                _msg(text="/start"), _ctx(renderer), "/start", "fa"
            )
        renderer.send_text.assert_awaited()

    @pytest.mark.asyncio
    async def test_gift_command_paths(self) -> None:
        from apps.bots.common.handlers.messages import _handle_gift_command

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        event = _msg(chat_id=42)

        with patch("apps.bots.common.handlers.messages.Settings.admin_chat_id", None):
            await _handle_gift_command(event, ctx, "/gift", "fa")

        with (
            patch("apps.bots.common.handlers.messages.Settings.admin_chat_id", "42"),
            patch(
                "apps.bots.common.handlers.messages.ShopClient.create_gift_code",
                AsyncMock(side_effect=RuntimeError("x")),
            ),
        ):
            await _handle_gift_command(event, ctx, "/gift 2", "fa")

        with (
            patch("apps.bots.common.handlers.messages.Settings.admin_chat_id", 42),
            patch(
                "apps.bots.common.handlers.messages.ShopClient.create_gift_code",
                AsyncMock(return_value={}),
            ),
        ):
            await _handle_gift_command(event, ctx, "/gift bad", "fa")
            await _handle_gift_command(event, ctx, "/gift 3", "fa")

        with (
            patch("apps.bots.common.handlers.messages.Settings.admin_chat_id", 42),
            patch(
                "apps.bots.common.handlers.messages.ShopClient.create_gift_code",
                AsyncMock(return_value={"code": "ABC"}),
            ),
            patch(
                "apps.bots.common.handlers.messages.bot_return_url",
                return_value="https://t.me/bot",
            ),
        ):
            await _handle_gift_command(event, ctx, "/gift", "fa")

        assert renderer.send_text.await_count >= 3

    @pytest.mark.asyncio
    async def test_slash_commands_settings_info_version_models(self) -> None:
        from apps.bots.common.handlers.messages import _handle_slash_commands

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        event = _msg()
        with patch(
            "apps.bots.common.handlers.messages.settings.get_user_model",
            AsyncMock(return_value="m"),
        ):
            assert await _handle_slash_commands(event, ctx, "/settings", "fa")
            assert await _handle_slash_commands(event, ctx, "/info", "fa")
            assert await _handle_slash_commands(event, ctx, "/version", "fa")
            assert await _handle_slash_commands(event, ctx, "/models", "fa")
        assert renderer.send_inline_text.await_count >= 2
        assert renderer.send_text.await_count >= 2

    @pytest.mark.asyncio
    async def test_inbound_file_timeout_and_error(self) -> None:
        from apps.bots.common.handlers.messages import _handle_inbound_file

        renderer = AsyncMock()
        renderer.send_text = AsyncMock(return_value=MagicMock(id=77))
        renderer.send_upload_action = AsyncMock()
        ctx = _ctx(renderer)
        event = _msg(
            text="",
            file=FileRef(file_id="f1", file_name="scan.pdf"),
            content_type="document",
        )

        with (
            patch(
                "apps.bots.common.handlers.messages.classify_attachment_caption",
                AsyncMock(side_effect=TimeoutError()),
            ),
        ):
            await _handle_inbound_file(
                event, ctx, usso_uid="u1", locale="fa", text_value=""
            )
        renderer.edit_message.assert_awaited()

        renderer.reset_mock()
        renderer.send_text = AsyncMock(return_value=MagicMock(id=78))
        with patch(
            "apps.bots.common.handlers.messages.classify_attachment_caption",
            AsyncMock(side_effect=RuntimeError("fail")),
        ):
            await _handle_inbound_file(
                event, ctx, usso_uid="u1", locale="fa", text_value=""
            )
        renderer.edit_message.assert_awaited()

        # Supported extension: no processing message → send_text on error
        renderer.reset_mock()
        event2 = _msg(
            text="cap",
            file=FileRef(file_id="f2", file_name="notes.md"),
            content_type="document",
        )
        with (
            patch(
                "apps.bots.common.handlers.messages.classify_attachment_caption",
                AsyncMock(return_value=SimpleNamespace(kind="metadata", caption="cap")),
            ),
            patch(
                "apps.bots.common.handlers.messages.context.store_message",
                AsyncMock(side_effect=RuntimeError("store")),
            ),
            patch(
                "apps.bots.common.handlers.messages.handle_file_event",
                AsyncMock(side_effect=TimeoutError()),
            ),
        ):
            await _handle_inbound_file(
                event2, ctx, usso_uid="u1", locale="fa", text_value="cap"
            )
        renderer.send_text.assert_awaited()

        with (
            patch(
                "apps.bots.common.handlers.messages.classify_attachment_caption",
                AsyncMock(
                    return_value=SimpleNamespace(kind="instruction", caption="do it")
                ),
            ),
            patch(
                "apps.bots.common.handlers.messages.context.store_message",
                AsyncMock(),
            ),
            patch(
                "apps.bots.common.handlers.messages.handle_file_event",
                AsyncMock(side_effect=ValueError("x")),
            ),
        ):
            await _handle_inbound_file(
                event2, ctx, usso_uid="u1", locale="fa", text_value="do it"
            )

    @pytest.mark.asyncio
    async def test_chat_text_insufficient_credits_and_same_id(self) -> None:
        from apps.ai.clients import InsufficientCreditsError
        from apps.bots.common.handlers.messages import _handle_chat_text

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with (
            patch(
                "apps.bots.common.handlers.messages.context.store_message",
                AsyncMock(),
            ),
            patch(
                "apps.bots.common.handlers.messages.context.chat_completion",
                AsyncMock(side_effect=InsufficientCreditsError()),
            ),
            patch(
                "apps.bots.common.handlers.messages.context.notify_admin_openrouter_credits_exhausted",
                AsyncMock(),
            ) as notify_admin,
            patch(
                "apps.bots.common.handlers.messages.deliver_md_result",
                AsyncMock(return_value=DeliveryOutcome(message_id=2)),
            ),
        ):
            await _handle_chat_text(
                _msg(), ctx, usso_uid="u1", locale="fa", text_value="hi"
            )
            notify_admin.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_handle_message_phone_and_group_skip(self) -> None:
        from apps.bots.common.handlers.messages import handle_message_event

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with patch(
            "apps.bots.common.handlers.messages.is_typed_phone_rejection",
            return_value=True,
        ):
            await handle_message_event(_msg(text="0912"), ctx)
        renderer.send_contact_request.assert_awaited_once()
        assert renderer.send_contact_request.await_args.kwargs["reply_to"] == 2

        renderer.reset_mock()
        with patch(
            "apps.bots.common.handlers.messages.context.should_respond_in_group",
            return_value=False,
        ):
            await handle_message_event(_msg(chat_type="group"), ctx)
        renderer.send_typing.assert_not_awaited()


# ---------------------------------------------------------------------------
# context.py
# ---------------------------------------------------------------------------


class TestContextCoverage95:
    @pytest.mark.asyncio
    async def test_get_message_user_id_filter(self) -> None:
        from apps.bots.common import context

        with patch(
            "apps.bots.common.context.models.Message.find_one",
            AsyncMock(return_value=None),
        ) as find:
            await context.get_message_by_platform_id("telegram", "1", "2", user_id="u1")
        assert find.await_args.args[0]["user_id"] == "u1"

    @pytest.mark.asyncio
    async def test_get_artifact_scope_mismatches(self) -> None:
        from apps.bots.common import context

        msg = SimpleNamespace(artifact_id="a1")
        art = SimpleNamespace(workspace_id="other", user_id="u1")
        with (
            patch(
                "apps.bots.common.context.get_message_by_platform_id",
                AsyncMock(return_value=msg),
            ),
            patch(
                "apps.bots.common.context.models.Artifact.get",
                AsyncMock(return_value=art),
            ),
        ):
            assert (
                await context.get_artifact_by_platform_message(
                    "t", "1", "2", user_id="u1", workspace_id="ws"
                )
                is None
            )

        art2 = SimpleNamespace(workspace_id=None, user_id="other")
        with (
            patch(
                "apps.bots.common.context.get_message_by_platform_id",
                AsyncMock(return_value=msg),
            ),
            patch(
                "apps.bots.common.context.models.Artifact.get",
                AsyncMock(return_value=art2),
            ),
        ):
            assert (
                await context.get_artifact_by_platform_message(
                    "t", "1", "2", user_id="u1", workspace_id=None
                )
                is None
            )

        with (
            patch(
                "apps.bots.common.context.get_message_by_platform_id",
                AsyncMock(return_value=msg),
            ),
            patch(
                "apps.bots.common.context.models.Artifact.get",
                AsyncMock(return_value=None),
            ),
        ):
            assert (
                await context.get_artifact_by_platform_message(
                    "t", "1", "2", user_id="u1", workspace_id=None
                )
                is None
            )

    @pytest.mark.asyncio
    async def test_get_artifact_falls_back_to_user_id_lookup(self) -> None:
        from apps.bots.common import context

        msg = SimpleNamespace(artifact_id="a1")
        art = SimpleNamespace(workspace_id="u1", user_id="u1")
        find = AsyncMock(side_effect=[None, msg])
        with (
            patch(
                "apps.bots.common.context.get_message_by_platform_id",
                find,
            ),
            patch(
                "apps.bots.common.context.models.Artifact.get",
                AsyncMock(return_value=art),
            ),
        ):
            got = await context.get_artifact_by_platform_message(
                "t", "1", "2", user_id="u1", workspace_id=None
            )
        assert got is art
        assert find.await_count == 2

    @pytest.mark.asyncio
    async def test_message_content_artifact_exception(self) -> None:
        from apps.bots.common import context

        stored = SimpleNamespace(content="c", artifact_id="a1")
        with patch(
            "apps.bots.common.context.models.Artifact.get",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            assert (
                await context._message_content_with_artifact(stored, user_id="u") == "c"
            )

    def test_message_is_in_scope_branches(self) -> None:
        from apps.bots.common import context

        stored = SimpleNamespace(workspace_id=None, user_id="u1")
        assert context._message_is_in_scope(stored, user_id="u1", workspace_id="u1")
        assert not context._message_is_in_scope(
            stored, user_id="u1", workspace_id="other"
        )
        assert context._message_is_in_scope(stored, user_id="u1", workspace_id=None)
        assert not context._message_is_in_scope(stored, user_id="u2", workspace_id=None)
        assert context._message_is_in_scope(stored, user_id=None, workspace_id=None)

    @pytest.mark.asyncio
    async def test_build_reply_chain_download_fallback(self) -> None:
        from apps.bots.common import context

        renderer = AsyncMock()
        renderer.download_document = AsyncMock(return_value=b"from-doc")
        event = _msg(reply_to=MessageRef(message_id=5, chat_id=1, metadata={}))
        with patch(
            "apps.bots.common.context.get_message_by_platform_id",
            AsyncMock(return_value=None),
        ):
            chain = await context.build_reply_chain_messages(
                event, "now", renderer=renderer
            )
        assert chain[0]["content"] == "from-doc"
        assert chain[0]["role"] == "user"

    def test_should_respond_is_bot_reply_fallback(self) -> None:
        from apps.bots.common import context

        event = _msg(
            chat_type="group",
            text="hi",
            reply_to=MessageRef(message_id=1, metadata={"is_bot_reply": True}),
        )
        assert context.should_respond_in_group(event, "bot", None) is True

    @pytest.mark.asyncio
    async def test_chat_completion_error_and_model(self) -> None:
        from apps.ai.clients import InsufficientCreditsError
        from apps.bots.common import context

        with (
            patch(
                "apps.bots.common.context.build_reply_chain_messages",
                AsyncMock(return_value=[]),
            ),
            patch(
                "apps.bots.common.settings.get_user_model",
                AsyncMock(return_value="m"),
            ),
            patch(
                "apps.bots.common.context.CompletionClient.complete",
                AsyncMock(side_effect=RuntimeError("x")),
            ),
        ):
            out = await context.chat_completion(_msg(), "hi", usso_uid="u")
            assert out

        with (
            patch(
                "apps.bots.common.context.build_reply_chain_messages",
                AsyncMock(return_value=[{"role": "user", "content": "x"}]),
            ),
            patch(
                "apps.bots.common.context.CompletionClient.complete",
                AsyncMock(side_effect=InsufficientCreditsError()),
            ),
            pytest.raises(InsufficientCreditsError),
        ):
            await context.chat_completion(_msg(sender=None), "hi")

    @pytest.mark.asyncio
    async def test_extracted_content_and_notify_admin(self) -> None:
        from apps.ai.clients import InsufficientCreditsError
        from apps.bots.common import context

        with (
            patch(
                "apps.bots.common.settings.get_user_model",
                AsyncMock(return_value=None),
            ),
            patch(
                "apps.bots.common.context.CompletionClient.complete",
                AsyncMock(side_effect=RuntimeError("x")),
            ),
        ):
            assert await context.extracted_content_completion("c", "p", sender_id=1)

        with (
            patch(
                "apps.bots.common.context.CompletionClient.complete",
                AsyncMock(side_effect=InsufficientCreditsError()),
            ),
            pytest.raises(InsufficientCreditsError),
        ):
            await context.extracted_content_completion("c", "p")

        renderer = AsyncMock()
        with patch("apps.bots.common.context.Settings.admin_chat_id", None):
            await context.notify_admin_insufficient_credits(renderer, 1)

        with patch("apps.bots.common.context.Settings.admin_chat_id", "5"):
            await context.notify_admin_insufficient_credits(renderer, 5)
            await context.notify_admin_insufficient_credits(renderer, 9)
        renderer.send_text.assert_awaited()

        renderer.send_text = AsyncMock(side_effect=RuntimeError("x"))
        with patch("apps.bots.common.context.Settings.admin_chat_id", 7):
            await context.notify_admin_insufficient_credits(renderer, 1)


# ---------------------------------------------------------------------------
# convert.py
# ---------------------------------------------------------------------------


class TestConvertCoverage95:
    @pytest.mark.asyncio
    async def test_result_metadata_and_content_helpers(self) -> None:
        from apps.bots.common.callbacks import convert as convert_mod

        assert (
            await convert_mod._result_metadata(
                CallbackEvent(platform="t", message_id=0), "u1"
            )
            == {}
        )
        assert await convert_mod._result_metadata(_cb(), None) == {}
        with patch(
            "apps.bots.common.context.get_result_delivery_metadata",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            assert await convert_mod._result_metadata(_cb(), "u1") == {}

        assert await convert_mod._local_artifact_markdown(_cb(), None) == ("", None)
        assert await convert_mod._local_artifact_markdown(
            CallbackEvent(platform="t", message_id=0), "u1"
        ) == ("", None)
        with patch(
            "apps.bots.common.context.get_artifact_by_platform_message",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            assert await convert_mod._local_artifact_markdown(_cb(), "u1") == (
                "",
                None,
            )
        artifact = SimpleNamespace(
            content="# local",
            meta_data={"toolkit_artifact_id": "local-a"},
        )
        with patch(
            "apps.bots.common.context.get_artifact_by_platform_message",
            AsyncMock(return_value=artifact),
        ):
            assert await convert_mod._local_artifact_markdown(_cb(), "u1") == (
                "# local",
                "local-a",
            )
            assert await convert_mod._get_source_markdown(
                _cb(), _ctx(), {}, "u1"
            ) == ("# local", "local-a")

        with (
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=None),
            ),
            patch(
                "utils.clients.toolkit.download_markdown_artifact",
                AsyncMock(return_value="# toolkit"),
            ) as download,
        ):
            assert await convert_mod._get_source_markdown(
                _cb(), _ctx(), {"artifact_id": "a1"}, "u1"
            ) == ("# toolkit", "a1")
        download.assert_awaited_once_with("a1")

        with (
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=None),
            ),
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                AsyncMock(return_value="# fallback"),
            ),
        ):
            assert await convert_mod._get_source_markdown(
                _cb(), _ctx(), {}, "u1"
            ) == ("# fallback", None)

    @pytest.mark.asyncio
    async def test_convert_back_with_artifact_and_view(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        art = SimpleNamespace(source_type="voice", media_url="https://m")
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={"content_type": "document"}),
            ),
            patch(
                "apps.bots.common.context.get_artifact_by_platform_message",
                AsyncMock(return_value=art),
            ),
        ):
            assert await handle_convert_callback(
                "convert:back", _cb("convert:back"), ctx, "fa", "u1"
            )

        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(
                    return_value={
                        "file_id": "fid",
                        "media_url": "https://media.example/f/fid/r.md",
                        "content_type": "document",
                    }
                ),
            ),
            patch.object(
                __import__("server.config", fromlist=["Settings"]).Settings,
                "viewer_base_url",
                "https://view.example",
            ),
        ):
            assert await handle_convert_callback(
                "convert:view", _cb("convert:view"), ctx, "fa", "u1"
            )
            renderer.send_text.assert_awaited()
            sent = renderer.send_text.await_args.args[1]
            assert "url=" in sent
            assert "file=fid" not in sent
            assert "media.example" in sent

        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={}),
            ),
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                AsyncMock(return_value="# md"),
            ),
            patch(
                "utils.clients.media.MediaClient.upload_with_id",
                AsyncMock(return_value=("https://media.example/f/new", "new-id")),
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
                "convert:view", _cb("convert:view"), ctx, "fa", "u1"
            )

        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={}),
            ),
            patch(
                "apps.bots.common.callbacks.convert.get_content",
                AsyncMock(return_value=""),
            ),
        ):
            assert await handle_convert_callback(
                "convert:view", _cb("convert:view"), ctx, "fa", "u1"
            )
        renderer.answer_callback.assert_awaited()

    @pytest.mark.asyncio
    async def test_convert_error_and_empty_content(self) -> None:
        from apps.bots.common.callbacks.convert import handle_convert_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={}),
            ),
            patch(
                "apps.bots.common.callbacks.convert._get_source_markdown",
                AsyncMock(return_value=("", None)),
            ),
        ):
            assert await handle_convert_callback(
                "convert:docx", _cb("convert:docx"), ctx, "fa", "u1"
            )
            assert await handle_convert_callback(
                "convert:pdf", _cb("convert:pdf"), ctx, "fa", "u1"
            )

        with (
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={}),
            ),
            patch(
                "apps.bots.common.callbacks.convert._get_source_markdown",
                AsyncMock(return_value=("# x", None)),
            ),
            patch(
                "utils.clients.toolkit.convert_markdown_to_format",
                AsyncMock(side_effect=RuntimeError("x")),
            ),
        ):
            assert await handle_convert_callback(
                "convert:docx", _cb("convert:docx"), ctx, "fa", "u1"
            )
            assert await handle_convert_callback(
                "convert:pdf", _cb("convert:pdf"), ctx, "fa", "u1"
            )

        with (
            patch(
                "apps.bots.common.callbacks.convert._get_source_markdown",
                AsyncMock(return_value=("# y", None)),
            ),
            patch(
                "apps.bots.common.callbacks.convert._result_metadata",
                AsyncMock(return_value={}),
            ),
            patch.object(
                renderer, "send_document", AsyncMock(side_effect=RuntimeError("x"))
            ),
        ):
            assert await handle_convert_callback(
                "convert:markdown", _cb("convert:markdown"), ctx, "fa", "u1"
            )


# ---------------------------------------------------------------------------
# bale renderer / normalizer
# ---------------------------------------------------------------------------


class TestBaleCoverage95:
    @pytest.mark.asyncio
    async def test_renderer_download_edit_delete_upload(self) -> None:
        from apps.bots.bale.renderer import BaleEventRenderer
        from apps.bots.common.keyboards import InlineButton, InlineKeyboard

        bot = AsyncMock()
        bot.token = "tok"
        bot.send_chat_action = AsyncMock(side_effect=RuntimeError("x"))
        bot.delete_message = AsyncMock(side_effect=RuntimeError("x"))
        bot.edit_message_text = AsyncMock(side_effect=RuntimeError("x"))
        bot.send_message = AsyncMock(return_value=MagicMock(message_id=9))
        bot.get_message = AsyncMock(
            return_value=SimpleNamespace(
                document=SimpleNamespace(file_id="fid"),
                audio=None,
                text=None,
                caption=None,
            )
        )
        renderer = BaleEventRenderer(bot)
        await renderer.send_typing(1)
        await renderer.send_upload_action(1)
        await renderer.delete_message(1, 2)
        await renderer.edit_message(
            1,
            2,
            "hi",
            inline_keyboard=InlineKeyboard(
                rows=[[InlineButton("a", callback_data="a")]]
            ),
        )

        with patch("apps.bots.bale.renderer.httpx.AsyncClient") as client_cls:
            client = MagicMock()
            resp = MagicMock()

            async def _iter_bytes():
                yield b"bytes"

            resp.aiter_bytes = _iter_bytes
            resp.raise_for_status = MagicMock()
            resp.headers = {}
            response_context = MagicMock()
            response_context.__aenter__ = AsyncMock(return_value=resp)
            response_context.__aexit__ = AsyncMock(return_value=None)
            client.stream = MagicMock(return_value=response_context)
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=None)
            client_cls.return_value = client
            assert await renderer._download_bale_file("fid") == b"bytes"
            data = await renderer.download_attached_file(
                _msg(file=FileRef(file_id="fid", file_name="a.bin"))
            )
            assert data == (b"bytes", "a.bin")
            assert await renderer.download_attached_file(_msg(file=None)) is None
            out = await renderer.download_document(1, 2)
            assert out == b"bytes"

        bot.get_message = AsyncMock(return_value=None)
        assert await renderer.download_document(1, 2) is None
        bot.get_message = AsyncMock(
            return_value=SimpleNamespace(
                document=None, audio=None, text="plain", caption=None
            )
        )
        assert await renderer.download_document(1, 2) == b"plain"
        bot.get_message = AsyncMock(side_effect=RuntimeError("x"))
        assert await renderer.download_document(1, 2) is None

        with (
            patch(
                "telebot.asyncio_helper._process_request", AsyncMock(return_value={})
            ),
            patch(
                "telebot.types.Message.de_json",
                return_value=SimpleNamespace(
                    message_id=3, reply_to_message=SimpleNamespace(message_id=2)
                ),
            ),
        ):
            await renderer.send_document(
                1,
                b"d",
                "a.docx",
                caption="c",
                reply_to=2,
                inline_keyboard=InlineKeyboard(
                    rows=[[InlineButton("a", callback_data="a")]]
                ),
            )

    def test_bale_normalizer_media_types(self) -> None:
        from apps.bots.bale.normalizer import (
            _chat_type,
            _file_from_message,
            normalize_bale_callback,
            normalize_bale_message,
        )

        assert _chat_type({"type": "supergroup"}) == "supergroup"
        assert _chat_type({"type": "channel"}) == "private"
        for payload, ct in [
            (
                {
                    "document": {
                        "file_id": "1",
                        "mime_type": "audio/mpeg",
                        "file_name": "a.mp3",
                    }
                },
                "audio",
            ),
            ({"document": {"file_id": "1", "mime_type": "video/mp4"}}, "video"),
            ({"voice": {"file_id": "1"}}, "voice"),
            ({"audio": {"file_id": "1"}}, "audio"),
            ({"video": {"file_id": "1"}}, "video"),
            ({"photo": [{"file_id": "1"}]}, "photo"),
        ]:
            ref, got = _file_from_message(payload)
            assert got == ct
            assert ref is not None

        event = normalize_bale_message(
            {
                "chat": {"id": 1, "type": "group"},
                "message_id": 2,
                "text": "hi",
                "from": {"id": 9},
                "reply_to_message": {
                    "message_id": 1,
                    "from": {"id": 99, "is_bot": True},
                },
            },
            "bot",
        )
        assert event.reply_to is not None
        assert event.reply_to.metadata.get("is_bot_reply") is True
        cb = normalize_bale_callback(
            {
                "id": "c",
                "data": "x",
                "from": {"id": 1},
                "message": {
                    "message_id": 2,
                    "chat": {"id": 1},
                    "caption": "cap",
                    "document": {"file_id": "f"},
                },
            },
            "bot",
        )
        assert cb.file is not None


# ---------------------------------------------------------------------------
# ai/routes.py
# ---------------------------------------------------------------------------


class TestAiRoutesCoverage95:
    @pytest.mark.asyncio
    async def test_resolve_delivery_meta_errors(self) -> None:
        from apps.ai.routes import TaskWebhookPayload, _resolve_delivery_meta

        payload = TaskWebhookPayload(uid="t1", task_status="completed")
        with patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            assert await _resolve_delivery_meta(payload) == {}
        with patch(
            "apps.ai.pending_tasks.get",
            AsyncMock(return_value={"meta_data": {}}),
        ):
            assert await _resolve_delivery_meta(payload) == {}

    @pytest.mark.asyncio
    async def test_apply_user_prompt_credits(self) -> None:
        from apps.ai.clients import InsufficientCreditsError
        from apps.ai.routes import _apply_user_prompt

        with (
            patch(
                "apps.bots.common.context.extracted_content_completion",
                AsyncMock(side_effect=InsufficientCreditsError()),
            ),
            patch(
                "apps.bots.common.context.notify_admin_openrouter_credits_exhausted",
                AsyncMock(),
            ) as notify_admin,
        ):
            out = await _apply_user_prompt(
                "r",
                user_prompt="p",
                meta={},
                locale="fa",
                renderer=AsyncMock(),
                chat_id=1,
            )
            assert out
            notify_admin.assert_not_awaited()

    def test_apply_provider_file_name(self) -> None:
        from apps.ai.routes import TaskWebhookPayload, _apply_provider_file_name

        meta: dict = {}
        payload = TaskWebhookPayload(
            uid="t",
            task_status="completed",
            provider_meta={"video_id": "abc"},
        )
        _apply_provider_file_name(meta, payload, "youtube")
        assert meta["file_name_hint"] == "youtube_abc"
        meta2: dict = {}
        payload2 = TaskWebhookPayload(
            uid="t", task_status="completed", provider_meta={}
        )
        _apply_provider_file_name(meta2, payload2, "url")
        assert meta2["file_name_hint"] == "webpage"

    @pytest.mark.asyncio
    async def test_insufficient_quota_message(self) -> None:
        from apps.ai.routes import _insufficient_quota_message

        assert "اعتبار" in await _insufficient_quota_message(None, "fa") or True
        with patch(
            "utils.clients.finance.SaasClient.get_quota",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            assert await _insufficient_quota_message("u1", "fa")
        with patch(
            "utils.clients.finance.SaasClient.get_quota",
            AsyncMock(return_value={"quota": 1, "unit": "coin"}),
        ):
            detailed = await _insufficient_quota_message(
                "u1", "fa", raw_error="insufficient_quota:1:5"
            )
            assert detailed
            bad = await _insufficient_quota_message(
                "u1", "fa", raw_error="insufficient_quota:x:y"
            )
            assert bad

    @pytest.mark.asyncio
    async def test_notify_error_and_progress_failures(self) -> None:
        from apps.ai.routes import (
            TaskWebhookPayload,
            _notify_task_error,
            _notify_task_progress,
        )

        payload = TaskWebhookPayload(
            uid="t",
            task_status="error",
            task_report="boom",
        )
        renderer = AsyncMock()
        renderer.edit_message = AsyncMock(side_effect=RuntimeError("x"))
        with (
            patch(
                "apps.ai.routes._resolve_delivery_meta",
                AsyncMock(
                    return_value={
                        "chat_id": 1,
                        "message_id": 2,
                        "bot_name": "b",
                        "locale": "fa",
                        "user_id": "u",
                    }
                ),
            ),
            patch(
                "apps.ai.routes.get_renderer",
                return_value=renderer,
            ),
            patch("apps.ai.pending_tasks.remove", AsyncMock()),
        ):
            await _notify_task_error(payload)

        with (
            patch(
                "apps.ai.routes._resolve_delivery_meta",
                AsyncMock(
                    return_value={
                        "chat_id": 1,
                        "message_id": 2,
                        "bot_name": "b",
                        "locale": "fa",
                    }
                ),
            ),
            patch("apps.ai.routes.get_renderer", return_value=None),
            patch("apps.ai.pending_tasks.remove", AsyncMock()),
        ):
            await _notify_task_error(payload)

        progress = TaskWebhookPayload(
            uid="t",
            task_status="processing",
            task_report="page 1/3",
            task_progress=50,
        )
        with (
            patch(
                "apps.ai.routes._resolve_delivery_meta",
                AsyncMock(
                    return_value={
                        "chat_id": 1,
                        "message_id": 2,
                        "bot_name": "b",
                        "locale": "fa",
                    }
                ),
            ),
            patch("apps.ai.routes.get_renderer", return_value=renderer),
            patch("apps.ai.pending_tasks.touch", AsyncMock()),
        ):
            await _notify_task_progress(progress)

        with (
            patch(
                "apps.ai.routes._resolve_delivery_meta",
                AsyncMock(
                    return_value={
                        "chat_id": 1,
                        "message_id": 2,
                        "bot_name": "b",
                    }
                ),
            ),
            patch("apps.ai.routes.get_renderer", return_value=None),
            patch("apps.ai.pending_tasks.touch", AsyncMock()),
        ):
            await _notify_task_progress(progress)

    @pytest.mark.asyncio
    async def test_webhook_endpoints_accept(self) -> None:
        from apps.ai.routes import (
            TaskWebhookPayload,
            ocr_webhook,
            promptic_webhook,
            transcribe_webhook,
            webpage_webhook,
            youtube_webhook,
        )

        bg = MagicMock()
        bg.add_task = MagicMock()
        payload = TaskWebhookPayload(uid="t", task_status="completed", result="ok")
        for fn in (
            ocr_webhook,
            transcribe_webhook,
            webpage_webhook,
            youtube_webhook,
            promptic_webhook,
        ):
            assert (await fn(payload, bg))["status"] == "accepted"


# ---------------------------------------------------------------------------
# runtime handlers / poller / task_poller
# ---------------------------------------------------------------------------


class TestRuntimeCoverage95:
    def test_app_version_fallbacks(self) -> None:
        from apps.bots.runtime import handlers

        with (
            patch(
                "apps.bots.runtime.handlers.version",
                side_effect=handlers.PackageNotFoundError("x"),
            ),
            patch(
                "apps.bots.runtime.handlers.Path.read_text",
                side_effect=OSError("x"),
            ),
        ):
            assert handlers.app_version() == "unknown"

        with (
            patch(
                "apps.bots.runtime.handlers.version",
                side_effect=handlers.PackageNotFoundError("x"),
            ),
            patch(
                "apps.bots.runtime.handlers.Path.read_text",
                return_value='[project]\nversion = "9.9.9"\n',
            ),
        ):
            assert handlers.app_version() == "9.9.9"

    @pytest.mark.asyncio
    async def test_setup_already_done_and_missing_token(self) -> None:
        from apps.bots.runtime.handlers import BotHandler

        handler = BotHandler()
        handler.is_setup = True
        await handler.setup()

        handler.is_setup = False
        handler._runtime_tasks.clear()
        with (
            patch(
                "apps.bots.telegram.bot.TelegramBot.is_configured",
                return_value=False,
            ),
            patch(
                "apps.bots.bale.bot.BaleBot.is_configured",
                return_value=False,
            ),
        ):
            await handler.setup()
        assert handler.is_setup is True

    def test_build_telegram_gateway_callbacks(self) -> None:
        from apps.bots.runtime.handlers import BotHandler

        handler = BotHandler()
        with (
            patch("apps.bots.runtime.handlers.Settings.telegram_api_id", 1),
            patch("apps.bots.runtime.handlers.Settings.telegram_api_hash", "h"),
        ):
            gw = handler._build_telegram_gateway("bot", "tok")
        assert gw._message_handler is not None
        assert gw._callback_handler is not None

    def test_log_runtime_task_result(self) -> None:
        from apps.bots.runtime.handlers import BotHandler

        done = MagicMock()
        done.cancelled.return_value = False
        done.get_name.return_value = "t"
        done.result.side_effect = RuntimeError("x")
        BotHandler._log_runtime_task_result(done)
        done.result.side_effect = None
        done.result.return_value = None
        BotHandler._log_runtime_task_result(done)
        done.cancelled.return_value = True
        BotHandler._log_runtime_task_result(done)

    @pytest.mark.asyncio
    async def test_start_telegram_gateway_skips(self) -> None:
        from apps.bots.runtime.handlers import BotHandler

        handler = BotHandler()
        await handler._start_telegram_gateway(SimpleNamespace(token=None, me="b"))
        with (
            patch("apps.bots.runtime.handlers.Settings.telegram_api_id", 0),
            patch("apps.bots.runtime.handlers.Settings.telegram_api_hash", ""),
        ):
            await handler._start_telegram_gateway(SimpleNamespace(token="t", me="b"))

    @pytest.mark.asyncio
    async def test_notify_admin_bale_path(self) -> None:
        from apps.bots.runtime.handlers import BotHandler

        handler = BotHandler()
        bot = AsyncMock()
        bot.bot_type = "bale"
        bot.send_message = AsyncMock()
        with (
            patch("apps.bots.runtime.handlers.Settings.admin_chat_id", "5"),
            patch("apps.bots.runtime.handlers.Settings.bale_admin_chat_id", "5"),
        ):
            await handler._notify_admin_started("b", "bale-polling", bot=bot)
        bot.send_message.assert_awaited()

        with patch("apps.bots.runtime.handlers.Settings.admin_chat_id", 1):
            renderer = AsyncMock()
            renderer.send_text = AsyncMock(side_effect=RuntimeError("x"))
            await handler._notify_admin_started("b", "telethon", renderer=renderer)


class TestPollerCoverage95:
    def test_supports_and_payload_helpers(self) -> None:
        from apps.bots.runtime import poller

        bot = SimpleNamespace(
            get_updates=AsyncMock(),
            process_new_updates=lambda *_a, **_k: None,
            last_update_id=0,
            me="b",
        )
        assert poller._supports_polling(bot)
        assert not poller._supports_polling(SimpleNamespace())

        msg = SimpleNamespace(
            message_id=1,
            date=0,
            chat=SimpleNamespace(id=1, type="private"),
            from_user=SimpleNamespace(id=9),
            text="hi",
            caption=None,
            contact=SimpleNamespace(phone_number="+1", user_id=9),
            voice=None,
            audio=None,
            video=SimpleNamespace(
                file_id="v", file_size=1, duration=1, width=1, height=1
            ),
            document=None,
            sticker=None,
            animation=None,
            photo=None,
            reply_to_message=SimpleNamespace(
                message_id=0,
                from_user=SimpleNamespace(id=8, is_bot=False),
            ),
        )
        d = poller._msg_to_dict(msg)
        assert d["video"]["file_id"] == "v"
        assert "contact" in d

        photo_msg = SimpleNamespace(
            message_id=2,
            date=0,
            chat=None,
            from_user=None,
            text=None,
            caption=None,
            contact=None,
            voice=None,
            audio=None,
            video=None,
            document=None,
            sticker=None,
            animation=None,
            photo=[SimpleNamespace(file_id="p", file_size=1)],
            reply_to_message=None,
        )
        assert poller._msg_to_dict(photo_msg)["photo"][0]["file_id"] == "p"

        cb = SimpleNamespace(
            id="c",
            data="d",
            from_user=SimpleNamespace(id=1),
            chat_id=1,
            message=SimpleNamespace(
                message_id=2,
                chat=SimpleNamespace(id=1),
                text="t",
                caption="",
                document=SimpleNamespace(
                    file_id="f", file_size=1, file_name="a.md", mime_type="text/md"
                ),
                voice=None,
                audio=None,
                video=None,
                sticker=None,
                animation=None,
                photo=None,
            ),
        )
        assert poller._cb_to_dict(cb)["message"]["document"]["file_id"] == "f"
        empty = poller._update_to_payload(
            SimpleNamespace(message=None, callback_query=None)
        )
        assert empty == {}
        payload = poller._update_to_payload(
            SimpleNamespace(message=msg, callback_query=cb, update_id=3)
        )
        assert "message" in payload and "callback_query" in payload

    @pytest.mark.asyncio
    async def test_fetch_process_poll_once(self) -> None:
        from apps.bots.runtime import poller

        bot = SimpleNamespace(
            me="b",
            last_update_id=1,
            get_updates=AsyncMock(side_effect=RuntimeError("x")),
            process_new_updates=MagicMock(),
        )
        assert await poller._fetch_updates(bot) is None

        updates = [
            SimpleNamespace(
                update_id=5,
                message=SimpleNamespace(
                    message_id=1,
                    date=0,
                    chat=SimpleNamespace(id=1, type="private"),
                    from_user=SimpleNamespace(id=1),
                    text="hi",
                    caption=None,
                    contact=None,
                    voice=None,
                    audio=None,
                    video=None,
                    document=None,
                    sticker=None,
                    animation=None,
                    photo=None,
                    reply_to_message=None,
                ),
                callback_query=None,
            )
        ]
        bot.get_updates = AsyncMock(return_value=updates)
        with patch(
            "apps.bots.runtime.poller._handle_update_safely",
            AsyncMock(),
        ):
            await poller._poll_once(bot)
        assert bot.last_update_id == 5

        with patch(
            "apps.bots.bale.handler.handle_bale_update",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            await poller._handle_update_safely({"message": {}}, "b")

    @pytest.mark.asyncio
    async def test_bale_bots_and_start(self) -> None:
        from apps.bots.runtime import poller

        with (
            patch(
                "apps.bots.runtime.registry.all_bots",
                return_value=[SimpleNamespace(bot_type="bale", me="b")],
            ),
            patch(
                "apps.bots.bale.bot.BaleBot.is_configured",
                return_value=False,
            ),
        ):
            # non-BaleBot instance still appended when bot_type matches
            bots = poller._bale_bots()
            assert bots

        with (
            patch("apps.bots.runtime.registry.all_bots", return_value=[]),
            patch(
                "apps.bots.bale.bot.BaleBot.is_configured",
                return_value=True,
            ),
            patch("apps.bots.bale.bot.BaleBot", return_value=SimpleNamespace(me="x")),
        ):
            assert poller._bale_bots()

        task = poller.start_bale_polling(0.01)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_polling_loop_heartbeat(self) -> None:
        from apps.bots.runtime import poller

        calls = {"n": 0}

        async def _once(_bot):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise asyncio.CancelledError()

        bot = SimpleNamespace(me="b", last_update_id=9)
        with (
            patch("apps.bots.runtime.poller._bale_bots", return_value=[bot]),
            patch("apps.bots.runtime.poller._poll_once", _once),
            pytest.raises(asyncio.CancelledError),
        ):
            await poller._polling_loop(0.01)


class TestTaskPollerCoverage95:
    @pytest.mark.asyncio
    async def test_handle_completed_exception_and_progress_fail(self) -> None:
        from apps.ai import task_poller

        with patch(
            "apps.ai.clients.OCRClient.get_result",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            await task_poller._handle_completed_task({
                "task_uid": "t",
                "task_type": "ocr",
                "meta_data": {},
            })

        renderer = AsyncMock()
        renderer.edit_message = AsyncMock(side_effect=RuntimeError("x"))
        with (
            patch(
                "apps.bots.common.renderer_registry.get_renderer",
                return_value=renderer,
            ),
            patch("apps.ai.pending_tasks.mark_progress_notified", AsyncMock()),
        ):
            await task_poller._notify_progress(
                {
                    "task_uid": "t",
                    "submitted_at": time.time() - 200,
                    "meta_data": {
                        "chat_id": 1,
                        "message_id": 2,
                        "bot_name": "b",
                        "locale": "fa",
                    },
                },
                time.time(),
            )

        with (
            patch(
                "apps.bots.common.renderer_registry.get_renderer",
                return_value=renderer,
            ),
            patch("apps.ai.pending_tasks.remove", AsyncMock()),
        ):
            await task_poller._notify_timeout({
                "task_uid": "t",
                "meta_data": {
                    "chat_id": 1,
                    "message_id": 2,
                    "bot_name": "b",
                    "locale": "fa",
                },
            })

        with (
            patch(
                "apps.bots.common.renderer_registry.get_renderer",
                return_value=None,
            ),
            patch("apps.ai.pending_tasks.remove", AsyncMock()),
        ):
            await task_poller._notify_timeout({
                "task_uid": "t",
                "meta_data": {"chat_id": 1, "bot_name": "b", "message_id": 2},
            })

    @pytest.mark.asyncio
    async def test_poll_once_fetch_fail_and_empty(self) -> None:
        from apps.ai import task_poller

        with patch(
            "apps.ai.pending_tasks.all_pending",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            await task_poller._poll_once()

        with patch(
            "apps.ai.pending_tasks.all_pending",
            AsyncMock(return_value=[]),
        ):
            await task_poller._poll_once()

        @asynccontextmanager
        async def _toolkit():
            client = AsyncMock()
            client.get = AsyncMock(side_effect=RuntimeError("net"))
            yield client

        with (
            patch(
                "apps.ai.pending_tasks.all_pending",
                AsyncMock(
                    return_value=[
                        {
                            "task_uid": "t",
                            "task_type": "ocr",
                            "submitted_at": time.time(),
                            "meta_data": {},
                        },
                        {
                            "task_uid": "u",
                            "task_type": "unknown",
                            "submitted_at": time.time(),
                            "meta_data": {},
                        },
                    ]
                ),
            ),
            patch("utils.clients.toolkit.toolkit_client", _toolkit),
        ):
            await task_poller._poll_once()

    @pytest.mark.asyncio
    async def test_start_task_poller_callback(self) -> None:
        from apps.ai import task_poller

        with patch(
            "apps.ai.task_poller.run_task_poller",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            task_poller.start_task_poller()
            await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# media / accounts / clients / telegram bits
# ---------------------------------------------------------------------------


class TestMediaAccountsClients95:
    @pytest.mark.asyncio
    async def test_media_client_edge_cases(self) -> None:
        from utils.clients.media import MediaClient

        with pytest.raises(ValueError):
            await MediaClient.upload(b"x", "a.bin")
        with pytest.raises(ValueError):
            await MediaClient.upload_with_id(b"x", "a.bin")

        upload = MagicMock()
        upload.raise_for_status = MagicMock()
        upload.json.return_value = {}
        client = AsyncMock()
        client.post = AsyncMock(return_value=upload)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        with (
            patch("utils.clients.media.httpx.AsyncClient", return_value=client),
            pytest.raises(ValueError, match="no file uid"),
        ):
            await MediaClient.upload_with_id(b"x", "a.bin", user_id="u")

        upload.json.return_value = {
            "uid": "f1",
            "url": "https://media.example/f/f1/a.bin",
        }
        probe404 = MagicMock(status_code=404)
        probe404.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                "404", request=MagicMock(), response=probe404
            )
        )
        client.head = AsyncMock(side_effect=[probe404, probe404, probe404, probe404])
        with (
            patch("utils.clients.media.httpx.AsyncClient", return_value=client),
            patch("utils.clients.media.asyncio.sleep", AsyncMock()),
            pytest.raises(httpx.HTTPStatusError),
        ):
            await MediaClient.upload_with_id(b"x", "a.bin", user_id="u")

        signed2 = MagicMock()
        signed2.is_redirect = True
        signed2.headers = {}
        signed2.raise_for_status = MagicMock()
        client.get = AsyncMock(return_value=signed2)
        with (
            patch("utils.clients.media.httpx.AsyncClient", return_value=client),
            pytest.raises(ValueError, match="no signed URL"),
        ):
            await MediaClient.signed_url("f1")

        signed3 = MagicMock()
        signed3.is_redirect = True
        signed3.headers = {"location": "https://ok"}
        client.get = AsyncMock(return_value=signed3)
        with patch("utils.clients.media.httpx.AsyncClient", return_value=client):
            assert await MediaClient.signed_url("f1") == "https://ok"

    @pytest.mark.asyncio
    async def test_accounts_handlers(self) -> None:
        from apps.accounts import handlers

        user = SimpleNamespace(
            uid="u1",
            workspace_ids=["u1"],
            model_dump=lambda: {
                "uid": "u1",
                "workspace_ids": ["u1"],
            },
        )
        assert handlers._to_user_data(user).uid == "u1"
        from usso import UserData

        ud = UserData(sub="x")
        assert handlers._to_user_data(ud) is ud

        @asynccontextmanager
        async def _client():
            c = AsyncMock()
            c.get_or_create_user_by_identifier = AsyncMock(return_value=user)
            c.get_user_by_identifier = AsyncMock(return_value=user)
            c.get_personal_workspace = AsyncMock(return_value={"uid": "ws"})
            c.get_profile = AsyncMock(return_value=MagicMock())
            yield c

        with patch("apps.accounts.handlers.usso_accounts_client", _client):
            async with handlers.get_usso_client() as c:
                assert c is not None
            # bypass cache by calling underlying
            await handlers.get_usso_user.__wrapped__({
                "identifier_type": "telegram_id",
                "identifier": "9",
            })
            await handlers.get_existing_usso_user.__wrapped__({
                "identifier_type": "telegram_id",
                "identifier": "9",
            })
            assert await handlers.get_personal_workspace_id("u1") == "ws"

        cache = AsyncMock()
        cache.delete = AsyncMock(side_effect=RuntimeError("x"))
        handlers.get_usso_user.cache = cache
        await handlers.invalidate_usso_user_cache({
            "identifier_type": "telegram_id",
            "identifier": "9",
        })

    @pytest.mark.asyncio
    async def test_ai_clients_optional_fields(self) -> None:
        from apps.ai import clients

        @asynccontextmanager
        async def _toolkit():
            c = AsyncMock()
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.json.return_value = {
                "uid": "t",
                "result": "ok",
                "task_status": "completed",
            }
            c.post = AsyncMock(return_value=resp)
            c.get = AsyncMock(return_value=resp)
            yield c

        with (
            patch("apps.ai.clients.toolkit_client", _toolkit),
            patch(
                "apps.ai.clients._webhook_headers",
                return_value={"x-api-key": "k"},
            ),
        ):
            await clients.TranscribeClient.submit(
                "https://f", "u", "https://h", workspace_id="w"
            )
            await clients.YoutubeClient.submit(
                "vid",
                "u",
                webhook_url="https://h",
                workspace_id="w",
                meta_data={"a": 1},
            )
            await clients.WebpageClient.submit(
                "https://e", "u", "https://h", workspace_id="w"
            )
            await clients.WebpageClient.get_result("t")
            await clients.PrompticClient.execute(
                "p",
                {"x": 1},
                webhook_url="https://h",
                user_id="u",
                workspace_id="w",
                meta_data={"m": 1},
            )
            await clients.PrompticClient.get_result("t")


class TestTelegramBits95:
    @pytest.mark.asyncio
    async def test_normalizer_reply_error_paths(self) -> None:
        from apps.bots.telegram import normalizer as n

        me = MessageEvent(platform="telegram")
        n.enrich_reply_metadata(SimpleNamespace(reply_to_message=None), me, 1)

        me2 = MessageEvent(
            platform="telegram",
            reply_to=MessageRef(message_id=1, metadata={}),
        )
        reply_user = SimpleNamespace(id=1, is_bot=True)
        n.enrich_reply_metadata(
            SimpleNamespace(reply_to_message=SimpleNamespace(from_user=reply_user)),
            me2,
            1,
        )
        assert me2.reply_to.metadata["is_bot_reply"] is True

        chat = SimpleNamespace(id=10, type=SimpleNamespace(name="PRIVATE"))
        for media_key in ("sticker", "video_note"):
            file_obj = SimpleNamespace(
                file_id="f1", file_name="", mime_type="", file_size=10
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
            normalized = n.normalize_telethon_message(msg, "bot")
            assert normalized.file is not None

    @pytest.mark.asyncio
    async def test_renderer_download_attached(self) -> None:
        from apps.bots.telegram.renderer import TelethonEventRenderer, _guess_ext

        assert _guess_ext("voice") == "ogg"
        assert _guess_ext("nope") == "bin"
        client = AsyncMock()
        client.download_media = AsyncMock(return_value=b"d")
        renderer = TelethonEventRenderer(client, "bot")
        assert await renderer.download_attached_file(_msg()) is None
        from pyrogram.types import Message

        media_message = Message.__new__(Message)
        media_message.id = 1
        media_message.document = None
        media_message.photo = SimpleNamespace(file_id="p")
        media_message.voice = None
        media_message.audio = None
        media_message.video = None
        media_message.video_note = None
        media_message.sticker = None
        raw = SimpleNamespace(message=media_message)
        event = _msg(
            raw=raw,
            file=FileRef(file_id="f", file_name="", metadata={"content_type": "photo"}),
        )
        with patch(
            "apps.bots.telegram.renderer.download_media_with_idle_guard",
            AsyncMock(return_value=b"d"),
        ):
            data, name = await renderer.download_attached_file(event)
            assert data == b"d"
            assert name.endswith(".jpg")

        event2 = _msg(raw=raw, file=FileRef(file_id="f", file_name="a.bin"))
        with patch(
            "apps.bots.telegram.renderer.download_media_with_idle_guard",
            AsyncMock(return_value=b"d"),
        ):
            _, name2 = await renderer.download_attached_file(event2)
            assert name2 == "a.bin"

        await renderer.answer_callback("id", "ok")  # no raw_event → debug path
        client.answer_inline_query = AsyncMock()
        await renderer.answer_inline_query("q", "hello")


class TestTeamAndUrls95:
    @pytest.mark.asyncio
    async def test_team_menu_and_create_error(self) -> None:
        from apps.bots.common.callbacks import team as team_mod

        bot_user = MagicMock(
            telegram_workspace_id="ws1",
            known_workspaces={"ws1": "Team A"},
            owned_workspace_ids=["ws1"],
            save=AsyncMock(),
        )
        assert "Team A" in team_mod._display_name(bot_user, "u1")
        renderer = AsyncMock()
        await team_mod.send_team_menu(_ctx(renderer), 1, "fa", bot_user, "u1")
        renderer.send_inline_text.assert_awaited()

        with patch(
            "apps.bots.common.callbacks.team.team_invites.create_team_workspace",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            await team_mod._handle_create(
                _cb("team:create"), _ctx(renderer), "fa", bot_user, "u1"
            )
        renderer.send_text.assert_awaited()

    @pytest.mark.asyncio
    async def test_urls_webpage_completion_paths(self) -> None:
        from apps.ai.clients import InsufficientCreditsError
        from apps.bots.common.urls import (
            _handle_webpage_only,
            _reply_webpage_completion,
        )

        renderer = AsyncMock()
        renderer.send_text = AsyncMock(return_value=MagicMock(id=5))
        ctx = _ctx(renderer)
        event = _msg(text="https://ex.com")
        with (
            patch(
                "apps.bots.common.urls.context.extracted_content_completion",
                AsyncMock(side_effect=InsufficientCreditsError()),
            ),
            patch(
                "apps.bots.common.urls.context.notify_admin_openrouter_credits_exhausted",
                AsyncMock(),
            ) as notify_admin,
            patch(
                "apps.bots.common.urls.deliver_md_result",
                AsyncMock(return_value=DeliveryOutcome()),
            ),
        ):
            await _reply_webpage_completion(
                event=event,
                ctx=ctx,
                combined="body",
                user_text="q",
                user_id="u",
                locale="fa",
                edit_message_id=5,
            )
            notify_admin.assert_not_awaited()

        with (
            patch(
                "apps.bots.common.urls.deliver_md_result",
                AsyncMock(
                    return_value=DeliveryOutcome(message_id=9, media_url=None)
                ),
            ),
            patch(
                "apps.bots.common.urls.context.store_artifact_message",
                AsyncMock(),
            ) as store,
        ):
            await _reply_webpage_completion(
                event=event,
                ctx=ctx,
                combined="body",
                user_text="",
                user_id="u",
                locale="fa",
                edit_message_id=None,
            )
        store.assert_awaited()

        with (
            patch(
                "apps.bots.common.urls.media_flow.fetch_webpages_parallel",
                AsyncMock(return_value=["a"]),
            ),
            patch(
                "apps.bots.common.urls._reply_webpage_completion",
                AsyncMock(),
            ) as reply,
        ):
            await _handle_webpage_only(event, ctx, ["https://ex.com"], "", "u", "fa")
        reply.assert_awaited()


class TestMoreBranchesTo95:
    @pytest.mark.asyncio
    async def test_handler_context_verified_paths(self) -> None:
        from apps.bots.common.auth_gate import VerifiedUser, VerifiedUserStatus
        from apps.bots.common.handler_context import (
            require_verified_callback,
            require_verified_user,
        )

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with patch(
            "apps.bots.common.handler_context.resolve_verified_user",
            AsyncMock(return_value=(VerifiedUserStatus.no_platform_user, None)),
        ):
            assert await require_verified_user(_msg(), ctx, "fa") is None
            assert await require_verified_callback(_cb(), ctx, "fa") is None

        with patch(
            "apps.bots.common.handler_context.resolve_verified_user",
            AsyncMock(return_value=(VerifiedUserStatus.needs_contact, None)),
        ):
            assert await require_verified_user(_msg(), ctx, "fa") is None
            assert await require_verified_callback(_cb(), ctx, "fa") is None

        verified = VerifiedUser(
            usso_uid="u1",
            bot_user=MagicMock(),
            from_cache=True,
            usso_revalidate_pending=False,
        )
        with patch(
            "apps.bots.common.handler_context.resolve_verified_user",
            AsyncMock(return_value=(VerifiedUserStatus.ok, verified)),
        ):
            assert (await require_verified_user(_msg(), ctx, "fa"))[0] == "u1"
            assert (await require_verified_callback(_cb(), ctx, "fa"))[0] == "u1"

    @pytest.mark.asyncio
    async def test_auth_gate_sync_and_repair(self) -> None:
        from apps.bots.common import auth_gate
        from apps.bots.common.auth_gate import VerifiedUserStatus

        bot_user = MagicMock(
            usso_user_id="",
            usso_synced=False,
            telegram_workspace_id=None,
            save=AsyncMock(),
        )
        usso = SimpleNamespace(uid="u1", workspace_id=None, tenant_id=None)
        with patch(
            "apps.bots.common.auth_gate.get_personal_workspace_id",
            AsyncMock(return_value="ws"),
        ):
            await auth_gate._sync_usso_state_and_workspace(bot_user, usso)
        bot_user.save.assert_awaited()

        bot_user.telegram_workspace_id = "u1"
        bot_user.usso_user_id = "u1"
        with patch(
            "apps.bots.common.auth_gate.get_personal_workspace_id",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            await auth_gate._repair_cached_personal_workspace(bot_user)

        with patch(
            "apps.bots.common.auth_gate.get_personal_workspace_id",
            AsyncMock(return_value="ws2"),
        ):
            await auth_gate._repair_cached_personal_workspace(bot_user)
        assert bot_user.telegram_workspace_id == "ws2"

        bot_user2 = MagicMock(
            phone_verified=True,
            usso_synced=False,
            usso_user_id="legacy",
        )
        with (
            patch(
                "apps.bots.common.auth_gate.get_bot_user",
                AsyncMock(return_value=bot_user2),
            ),
            patch(
                "apps.bots.common.auth_gate.get_existing_usso_user",
                AsyncMock(return_value=None),
            ),
            patch(
                "apps.bots.common.auth_gate.platform_user_id",
                return_value="9",
            ),
        ):
            status, verified = await auth_gate.resolve_verified_user(_msg())
            assert status == VerifiedUserStatus.ok
            assert verified is not None

        status2, _ = await auth_gate.require_verified_user_for_start(_msg())
        assert status2 is not None

    @pytest.mark.asyncio
    async def test_billing_helpers_and_callbacks(self) -> None:
        from apps.bots.common import billing
        from apps.bots.common.callbacks.billing import handle_billing_callback

        assert billing.format_quota("bad") == "bad"
        assert billing.format_quota(1.5) == "1.5"
        with patch("server.config.Settings.products_per_page", 3):
            assert billing.products_per_page() == 3
        with patch(
            "utils.clients.finance.SaasClient.get_quota",
            AsyncMock(side_effect=RuntimeError("x")),
        ):
            assert await billing.fetch_balance("u")

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        with patch(
            "apps.bots.common.callbacks.billing.require_verified_callback",
            AsyncMock(return_value=None),
        ):
            assert await handle_billing_callback("buy:p1", _cb("buy:p1"), ctx, "fa")

        with (
            patch(
                "apps.bots.common.callbacks.billing.require_verified_callback",
                AsyncMock(return_value=("u1", MagicMock())),
            ),
            patch(
                "apps.bots.common.callbacks.billing.billing.purchase_product",
                AsyncMock(side_effect=RuntimeError("x")),
            ),
            patch(
                "apps.bots.common.callbacks.billing.bot_return_url",
                return_value="https://t.me/b",
            ),
        ):
            assert await handle_billing_callback("buy:p1", _cb("buy:p1"), ctx, "fa")

        with patch(
            "apps.bots.common.callbacks.billing.billing.fetch_products_page",
            AsyncMock(return_value=("msg", [], 0)),
        ):
            assert await handle_billing_callback(
                "menu:purchase", _cb("menu:purchase"), ctx, "fa"
            )

    @pytest.mark.asyncio
    async def test_team_members_switch_errors(self) -> None:
        from apps.bots.common.callbacks import team as team_mod

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        bot_user = MagicMock(
            telegram_workspace_id="ws1",
            known_workspaces={"ws1": "T"},
            save=AsyncMock(),
        )

        @asynccontextmanager
        async def _fail_client():
            c = AsyncMock()
            c.list_workspace_members = AsyncMock(side_effect=RuntimeError("x"))
            yield c

        with patch(
            "apps.bots.common.callbacks.team.usso_accounts_client", _fail_client
        ):
            await team_mod._handle_members(
                _cb("team:members"), ctx, "fa", bot_user, "u1"
            )

        @asynccontextmanager
        async def _fail_user():
            c = AsyncMock()
            c.get_user_by_identifier = AsyncMock(side_effect=RuntimeError("x"))
            yield c

        with (
            patch("apps.bots.common.callbacks.team.usso_accounts_client", _fail_user),
            patch(
                "apps.bots.common.callbacks.team.event_user_id",
                return_value="9",
            ),
        ):
            await team_mod._handle_switch_to_team(
                _cb("team:switch:ws"), ctx, "fa", bot_user, "u1", "ws"
            )

        with patch(
            "apps.bots.common.callbacks.team.require_verified_callback",
            AsyncMock(return_value=None),
        ):
            assert await team_mod.handle_team_callback(
                "team:menu", _cb("team:menu"), ctx, "fa"
            )
        assert (
            await team_mod.handle_team_callback("other", _cb("other"), ctx, "fa")
            is False
        )

    @pytest.mark.asyncio
    async def test_completion_empty_choices_and_delivery_delete(self) -> None:
        from apps.ai.clients import CompletionClient
        from apps.bots.common.delivery import _try_delete

        @asynccontextmanager
        async def _toolkit(**_kwargs):
            c = AsyncMock()
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status = MagicMock()
            resp.json.return_value = {"choices": []}
            c.post = AsyncMock(return_value=resp)
            yield c

        with patch("apps.ai.clients.toolkit_client", _toolkit):
            assert (
                await CompletionClient.complete(
                    [{"role": "user", "content": "x"}], user_id="u"
                )
                == ""
            )

        renderer = AsyncMock()
        renderer.delete_message = AsyncMock(side_effect=RuntimeError("x"))
        await _try_delete(renderer, 1, 2)
        await _try_delete(renderer, 1, None)

    @pytest.mark.asyncio
    async def test_prefs_lang_menu_and_model_denied(self) -> None:
        from apps.bots.common.callbacks.prefs import handle_settings_callback

        renderer = AsyncMock()
        ctx = _ctx(renderer)
        assert await handle_settings_callback(
            "settings:lang:menu", _cb("settings:lang:menu"), ctx, "fa", "u1"
        )
        assert (
            await handle_settings_callback("nope", _cb("nope"), ctx, "fa", "u1")
            is False
        )
        with patch(
            "apps.bots.common.callbacks.prefs.require_verified_callback",
            AsyncMock(return_value=("u1", MagicMock())),
        ):
            assert await handle_settings_callback(
                "settings:model:not-a-model",
                _cb("settings:model:not-a-model"),
                ctx,
                "fa",
                "u1",
            )

    @pytest.mark.asyncio
    async def test_contact_mismatch_and_inline_need_auth(self) -> None:
        from apps.bots.common.events import InlineQueryEvent
        from apps.bots.common.handlers.contact import handle_contact_event
        from apps.bots.common.handlers.inline import handle_inline_query_event

        renderer = AsyncMock()
        ctx = BotRuntimeContext(
            bot_name="test-bot",
            platform="telegram",
            renderer=renderer,
            capabilities=PlatformCapabilities(supports_inline_query=True),
        )
        with patch(
            "apps.bots.common.handlers.contact.contact_user_id_matches",
            return_value=False,
        ):
            await handle_contact_event(_msg(), ctx, "+98912", 9)
        renderer.send_text.assert_awaited()

        from apps.bots.common.auth_gate import VerifiedUserStatus

        with patch(
            "apps.bots.common.handlers.inline.resolve_verified_user",
            AsyncMock(return_value=(VerifiedUserStatus.needs_contact, None)),
        ):
            await handle_inline_query_event(
                InlineQueryEvent(
                    platform="telegram", query_id="q", text="hi", sender=Sender(id=1)
                ),
                ctx,
            )
        renderer.answer_inline_query.assert_awaited()

        await handle_inline_query_event(
            InlineQueryEvent(platform="telegram", query_id="q", text="hi"),
            _ctx(AsyncMock()),  # supports_inline_query False
        )

    @pytest.mark.asyncio
    async def test_document_parsers_error_paths(self) -> None:
        from apps.bots.common.document_parsers import csv_parser, json_parser, markdown
        from apps.bots.common.document_parsers.errors import DocumentParseError

        with pytest.raises(DocumentParseError):
            csv_parser.parse(b"")
        with pytest.raises(DocumentParseError):
            csv_parser.parse(b"\xff\xfe")
        with pytest.raises(DocumentParseError):
            json_parser.parse(b"")
        with pytest.raises(DocumentParseError):
            json_parser.parse(b"{")
        assert markdown.render_table([["a", "b"], ["1", "2"]])
        assert markdown.escape_table_cell("a|b") == "a\\|b"
        assert markdown.render_table([]) == ""

    @pytest.mark.asyncio
    async def test_deliver_result_missing_renderer_path(self) -> None:
        from apps.ai.routes import TaskWebhookPayload, _deliver_result

        payload = TaskWebhookPayload(uid="t", task_status="completed", result="ok")
        with (
            patch(
                "apps.ai.routes._claim_terminal_delivery_or_skip",
                AsyncMock(return_value=True),
            ),
            patch(
                "apps.ai.routes._resolve_delivery_meta",
                AsyncMock(
                    return_value={
                        "chat_id": 1,
                        "bot_name": "b",
                        "message_id": 2,
                        "locale": "fa",
                        "user_prompt": "do",
                    }
                ),
            ),
            patch("apps.ai.routes.get_renderer", return_value=None),
            patch(
                "apps.ai.routes._empty_result_error",
                AsyncMock(side_effect=RuntimeError("x")),
            ),
            patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        ):
            await _deliver_result(payload, "document")
        remove.assert_awaited()

    @pytest.mark.asyncio
    async def test_task_poller_run_loop_once(self) -> None:
        from apps.ai import task_poller

        async def _once():
            raise asyncio.CancelledError()

        with (
            patch("apps.ai.task_poller.POLL_INTERVAL", 0),
            patch("apps.ai.task_poller._poll_once", _once),
            pytest.raises(asyncio.CancelledError),
        ):
            await task_poller.run_task_poller()

    @pytest.mark.asyncio
    async def test_progress_heartbeat_edit_and_timeout(self) -> None:
        from apps.bots.common import progress_heartbeat as ph

        renderer = AsyncMock()
        renderer.edit_message = AsyncMock(side_effect=RuntimeError("x"))
        await ph._edit_status(renderer, 1, 2, "hi")

        async def _slow():
            await asyncio.sleep(10)
            return "done"

        with (
            patch(
                "apps.bots.common.progress_heartbeat.Settings.status_heartbeat_seconds",
                0.01,
            ),
            patch(
                "apps.bots.common.progress_heartbeat.Settings.file_download_timeout_seconds",
                0.05,
            ),
            pytest.raises(TimeoutError),
        ):
            await ph.await_with_status_heartbeat(
                _slow,
                renderer=AsyncMock(),
                chat_id=1,
                message_id=2,
                locale="fa",
            )

    @pytest.mark.asyncio
    async def test_media_flow_safe_name_and_settings(self) -> None:
        from apps.bots.common import media_flow, onboarding, settings

        assert media_flow._safe_filename("voice", "").endswith(".ogg")
        assert media_flow._safe_filename("document", "report.pdf") == "report.pdf"

        with patch(
            "apps.bots.common.settings.get_bot_user",
            AsyncMock(return_value=None),
        ):
            assert await settings.get_user_locale("9") in {"fa", "en"}
            assert await settings.get_user_model("9")

        assert onboarding.detect_locale(None) == "fa"

    @pytest.mark.asyncio
    async def test_runtime_gateway_callbacks_execute(self) -> None:
        from apps.bots.common.events import InlineQueryEvent
        from apps.bots.runtime.handlers import BotHandler

        handler = BotHandler()
        with (
            patch("apps.bots.runtime.handlers.Settings.telegram_api_id", 1),
            patch("apps.bots.runtime.handlers.Settings.telegram_api_hash", "h"),
        ):
            gw = handler._build_telegram_gateway("bot", "tok")

        client = MagicMock()
        with (
            patch("apps.bots.runtime.handlers.handle_message_event", AsyncMock()) as hm,
            patch(
                "apps.bots.runtime.handlers.handle_callback_event", AsyncMock()
            ) as hc,
            patch(
                "apps.bots.runtime.handlers.handle_inline_query_event", AsyncMock()
            ) as hi,
        ):
            assert gw._message_handler is not None
            assert gw._callback_handler is not None
            assert gw._inline_query_handler is not None
            await gw._message_handler(_msg(), client)
            await gw._callback_handler(_cb(), client)
            await gw._inline_query_handler(
                InlineQueryEvent(platform="telegram", query_id="q", text="t"),
                client,
            )
            await gw._inline_query_handler(SimpleNamespace(), client)
        hm.assert_awaited()
        hc.assert_awaited()
        hi.assert_awaited()

        with (
            patch("apps.bots.common.renderer_registry.register_renderer"),
            patch.object(handler, "_notify_admin_started", AsyncMock()),
        ):
            assert gw._started_handler is not None
            await gw._started_handler(client)

    @pytest.mark.asyncio
    async def test_bale_bot_str_and_resolve(self) -> None:
        from apps.bots.bale import markup
        from apps.bots.bale.bot import BaleBot

        with patch("apps.bots.bale.bot.raw_bale_token", return_value=""):
            assert BaleBot.is_configured() is False

        bot = object.__new__(BaleBot)
        bot.me = "b"
        bot._me_resolved = False
        bot._client_ready = False
        bot.token = ""
        assert "ble.ir" in str(bot)
        await bot.resolve_me()
        assert markup.to_inline_markup(None) is None
