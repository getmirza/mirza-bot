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
from apps.bots.common.onboarding import adopt_account_preferences, detect_locale
from server.config import Settings
from server.db import get_redis, redis_text
from utils.i18n import text

logger = logging.getLogger(__name__)

CODE_TTL_SECONDS = 600
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 3600
# All users together: a flood of guesses from many accounts pauses the feature.
MAX_GLOBAL_ATTEMPTS = 300
GLOBAL_WINDOW_SECONDS = 600

_CODE_KEY = "acctlink:code:{}"
_OWNER_KEY = "acctlink:owner:{}"
_PENDING_KEY = "acctlink:pending:{}:{}"
_ATTEMPT_KEY = "acctlink:try:{}:{}"
_GLOBAL_ATTEMPT_KEY = "acctlink:try:all"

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
            # One atomic swap: two taps at once still leave a single live code.
            previous = redis_text(
                await redis.set(
                    _OWNER_KEY.format(uid), code, ex=CODE_TTL_SECONDS, get=True
                )
            )
            if previous and previous != code:
                await redis.delete(_CODE_KEY.format(previous))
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
    """Say whether this messenger user has an unanswered, still usable question."""
    redis = get_redis()
    if redis is None:
        return False
    key = _PENDING_KEY.format(platform, messenger_id)
    code = redis_text(await redis.get(key))
    if not code:
        return False
    if await peek_code(code) is None:
        await redis.delete(key)
        return False
    return True


async def _get_bot_user(platform: str, messenger_id: str) -> models.BotUser | None:
    """Find the local record on this platform only; ids repeat across messengers."""
    query: dict = {"platform": platform, "platform_user_id": messenger_id}
    if platform == "telegram":
        query = {
            "platform": platform,
            "$or": [
                {"platform_user_id": messenger_id},
                {"telegram_user_id": messenger_id},
            ],
        }
    return await models.BotUser.find_one(query)


async def _existing_account(platform: str, messenger_id: str) -> str:
    """Find the account this messenger user already has; empty when none."""
    bot_user = await _get_bot_user(platform, messenger_id)
    if bot_user is not None:
        if bot_user.usso_user_id:
            return str(bot_user.usso_user_id)
        if bot_user.phone_verified:
            # Signed up during a USSO outage: not synced yet, but theirs.
            return f"local:{messenger_id}"
    async with usso_accounts_client() as usso:
        user = await usso.get_user_by_identifier(
            usso_identifier_type_for_platform(platform), messenger_id
        )
    return str(user.uid) if user else ""


async def _count(key: str, window: int) -> int:
    redis = get_redis()
    count = await redis.incr(key)
    # On every count, only if unset: a lost first call cannot leave a
    # counter that never expires.
    await redis.expire(key, window, nx=True)
    return count


async def _attempt_allowed(platform: str, messenger_id: str) -> bool:
    """Count the attempt before the code is looked at, so a burst cannot pass."""
    mine = await _count(
        _ATTEMPT_KEY.format(platform, messenger_id), FAILURE_WINDOW_SECONDS
    )
    if mine > MAX_FAILURES:
        return False
    return (
        await _count(_GLOBAL_ATTEMPT_KEY, GLOBAL_WINDOW_SECONDS) <= MAX_GLOBAL_ATTEMPTS
    )


async def _check_request(
    code: str, platform: str, messenger_id: str
) -> tuple[str | None, dict | None]:
    """Decide whether this code may be offered here: (refusal key, code record)."""
    record = await peek_code(code)
    if record is None:
        return "link_invalid", None
    if record["platform"] == platform:
        return "link_same_messenger", None
    try:
        existing = await _existing_account(platform, messenger_id)
    except Exception:
        logger.exception("account link: lookup failed")
        return "link_error", None
    if not existing:
        return None, record
    return ("link_already" if existing == record["uid"] else "link_has_account"), None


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

    redis = get_redis()
    if redis is None:
        return await say("link_error")
    if not await _attempt_allowed(platform, messenger_id):
        return await say("link_too_many")
    # Pending first, before any slow call: a message arriving in parallel must
    # already see it and not sign up a second account.
    pending = _PENDING_KEY.format(platform, messenger_id)
    await redis.set(pending, code, ex=CODE_TTL_SECONDS)
    refusal, record = await _check_request(code, platform, messenger_id)
    if refusal:
        await redis.delete(pending)
        return await say(refusal)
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
    bot_user = await _get_bot_user(event.platform, messenger_id)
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
    await adopt_account_preferences(bot_user)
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


async def _confirm(event: CallbackEvent) -> tuple[str, dict | None]:
    """Use the pending code. Returns the answer's message key and the code record."""
    redis = get_redis()
    if redis is None:
        return "link_error", None
    platform, messenger_id = event.platform, str(event.sender.id)
    pending = _PENDING_KEY.format(platform, messenger_id)
    code = redis_text(await redis.get(pending))
    if not code:
        return "link_invalid", None
    # The pending key stays until the account is attached, so nothing signs
    # this user up in the meantime.
    try:
        raw = redis_text(await redis.getdel(_CODE_KEY.format(code)))
        if not raw:
            return "link_invalid", None
        record = json.loads(raw)
        uid = record["uid"]
        if record["platform"] == platform:
            return "link_same_messenger", None
        identifier_type = usso_identifier_type_for_platform(platform)
        try:
            existing = await _existing_account(platform, messenger_id)
            if existing and existing != uid:
                return "link_has_account", None
            async with usso_accounts_client() as usso:
                await usso.ensure_identifier(uid, identifier_type, messenger_id)
            await _save_linked_bot_user(event, uid)
            await invalidate_usso_user_cache({
                "identifier_type": identifier_type,
                "identifier": messenger_id,
            })
        except Exception:
            logger.exception("account link: attaching %s failed", identifier_type)
            return "link_error", None
        logger.info("account link: %s connected to account %s", identifier_type, uid)
        return "link_done", record
    finally:
        await redis.delete(pending)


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
        from apps.bots.common.handler_context import signup_lock

        async with signup_lock(event.platform, str(sender.id)):
            key, record = await _confirm(event)
        if record is not None:
            await _notify_source(record, event.platform, locale)
    else:
        return True
    extra = {"reply_keyboard": kb.main_menu_keyboard()} if key == "link_done" else {}
    await ctx.renderer.send_text(
        event.chat_id, text(f"messages.{key}", locale=locale), **extra
    )
    return True
