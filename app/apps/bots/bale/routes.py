"""Bale webhook routes."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, Request

from apps.bots.bale.handler import handle_bale_update
from utils.webhook_auth import require_webhook_api_key
from utils.work_scope import work_scope

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/bale", tags=["Bale"])
_background_tasks: set[asyncio.Task[None]] = set()


async def _handle_webhook_update(payload: dict, bot_name: str) -> None:
    """Process one webhook update as its own unit of work (request trace ID)."""
    with work_scope("bale.webhook", inherit=True):
        try:
            await handle_bale_update(payload, bot_name)
        except Exception:
            logger.exception("Bale: failed to process webhook update")


@router.post("/webhook/{bot_name}", dependencies=[Depends(require_webhook_api_key)])
async def bale_webhook(bot_name: str, request: Request) -> dict[str, str]:
    """Receive Bale webhook updates and dispatch to shared handlers."""
    payload = await request.json()
    task = asyncio.create_task(_handle_webhook_update(payload, bot_name))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return {"status": "ok"}
