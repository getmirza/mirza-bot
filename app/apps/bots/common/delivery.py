"""Deliver AI results to users via platform renderers."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from html import escape
from typing import Any

from apps.bots.common import keyboards as kb
from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.highlight_clip import wants_clip_button
from apps.bots.common.keyboard_guard import (
    audit_and_sanitize_keyboard,
    wants_quiz_button,
)
from apps.bots.common.listen import wants_listen_button
from apps.bots.common.meaningful_name import is_meaningful_name
from apps.bots.common.renderer_registry import BotRenderer
from apps.bots.common.settings import DEFAULT_MESSAGE_FORMAT, get_message_format
from apps.bots.common.text_limits import (
    SAFE_SPLIT_LIMIT,
    html_visible_text,
    split_for_limit,
    utf16_len,
)
from server.config import Settings
from utils.clients.media import MediaClient
from utils.i18n import text
from utils.markdown_html import markdown_to_telegram_html
from utils.prom import REGISTRY, Counter

from apps.bots.common.unreachable import note_send_failure  # noqa: E402
logger = logging.getLogger(__name__)

TEXT_CHUNK_LIMIT = 4096
FILE_THRESHOLD = 4096
RESULT_FORMAT = REGISTRY.register(
    Counter(
        "mirza_bot_result_format_total",
        "Telegram results by the user's message shape and what was sent.",
        {
            "mode": ("auto", "rich", "classic"),
            "sent": ("rich", "classic"),
            "reason": (
                "not_needed", "too_long", "table", "formula", "task_list",
                "details", "user_choice",
            ),
        },
    )
)
_UNSAFE_DISPLAY_NAME_RE = re.compile(r"[\\/\x00-\x1f\x7f]+")


_MAX_AUTO_TITLE_WORDS = 3

# Text results the reader can rate; votes are stored per message.
RATEABLE_ACTIONS = frozenset({"summarize", "structure", "translate"})


@dataclass(frozen=True, slots=True)
class _ButtonFacts:
    result: str = ""
    derived: bool = False
    source: str | None = None
    quiz_button: bool = False
    provider_meta: dict[str, Any] | None = None
    task_uid: str | None = None
    platform: str | None = None
    clip_button: bool = False
    listen_button: bool = False
    rateable: bool = False


# What the buttons under a result depend on: the delivered text, its origin,
# whether it was derived from an original (summary, notes...), and study-mode
# eligibility.
_button_facts: ContextVar[_ButtonFacts] = ContextVar(
    "button_facts", default=_ButtonFacts()
)


def _set_button_facts(
    *,
    result: str,
    content_type: str,
    derived: bool,
    source_kind: str | None,
    quiz_button: bool | None,
    action_name: str | None,
    auto_structured: bool,
    duration_seconds: float,
    provider_meta: dict[str, Any] | None,
    task_uid: str | None,
    platform: str | None = None,
    user_id: str | None = None,
) -> None:
    resolved_quiz = (
        quiz_button
        if quiz_button is not None
        else wants_quiz_button(
            content_type=content_type,
            source_kind=source_kind,
            action_name=action_name,
            auto_structured=auto_structured,
            duration_seconds=duration_seconds,
            result=result,
        )
    )
    _button_facts.set(
        _ButtonFacts(
            result=result,
            derived=derived,
            source=source_kind or content_type,
            quiz_button=resolved_quiz,
            provider_meta=provider_meta,
            task_uid=task_uid,
            platform=platform,
            clip_button=wants_clip_button(
                action_name=action_name,
                source_kind=source_kind or content_type,
                result=result,
                user_id=user_id,
            ),
            listen_button=wants_listen_button(result),
            rateable=action_name in RATEABLE_ACTIONS,
        )
    )


def _actions_keyboard(content_type: str, **kwargs) -> kb.InlineKeyboard:
    """Result buttons that make sense for the text being delivered."""
    facts = _button_facts.get()
    kind = (facts.source or content_type or "").strip()
    audio_button = bool(kwargs.get("audio_button", False))
    subtitle_button = bool(kwargs.get("subtitle_button", False))
    # Chapters and key moments carry times: only under a spoken source's own
    # transcript. On Bale a time does not play the media, but the timed text is
    # still worth having (owner, 2026-12-13).
    timed_buttons = kb.is_speech_source(kind) and not facts.derived
    keyboard = kb.md_result_keyboard(
        content_type,
        result=facts.result,
        has_original=facts.derived,
        # Minutes need a spoken source; quiz is only for notes (جزوه) or class
        # recordings.
        minutes_button=kb.is_speech_source(kind),
        quiz_button=facts.quiz_button,
        outline_button=timed_buttons,
        highlights_button=timed_buttons,
        clip_button=facts.clip_button,
        listen_button=facts.listen_button,
        **kwargs,
    )
    sanitized, _ = audit_and_sanitize_keyboard(
        keyboard,
        content_type=content_type,
        source_kind=facts.source,
        result=facts.result,
        has_original=facts.derived,
        audio_allowed=audio_button,
        subtitle_allowed=subtitle_button,
        quiz_allowed=facts.quiz_button,
        provider_meta=facts.provider_meta,
        task_uid=facts.task_uid,
    )
    if facts.rateable:
        # First row: at the bottom of a dozen buttons nobody voted.
        sanitized.rows.insert(0, [
            kb.InlineButton("👍 مفید بود", callback_data="summary_vote:up"),
            kb.InlineButton("👎 مفید نبود", callback_data="summary_vote:down"),
        ])
    return sanitized


def strip_wrapping_separators(result: str) -> str:
    """
    Remove a ``---`` pair that wraps the whole result.

    The translate prompt used to fence its input with ``---`` lines and the
    model echoed them. A Markdown file that opens with ``---`` is parsed as
    YAML front matter, so Markdown viewers hid or mangled the text (seen in
    production on 2026-10-05; the clean files rendered fine).
    """
    stripped = result.strip()
    lines = stripped.splitlines()
    if len(lines) >= 3 and lines[0].strip() == "---" and lines[-1].strip() == "---":
        return "\n".join(lines[1:-1]).strip()
    if lines and lines[0].strip() == "---":
        return "\n".join(lines[1:]).strip()
    return result


def _truncate_words(value: str, max_words: int) -> str:
    """Keep only the first ``max_words`` whitespace-separated words."""
    words = value.split()
    return " ".join(words[:max_words])


def resolve_result_base_name(
    *, hint: str | None, content: str = "", fallback: str = "document"
) -> str:
    """
    Single source of truth for naming a delivered result file.

    Picks the best available base name, in order:
    1. ``hint`` -- usually the user's own original filename. Used as-is,
       never truncated (it's the user's own name, not one we picked).
    2. A short title extracted from the content itself (its first
       Markdown heading, or first non-empty line), capped at
       ``_MAX_AUTO_TITLE_WORDS`` words -- covers results that never had a
       real filename to begin with, e.g. content fetched from a URL (a
       Google Drive transcription, a webpage): without this, those all
       fell back to a meaningless "transcribe_<8 chars of a uid>" every
       time. Capped because a heading or first line can run to a full
       sentence, which makes a poor filename.
    3. ``fallback``.

    Every place that names a delivered file (the first delivery in
    _deliver_as_file/_deliver_as_docx below, and the Convert-menu
    handlers in callbacks/convert.py) should go through this -- pass
    the result to ``_named_file``/``_markdown_file_name`` for the
    extension.
    """
    if is_meaningful_name(hint):
        return str(hint)
    # A machine-made hint ("1_29557804516.mp3", "voice.ogg") is never shown;
    # skip opening lines that are only a number or a date as well.
    for candidate in _title_candidates(content):
        title = _truncate_words(candidate, _MAX_AUTO_TITLE_WORDS)
        if is_meaningful_name(title):
            return title
    return fallback


def _title_candidates(content: str) -> Iterator[str]:
    """Yield the document title, then every non-empty line, in order."""
    if not content:
        return
    if title := extract_document_title(content):
        yield title
    for line in content.splitlines():
        plain_line = re.sub(r"^[#*\-\s]+", "", line.strip()).rstrip()
        if plain_line:
            yield plain_line


def _result_name(
    content_type: str, user_id: str | None, hint: str | None, content: str = ""
) -> str:
    name_map = {
        "document": "ocr",
        "voice": "transcribe",
        "audio": "transcribe",
        "video": "transcribe",
        "url": "webpage",
        "youtube": "youtube",
        "promptic": "action",
    }
    prefix = name_map.get(content_type, content_type)
    suffix = (user_id or "unknown")[:8]
    fallback = f"{prefix}_{suffix}"
    return resolve_result_base_name(hint=hint, content=content, fallback=fallback)


def extract_document_title(content: str) -> str | None:
    """Extract a usable title from Markdown content."""
    if not content:
        return None

    first_plain_line: str | None = None
    for line in content.splitlines():
        stripped_line = line.strip()
        if not stripped_line:
            continue

        if stripped_line.startswith("#"):
            heading = stripped_line.lstrip("#").strip()
            if heading and heading.strip("#*-").strip():
                return heading

        plain_line = re.sub(r"^[#*\-\s]+", "", stripped_line).rstrip()
        if first_plain_line is None and plain_line:
            first_plain_line = plain_line

    return first_plain_line


_KNOWN_FILE_EXTENSIONS = frozenset({
    "aac",
    "bin",
    "doc",
    "docx",
    "flac",
    "gif",
    "jpeg",
    "jpg",
    "m4a",
    "md",
    "mp3",
    "mp4",
    "ogg",
    "pdf",
    "png",
    "txt",
    "wav",
    "webp",
})


def _strip_real_extension(name: str) -> str:
    """
    Remove a trailing file extension only when it looks like one.

    Titles may contain '.' (``درگاه. آخرین نسخه``); those must not be
    treated as ``name.ext`` or the stem collapses to ``درگاه`` / ``pdf``.
    """
    stem, dot, ext = name.rpartition(".")
    if (
        not dot
        or not ext
        or not ext.isascii()
        or not ext.isalnum()
        or not (1 <= len(ext) <= 8)
    ):
        return name
    return stem.rstrip(" .-") or name


def _named_file(base_name: str, extension: str) -> str:
    """Return a sanitized filename with the given extension."""
    clean_name = _UNSAFE_DISPLAY_NAME_RE.sub("-", base_name).strip(" .-")
    clean_name = clean_name[:180].rstrip(" .-") or "result"
    if clean_name.lower().endswith(extension.lower()):
        return clean_name
    stem = _strip_real_extension(clean_name).strip(" .-") or "result"
    # Leftover from corrupted hints like "..pdf" → "pdf"
    if stem.lower() in _KNOWN_FILE_EXTENSIONS:
        stem = "result"
    return f"{stem}{extension}"


def _markdown_file_name(base_name: str) -> str:
    """Return one Markdown filename without duplicating its extension."""
    return _named_file(base_name, ".md")


def _free_fallback_suffix(locale: str) -> str:
    """Grace-tier notice, separated from the result body by a blank line."""
    return "\n\n" + text("messages.free_fallback_notice", locale=locale)


def _document_caption(locale: str, free_fallback: bool) -> str:
    caption = text("messages.result_document_caption", locale=locale)
    return caption + _free_fallback_suffix(locale) if free_fallback else caption


def _result_keyboard(
    keyboard: kb.InlineKeyboard | None, free_fallback: bool, locale: str
) -> kb.InlineKeyboard | None:
    """Add the top-up CTA to grace-tier results, even when actions are off."""
    return kb.with_topup_cta(keyboard, locale) if free_fallback else keyboard


async def _try_delete(
    renderer: BotRenderer, chat_id: int | str, msg_id: int | str | None
) -> None:
    if msg_id is None:
        return
    try:
        await renderer.delete_message(chat_id, msg_id)
    except Exception:
        logger.debug("Failed to delete message %s in chat %s", msg_id, chat_id)


def rich_eligible(
    renderer: object, result: str, *, free_fallback: bool = False
) -> bool:
    """
    Decide whether this result may go out as a Telegram rich message.

    The API limit is in UTF-8 bytes; Persian text is about two bytes per character,
    so length is measured in bytes. The free-fallback notice is HTML, so those
    results keep the HTML path.
    """
    return (
        Settings.telegram_rich_enabled
        and getattr(renderer, "platform", None) == "telegram"
        and not free_fallback
        and callable(getattr(renderer, "send_rich_text", None))
        and 0 < len(result.encode("utf-8")) <= Settings.telegram_rich_max_bytes
    )


# Markdown the classic HTML message cannot show: a table, a formula block, a
# task list or a collapsible block.
_RICH_ONLY = {
    "table": re.compile(
        r"^[ \t>]*(\|([ \t]*:?-+:?[ \t]*\|)+|:?-+:?([ \t]*\|[ \t]*:?-+:?)+[ \t]*\|?)"
        r"[ \t]*$",
        re.M,
    ),
    # Inline math counts only with a TeX mark between the dollars, so that
    # two prices on one line are not read as a formula.
    "formula": re.compile(
        r"\$\$.+?\$\$|\$(?![\s$])[^$\n]*[\\^_=][^$\n]*(?<![\s$])\$", re.S
    ),
    "task_list": re.compile(r"^[ \t]*[-*] \[[ xX]\] ", re.M),
    "details": re.compile(r"<details[\s>]"),
}
_CODE_FENCE = re.compile(r"```.*?(```|\Z)|`[^`\n]*`", re.S)
_MATH_FENCE = re.compile(r"^[ \t]*```math\b", re.M)


def rich_reason(result: str) -> str | None:
    """Name what makes ``result`` need a rich message, or None."""
    # The same test the classic path uses before it turns a result into a file.
    if (
        utf16_len(result) > FILE_THRESHOLD
        or utf16_len(markdown_to_telegram_html(result)) > TEXT_CHUNK_LIMIT
    ):
        return "too_long"
    if _MATH_FENCE.search(result):
        return "formula"
    prose = _CODE_FENCE.sub("", result)
    return next((name for name, rx in _RICH_ONLY.items() if rx.search(prose)), None)


async def _wants_rich(chat_id: int | str, result: str) -> bool:
    """Apply the user's message shape to a result that may go out as rich."""
    try:
        mode = await get_message_format(str(chat_id))
    except Exception:
        # A preference that cannot be read must not stop a delivery.
        logger.warning("message format preference unavailable", exc_info=True)
        mode = DEFAULT_MESSAGE_FORMAT
    reason = rich_reason(result) if mode == "auto" else "user_choice"
    rich = mode == "rich" or (mode == "auto" and reason is not None)
    sent = "rich" if rich else "classic"
    RESULT_FORMAT.inc(mode=mode, sent=sent, reason=reason or "not_needed")
    logger.info(
        "bot.result_format mode=%s sent=%s reason=%s length=%s",
        mode, sent, reason or "not_needed", utf16_len(result),
    )  # fmt: skip
    return rich


