"""
First-run trial: a sample voice the user turns into text, then into a summary.

Source: owner's request 2026-12-17. 31 of 77 new users never sent anything, so
the bot lets them see a result before they have to find a file of their own.
The text and summary are prepared in the locale file: no model call, no cost,
no waiting. New users see the offer only while ``messages.trial.enabled`` is
"on"; ``/start try`` opens it for anyone, to check it before it is switched on.
"""

from __future__ import annotations

import logging

from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.events import CallbackEvent
from apps.bots.common.handler_context import BotRuntimeContext
from server.config import Settings
from utils.i18n import button, text

logger = logging.getLogger(__name__)

START_PAYLOAD = "try"
SAMPLE_SECONDS = 14
# A team invitee arrives to work in their team; the trial is not for them.
_WELCOMES_WITHOUT_TRIAL = frozenset({"messages.onboarding_team"})


def is_start_payload(text_value: str) -> bool:
    """Return True for ``/start try``."""
    return text_value.split()[1:] == [START_PAYLOAD]


def should_offer(is_new: bool, welcome_key: str) -> bool:
    """Return whether this welcome is followed by the trial."""
    return (
        is_new
        and welcome_key not in _WELCOMES_WITHOUT_TRIAL
        # A bare `on` in the YAML loads as True.
        and text("messages.trial.enabled").lower() in {"on", "true"}
    )


def _one_button(label_key: str, step: str) -> InlineKeyboard:
    return InlineKeyboard(
        rows=[[InlineButton(button(label_key), callback_data=f"trial:{step}")]]
    )


async def send_offer(
    ctx: BotRuntimeContext, chat_id: int | str, locale: str
) -> bool:
    """Send the sample voice and its button; return False if it was not shown."""
    if locale != "fa":  # the sample voice is Persian
        return False
    try:
        voice = (Settings.base_dir / "assets" / "trial" / "sample-fa.ogg").read_bytes()
        await ctx.renderer.send_voice(chat_id, voice, duration=SAMPLE_SECONDS)
        await ctx.renderer.send_inline_text(
            chat_id,
            text("messages.trial.invite").rstrip(),
            _one_button("trial_text", "text"),
        )
    except Exception:
        # The welcome is already out; a missing trial must not break signup.
        logger.warning("trial offer not sent to chat %s", chat_id, exc_info=True)
        return False
    return True


async def handle_callback(
    event: CallbackEvent, ctx: BotRuntimeContext, locale: str
) -> bool:
    """Handle ``trial:*``; return True when the callback was ours."""
    data = event.data or ""
    if data == "trial:text":
        await ctx.renderer.send_inline_text(
            event.chat_id,
            text("messages.trial.transcript").rstrip(),
            _one_button("trial_summary", "summary"),
        )
        return True
    if data == "trial:summary":
        await ctx.renderer.send_text(
            event.chat_id, text("messages.trial.summary").rstrip()
        )
        return True
    return False
