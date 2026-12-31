"""
A command that waits for its file.

People send the order and the file as two messages: «خلاصه کن» three seconds
after the voice, or «این فایل که الان میاد رو جزوه کن» before it. The order is
kept (in the database, so a restart does not lose it) and runs once, through
the same button, on the result of that file.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime, timedelta

from apps.bots.agent import config, runner, session, tools
from apps.bots.common import models
from apps.bots.common.events import PlatformCapabilities, Sender
from apps.bots.common.files import UNREADABLE_EXTENSIONS
from apps.bots.common.handler_context import BotRuntimeContext
from utils.i18n import text

logger = logging.getLogger(__name__)

KIND = "after_file"
# What may run later without a second question: work on a result, nothing heavy.
TOOLS = frozenset(
    name
    for name, tool in tools.CATALOG.items()
    if tool.button is not None
    and not tool.confirm
    and (tool.group == "content" or name in {"convert_docx", "convert_pdf"})
)
MEDIA_TYPES = ("voice", "audio", "video", "video_note", "document", "photo")
# A long lecture on the free queue can take a while.
RUNNING_WINDOW_SECONDS = 2 * 60 * 60
# From the upload until the task is registered (the download of the file).
UPLOAD_WINDOW_SECONDS = 3 * 60
# «I will send it now»: a file sent much later is about something else.
NEXT_FILE_SECONDS = 30 * 60

_COMING = re.compile(
    r"(?:می ?فرستم|می ?فرستمش|می ?ذارم|می ?زارم|می ?گذارم|می ?اد|میاد|می ?آید|"
    r"will send|sending|coming)(?!\w)",
    re.IGNORECASE,
)


def announces_a_file(sentence: str) -> bool:
    """Return whether the sentence is about a file that is still to come."""
    folded = sentence.replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    return "فایل" in folded and _COMING.search(folded) is not None


def _chat_ids(chat_id: int | str) -> list[int | str]:
    value = str(chat_id)
    return [value, int(value)] if value.lstrip("-").isdigit() else [value]


async def file_in_progress(
    user_id: str, platform: str, bot_name: str, chat_id: int | str
) -> str | None:
    """Return the message id of the user's newest file that has no result yet."""
    tasks = models.TaskDelivery.get_pymongo_collection()
    chat = {"meta_data.platform": platform, "meta_data.chat_id": {"$in": _chat_ids(chat_id)}}
    row = await tasks.find_one(
        {
            **chat,
            "user_id": user_id,
            "meta_data.bot_name": bot_name,
            "submitted_at": {"$gte": time.time() - RUNNING_WINDOW_SECONDS},
            "$and": [
                {
                    "$or": [
                        {"delivery_state": {"$in": ["pending", "sending", "retry"]}},
                        # Out of coins: it runs once the user picks the free model.
                        {"processing_state": "awaiting_choice"},
                    ]
                },
                {
                    # A button's own work is not a file; automatic notes are.
                    "$or": [
                        {"task_type": {"$ne": "promptic"}},
                        {"meta_data.auto_structure_source_uid": {"$exists": True}},
                    ]
                },
            ],
        },
        sort=[("submitted_at", -1)],
    )
    since = datetime.now(UTC) - timedelta(seconds=UPLOAD_WINDOW_SECONDS)
    upload = (
        await models.MessageLog
        .find({
            "direction": "inbound",
            "platform": platform,
            "bot_name": bot_name,
            "chat_id": str(chat_id),
            "content_type": {"$in": MEDIA_TYPES},
            "created_at": {"$gte": since},
        })
        .sort("-created_at")
        .first_or_none()
    )
    if upload and upload.message_id and not _unreadable(upload.file_name):
        answered = await tasks.find_one({
            **chat,
            "meta_data.reply_to_message_id": {"$in": _chat_ids(upload.message_id)},
        }) or await models.Message.find_one({
            "platform": platform,
            "platform_chat_id": str(chat_id),
            "reply_to_platform_message_id": upload.message_id,
            "role": "assistant",
        })
        if not answered:
            return upload.message_id
    return str(row["meta_data"].get("reply_to_message_id")) if row else None


def _unreadable(file_name: str | None) -> bool:
    return (file_name or "").rsplit(".", 1)[-1].lower() in UNREADABLE_EXTENSIONS


async def keep(
    turn: runner.Turn,
    ctx: BotRuntimeContext,
    tool: tools.Tool,
    args: dict[str, str],
    file_message_id: str | None,
) -> None:
    """Remember the command for that file (or the next one) and say so."""
    scope = {
        "user_id": turn.usso_uid,
        "platform": turn.platform,
        "chat_id": str(turn.chat_id),
        "kind": KIND,
    }
    # The newest order for the same file wins: «خلاصه کن… نه، جزوه کن».
    await models.AgentPending.get_pymongo_collection().update_many(
        {**scope, "state": "open", "target_message_id": file_message_id},
        {"$set": {"state": "closed"}},
    )
    seconds = RUNNING_WINDOW_SECONDS if file_message_id else NEXT_FILE_SECONDS
    await models.AgentPending(
        **scope,
        message_id=str(turn.reply_to or ""),
        tool=tool.name,
        args=args,
        options=[{"bot_name": ctx.bot_name, "bot_username": ctx.bot_username}],
        target_message_id=file_message_id,
        command_uid=turn.command_uid,
        expires_at=datetime.now(UTC) + timedelta(seconds=seconds),
    ).insert()
    await runner._record(turn.command_uid, status="waiting")
    key = "agent.waiting_result" if file_message_id else "agent.waiting_file"
    await ctx.renderer.send_text(
        turn.chat_id,
        text(key, locale=turn.locale, tool=runner._label(tool, turn.locale)),
        reply_to=turn.reply_to,
    )


