"""
AI Toolkit HTTP clients.

Verified against live OpenAPI at https://getmirza.ir/api/ai/v1/openapi.json
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol

import httpx

from apps.ai import task_lifecycle
from server.config import Settings
from utils.clients.toolkit import (
    ToolkitTaskNotCompletedError,
    completed_result_or_raise,
    toolkit_client,
)
from utils.tracing import get_trace_id, stamp_meta, trace_scope

logger = logging.getLogger(__name__)


class InsufficientCreditsError(RuntimeError):
    """Raised when the end-user SaaS coin balance is insufficient."""

    # Set when a free model can answer and the user should be asked first.
    free_available: bool = False
    free_request: dict | None = None


class OpenRouterCreditsExhaustedError(RuntimeError):
    """Raised when upstream AI service credits are exhausted."""


class ContextLimitExceededError(RuntimeError):
    """Raised when the model rejects the request for exceeding context length."""


class AIRateLimitedError(RuntimeError):
    """The AI router answered HTTP 429 and no short retry was possible."""

    status_code = 429

    def __init__(
        self,
        *,
        model: str | None,
        retry_after: float | None,
        detail: str,
        trace_id: str | None,
    ) -> None:
        """Keep what support needs to find the rejected request."""
        super().__init__(
            f"AI router busy (HTTP 429) model={model} "
            f"retry_after={retry_after} detail={detail}"
        )
        self.model = model
        self.retry_after = retry_after
        self.detail = detail
        self.trace_id = trace_id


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


def _refresh(refresh: bool) -> dict[str, dict[str, str]]:
    """
    Return the request option that asks AI Toolkit for a fresh run.

    Without it the Toolkit reuses earlier work on the same file (a finished
    result, or pages a failed attempt already paid for). Only an admin's
    explicit re-run sets it (apps/ai/replay.py).
    """
    return {"params": {"refresh": "true"}} if refresh else {}


class OCRClient:
    """Submit OCR tasks to AI Toolkit and receive results via webhook."""

    @staticmethod
    async def submit(
        file_url: str,
        user_id: str,
        webhook_url: str,
        meta_data: dict | None = None,
        workspace_id: str | None = None,
        refresh: bool = False,
        max_pages: int | None = None,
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
        if max_pages:
            payload["max_pages"] = max_pages
        async with task_lifecycle.timed_submit("ocr"), toolkit_client() as c:
            resp = await c.post("/ocrs", json=payload, **_refresh(refresh))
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
        provider: str | None = None,
        refresh: bool = False,
    ) -> dict:
        """Submit a transcription task to AI Toolkit."""
        payload: dict[str, object] = {
            "file_url": file_url,
            "user_id": user_id,
            "webhook_url": webhook_url,
            "meta_data": stamp_meta(meta_data),
        }
        if provider:
            payload["provider"] = provider
        duration = (meta_data or {}).get("audio_duration_seconds")
        if isinstance(duration, int | float) and not isinstance(duration, bool):
            payload["audio_duration_seconds"] = float(duration)
        if workspace_id:
            payload["workspace_id"] = workspace_id
        # Ask the user before the free tier when credit is short (see
        # free_choice); ai-toolkit keeps its automatic route for other clients.
        payload["ask_before_free_fallback"] = True
        if headers := _webhook_headers():
            payload["webhook_custom_headers"] = headers
        async with (
            task_lifecycle.timed_submit("transcribe"),
            toolkit_client() as c,
        ):
            resp = await c.post("/transcribes", json=payload, **_refresh(refresh))
            resp.raise_for_status()
            return resp.json()

    @staticmethod
    async def choose_free_fallback(task_uid: str, choice: str) -> int:
        """
        Answer the free-tier question ("free" or "decline"); return the HTTP status.

        409 means no question is open any more (already answered); the caller
        treats that as settled. Other 5xx answers raise.
        """
        async with toolkit_client() as c:
            resp = await c.post(
                f"/transcribes/{task_uid}/free-fallback-choice",
                json={"choice": choice},
            )
        if resp.status_code >= 500:
            resp.raise_for_status()
        return resp.status_code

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
        refresh: bool = False,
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
            resp = await c.post("/youtube", json=payload, **_refresh(refresh))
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
        refresh: bool = False,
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
            resp = await c.post("/webpages", json=payload, **_refresh(refresh))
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


# Runs nobody asked for by hand: they take the free model without a question.
_NO_FREE_QUESTION = ("free_approved", "auto_structured", "auto_summary", "blog_publish")


def _can_ask_free(webhook_url: str | None, meta: dict[str, object] | None) -> bool:
    """Ask only where the answer lands in the chat of the user who asked."""
    if not (webhook_url and meta and meta.get("chat_id")):
        return False
    return not any(meta.get(key) for key in _NO_FREE_QUESTION)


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
        if _can_ask_free(webhook_url, meta_data):
            payload["ask_before_free_fallback"] = True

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
    """
    Assistant text plus delivery markers.

    ``free_fallback`` says the answer ran on the grace (free) tier.
    ``error_kind`` marks a user-facing failure notice (busy, error, credits)
    that is shown to the user but must never be replayed as model context.
    """

    free_fallback: bool = False
    error_kind: str | None = None
    # A question to ask before using the free model (see apps.ai.free_offer).
    free_request: dict | None = None

    def __new__(
        cls,
        content: str,
        *,
        free_fallback: bool = False,
        error_kind: str | None = None,
    ) -> ChatReply:
        """Build the reply text with its grace-tier and failure markers."""
        obj = super().__new__(cls, content)
        obj.free_fallback = free_fallback
        obj.error_kind = error_kind
        return obj


def failure_kind(value: object) -> str | None:
    """Return the failure marker of a reply, or None for a real answer."""
    kind = getattr(value, "error_kind", None)
    return kind if isinstance(kind, str) and kind else None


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


# ai-toolkit mounts its OpenAI-compatible router under /openai/v1
# (apps/openai_compat/routes.py), not at the bare toolkit base URL.
_COMPLETION_PATH = "/openai/v1/chat/completions"
_COMPLETION_MAX_ATTEMPTS = 3
# 401 often means USSO /apikeys/verify briefly 5xx'd and ai-toolkit mapped it
# to Unauthorized; 5xx means ai-toolkit or the router failed transiently.
_COMPLETION_RETRY_STATUSES = frozenset({401, 500, 502, 503, 504})
# A toolkit that is starting or restarting can also drop an open connection
# (ReadError, RemoteProtocolError), not only refuse a new one.
_COMPLETION_RETRY_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
)
# A 429 that asks for a few seconds is a burst worth absorbing. A longer wait
# (router account cooldowns last hours) is reported to the user as busy.
_MAX_RETRY_AFTER_SECONDS = 5.0
_ERROR_DETAIL_CHARS = 300
# Request-validation bodies can echo the user's messages; never log those.
_PROMPT_ECHO_STATUSES = frozenset({400, 413, 422})


def _backoff_delay(attempt: int) -> float:
    return 0.8 * (2 ** (attempt - 1))


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    """Parse ``Retry-After`` (delta-seconds or HTTP date); None when absent."""
    headers = getattr(resp, "headers", None)
    raw = headers.get("retry-after") if headers is not None else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    value = raw.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    return max(0.0, seconds) if math.isfinite(seconds) else None


def _completion_retry_delay(resp: httpx.Response, attempt: int) -> float | None:
    """Seconds to wait before retrying this response, or None to stop."""
    if resp.status_code == 429:
        retry_after = _retry_after_seconds(resp)
        if retry_after is not None and retry_after <= _MAX_RETRY_AFTER_SECONDS:
            return retry_after
        return None
    if resp.status_code in _COMPLETION_RETRY_STATUSES:
        return _backoff_delay(attempt)
    return None


def _error_detail(resp: httpx.Response) -> str:
    """Return the start of an error body on one line, for logs."""
    # A 2xx body is model output (it may quote the user); a validation body
    # may echo the prompt. Only router/toolkit error bodies are logged.
    if resp.status_code < 400 or resp.status_code in _PROMPT_ECHO_STATUSES:
        return ""
    try:
        body = resp.text
    except Exception:
        return ""
    if not isinstance(body, str):
        return ""
    return " ".join(body.split())[:_ERROR_DETAIL_CHARS]


@dataclass
class _CompletionCall:
    """One ``CompletionClient.complete`` call, logged once when it ends."""

    source: str
    model: str | None
    user_id: str | None
    workspace_id: str | None
    message_count: int
    total_chars: int
    trace_id: str | None = None
    started: float = 0.0
    attempt: int = 0
    response: httpx.Response | None = None

    def __post_init__(self) -> None:
        """Capture the request's trace ID and start the latency clock."""
        self.trace_id = get_trace_id()
        self.started = time.monotonic()

    def _latency_ms(self) -> int:
        return int((time.monotonic() - self.started) * 1000)

    def log_success(self) -> None:
        """Log the single outcome line of a completion that answered."""
        logger.info(
            "completion_attribution completed source=%s trace_id=%s model=%s "
            "status_code=%s latency_ms=%s attempt=%s/%s user_id=%s workspace_id=%s",
            self.source,
            self.trace_id,
            self.model or "toolkit-default",
            getattr(self.response, "status_code", None),
            self._latency_ms(),
            self.attempt,
            _COMPLETION_MAX_ATTEMPTS,
            self.user_id,
            self.workspace_id,
        )

    def log_failure(self, exc: Exception) -> None:
        """Log the single outcome line of a completion that failed."""
        resp = self.response
        logger.warning(
            "completion_attribution failed source=%s trace_id=%s model=%s "
            "status_code=%s error=%s latency_ms=%s attempt=%s/%s user_id=%s "
            "workspace_id=%s detail=%s",
            self.source,
            self.trace_id,
            self.model or "toolkit-default",
            getattr(resp, "status_code", None),
            type(exc).__name__,
            self._latency_ms(),
            self.attempt,
            _COMPLETION_MAX_ATTEMPTS,
            self.user_id,
            self.workspace_id,
            _error_detail(resp) if resp is not None else "",
        )


