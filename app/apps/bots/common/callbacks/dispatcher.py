"""Dispatch inline keyboard callbacks to focused handlers."""

from __future__ import annotations

import re

from apps.bots.common import actions, settings
from apps.bots.common.audio_export import handle_audio_callback
from apps.bots.common.callbacks.billing import handle_billing_callback
from apps.bots.common.callbacks.chat import handle_action_callback, handle_chat_callback
from apps.bots.common.callbacks.convert import handle_convert_callback
from apps.ai.free_offer import handle_free_offer_callback
from apps.bots.common.callbacks.free_choice import handle_free_choice_callback
from apps.bots.common.callbacks.notes import handle_notes_callback
from apps.bots.common.callbacks.prefs import handle_settings_callback
from apps.bots.common.callbacks.team import handle_team_callback
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import (
    BotRuntimeContext,
    _reject_bot_sender,
    event_user_id,
    require_verified_callback,
)
from apps.bots.common.highlight_clip import handle_clip_callback
from apps.bots.common.listen import handle_listen_callback
from apps.bots.common.subtitle_export import handle_subtitle_callback
from apps.bots.common.typing_keepalive import keep_typing
from utils.i18n import text


async def _lookup_user_id(
    data: str,
    event: CallbackEvent,
    ctx: BotRuntimeContext,
    locale: str,
    platform_user_id: str | None,
) -> tuple[bool, str | None]:
    """Resolve USSO uid for Convert/action. False means stop handling."""
    if not data.startswith(("convert:", "action:")):
        return True, platform_user_id
    verified = await require_verified_callback(event, ctx, locale)
    if not verified:
        return False, None
    return True, verified[0]


async def handle_callback_event(event: CallbackEvent, ctx: BotRuntimeContext) -> None:
    """Bind this callback's topic without changing shared renderer state."""
    from apps.bots.common.conversation import topic_scope

    with topic_scope(event.chat_id, event.metadata.get("message_thread_id")):
        await _handle_callback_event(event, ctx)


async def _handle_callback_event(
    event: CallbackEvent,
    ctx: BotRuntimeContext,
) -> None:
    """Handle inline keyboard callback queries."""
    from apps.ai import request_events

    action = (event.data or "").split(":", 1)[0].lower()[:40] or "unknown"
    request_events.emit(
        f"button.{re.sub(r'[^a-z0-9_]', '_', action)}",
        refs=[
            request_events.msg_ref(
                event.platform, ctx.bot_name, event.chat_id, event.message_id
            ),
            f"chat:{event.platform}:{event.chat_id}",
        ],
    )
    platform_user_id = event_user_id(event)
    locale = "fa"
    if platform_user_id:
        locale = await settings.get_user_locale(platform_user_id)
    if await _reject_bot_sender(event, ctx, locale):
        return

    if (event.data or "").startswith("summary_vote:"):
        from apps.bots.common.summary_votes import handle_vote

        await handle_vote(event, ctx, locale)
        return

    async with keep_typing(
        ctx.renderer, event.chat_id, bot_name=ctx.bot_name
    ):
        if event.callback_id:
            await ctx.renderer.answer_callback(
                event.callback_id,
                actions.processing_text_for_callback(event.data, locale),
                raw_event=event.raw,
            )

        data = event.data or ""
        if re.fullmatch(r"media_ok:(go|cancel):[a-f0-9]{32}", data):
            from apps.bots.common.processing_confirmation import handle

            await handle(event, ctx, locale)
            return
        from apps.bots.common import account_link, support, trace_view, trial
        from apps.bots.common.feedback_cases import handle_status_callback

        if (
            await trial.handle_callback(event, ctx, locale)
            or await support.handle_callback(event, ctx, locale)
            or await account_link.handle_callback(event, ctx, locale)
            or await handle_status_callback(event, ctx)
            or await trace_view.handle_callback(event, ctx)
        ):
            return
        from apps.ai.replay import handle_replay_callback
        from apps.bots.blog_automation import handle_callback as handle_blog_callback

        from apps.ai import first_pages

        if await first_pages.handle_callback(event, ctx, locale):
            return

        if await handle_blog_callback(event, ctx) or await handle_replay_callback(
            event, ctx
        ):
            return
        if data.startswith("action:") and data.split(":", 1)[1] in actions.RETIRED_ACTIONS:
            # A removed button under an old result: answer, ask for nothing.
            await ctx.renderer.send_text(
                event.chat_id,
                text("messages.option_removed", locale=locale),
                reply_to=event.message_id,
            )
            return
        ok, lookup_user_id = await _lookup_user_id(
            data, event, ctx, locale, platform_user_id
        )
        if not ok:
            return

        if data.startswith("agc:"):
            from apps.bots.agent.core import handle_callback as handle_core_callback

            await handle_core_callback(data, event, ctx, locale)
            return
        if data.startswith("agt:"):
            from apps.bots.agent.callbacks import handle_agent_callback

            if await handle_agent_callback(data, event, ctx, locale):
                return
        if await handle_settings_callback(data, event, ctx, locale, platform_user_id):
            return
        if await handle_team_callback(data, event, ctx, locale):
            return
        if await handle_free_choice_callback(data, event, ctx, locale):
            return
        if await handle_free_offer_callback(data, event, ctx, locale):
            return
        if await handle_billing_callback(data, event, ctx, locale):
            return
        if await handle_notes_callback(data, event, ctx, locale):
            return
        if await handle_convert_callback(data, event, ctx, locale, lookup_user_id):
            return
        if await handle_audio_callback(data, event, ctx, locale):
            return
        if await handle_clip_callback(data, event, ctx, locale):
            return
        if await handle_listen_callback(data, event, ctx, locale):
            return
        if await handle_subtitle_callback(data, event, ctx, locale):
            return
        if await handle_chat_callback(data, event, ctx, locale):
            return
        if await handle_action_callback(data, event, ctx, locale, lookup_user_id):
            return
