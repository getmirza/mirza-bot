"""
The agent core: private chats answered by the agent service (mirza-core/agent).

The bot stays the only part that holds Mirza's service key and the messenger.
For each message it hands the agent a grant: a signed, short-lived token that
names one user and one chat. The agent works through ``core_routes`` with that
grant, so it can only act for, charge and write to the user who just wrote.
When the agent cannot be reached the old path answers instead.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import time
import weakref
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass

import httpx

from apps.bots.agent import memory, runner, session
from apps.bots.common import context, models
from apps.bots.common.delivery import deliver_md_result
from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    event_user_id,
    is_command,
    require_verified_callback,
)
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.typing_keepalive import keep_typing
from server.config import Settings
from utils import prom
from utils.i18n import text
from utils.tracing import get_trace_id

logger = logging.getLogger(__name__)

# Jobs outlive the message that asked for them (a long video, a restart).
GRANT_SECONDS = 24 * 60 * 60
# The agent stops a turn after 90 seconds; before it, it may still be
# summarizing the last one (25 seconds).
TURN_TIMEOUT_SECONDS = 150.0
EXCERPT_CHARS = 1500
RECENT_LIMIT = 5
CALLBACK_PREFIX = "agc:"
TALK_PREFIX = f"{CALLBACK_PREFIX}talk:"
TALKS_SHOWN = 8
# A waiting message holds one of the few workers of the messenger, which serve
# everyone. More at once than this go to the old path, which does not wait.
MAX_IN_LINE = 3


@dataclass(frozen=True, slots=True)
class Grant:
    """What one token allows: this user, in this chat, until ``exp``."""

    user: str
    workspace: str
    platform: str
    chat: str
    bot: str
    locale: str
    turn: str
    exp: float


@dataclass(slots=True)
class Live:
    """A message being answered now: bot screens can be opened for it."""

    turn: runner.Turn
    ctx: BotRuntimeContext


# One process runs the bot, so running turns are kept in memory.
live: dict[str, Live] = {}
# Messages of one chat wait here for their turn, so waiting does not use up the
# time the agent has for an answer.
_queues: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
_in_line: Counter[str] = Counter()
TURNS = prom.REGISTRY.register(
    prom.Counter(
        "mirza_bot_agent_turns_total",
        "Messages for the agent, by what came of them; fallback is the old path.",
        {
            "platform": ("telegram", "bale"),
            "status": ("ok", "failed", "fallback", "line_full"),
        },
    )
)


def chat_queue(platform: str, chat_id: object) -> asyncio.Lock:
    """Return the lock that makes one chat's messages wait for each other."""
    return _queues.setdefault(f"{platform}:{chat_id}", asyncio.Lock())


@contextmanager
def _waiting(event: MessageEvent | CallbackEvent) -> Iterator[bool]:
    """Take a place in the chat's line for one worker; False when it is full."""
    line = f"{event.platform}:{event.chat_id}"
    if _in_line[line] >= MAX_IN_LINE:
        TURNS.inc(platform=event.platform, status="line_full")
        logger.warning("agent.core_line_full platform=%s", event.platform)
        yield False
        return
    _in_line[line] += 1
    try:
        yield True
    finally:
        _in_line[line] -= 1
        if not _in_line[line]:
            del _in_line[line]


def enabled_for(user_id: str | None) -> bool:
    """Return whether the agent core answers this user. ``*`` means all."""
    if not (Settings.agent_core_url and Settings.agent_core_key and user_id):
        return False
    users = {part.strip() for part in Settings.agent_core_users.split(",")}
    return bool(Settings.agent_grant_secret) and ("*" in users or user_id in users)


def sign(value: dict) -> str:
    """Return ``value`` as a token only this bot can make."""
    body = base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return f"{body}.{_mac(body)}"


def unsign(token: str) -> dict | None:
    """Return the value of a token this bot made, else None."""
    body, _, mac = token.partition(".")
    if not Settings.agent_grant_secret or not hmac.compare_digest(
        mac.encode(), _mac(body).encode()
    ):
        return None
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def _mac(body: str) -> str:
    secret = (Settings.agent_grant_secret or "").encode()
    return hmac.new(secret, body.encode(), hashlib.sha256).hexdigest()


def read_grant(token: str) -> Grant | None:
    """
    Return a valid grant, else None.

    Grants are made only for users of the agent and end after a day. They still
    count after a switch-off: work that is paid for then ends and arrives.
    """
    value = unsign(token)
    if value is None or value.get("t") != "grant" or value["exp"] < time.time():
        return None
    return Grant(**{k: v for k, v in value.items() if k != "t"})


