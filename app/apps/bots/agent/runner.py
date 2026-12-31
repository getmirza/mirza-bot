"""
The command path: sentence -> tool -> the same code a button runs.

``try_handle`` is called by the chat path for an allowed user. It returns True
when it took the message, False to let the normal chat answer. Every command
leaves an ``AgentCommand`` record (sentence, tool, arguments, target, rule,
outcome, time) so support can see why something happened.
"""

from __future__ import annotations

import html
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from apps.bots.agent import config, memory, planner, session, tools
from apps.bots.common import models, settings
from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.handler_context import BotRuntimeContext, event_user_id
from apps.bots.common.keyboard_guard import NOTES_ACTIONS
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from utils.clients import toolkit
from utils.i18n import text

logger = logging.getLogger(__name__)
_TEHRAN = ZoneInfo("Asia/Tehran")


@dataclass(slots=True)
class Turn:
    """Everything a tool needs, whether it started from a message or a tap."""

    platform: str
    chat_id: int | str
    reply_to: int | str | None
    sender: object | None
    metadata: dict
    usso_uid: str
    bot_user: object | None
    locale: str
    workspace_id: str | None
    platform_user_id: str | None
    command_uid: str | None = None
    event: MessageEvent | None = None
    sentence: str = ""


class _ToolError(Exception):
    """A tool could not do its job: what to record and what to tell the user."""

    def __init__(self, code: str, text_key: str) -> None:
        super().__init__(code)
        self.code = code
        self.text_key = text_key


def message_id_of(value: str) -> int | str:
    """Return a platform message id in the type the platform uses."""
    return int(value) if value.isdigit() else value


def _label(tool: tools.Tool, locale: str) -> str:
    label = text(f"agent.tool_{tool.name}", locale=locale)
    return tool.name if label.startswith("agent.tool_") else label


async def _record(uid: str | None, **fields: object) -> None:
    if not uid:
        return
    try:
        await models.AgentCommand.get_pymongo_collection().update_one(
            {"uid": uid}, {"$set": fields}
        )
    except Exception:
        logger.warning("agent.record_failed uid=%s", uid, exc_info=True)


