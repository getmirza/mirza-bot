"""Best-effort producer for the AI Toolkit operational event stream."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Literal

import httpx

from server.config import Settings
from utils.clients.toolkit import toolkit_client

logger = logging.getLogger(__name__)

JobEventType = Literal["job_received", "job_delivered", "job_failed"]


def prompt_title(
    *, action_name: object | None, user_prompt: object | None
) -> str | None:
    """Return a compact, inspectable prompt label without storing its full body."""
    if action_name:
        return str(action_name)
    if not isinstance(user_prompt, str):
        return None
    first_line = next(
        (" ".join(line.split()) for line in user_prompt.splitlines() if line.strip()),
        "",
    )
    return first_line[:120] or None


async def emit_job_event(
    event_type: JobEventType,
    *,
    job_id: str,
    user_id: str,
    workspace_id: str | None,
    source_type: str,
    channel: str | None = None,
    phone_number: str | None = None,
    telegram_user_id: str | None = None,
    workspace_name: str | None = None,
    attributes: dict[str, str | int | float | bool | None] | None = None,
) -> None:
    """Record job lifecycle metadata without delaying the user-facing flow."""
    api_key = Settings.mirza_events_api_key
    if not api_key:
        return
    payload = {
        "event_type": event_type,
        "user_id": user_id,
        # A personal user owns a personal workspace; team jobs use the shared
        # workspace as the tenant scope. This mirrors the current bot routing.
        "tenant_id": workspace_id or user_id,
        "workspace_id": workspace_id,
        "phone_number": phone_number,
        "telegram_user_id": telegram_user_id,
        "workspace_name": workspace_name,
        "job_id": job_id,
        "source_type": source_type,
        "channel": channel,
        "occurred_at": datetime.now(UTC).isoformat(),
        "attributes": attributes or {},
    }
    try:
        async with toolkit_client(request_timeout=3.0) as client:
            response = await client.post(
                "/insights/events",
                json=payload,
                headers={"X-Mirza-Events-Key": api_key},
            )
            response.raise_for_status()
    except httpx.TransportError:
        # ai-toolkit restarting (every deploy) or busy: the event is lost, the
        # user's job is not affected. Not a code error.
        logger.warning(
            "Unable to emit insight event %s for job %s",
            event_type,
            job_id,
            exc_info=True,
        )
    except Exception:
        # Observability must not turn a completed user job into a failure.
        logger.exception(
            "Unable to emit insight event %s for job %s", event_type, job_id
        )
