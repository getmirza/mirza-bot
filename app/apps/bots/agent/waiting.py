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

from apps.bots.agent import runner, session, tools
from apps.bots.common import models
from apps.bots.common.events import MessageEvent, PlatformCapabilities, Sender
from apps.bots.common.files import UNREADABLE_EXTENSIONS
from apps.bots.common.handler_context import BotRuntimeContext
from utils.i18n import text

logger = logging.getLogger(__name__)

KIND = "after_file"
# What may run later without a second question: a button that is not heavy.
TOOLS = frozenset(
    name
    for name, tool in tools.CATALOG.items()
    if tool.button is not None and not tool.confirm
)
MEDIA_TYPES = ("voice", "audio", "video", "video_note", "document", "photo")
# As long as a task may take to deliver (delivery_ledger.SUBMISSION_DEADLINE).
RUNNING_WINDOW_SECONDS = 4 * 60 * 60
# From the upload until the task is registered (the download of the file).
UPLOAD_WINDOW_SECONDS = 3 * 60
# «I will send it now»: a file sent much later is about something else.
NEXT_FILE_SECONDS = 30 * 60

_COMING = re.compile(
    r"(?<!\w)(?<!نظر )(?:می ?فرستم(?:ش)?|می ?ذارم|می ?زارم|می ?گذارم|می ?اد|می ?آید|"
    r"will send|sending|coming)(?!\w)",
    re.IGNORECASE,
)
_EARLIER = re.compile(r"(?<!\w)(?:قبلی|previous|earlier)(?!\w)", re.I)
_NEW = re.compile(r"(?<!\w)(?:الان|جدید|new)(?!\w)", re.IGNORECASE)
_NO = re.compile(r"^(?:نه|no)(?!\w)", re.IGNORECASE)
_CANCEL = re.compile(
    r"^(?:نه\s+)?(?:ولش(?: کن)?|بی ?خیال(?:ش)?|نمی ?خوا[دم]|نمی ?خواهم|لازم نیست|"
    r"لغو(?: کن)?|انصراف|cancel|never ?mind)\s*[.!]*$",
    re.IGNORECASE,
)


def _fold(sentence: str) -> str:
    return sentence.replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ").strip()


def announces_a_file(sentence: str) -> bool:
    """Return whether the sentence is about a file that is still to come."""
    folded = _fold(sentence)
    return "فایل" in folded and _COMING.search(folded) is not None


def names_an_earlier_one(sentence: str) -> bool:
    """Return whether the sentence is about an older result, not the new file."""
    folded = _fold(sentence)
    return _EARLIER.search(folded) is not None and _NEW.search(folded) is None


def _chat_ids(chat_id: int | str) -> list[int | str]:
    value = str(chat_id)
    return [value, int(value)] if value.lstrip("-").isdigit() else [value]


async def concerns(event: MessageEvent, bot_name: str, user_id: str, said: str) -> bool:
    """
    Return whether the sentence may be an order beside a file, or its cancelling.

    These orders are kept here, not by the agent core, so this path sees them first.
    """
    if (
        event.chat_type != "private"
        or event.reply_to is not None
        or said.startswith("/")
    ):
        return False
    if announces_a_file(said):
        return True
    if _CANCEL.search(_fold(said)) and await models.AgentPending.find_one({
        "user_id": user_id,
        "platform": event.platform,
        "chat_id": str(event.chat_id),
        "kind": KIND,
        "state": "open",
        "expires_at": {"$gt": datetime.now(UTC)},
    }):
        return True
    return (
        await file_in_progress(user_id, event.platform, bot_name, event.chat_id)
        is not None
    )


