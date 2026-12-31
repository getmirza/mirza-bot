"""User feedback loop: detect feedback intent and alert the admin at once."""

from __future__ import annotations

import logging
import re

from apps.bots.common import owner_text
from apps.bots.common.admin_notify import notify_admin_with_user_message
from apps.bots.common.events import MessageEvent
from apps.bots.common.renderer_registry import BotRenderer

logger = logging.getLogger(__name__)

FEEDBACK_ADMIN_TAG = "💬 فیدبک یا پیام کاربر دریافت شد"

# Persian keywords are matched as substrings (ZWNJ/ی-ک variants normalized);
# English ones on word boundaries to avoid false hits like «debug».
_FA_KEYWORDS = (
    "باگ",
    "ایراد",
    "خراب",
    # Not «نظرم»/«نظر من»: «به نظرم ...» is everyday chat and translation
    # input; it opened support case #1 on 2026-10-26 instead of a translation.
    "پیشنهاد",
    "پشتیبان",
    "ادمین",
    "کیفیتش بد",
    "کیفیت بد",
    "اشتباه",
    "کار نمیکنه",
    "کار نمی‌کنه",
    "کار نمی کنه",
    "کار نکرد",
    "شکایت",
    "انتقاد",
    "بازخورد",
    "فیدبک",
    "مشکل داره",
    "مشکل دارد",
    "ایرادی",
    "قابلیت جدید",
    "اضافه کنید",
    "اضافه بشه",
)
_EN_RE = re.compile(
    r"\b(bug|feedback|complaint|support|admin|suggestion|not working|doesn'?t work|broken|feature request)\b",
    re.IGNORECASE,
)
_ARABIC_TO_FA = str.maketrans({"ي": "ی", "ك": "ک"})
_MAX_FEEDBACK_LEN = 1500  # long pastes are content, not feedback


def _normalize(text: str) -> str:
    return " ".join(text.translate(_ARABIC_TO_FA).replace("‌", "‌").split())


# A message that asks for work is a request, whatever words its content has
# («ترجمه انگلیسی: نه مشکلی نداره بنظرم»).
_REQUEST_RE = re.compile(
    r"^\s*(ترجمه|ترجمش|translate|خلاصه|بنویس|توضیح بده|تصحیح|ویرایش|درست کن|"
    r"بازنویسی|معنی|summari[sz]e|rewrite|correct)",
    re.IGNORECASE,
)


def is_feedback_text(text: str | None) -> bool:
    """True when the message reads like feedback, a bug report or a support call."""
    value = _normalize((text or "").strip())
    if not value or value.startswith("/") or len(value) > _MAX_FEEDBACK_LEN:
        return False
    if _REQUEST_RE.match(value) or re.search(r"(ترجمه|translate)\s*(به\s*)?\S*\s*[:：]", value, re.IGNORECASE):
        return False
    if _EN_RE.search(value):
        return True
    squashed = value.replace("‌", "")
    return any(k.replace("‌", "") in squashed for k in _FA_KEYWORDS)


async def notify_admin_of_feedback(
    renderer: BotRenderer, event: MessageEvent, text_value: str
) -> bool:
    """Forward the user's message to admin with the feedback tag. Never raises."""
    try:
        from apps.ai.routes import _admin_chat_id_for_platform

        platform = str(getattr(event, "platform", None) or "telegram")
        admin_id = _admin_chat_id_for_platform(platform)
        if not admin_id:
            return False
        sender = getattr(event, "sender", None)
        username = getattr(sender, "username", None) if sender else None
        first_name = getattr(sender, "first_name", None) if sender else None
        lines = [
            FEEDBACK_ADMIN_TAG,
            owner_text.user_line(
                platform, username=username, name=first_name, chat_id=event.chat_id
            ),
            f"متن: {text_value[:500]}",
        ]
        delivered = await notify_admin_with_user_message(
            renderer,
            admin_id=admin_id,
            user_chat_id=event.chat_id,
            user_message_id=event.message_id,
            context_text="\n".join(lines),
            platform=platform,
        )
        return bool(delivered)
    except Exception:
        logger.exception("feedback: admin alert failed chat=%s", event.chat_id)
        return False
