"""Taps on the agent's own questions: ``agt:pick|yes|no|mrg|mgo|mno:<id>[:<n>]``."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from apps.bots.agent import config, merge, runner, session, tools
from apps.bots.common import models
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    event_user_id,
    require_verified_callback,
)
from utils.i18n import text

logger = logging.getLogger(__name__)


async def _close(pending_uid: str) -> bool:
    """Take the question exactly once, so a double tap runs nothing twice."""
    result = await models.AgentPending.get_pymongo_collection().update_one(
        {"uid": pending_uid, "state": "open"}, {"$set": {"state": "closed"}}
    )
    return result.modified_count == 1


async def _drop_question(event: CallbackEvent, ctx: BotRuntimeContext) -> None:
    try:
        await ctx.renderer.delete_message(event.chat_id, event.message_id)
    except Exception:
        logger.debug("agent.question_delete_failed", exc_info=True)


def _expired(pending: models.AgentPending) -> bool:
    if pending.expires_at is None:
        return False
    moment = pending.expires_at
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment < datetime.now(UTC)


def _chosen(
    op: str, parts: list[str], pending: models.AgentPending
) -> session.Candidate | None:
    """Return the result a tap picked, or the one a yes was asked about."""
    options = pending.options or []
    if op == "pick":
        index = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
        chosen = options[index] if 0 <= index < len(options) else None
    else:
        chosen = options[0] if options else None
    if chosen is None:
        return None
    return session.Candidate(
        chosen["message_id"], chosen["title"], datetime.fromisoformat(chosen["at"])
    )


async def handle_agent_callback(
    data: str, event: CallbackEvent, ctx: BotRuntimeContext, locale: str
) -> bool:
    """Handle an agent question's button. Returns True when it was ours."""
    if not data.startswith("agt:"):
        return False
    parts = data.split(":")
    if len(parts) < 3:
        return True
    op, pending_uid = parts[1], parts[2]
    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return True
    usso_uid, bot_user = verified
    pending = await models.AgentPending.find_one({
        "uid": pending_uid,
        "user_id": usso_uid,
    })
    tool = tools.CATALOG.get(pending.tool) if pending else None
    if pending is None or tool is None or pending.state != "open":
        return True
    kind = {"pick": "target", "mrg": "merge", "mgo": "merge", "mno": "merge"}
    if not config.enabled_for(usso_uid) or pending.kind != kind.get(op, "confirm"):
        return True
    if op == "mrg" and not _expired(pending):
        index = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
        await merge.toggle(pending, index, event, ctx, locale)
        return True
    if op == "mgo" and not _expired(pending) and len(merge.chosen(pending)) < 2:
        await ctx.renderer.send_text(
            event.chat_id, text("agent.merge_need_two", locale=locale)
        )
        return True
    if _expired(pending) or not await _close(pending_uid):
        await _drop_question(event, ctx)
        await ctx.renderer.send_text(
            event.chat_id, text("agent.expired", locale=locale)
        )
        return True
    await _drop_question(event, ctx)
    turn = runner.Turn(
        platform=event.platform,
        chat_id=event.chat_id,
        reply_to=runner.message_id_of(pending.message_id)
        if pending.message_id
        else None,
        sender=event.sender,
        metadata=event.metadata,
        usso_uid=usso_uid,
        bot_user=bot_user,
        locale=locale,
        workspace_id=getattr(bot_user, "telegram_workspace_id", None),
        platform_user_id=event_user_id(event),
        command_uid=pending.command_uid,
    )
    args = pending.args or {}
    if op in ("no", "mno"):
        await runner._record(pending.command_uid, status="cancelled")
        await ctx.renderer.send_text(
            event.chat_id,
            text("agent.cancelled", locale=locale),
            reply_to=turn.reply_to,
        )
        return True
    if op == "mgo":
        await merge.run(turn, ctx, event, merge.chosen(pending))
        return True
    target = _chosen(op, parts, pending)
    if op == "pick":
        if target is None:
            return True
        if tool.confirm:
            await runner._ask(turn, ctx, "confirm", tool, args, target=target)
            return True
    elif op != "yes":
        return True
    await runner.run_tool(turn, ctx, tool, args, target)
    return True
