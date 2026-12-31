"""
Standing orders: what a user told the agent to do from now on.

The agent keeps the orders and says what is due (``POST /due``). The bot asks
every minute and starts each run as a turn of its own, because only the bot can
sign a grant: an order carries the one of the message that made it, which names
the user and the workspace that pays.
"""

from __future__ import annotations

import asyncio
import logging
import time

from apps.bots.agent import app_chat, core, memory, runner
from apps.bots.common.delivery import deliver_md_result
from apps.bots.common.renderer_registry import find_renderer
from apps.bots.common.unreachable import is_user_unreachable
from server.config import Settings
from utils import background
from utils.i18n import text

logger = logging.getLogger(__name__)

LOOK_SECONDS = 60.0
TELL_AGAIN_SECONDS = (5.0, 30.0)


async def start_standing_orders() -> None:
    """Start looking for due orders, when this bot has the agent."""
    if Settings.agent_core_url:
        background.track(asyncio.create_task(_look(), name="agent-standing-orders"))


async def _look() -> None:
    while True:
        await asyncio.sleep(LOOK_SECONDS)
        try:
            await run_due()
        except Exception as exc:
            # The words of an order could be in the message.
            logger.error("agent.orders_look_failed error=%s", type(exc).__name__)  # ruff: ignore[error-instead-of-exception]


async def run_due() -> None:
    """Start every run that is due now."""
    response = await core.post("/due", {}, 30.0)
    response.raise_for_status()
    for due in response.json()["due"]:
        try:
            await _start(due)
        except Exception as exc:
            # One user's trouble stops nobody else; the agent gives it out again.
            logger.error(  # ruff: ignore[error-instead-of-exception]
                "agent.order_not_started run=%s error=%s",
                due["run"],
                type(exc).__name__,
            )


async def _start(due: dict[str, str]) -> None:
    renewed = core.renew(due["grant"])
    if renewed is None:
        # The account lost the agent. Not started, so nothing was paid.
        logger.warning("agent.order_refused run=%s", due["run"])
    elif due["place"] == "app":
        await app_chat.start_run(renewed[0], due)
    else:
        task = asyncio.create_task(_run_in_chat(*renewed, due), name="agent-order")
        background.track(task)


async def _run_in_chat(grant: core.Grant, token: str, due: dict[str, str]) -> None:
    """Run one for the messenger; the words of the agent go to the user's chat."""
    started = time.monotonic()
    body = {
        "user_id": due["user_id"],
        "platform": due["platform"],
        "chat_id": due["chat_id"],
        "grant": token,
        "message_id": "",
        "run": due["run"],
        "text": due["task"],
        "notes": [item.text for item in await memory.items(grant.user)],
        "reply": None,
        "recent": [],
    }
    try:
        async with core.chat_queue(grant.platform, grant.chat):
            result = await core.ask_agent(body)
        reply = result.get("text") or ""
        if result["status"] != "ok" and not result.get("again"):
            no_credit = (result.get("reason") or "").endswith("_402")
            key = "agent.order_no_credit" if no_credit else "agent.order_failed"
            reply = text(key, locale=grant.locale, task=due["task"][:200])
        if reply and not await _told(grant, reply):
            # They left: no more work that nobody reads but they pay for.
            off = await core.post(
                "/order",
                {
                    "user_id": due["user_id"],
                    "platform": due["platform"],
                    "chat_id": due["chat_id"],
                    "id": due["order"],
                    "on": False,
                },
                30.0,
            )
            off.raise_for_status()
            logger.warning("agent.order_off_unreachable run=%s", due["run"])
    except Exception as exc:
        logger.error("agent.order_lost run=%s error=%s", due["run"], type(exc).__name__)  # ruff: ignore[error-instead-of-exception]
        return
    logger.info(
        "agent.order_run run=%s status=%s reason=%s skipped=%s ms=%d tools=%s",
        due["run"],
        result["status"],
        result.get("reason"),
        bool(result.get("skipped")),
        (time.monotonic() - started) * 1000,
        ",".join(result.get("tools") or []),
    )


async def _told(grant: core.Grant, reply: str) -> bool:
    """Send the answer, which is paid for; False when the user blocked the bot."""
    for wait in (*TELL_AGAIN_SECONDS, None):
        try:
            await _tell(grant, reply)
        except Exception as exc:
            if is_user_unreachable(exc):
                return False
            if wait is None:
                raise
            await asyncio.sleep(wait)
        else:
            break
    return True


async def _tell(grant: core.Grant, reply: str) -> None:
    renderer = find_renderer(grant.bot)
    if renderer is None:
        raise RuntimeError("no messenger")
    await deliver_md_result(
        renderer,
        chat_id=runner.message_id_of(grant.chat),
        message_id=0,
        result=reply,
        content_type="chat",
        user_id=grant.user,
        workspace_id=grant.workspace,
        locale=grant.locale,
        include_actions=False,
    )