async def _post_completion_with_retry(
    client: httpx.AsyncClient,
    body: dict[str, Any],
    call: _CompletionCall,
) -> httpx.Response:
    """POST a completion, retrying transport errors, 401/5xx and short 429s."""
    max_attempts = _COMPLETION_MAX_ATTEMPTS
    for attempt in range(1, max_attempts + 1):
        call.attempt = attempt
        call.response = None
        try:
            resp = await client.post(_COMPLETION_PATH, json=body)
        except _COMPLETION_RETRY_ERRORS as exc:
            if attempt >= max_attempts:
                raise
            delay = _backoff_delay(attempt)
            logger.warning(
                "completion_attribution retry source=%s attempt=%s/%s "
                "error=%s delay=%.1fs",
                call.source,
                attempt,
                max_attempts,
                type(exc).__name__,
                delay,
            )
            await asyncio.sleep(delay)
            continue

        call.response = resp
        retry_delay = _completion_retry_delay(resp, attempt)
        if retry_delay is None or attempt >= max_attempts:
            return resp
        logger.warning(
            "completion_attribution retry source=%s attempt=%s/%s "
            "status_code=%s delay=%.1fs detail=%s",
            call.source,
            attempt,
            max_attempts,
            resp.status_code,
            retry_delay,
            _error_detail(resp),
        )
        await asyncio.sleep(retry_delay)
    raise RuntimeError("Completion request exhausted retries without a response")


