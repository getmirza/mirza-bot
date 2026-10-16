from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pyrogram.types import Message

from apps.bots.bale.normalizer import normalize_bale_message
from apps.bots.common.events import FileRef, MessageEvent
from apps.bots.telegram.normalizer import normalize_kurigram_message
from apps.bots.telegram.renderer import KurigramEventRenderer


def test_telegram_group_reply_to_media_borrows_file_ref():
    # Parent message containing a voice file
    parent_voice = MagicMock()
    parent_voice.file_id = "voice_file_123"
    parent_voice.mime_type = "audio/ogg"
    parent_voice.file_size = 45000
    parent_voice.duration = 15

    parent_msg = MagicMock()
    parent_msg.id = 100
    parent_msg.voice = parent_voice
    parent_msg.audio = None
    parent_msg.video = None
    parent_msg.document = None
    parent_msg.photo = None
    parent_msg.video_note = None
    parent_msg.sticker = None

    # Child message in group replying to parent message with "@mirzabenevisbot"
    child_chat = MagicMock()
    child_chat.id = -100123456789
    child_chat.type.name = "SUPERGROUP"

    child_user = MagicMock()
    child_user.id = 98765
    child_user.username = "test_user"
    child_user.first_name = "User"
    child_user.last_name = None

    child_msg = MagicMock()
    child_msg.id = 101
    child_msg.chat = child_chat
    child_msg.from_user = child_user
    child_msg.text = "@mirzabenevisbot transcribe this"
    child_msg.caption = None
    child_msg.voice = None
    child_msg.audio = None
    child_msg.video = None
    child_msg.document = None
    child_msg.photo = None
    child_msg.video_note = None
    child_msg.sticker = None
    child_msg.reply_to_message = parent_msg

    event = normalize_kurigram_message(child_msg, "mirzabenevisbot")

    assert event.chat_type == "supergroup"
    assert event.file is not None
    assert event.file.file_id == "voice_file_123"
    assert event.content_type == "voice"
    assert event.reply_to is not None
    assert event.reply_to.message_id == 100


def test_bale_group_reply_to_media_borrows_file_ref():
    parent_payload = {
        "message_id": 200,
        "from": {"id": 111, "first_name": "Speaker"},
        "voice": {
            "file_id": "bale_voice_999",
            "file_size": 12000,
            "duration": 5,
        },
    }

    child_payload = {
        "message_id": 201,
        "chat": {"id": -500123, "type": "group"},
        "from": {"id": 222, "first_name": "Listener"},
        "text": "@mirzabenevis_bot بنویس",
        "reply_to_message": parent_payload,
    }

    event = normalize_bale_message(child_payload, "mirzabenevis_bot")

    assert event.chat_type == "group"
    assert event.file is not None
    assert event.file.file_id == "bale_voice_999"
    assert event.content_type == "voice"
    assert event.reply_to is not None
    assert event.reply_to.message_id == 200


def _telegram_voice_parent(*, from_bot: bool = False) -> MagicMock:
    parent_voice = MagicMock()
    parent_voice.file_id = "voice_file_123"
    parent_voice.mime_type = "audio/ogg"
    parent_voice.file_size = 45000
    parent_voice.duration = 15

    parent_msg = MagicMock()
    parent_msg.id = 100
    parent_msg.from_user.is_bot = from_bot
    parent_msg.voice = parent_voice
    for attr in ("audio", "video", "document", "photo", "video_note", "sticker"):
        setattr(parent_msg, attr, None)
    return parent_msg


def _telegram_text_reply(chat_type: str, parent: MagicMock) -> MagicMock:
    child_msg = MagicMock()
    child_msg.id = 101
    child_msg.chat.id = -100123456789
    child_msg.chat.type.name = chat_type
    child_msg.from_user.id = 98765
    child_msg.text = "@mirzabenevisbot"
    child_msg.caption = None
    for attr in (
        "voice",
        "audio",
        "video",
        "document",
        "photo",
        "video_note",
        "sticker",
    ):
        setattr(child_msg, attr, None)
    child_msg.reply_to_message = parent
    return child_msg


def test_telegram_private_reply_to_media_keeps_text_flow():
    event = normalize_kurigram_message(
        _telegram_text_reply("PRIVATE", _telegram_voice_parent()), "mirzabenevisbot"
    )

    assert event.file is None
    assert event.content_type == "text"


def test_telegram_group_reply_to_bot_media_keeps_text_flow():
    event = normalize_kurigram_message(
        _telegram_text_reply("SUPERGROUP", _telegram_voice_parent(from_bot=True)),
        "mirzabenevisbot",
    )

    assert event.file is None
    assert event.content_type == "text"


def _bale_payload(chat_type: str, *, parent_is_bot: bool = False) -> dict:
    return {
        "message_id": 201,
        "chat": {"id": -500123, "type": chat_type},
        "from": {"id": 222, "first_name": "Listener"},
        "text": "@mirzabenevis_bot",
        "reply_to_message": {
            "message_id": 200,
            "from": {"id": 111, "is_bot": parent_is_bot},
            "voice": {"file_id": "bale_voice_999", "file_size": 12000},
        },
    }


def test_bale_private_reply_to_media_keeps_text_flow():
    event = normalize_bale_message(_bale_payload("private"), "mirzabenevis_bot")

    assert event.file is None
    assert event.content_type == "text"


def test_bale_group_reply_to_bot_media_keeps_text_flow():
    event = normalize_bale_message(
        _bale_payload("group", parent_is_bot=True), "mirzabenevis_bot"
    )

    assert event.file is None
    assert event.content_type == "text"


def _pyrogram_message(**kwargs: object) -> Message:
    msg = Message.__new__(Message)
    msg.id = 1
    for attr in (
        "document",
        "photo",
        "voice",
        "audio",
        "video",
        "video_note",
        "sticker",
        "text",
        "caption",
        "reply_to_message",
    ):
        setattr(msg, attr, None)
    for key, value in kwargs.items():
        setattr(msg, key, value)
    return msg


@pytest.mark.asyncio
async def test_renderer_downloads_borrowed_file_from_reply_to_message():
    parent = _pyrogram_message(id=100, voice=SimpleNamespace(file_id="v"))
    child = _pyrogram_message(id=101, text="@mirzabenevisbot", reply_to_message=parent)
    client = AsyncMock()
    client.download_media = AsyncMock(return_value=b"voice-bytes")
    renderer = KurigramEventRenderer(client, "mirzabenevisbot")
    event = MessageEvent(
        platform="telegram",
        raw=child,
        file=FileRef(
            file_id="v",
            file_name="voice.ogg",
            metadata={"telegram_message_id": 100, "content_type": "voice"},
        ),
    )

    result = await renderer.download_attached_file(event)

    assert result == (b"voice-bytes", "voice.ogg")
    assert client.download_media.await_args.args[0] is parent


@pytest.mark.asyncio
async def test_renderer_ignores_reply_media_when_event_has_no_file():
    parent = _pyrogram_message(id=100, voice=SimpleNamespace(file_id="v"))
    child = _pyrogram_message(id=101, text="hi", reply_to_message=parent)
    client = AsyncMock()
    renderer = KurigramEventRenderer(client, "mirzabenevisbot")

    result = await renderer.download_attached_file(
        MessageEvent(platform="telegram", raw=child)
    )

    assert result is None
    client.download_media.assert_not_awaited()
