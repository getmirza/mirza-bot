"""Normalize Bale webhook payloads into shared event types."""

from __future__ import annotations

from pathlib import PurePath
from typing import Any, Final

from apps.bots.common.attachment_kind import classify_document_kind
from apps.bots.common.events import (
    CallbackEvent,
    ChatType,
    ContentType,
    FileRef,
    MessageEvent,
    MessageRef,
    Sender,
    as_chat_type,
    as_content_type,
)

_AUDIO_MIME_EXTENSIONS: Final[dict[str, str]] = {
    "audio/aac": ".aac",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/x-m4a": ".m4a",
    "audio/x-wav": ".wav",
}


# Bale docs claim voice/audio duration is in seconds (Telegram-compatible),
# but live payloads often send milliseconds — e.g. 99654 for a ~99s voice
# that Telegram reports as 99. Anything above one hour-as-seconds is treated
# as milliseconds so quota estimates stay sane.
_BALE_DURATION_SECONDS_CAP = 3600.0


def _duration_meta(payload_obj: dict[str, Any] | None) -> dict[str, object]:
    """Copy Bale media duration onto FileRef metadata (normalized to seconds)."""
    if not payload_obj:
        return {}
    duration = payload_obj.get("duration")
    if isinstance(duration, bool) or not isinstance(duration, int | float):
        return {}
    if duration <= 0:
        return {}
    seconds = float(duration)
    if seconds > _BALE_DURATION_SECONDS_CAP:
        seconds = seconds / 1000.0
    return {"audio_duration_seconds": seconds}


def _chat_type(chat: dict[str, Any]) -> ChatType:
    if chat.get("type") == "private":
        return "private"
    if chat.get("type") in {"group", "supergroup"}:
        return as_chat_type(chat["type"])
    return "private"


def _sender(payload: dict[str, Any]) -> Sender | None:
    sender = payload.get("from") or payload.get("sender") or {}
    if not sender:
        return None
    return Sender(
        id=sender.get("id", 0),
        is_bot=bool(sender.get("is_bot", False)),
        username=sender.get("username"),
        first_name=sender.get("first_name"),
        last_name=sender.get("last_name"),
        metadata={"platform_user_id": sender.get("id", 0)},
    )


def _file_from_message(payload: dict[str, Any]) -> tuple[FileRef | None, ContentType]:
    if document := payload.get("document"):
        mime = (document.get("mime_type") or "").lower()
        fname = document.get("file_name") or ""
        ct: ContentType = classify_document_kind(mime, fname)
        return (
            FileRef(
                file_id=str(document.get("file_id", "")),
                file_name=fname or "document.bin",
                mime_type=mime,
                size=int(document.get("file_size") or 0),
                metadata=_duration_meta(document),
            ),
            ct,
        )
    if voice := payload.get("voice"):
        return (
            FileRef(
                file_id=str(voice.get("file_id", "")),
                file_name="voice.ogg",
                mime_type=voice.get("mime_type") or "audio/ogg",
                size=int(voice.get("file_size") or 0),
                metadata=_duration_meta(voice),
            ),
            "voice",
        )
    if audio := payload.get("audio"):
        file_name = str(audio.get("file_name") or "").strip()
        if not file_name:
            title = str(audio.get("title") or "").strip()
            if title:
                mime = str(audio.get("mime_type") or "").lower()
                extension = _AUDIO_MIME_EXTENSIONS.get(mime, ".mp3")
                file_name = title if PurePath(title).suffix else f"{title}{extension}"
        return (
            FileRef(
                file_id=str(audio.get("file_id", "")),
                file_name=file_name or "audio.mp3",
                mime_type=audio.get("mime_type") or "",
                size=int(audio.get("file_size") or 0),
                metadata=_duration_meta(audio),
            ),
            "audio",
        )
    if video := payload.get("video"):
        return (
            FileRef(
                file_id=str(video.get("file_id", "")),
                file_name=video.get("file_name") or "video.mp4",
                mime_type=video.get("mime_type") or "",
                size=int(video.get("file_size") or 0),
                metadata=_duration_meta(video),
            ),
            "video",
        )
    if photos := payload.get("photo"):
        photo = photos[-1]
        return (
            FileRef(
                file_id=str(photo.get("file_id", "")),
                file_name="photo.jpg",
                mime_type="image/jpeg",
                size=int(photo.get("file_size") or 0),
            ),
            "photo",
        )
    return None, "text"


# Bot API fields that mark a forwarded message (old and new names).
_FORWARD_FIELDS = (
    "forward_origin",
    "forward_from",
    "forward_from_chat",
    "forward_date",
    "forward_sender_name",
)