def is_mostly_rtl(value: str) -> bool:
    """Check whether most letters are Arabic-script text."""
    letters = [c for c in value if c.isalpha()]
    if not letters:
        return False
    rtl = sum(1 for c in letters if "؀" <= c <= "ۿ" or "ݐ" <= c <= "ݿ")
    return rtl * 2 > len(letters)


async def _deliver_rich(
    renderer: BotRenderer,
    *,
    chat_id: int | str,
    message_id: int | str,
    result: str,
    content_type: str,
    user_id: str | None,
    workspace_id: str | None,
    file_name_hint: str | None,
    include_actions: bool,
    processing_message_id: int | str | None,
    artifact_id: str | None,
    audio_button: bool = False,
    subtitle_button: bool = False,
) -> DeliveryOutcome | None:
    """Send ``result`` as a rich message; None means "use the normal path"."""
    keyboard = _result_keyboard(
        _actions_keyboard(
            content_type,
            audio_button=audio_button,
            subtitle_button=subtitle_button,
        )
        if include_actions
        else None,
        False,
        "fa",
    )
    try:
        sent = await renderer.send_rich_text(  # type: ignore[attr-defined]
            chat_id,
            result,
            reply_to=message_id,
            inline_keyboard=keyboard,
            is_rtl=is_mostly_rtl(result),
        )
    except Exception as exc:
        from apps.ai.delivery_ledger import ambiguous, note_ambiguous_send

        if ambiguous(exc):
            # Telegram may have accepted it without answering. The owner's
            # rule: a rare duplicate is acceptable, a missing result is not, so
            # record the uncertainty and send the normal fallback.
            await note_ambiguous_send("rich", exc)
            logger.warning(
                "Rich message unconfirmed for chat %s (%s); sending the fallback",
                chat_id,
                type(exc).__name__,
            )
            return None
        logger.warning(
            "Rich message rejected for chat %s; falling back to chat text",
            chat_id,
            exc_info=True,
        )
        return None
    sent_id = getattr(sent, "id", None) or getattr(sent, "message_id", None)
    if sent_id is None:
        raise RuntimeError("Rich send returned no receipt")
    from apps.ai.delivery_ledger import note_part

    await note_part(0, 1, sent_id)

    media_url: str | None = None
    media_file_id: str | None = None
    if include_actions and user_id:
        try:
            base_name = _result_name(
                content_type, user_id, file_name_hint, content=result
            )
            media_url, media_file_id = await MediaClient.upload_with_id(
                result.encode("utf-8"),
                _markdown_file_name(base_name),
                user_id=user_id,
                workspace_id=workspace_id,
            )
        except Exception:
            logger.exception("Failed to upload MD copy of rich result for viewer")
    await _try_delete(renderer, chat_id, processing_message_id)
    return DeliveryOutcome(
        message_id=sent_id,
        media_url=media_url,
        media_file_id=media_file_id,
        current_format="md",
        toolkit_artifact_id=artifact_id,
        base_name=_result_name(
            content_type, user_id or "", file_name_hint, content=result
        ),
        message_ids=[sent_id],
    )


