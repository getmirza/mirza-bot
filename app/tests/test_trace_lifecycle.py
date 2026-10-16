"""
Trace-ID continuity through the bot message lifecycle.

inbound platform event -> toolkit task submit (meta_data) -> poller / webhook
-> final delivery. Shared adapter behaviour is covered in ``test_tracing.py``.
"""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from apps.ai import routes as ai_routes
from apps.ai import task_poller
from apps.ai.clients import OCRClient
from apps.ai.routes import TaskWebhookPayload
from apps.bots.common import handler
from apps.bots.common.handlers import messages
from utils.clients._base import generate_trace_id
from utils.tracing import get_trace_id, trace_scope

UUID7 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
STORED = "0192f3a4-5b6c-7d8e-9f01-23456789abcd"
USER_TEXT = "private message the user typed"


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Capture requests at the transport so the patched ``send`` is exercised."""
    calls: list[httpx.Request] = []

    async def handle(self: object, request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200, json={"uid": "task-1", "task_status": "processing"}, request=request
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return calls


def test_every_platform_entrypoint_is_traced() -> None:
    assert handler.handle_message_event.__wrapped__ is messages.handle_message_event


async def test_event_mints_uuid7_and_task_submit_carries_it(
    wire: list[httpx.Request], caplog: pytest.LogCaptureFixture
) -> None:
    seen: dict[str, object] = {}

    async def fake_handler() -> None:
        seen["ctx"] = get_trace_id()
        await OCRClient.submit(
            "https://files.example/a.png", "u1", "https://getmirza.ir/api/bot/v1/ocr/webhook/",
            meta_data={"chat_id": 7, "text": USER_TEXT},
        )

    await handler._traced(fake_handler)()

    assert UUID7.match(seen["ctx"])
    request = wire[0]
    assert request.headers["x-trace-id"] == seen["ctx"]
    body = request.content.decode()
    assert f'"trace_id":"{seen["ctx"]}"' in body.replace(" ", "")
    assert get_trace_id() is None  # scope closed after the event
    assert USER_TEXT not in caplog.text


async def test_active_webhook_request_trace_is_reused_not_reminted() -> None:
    async def fake_handler() -> str | None:
        return get_trace_id()

    with trace_scope(STORED):  # e.g. Bale webhook request already bound it
        assert await handler._traced(fake_handler)() == STORED


async def test_service_client_uses_active_trace_instead_of_its_own(
    wire: list[httpx.Request],
) -> None:
    from utils.clients.toolkit import toolkit_client

    with trace_scope(STORED):
        assert generate_trace_id() == STORED
        async with toolkit_client() as client:
            await client.get("/ocrs/abc")
    assert wire[0].headers["x-trace-id"] == STORED


async def test_poller_resumes_task_under_its_stored_trace(
    wire: list[httpx.Request],
) -> None:
    task = {
        "task_uid": "task-1",
        "task_type": "ocr",
        "submitted_at": 1_000.0,
        "meta_data": {"trace_id": STORED, "chat_id": 7},
    }
    with patch.object(task_poller, "_handle_still_processing", new=AsyncMock()) as still:
        await task_poller._poll_task(task, now=1_001.0)
    assert wire[0].headers["x-trace-id"] == STORED
    still.assert_awaited_once()
    assert get_trace_id() is None


async def test_poller_without_stored_trace_still_gets_one(
    wire: list[httpx.Request],
) -> None:
    task = {"task_uid": "t", "task_type": "ocr", "submitted_at": 1.0, "meta_data": {}}
    with patch.object(task_poller, "_handle_still_processing", new=AsyncMock()):
        await task_poller._poll_task(task, now=2.0)
    assert UUID7.match(wire[0].headers["x-trace-id"])


async def test_webhook_delivery_adopts_trace_from_pending_meta() -> None:
    pending = {"meta_data": {"chat_id": 7, "trace_id": STORED}}
    payload = TaskWebhookPayload(uid="task-1", task_status="completed")
    with (
        patch("apps.ai.pending_tasks.get", new=AsyncMock(return_value=pending)),
        trace_scope(),  # the webhook request's own ingress ID
    ):
        meta = await ai_routes._resolve_delivery_meta(payload)
        assert get_trace_id() == STORED
    assert meta["trace_id"] == STORED