async def try_handle(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    *,
    sentence: str,
    usso_uid: str,
    bot_user: object | None,
    workspace_id: str | None,
    locale: str,
) -> bool:
    """Run the sentence as a command; False means it is ordinary chat."""
    if not config.enabled_for(usso_uid):
        return False
    sentence = sentence.strip()
    if (
        not sentence
        or sentence.startswith("/")
        or len(sentence) > config.MAX_COMMAND_CHARS
    ):
        return False
    started = time.monotonic()
    command = models.AgentCommand(
        user_id=usso_uid,
        platform=event.platform,
        chat_id=str(event.chat_id),
        message_id=str(event.message_id),
        text=sentence,
    )
    await command.insert()
    turn = Turn(
        platform=event.platform,
        chat_id=event.chat_id,
        reply_to=event.message_id,
        sender=event.sender,
        metadata=event.metadata,
        usso_uid=usso_uid,
        bot_user=bot_user,
        locale=locale,
        workspace_id=workspace_id,
        platform_user_id=event_user_id(event),
        command_uid=command.uid,
        event=event,
        sentence=sentence,
    )
    reply = await session.replied_result(
        usso_uid,
        event.platform,
        event.chat_id,
        event.reply_to.message_id if event.reply_to else None,
    )
    private = event.chat_type == "private"
    resolution = session.resolve(
        reply,
        await session.recent_results(usso_uid, event.platform, event.chat_id),
        replied=event.reply_to is not None,
    )
    file_id, coming = None, False
    if private and event.reply_to is None:
        from apps.bots.agent import waiting

        coming = waiting.announces_a_file(sentence)
        if await waiting.cancel(turn, ctx):
            return True
        if not waiting.names_an_earlier_one(sentence):
            file_id = await waiting.file_in_progress(
                usso_uid, event.platform, ctx.bot_name, event.chat_id
            )
    if (
        resolution.rule in ("none", "stale")
        and not (file_id or coming)
        and not planner.may_apply_without_target(sentence)
    ):
        await _record(command.uid, status="skipped")
        return False
    # A user's notes belong to them alone: never read or shown in a group.
    notes = [item.text for item in await memory.items(usso_uid)] if private else []
    plan = await planner.plan(
        sentence,
        notes,
        resolution.rule != "none" or bool(file_id) or coming,
        user_id=usso_uid,
        workspace_id=workspace_id,
    )
    elapsed = int((time.monotonic() - started) * 1000)
    if plan.tool is None:
        await _record(command.uid, status="chat", latency_ms=elapsed)
        return False
    tool = tools.CATALOG[plan.tool]
    # Memory and library are one person's own: never read them out in a group.
    # A question under a replied message is about that message, not the library.
    if (tool.group in ("memory", "library") and not private) or (
        tool.group == "library" and event.reply_to is not None
    ):
        await _record(command.uid, status="chat", latency_ms=elapsed)
        return False
    args = plan.args or {}
    if private and event.reply_to is None and tool.name in waiting.TOOLS:
        # The order is about the file on its way, not about an older result.
        if file_id or coming or resolution.rule == "none":
            if not (file_id or coming):
                from apps.ai import delivery_ledger

                if await delivery_ledger.recent_failures(event.platform, event.chat_id):
                    # Their file did arrive and was stopped (no coins, …): the
                    # chat knows why; «send the file» would be wrong.
                    await _record(command.uid, status="chat", latency_ms=elapsed)
                    return False
            await _record(
                command.uid, tool=tool.name, args=args, target_rule="waiting",
                latency_ms=elapsed,
            )  # fmt: skip
            await waiting.keep(turn, ctx, tool, args, None if coming else file_id)
            return True
    if tool.needs_target and file_id and resolution.rule in ("none", "stale"):
        # Heavy work asks first, on a result the user can see.
        await _record(command.uid, tool=tool.name, status="still_working")
        await _say(turn, ctx, text("agent.still_working", locale=locale))
        return True
    await _record(
        command.uid, tool=tool.name, args=args, target_rule=resolution.rule,
        latency_ms=elapsed,
    )  # fmt: skip
    logger.info(
        "agent.command user=%s tool=%s rule=%s ms=%s",
        usso_uid, tool.name, resolution.rule, elapsed,
    )  # fmt: skip
    try:
        await _dispatch(turn, ctx, tool, args, resolution)
    except Exception as exc:
        # Nothing was sent for it: let the normal chat answer instead.
        logger.exception("agent.dispatch_failed tool=%s", tool.name)
        await _record(command.uid, status="failed", error=type(exc).__name__)
        return False
    return True


async def _dispatch(
    turn: Turn,
    ctx: BotRuntimeContext,
    tool: tools.Tool,
    args: dict[str, str],
    resolution: session.Resolution,
) -> None:
    if tool.name == "merge_files":
        from apps.bots.agent import merge

        await merge.ask(turn, ctx)
        return
    target: session.Candidate | None = None
    if tool.needs_target:
        if resolution.rule == "none":
            await _record(turn.command_uid, status="no_target")
            await ctx.renderer.send_text(
                turn.chat_id,
                text("agent.no_target", locale=turn.locale),
                reply_to=turn.reply_to,
            )
            return
        if resolution.rule in ("ambiguous", "stale"):
            await _ask(turn, ctx, "target", tool, args, options=resolution.options)
            return
        target = resolution.target
    if tool.confirm:
        await _ask(turn, ctx, "confirm", tool, args, target=target)
        return
    await run_tool(turn, ctx, tool, args, target)


def _pending_keyboard(pending: models.AgentPending, turn: Turn) -> InlineKeyboard:
    if pending.kind == "target":
        rows = [
            [
                InlineButton(
                    text(
                        "agent.pick_option",
                        locale=turn.locale,
                        title=html.escape(option["title"]),
                        time=_clock(option["at"]),
                    ),
                    callback_data=f"agt:pick:{pending.uid}:{index}",
                )
            ]
            for index, option in enumerate(pending.options or [])
        ]
    else:
        rows = [
            [
                InlineButton(
                    text("agent.yes", locale=turn.locale),
                    callback_data=f"agt:yes:{pending.uid}",
                ),
                InlineButton(
                    text("agent.no", locale=turn.locale),
                    callback_data=f"agt:no:{pending.uid}",
                ),
            ]
        ]
    return InlineKeyboard(rows=rows)


def _clock(iso: str) -> str:
    moment = datetime.fromisoformat(iso)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(_TEHRAN).strftime("%H:%M")