async def _deliver_rich_if_eligible(
    renderer: BotRenderer,
    *,
    chat_id: int | str,
    message_id: int | str,
    result: str,
    content_type: str,
    user_id: str | None,
    workspace_id: str | None,
    file_name_hint: str | None,
    include_actions: bool,
    processing_message_id: int | str | None,
    artifact_id: str | None,
    free_fallback: bool,
    audio_button: bool = False,
    subtitle_button: bool = False,
) -> DeliveryOutcome | None:
    """Try rich delivery only when this renderer and result support it."""
    if not rich_eligible(renderer, result, free_fallback=free_fallback):
        return None
    if not await _wants_rich(chat_id, result):
        return None
    return await _deliver_rich(
        renderer,
        chat_id=chat_id,
        message_id=message_id,
        result=result,
        content_type=content_type,
        user_id=user_id,
        workspace_id=workspace_id,
        file_name_hint=file_name_hint,
        include_actions=include_actions,
        processing_message_id=processing_message_id,
        artifact_id=artifact_id,
        audio_button=audio_button,
        subtitle_button=subtitle_button,
    )


# Telegram's caption limit, counted on the text after tags become entities.
CAPTION_LIMIT = 1024
# Results whose times jump inside the media they come with.
TIMED_ACTIONS = frozenset({"outline", "highlights"})


