"""Async media processing: OCR, transcribe, YouTube, webpage links."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

from apps.ai.clients import OCRClient, TranscribeClient, WebpageClient, YoutubeClient
from apps.bots.common import models
from apps.bots.common.events import MessageEvent, media_source_message_id
from apps.bots.common.library_ref import (
    library_client_ref,
    library_enabled,
    library_source_url,
    public_forward_from,
)
from apps.bots.common.link_router import (
    LinkKind,
    aparat_video_id,
    castbox_episode_id,
    classify_url,
    gdrive_direct_download_url,
    is_audio_video_url,
    is_castbox_url,
    social_platform_for_url,
)
from apps.bots.common.source_line import origin_url_for
from server.config import Settings
from utils.clients.media import MediaClient
from utils.tracing import stamp_meta

logger = logging.getLogger(__name__)

_CONTENT_EXT: dict[str, str] = {
    "voice": "ogg",
    "audio": "mp3",
    "video": "mp4",
    "photo": "jpg",
    "document": "bin",
    "animation": "gif",
}

# Anything outside this set (spaces, quotes, parens, non-ASCII, ...) breaks
# strict URL validators downstream (e.g. Soniox's audio_url pattern) once the
# media service embeds the raw filename in a public URL path segment.
_UNSAFE_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
_UNSAFE_ATTACHMENT_NAME_RE = re.compile(r"[\\/\x00-\x1f\x7f]+")
_HINT_REJECT_NAMES = frozenset({
    "aac",
    "audio",
    "bin",
    "doc",
    "docx",
    "document",
    "file",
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
    "photo",
    "png",
    "txt",
    "video",
    "voice",
    "wav",
    "webp",
})


def _ascii_stem_is_meaningful(stem: str) -> bool:
    """Return whether an ASCII-sanitized stem still has a real name."""
    return bool(stem) and any(ch.isalnum() for ch in stem)


def _safe_filename(content_type: str, original_name: str) -> str:
    if original_name:
        stem, dot, ext = original_name.rpartition(".")
        if dot:
            safe_ext = _UNSAFE_FILENAME_CHARS_RE.sub("", ext) or _CONTENT_EXT.get(
                content_type, "bin"
            )
            # Persian titles often contain '.' (e.g. "درگاه. آخرین نسخه.pdf").
            # After non-ASCII→underscore, that leftover '.' must not become
            # a fake stem like ".." + ".pdf" → "..pdf".
            safe_stem = _UNSAFE_FILENAME_CHARS_RE.sub("_", stem).strip("._-")
            if _ascii_stem_is_meaningful(safe_stem):
                return f"{safe_stem}.{safe_ext}"
            ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
            return f"{content_type}_{ts}.{safe_ext}"
        safe_stem = _UNSAFE_FILENAME_CHARS_RE.sub("_", original_name).strip("._-")
        if _ascii_stem_is_meaningful(safe_stem):
            return safe_stem
    ext = _CONTENT_EXT.get(content_type, "bin")
    ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    return f"{content_type}_{ts}.{ext}"


def _attachment_name_hint(original_name: str) -> str | None:
    """
    Return a human filename hint for result naming.

    Keeps Unicode. Reject leftovers that are only an extension (``pdf``,
    ``..pdf``) so content-title fallback can win instead of ``pdf.docx``.
    """
    clean_name = _UNSAFE_ATTACHMENT_NAME_RE.sub("-", original_name).strip(" .-")
    if not clean_name:
        return None
    if clean_name.lower() in _HINT_REJECT_NAMES:
        return None
    stem, dot, ext = clean_name.rpartition(".")
    if dot and ext.isascii() and ext.isalnum() and 1 <= len(ext) <= 8:
        meaningful = stem.strip(" .-_")
        if not meaningful or not any(
            ch.isalnum() or ord(ch) > 127 for ch in meaningful
        ):
            return None
        if meaningful.lower() in _HINT_REJECT_NAMES:
            return None
    return clean_name


TRANSCRIBE_TEXT_THRESHOLD_CHARS = 2 * 4096
MD_FILE_THRESHOLD_CHARS = 8192
JINA_READER_BASE = "https://r.jina.ai/"


async def fetch_webpage_content(url: str) -> str:
    """Fetch readable webpage content via Jina Reader (free tier)."""
    reader_url = f"{JINA_READER_BASE}{url}"
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        response = await client.get(reader_url)
        response.raise_for_status()
        return response.text


async def fetch_webpages_parallel(urls: list[str]) -> list[str]:
    """Fetch multiple webpages concurrently."""
    if not urls:
        return []
    results = await asyncio.gather(
        *[fetch_webpage_content(url) for url in urls],
        return_exceptions=True,
    )
    contents: list[str] = []
    for url, item in zip(urls, results, strict=True):
        if isinstance(item, Exception):
            logger.exception("Failed to fetch webpage %s", url)
            continue
        if item and str(item).strip():
            contents.append(str(item).strip())
    return contents


def toolkit_task_meta(
    *,
    event: MessageEvent,
    bot_name: str,
    response_message_id: int | str,
    content_type: str,
    user_id: str,
    workspace_id: str | None = None,
    locale: str = "fa",
    file_name_hint: str | None = None,
    user_prompt: str | None = None,
    caption_metadata: str | None = None,
    eta_line: str | None = None,
) -> dict:
    """Build trace metadata for AI Toolkit tasks."""
    from apps.bots.common.pricing import processing_estimate_line

    # Carried with the task so progress edits keep the first message's estimate.
    # Without credit the free model may do it: a price would be wrong there.
    estimate_line = (
        None
        if event.metadata.get("credit_short")
        else processing_estimate_line(event.file, locale)
    )
    meta = stamp_meta({
        **({"estimate_line": estimate_line} if estimate_line else {}),
        **({"eta_line": eta_line} if eta_line else {}),
        "platform": event.platform,
        "message_thread_id": event.metadata.get("message_thread_id"),
        "source": "mirza-bot",
        "chat_id": event.chat_id,
        "message_id": response_message_id,
        "reply_to_message_id": event.message_id,
        "source_reply_to_message_id": (
            str(event.reply_to.message_id) if event.reply_to else None
        ),
        # Index for the transcript cache: the message that holds the media.
        "media_message_id": media_source_message_id(event),
        "platform_file_id": event.file.file_id if event.file else None,
        "bot_name": bot_name,
        "content_type": content_type,
        "user_id": user_id,
        "workspace_id": workspace_id,
        "locale": locale,
        "platform_user_id": str(event.sender.id) if event.sender else None,
        "phone_number": event.metadata.get("insight_phone_number"),
        "telegram_user_id": event.metadata.get("insight_telegram_user_id"),
        "workspace_name": event.metadata.get("insight_workspace_name"),
        "file_name_hint": file_name_hint,
        "user_prompt": user_prompt,
        "caption_metadata": caption_metadata,
        "caption_kind": (
            "metadata" if caption_metadata else "instruction" if user_prompt else None
        ),
        **_audio_duration_meta(event),
    })
    if not library_enabled(user_id):
        return meta
    if forward_from := public_forward_from(event.metadata.get("forward_from")):
        meta["forward_from"] = forward_from
    duration = meta.get("audio_duration_seconds")
    if (
        content_type in {"voice", "audio"}
        and isinstance(duration, int | float)
        and not isinstance(duration, bool)
        and duration < 120
        and not event.metadata.get("forwarded")
    ):
        meta["mode"] = "process_only"
    # Best effort: the server library joins the file under this fixed id. A
    # problem here is logged and the task goes on exactly as before.
    # A link gets its own ref in submit_url (one message can hold several).
    try:
        if content_type != "url" and (ref := library_client_ref(event, bot_name)):
            meta["client_ref"] = ref
    except Exception:
        logger.warning("library client_ref unavailable", exc_info=True)
    return meta


def detailed_source_type(
    content_type: str,
    *,
    file_name: str | None = None,
    mime_type: str | None = None,
) -> str:
    """Describe a source in operations language, not a generic upload bucket."""
    if content_type in {"youtube", "webpage"}:
        return content_type
    extension = ""
    if file_name and "." in file_name:
        extension = file_name.rsplit(".", 1)[-1].lower().strip()
    if extension:
        return extension
    if mime_type:
        return mime_type.lower()
    return content_type


async def _record_job_received(
    *, task_uid: str, meta: dict, source_type: str
) -> None:
    """Emit a job-received event after the task has a durable provider id."""
    from apps.ai.insights import emit_job_event, prompt_title

    user_id = str(meta.get("user_id") or "")
    if not user_id:
        return
    await emit_job_event(
        "job_received",
        job_id=task_uid,
        user_id=user_id,
        workspace_id=str(meta.get("workspace_id") or "") or None,
        source_type=str(meta.get("source_type") or source_type),
        channel=str(meta.get("platform") or "") or None,
        phone_number=str(meta.get("phone_number") or "") or None,
        telegram_user_id=str(meta.get("telegram_user_id") or "") or None,
        workspace_name=str(meta.get("workspace_name") or "") or None,
        attributes={
            "has_instruction": bool(meta.get("user_prompt")),
            "has_caption_metadata": bool(meta.get("caption_metadata")),
            "audio_duration_seconds": meta.get("audio_duration_seconds"),
            "prompt_title": prompt_title(
                action_name=meta.get("action_name"),
                user_prompt=meta.get("user_prompt"),
            ),
        },
    )


def _audio_duration_meta(event: MessageEvent) -> dict[str, float]:
    """Copy messenger duration onto toolkit task meta when known."""
    file_ref = event.file
    if file_ref is None:
        return {}
    duration = file_ref.metadata.get("audio_duration_seconds")
    if isinstance(duration, bool) or not isinstance(duration, int | float):
        return {}
    if duration <= 0:
        return {}
    return {"audio_duration_seconds": float(duration)}


async def upload_bytes(
    file_bytes: bytes,
    file_name: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> str:
    """Upload file bytes to Media service."""
    return await MediaClient.upload(
        file_bytes, file_name, user_id=user_id, workspace_id=workspace_id
    )


def webhook_url_for(route_name: str) -> str:
    """Build absolute webhook URL for an AI route."""
    from apps.ai.routes import router as ai_router

    path = ai_router.url_path_for(route_name)
    # Source: 2026-10 toolkit logs, ConnectTimeout on the public callback left long
    # transcriptions "processing" for up to an hour. The toolkit shares our Docker
    # network, so it calls back directly when an internal origin is configured.
    origin = Settings.internal_webhook_origin or f"https://{Settings.root_url}"
    return f"{origin}{Settings.base_path}{path}"


CONFIRM_TOKEN_RE = re.compile(r"confirm=([0-9A-Za-z_]+)")
FORM_ACTION_RE = re.compile(r'<form[^>]*\baction="([^"]+)"', re.IGNORECASE)
FORM_INPUT_RE = re.compile(
    r'<input[^>]*\bname="([^"]+)"[^>]*\bvalue="([^"]*)"', re.IGNORECASE
)
_GDRIVE_PROBE_TIMEOUT = 15.0


def _resolve_confirm_download_url(html: str, direct_url: str) -> str | None:
    """
    Resolve Drive's virus-scan interstitial to a real download URL.

    Large files render a ``<form action="...">`` with hidden id/export/
    confirm/uuid inputs rather than the older ``confirm=`` query-string link
    — there's often no literal "confirm=" substring on the page at all, so
    that regex alone silently finds nothing. Mirror the form's own action +
    hidden fields first; fall back to the legacy confirm= link format.
    """
    action_match = FORM_ACTION_RE.search(html)
    if action_match:
        params = FORM_INPUT_RE.findall(html)
        if params:
            query = "&".join(
                f"{name}={quote(value, safe='')}" for name, value in params
            )
            return f"{action_match.group(1)}?{query}"
    match = CONFIRM_TOKEN_RE.search(html)
    if match:
        return f"{direct_url}&confirm={match.group(1)}"
    return None


async def probe_gdrive_content_kind(url: str) -> str:
    """
    Peek at a Drive file's real Content-Type to pick OCR vs. transcribe.

    Drive share links carry no file extension, so the extension-based routing
    used for plain file URLs doesn't apply. We stream (not download) the
    resolved direct-download URL and read only the response headers; for
    large files Drive serves an HTML virus-scan interstitial first, so on
    that path we also skim the body to resolve the real download form and
    re-probe. AI Toolkit re-downloads and re-resolves the URL itself once we
    submit, so this is purely a routing decision, not the real fetch.
    """
    direct_url = gdrive_direct_download_url(url)
    content_type = ""
    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=_GDRIVE_PROBE_TIMEOUT
        ) as client:
            async with client.stream("GET", direct_url) as response:
                content_type = response.headers.get("content-type", "")
                html = ""
                if content_type.startswith("text/html"):
                    async for chunk in response.aiter_text():
                        html += chunk
                        if len(html) > 200_000:
                            break
            if content_type.startswith("text/html"):
                confirm_url = _resolve_confirm_download_url(html, direct_url)
                if confirm_url:
                    async with client.stream("GET", confirm_url) as response:
                        content_type = response.headers.get(
                            "content-type", content_type
                        )
    except httpx.HTTPError:
        logger.warning("GDrive content-type probe failed for %s", url)
    return "transcribe" if content_type.startswith(("audio/", "video/")) else "ocr"


async def submit_ocr_url(
    file_url: str,
    user_id: str,
    meta_data: dict,
    workspace_id: str | None = None,
    *,
    refresh: bool = False,
    max_pages: int | None = None,
) -> str | None:
    """Submit OCR for a remote file URL."""
    result = await OCRClient.submit(
        file_url=file_url,
        user_id=user_id,
        webhook_url=webhook_url_for("ocr_webhook"),
        meta_data=meta_data,
        workspace_id=workspace_id,
        refresh=refresh,
        max_pages=max_pages,
    )
    return str(result.get("uid") or result.get("id") or "") or None


async def _transcribe_provider(meta_data: dict) -> str:
    """
    Return the AI Toolkit provider for this task and record it in the meta.

    A replayed task keeps the provider stored in its meta; a new one uses the
    sender's speech-to-text setting. A failed lookup means the standard model.
    """
    from apps.bots.common import settings

    stored = meta_data.get("transcribe_provider")
    if stored in settings.STT_ENGINES.values():
        return str(stored)
    engine = settings.DEFAULT_STT_ENGINE
    platform_user_id = meta_data.get("platform_user_id")
    if platform_user_id:
        try:
            engine = await settings.get_stt_engine(str(platform_user_id))
        except Exception:
            logger.warning("STT engine preference unavailable", exc_info=True)
    provider = settings.STT_ENGINES[engine]
    meta_data["transcribe_provider"] = provider
    return provider


async def submit_transcribe_url(
    file_url: str,
    user_id: str,
    meta_data: dict,
    workspace_id: str | None = None,
    *,
    refresh: bool = False,
) -> str | None:
    """Submit transcribe for a remote file URL."""
    provider = await _transcribe_provider(meta_data)
    result = await TranscribeClient.submit(
        file_url=file_url,
        user_id=user_id,
        webhook_url=webhook_url_for("transcribe_webhook"),
        meta_data=meta_data,
        workspace_id=workspace_id,
        provider=provider,
        refresh=refresh,
    )
    return str(result.get("uid") or result.get("id") or "") or None


async def submit_youtube(
    video_url: str,
    user_id: str,
    meta_data: dict,
    workspace_id: str | None = None,
) -> str | None:
    """Submit YouTube transcript task."""
    from apps.bots.common.link_router import extract_youtube_video_id

    video_id = extract_youtube_video_id(video_url)
    if not video_id:
        return None
    webhook_path = webhook_url_for("youtube_webhook")
    result = await YoutubeClient.submit(
        video_id=video_id,
        user_id=user_id,
        webhook_url=webhook_path,
        meta_data=meta_data,
        workspace_id=workspace_id,
    )
    task_uid = str(result.get("uid") or result.get("id") or "") or None
    if task_uid:
        from apps.ai.pending_tasks import add as add_pending_task

        await add_pending_task(
            task_uid=task_uid,
            task_type="youtube",
            user_id=user_id,
            meta_data=meta_data,
        )
        await _record_job_received(
            task_uid=task_uid, meta=meta_data, source_type="youtube"
        )
    return task_uid


async def submit_webpage(
    url: str,
    user_id: str,
    meta_data: dict,
    workspace_id: str | None = None,
) -> str | None:
    """Submit webpage extraction task."""
    result = await WebpageClient.submit(
        url=url,
        user_id=user_id,
        webhook_url=webhook_url_for("webpage_webhook"),
        meta_data=meta_data,
        workspace_id=workspace_id,
    )
    task_uid = str(result.get("uid") or result.get("id") or "") or None
    if task_uid:
        from apps.ai.pending_tasks import add as add_pending_task

        await add_pending_task(
            task_uid=task_uid,
            task_type="webpage",
            user_id=user_id,
            meta_data=meta_data,
        )
        await _record_job_received(
            task_uid=task_uid, meta=meta_data, source_type="webpage"
        )
    return task_uid


async def submit_file_bytes(
    *,
    event: MessageEvent,
    bot_name: str,
    file_bytes: bytes,
    file_name: str,
    response_message_id: int | str,
    content_type: str,
    user_id: str,
    locale: str = "fa",
    user_prompt: str | None = None,
    caption_metadata: str | None = None,
    workspace_id: str | None = None,
    eta_line: str | None = None,
) -> str | None:
    """Upload bytes and dispatch OCR or transcribe."""
    from apps.bots.common.attachment_kind import classify_document_kind

    mime = (event.file.mime_type if event.file else "") or ""
    effective_type = content_type
    if content_type not in {"voice", "audio", "video"}:
        kind = classify_document_kind(mime, file_name)
        if kind in {"audio", "video"}:
            effective_type = kind

    upload_name = _safe_filename(effective_type, file_name)
    hint = _attachment_name_hint(file_name) or upload_name
    meta = toolkit_task_meta(
        event=event,
        bot_name=bot_name,
        response_message_id=response_message_id,
        content_type=effective_type,
        user_id=user_id,
        workspace_id=workspace_id,
        locale=locale,
        file_name_hint=hint,
        user_prompt=user_prompt,
        caption_metadata=caption_metadata,
        eta_line=eta_line,
    )
    meta["source_type"] = detailed_source_type(
        effective_type,
        file_name=file_name,
        mime_type=mime,
    )
    file_url = await upload_bytes(
        file_bytes, upload_name, user_id=user_id, workspace_id=workspace_id
    )

    audio_video_ct = {"voice", "audio", "video"}
    if effective_type in audio_video_ct:
        task_uid = await submit_transcribe_url(file_url, user_id, meta, workspace_id)
        task_type = "transcribe"
    else:
        task_uid = await submit_ocr_url(file_url, user_id, meta, workspace_id)
        task_type = "ocr"

    if task_uid:
        from apps.ai.pending_tasks import add as add_pending_task

        await add_pending_task(
            task_uid=task_uid,
            task_type=task_type,
            user_id=user_id,
            meta_data=meta,
        )
        await _record_job_received(
            task_uid=task_uid, meta=meta, source_type=effective_type
        )
    return task_uid


async def castbox_audio_url(episode_id: str) -> str | None:
    """Audio file of a Castbox episode. The page itself refuses non-browsers."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                "https://everest.castbox.fm/data/episode/v4",
                params={"eid": episode_id},
                headers={"User-Agent": "Mozilla/5.0"},
            )
            response.raise_for_status()
            audio_url = response.json()["data"]["url"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.warning("castbox.resolve failed episode=%s: %r", episode_id, exc)
        return None
    if not str(audio_url).startswith(("https://", "http://")):
        logger.warning("castbox.resolve failed episode=%s: no audio url", episode_id)
        return None
    logger.info("castbox.resolve ok episode=%s", episode_id)
    return str(audio_url)


async def aparat_video_url(video_id: str) -> str | None:
    """Smallest file of an Aparat video (same speech, less to download)."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            for _ in range(2):  # a moved video names its new id once
                response = await client.get(
                    f"https://www.aparat.com/api/fa/v1/video/video/show/videohash/{video_id}",
                    headers={"User-Agent": "Mozilla/5.0"},
                )
                body = response.json()
                moved = (body.get("meta") or {}).get("redirectUid")
                if response.status_code != 410 or not moved:
                    break
                video_id = moved
            response.raise_for_status()
            files = [
                (int(re.sub(r"\D", "", str(item.get("profile") or "")) or 9999), url)
                for item in body["data"]["attributes"]["file_link_all"]
                for url in item["urls"][:1]
            ]
            video_url = min(files)[1]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("aparat.resolve failed video=%s: %r", video_id, exc)
        return None
    logger.info("aparat.resolve ok video=%s", video_id)
    return str(video_url)


async def submit_url(
    *,
    event: MessageEvent,
    bot_name: str,
    url: str,
    response_message_id: int | str,
    user_id: str,
    locale: str = "fa",
    user_prompt: str | None = None,
    caption_metadata: str | None = None,
    workspace_id: str | None = None,
) -> str | None:
    """Route a URL to the correct AI Toolkit task."""
    meta = toolkit_task_meta(
        event=event,
        bot_name=bot_name,
        response_message_id=response_message_id,
        content_type="url",
        user_id=user_id,
        workspace_id=workspace_id,
        locale=locale,
        user_prompt=user_prompt,
        caption_metadata=caption_metadata,
    )
    kind = classify_url(url)
    if origin_url := origin_url_for(url):
        # Shown on summaries and used for chapter links; not the library's
        # source_url (that one is only set when the library is on).
        meta["origin_url"] = origin_url
    if library_enabled(user_id) and (source_url := library_source_url(url)):
        meta["source_url"] = source_url
        if ref := library_client_ref(event, bot_name, url=source_url):
            meta["client_ref"] = ref

    castbox = is_castbox_url(url)
    if castbox:
        # The words are in the audio; never fall back to reading the page.
        episode_id = castbox_episode_id(url)
        audio_url = await castbox_audio_url(episode_id) if episode_id else None
        if not audio_url:
            return None
        url, kind = audio_url, LinkKind.file

    aparat_id = aparat_video_id(url)
    if aparat_id:
        video_url = await aparat_video_url(aparat_id)
        if not video_url:
            return None
        url, kind = video_url, LinkKind.file
        meta["source_type"] = "aparat_video"

    if kind == LinkKind.youtube:
        meta["source_type"] = "youtube"
        return await submit_youtube(url, user_id, meta, workspace_id)

    if kind == LinkKind.social_post:
        platform = social_platform_for_url(url) or "social"
        if platform in {"x", "instagram"}:
            meta["source_type"] = f"{platform}_video"
            meta["social_platform"] = platform
            task_uid = await submit_transcribe_url(url, user_id, meta, workspace_id)
            if task_uid:
                from apps.ai.pending_tasks import add as add_pending_task

                await add_pending_task(
                    task_uid=task_uid,
                    task_type="transcribe",
                    user_id=user_id,
                    meta_data=meta,
                )
                await _record_job_received(
                    task_uid=task_uid,
                    meta=meta,
                    source_type=f"{platform}_video",
                )
            return task_uid
        meta["source_type"] = f"{platform}_post"
        meta["social_platform"] = platform
        return await submit_webpage(url, user_id, meta, workspace_id)

    if kind in (LinkKind.file, LinkKind.gdrive):
        if kind == LinkKind.gdrive:
            # Drive share links have no file extension, so the extension
            # heuristic below can't tell audio/video from documents — probe
            # the real Content-Type first. AI Toolkit downloads (and
            # re-resolves) the share URL itself, same as any other file URL.
            wants_transcribe = await probe_gdrive_content_kind(url) == "transcribe"
        else:
            wants_transcribe = castbox or bool(aparat_id) or is_audio_video_url(url)

        if wants_transcribe:
            task_uid = await submit_transcribe_url(url, user_id, meta, workspace_id)
            task_type = "transcribe"
        else:
            task_uid = await submit_ocr_url(url, user_id, meta, workspace_id)
            task_type = "ocr"
        if not aparat_id:
            meta["source_type"] = detailed_source_type(
                "audio" if wants_transcribe else "document",
                file_name=url.rsplit("/", 1)[-1].split("?", 1)[0],
            )
        if task_uid:
            from apps.ai.pending_tasks import add as add_pending_task

            await add_pending_task(
                task_uid=task_uid,
                task_type=task_type,
                user_id=user_id,
                meta_data=meta,
            )
            await _record_job_received(
                task_uid=task_uid,
                meta=meta,
                source_type="audio" if wants_transcribe else "document",
            )
        return task_uid

    if kind == LinkKind.webpage:
        meta["source_type"] = "webpage"
        return await submit_webpage(url, user_id, meta, workspace_id)

    logger.warning("submit_url called for unsupported kind %s: %s", kind, url)
    return None


async def save_artifact(
    *,
    user_id: str,
    source_type: str,
    content: str,
    workspace_id: str | None = None,
    media_url: str | None = None,
    original_name: str | None = None,
    base_name: str | None = None,
    mime_type: str | None = None,
    meta_data: dict | None = None,
) -> models.Artifact:
    """Persist extracted content as an artifact."""
    artifact = models.Artifact(
        user_id=user_id,
        source_type=source_type,
        content=content,
        workspace_id=workspace_id,
        media_url=media_url,
        original_name=original_name,
        base_name=base_name,
        mime_type=mime_type,
        meta_data=meta_data,
    )
    await artifact.save()
    return artifact