async def _ask(
    turn: Turn,
    ctx: BotRuntimeContext,
    kind: str,
    tool: tools.Tool,
    args: dict[str, str],
    *,
    options: tuple[session.Candidate, ...] = (),
    target: session.Candidate | None = None,
) -> None:
    pending = models.AgentPending(
        user_id=turn.usso_uid,
        platform=turn.platform,
        chat_id=str(turn.chat_id),
        message_id=str(turn.reply_to or ""),
        kind=kind,
        tool=tool.name,
        args=args,
        options=[
            {"message_id": o.message_id, "title": o.title, "at": o.at.isoformat()}
            for o in (options or ((target,) if target else ()))
        ],
        target_message_id=target.message_id if target else None,
        command_uid=turn.command_uid,
        expires_at=datetime.now(UTC) + timedelta(seconds=config.PENDING_TTL_SECONDS),
    )
    await pending.insert()
    await _record(turn.command_uid, status="asked" if kind == "target" else "confirm")
    if kind == "target":
        question = text("agent.ask_target", locale=turn.locale)
    elif target is not None:
        question = text(
            "agent.confirm",
            locale=turn.locale,
            tool=_label(tool, turn.locale),
            title=html.escape(target.title),
        )
    else:
        question = text(
            "agent.confirm_no_target",
            locale=turn.locale,
            tool=_label(tool, turn.locale),
        )
    await ctx.renderer.send_inline_text(
        turn.chat_id, question, _pending_keyboard(pending, turn), reply_to=turn.reply_to
    )


async def run_tool(
    turn: Turn,
    ctx: BotRuntimeContext,
    tool: tools.Tool,
    args: dict[str, str],
    target: session.Candidate | None,
) -> None:
    """Run one allowed tool; a failure is told to the user and recorded."""
    started = time.monotonic()
    try:
        await _execute(turn, ctx, tool, args, target)
    except _ToolError as exc:
        await _record(turn.command_uid, status="failed", error=exc.code)
        await _say(turn, ctx, text(exc.text_key, locale=turn.locale))
        return
    except Exception as exc:
        logger.exception("agent.tool_failed tool=%s", tool.name)
        await _record(turn.command_uid, status="failed", error=type(exc).__name__)
        await ctx.renderer.send_text(
            turn.chat_id,
            text("agent.failed", locale=turn.locale),
            reply_to=turn.reply_to,
        )
        return
    await _record(
        turn.command_uid,
        status="done",
        target_message_id=target.message_id if target else None,
        latency_ms=int((time.monotonic() - started) * 1000),
    )


async def _execute(
    turn: Turn,
    ctx: BotRuntimeContext,
    tool: tools.Tool,
    args: dict[str, str],
    target: session.Candidate | None,
) -> None:
    if tool.button is not None:
        if target is None:
            raise ValueError("button tool without a target")
        await ctx.renderer.send_text(
            turn.chat_id,
            text(
                "agent.working_on",
                locale=turn.locale,
                tool=_label(tool, turn.locale),
                title=html.escape(target.title),
            ),
            reply_to=turn.reply_to,
        )
        from apps.bots.common.callbacks.dispatcher import handle_callback_event

        await handle_callback_event(
            CallbackEvent(
                platform=turn.platform,
                chat_id=turn.chat_id,
                message_id=message_id_of(target.message_id),
                data=tool.button(args, target.message_id),
                sender=turn.sender,
                metadata=turn.metadata,
            ),
            ctx,
        )
        return
    if tool.name in tools.MENU_TOOLS:
        if turn.event is None:
            raise ValueError("menu tool outside a message")
        from apps.bots.common.handlers.menu import handle_menu_action

        await handle_menu_action(
            tools.MENU_TOOLS[tool.name],
            turn.event,
            ctx,
            turn.locale,
            turn.usso_uid,
            turn.bot_user,
        )
        return
    if tool.name == "ask_files":
        await _ask_files(turn, ctx)
        return
    await _direct(turn, ctx, tool, args)


async def _say(turn: Turn, ctx: BotRuntimeContext, value: str) -> None:
    await ctx.renderer.send_text(turn.chat_id, value, reply_to=turn.reply_to)


# Which actions make each kind. The file name is no guide: a result made from
# a voice message carries no «جزوه» prefix.
_KIND_ACTIONS = {
    "notes": NOTES_ACTIONS,
    "summaries": frozenset({"summarize"}),
    "all": None,
}