async def _deliver_timed_caption(
    renderer: BotRenderer,
    *,
    chat_id: int | str,
    media_message_id: int | str,
    result: str,
    content_type: str,
    user_id: str | None,
    workspace_id: str | None,
    file_name_hint: str | None,
    processing_message_id: int | str | None,
    artifact_id: str | None,
) -> DeliveryOutcome | None:
    """
    Send the user's own voice or video again with ``result`` as its caption.

    The times in a caption of a media jump inside that media, and a video shows
    them as sections of its seek bar (owner, 2026-12-01). Telegram copies the
    file without uploading it again. None means "use the normal path": a result
    that does not fit a caption, a renderer without copy, or a media Telegram
    will not caption (a round video).
    """
    copy = getattr(renderer, "copy_message", None)
    if copy is None:
        return None
    caption = markdown_to_telegram_html(result)
    if utf16_len(html_visible_text(caption)) > CAPTION_LIMIT:
        return None
    keyboard = _result_keyboard(_actions_keyboard(content_type), False, "fa")
    try:
        sent = await copy(
            chat_id,
            media_message_id,
            chat_id,
            caption=caption,
            inline_keyboard=keyboard,
            html=True,
        )
    except Exception:
        logger.warning(
            "Timed caption not sent for chat %s; replying with text",
            chat_id,
            exc_info=True,
        )
        return None
    sent_id = getattr(sent, "id", None) or getattr(sent, "message_id", None)
    if sent_id is None:
        return None
    if not getattr(sent, "caption", True):
        # Telegram took the copy but kept no caption (a round video has none):
        # the chapters would be lost, so remove the copy and reply with text.
        await _try_delete(renderer, chat_id, sent_id)
        return None
    from apps.ai.delivery_ledger import note_part

    await note_part(0, 1, sent_id)
    media_url: str | None = None
    media_file_id: str | None = None
    if user_id:
        try:
            media_url, media_file_id = await MediaClient.upload_with_id(
                result.encode("utf-8"),
                _markdown_file_name(
                    _result_name(content_type, user_id, file_name_hint, content=result)
                ),
                user_id=user_id,
                workspace_id=workspace_id,
            )
        except Exception:
            logger.exception("Failed to upload MD copy of a timed caption")
    await _try_delete(renderer, chat_id, processing_message_id)
    return DeliveryOutcome(
        message_id=sent_id,
        media_url=media_url,
        media_file_id=media_file_id,
        current_format="md",
        toolkit_artifact_id=artifact_id,
        base_name=_result_name(
            content_type, user_id or "", file_name_hint, content=result
        ),
        message_ids=[sent_id],
    )


def chat_chunks(value: str, limit: int = 3500) -> list[str]:
    """Split by UTF-16 units, without breaking Unicode code points."""
    chunks: list[str] = []
    current: list[str] = []
    units = 0
    for char in value:
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > limit:
            chunks.append("".join(current))
            current, units = [], 0
        current.append(char)
        units += size
    if current:
        chunks.append("".join(current))
    return chunks


async def _deliver_chat_chunks(
    renderer: BotRenderer,
    *,
    chat_id: int | str,
    message_id: int | str,
    result: str,
    content_type: str,
    include_actions: bool,
    processing_message_id: int | str | None,
    locale: str,
    audio_button: bool,
    free_fallback: bool = False,
    chunks: list[str] | None = None,
    subtitle_button: bool = False,
) -> DeliveryOutcome:
    """
    Keep every Telegram result readable in chat, including rich fallback.

    ``chunks`` overrides the default fixed-size split of ``result``.
    """
    from apps.ai.delivery_ledger import confirmed_parts, note_part

    if chunks is None:
        chunks = chat_chunks(result)
    # A resend after an uncertain attempt skips parts that already arrived.
    confirmed = await confirmed_parts(len(chunks))
    ids: list[int | str] = []
    keyboard = _result_keyboard(
        _actions_keyboard(
            content_type,
            audio_button=audio_button,
            subtitle_button=subtitle_button,
        )
        if include_actions
        else None,
        free_fallback,
        locale,
    )
    for index, chunk in enumerate(chunks):
        if index in confirmed:
            ids.append(confirmed[index])
            continue
        # Renderers use HTML; escape plain text so source markup is never executed.
        body = escape(chunk)
        if index == len(chunks) - 1 and keyboard:
            sent = await renderer.send_inline_text(
                chat_id, body, keyboard, reply_to=message_id
            )
        else:
            sent = await renderer.send_text(chat_id, body, reply_to=message_id)
        sent_id = getattr(sent, "id", None) or getattr(sent, "message_id", None)
        if sent_id is None:
            raise RuntimeError("Chat send returned no receipt")
        await note_part(index, len(chunks), sent_id)
        ids.append(sent_id)
    await _try_delete(renderer, chat_id, processing_message_id)
    return DeliveryOutcome(
        message_id=ids[-1] if ids else None, message_ids=ids, current_format="text"
    )