def _forward_entity(
    kind: str, entity: dict[str, Any] | None, title: str | None = None
) -> dict[str, object]:
    """Normalize one Bale forward source without keeping message content."""
    if kind in {"user", "hidden"}:
        # A third person (visible or privacy-hidden): keep only the kind.
        return {"kind": kind}
    source = entity or {}
    name = " ".join(
        str(part) for part in (source.get("first_name"), source.get("last_name")) if part
    )
    return {
        "kind": kind,
        "id": str(source.get("id")) if source.get("id") is not None else None,
        "username": source.get("username"),
        "title": title or source.get("title") or name or None,
    }


def _forward_from(payload: dict[str, Any]) -> dict[str, object] | None:
    """Extract modern or legacy Bale forward identity fields."""
    origin = payload.get("forward_origin") or {}
    origin_type = str(origin.get("type") or "").lower() if isinstance(origin, dict) else ""
    channel = (
        origin.get("chat") if isinstance(origin, dict) else None
    ) or payload.get("forward_from_chat")
    user = (
        origin.get("sender_user") if isinstance(origin, dict) else None
    ) or payload.get("forward_from")
    hidden_name = (
        origin.get("sender_user_name") if isinstance(origin, dict) else None
    ) or payload.get("forward_sender_name")
    if isinstance(channel, dict) or origin_type in {"channel", "chat"}:
        return _forward_entity("channel", channel if isinstance(channel, dict) else None)
    if isinstance(user, dict) or origin_type == "user":
        return _forward_entity("user", user if isinstance(user, dict) else None)
    if hidden_name or origin_type in {"hidden_user", "hidden"}:
        return _forward_entity("hidden", None, str(hidden_name or ""))
    if any(payload.get(key) for key in _FORWARD_FIELDS):
        return _forward_entity("hidden", None)
    return None


def normalize_bale_message(payload: dict[str, Any], bot_name: str) -> MessageEvent:
    """Normalize a Bale message payload into MessageEvent."""
    chat = payload.get("chat") or {}
    file_ref, content_type = _file_from_message(payload)
    reply_to = None
    if reply_payload := payload.get("reply_to_message"):
        reply_from = reply_payload.get("from") or {}
        reply_meta: dict[str, object] = {}
        if sender_id := reply_from.get("id"):
            reply_meta["sender_id"] = sender_id
            reply_meta["from_user_id"] = sender_id
        if reply_from.get("is_bot"):
            reply_meta["is_bot_reply"] = True
        reply_to = MessageRef(
            message_id=reply_payload.get("message_id", 0),
            chat_id=chat.get("id", 0),
            metadata=reply_meta,
        )
        # Group reply-to-media: see the Telegram normalizer for the rules.
        if (
            file_ref is None
            and _chat_type(chat) in {"group", "supergroup"}
            and not reply_from.get("is_bot")
        ):
            reply_file, reply_ct = _file_from_message(reply_payload)
            if reply_file is not None:
                reply_file.metadata["source_message_id"] = reply_to.message_id
                file_ref, content_type = reply_file, reply_ct

    forward_from = _forward_from(payload)
    return MessageEvent(
        platform="bale",
        chat_id=chat.get("id", 0),
        chat_type=as_chat_type(_chat_type(chat)),
        message_id=payload.get("message_id", 0),
        text=payload.get("text"),
        caption=payload.get("caption"),
        content_type=as_content_type(content_type),
        sender=_sender(payload),
        file=file_ref,
        reply_to=reply_to,
        metadata={
            "bot_name": bot_name,
            "platform": "bale",
            "language_code": (payload.get("from") or {}).get("language_code"),
            "forwarded": any(payload.get(key) for key in _FORWARD_FIELDS),
            **({"forward_from": forward_from} if forward_from else {}),
        },
        raw=payload,
    )


def normalize_bale_callback(payload: dict[str, Any], bot_name: str) -> CallbackEvent:
    """Normalize a Bale callback payload into CallbackEvent."""
    message = payload.get("message") or {}
    message_text = message.get("text") or message.get("caption")
    file_ref, _content_type = _file_from_message(message)
    return CallbackEvent(
        platform="bale",
        callback_id=str(payload.get("id", "")),
        chat_id=message.get("chat", {}).get("id", payload.get("chat_id", 0)),
        message_id=message.get("message_id", payload.get("message_id", 0)),
        data=str(payload.get("data", "")),
        message_text=message_text,
        sender=_sender(payload),
        metadata={"bot_name": bot_name, "platform": "bale"},
        raw=payload,
        file=file_ref,
    )


def normalize_bale_contact(
    payload: dict[str, Any], bot_name: str
) -> tuple[MessageEvent, str, int | str]:
    """Return message event, phone number, and contact user id."""
    event = normalize_bale_message(payload, bot_name)
    contact = payload.get("contact") or {}
    phone = str(contact.get("phone_number") or "")
    # Do not fall back to the sender id: a shared third-party contact often
    # omits user_id, and inventing the sender would skip ownership checks.
    user_id = contact.get("user_id")
    return event, phone, user_id if user_id is not None else 0