async def _take(
    user_id: str, platform: str, bot_name: str, chat_id: str, file_message_id: str
) -> dict | None:
    """Take the command waiting for this file, exactly once."""
    pendings = models.AgentPending.get_pymongo_collection()
    scope = {
        "user_id": user_id,
        "platform": platform,
        "chat_id": chat_id,
        "kind": KIND,
        "state": "open",
        "options.bot_name": bot_name,
        "expires_at": {"$gt": datetime.now(UTC)},
    }
    taken = await pendings.find_one_and_update(
        {**scope, "target_message_id": file_message_id},
        {"$set": {"state": "closed"}},
        sort=[("created_at", -1)],
    )
    if taken:
        return taken
    # An order for «the next file» belongs to a file sent after the order.
    upload = await models.MessageLog.find_one({
        "direction": "inbound",
        "platform": platform,
        "bot_name": bot_name,
        "chat_id": chat_id,
        "message_id": file_message_id,
    })
    if upload is None:
        return None
    return await pendings.find_one_and_update(
        {**scope, "target_message_id": None, "created_at": {"$lt": upload.created_at}},
        {"$set": {"state": "closed"}},
        sort=[("created_at", -1)],
    )


async def run_for_task(task_uid: str) -> None:
    """Run what waited for this task's file; never disturbs the delivery."""
    try:
        row = await models.TaskDelivery.get_pymongo_collection().find_one({
            "task_uid": task_uid
        })
        meta = (row or {}).get("meta_data") or {}
        if not row or row.get("outcome") == "failed":
            return
        if row["task_type"] == "promptic" and not meta.get("auto_structure_source_uid"):
            return
        if meta.get("user_prompt"):
            return  # its own caption was the order
        await run_for_file(
            user_id=str(row["user_id"]),
            platform=str(meta.get("platform") or "telegram"),
            bot_name=str(meta.get("bot_name") or ""),
            chat_id=meta.get("chat_id"),
            file_message_id=str(meta.get("reply_to_message_id")),
            result_message_ids=[str(i) for i in row.get("message_ids") or []],
            sender_id=meta.get("platform_user_id"),
            workspace_id=meta.get("workspace_id"),
            locale=str(meta.get("locale") or "fa"),
        )
    except Exception:
        logger.exception("agent.waiting_failed task=%s", task_uid)


async def run_for_file(
    *,
    user_id: str,
    platform: str,
    bot_name: str,
    chat_id: int | str,
    file_message_id: str,
    result_message_ids: list[str],
    sender_id: int | str | None,
    workspace_id: str | None,
    locale: str,
) -> None:
    """Press the waiting command's button on the delivered result."""
    from apps.bots.common.renderer_registry import get_renderer

    renderer = get_renderer(bot_name)
    target = None
    for message_id in result_message_ids:
        target = target or await session.replied_result(
            user_id, platform, chat_id, message_id
        )
    # Checked before the command is taken: a retry of the delivery finds it.
    if renderer is None or target is None or sender_id is None:
        return
    pending = await _take(user_id, platform, bot_name, str(chat_id), file_message_id)
    if pending is None:
        return
    tool = tools.CATALOG.get(pending["tool"])
    if tool is None or tool.name not in TOOLS:
        return
    logger.info("agent.waiting_run user=%s tool=%s", user_id, tool.name)
    if target.action == tool.name:
        # The automatic notes or summary are already what was asked for.
        await runner._record(
            pending.get("command_uid"),
            status="done",
            target_message_id=target.message_id,
        )
        return
    turn = runner.Turn(
        platform=platform,
        chat_id=chat_id,
        reply_to=runner.message_id_of(pending["message_id"])
        if pending.get("message_id")
        else None,
        sender=Sender(id=sender_id),
        metadata={},
        usso_uid=user_id,
        bot_user=None,
        locale=locale,
        workspace_id=workspace_id,
        platform_user_id=str(sender_id),
        command_uid=pending.get("command_uid"),
    )
    ctx = BotRuntimeContext(
        bot_name=bot_name,
        platform=platform,
        renderer=renderer,
        capabilities=PlatformCapabilities(),
        bot_username=(pending.get("options") or [{}])[0].get("bot_username"),
    )
    await runner.run_tool(turn, ctx, tool, pending.get("args") or {}, target)


def enabled(user_id: str | None, chat_type: str | None) -> bool:
    """Only in a private chat: in a group the next file may be someone else's."""
    return config.enabled_for(user_id) and chat_type == "private"
