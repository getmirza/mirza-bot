"""Deterministic origin resolution and keyboard invariant guardrails.

Every result keyboard must match deterministic facts about what was actually
delivered (e.g. an X text/photo post returned via the transcribe endpoint is
``x_post`` / ``url``, never a voice message or video).  Before any result
keyboard reaches a user, ``audit_and_sanitize_keyboard`` verifies all hard
invariants, strips any impossible button, and records metrics + logs so
regressions surface immediately.
"""

from __future__ import annotations

import logging
from typing import Any

from apps.bots.common import keyboards as kb
from utils.prom import REGISTRY, Counter

logger = logging.getLogger(__name__)

NOTES_ACTIONS = frozenset({"structure", "format_notes"})
NON_STUDY_ACTIONS = frozenset(
    {"summarize", "translate", "minutes", "cleanup", "quiz", "excerpt", "tree"}
)
VIDEO_SOURCE_EXTENSIONS = frozenset({"mp4", "mov", "mkv", "webm", "avi", "m4v", "video"})
SOCIAL_VIDEO_SOURCES = frozenset({"x_video", "instagram_video"})

# A spoken recording this long (or transcript this long) is treated as a
# class/lecture that merits a quiz button even if auto-structure did not run.
CLASS_MIN_SECONDS = 900.0
CLASS_MIN_WORDS = 1200

_VIOLATION_RULES = (
    "minutes_on_non_speech",
    "audio_on_non_video",
    "subtitle_on_non_video",
    "quiz_on_non_study",
    "raw_without_original",
    "summarize_on_short",
    "outline_on_non_speech",
    "highlights_on_non_speech",
)

KEYBOARD_VIOLATIONS = REGISTRY.register(
    Counter(
        "mirza_bot_keyboard_invariant_violations_total",
        "Result buttons stripped because they contradicted the delivered content origin.",
        {"rule": _VIOLATION_RULES},
    )
)

RESULT_BUTTON_REFUSED = REGISTRY.register(
    Counter(
        "mirza_bot_result_button_refused_total",
        "User tapped a result button that AI Toolkit refused with 404/422.",
        {
            "button": ("audio", "subtitle"),
            "status": ("404", "422", "other"),
        },
    )
)

CONTENT_MEDIA_GAPS = REGISTRY.register(
    Counter(
        "mirza_bot_content_media_gaps_total",
        "Delivered content reported missing, failed, or unsupported media.",
        {
            "source": ("x_post", "other"),
            "reason": ("photo_ocr_failed", "unsupported_media_type"),
        },
    )
)


def is_non_video_social_post(provider_meta: dict[str, Any] | None) -> bool:
    """True when AI Toolkit deterministically resolved a social link as non-video."""
    if not isinstance(provider_meta, dict):
        return False
    if str(provider_meta.get("source") or "").strip().lower() == "x_post":
        return True
    return provider_meta.get("has_video") is False


def resolve_delivered_origin(
    content_type: str,
    meta: dict[str, Any] | None,
    provider_meta: dict[str, Any] | None,
) -> tuple[str, str | None]:
    """Resolve the true ``(content_type, source_type)`` for a completed task.

    The transcribe webhook/poller passes ``content_type="voice"`` for every
    transcription job, even when the input was an audio file, video file, or
    an X/Instagram link — and AI Toolkit can resolve an X link as a text/photo
    ``x_post`` with no video at all.
    """
    task_meta = meta or {}
    meta_source = str(task_meta.get("source_type") or "").strip() or None
    if is_non_video_social_post(provider_meta):
        return "url", "x_post"

    if content_type == "voice":
        meta_ct = str(task_meta.get("content_type") or "").strip().lower()
        source_lower = (meta_source or "").lower()
        if meta_ct in {"audio", "video"}:
            return meta_ct, meta_source or meta_ct
        if meta_ct == "url":
            if source_lower in SOCIAL_VIDEO_SOURCES:
                return "url", source_lower
            if source_lower in VIDEO_SOURCE_EXTENSIONS or source_lower == "aparat_video":
                return "video", source_lower
            if source_lower:
                return "audio", source_lower
            return "url", meta_source
        return "voice", meta_source

    return content_type, meta_source


def wants_quiz_button(
    *,
    content_type: str,
    source_kind: str | None = None,
    action_name: str | None = None,
    auto_structured: bool = False,
    duration_seconds: float = 0.0,
    result: str = "",
) -> bool:
    """Show the quiz button only for structured notes (جزوه) or class recordings."""
    action = (action_name or "").strip().lower()
    if auto_structured or action in NOTES_ACTIONS:
        return True
    if action in NON_STUDY_ACTIONS:
        return False
    origin = source_kind or content_type
    if not kb.is_speech_source(origin):
        return False
    if duration_seconds >= CLASS_MIN_SECONDS:
        return True
    return len(result.split()) >= CLASS_MIN_WORDS