def issue(
    *,
    user: str,
    workspace: str | None,
    platform: str,
    chat: object,
    bot: str,
    locale: str,
    turn: str = "",
) -> str:
    """Return a grant for one user and chat, good for a day."""
    grant = Grant(
        user=user,
        workspace=workspace or user,
        platform=platform,
        chat=str(chat),
        bot=bot,
        locale=locale,
        turn=turn,
        exp=time.time() + GRANT_SECONDS,
    )
    return sign({"t": "grant", **asdict(grant)})


def renew(token: str) -> tuple[Grant, str] | None:
    """
    Return an old grant and a fresh one with the same rights.

    For a standing order: it keeps the grant of the message that made it, which
    names the user and who pays, and only this bot can have signed it.
    """
    value = unsign(token)
    if value is None or value.get("t") != "grant" or not enabled_for(value["user"]):
        return None
    names = ("user", "workspace", "platform", "chat", "bot", "locale")
    fresh = issue(**{name: value[name] for name in names})
    grant = read_grant(fresh)
    return (grant, fresh) if grant else None


def is_own_document(artifact: models.Artifact) -> bool:
    """Return whether this is a file the user sent, kept by the bot."""
    return artifact.source_type == "document" and bool(artifact.mime_type)


async def shown_message(
    user_id: str, platform: str, chat_id: str, message_id: str
) -> dict[str, str] | None:
    """Return what a stored message of this user's chat shows, or None."""
    message = await context.get_message_by_platform_id(
        platform, chat_id, message_id, user_id=user_id
    )
    if message is None:
        return None
    artifact = await context.get_artifact_by_platform_message(
        platform, chat_id, message_id, user_id=user_id, workspace_id=None
    )
    # A message keeps its own text only when it differs from its artifact.
    value = message.content or (artifact.content if artifact else "")
    names = (artifact.base_name, artifact.original_name) if artifact else ()
    task_uid = str(((artifact and artifact.meta_data) or {}).get("task_uid") or "")
    # A file the bot read itself (Word, Excel, text): no engine task, so the
    # engine's library does not have it.
    own_file = artifact and is_own_document(artifact) and not task_uid
    first_line = (value.strip().splitlines() or [""])[0]
    return {
        "id": f"m{message_id}",
        "title": next((n for n in names if n), first_line)[:80],
        "text": value,
        "task_uid": task_uid,
        "file_id": f"doc-{artifact.uid}" if own_file else "",
    }


async def _replied(turn: runner.Turn, event: MessageEvent) -> dict | None:
    if event.reply_to is None:
        return None
    shown = await shown_message(
        turn.usso_uid,
        turn.platform,
        str(turn.chat_id),
        str(event.reply_to.message_id),
    )
    if shown is None:
        return {"id": "", "title": "", "text": "", "task_uid": ""}
    return {**shown, "text": shown["text"][:EXCERPT_CHARS]}


