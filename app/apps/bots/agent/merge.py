"""
Join several of the user's files (or delivered results) into one.

The user sees the list, taps the items in the order they should follow each
other, and gets one file. Uploaded PDFs are joined page by page; without two
PDFs, the text of the latest results is joined into one result.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from datetime import UTC, datetime, timedelta

from beanie import PydanticObjectId
from pypdf import PdfReader, PdfWriter

from apps.bots.agent import config, runner, session
from apps.bots.common import context, models
from apps.bots.common.delivery import deliver_md_result
from apps.bots.common.events import CallbackEvent, FileRef
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from utils.i18n import text

logger = logging.getLogger(__name__)

MAX_ITEMS = 8
# Files sent this close to the newest one are pre-selected: they came together.
BATCH_GAP = timedelta(minutes=10)
# Both messengers refuse a larger upload.
MAX_TOTAL_BYTES = 45 * 1024 * 1024
_MARKS = "①②③④⑤⑥⑦⑧"


async def _uploaded_pdfs(
    platform: str, bot_name: str, chat_id: int | str
) -> list[dict]:
    since = datetime.now(UTC) - timedelta(seconds=config.BATCH_WINDOW_SECONDS)
    rows = models.MessageLog.find({
        "direction": "inbound",
        "platform": platform,
        # A file id only works for the bot that received it.
        "bot_name": bot_name,
        "chat_id": str(chat_id),
        "content_type": "document",
        "file_id": {"$ne": None},
        "created_at": {"$gte": since},
    }).sort("created_at")
    items: list[dict] = []
    async for row in rows:
        name = row.file_name or ""
        if not name.lower().endswith(".pdf"):
            continue
        item = {
            "kind": "file",
            "ref": row.file_id,
            "title": name[:-4][:40],
            "at": row.created_at.isoformat(),
        }
        # A file sent again later replaces the earlier copy. Two files with one
        # name sent together are two different files.
        items = [
            old
            for old in items
            if old["title"] != item["title"] or not _resent(old, item)
        ]
        items.append(item)
    return items[-MAX_ITEMS:]


def _resent(old: dict, new: dict) -> bool:
    gap = datetime.fromisoformat(new["at"]) - datetime.fromisoformat(old["at"])
    return gap > timedelta(minutes=1)


async def _results(turn: runner.Turn) -> list[dict]:
    rows = await session.recent_results(
        turn.usso_uid,
        turn.platform,
        turn.chat_id,
        limit=MAX_ITEMS,
        within_seconds=config.BATCH_WINDOW_SECONDS,
    )
    return [
        {"kind": "text", "ref": c.message_id, "title": c.title, "at": c.at.isoformat()}
        for c in reversed(rows)
    ]


def _batch(items: list[dict]) -> list[int]:
    newest = datetime.fromisoformat(items[-1]["at"])
    picked = [
        index
        for index, item in enumerate(items)
        if newest - datetime.fromisoformat(item["at"]) <= BATCH_GAP
    ]
    return picked if len(picked) > 1 else []


def _order(pending: models.AgentPending) -> list[int]:
    raw = (pending.args or {}).get("order", "")
    return [int(part) for part in raw.split(",") if part]


def _keyboard(pending: models.AgentPending, locale: str) -> InlineKeyboard:
    order = _order(pending)
    rows = []
    for index, item in enumerate(pending.options or []):
        mark = _MARKS[order.index(index)] if index in order else "▫️"
        rows.append([
            InlineButton(
                f"{mark} {item['title']}",
                callback_data=f"agt:mrg:{pending.uid}:{index}",
            )
        ])
    rows.append([
        InlineButton(
            text("agent.merge_go", locale=locale),
            callback_data=f"agt:mgo:{pending.uid}",
        ),
        InlineButton(
            text("agent.no", locale=locale), callback_data=f"agt:mno:{pending.uid}"
        ),
    ])
    return InlineKeyboard(rows=rows)


async def ask(turn: runner.Turn, ctx: BotRuntimeContext) -> None:
    """Show what can be joined and let the user choose what and in which order."""
    if turn.event is None or turn.event.chat_type != "private":
        await runner._record(turn.command_uid, status="refused", error="not_private")
        await runner._say(turn, ctx, text("agent.merge_private", locale=turn.locale))
        return
    items = await _uploaded_pdfs(turn.platform, ctx.bot_name, turn.chat_id)
    if len(items) < 2:
        items = await _results(turn)
    if len(items) < 2:
        await runner._record(turn.command_uid, status="no_target")
        await runner._say(turn, ctx, text("agent.merge_none", locale=turn.locale))
        return
    pending = models.AgentPending(
        user_id=turn.usso_uid,
        platform=turn.platform,
        chat_id=str(turn.chat_id),
        message_id=str(turn.reply_to or ""),
        kind="merge",
        tool="merge_files",
        args={"order": ",".join(map(str, _batch(items)))},
        options=items,
        command_uid=turn.command_uid,
        expires_at=datetime.now(UTC) + timedelta(seconds=config.PENDING_TTL_SECONDS),
    )
    await pending.insert()
    await runner._record(turn.command_uid, status="asked")
    await ctx.renderer.send_inline_text(
        turn.chat_id,
        text("agent.merge_ask", locale=turn.locale),
        _keyboard(pending, turn.locale),
        reply_to=turn.reply_to,
    )


async def toggle(
    pending: models.AgentPending,
    index: int,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
) -> None:
    """Add the tapped item to the end of the order, or take it out."""
    if not 0 <= index < len(pending.options or []):
        return
    order = _order(pending)
    if index in order:
        order.remove(index)
    else:
        order.append(index)
    pending.args = {"order": ",".join(map(str, order))}
    await models.AgentPending.get_pymongo_collection().update_one(
        {"uid": pending.uid}, {"$set": {"args": pending.args}}
    )
    await ctx.renderer.edit_message(
        event.chat_id,
        event.message_id,
        text("agent.merge_ask", locale=locale),
        inline_keyboard=_keyboard(pending, locale),
    )


def chosen(pending: models.AgentPending) -> list[dict]:
    """Return the selected items in the order the user tapped them."""
    options = pending.options or []
    return [options[i] for i in _order(pending) if i < len(options)]


def _join_pdfs(files: list[tuple[str, bytes]]) -> tuple[bytes, int]:
    writer = PdfWriter()
    for title, data in files:
        try:
            reader = PdfReader(io.BytesIO(data))
            if reader.is_encrypted and not reader.decrypt(""):
                raise ValueError("password")
            writer.append(reader)
        except Exception as exc:
            raise BrokenFileError(title) from exc
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), len(writer.pages)


class BrokenFileError(Exception):
    """A file that cannot be opened as a PDF."""


async def _merge_files(
    turn: runner.Turn,
    ctx: BotRuntimeContext,
    event: CallbackEvent,
    items: list[dict],
) -> int:
    files: list[tuple[str, bytes]] = []
    total = 0
    for item in items:
        source = CallbackEvent(
            platform=event.platform,
            chat_id=event.chat_id,
            message_id=event.message_id,
            sender=event.sender,
            metadata=event.metadata,
            file=FileRef(
                file_id=item["ref"],
                file_name=f"{item['title']}.pdf",
                metadata={"download_by_file_id": True},
            ),
        )
        try:
            downloaded = await ctx.renderer.download_attached_file(source)
        except Exception as exc:
            # Both messengers raise on a failed download: say «send it again».
            logger.warning("agent.merge_download_failed", exc_info=True)
            raise runner._ToolError(
                "merge_download", "agent.merge_download_failed"
            ) from exc
        if not downloaded or not downloaded[0]:
            raise runner._ToolError("merge_download", "agent.merge_download_failed")
        total += len(downloaded[0])
        if total > MAX_TOTAL_BYTES:
            raise runner._ToolError("merge_too_big", "agent.merge_too_big")
        files.append((item["title"], downloaded[0]))
    data, pages = await asyncio.to_thread(_join_pdfs, files)
    sent = await ctx.renderer.send_document(
        turn.chat_id,
        data,
        f"{text('agent.merge_file_name', locale=turn.locale)}.pdf",
        caption=text("agent.merge_done", locale=turn.locale, pages=pages),
        reply_to=turn.reply_to,
    )
    if sent is None:
        raise runner._ToolError("merge_send", "agent.failed")
    return pages


async def _merge_texts(
    turn: runner.Turn, ctx: BotRuntimeContext, items: list[dict]
) -> None:
    parts = []
    for item in items:
        row = await models.Message.find_one({
            "user_id": turn.usso_uid,
            "platform": turn.platform,
            "platform_chat_id": str(turn.chat_id),
            "platform_message_id": item["ref"],
            "role": "assistant",
        })
        artifact = (
            await models.Artifact.get(PydanticObjectId(row.artifact_id))
            if row and row.artifact_id
            else None
        )
        if artifact is None or not artifact.content:
            raise runner._ToolError("merge_gone", "agent.merge_download_failed")
        parts.append(artifact.content.strip())
    combined = "\n\n---\n\n".join(parts)
    delivered = await deliver_md_result(
        ctx.renderer,
        chat_id=turn.chat_id,
        message_id=turn.reply_to,
        result=combined,
        content_type="text",
        user_id=turn.usso_uid,
        workspace_id=turn.workspace_id,
        locale=turn.locale,
        include_actions=True,
    )
    if not delivered or not delivered.message_id:
        raise runner._ToolError("merge_send", "agent.failed")
    await context.store_artifact_message(
        platform=turn.platform,
        platform_chat_id=str(turn.chat_id),
        platform_message_id=str(delivered.message_id),
        reply_to_platform_message_id=str(turn.reply_to or ""),
        user_id=turn.usso_uid,
        workspace_id=turn.workspace_id,
        source_type="text",
        artifact_content=combined,
        message_content=combined,
    )


async def run(
    turn: runner.Turn,
    ctx: BotRuntimeContext,
    event: CallbackEvent,
    items: list[dict],
) -> None:
    """Join the chosen items; a failure is told to the user and recorded."""
    started = time.monotonic()
    await runner._say(
        turn, ctx, text("agent.merging", locale=turn.locale, count=len(items))
    )
    kind = items[0]["kind"]
    pages = 0
    try:
        if kind == "file":
            pages = await _merge_files(turn, ctx, event, items)
        else:
            await _merge_texts(turn, ctx, items)
    except BrokenFileError as exc:
        await runner._record(turn.command_uid, status="failed", error="merge_broken")
        await runner._say(
            turn,
            ctx,
            text("agent.merge_broken", locale=turn.locale, name=str(exc)),
        )
        return
    except runner._ToolError as exc:
        await runner._record(turn.command_uid, status="failed", error=exc.code)
        await runner._say(turn, ctx, text(exc.text_key, locale=turn.locale))
        return
    except Exception as exc:
        logger.exception("agent.merge_failed kind=%s", kind)
        await runner._record(
            turn.command_uid, status="failed", error=type(exc).__name__
        )
        await runner._say(turn, ctx, text("agent.failed", locale=turn.locale))
        return
    elapsed = int((time.monotonic() - started) * 1000)
    logger.info(
        "agent.merge_done kind=%s items=%s pages=%s ms=%s",
        kind, len(items), pages, elapsed,
    )  # fmt: skip
    await runner._record(turn.command_uid, status="done", latency_ms=elapsed)
