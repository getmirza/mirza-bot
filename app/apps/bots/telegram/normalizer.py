"""Normalize Kurigram (Pyrogram) updates into shared bot event types."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from apps.bots.common.attachment_kind import classify_document_kind
from apps.bots.common.events import (
    CallbackEvent,
    ChatType,
    FileRef,
    MessageEvent,
    MessageRef,
    Sender,
    as_chat_type,
    as_content_type,
)

if TYPE_CHECKING:
    from pyrogram.types import CallbackQuery, Message

logger = logging.getLogger(__name__)


def kurigram_chat_type(chat: object | None) -> ChatType:
    """Map a Kurigram chat entity to private | group | supergroup."""
    if chat is None:
        return "private"
    chat_type = getattr(chat, "type", None)
    if chat_type is not None:
        name = getattr(chat_type, "name", str(chat_type)).upper()
        if name in {"SUPERGROUP", "FORUM"}:
            return "supergroup"
        if name in {"GROUP", "CHANNEL"}:
            return "group"
        return "private"
    if getattr(chat, "title", None):
        return "group"
    return "private"


def _build_sender(user: object | None) -> Sender | None:
    if user is None:
        return None
    user_id = getattr(user, "id", 0)
    return Sender(
        id=user_id,
        is_bot=bool(getattr(user, "is_bot", False)),
        username=getattr(user, "username", None),
        first_name=getattr(user, "first_name", None),
        last_name=getattr(user, "last_name", None),
        metadata={
            "platform_user_id": user_id,
            "telegram_user_id": user_id,
        },
    )


_FORWARD_FIELDS = (
    "forward_origin",
    "forward_from_chat",
    "forward_from",
    "forward_sender_name",
    "forward_date",
)


def _forward_entity(
    kind: str, entity: object | None, title: str | None = None
) -> dict[str, object]:
    """Normalize one Telegram forward source without keeping message content."""
    if kind in {"user", "hidden"}:
        # A third person (visible or privacy-hidden): keep only the kind.
        return {"kind": kind}
    entity_id = getattr(entity, "id", None)
    return {
        "kind": kind,
        "id": str(entity_id) if entity_id is not None else None,
        "username": getattr(entity, "username", None),
        "title": title
        or getattr(entity, "title", None)
        or " ".join(
            part
            for part in (
                getattr(entity, "first_name", None),
                getattr(entity, "last_name", None),
            )
            if part
        )
        or None,
    }


def _forward_from(message: Message) -> dict[str, object] | None:
    """Extract modern or legacy Telegram forward identity fields."""
    origin = getattr(message, "forward_origin", None)
    origin_type = getattr(getattr(origin, "type", None), "value", None) or getattr(
        getattr(origin, "type", None), "name", None
    ) or getattr(origin, "type", None)
    normalized_type = str(origin_type or "").lower()
    channel = getattr(origin, "chat", None) or getattr(message, "forward_from_chat", None)
    user = getattr(origin, "sender_user", None) or getattr(message, "forward_from", None)
    hidden_name = getattr(origin, "sender_user_name", None) or getattr(
        message, "forward_sender_name", None
    )
    if channel is not None or normalized_type in {"channel", "chat"}:
        return _forward_entity("channel", channel)
    if user is not None or normalized_type == "user":
        return _forward_entity("user", user)
    if hidden_name or normalized_type in {"hidden_user", "hidden"}:
        return _forward_entity("hidden", None, str(hidden_name or ""))
    if any(getattr(message, key, None) for key in _FORWARD_FIELDS):
        return _forward_entity("hidden", None)
    return None


def _file_content(message: Message) -> tuple[str, str, str, str]:
    """Return content_type, file_name, mime_type, file_id."""
    if message.voice:
        voice = message.voice
        return (
            "voice",
            "voice.ogg",
            getattr(voice, "mime_type", "") or "audio/ogg",
            str(voice.file_id),
        )
    if message.audio:
        audio = message.audio
        return (
            "audio",
            getattr(audio, "file_name", None) or "audio.mp3",
            getattr(audio, "mime_type", "") or "audio/mpeg",
            str(audio.file_id),
        )
    if message.video_note:
        note = message.video_note
        return (
            "video",
            "video_note.mp4",
            getattr(note, "mime_type", "") or "video/mp4",
            str(note.file_id),
        )
    if message.video:
        video = message.video
        return (
            "video",
            getattr(video, "file_name", None) or "video.mp4",
            getattr(video, "mime_type", "") or "video/mp4",
            str(video.file_id),
        )
    if message.photo:
        photo = message.photo
        return (
            "photo",
            "photo.jpg",
            "image/jpeg",
            str(photo.file_id),
        )
    if message.sticker:
        sticker = message.sticker
        return (
            "sticker",
            "sticker.webp",
            "image/webp",
            str(sticker.file_id),
        )
    if message.document:
        document = message.document
        file_name = getattr(document, "file_name", None) or "file.bin"
        mime = getattr(document, "mime_type", "") or ""
        return (
            classify_document_kind(mime, file_name),
            file_name,
            mime,
            str(document.file_id),
        )
    return "document", "file.bin", "", ""


def _build_file_ref(message: Message) -> FileRef | None:
    media = (
        message.document
        or message.photo
        or message.voice
        or message.audio
        or message.video
        or message.video_note
        or message.sticker
    )
    if media is None:
        return None
    content_type, file_name, mime, file_id = _file_content(message)
    size = 0
    for obj in (
        message.document,
        message.photo,
        message.voice,
        message.audio,
        message.video,
        message.video_note,
        message.sticker,
    ):
        if obj is not None:
            size = int(getattr(obj, "file_size", 0) or 0)
            break
    chat_id = message.chat.id if message.chat else 0
    metadata: dict[str, object] = {
        "platform": "telegram",
        "telegram_chat_id": chat_id,
        "telegram_message_id": message.id,
        "content_type": content_type,
    }
    duration = _media_duration_seconds(message)
    if duration is not None:
        metadata["audio_duration_seconds"] = duration
    return FileRef(
        file_id=file_id,
        file_name=file_name,
        mime_type=mime,
        size=size,
        metadata=metadata,
    )


def _media_duration_seconds(message: Message) -> float | None:
    """Telegram voice/audio/video duration in seconds, when the client sent it."""
    for obj in (message.voice, message.audio, message.video, message.video_note):
        if obj is None:
            continue
        duration = getattr(obj, "duration", None)
        if isinstance(duration, bool) or not isinstance(duration, int | float):
            continue
        if duration > 0:
            return float(duration)
    return None


def _build_reply_to(message: Message) -> MessageRef | None:
    reply = message.reply_to_message
    if reply is None:
        return None
    chat_id = message.chat.id if message.chat else 0
    return MessageRef(
        message_id=reply.id,
        chat_id=chat_id,
        metadata={
            "telegram_chat_id": chat_id,
            "telegram_message_id": reply.id,
        },
    )


def enrich_reply_metadata(
    message: Message,
    message_event: MessageEvent,
    bot_user_id: int | str | None,
) -> None:
    """Fill reply sender ids / is_bot_reply from the replied-to message."""
    if not message_event.reply_to:
        return
    reply_msg = message.reply_to_message
    if reply_msg is None:
        return

    sender_id: int | str | None = None
    reply_user = reply_msg.from_user
    if reply_user is not None:
        sender_id = reply_user.id
        is_bot = bool(getattr(reply_user, "is_bot", False))
    else:
        is_bot = False

    if sender_id is not None:
        message_event.reply_to.metadata["sender_id"] = sender_id
        message_event.reply_to.metadata["from_user_id"] = sender_id
        if bot_user_id is not None:
            message_event.reply_to.metadata["is_bot_reply"] = str(sender_id) == str(
                bot_user_id
            )
        else:
            message_event.reply_to.metadata["is_bot_reply"] = is_bot
    elif reply_user is not None:
        message_event.reply_to.metadata["is_bot_reply"] = is_bot


def normalize_kurigram_message(message: Message, bot_name: str) -> MessageEvent:
    """Normalize a Kurigram Message into MessageEvent."""
    chat = message.chat
    chat_type = as_chat_type(kurigram_chat_type(chat))
    file_ref = _build_file_ref(message)
    content_type = as_content_type(
        file_ref.metadata.get("content_type", "document") if file_ref else "text"
    )
    sender = _build_sender(message.from_user)
    reply_to = _build_reply_to(message)
    # Group reply-to-media (docs/specs/group_reply_to_media.md): a text-only
    # group message that replies to someone's voice/file asks the bot to
    # process that media. Private chats and replies to bot output keep the
    # reply-as-context text flow so results are not reprocessed and re-charged.
    reply_msg = message.reply_to_message
    if (
        file_ref is None
        and reply_msg is not None
        and chat_type in {"group", "supergroup"}
        and getattr(reply_msg.from_user, "is_bot", False) is not True
    ):
        file_ref = _build_file_ref(reply_msg)
        if file_ref is not None:
            file_ref.metadata["source_message_id"] = reply_msg.id
            content_type = as_content_type(
                file_ref.metadata.get("content_type", "document")
            )

    resolved_chat_id: int | str = (
        chat.id if chat is not None and chat.id is not None else 0
    )

    forward_from = _forward_from(message)
    return MessageEvent(
        platform="telegram",
        chat_id=resolved_chat_id,
        chat_type=chat_type,
        message_id=message.id,
        text=message.text,
        caption=message.caption,
        content_type=content_type,
        sender=sender,
        file=file_ref,
        reply_to=reply_to,
        metadata={
            "platform": "telegram",
            "chat_id": resolved_chat_id,
            "chat_type": chat_type,
            "message_id": message.id,
            "telegram_chat_id": resolved_chat_id,
            "telegram_message_id": message.id,
            "message_thread_id": getattr(message, "message_thread_id", None),
            "bot_name": bot_name,
            # A forwarded post's caption is its author's text, not a request.
            "forwarded": forward_from is not None,
            **({"forward_from": forward_from} if forward_from else {}),
        },
        raw=message,
    )


def normalize_kurigram_callback(
    callback_query: CallbackQuery, bot_name: str
) -> CallbackEvent:
    """Normalize a Kurigram CallbackQuery into CallbackEvent."""
    message = callback_query.message
    chat = message.chat if message is not None else None
    resolved_chat_id: int | str = (
        chat.id if chat is not None and chat.id is not None else 0
    )
    message_id = message.id if message else 0
    file_ref = _build_file_ref(message) if message else None
    message_text = None
    if message is not None:
        message_text = message.text or message.caption

    sender = _build_sender(callback_query.from_user)
    raw_data = callback_query.data
    data = raw_data.decode() if isinstance(raw_data, bytes) else raw_data or ""

    return CallbackEvent(
        platform="telegram",
        callback_id=str(callback_query.id),
        chat_id=resolved_chat_id,
        message_id=message_id,
        data=data,
        message_text=message_text,
        file=file_ref,
        sender=sender,
        metadata={
            "platform": "telegram",
            "chat_id": resolved_chat_id,
            "message_id": message_id,
            "telegram_callback_id": callback_query.id,
            "telegram_chat_id": resolved_chat_id,
            "telegram_message_id": message_id,
            "message_thread_id": getattr(message, "message_thread_id", None),
            "bot_name": bot_name,
        },
        raw=callback_query,
    )


telethon_chat_type = kurigram_chat_type
normalize_telethon_message = normalize_kurigram_message
normalize_telethon_callback = normalize_kurigram_callback