async def post(path: str, body: dict, wait: float) -> httpx.Response:
    """Call the agent service."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(wait, connect=5.0)) as client:
        return await client.post(
            f"{Settings.agent_core_url}{path}",
            json=body,
            headers={
                "authorization": f"Bearer {Settings.agent_core_key}",
                "x-trace-id": get_trace_id() or "",
            },
        )


async def try_handle(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    *,
    sentence: str,
    usso_uid: str,
    bot_user: models.BotUser | None,
    workspace_id: str | None,
    locale: str,
) -> bool:
    """Let the agent answer; False means the old path should."""
    if (
        not enabled_for(usso_uid)
        or event.chat_type != "private"
        or not sentence.strip()
    ):
        return False
    if is_command(sentence, "/new") or is_command(sentence, "/chats"):
        action = "new" if is_command(sentence, "/new") else "list"
        await _talks(event, ctx, usso_uid, workspace_id, locale, action)
        return True
    if sentence.startswith("/"):
        return False
    with _waiting(event) as placed:
        return placed and await _answer(
            event,
            ctx,
            sentence=sentence,
            usso_uid=usso_uid,
            bot_user=bot_user,
            workspace_id=workspace_id,
            locale=locale,
        )


async def _answer(
    event: MessageEvent,
    ctx: BotRuntimeContext,
    *,
    sentence: str,
    usso_uid: str,
    bot_user: models.BotUser | None,
    workspace_id: str | None,
    locale: str,
) -> bool:
    started = time.monotonic()
    command = models.AgentCommand(
        user_id=usso_uid,
        platform=event.platform,
        chat_id=str(event.chat_id),
        message_id=str(event.message_id),
        text=sentence,
        tool="core",
        trace_id=get_trace_id(),
    )
    await command.insert()
    turn = runner.Turn(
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
        event=event,
        sentence=sentence,
    )
    live[command.uid] = Live(turn, ctx)
    try:
        async with keep_typing(ctx.renderer, event.chat_id, bot_name=ctx.bot_name):
            async with chat_queue(event.platform, event.chat_id):
                result = await _ask(turn, event, ctx.bot_name, command.uid)
    finally:
        live.pop(command.uid, None)
    # Nothing was done for the user yet: the old path can answer, and it knows
    # how to offer coins or the free model.
    fallback = result["status"] != "ok" and not result.get("acted")
    status = "fallback" if fallback else result["status"]
    TURNS.inc(platform=event.platform, status=status)
    await runner._record(
        command.uid,
        status=status,
        error=result.get("reason"),
        args={"tools": result.get("tools") or []},
        latency_ms=int((time.monotonic() - started) * 1000),
    )
    if fallback:
        return False
    reply = result.get("text") or ""
    if result["status"] != "ok":
        no_credit = (result.get("reason") or "").endswith("_402")
        key = "agent.core_no_credit" if no_credit else "agent.core_failed"
        reply = text(key, locale=locale)
    if reply:
        await _deliver(event, ctx, turn, reply)
    return True


async def _ask(
    turn: runner.Turn, event: MessageEvent, bot_name: str, turn_id: str
) -> dict:
    try:
        body = await _body(turn, event, bot_name, turn_id)
    except Exception as exc:
        # Nothing was asked yet: the old path answers.
        logger.exception("agent.core_not_asked")
        return {"status": "failed", "reason": type(exc).__name__}
    return await ask_agent(body)


async def ask_agent(body: dict) -> dict:
    """Send one message to the agent; what comes back always has a ``status``."""
    try:
        response = await post("/turn", body, TURN_TIMEOUT_SECONDS)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or "status" not in result:
            raise ValueError("not a turn")  # ruff: ignore[raise-within-try]
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.HTTPStatusError) as exc:
        logger.warning("agent.core_unavailable reason=%s", type(exc).__name__)
        return {"status": "failed", "reason": type(exc).__name__}
    except (httpx.HTTPError, ValueError) as exc:
        # The agent may have started work: do not answer a second time.
        logger.warning("agent.core_lost reason=%s", type(exc).__name__)
        return {"status": "failed", "reason": type(exc).__name__, "acted": True}
    return result


async def _body(
    turn: runner.Turn, event: MessageEvent, bot_name: str, turn_id: str
) -> dict:
    recent = await session.recent_results(
        turn.usso_uid, turn.platform, turn.chat_id, limit=RECENT_LIMIT
    )
    return {
        "grant": issue(
            user=turn.usso_uid,
            workspace=turn.workspace_id,
            platform=turn.platform,
            chat=turn.chat_id,
            bot=bot_name,
            locale=turn.locale,
            turn=turn_id,
        ),
        "user_id": turn.usso_uid,
        "platform": turn.platform,
        "chat_id": str(turn.chat_id),
        "message_id": str(event.message_id),
        "text": turn.sentence,
        # Words of someone else: the agent learns nothing about the user from them.
        "forwarded": bool(event.metadata.get("forwarded")),
        "notes": [item.text for item in await memory.items(turn.usso_uid)],
        "reply": await _replied(turn, event),
        "recent": [
            {"id": f"m{c.message_id}", "title": c.title, "at": c.at.isoformat()}
            for c in recent
        ],
    }


async def _deliver(
    event: MessageEvent, ctx: BotRuntimeContext, turn: runner.Turn, reply: str
) -> None:
    delivery = await deliver_md_result(
        ctx.renderer,
        chat_id=event.chat_id,
        message_id=event.message_id,
        result=reply,
        content_type="chat",
        user_id=turn.usso_uid,
        workspace_id=turn.workspace_id,
        locale=turn.locale,
        include_actions=False,
    )
    if delivery.message_id and str(delivery.message_id) != str(event.message_id):
        await context.store_message(
            platform=event.platform,
            platform_chat_id=str(event.chat_id),
            platform_message_id=str(delivery.message_id),
            role="assistant",
            content=reply,
            user_id=turn.usso_uid,
            reply_to_platform_message_id=str(event.message_id),
        )


async def _talks(
    event: MessageEvent | CallbackEvent,
    ctx: BotRuntimeContext,
    user_id: str,
    workspace_id: str | None,
    locale: str,
    action: str,
    talk: str = "",
) -> None:
    with _waiting(event) as placed:
        if placed:
            await _show_talks(event, ctx, user_id, workspace_id, locale, action, talk)
            return
    await ctx.renderer.send_text(event.chat_id, text("agent.core_wait", locale=locale))


async def _show_talks(
    event: MessageEvent | CallbackEvent,
    ctx: BotRuntimeContext,
    user_id: str,
    workspace_id: str | None,
    locale: str,
    action: str,
    talk: str = "",
) -> None:
    """Start a talk, open an earlier one or list them, without the model."""
    body = {
        "grant": issue(
            user=user_id,
            workspace=workspace_id,
            platform=event.platform,
            chat=event.chat_id,
            bot=ctx.bot_name,
            locale=locale,
        ),
        "user_id": user_id,
        "platform": event.platform,
        "chat_id": str(event.chat_id),
        "action": action,
        "id": talk,
    }
    try:
        # After the messages that were sent before it.
        async with chat_queue(event.platform, event.chat_id):
            response = await post("/talks", body, TURN_TIMEOUT_SECONDS)
        response.raise_for_status()
        result = response.json()
        talks, done = result["talks"], result["ok"]
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning("agent.talks_failed reason=%s", type(exc).__name__)
        await ctx.renderer.send_text(
            event.chat_id, text("agent.core_failed", locale=locale)
        )
        return
    if action != "list":
        title = next((t["title"] for t in talks if t["id"] == talk), "")
        key = f"agent.talk_{action}" if done else "agent.talk_gone"
        await ctx.renderer.send_text(
            event.chat_id, text(key, locale=locale, title=html.escape(title))
        )
        return
    earlier = [t for t in talks if not t["open"] and t["id"]][:TALKS_SHOWN]
    rows = [
        [InlineButton(t["title"], callback_data=f"{TALK_PREFIX}{t['id']}")]
        for t in earlier
    ]
    new = text("agent.talk_new_button", locale=locale)
    rows.append([InlineButton(new, callback_data=f"{TALK_PREFIX}new")])
    key = "agent.talks" if earlier else "agent.talks_none"
    await ctx.renderer.send_inline_text(
        event.chat_id, text(key, locale=locale), InlineKeyboard(rows=rows)
    )


async def handle_callback(
    data: str, event: CallbackEvent, ctx: BotRuntimeContext, locale: str
) -> bool:
    """Handle a tap: ``agc:yes|no:<id>`` for a question, ``agc:talk:<id>|new``."""
    if not data.startswith(CALLBACK_PREFIX):
        return False
    verified = await require_verified_callback(event, ctx, locale)
    choice, _, question = data.removeprefix(CALLBACK_PREFIX).partition(":")
    if verified and data.startswith(TALK_PREFIX) and enabled_for(verified[0]):
        workspace = getattr(verified[1], "telegram_workspace_id", None)
        action = "new" if question == "new" else "open"
        await _talks(event, ctx, verified[0], workspace, locale, action, question)
        return True
    if not verified or choice not in ("yes", "no") or not enabled_for(verified[0]):
        return True
    body = {
        # The tap may come long after the message whose grant has run out.
        "grant": issue(
            user=verified[0],
            workspace=getattr(verified[1], "telegram_workspace_id", None),
            platform=event.platform,
            chat=event.chat_id,
            bot=ctx.bot_name,
            locale=locale,
        ),
        "user_id": verified[0],
        "platform": event.platform,
        "chat_id": str(event.chat_id),
        "id": question,
        "yes": choice == "yes",
    }
    try:
        response = await post("/answer", body, 30.0)
        response.raise_for_status()
        answer = response.json()["text"]
    except (httpx.HTTPError, ValueError, KeyError):
        logger.warning("agent.core_answer_failed", exc_info=True)
        # The question stays, so the user can tap again.
        await ctx.renderer.send_text(
            event.chat_id, text("agent.core_failed", locale=locale)
        )
        return True
    await ctx.renderer.edit_message(
        event.chat_id, event.message_id, text=html.escape(answer)
    )
    return True