async def file_in_progress(
    user_id: str, platform: str, bot_name: str, chat_id: int | str
) -> str | None:
    """Return the message id of the user's newest file that has no result yet."""
    tasks = models.TaskDelivery.get_pymongo_collection()
    chat = {
        "meta_data.platform": platform,
        "meta_data.chat_id": {"$in": _chat_ids(chat_id)},
    }
    row = await tasks.find_one(
        {
            **chat,
            "user_id": user_id,
            "meta_data.bot_name": bot_name,
            "submitted_at": {"$gte": time.time() - RUNNING_WINDOW_SECONDS},
            # A task that waits for the user's free-model choice is pending too.
            "delivery_state": {"$in": ["pending", "sending", "retry", "uncertain"]},
            # A button's own work is not a file; automatic notes are.
            "$or": [
                {"task_type": {"$ne": "promptic"}},
                {"meta_data.auto_structure_source_uid": {"$exists": True}},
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
    if row is None:
        return None
    file_id = str(row["meta_data"].get("reply_to_message_id"))
    # A file sent later that already has its result is what the user looks at.
    if await _later_file_answered(user_id, platform, bot_name, chat_id, file_id):
        return None
    return file_id


async def _later_file_answered(
    user_id: str, platform: str, bot_name: str, chat_id: int | str, file_id: str
) -> bool:
    running = await _upload(platform, bot_name, chat_id, file_id)
    if running is None:
        return False
    later = await models.MessageLog.find({
        "direction": "inbound",
        "platform": platform,
        "bot_name": bot_name,
        "chat_id": str(chat_id),
        "content_type": {"$in": MEDIA_TYPES},
        "created_at": {"$gt": running.created_at},
    }).to_list()
    answered = await models.Message.find_one({
        "user_id": user_id,
        "platform": platform,
        "platform_chat_id": str(chat_id),
        "role": "assistant",
        "artifact_id": {"$ne": None},
        "reply_to_platform_message_id": {"$in": [row.message_id for row in later]},
    })
    return answered is not None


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
    scope = _open_scope(turn)
    pendings = models.AgentPending.get_pymongo_collection()
    if file_message_id is not None:
        upload = await _upload(
            turn.platform, ctx.bot_name, turn.chat_id, file_message_id
        )
        if upload:
            # What was asked of «the next file» was about this one.
            await pendings.update_many(
                {
                    **scope,
                    "target_message_id": None,
                    "created_at": {"$lt": upload.created_at},
                    "expires_at": {"$gt": upload.created_at},
                },
                {
                    "$set": {
                        "target_message_id": file_message_id,
                        "expires_at": datetime.now(UTC)
                        + timedelta(seconds=RUNNING_WINDOW_SECONDS),
                    }
                },
            )
    # «خلاصه کن» then «پی‌دی‌افش هم بده» are both wanted; the same order twice, or
    # one that starts with «نه», replaces what waited for this file.
    same = {} if _NO.search(_fold(turn.sentence)) else {"tool": tool.name}
    await pendings.update_many(
        {**scope, "target_message_id": file_message_id, **same},
        {"$set": {"state": "closed"}},
    )
    command = await models.AgentCommand.find_one({"uid": turn.command_uid})
    seconds = RUNNING_WINDOW_SECONDS if file_message_id else NEXT_FILE_SECONDS
    await models.AgentPending(
        **scope,
        # When the user said it, not when it was understood seconds later.
        created_at=command.created_at if command else datetime.now(UTC),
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
    await _run_if_already_here(turn, ctx, file_message_id)


def _open_scope(turn: runner.Turn) -> dict[str, str]:
    return {
        "user_id": turn.usso_uid,
        "platform": turn.platform,
        "chat_id": str(turn.chat_id),
        "kind": KIND,
        "state": "open",
    }


async def cancel(turn: runner.Turn, ctx: BotRuntimeContext) -> bool:
    """«ولش کن»: drop the waiting orders of this chat. False when none waits."""
    if not _CANCEL.search(_fold(turn.sentence)):
        return False
    result = await models.AgentPending.get_pymongo_collection().update_many(
        {**_open_scope(turn), "expires_at": {"$gt": datetime.now(UTC)}},
        {"$set": {"state": "closed"}},
    )
    if not result.modified_count:
        return False
    await runner._record(turn.command_uid, status="cancelled")
    await ctx.renderer.send_text(
        turn.chat_id,
        text("agent.cancelled", locale=turn.locale),
        reply_to=turn.reply_to,
    )
    return True


async def _run_if_already_here(
    turn: runner.Turn, ctx: BotRuntimeContext, file_message_id: str | None
) -> None:
    """
    Run the order now when its result came while the sentence was being read.

    Understanding takes seconds; a short voice is delivered in less. The order
    is taken once, so a delivery at the same moment cannot run it twice.
    """
    try:
        if file_message_id is None:
            command = await models.AgentCommand.find_one({"uid": turn.command_uid})
            upload = (
                await models.MessageLog
                .find({
                    "direction": "inbound",
                    "platform": turn.platform,
                    "bot_name": ctx.bot_name,
                    "chat_id": str(turn.chat_id),
                    "content_type": {"$in": MEDIA_TYPES},
                    "created_at": {"$gt": command.created_at},
                })
                .sort("created_at")
                .first_or_none()
                if command
                else None
            )
            if upload is None or not upload.message_id:
                return
            file_message_id = upload.message_id
        row = await models.TaskDelivery.get_pymongo_collection().find_one(
            {
                "user_id": turn.usso_uid,
                "meta_data.platform": turn.platform,
                "meta_data.bot_name": ctx.bot_name,
                "meta_data.chat_id": {"$in": _chat_ids(turn.chat_id)},
                "meta_data.reply_to_message_id": {"$in": _chat_ids(file_message_id)},
                "delivery_state": "delivered",
                "outcome": {"$ne": "failed"},
            },
            sort=[("submitted_at", -1)],
        )
        if row:
            await run_for_task(row["task_uid"])
            return
        # A Word or text file has no task: its result is a reply to the file.
        reply = (
            await models.Message
            .find({
                "user_id": turn.usso_uid,
                "platform": turn.platform,
                "platform_chat_id": str(turn.chat_id),
                "reply_to_platform_message_id": file_message_id,
                "role": "assistant",
                "artifact_id": {"$ne": None},
            })
            .sort("-created_at")
            .first_or_none()
        )
        if reply:
            await run_for_file(
                user_id=turn.usso_uid,
                platform=turn.platform,
                bot_name=ctx.bot_name,
                chat_id=turn.chat_id,
                file_message_id=file_message_id,
                result_message_ids=[str(reply.platform_message_id)],
                sender_id=turn.platform_user_id,
                workspace_id=turn.workspace_id,
                locale=turn.locale,
            )
    except Exception:
        logger.exception("agent.waiting_failed command=%s", turn.command_uid)


async def _upload(
    platform: str, bot_name: str, chat_id: int | str, message_id: str
) -> models.MessageLog | None:
    return await models.MessageLog.find_one({
        "direction": "inbound",
        "platform": platform,
        "bot_name": bot_name,
        "chat_id": str(chat_id),
        "message_id": message_id,
    })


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
    }
    taken = await pendings.find_one_and_update(
        {
            **scope,
            "target_message_id": file_message_id,
            "expires_at": {"$gt": datetime.now(UTC)},
        },
        {"$set": {"state": "closed"}},
        sort=[("created_at", -1)],
    )
    if taken:
        return taken
    # An order for «the next file» belongs to a file sent after the order.
    upload = await _upload(platform, bot_name, chat_id, file_message_id)
    if upload is None:
        return None
    return await pendings.find_one_and_update(
        {
            **scope,
            "target_message_id": None,
            "created_at": {"$lt": upload.created_at},
            # The file had to come in time; its result may take longer.
            "expires_at": {"$gt": upload.created_at},
        },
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
            captioned=bool(meta.get("user_prompt")),
        )
    except Exception:
        logger.exception("agent.waiting_failed task=%s", task_uid)


async def run_for_event(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    result_message_id: int | str,
    *,
    user_id: str,
    workspace_id: str | None,
    locale: str,
    captioned: bool,
) -> None:
    """Run what waited for a file that was answered at once, without a task."""
    try:
        await run_for_file(
            user_id=user_id,
            platform=event.platform,
            bot_name=ctx.bot_name,
            chat_id=event.chat_id,
            file_message_id=str(event.message_id),
            result_message_ids=[str(result_message_id)],
            sender_id=event.sender.id if event.sender else None,
            workspace_id=workspace_id,
            locale=locale,
            captioned=captioned,
        )
    except Exception:
        logger.exception("agent.waiting_failed message=%s", event.message_id)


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
    captioned: bool = False,
) -> None:
    """
    Press the waiting command's button on the delivered result.

    A file with an order in its caption was answered by that order, so one
    kept for «the next file» is over and does not run on top of it.
    """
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
    while pending := await _take(
        user_id, platform, bot_name, str(chat_id), file_message_id
    ):
        if captioned and pending.get("target_message_id") is None:
            await runner._record(pending.get("command_uid"), status="replaced")
            continue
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
        await _press(turn, ctx, pending, target)


async def _press(
    turn: runner.Turn,
    ctx: BotRuntimeContext,
    pending: dict,
    target: session.Candidate,
) -> None:
    tool = tools.CATALOG.get(pending["tool"])
    if tool is None or tool.name not in TOOLS:
        return
    logger.info("agent.waiting_run user=%s tool=%s", turn.usso_uid, tool.name)
    if target.action == tool.name:
        # The automatic notes or summary are already what was asked for.
        await runner._record(
            turn.command_uid, status="done", target_message_id=target.message_id
        )
        return
    await runner.run_tool(turn, ctx, tool, pending.get("args") or {}, target)