async def deliver_plain_text(
    renderer: BotRenderer,
    *,
    chat_id: int | str,
    message_id: int | str,
    text_value: str,
    locale: str = "fa",
    user_id: str | None = None,
) -> DeliveryOutcome:
    """
    Deliver a stored transcript without running inference again.

    Telegram follows the rich-message/Markdown-file contract. Other platforms
    retain escaped text chunks without depending on a document converter.
    """
    if getattr(renderer, "platform", None) == "telegram":
        return await deliver_result(
            renderer,
            chat_id=chat_id,
            message_id=message_id,
            result=text_value,
            content_type="voice",
            locale=locale,
            user_id=user_id,
            include_actions=False,
            file_name_hint="transcript",
        )
    if utf16_len(text_value) > SAFE_SPLIT_LIMIT:
        # More than one message: one Markdown file, not a wall of parts
        # (2026-10-29: a 42K-character text went to Bale as 13 messages).
        file_name = _markdown_file_name(
            _result_name("text", user_id or "", "transcript", content=text_value)
        )
        try:
            sent = await renderer.send_document(
                chat_id=chat_id,
                file_data=text_value.encode("utf-8"),
                file_name=file_name,
                caption=_document_caption(locale, False),
                reply_to=message_id,
            )
            sent_id = getattr(sent, "id", None) or getattr(sent, "message_id", None)
            if sent_id is not None:
                return DeliveryOutcome(
                    message_id=sent_id, message_ids=[sent_id], current_format="md"
                )
        except Exception:
            logger.exception("Raw text file failed; sending it as messages")
    return await _deliver_chat_chunks(
        renderer,
        chat_id=chat_id,
        message_id=message_id,
        result=text_value,
        chunks=split_for_limit(text_value, SAFE_SPLIT_LIMIT),
        content_type="text",
        include_actions=False,
        processing_message_id=None,
        locale=locale,
        audio_button=False,
    )


async def deliver_result(
    renderer: BotRenderer,
    *,
    chat_id: int | str,
    message_id: int | str,
    result: str,
    content_type: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    locale: str = "fa",
    file_name_hint: str | None = None,
    include_actions: bool = True,
    processing_message_id: int | str | None = None,
    docx_url: str | None = None,
    artifact_id: str | None = None,
    force_docx: bool | None = None,
    free_fallback: bool = False,
    audio_button: bool = False,
    subtitle_button: bool = False,
    derived: bool = False,
    source_kind: str | None = None,
    quiz_button: bool | None = None,
    action_name: str | None = None,
    auto_structured: bool = False,
    duration_seconds: float = 0.0,
    provider_meta: dict[str, Any] | None = None,
    task_uid: str | None = None,
    caption_media_message_id: int | str | None = None,
) -> DeliveryOutcome:
    """
    Send AI result — always as reply to the original user message.

    - ``caption_media_message_id`` (chapters, key moments): the user's own voice
      or video, sent again with the result as its caption when it fits.

    - Telegram: one rich message within the configured UTF-8 byte limit.
    - Rich unavailable/rejected: one HTML message if it fits, otherwise a file.
    - Other results exceeding the message limit → upload as a document
      (DOCX on Bale; Markdown ``.md`` on Telegram)
    - If docx_url is provided, send DOCX file along with the result
    - processing_message_id is deleted after successful delivery.
    """
    if free_request := getattr(result, "free_request", None):
        from apps.ai.free_offer import offer_chat

        sent = await offer_chat(
            renderer,
            free_request,
            chat={
                "chat_id": chat_id,
                "message_id": message_id,
                "locale": locale,
                "platform": getattr(renderer, "_platform", None)
                or getattr(renderer, "platform", None)
                or "telegram",
                "bot_name": getattr(renderer, "_bot_name", None)
                or getattr(renderer, "bot_name", None),
            },
        )
        await _try_delete(renderer, chat_id, processing_message_id)
        return DeliveryOutcome(message_id=getattr(sent, "message_id", sent))
    result = strip_wrapping_separators(result)
    _set_button_facts(
        result=result,
        content_type=content_type,
        derived=derived,
        source_kind=source_kind,
        quiz_button=quiz_button,
        action_name=action_name,
        auto_structured=auto_structured,
        duration_seconds=duration_seconds,
        provider_meta=provider_meta,
        task_uid=task_uid,
        platform=getattr(renderer, "platform", None),
        user_id=user_id,
    )
    # A free-tier notice and its top-up button ride on the normal path.
    if (
        caption_media_message_id
        and action_name in TIMED_ACTIONS
        and include_actions
        and not free_fallback
    ):
        captioned = await _deliver_timed_caption(
            renderer,
            chat_id=chat_id,
            media_message_id=caption_media_message_id,
            result=result,
            content_type=content_type,
            user_id=user_id,
            workspace_id=workspace_id,
            file_name_hint=file_name_hint,
            processing_message_id=processing_message_id,
            artifact_id=artifact_id,
        )
        if captioned is not None:
            return captioned
    generated_name: str | None = None
    # Owner's rule (2026-10-31): every file has a real title. A file that
    # gets a name (a result with actions, or one too long for a message)
    # and has no real name of its own ("1_29557804516.mp3", "voice.ogg") is
    # named after its content, before the rich path, which names its copy too.
    may_name_file = (include_actions and bool(user_id)) or (
        utf16_len(result) > FILE_THRESHOLD
    )
    if may_name_file and not is_meaningful_name(file_name_hint):
        from apps.bots.common import titles

        generated_name = await titles.result_title(
            result,
            fallback=_result_name(content_type, user_id or "", None),
            user_id=user_id,
            workspace_id=workspace_id,
        )
        file_name_hint = generated_name
    if action_name == "tree" and include_actions:
        tree_outcome = await _deliver_tree_image(
            renderer,
            chat_id=chat_id,
            message_id=message_id,
            result=result,
            content_type=content_type,
            user_id=user_id,
            workspace_id=workspace_id,
            locale=locale,
            file_name_hint=file_name_hint,
            processing_message_id=processing_message_id,
            artifact_id=artifact_id,
            free_fallback=free_fallback,
            audio_button=audio_button,
            subtitle_button=subtitle_button,
        )
        if tree_outcome is not None:
            tree_outcome.base_name = generated_name
            return tree_outcome
    rich_outcome = await _deliver_rich_if_eligible(
        renderer,
        chat_id=chat_id,
        message_id=message_id,
        result=result,
        content_type=content_type,
        user_id=user_id,
        workspace_id=workspace_id,
        file_name_hint=file_name_hint,
        include_actions=include_actions,
        processing_message_id=processing_message_id,
        artifact_id=artifact_id,
        free_fallback=free_fallback,
        audio_button=audio_button,
        subtitle_button=subtitle_button,
    )
    if rich_outcome is not None:
        return rich_outcome
    render_markdown = getattr(type(renderer), "render_markdown", None)
    rendered_result = (
        render_markdown(result)
        if callable(render_markdown)
        else markdown_to_telegram_html(result)
    )
    if free_fallback:
        # The notice rides in the same message, so it counts toward the limit.
        rendered_result += _free_fallback_suffix(locale)
    # Messengers count UTF-16 units; len() undercounts emoji-dense text.
    fits_one_message = (
        utf16_len(result) <= FILE_THRESHOLD
        and utf16_len(rendered_result) <= TEXT_CHUNK_LIMIT
    )
    needs_file_delivery = not fits_one_message
    should_deliver_docx = (
        force_docx
        if force_docx is not None
        # Bale cannot use Markdown files comfortably, but short answers
        # belong in the chat—not in a needless Word attachment.  Only swap
        # the normal file fallback to DOCX.
        else getattr(renderer, "platform", None) == "bale" and needs_file_delivery
    )
    names_file = (
        needs_file_delivery
        or should_deliver_docx
        or (include_actions and bool(user_id))
    )
    if names_file and not is_meaningful_name(file_name_hint):
        # Rare: the rendered text alone outgrew a message. Name it from the
        # content without another model call.
        generated_name = _result_name(content_type, user_id or "", None, content=result)
        file_name_hint = generated_name
    if should_deliver_docx:
        # Bale does not provide a useful Markdown-reading experience, so its
        # default *file* delivery is Word rather than Markdown.
        outcome = await deliver_docx_first_result(
            renderer,
            chat_id=chat_id,
            message_id=message_id,
            result=result,
            content_type=content_type,
            user_id=user_id,
            workspace_id=workspace_id,
            locale=locale,
            file_name_hint=file_name_hint,
            include_actions=include_actions,
            processing_message_id=processing_message_id,
            docx_url=docx_url,
            artifact_id=artifact_id,
            fallback_to_markdown=True,
            free_fallback=free_fallback,
            audio_button=audio_button,
            subtitle_button=subtitle_button,
            derived=derived,
            source_kind=source_kind,
            quiz_button=quiz_button,
            action_name=action_name,
            auto_structured=auto_structured,
            duration_seconds=duration_seconds,
            provider_meta=provider_meta,
            task_uid=task_uid,
        )
        outcome.base_name = outcome.base_name or generated_name
        return outcome

    keyboard = _result_keyboard(
        _actions_keyboard(
            content_type,
            audio_button=audio_button,
            subtitle_button=subtitle_button,
        )
        if include_actions
        else None,
        free_fallback,
        locale,
    )
    if fits_one_message:
        media_url: str | None = None
        media_file_id: str | None = None
        if include_actions and user_id:
            try:
                base_name = _result_name(
                    content_type, user_id, file_name_hint, content=result
                )
                file_name = _markdown_file_name(base_name)
                media_url, media_file_id = await MediaClient.upload_with_id(
                    result.encode("utf-8"),
                    file_name,
                    user_id=user_id,
                    workspace_id=workspace_id,
                )
            except Exception:
                logger.exception("Failed to upload short MD result for viewer")

        if keyboard:
            sent = await renderer.send_inline_text(
                chat_id,
                rendered_result,
                keyboard,
                reply_to=message_id,
            )
        else:
            sent = await renderer.send_text(
                chat_id,
                rendered_result,
                reply_to=message_id,
                reply_keyboard=None,
            )
        sent_id = getattr(sent, "id", None) or getattr(sent, "message_id", None)
        await _try_delete(renderer, chat_id, processing_message_id)

        return DeliveryOutcome(
            message_id=sent_id,
            media_url=media_url,
            media_file_id=media_file_id,
            current_format="md",
            toolkit_artifact_id=artifact_id,
            base_name=generated_name,
        )

    outcome = await _deliver_as_file(
        renderer,
        chat_id=chat_id,
        message_id=message_id,
        result=result,
        content_type=content_type,
        user_id=user_id,
        workspace_id=workspace_id,
        locale=locale,
        file_name_hint=file_name_hint,
        include_actions=include_actions,
        processing_message_id=processing_message_id,
        docx_url=docx_url,
        artifact_id=artifact_id,
        free_fallback=free_fallback,
        audio_button=audio_button,
        subtitle_button=subtitle_button,
    )
    outcome.base_name = generated_name
    return outcome


