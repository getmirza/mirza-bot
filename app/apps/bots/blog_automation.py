from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from apps.ai.clients import CompletionClient
from apps.bots.blog_image_prompt import generate_and_store_blog_image
from apps.bots.common import keyboards as kb
from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.handler_context import BotRuntimeContext
from server.config import Settings

logger = logging.getLogger(__name__)
TEHRAN = ZoneInfo("Asia/Tehran")
STATE_PATH = Path("sessions/blog_automation.json")
DAILY_TOPIC_PROMPT = (
    "برای وبلاگ فارسی میرزا یک موضوع به‌روز و کاربردی برای مقاله‌ی امروز انتخاب کن. "
    "موضوع باید برای مخاطب فنی اما عمومی قابل‌فهم باشد و به هوش مصنوعی، بهره‌وری "
    "یا ابزارهای دیجیتال مرتبط باشد."
)


def _admin_chat(chat_id: int | str) -> bool:
    configured = Settings.admin_chat_id
    return bool(configured and str(chat_id) == str(configured))


def _read_state() -> dict[str, object]:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _write_state(value: dict[str, object]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _parse_json(value: str) -> dict[str, object]:
    cleaned = value.strip().removeprefix("```").removesuffix("```").strip()
    if cleaned.startswith("json"):
        cleaned = cleaned[4:].strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("AI response must be an object")
    return parsed


def _blocks(value: object) -> list[dict[str, object]]:
    if isinstance(value, list) and all(isinstance(item, dict) for item in value):
        return [dict(item) for item in value]
    if isinstance(value, str) and value.strip():
        return [{"_type": "block", "style": "normal", "children": [{"_type": "span", "text": value.strip()}]}]
    raise ValueError("AI response has no article content")


def _safe_slug(value: object) -> str:
    raw = str(value or "").strip().lower()
    if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", raw):
        return raw[:120]
    return f"mirza-{datetime.now(TEHRAN):%Y%m%d}-{secrets.token_hex(3)}"


async def _draft(topic: str, *, full: bool) -> dict[str, object]:
    instruction = (
        "یک پیش‌نویس کامل و دقیق برای وبلاگ فارسی میرزا بنویس. "
        "مخاطب فنی اما عمومی است؛ ادعاهای بی‌منبع و متن تبلیغاتی توخالی ممنوع. "
        "ساختار را با تیترهای h2 و پاراگراف‌های روشن بساز."
        if full
        else "برای موضوع زیر یک پیشنهاد مقاله‌ی مشخص بساز؛ عنوان و خلاصه‌ی دقیق بده."
    )
    schema = (
        '{"title":"...","excerpt":"...","slug":"...","visual_metaphor":"...","content":['
        '{"_type":"block","style":"h2|normal","children":[{"_type":"span","text":"..."}]}]}'
        if full
        else '{"title":"...","excerpt":"...","slug":"..."}'
    )
    result = await CompletionClient.complete(
        [{"role": "user", "content": f"{instruction}\nموضوع: {topic}\nفقط JSON معتبر مطابق این الگو برگردان:\n{schema}"}],
        model=Settings.caption_classifier_model,
        audit_source="blog_automation",
    )
    return _parse_json(result)


async def _publish(article: dict[str, object]) -> str:
    token = Settings.blog_automation_token
    if not token or not Settings.blog_automation_url:
        raise RuntimeError("Blog automation endpoint is not configured")
    image_url = await generate_and_store_blog_image(
        title=str(article.get("title") or "مقاله‌ی جدید میرزا"),
        topic=str(article.get("topic") or article.get("title") or ""),
        excerpt=str(article.get("excerpt") or ""),
        visual_metaphor=str(article.get("visual_metaphor") or ""),
    )
    async with httpx.AsyncClient(timeout=90) as client:
        response = await client.post(
            Settings.blog_automation_url,
            headers={"Authorization": f"Bearer {token}"},
            json={
                "title": str(article.get("title") or "مقاله‌ی جدید میرزا"),
                "excerpt": str(article.get("excerpt") or ""),
                "slug": _safe_slug(article.get("slug")),
                "content": _blocks(article.get("content")),
                "featuredImageUrl": image_url,
            },
        )
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("url"), str):
        raise RuntimeError("Blog endpoint returned no article URL")
    return str(payload["url"])


