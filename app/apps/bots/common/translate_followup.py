"""
Text in one message, «ترجمه …» in the next.

Users often send a short text and then, a few seconds later, a bare translate
instruction («ترجمه انگلیسی», «ترجمه کن»), either as a reply to their own text
or as the next plain message. By then the bot has already answered the text as
ordinary chat. This module finds the text the instruction refers to, so the
model translates it, and removes the bot's premature chat answer to it, so the
user is left with the translation only.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta

from apps.bots.common import models

logger = logging.getLogger(__name__)

# A premature answer is one the bot sent moments before the instruction; the
# observed gap between the text and the instruction is 5-30 s.
FOLLOWUP_WINDOW = timedelta(minutes=2)

_LANG = (
    r"انگلیسی|فارسی|عربی|ترکی|آلمانی|فرانسوی|روسی|"
    r"english|persian|farsi|arabic|turkish|german|french"
)
_TRANSLATE_INSTRUCTION_RE = re.compile(
    r"^\s*(?:لطفا|لطفاً|please)?\s*"
    r"(?:ترجمه|translate)\s*"
    r"(?:ی|ش|اش|ش\s*رو|اش\s*رو|این|اینو|این\s*رو|it|this)?\s*"
    r"(?:کن|بکن|کنید|بده)?\s*"
    r"(?:ب|به|to|into)?\s*"
    rf"(?:{_LANG})?\s*"
    r"(?:کن|بکن|کنید)?\s*[؟?.!]*\s*$",
    re.IGNORECASE,
)


def is_translate_instruction(text_value: str) -> bool:
    """Return whether the message is only a translate command, without content."""
    return bool(_TRANSLATE_INSTRUCTION_RE.match(text_value or ""))


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _get_message(event: object, message_id: str) -> models.Message | None:
    return await models.Message.find_one({
        "platform": event.platform,
        "platform_chat_id": str(event.chat_id),
        "platform_message_id": str(message_id),
    })


async def _latest_user_message(event: object) -> models.Message | None:
    rows = (
        await models.Message
        .find({
            "platform": event.platform,
            "platform_chat_id": str(event.chat_id),
            "role": "user",
            "platform_message_id": {"$ne": str(event.message_id)},
        })
        .sort("-created_at")
        .limit(1)
        .to_list()
    )
    return rows[0] if rows else None


async def _answer_to(event: object, message_id: str) -> models.Message | None:
    return await models.Message.find_one({
        "platform": event.platform,
        "platform_chat_id": str(event.chat_id),
        "role": "assistant",
        "reply_to_platform_message_id": str(message_id),
    })


async def find_source(event: object, text_value: str) -> models.Message | None:
    """
    Return the user's earlier text a bare translate instruction refers to.

    A reply points at the source directly; a plain message refers to the
    user's last text, only if it was sent moments ago.
    """
    if getattr(event, "chat_type", "private") != "private":
        return None
    if not is_translate_instruction(text_value):
        return None
    reply_to = getattr(event, "reply_to", None)
    if reply_to is not None:
        source = await _get_message(event, str(reply_to.message_id))
    else:
        source = await _latest_user_message(event)
        created = _aware(getattr(source, "created_at", None))
        if source is None or created is None or _now() - created > FOLLOWUP_WINDOW:
            return None
    if source is None or source.role != "user" or not (source.content or "").strip():
        return None
    if is_translate_instruction(source.content):
        return None
    return source


async def _premature_answer(
    event: object, source: models.Message
) -> models.Message | None:
    answer = await _answer_to(event, source.platform_message_id)
    if answer is None or answer.content_type != "text":
        return None
    created = _aware(answer.created_at)
    if created is None or _now() - created > FOLLOWUP_WINDOW:
        return None
    return answer


async def remove_premature_answer(
    event: object, renderer: object, source: models.Message
) -> None:
    """Delete the bot's chat answer to the source text; never fail the request."""
    try:
        answer = await _premature_answer(event, source)
        if answer is None:
            return
        await renderer.delete_message(event.chat_id, answer.platform_message_id)
        logger.info(
            "translate_followup: removed premature answer chat=%s message=%s",
            event.chat_id,
            answer.platform_message_id,
        )
    except Exception:
        logger.warning(
            "translate_followup: could not remove premature answer chat=%s",
            getattr(event, "chat_id", None),
            exc_info=True,
        )


async def prebuilt_messages(
    event: object, renderer: object, text_value: str
) -> dict[str, list[dict[str, str]]]:
    """
    Return chat-completion messages for a translate follow-up, else ``{}``.

    For a follow-up, the bot's premature answer to the source text is removed
    and the model gets the source text followed by the instruction.
    """
    source = await find_source(event, text_value)
    if source is None:
        return {}
    await remove_premature_answer(event, renderer, source)
    return {
        "messages": [
            {"role": "user", "content": source.content},
            {"role": "user", "content": text_value},
        ]
    }