def _tree_title(file_name_hint: str | None) -> str:
    """The source's name from «درخت معنا-<name>», or the hint as it is."""
    hint = (file_name_hint or "").strip()
    for prefix in ("درخت معنا", "meaning tree"):
        if hint.lower().startswith(prefix + "-"):
            return hint[len(prefix) + 1 :].strip()
    return hint


# Messengers shrink a photo to about 1280 px on its longest side; a bigger tree
# picture would turn small and blurry. Past this size it goes out as a file.
_TREE_PHOTO_MAX_SIDE = 1400


def _png_size(data: bytes) -> tuple[int, int] | None:
    """Width and height from the PNG header, or None when it is not a PNG."""
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


async def _deliver_tree_image(
    renderer: BotRenderer,
    *,
    chat_id: int | str,
    message_id: int | str,
    result: str,
    content_type: str,
    user_id: str | None,
    workspace_id: str | None,
    locale: str,
    file_name_hint: str | None,
    processing_message_id: int | str | None,
    artifact_id: str | None,
    free_fallback: bool,
    audio_button: bool,
    subtitle_button: bool,
) -> DeliveryOutcome | None:
    """
    Send the meaning tree as one picture with the action buttons under it.

    Owner's rule (14 Dec 2026): a tree is looked at, not read as a flat list.
    None when the picture cannot be made or sent; the caller then sends the
    text as before, so «درخت معنا» never ends with nothing.
    """
    send_photo = getattr(renderer, "send_photo", None)
    if send_photo is None:
        return None
    title = _tree_title(file_name_hint)
    caption = title
    if free_fallback:
        # The free-tier notice rides with the picture, as it rides with text.
        notice = html_visible_text(_free_fallback_suffix(locale)).strip()
        caption = f"{title}\n\n{notice}" if title else notice
    try:
        from utils.clients.toolkit import render_meaning_tree_image

        png = await render_meaning_tree_image(result, title)
        if not png:
            return None
        keyboard = _result_keyboard(
            _actions_keyboard(
                content_type,
                audio_button=audio_button,
                subtitle_button=subtitle_button,
            ),
            free_fallback,
            locale,
        )
        size = _png_size(png)
        if size is not None and max(size) > _TREE_PHOTO_MAX_SIDE:
            # A big tree: the same picture as a file, so it keeps full size
            # and the reader can zoom in (a photo would be shrunk and blurry).
            sent = await renderer.send_document(
                chat_id=chat_id,
                file_data=png,
                file_name="meaning-tree.png",
                caption=escape(caption),  # a document caption is parsed as HTML
                inline_keyboard=keyboard,
                reply_to=message_id,
            )
        else:
            sent = await send_photo(
                chat_id,
                png,
                caption=caption,
                reply_to=message_id,
                inline_keyboard=keyboard,
            )
    except Exception:
        logger.exception("meaning tree picture failed; sending the text instead")
        return None
    media_url: str | None = None
    media_file_id: str | None = None
    if user_id:
        try:
            base_name = _result_name(content_type, user_id, file_name_hint, content=result)
            media_url, media_file_id = await MediaClient.upload_with_id(
                result.encode("utf-8"),
                _markdown_file_name(base_name),
                user_id=user_id,
                workspace_id=workspace_id,
            )
        except Exception:
            logger.exception("Failed to upload the tree text for the viewer")
    await _try_delete(renderer, chat_id, processing_message_id)
    sent_id = getattr(sent, "id", None) or getattr(sent, "message_id", None)
    return DeliveryOutcome(
        message_id=sent_id,
        media_url=media_url,
        media_file_id=media_file_id,
        current_format="md",
        toolkit_artifact_id=artifact_id,
    )


