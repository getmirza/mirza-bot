import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common.events import CallbackEvent, FileRef, MessageEvent, Sender
from apps.bots.common.handlers import messages


@pytest.mark.parametrize("file", [None, FileRef("fid", "a.ogg")])
@pytest.mark.parametrize("choice", ["go", "cancel"])
async def test_user_approval_is_scoped_and_single_use(file, choice):
    ctx = SimpleNamespace(renderer=AsyncMock(), bot_name="test")
    user = SimpleNamespace(
        confirm_media=True,
        telegram_workspace_id="w",
        known_workspaces={},
        phone_number=None,
        telegram_user_id="56",
    )
    event = MessageEvent(
        chat_id=12,
        message_id=34 + int(bool(file)) + 2 * int(choice == "cancel"),
        sender=Sender(id=56),
        file=file,
        metadata={
            "forwarded": True,
            "forward_from": {"username": "channel"},
            "message_thread_id": 7,
            "private": "omit",
        },
        content_type="voice" if file else "text",
    )
    value = "" if file else "https://youtu.be/dQw4w9WgXcQ"
    with (
        patch.object(messages, "_handle_attachment", AsyncMock()) as media,
        patch.object(messages, "handle_urls_message", AsyncMock()) as links,
    ):
        await messages._route_verified_message(
            event,
            ctx,
            value,
            locale="fa",
            usso_uid="u",
            bot_user=user,
            workspace_id="w",
        )
        media.assert_not_awaited()
        links.assert_not_awaited()
        from apps.bots.common import processing_confirmation as pc

        buttons = ctx.renderer.send_inline_text.await_args.args[2].rows[0]
        cb = CallbackEvent(
            chat_id=12,
            message_id=35,
            callback_id="x",
            sender=Sender(id=57),
            data=buttons[0 if choice == "go" else 1].callback_data,
        )
        with patch.object(
            pc, "require_verified_callback", AsyncMock(return_value=("u", user))
        ):
            await pc.handle(cb, ctx, "fa")
            media.assert_not_awaited()
            links.assert_not_awaited()
            cb.sender = event.sender
            await asyncio.gather(pc.handle(cb, ctx, "fa"), pc.handle(cb, ctx, "fa"))
        assert media.await_count == int(choice == "go" and bool(file))
        assert links.await_count == int(choice == "go" and not file)
        if media.await_count:
            restored = media.await_args.args[0]
            assert restored.metadata["forwarded"] is True
            assert restored.metadata["forward_from"] == {"username": "channel"}
            assert restored.metadata["message_thread_id"] == 7
            assert "private" not in restored.metadata
            from apps.bots.telegram.renderer import KurigramEventRenderer

            client = AsyncMock()
            client.download_media.return_value = b"voice"
            renderer = KurigramEventRenderer(client, "test")
            assert await renderer.download_attached_file(restored) == (
                b"voice",
                "a.ogg",
            )
            assert client.download_media.await_args.args[0] == "fid"


async def test_settings_offer_confirmation_without_enabling_it_on_menu_open():
    from apps.bots.common.callbacks.prefs import handle_settings_callback
    from apps.bots.common.keyboards import settings_language_keyboard

    assert any(
        b.callback_data == "settings:confirm:menu"
        for row in settings_language_keyboard().rows
        for b in row
    )
    ctx = SimpleNamespace(renderer=AsyncMock(), bot_name="test")
    user = SimpleNamespace(confirm_media=False, save=AsyncMock(), platform="telegram")
    event = CallbackEvent(chat_id=12, message_id=35, sender=Sender(id=12))
    with patch("apps.bots.common.settings.get_bot_user", AsyncMock(return_value=user)):
        for mode in ["menu", "on", "off"]:
            assert await handle_settings_callback(
                "settings:confirm:" + mode, event, ctx, "fa", "12"
            )
            assert user.confirm_media == (mode == "on")
        assert user.save.await_count == 2