async def _convert_all(turn: Turn, ctx: BotRuntimeContext, kind: str) -> None:
    """Press the PDF button on each recent result of one kind, oldest first."""
    rows = await session.recent_results(
        turn.usso_uid,
        turn.platform,
        turn.chat_id,
        limit=config.BATCH_MAX_RESULTS,
        actions=_KIND_ACTIONS[kind],
        within_seconds=config.BATCH_WINDOW_SECONDS,
    )
    if not rows:
        await _say(turn, ctx, text("agent.no_target", locale=turn.locale))
        return
    await _say(turn, ctx, text("agent.converting_all", locale=turn.locale,
                               count=len(rows)))  # fmt: skip
    from apps.bots.common.callbacks.dispatcher import handle_callback_event

    for row in reversed(rows):
        await handle_callback_event(
            CallbackEvent(
                platform=turn.platform,
                chat_id=turn.chat_id,
                message_id=message_id_of(row.message_id),
                data="convert:pdf",
                sender=turn.sender,
                metadata=turn.metadata,
            ),
            ctx,
        )


async def _ask_files(turn: Turn, ctx: BotRuntimeContext) -> None:
    """Answer from the user's library, naming the files the answer came from."""
    locale = turn.locale
    await _say(turn, ctx, text("agent.searching_files", locale=locale))
    try:
        result = await toolkit.ask_library(
            turn.sentence,
            user_id=turn.usso_uid,
            workspace_id=turn.workspace_id or turn.usso_uid,
        )
    except toolkit.ToolkitRequestError as exc:
        logger.warning("agent.ask_files_failed code=%s", exc.error_code)
        key = "no_coins" if exc.error_code == "insufficient_quota" else "files_failed"
        raise _ToolError(exc.error_code, f"agent.{key}") from exc
    logger.info(
        "agent.ask_files found=%s files=%s", result["found"], result["files_used"]
    )
    if not result["found"]:
        await _say(turn, ctx, text("agent.files_none", locale=locale))
        return
    reply = html.escape(result["answer"])
    titles = dict.fromkeys(c["title"] for c in result["citations"] if c["title"])
    if titles:
        sources = "\n".join(f"• {html.escape(title)}" for title in titles)
        reply = f"{reply}\n\n{text('agent.files_sources', locale=locale)}\n{sources}"
    await _say(turn, ctx, reply)


async def _direct(
    turn: Turn, ctx: BotRuntimeContext, tool: tools.Tool, args: dict[str, str]
) -> None:
    locale = turn.locale
    if tool.name == "set_language" and turn.platform_user_id:
        await settings.set_preferred_language(turn.platform_user_id, args["language"])
        name = next(
            (i["label"] for i in settings.LANGUAGES if i["code"] == args["language"]),
            args["language"],
        )
        await _say(
            turn, ctx, text("agent.lang_set", locale=args["language"], language=name)
        )
    elif tool.name == "set_stt_engine" and turn.platform_user_id:
        await settings.set_preferred_stt_engine(turn.platform_user_id, args["engine"])
        await _say(turn, ctx, text("agent.stt_set", locale=locale))
    elif tool.name == "convert_all_pdf":
        await _convert_all(turn, ctx, args["kind"])
    elif tool.name == "remember":
        stored = await memory.add(
            turn.usso_uid,
            args["memory"],
            workspace_id=turn.workspace_id,
            source_message_id=str(turn.reply_to or ""),
        )
        if stored:
            await _say(
                turn,
                ctx,
                text("agent.remembered", locale=locale, memory=html.escape(stored)),
            )
    elif tool.name == "show_memory":
        rows = await memory.items(turn.usso_uid)
        if not rows:
            await _say(turn, ctx, text("agent.memory_empty", locale=locale))
        else:
            lines = "\n".join(
                f"{i}. {html.escape(row.text)}" for i, row in enumerate(rows, 1)
            )
            await _say(
                turn, ctx, f"{text('agent.memory_list', locale=locale)}\n{lines}"
            )
    elif tool.name == "forget":
        digits = "".join(ch for ch in args["number"] if ch.isdigit())
        removed = await memory.forget(turn.usso_uid, int(digits)) if digits else None
        key = "agent.forgot_one" if removed else "agent.forgot_none"
        await _say(
            turn, ctx, text(key, locale=locale, memory=html.escape(removed or ""))
        )
    elif tool.name == "forget_all":
        await memory.forget_all(turn.usso_uid)
        await _say(turn, ctx, text("agent.forgot_all", locale=locale))
    else:
        raise ValueError(f"no executor for tool {tool.name}")
