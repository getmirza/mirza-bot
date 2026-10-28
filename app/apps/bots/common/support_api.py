"""Support messages from signed-in app users (Mirza Qalam), sent to the admin chat (HTTP API)."""

from __future__ import annotations

import html
import logging
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from usso import APIHeaderConfig, AuthConfig, UserData
from usso.integrations.fastapi import USSOAuthentication

from apps.bots.common.release_notify import _admin_chat_id
from apps.bots.common.renderer_registry import get_renderer_for_platform
from server.config import Settings

logger = logging.getLogger(__name__)

SUPPORT_ADMIN_TAG = "🆘 پیام پشتیبانی از اپ"
MAX_PER_HOUR = 5
MIN_GAP_SECONDS = 20

_auth = USSOAuthentication(
    jwt_config=AuthConfig(
        jwks_url=f"{Settings.usso_base_url}/.well-known/jwks.json",
        api_key_header=APIHeaderConfig(
            header_name="x-api-key",
            verify_endpoint=f"{Settings.usso_base_url}/api/sso/v1/apikeys/verify",
        ),
    ),
    from_usso_base_url=Settings.usso_base_url,
    raise_exception=True,
)

router = APIRouter(prefix="/support", tags=["Support"])

_recent: dict[str, deque[float]] = defaultdict(deque)


class SupportMessage(BaseModel):
    """What the user wrote, plus app details that help answer it."""

    text: str = Field(min_length=1, max_length=2000)
    contact: str | None = Field(default=None, max_length=120)
    app: str | None = Field(default=None, max_length=60)
    app_version: str | None = Field(default=None, max_length=40)
    device: str | None = Field(default=None, max_length=120)


def _allow(uid: str, now: float) -> bool:
    """At most MAX_PER_HOUR messages per user, and not two within MIN_GAP_SECONDS."""
    sent = _recent[uid]
    while sent and now - sent[0] > 3600:
        sent.popleft()
    if len(sent) >= MAX_PER_HOUR or (sent and now - sent[-1] < MIN_GAP_SECONDS):
        return False
    sent.append(now)
    return True


def _format(msg: SupportMessage, user: UserData) -> str:
    def esc(value: object) -> str:
        return html.escape(str(value), quote=False)

    lines = [SUPPORT_ADMIN_TAG, f"user: {esc(user.uid)}"]
    for label, value in (
        ("contact", msg.contact),
        ("app", " ".join(v for v in (msg.app, msg.app_version) if v)),
        ("device", msg.device),
    ):
        if value:
            lines.append(f"{label}: {esc(value)}")
    lines.append("")
    lines.append(esc(msg.text.strip()))
    return "\n".join(lines)


@router.post("/message", status_code=202)
async def send_support_message(
    msg: SupportMessage, user: UserData = Depends(_auth)
) -> dict[str, str]:
    """
    Forward a signed-in user's message to the admin chat (Bale first, then Telegram).

    The recipient is fixed server-side, so the endpoint can only ever message the admin.
    """
    if not msg.text.strip():
        raise HTTPException(status_code=422, detail="Empty message")
    uid = str(user.uid)
    if not _allow(uid, time.monotonic()):
        raise HTTPException(status_code=429, detail="Too many support messages")
    text = _format(msg, user)
    for platform in ("bale", "telegram"):
        chat_id = _admin_chat_id(platform)
        renderer = get_renderer_for_platform(platform)
        inner = getattr(renderer, "_renderer", renderer)
        if (
            chat_id is None
            or renderer is None
            or getattr(inner, "platform", platform) != platform
        ):
            continue
        try:
            await renderer.send_text(chat_id, text)
        except Exception:
            logger.exception(
                "support: delivery failed platform=%s user=%s", platform, uid
            )
            continue
        logger.info(
            "support.message sent platform=%s user=%s chars=%d",
            platform,
            uid,
            len(msg.text),
        )
        return {"status": "sent"}
    _recent[uid].pop()  # not delivered: do not count it against the user
    raise HTTPException(status_code=503, detail="Support chat is not available")