def _raise_for_completion_credits(
    resp: httpx.Response,
    call: _CompletionCall,
) -> None:
    """Map a 402 into the user-coin or upstream-credit error."""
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
        call.source,
        call.user_id,
        call.workspace_id,
        error_code or "unknown",
    )
    try:
        _raise_for_credits_status(resp)
    except InsufficientCreditsError as exc:
        from apps.ai.free_offer import CHAT_ERROR_CODE

        exc.free_available = error_code == CHAT_ERROR_CODE
        raise


def _completion_reply(resp: httpx.Response, call: _CompletionCall) -> ChatReply:
    """Turn the final toolkit response into a reply or a typed error."""
    if resp.status_code == 402:
        _raise_for_completion_credits(resp, call)
    if resp.status_code == 429:
        raise AIRateLimitedError(
            model=call.model,
            retry_after=_retry_after_seconds(resp),
            detail=_error_detail(resp),
            trace_id=call.trace_id,
        )
    try:
        _raise_for_context_limit(resp)
    except ContextLimitExceededError:
        logger.warning(
            "task.4_1.manual_verify context_limit_exceeded source=%s "
            "message_count=%s total_chars=%s user_id=%s workspace_id=%s",
            call.source,
            call.message_count,
            call.total_chars,
            call.user_id,
            call.workspace_id,
        )
        raise
    resp.raise_for_status()
    data = resp.json()
    grace = _ran_on_free_fallback(resp, data)
    choices = data.get("choices") or []
    if not choices:
        return ChatReply("", free_fallback=grace)
    message = choices[0].get("message") or {}
    return ChatReply(message.get("content") or "", free_fallback=grace)


class CompletionClient:
    """Stateless OpenAI-compatible chat completions."""

    @staticmethod
    async def complete(
        messages: list[dict[str, str]],
        model: str | None = None,
        user_id: str | None = None,
        workspace_id: str | None = None,
        audit_source: str = "unspecified",
        ask_free: bool = False,
        reasoning_effort: str | None = None,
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
        if ask_free and user_id:
            body["ask_before_free_fallback"] = True
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort

        # One trace ID for these log lines, the toolkit request header and the
        # user's reference code, even outside a request or bot event scope.
        with trace_scope():
            logger.info(
                "completion_attribution started source=%s user_id=%s "
                "workspace_id=%s message_count=%d",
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
            call = _CompletionCall(
                source=audit_source,
                model=model,
                user_id=user_id,
                workspace_id=workspace_id,
                message_count=len(messages),
                total_chars=total_chars,
            )
            try:
                async with toolkit_client(request_timeout=120.0) as c:
                    resp = await _post_completion_with_retry(c, body, call)
                reply = _completion_reply(resp, call)
            except InsufficientCreditsError as exc:
                if getattr(exc, "free_available", False):
                    exc.free_request = {
                        "messages": messages,
                        "model": model,
                        "user_id": user_id,
                        "workspace_id": workspace_id,
                    }
                call.log_failure(exc)
                raise
            except Exception as exc:
                call.log_failure(exc)
                raise
            call.log_success()
            return reply


__all__ = [
    "AIRateLimitedError",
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
    "failure_kind",
    "toolkit_client",
]
