"""
Connect a second messenger to an existing Mirza account with a one-time code.

The owner of an account asks for a code in one bot and opens the other bot
with it. The other bot asks for an explicit confirmation and then attaches
that messenger id to the same USSO account. A messenger that already has an
account is never moved: merging two accounts is a different job.
"""

from __future__ import annotations

import html
import json
import logging
import re
import secrets
from contextlib import suppress

from apps.accounts.clients import usso_accounts_client
from apps.accounts.handlers import (
    invalidate_usso_user_cache,
    usso_identifier_type_for_platform,
)
from apps.bots.common import keyboards as kb
from apps.bots.common import models
from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.onboarding import detect_locale, get_bot_user
from server.config import Settings
from server.db import get_redis, redis_text
from utils.i18n import text

logger = logging.getLogger(__name__)

CODE_TTL_SECONDS = 600
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 3600

_CODE_KEY = "acctlink:code:{}"
_OWNER_KEY = "acctlink:owner:{}"
_PENDING_KEY = "acctlink:pending:{}:{}"
_FAILURE_KEY = "acctlink:fail:{}:{}"

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_TYPED_RE = re.compile(r"^اتصال\s+((?:\d\s*){8})$")
_START_RE = re.compile(r"^/start\s+link_(\d{8})$")


def parse_code(text_value: str) -> str | None:
    """Return the code in a deep link or a typed «اتصال 12345678», else None."""
    value = text_value.strip().translate(_DIGITS)
    if match := _START_RE.match(value):
        return match.group(1)
    if match := _TYPED_RE.match(value):
        return "".join(match.group(1).split())
    return None


def other_platform(platform: str) -> str:
    """Name the messenger a user on *platform* can connect."""
    return "telegram" if platform == "bale" else "bale"


def bot_url(platform: str) -> str:
    """Public link of the Mirza bot on *platform*."""
    return Settings.bale_bot_url if platform == "bale" else Settings.telegram_bot_url


async def issue_code(uid: str, platform: str, *, chat_id: int | str, label: str) -> str:
    """Create a single-use code for *uid*; an earlier unused code stops working."""
    redis = get_redis()
    if redis is None:
        raise RuntimeError("Redis unavailable")
    previous = redis_text(await redis.getdel(_OWNER_KEY.format(uid)))
    if previous:
        await redis.delete(_CODE_KEY.format(previous))
    record = json.dumps({
        "uid": uid,
        "platform": platform,
        "chat_id": str(chat_id),
        "label": label,
    })
    for _ in range(10):
        code = f"{secrets.randbelow(10**8):08d}"
        if await redis.set(
            _CODE_KEY.format(code), record, nx=True, ex=CODE_TTL_SECONDS
        ):
            await redis.set(_OWNER_KEY.format(uid), code, ex=CODE_TTL_SECONDS)
            return code
    raise RuntimeError("could not allocate a link code")


async def peek_code(code: str) -> dict | None:
    """Read a live code without using it up."""
    redis = get_redis()
    if redis is None:
        return None
    raw = redis_text(await redis.get(_CODE_KEY.format(code)))
    return json.loads(raw) if raw else None


async def has_pending(platform: str, messenger_id: str) -> bool:
    """Say whether this messenger user has an unanswered connect question."""
    redis = get_redis()
    if redis is None:
        return False
    return bool(await redis.get(_PENDING_KEY.format(platform, messenger_id)))


async def _existing_account(platform: str, messenger_id: str) -> str:
    """Find the USSO uid this messenger user already has; empty when none."""
    bot_user = await get_bot_user(messenger_id)
    if bot_user is not None and bot_user.usso_user_id:
        return str(bot_user.usso_user_id)
    async with usso_accounts_client() as usso:
        user = await usso.get_user_by_identifier(
            usso_identifier_type_for_platform(platform), messenger_id
        )
    return str(user.uid) if user else ""


async def _record_failure(platform: str, messenger_id: str) -> None:
    redis = get_redis()
    if redis is None:
        return
    key = _FAILURE_KEY.format(platform, messenger_id)
    if await redis.incr(key) == 1:
        await redis.expire(key, FAILURE_WINDOW_SECONDS)


async def _too_many_failures(platform: str, messenger_id: str) -> bool:
    redis = get_redis()
    if redis is None:
        return False
    raw = redis_text(await redis.get(_FAILURE_KEY.format(platform, messenger_id)))
    return int(raw or 0) >= MAX_FAILURES


async def handle_message(event: MessageEvent, ctx: object, locale: str) -> bool:
    """Answer a message that carries a link code. True when it was one."""
    if event.chat_type != "private" or event.sender is None or event.file:
        return False
    code = parse_code(event.text or "")
    if code is None:
        return False
    platform, messenger_id = event.platform, str(event.sender.id)

    async def say(key: str) -> bool:
        await ctx.renderer.send_text(
            event.chat_id, text(f"messages.{key}", locale=locale)
        )
        return True

    if get_redis() is None:
        return await say("link_error")
    if await _too_many_failures(platform, messenger_id):
        return await say("link_too_many")
    record = await peek_code(code)
    if record is None:
        await _record_failure(platform, messenger_id)
        return await say("link_invalid")
    if record["platform"] == platform:
        return await say("link_same_messenger")
    try:
        existing = await _existing_account(platform, messenger_id)
    except Exception:
        logger.exception("account link: lookup failed")
        return await say("link_error")
    if existing:
        return await say(
            "link_already" if existing == record["uid"] else "link_has_account"
        )
    await get_redis().set(
        _PENDING_KEY.format(platform, messenger_id), code, ex=CODE_TTL_SECONDS
    )
    await ctx.renderer.send_inline_text(
        event.chat_id,
        text(
            "messages.link_confirm",
            locale=locale,
            messenger=text(f"messages.messenger_{record['platform']}", locale=locale),
            name=html.escape(record.get("label") or "—"),
        ),
        kb.link_confirm_keyboard(),
    )
    return True