async def _deliver_as_file(
    renderer: BotRenderer,
    *,
    chat_id: int | str,
    message_id: int | str,
    result: str,
    content_type: str,
    user_id: str | None,
    workspace_id: str | None,
    locale: str,
    file_name_hint: str | None,
    include_actions: bool,
    processing_message_id: int | str | None,
    docx_url: str | None,
    artifact_id: str | None,
    free_fallback: bool = False,
    audio_button: bool = False,
    subtitle_button: bool = False,
) -> DeliveryOutcome:
    base_name = _result_name(content_type, user_id, file_name_hint, content=result)
    file_name = _markdown_file_name(base_name)
    file_bytes = result.encode("utf-8")

    media_url: str | None = None
    media_file_id: str | None = None
    try:
        media_url, media_file_id = await MediaClient.upload_with_id(
            file_bytes,
            file_name,
            user_id=user_id,
            workspace_id=workspace_id,
        )
    except Exception:
        logger.exception("Failed to upload MD result")

    keyboard = _result_keyboard(
        _actions_keyboard(
            content_type,
            media_url=media_url,
            docx_url=docx_url,
            audio_button=audio_button,
            subtitle_button=subtitle_button,
        )
        if include_actions
        else None,
        free_fallback,
        locale,
    )
    try:
        sent = await renderer.send_document(
            chat_id=chat_id,
            file_data=file_bytes,
            file_name=file_name,
            caption=_document_caption(locale, free_fallback),
            inline_keyboard=keyboard,
            reply_to=message_id,
        )
    except Exception as exc:
        await note_send_failure(
            logger, "Failed to send result document", exc, chat_id
        )
        return DeliveryOutcome()

    await _try_delete(renderer, chat_id, processing_message_id)
    sent_id = getattr(sent, "id", None) or getattr(sent, "message_id", None)
    return DeliveryOutcome(
        message_id=sent_id,
        media_url=media_url,
        media_file_id=media_file_id,
        current_format="md",
        docx_url=docx_url,
        toolkit_artifact_id=artifact_id,
    )


