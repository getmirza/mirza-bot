"""Promptic inline action buttons."""

from __future__ import annotations

import logging
import re

from apps.ai.clients import PrompticClient
from apps.bots.common.media_flow import webhook_url_for

logger = logging.getLogger(__name__)

ACTION_PROMPTS = {
    "summarize": "summarize",
    "structure": "structure",
    "translate": "translate",
    "format_notes": "format_notes",
    "cleanup": "cleanup",
    "minutes": "minutes",
    "quiz": "quiz",
}

# Letters used to decide whether source content is Persian/Arabic-script.
_ARABIC_SCRIPT_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_LATIN_LETTER_RE = re.compile(r"[A-Za-z]")


def resolve_translate_target_language(
    content: str, preferred_locale: str = "fa"
) -> str:
    """
    Choose translation target from the content, not the UI locale.

    Persian/Arabic-script-dominant text → English.
    Otherwise → the user's preferred locale (typically Persian).
    """
    sample = (content or "")[:8000]
    arabic = len(_ARABIC_SCRIPT_RE.findall(sample))
    latin = len(_LATIN_LETTER_RE.findall(sample))
    if arabic == 0 and latin == 0:
        preferred = (preferred_locale or "fa").lower()
        return "en" if preferred.startswith("fa") else preferred.split("-", 1)[0]
    if arabic >= latin:
        return "en"
    preferred = (preferred_locale or "fa").lower()
    return "fa" if preferred.startswith("fa") else preferred.split("-", 1)[0]


_ACTION_FILE_PREFIXES = {
    "fa": {
        "summarize": "خلاصه",
        "structure": "جزوه",
        "format_notes": "جزوه",
        "translate": "ترجمه",
        "cleanup": "پاک‌نویس",
        "minutes": "صورت‌جلسه",
        "quiz": "آزمون",
    },
    "en": {
        "summarize": "summary",
        "structure": "note",
        "format_notes": "note",
        "translate": "translation",
        "cleanup": "cleaned",
        "minutes": "minutes",
        "quiz": "quiz",
    },
}


def action_file_name_hint(
    action_name: str, source_name: str | None, locale: str
) -> str | None:
    """Prefix an action result with its localized, meaningful operation name."""
    if not source_name:
        return None
    language = "fa" if locale.lower().startswith("fa") else "en"
    prefixes = _ACTION_FILE_PREFIXES[language]
    prefix = prefixes.get(action_name, action_name.replace("_", "-"))
    clean_source = source_name.strip()
    if clean_source.lower().endswith(".md"):
        clean_source = clean_source[:-3].rstrip(" .-")
    return f"{prefix}-{clean_source}" if clean_source else prefix


async def run_promptic_action(
    *,
    prompt_name: str,
    content: str,
    user_id: str,
    target_language: str,
    meta_data: dict,
    workspace_id: str | None = None,
) -> dict:
    """Dispatch a Promptic action asynchronously."""
    from apps.ai import input_reuse

    record_id, owner = await input_reuse.claim(
        content.encode("utf-8"), user_id, workspace_id or user_id, "promptic",
        options={"prompt_name": prompt_name, "target_language": target_language,
                 "locale": meta_data.get("locale") or "fa"},
    )
    meta_data = {**meta_data, "input_reuse_id": record_id}
    if not owner:
        task_uid = await input_reuse.subscribe(
            record_id, "promptic", user_id, meta_data
        )
        return {"uid": task_uid, "reused_input": True}
    await input_reuse.begin_submission(record_id)
    webhook_path = webhook_url_for("promptic_webhook")
    result = await PrompticClient.execute(
        prompt_name=prompt_name,
        input_variables={
            "content": content,
            "language": target_language,
            "target_language": target_language,
        },
        webhook_url=webhook_path,
        user_id=user_id,
        blocking=False,
        meta_data=meta_data,
        workspace_id=workspace_id,
    )
    task_uid = str(result.get("uid") or result.get("id") or "") or None
    if task_uid:
        await input_reuse.bind(record_id, task_uid)
        from apps.ai.pending_tasks import add as add_pending_task

        await add_pending_task(
            task_uid=task_uid,
            task_type="promptic",
            user_id=user_id,
            meta_data=meta_data,
        )
    return result


def map_callback_action(action: str) -> str | None:
    """Map callback action key to prompt template name."""
    return ACTION_PROMPTS.get(action)


def progress_action_label(action_key: str | None, locale: str = "fa") -> str | None:
    """Localized in-progress noun for an action/convert/chat key, if known."""
    from utils.i18n import text

    key = (action_key or "").strip()
    if not key:
        return None
    label = text(f"action_progress.{key}", locale=locale)
    if label == f"action_progress.{key}":
        return None
    return label


def processing_status_text(
    action_key: str | None = None,
    *,
    locale: str = "fa",
    minutes: int | None = None,
) -> str:
    """
    User-facing status while an order runs.

    Named when we know the order (خلاصه/جزوه/…); generic otherwise.
    When ``minutes`` is set, use the still-processing heartbeat form.
    """
    from utils.i18n import text

    label = progress_action_label(action_key, locale)
    if minutes is not None:
        if label:
            return text(
                "messages.task_still_processing_named",
                locale=locale,
                action=label,
                minutes=minutes,
            )
        return text(
            "messages.task_still_processing",
            locale=locale,
            minutes=minutes,
        )
    if label:
        return text("messages.processing_named", locale=locale, action=label)
    return text("messages.processing", locale=locale)


def processing_text_for_callback(data: str | None, locale: str = "fa") -> str:
    """Pick the processing toast/message from inline callback payload."""
    raw = (data or "").strip()
    if raw.startswith("action:"):
        return processing_status_text(raw.split(":", 1)[1], locale=locale)
    if raw.startswith("convert:"):
        parts = raw.split(":")
        kind = parts[1] if len(parts) > 1 else ""
        if kind and kind != "menu" and progress_action_label(
            f"convert_{kind}", locale
        ):
            return processing_status_text(f"convert_{kind}", locale=locale)
        if kind:
            return processing_status_text("convert", locale=locale)
        return processing_status_text(None, locale=locale)
    if raw == "chat:voice":
        return processing_status_text("chat_voice", locale=locale)
    if raw == "chat:transcript":
        return processing_status_text("chat_transcript", locale=locale)
    if raw.startswith("support:"):
        return ""  # instant; the bot answers with a message
    return processing_status_text(None, locale=locale)