async def _save_linked_bot_user(event: CallbackEvent, uid: str) -> None:
    messenger_id = str(event.sender.id)
    bot_user = await get_bot_user(messenger_id)
    if bot_user is None:
        language_code = event.metadata.get("language_code")
        bot_user = models.BotUser(
            user_id=uid,
            telegram_user_id=messenger_id if event.platform == "telegram" else "",
            platform_user_id=messenger_id,
            preferred_language=detect_locale(
                language_code if isinstance(language_code, str) else None
            ),
            platform=event.platform,
        )
    bot_user.usso_user_id = uid
    bot_user.usso_synced = True
    bot_user.linked_by_code = True
    if not bot_user.user_id or bot_user.user_id == messenger_id:
        bot_user.user_id = uid
    await bot_user.save()


async def _notify_source(record: dict, platform: str, locale: str) -> None:
    """Tell the account owner, in the bot that made the code, what happened."""
    from apps.bots.common.renderer_registry import find_platform_renderer

    found = find_platform_renderer(record["platform"])
    if found is None:
        logger.warning("account link: no renderer to notify %s", record["platform"])
        return
    with suppress(Exception):
        await found[1].send_text(
            record["chat_id"],
            text(
                "messages.link_notice",
                locale=locale,
                messenger=text(f"messages.messenger_{platform}", locale=locale),
            ),
        )


async def _confirm(event: CallbackEvent, ctx: object, locale: str) -> str:
    """Use the pending code. Returns the message key to answer with."""
    redis = get_redis()
    if redis is None:
        return "link_error"
    platform, messenger_id = event.platform, str(event.sender.id)
    code = redis_text(await redis.getdel(_PENDING_KEY.format(platform, messenger_id)))
    if not code:
        return "link_invalid"
    raw = redis_text(await redis.getdel(_CODE_KEY.format(code)))
    if not raw:
        return "link_invalid"
    record = json.loads(raw)
    uid = record["uid"]
    if record["platform"] == platform:
        return "link_same_messenger"
    identifier_type = usso_identifier_type_for_platform(platform)
    try:
        existing = await _existing_account(platform, messenger_id)
        if existing and existing != uid:
            return "link_has_account"
        async with usso_accounts_client() as usso:
            await usso.ensure_identifier(uid, identifier_type, messenger_id)
        await _save_linked_bot_user(event, uid)
        await invalidate_usso_user_cache({
            "identifier_type": identifier_type,
            "identifier": messenger_id,
        })
    except Exception:
        logger.exception("account link: attaching %s failed", identifier_type)
        return "link_error"
    logger.info("account link: %s connected to account %s", identifier_type, uid)
    await _notify_source(record, platform, locale)
    return "link_done"


async def _send_code(event: CallbackEvent, ctx: object, locale: str) -> None:
    from apps.bots.common.handler_context import require_verified_callback

    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return
    sender = event.sender
    label = " ".join(
        part
        for part in (
            getattr(sender, "first_name", None),
            f"@{sender.username}" if getattr(sender, "username", None) else None,
        )
        if part
    )
    target = other_platform(event.platform)
    try:
        code = await issue_code(
            verified[0], event.platform, chat_id=event.chat_id, label=label
        )
    except Exception:
        logger.exception("account link: issuing a code failed")
        await ctx.renderer.send_text(
            event.chat_id, text("messages.link_error", locale=locale)
        )
        return
    await ctx.renderer.send_inline_text(
        event.chat_id,
        text(
            "messages.link_code",
            locale=locale,
            messenger=text(f"messages.messenger_{target}", locale=locale),
            code=code,
        ),
        kb.link_open_keyboard(target, f"{bot_url(target)}?start=link_{code}"),
    )


async def handle_callback(event: CallbackEvent, ctx: object, locale: str) -> bool:
    """Handle the connect buttons. True when the callback was one of them."""
    data = event.data or ""
    if not data.startswith("acctlink:"):
        return False
    sender = event.sender
    if sender is None or str(event.chat_id) != str(sender.id):
        return True
    action = data.removeprefix("acctlink:")
    if action == "new":
        await _send_code(event, ctx, locale)
        return True
    if action == "no":
        redis = get_redis()
        if redis is not None:
            await redis.delete(_PENDING_KEY.format(event.platform, str(sender.id)))
        key = "link_cancelled"
    elif action == "yes":
        key = await _confirm(event, ctx, locale)
    else:
        return True
    extra = {"reply_keyboard": kb.main_menu_keyboard()} if key == "link_done" else {}
    await ctx.renderer.send_text(
        event.chat_id, text(f"messages.{key}", locale=locale), **extra
    )
    return True