async def handle_message(event: MessageEvent, ctx: BotRuntimeContext) -> bool:
    value = (event.text or "").strip()
    if not value.startswith("/blog-topic"):
        return False
    if not _admin_chat(event.chat_id):
        return True
    topic = value.removeprefix("/blog-topic").strip()
    if not topic:
        await ctx.renderer.send_text(event.chat_id, "ایده را بعد از /blog-topic بنویسید.")
        return True
    try:
        proposal = await _draft(topic, full=False)
        token = secrets.token_urlsafe(9)
        state = _read_state()
        state["proposal"] = {"token": token, "topic": topic, **proposal}
        _write_state(state)
        await ctx.renderer.send_inline_text(
            event.chat_id,
            f"<b>پیشنهاد مقاله‌ی امروز</b>\n\n<b>{proposal.get('title', 'بدون عنوان')}</b>\n{proposal.get('excerpt', '')}\n\nاگر تأیید کنید، متن کامل تولید و منتشر می‌شود.",
            kb.InlineKeyboard(rows=[
                [kb.InlineButton("✅ تأیید و انتشار", callback_data=f"blog:approve:{token}")],
                [kb.InlineButton("❌ رد کردن", callback_data=f"blog:reject:{token}")],
            ]),
            reply_to=event.message_id,
        )
    except Exception:
        logger.exception("Failed to create blog proposal")
        await ctx.renderer.send_text(event.chat_id, "ساخت پیشنهاد مقاله ناموفق بود؛ لاگ بات را بررسی می‌کنم.")
    return True


async def handle_callback(event: CallbackEvent, ctx: BotRuntimeContext) -> bool:
    data = event.data or ""
    if not data.startswith("blog:"):
        return False
    if not _admin_chat(event.chat_id):
        return True
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    token = parts[2] if len(parts) > 2 else ""
    if action == "suggest":
        await ctx.renderer.send_text(event.chat_id, "موضوع را همین‌جا با این قالب بفرستید:\n/blog-topic مقایسه‌ی ابزارهای فارسی OCR")
        return True
    state = _read_state()
    proposal = state.get("proposal")
    if not isinstance(proposal, dict) or proposal.get("token") != token:
        await ctx.renderer.send_text(event.chat_id, "این پیشنهاد منقضی شده است؛ ایده‌ی تازه بفرستید.")
        return True
    if action == "reject":
        state.pop("proposal", None)
        _write_state(state)
        await ctx.renderer.edit_message(event.chat_id, event.message_id, "پیشنهاد رد شد. برای مقاله‌ی بعدی ایده‌ی تازه بفرستید.")
        return True
    if action != "approve":
        return True
    await ctx.renderer.edit_message(event.chat_id, event.message_id, "در حال نوشتن و انتشار مقاله هستم…")
    try:
        article = await _draft(str(proposal.get("topic") or proposal.get("title") or ""), full=True)
        url = await _publish(article)
        state.pop("proposal", None)
        _write_state(state)
        await ctx.renderer.send_text(event.chat_id, f"✅ مقاله منتشر شد:\n{url}")
    except Exception:
        logger.exception("Failed to publish approved blog article")
        await ctx.renderer.send_text(event.chat_id, "انتشار مقاله ناموفق بود؛ پیشنهاد را نگه داشتم تا دوباره تلاش کنیم.")
    return True


async def _daily_loop(renderer: object) -> None:
    while True:
        now = datetime.now(TEHRAN)
        target = now.replace(hour=8, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep(max(1.0, (target - now).total_seconds()))
        today = datetime.now(TEHRAN).date().isoformat()
        state = _read_state()
        if state.get("last_prompt_date") == today or not Settings.admin_chat_id:
            continue
        try:
            proposal = await _draft(DAILY_TOPIC_PROMPT, full=False)
            token = secrets.token_urlsafe(9)
            topic = str(proposal.get("title") or DAILY_TOPIC_PROMPT)
            state["proposal"] = {"token": token, "topic": topic, **proposal}
            state["last_prompt_date"] = today
            _write_state(state)
            await renderer.send_inline_text(
                int(Settings.admin_chat_id),
                f"<b>پیشنهاد مقاله‌ی امروز</b>\n\n<b>{proposal.get('title', 'بدون عنوان')}</b>\n{proposal.get('excerpt', '')}\n\nاگر تأیید کنید، متن کامل تولید و منتشر می‌شود.",
                kb.InlineKeyboard(rows=[
                    [kb.InlineButton("✅ تأیید و انتشار", callback_data=f"blog:approve:{token}")],
                    [kb.InlineButton("❌ رد کردن", callback_data=f"blog:reject:{token}")],
                ]),
            )
        except Exception:
            logger.exception("Failed to create daily blog proposal")
            await renderer.send_text(
                int(Settings.admin_chat_id),
                "ساخت پیشنهاد مقاله‌ی امروز ناموفق بود؛ دوباره تلاش می‌کنم.",
            )


def start(renderer: object) -> asyncio.Task[None] | None:
    if not Settings.blog_automation_token or not Settings.blog_automation_url:
        logger.warning("Blog automation disabled: endpoint/token missing")
        return None
    logger.info("Blog daily hook scheduled for 08:00 Asia/Tehran")
    task = asyncio.create_task(_daily_loop(renderer), name="blog-daily-hook")
    return task