async def deliver_docx_first_result(
    renderer: BotRenderer,
    *,
    chat_id: int | str,
    message_id: int | str,
    result: str,
    content_type: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    locale: str = "fa",
    file_name_hint: str | None = None,
    include_actions: bool = True,
    processing_message_id: int | str | None = None,
    docx_title: str = "",
    docx_url: str | None = None,
    artifact_id: str | None = None,
    fallback_to_markdown: bool = True,
    audio_button: bool = False,
    subtitle_button: bool = False,
    free_fallback: bool = False,
    derived: bool = False,
    source_kind: str | None = None,
    quiz_button: bool | None = None,
    action_name: str | None = None,
    auto_structured: bool = False,
    duration_seconds: float = 0.0,
    provider_meta: dict[str, Any] | None = None,
    task_uid: str | None = None,
) -> DeliveryOutcome:
    """
    Deliver a result as a .docx file by default instead of Markdown text.

    Used for the "minutes" action and for OCR (document_intelligence):
    unlike every other action (which returns Markdown, with a
    convert-to-Word button as an extra step), these should hand back a
    ready-to-use Word document directly, with convert still available to
    get the Markdown/other formats instead.

    When ``docx_url`` is given (OCR's document_intelligence engine already
    generates and uploads a real DOCX -- real tables, OMML formulas, from
    its own AST), that file is downloaded and sent as-is instead of being
    re-derived from ``result`` -- re-converting the flattened Markdown
    would be strictly lower fidelity than the original. Without a
    ``docx_url`` (e.g. "minutes"), ``result`` is converted fresh. Falls
    back to the normal Markdown delivery if fetching/conversion fails, so
    a toolkit hiccup never means the user gets nothing.
    """
    _set_button_facts(
        result=result,
        content_type=content_type,
        derived=derived,
        source_kind=source_kind,
        quiz_button=quiz_button,
        action_name=action_name,
        auto_structured=auto_structured,
        duration_seconds=duration_seconds,
        provider_meta=provider_meta,
        task_uid=task_uid,
        platform=getattr(renderer, "platform", None),
        user_id=user_id,
    )
    docx_bytes: bytes | None = None
    if docx_url:
        try:
            import httpx

            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.get(docx_url)
                resp.raise_for_status()
                docx_bytes = resp.content
        except Exception:
            logger.exception(
                "Failed to fetch pre-generated OCR DOCX, falling back to conversion"
            )

    if docx_bytes is None:
        from utils.clients.toolkit import convert_markdown_to_docx

        try:
            docx_bytes = await convert_markdown_to_docx(result, title=docx_title)
        except Exception as exc:
            # The user still gets the result (as Markdown), so this is a
            # degraded delivery, not a lost one: WARNING with the real cause.
            logger.warning(
                "DOCX conversion failed, falling back to Markdown "
                "chat_id=%s content_type=%s cause=%s",
                chat_id,
                content_type,
                f"{type(exc).__name__}: {exc}"[:300],
                exc_info=True,
            )
            return await deliver_result(
                renderer,
                chat_id=chat_id,
                message_id=message_id,
                result=result,
                content_type=content_type,
                user_id=user_id,
                workspace_id=workspace_id,
                locale=locale,
                file_name_hint=file_name_hint,
                include_actions=include_actions,
                processing_message_id=processing_message_id,
                artifact_id=artifact_id,
                force_docx=not fallback_to_markdown,
                free_fallback=free_fallback,
                audio_button=audio_button,
                subtitle_button=subtitle_button,
                derived=derived,
                source_kind=source_kind,
                quiz_button=quiz_button,
                action_name=action_name,
                auto_structured=auto_structured,
                duration_seconds=duration_seconds,
                provider_meta=provider_meta,
                task_uid=task_uid,
            )

    base_name = _result_name(content_type, user_id, file_name_hint, content=result)
    # Regression: naive f"{base_name}.docx" concatenation only skipped
    # appending when base_name already ended in ".docx" -- for any other
    # original extension (e.g. a hint of "ai-olympiad.md") it left that
    # extension in place and appended ".docx" on top, producing
    # "ai-olympiad.md.docx". _named_file already solves this correctly
    # (strips whatever extension is present, then appends the target one)
    # and is exactly what the Convert-menu handlers use for the same
    # problem -- reuse it here instead of a second, buggy implementation.
    file_name = _named_file(base_name, ".docx")
    keyboard = _result_keyboard(
        _actions_keyboard(
            content_type,
            audio_button=audio_button,
            subtitle_button=subtitle_button,
        )
        if include_actions
        else None,
        free_fallback,
        locale,
    )

    media_url: str | None = None
    media_file_id: str | None = None
    if include_actions and user_id:
        try:
            md_name = _markdown_file_name(base_name)
            media_url, media_file_id = await MediaClient.upload_with_id(
                result.encode("utf-8"),
                md_name,
                user_id=user_id,
                workspace_id=workspace_id,
            )
        except Exception:
            logger.exception("Failed to upload MD companion for docx-first viewer")

    try:
        sent = await renderer.send_document(
            chat_id=chat_id,
            file_data=docx_bytes,
            file_name=file_name,
            caption=_document_caption(locale, free_fallback),
            inline_keyboard=keyboard,
            reply_to=message_id,
        )
    except Exception:
        logger.exception("Failed to send minutes DOCX")
        return DeliveryOutcome()

    await _try_delete(renderer, chat_id, processing_message_id)

    sent_id = getattr(sent, "id", None) or getattr(sent, "message_id", None)
    return DeliveryOutcome(
        message_id=sent_id,
        media_url=media_url,
        media_file_id=media_file_id,
        current_format="docx",
        docx_url=docx_url,
        toolkit_artifact_id=artifact_id,
    )


async def deliver_md_result(
    renderer: BotRenderer,
    *,
    chat_id: int | str,
    message_id: int | str,
    result: str,
    content_type: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
    locale: str = "fa",
    file_name_hint: str | None = None,
    reply_to: int | str | None = None,
    include_actions: bool = True,
    processing_message_id: int | str | None = None,
    docx_url: str | None = None,
    artifact_id: str | None = None,
    free_fallback: bool = False,
    audio_button: bool = False,
    subtitle_button: bool = False,
    derived: bool = False,
    source_kind: str | None = None,
    quiz_button: bool | None = None,
    action_name: str | None = None,
    auto_structured: bool = False,
    duration_seconds: float = 0.0,
    provider_meta: dict[str, Any] | None = None,
    task_uid: str | None = None,
    caption_media_message_id: int | str | None = None,
) -> DeliveryOutcome:
    """Legacy wrapper; delegates to deliver_result."""
    return await deliver_result(
        renderer,
        chat_id=chat_id,
        message_id=reply_to or message_id,
        result=result,
        content_type=content_type,
        user_id=user_id,
        workspace_id=workspace_id,
        locale=locale,
        file_name_hint=file_name_hint,
        include_actions=include_actions,
        processing_message_id=processing_message_id,
        docx_url=docx_url,
        artifact_id=artifact_id,
        free_fallback=free_fallback,
        audio_button=audio_button,
        subtitle_button=subtitle_button,
        derived=derived,
        source_kind=source_kind,
        quiz_button=quiz_button,
        action_name=action_name,
        auto_structured=auto_structured,
        duration_seconds=duration_seconds,
        provider_meta=provider_meta,
        task_uid=task_uid,
        caption_media_message_id=caption_media_message_id,
    )


def is_upstream_credit_error(error_text: str) -> bool:
    """Detect provider-credit failures that are not user quota failures."""
    lowered = error_text.lower()
    markers = (
        "upstream_insufficient_credits",
        "openrouter_insufficient_credits",
        "openroutercreditsexhaustederror",
        "openrouter credits exhausted",
        "upstream http 402",
        "requires more credits",
        # OpenAI and Anthropic, about our own account with them.
        "exceeded your current quota",
        "credit balance is too low",
    )
    return any(marker in lowered for marker in markers)


def is_insufficient_credit_error(error_text: str) -> bool:
    """Detect end-user quota errors from AI Toolkit."""
    if is_upstream_credit_error(error_text):
        return False
    lowered = error_text.lower()
    markers = (
        "insufficient",
        "quota",
        "credit",
        "not enough",
        "موجودی",
        "اعتبار",
        "کافی نیست",
    )
    return any(marker in lowered for marker in markers)