def record_button_refused(button_name: str, status_code: int) -> None:
    """Record when a user clicks a shown export button and the backend refuses it."""
    if button_name not in {"audio", "subtitle"}:
        return
    status_label = str(status_code) if status_code in {404, 422} else "other"
    RESULT_BUTTON_REFUSED.inc(button=button_name, status=status_label)


def observe_provider_media_gaps(
    provider_meta: dict[str, Any] | None,
    *,
    task_uid: str | None = None,
    source_kind: str | None = None,
) -> list[str]:
    """Emit metrics/logs when provider_meta reports failed or dropped media."""
    if not isinstance(provider_meta, dict):
        return []
    reasons: list[str] = []
    source_label = "x_post" if (source_kind == "x_post" or provider_meta.get("source") == "x_post") else "other"
    failed_photos = provider_meta.get("photo_ocr_failed")
    if isinstance(failed_photos, int) and failed_photos > 0:
        reasons.append("photo_ocr_failed")
        CONTENT_MEDIA_GAPS.inc(source=source_label, reason="photo_ocr_failed")
        logger.warning(
            "content_media_gap task_uid=%s source=%s reason=photo_ocr_failed count=%d",
            task_uid,
            source_label,
            failed_photos,
        )
    dropped = provider_meta.get("dropped_media_types")
    if isinstance(dropped, list) and dropped:
        reasons.append("unsupported_media_type")
        CONTENT_MEDIA_GAPS.inc(source=source_label, reason="unsupported_media_type")
        logger.warning(
            "content_media_gap task_uid=%s source=%s reason=unsupported_media_type types=%s",
            task_uid,
            source_label,
            dropped,
        )
    return reasons


def _report_violations(
    violations: list[str],
    *,
    content_type: str,
    source_kind: str | None,
    task_uid: str | None,
) -> None:
    for rule in violations:
        KEYBOARD_VIOLATIONS.inc(rule=rule)
    logger.error(
        "keyboard_guard.violation rules=%s content_type=%s source_kind=%s task_uid=%s",
        ",".join(violations),
        content_type,
        source_kind,
        task_uid,
    )
    try:
        import sentry_sdk

        with sentry_sdk.new_scope() as scope:
            scope.set_tag("component", "keyboard_guard")
            scope.set_extra("rules", violations)
            scope.set_extra("content_type", content_type)
            scope.set_extra("source_kind", source_kind)
            scope.set_extra("task_uid", task_uid)
            sentry_sdk.capture_message(
                f"keyboard_guard stripped invalid buttons: {','.join(violations)}",
                level="warning",
            )
    except Exception:
        logger.debug("keyboard_guard sentry report skipped", exc_info=True)


def audit_and_sanitize_keyboard(
    keyboard: kb.InlineKeyboard,
    *,
    content_type: str,
    source_kind: str | None,
    result: str,
    has_original: bool,
    audio_allowed: bool,
    subtitle_allowed: bool,
    quiz_allowed: bool,
    provider_meta: dict[str, Any] | None = None,
    task_uid: str | None = None,
) -> tuple[kb.InlineKeyboard, list[str]]:
    """Strip any button that violates deterministic origin invariants."""
    non_video_post = is_non_video_social_post(provider_meta)
    origin = (source_kind or content_type or "").strip().lower()
    short_text = bool(result) and len(result.split()) <= kb.SHORT_TEXT_WORDS

    disallowed: dict[str, str] = {}
    if non_video_post or not kb.is_speech_source(origin):
        disallowed["action:minutes"] = "minutes_on_non_speech"
    if non_video_post or not audio_allowed:
        disallowed["audio:get"] = "audio_on_non_video"
    if non_video_post or not subtitle_allowed:
        disallowed["subtitle:menu"] = "subtitle_on_non_video"
    if not quiz_allowed:
        disallowed["action:quiz"] = "quiz_on_non_study"
    if not has_original:
        disallowed["action:raw_transcript"] = "raw_without_original"
    if non_video_post or has_original or not kb.is_speech_source(origin):
        disallowed["action:outline"] = "outline_on_non_speech"
        disallowed["action:highlights"] = "highlights_on_non_speech"
    if short_text:
        disallowed["action:summarize"] = "summarize_on_short"
        disallowed["action:excerpt"] = "summarize_on_short"
        disallowed["action:tree"] = "summarize_on_short"

    violations: list[str] = []
    cleaned_rows: list[list[kb.InlineButton]] = []
    for row in keyboard.rows:
        kept: list[kb.InlineButton] = []
        for btn in row:
            rule = disallowed.get(btn.callback_data)
            if rule is not None:
                if rule not in violations:
                    violations.append(rule)
                continue
            kept.append(btn)
        if kept:
            cleaned_rows.append(kept)

    if violations:
        _report_violations(
            violations,
            content_type=content_type,
            source_kind=source_kind,
            task_uid=task_uid,
        )
        return kb.InlineKeyboard(rows=cleaned_rows), violations
    return keyboard, []
