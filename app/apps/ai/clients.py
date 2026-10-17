"""
AI Toolkit HTTP clients.

Verified against live OpenAPI at https://getmirza.ir/api/ai/v1/openapi.json
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, Protocol

import httpx

from apps.ai import task_lifecycle
from server.config import Settings
from utils.clients.toolkit import (
    ToolkitTaskNotCompletedError,
    completed_result_or_raise,
    toolkit_client,
)
from utils.tracing import stamp_meta

logger = logging.getLogger(__name__)


class InsufficientCreditsError(RuntimeError):
    """Raised when the end-user SaaS coin balance is insufficient."""


class OpenRouterCreditsExhaustedError(RuntimeError):
    """Raised when upstream AI service credits are exhausted."""


class ContextLimitExceededError(RuntimeError):
    """Raised when the model rejects the request for exceeding context length."""


_OPENROUTER_CREDIT_ERROR_CODES = frozenset({
    "upstream_insufficient_credits",
    "openrouter_insufficient_credits",
    "insufficient_credits",
})

_CONTEXT_LIMIT_ERROR_CODES = frozenset({
    "context_length_exceeded",
})

_CONTEXT_LIMIT_MARKERS = (
    "context_length_exceeded",
    "context length exceeded",
    "maximum context length",
    "maximum context size",
    "too many tokens",
    "prompt is too long",
    "prompt too long",
)


class JsonResponse(Protocol):
    """Minimal HTTP response used by toolkit error mappers."""

    status_code: int

    @property
    def text(self) -> str:
        """Response body as text."""
        ...

    def json(self) -> object:
        """Return the decoded JSON body."""
        ...


class PrompticRequestClient(Protocol):
    async def post(
        self,
        url: str,
        *,
        params: dict[str, str],
        json: dict[str, Any],
    ) -> httpx.Response: ...


def _raise_for_credits_status(resp: JsonResponse) -> None:
    """Map a toolkit 402 into user-coin vs upstream-credit errors."""
    status = getattr(resp, "status_code", None)
    if status != 402:
        return
    payload: dict = {}
    json_fn = getattr(resp, "json", None)
    try:
        raw = json_fn() if callable(json_fn) else None
        if isinstance(raw, dict):
            payload = raw
    except Exception:
        payload = {}
    code = str(payload.get("error_code") or "")
    if code in _OPENROUTER_CREDIT_ERROR_CODES:
        raise OpenRouterCreditsExhaustedError()
    raise InsufficientCreditsError()


def _payload_indicates_context_limit(payload: dict, body_text: str = "") -> bool:
    """Detect toolkit/provider context-window rejections from response payload."""
    code = str(payload.get("error_code") or "").lower()
    if code in _CONTEXT_LIMIT_ERROR_CODES:
        return True
    nested = payload.get("error")
    if isinstance(nested, dict):
        nested_code = str(nested.get("code") or nested.get("type") or "").lower()
        if nested_code in _CONTEXT_LIMIT_ERROR_CODES:
            return True
        nested_msg = str(nested.get("message") or "").lower()
        if any(marker in nested_msg for marker in _CONTEXT_LIMIT_MARKERS):
            return True
    blob = f"{payload} {body_text}".lower()
    return any(marker in blob for marker in _CONTEXT_LIMIT_MARKERS)


def _raise_for_context_limit(resp: JsonResponse) -> None:
    """Raise ContextLimitExceededError when toolkit reports a hard context limit."""
    status = resp.status_code
    if status not in {400, 413}:
        return
    payload: dict = {}
    body_text = ""
    try:
        raw = resp.json()
        if isinstance(raw, dict):
            payload = raw
    except Exception:
        payload = {}
    try:
        body_text = resp.text or ""
    except Exception:
        body_text = ""
    if _payload_indicates_context_limit(payload, body_text):
        raise ContextLimitExceededError()


def _webhook_headers() -> dict[str, str] | None:
    key = Settings.webhook_api_key
    return {"x-api-key": key} if key else None


class OCRClient:
    """Submit OCR tasks to AI Toolkit and receive results via webhook."""

    @staticmethod
    async def submit(
        file_url: str,
        user_id: str,
        webhook_url: str,
        meta_data: dict | None = None,
        workspace_id: str | None = None,
    ) -> dict:
        """Submit an OCR task to AI Toolkit."""
        payload: dict[str, object] = {
            "file_url": file_url,
            "user_id": user_id,
            "webhook_url": webhook_url,
            "meta_data": stamp_meta(meta_data),
        }
        if workspace_id:
            payload["workspace_id"] = workspace_id
        if headers := _webhook_headers():
            payload["webhook_custom_headers"] = headers
        async with task_lifecycle.timed_submit("ocr"), toolkit_client() as c:
            resp = await c.post(
                "/ocrs",
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    async def get_result(task_uid: str) -> str:
        """Fetch the result of a completed OCR task."""
        async with toolkit_client() as c:
            resp = await c.get(f"/ocrs/{task_uid}/result")
            resp.raise_for_status()
            return resp.text


class TranscribeClient:
    """Submit transcription tasks to AI Toolkit and receive results via webhook."""

    @staticmethod
    async def submit(
        file_url: str,
        user_id: str,
        webhook_url: str,
        meta_data: dict | None = None,
        workspace_id: str | None = None,
    ) -> dict:
        """Submit a transcription task to AI Toolkit."""
        payload: dict[str, object] = {
            "file_url": file_url,
            "user_id": user_id,
            "webhook_url": webhook_url,
            "meta_data": stamp_meta(meta_data),
        }
        duration = (meta_data or {}).get("audio_duration_seconds")
        if isinstance(duration, int | float) and not isinstance(duration, bool):
            payload["audio_duration_seconds"] = float(duration)
        if workspace_id:
            payload["workspace_id"] = workspace_id
        if headers := _webhook_headers():
            payload["webhook_custom_headers"] = headers
        async with (
            task_lifecycle.timed_submit("transcribe"),
            toolkit_client() as c,
        ):
            resp = await c.post(
                "/transcribes",
                json=payload,
            )
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    async def estimate_seconds(audio_seconds: float) -> int | None:
        """Ask AI Toolkit how long transcribing this audio will take, if it knows.

        Best-effort: the estimate is a courtesy line, so any failure means no line.
        """
        try:
            async with toolkit_client(request_timeout=3.0) as c:
                resp = await c.get(
                    "/estimates/transcribe", params={"audio_seconds": audio_seconds}
                )
                resp.raise_for_status()
                value = resp.json().get("estimated_seconds")
        except (httpx.HTTPError, ValueError, AttributeError):
            logger.warning("Transcribe time estimate unavailable", exc_info=True)
            return None
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return int(value) if value > 0 else None

    @staticmethod
    async def get_result(task_uid: str) -> str:
        """Fetch the result of a completed transcription task."""
        async with toolkit_client() as c:
            resp = await c.get(f"/transcribes/{task_uid}")
            resp.raise_for_status()
            return completed_result_or_raise(resp.json(), task_uid, "Transcribe")


class YoutubeClient:
    """Submit YouTube transcript tasks."""

    @staticmethod
    async def submit(
        video_id: str,
        user_id: str,
        webhook_url: str | None = None,
        meta_data: dict | None = None,
        workspace_id: str | None = None,
    ) -> dict:
        """Submit a YouTube transcription task."""
        payload: dict[str, object] = {"video_id": video_id, "user_id": user_id}
        if webhook_url:
            payload["webhook_url"] = webhook_url
        if workspace_id:
            payload["workspace_id"] = workspace_id
        if headers := _webhook_headers():
            payload["webhook_custom_headers"] = headers
        if stamped := stamp_meta(meta_data):
            payload["meta_data"] = stamped
        async with (
            task_lifecycle.timed_submit("youtube"),
            toolkit_client() as c,
        ):
            resp = await c.post("/youtube", json=payload)
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    async def get_result(task_uid: str) -> str:
        """Fetch the result of a completed YouTube task."""
        async with toolkit_client() as c:
            resp = await c.get(f"/youtube/{task_uid}")
            resp.raise_for_status()
            return completed_result_or_raise(resp.json(), task_uid, "YouTube")


class WebpageClient:
    """Submit webpage extraction tasks (webhook-based)."""

    @staticmethod
    async def submit(
        url: str,
        user_id: str,
        webhook_url: str,
        meta_data: dict | None = None,
        workspace_id: str | None = None,
    ) -> dict:
        """Submit a webpage extraction task."""
        payload: dict[str, object] = {
            "url": url,
            "user_id": user_id,
            "webhook_url": webhook_url,
            "meta_data": stamp_meta(meta_data),
        }
        if workspace_id:
            payload["workspace_id"] = workspace_id
        if headers := _webhook_headers():
            payload["webhook_custom_headers"] = headers
        async with (
            task_lifecycle.timed_submit("webpage"),
            toolkit_client() as c,
        ):
            resp = await c.post("/webpages", json=payload)
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    async def get_result(task_uid: str) -> str:
        """Fetch the result of a completed webpage extraction task."""
        async with toolkit_client() as c:
            resp = await c.get(f"/webpages/{task_uid}")
            resp.raise_for_status()
            return completed_result_or_raise(resp.json(), task_uid, "Webpage")


def _promptic_response_is_transient(resp: httpx.Response) -> bool:
    if resp.status_code in {502, 503, 504}:
        return True
    if resp.status_code != 401:
        return False
    body = getattr(resp, "text", "") or ""
    return "sso.getmirza.ir" in body and any(
        code in body for code in ("502", "503", "504")
    )


async def _post_promptic_with_retry(
    client: PrompticRequestClient,
    *,
    prompt_name: str,
    payload: dict[str, Any],
    params: dict[str, str],
    retry_once: bool,
) -> httpx.Response:
    max_attempts = 2 if retry_once else 1
    for attempt in range(1, max_attempts + 1):
        try:
            response = await client.post("/promptic", params=params, json=payload)
        except (httpx.TimeoutException, httpx.ConnectError) as exc:
            if attempt >= max_attempts:
                raise
            delay = 0.8 * (2 ** (attempt - 1))
            logger.warning(
                "promptic retry prompt=%s attempt=%s/%s error=%s delay=%.1fs",
                prompt_name,
                attempt,
                max_attempts,
                type(exc).__name__,
                delay,
            )
            await asyncio.sleep(delay)
            continue

        if _promptic_response_is_transient(response) and attempt < max_attempts:
            delay = 0.8 * (2 ** (attempt - 1))
            logger.warning(
                "promptic retry prompt=%s attempt=%s/%s status_code=%s delay=%.1fs",
                prompt_name,
                attempt,
                max_attempts,
                response.status_code,
                delay,
            )
            await asyncio.sleep(delay)
            continue
        return response
    raise RuntimeError("Promptic request exhausted retries without a response")


class PrompticClient:
    """Execute named prompt templates via AI Toolkit promptic."""

    @staticmethod
    async def execute(
        prompt_name: str,
        input_variables: dict[str, object],
        webhook_url: str | None = None,
        user_id: str | None = None,
        blocking: bool = False,
        meta_data: dict[str, object] | None = None,
        workspace_id: str | None = None,
        retry_once: bool = False,
    ) -> dict:
        """Run a prompt template and return the task payload."""
        payload: dict[str, Any] = {"input_variables": input_variables}
        if webhook_url:
            payload["webhook_url"] = webhook_url
        # ai-toolkit's PrompticCreate reads user_id/workspace_id as
        # top-level fields (via authorize_create_on_behalf's on-behalf
        # resolution) -- previously this was placed under meta_data,
        # where ai-toolkit never looks for it, so every promptic task
        # submitted here was silently attributed to the shared service
        # account instead of the actual Telegram user.
        if user_id:
            payload["user_id"] = user_id
        if workspace_id:
            payload["workspace_id"] = workspace_id
        if headers := _webhook_headers():
            payload["webhook_custom_headers"] = headers
        if stamped := stamp_meta(meta_data):
            payload["meta_data"] = stamped

        submit_scope = (
            contextlib.nullcontext()
            if blocking
            else task_lifecycle.timed_submit("promptic")
        )
        async with submit_scope, toolkit_client() as c:
            resp = await _post_promptic_with_retry(
                c,
                prompt_name=prompt_name,
                params={
                    "prompt_name": prompt_name,
                    "blocking": str(blocking).lower(),
                    "stream": "false",
                },
                payload=payload,
                retry_once=retry_once,
            )
            try:
                resp.raise_for_status()
            except Exception:
                logger.exception(
                    "Promptic %s HTTP %s: %s",
                    prompt_name,
                    getattr(resp, "status_code", "?"),
                    getattr(resp, "text", "")[:1000],
                )
                raise
            return resp.json()

    @staticmethod
    async def get_result(task_uid: str) -> str:
        """Fetch the result of a completed promptic task."""
        async with toolkit_client() as c:
            resp = await c.get(f"/promptic/{task_uid}")
            resp.raise_for_status()
            return completed_result_or_raise(resp.json(), task_uid, "Promptic")

    @staticmethod
    async def execute_sync(
        prompt_name: str,
        input_variables: dict[str, Any],
        user_id: str | None = None,
    ) -> str:
        """Run a prompt template synchronously and return result text."""
        data = await PrompticClient.execute(
            prompt_name=prompt_name,
            input_variables=input_variables,
            user_id=user_id,
            blocking=True,
        )
        return data.get("result") or ""


class ChatReply(str):
    """Assistant text that remembers whether it ran on the grace (free) tier."""

    free_fallback: bool = False

    def __new__(cls, content: str, *, free_fallback: bool = False) -> ChatReply:
        """Build the reply text with its grace-tier marker."""
        obj = super().__new__(cls, content)
        obj.free_fallback = free_fallback
        return obj


def _ran_on_free_fallback(resp: httpx.Response, data: dict) -> bool:
    """Detect the ai-toolkit grace markers in response headers or JSON body."""
    headers = resp.headers
    return bool(
        data.get("is_free_fallback")
        or data.get("fallback_tier") == "grace"
        or data.get("fallback_notice")
        or str(headers.get("x-mirza-free-fallback", "")).lower() == "true"
        or headers.get("x-mirza-fallback-tier") == "grace"
    )


class CompletionClient:
    """Stateless OpenAI-compatible chat completions."""

    @staticmethod
    async def complete(
        messages: list[dict[str, str]],
        model: str | None = None,
        user_id: str | None = None,
        workspace_id: str | None = None,
        audit_source: str = "unspecified",
    ) -> str:
        """
        Send messages to /chat/completions and return assistant content.

        Without user_id, ai-toolkit bills/limits against mirza-bot's own
        shared API key instead of the actual Telegram user asking -- every
        chat would draw from one pool no matter who's chatting.
        """
        body: dict[str, Any] = {"messages": messages}
        if model:
            body["model"] = model
        if user_id:
            body["user_id"] = user_id
        if workspace_id:
            body["workspace_id"] = workspace_id

        logger.info(
            "completion_attribution started source=%s user_id=%s workspace_id=%s "
            "message_count=%d",
            audit_source,
            user_id,
            workspace_id,
            len(messages),
        )
        total_chars = sum(len(str(m.get("content") or "")) for m in messages)
        logger.info(
            "task.4_1.manual_verify context_sent source=%s message_count=%s "
            "total_chars=%s user_id=%s workspace_id=%s",
            audit_source,
            len(messages),
            total_chars,
            user_id,
            workspace_id,
        )
        async with toolkit_client(request_timeout=120.0) as c:
            # ai-toolkit mounts its OpenAI-compatible router under /openai/v1
            # (apps/openai_compat/routes.py), not at the bare toolkit base URL.
            resp: httpx.Response | None = None
            max_attempts = 3
            for attempt in range(1, max_attempts + 1):
                try:
                    resp = await c.post("/openai/v1/chat/completions", json=body)
                except (httpx.TimeoutException, httpx.ConnectError) as exc:
                    if attempt >= max_attempts:
                        raise
                    delay = 0.8 * (2 ** (attempt - 1))
                    logger.warning(
                        "completion_attribution retry source=%s attempt=%s/%s "
                        "error=%s delay=%.1fs",
                        audit_source,
                        attempt,
                        max_attempts,
                        type(exc).__name__,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue

                # 401 often means USSO /apikeys/verify briefly 5xx'd; toolkit
                # maps that to Unauthorized. Retry a couple times before failing.
                if resp.status_code in {401, 502, 503, 504} and attempt < max_attempts:
                    delay = 0.8 * (2 ** (attempt - 1))
                    logger.warning(
                        "completion_attribution retry source=%s attempt=%s/%s "
                        "status_code=%s delay=%.1fs",
                        audit_source,
                        attempt,
                        max_attempts,
                        resp.status_code,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                break

            assert resp is not None
            if resp.status_code == 402:
                error_code = ""
                try:
                    body_json = resp.json()
                    if isinstance(body_json, dict):
                        error_code = str(body_json.get("error_code") or "")
                except Exception:
                    error_code = ""
                logger.warning(
                    "completion_attribution rejected source=%s user_id=%s "
                    "workspace_id=%s status_code=402 error_code=%s",
                    audit_source,
                    user_id,
                    workspace_id,
                    error_code or "unknown",
                )
                _raise_for_credits_status(resp)
            try:
                _raise_for_context_limit(resp)
            except ContextLimitExceededError:
                logger.warning(
                    "task.4_1.manual_verify context_limit_exceeded source=%s "
                    "message_count=%s total_chars=%s user_id=%s workspace_id=%s",
                    audit_source,
                    len(messages),
                    total_chars,
                    user_id,
                    workspace_id,
                )
                raise
            resp.raise_for_status()
            logger.info(
                "completion_attribution completed source=%s user_id=%s "
                "workspace_id=%s status_code=%s",
                audit_source,
                user_id,
                workspace_id,
                resp.status_code,
            )
            data = resp.json()
            grace = _ran_on_free_fallback(resp, data)
            choices = data.get("choices") or []
            if not choices:
                return ChatReply("", free_fallback=grace)
            message = choices[0].get("message") or {}
            return ChatReply(message.get("content") or "", free_fallback=grace)


__all__ = [
    "ChatReply",
    "CompletionClient",
    "ContextLimitExceededError",
    "InsufficientCreditsError",
    "OCRClient",
    "OpenRouterCreditsExhaustedError",
    "PrompticClient",
    "ToolkitTaskNotCompletedError",
    "TranscribeClient",
    "WebpageClient",
    "YoutubeClient",
    "completed_result_or_raise",
    "toolkit_client",
]
