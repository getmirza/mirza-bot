"""
Two-way support channel: user -> case -> owner's admin chat -> reply -> user.

Fake renderers record every send and, like the real Telegram/Bale send
paths, mark the active inbox update before a user-visible send. All state
lives in Mongo, so a "restart" is just new renderer/context objects.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common import feedback_cases, renderer_registry, support
from apps.bots.common.events import (
    CallbackEvent,
    FileRef,
    MessageEvent,
    MessageRef,
    Sender,
)
from apps.bots.common.models import FeedbackCase, SupportMessage, SupportPending
from apps.bots.runtime.inbox import note_side_effect
from server.config import Settings
from utils.i18n import button

TG_BOT = "mirzabot"
BALE_BOT = "mirzabale"
TG_ADMIN = 999
BALE_ADMIN = 888
TG_USER = 4242
BALE_USER = 5151

RECEIVED_1 = "پیامت با شمارهٔ 1 به تیم پشتیبانی رسید. جواب رو همین‌جا می‌گیری."
ANSWER_PREFIX = "پاسخ پشتیبانی میرزا — پرونده 1:"


class FakeRenderer:
    """Records sends; returns objects with increasing ``id``s."""

    def __init__(self, platform: str, start: int = 1000) -> None:
        self.platform = platform
        self.sent: list[tuple] = []
        self._next = start
        self.fail_text_to: set[str] = set()
        self.inline_reply: dict[int, str | None] = {}

    def _msg(self) -> SimpleNamespace:
        self._next += 1
        return SimpleNamespace(id=self._next, message_id=self._next)

    async def send_text(self, chat_id, text_value, reply_to=None, reply_keyboard=None):
        await note_side_effect("reply")
        if str(chat_id) in self.fail_text_to:
            raise RuntimeError("blocked by user")
        msg = self._msg()
        self.sent.append(("text", str(chat_id), text_value, reply_to, msg.id))
        return msg

    async def send_inline_text(
        self, chat_id, text_value, inline_keyboard, reply_to=None
    ):
        await note_side_effect("reply")
        if str(chat_id) in self.fail_text_to:
            raise RuntimeError("blocked by user")
        msg = self._msg()
        self.inline_reply[msg.id] = None if reply_to is None else str(reply_to)
        self.sent.append(("inline", str(chat_id), text_value, inline_keyboard, msg.id))
        return msg

    async def edit_message(self, chat_id, message_id, text=None, inline_keyboard=None):
        self.sent.append(("edit", str(chat_id), text, inline_keyboard, message_id))

    async def forward_message(self, from_chat_id, message_id, to_chat_id):
        await note_side_effect("reply")
        msg = self._msg()
        self.sent.append((
            "forward",
            str(to_chat_id),
            (str(from_chat_id), str(message_id)),
            msg.id,
        ))
        return msg

    async def send_document(
        self,
        chat_id,
        file_data,
        file_name,
        caption=None,
        reply_to=None,
        inline_keyboard=None,
    ):
        await note_side_effect("reply")
        msg = self._msg()
        self.sent.append(("document", str(chat_id), file_name, reply_to, msg.id))
        return msg

    async def download_attached_file(self, event):
        return b"OggS-bytes", event.file.file_name

    def to(self, chat_id) -> list[tuple]:
        return [s for s in self.sent if s[1] == str(chat_id)]


class FakeTelegram(FakeRenderer):
    async def copy_message(
        self, from_chat_id, message_id, to_chat_id, reply_to=None, caption=None
    ):
        await note_side_effect("reply")
        msg = self._msg()
        self.sent.append((
            "copy",
            str(to_chat_id),
            (str(from_chat_id), str(message_id)),
            reply_to,
            msg.id,
        ))
        return msg


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(Settings, "admin_chat_id", str(TG_ADMIN))
    monkeypatch.setattr(Settings, "bale_admin_chat_id", str(BALE_ADMIN))
    monkeypatch.setattr(Settings, "support_admin_platform", "telegram")
    tg = FakeTelegram("telegram", 1000)
    bale = FakeRenderer("bale", 5000)
    monkeypatch.setattr(renderer_registry, "_renderers", {TG_BOT: tg, BALE_BOT: bale})
    return SimpleNamespace(
        tg=tg,
        bale=bale,
        tg_ctx=SimpleNamespace(bot_name=TG_BOT, platform="telegram", renderer=tg),
        bale_ctx=SimpleNamespace(bot_name=BALE_BOT, platform="bale", renderer=bale),
    )


def user_msg(
    mid: int,
    text: str | None = None,
    *,
    platform: str = "telegram",
    chat: int = TG_USER,
    content_type: str = "text",
    file: FileRef | None = None,
    reply_to: int | None = None,
) -> MessageEvent:
    return MessageEvent(
        platform=platform,
        chat_id=chat,
        chat_type="private",
        message_id=mid,
        text=text,
        content_type=content_type,
        file=file,
        sender=Sender(id=chat, username="ali", first_name="Ali"),
        reply_to=MessageRef(message_id=reply_to) if reply_to else None,
    )


def admin_msg(
    mid: int,
    text: str | None,
    reply_to: int | None,
    *,
    chat: int = TG_ADMIN,
    file: FileRef | None = None,
    content_type: str = "text",
) -> MessageEvent:
    return MessageEvent(
        platform="telegram",
        chat_id=chat,
        chat_type="private",
        message_id=mid,
        text=text,
        content_type=content_type,
        file=file,
        sender=Sender(id=chat, username="owner"),
        reply_to=MessageRef(message_id=reply_to) if reply_to else None,
    )


async def route(event: MessageEvent, ctx, text: str | None = None) -> bool:
    return await support.handle_message(
        event, ctx, text if text is not None else (event.text or ""), "fa"
    )


def header_of(renderer: FakeRenderer, chat=TG_ADMIN) -> tuple:
    """The case header as ("text", chat, body, reply_to, id), buttons or not."""
    row = next(
        s for s in renderer.to(chat) if s[0] in ("text", "inline") and "🆘" in s[2]
    )
    if row[0] == "inline":
        return ("text", row[1], row[2], renderer.inline_reply.get(row[4]), row[4])
    return row


async def open_case_via_button(world, text="اپ کار نمی‌کند") -> dict:
    assert await route(user_msg(1, button("support")), world.tg_ctx)
    assert await route(user_msg(2, text), world.tg_ctx)
    return await FeedbackCase.get_pymongo_collection().find_one({
        "kind": "user_support"
    })


# --- user side -----------------------------------------------------------


async def test_button_and_command_prompt_with_cancel(world):
    assert await route(user_msg(1, button("support")), world.tg_ctx)
    kind, chat, body, keyboard, _ = world.tg.sent[-1]
    assert (kind, chat) == ("inline", str(TG_USER))
    assert "بگو کجا گیر کردی" in body and "@mahdikiani" in body
    assert keyboard.rows[0][0].callback_data == support.CANCEL_CALLBACK
    assert await support.has_pending(user_msg(9), TG_BOT)

    assert await route(user_msg(3, "/support@mirzabot", chat=777), world.tg_ctx)
    assert await support.has_pending(user_msg(9, chat=777), TG_BOT)


async def test_next_message_opens_case_forwards_and_confirms(world):
    case = await open_case_via_button(world)
    assert case["number"] == 1 and case["status"] == "registered"
    assert case["waiting_since"]
    forward = next(s for s in world.tg.to(TG_ADMIN) if s[0] == "forward")
    assert forward[2] == (str(TG_USER), "2")
    header = header_of(world.tg)
    assert header[3] == str(forward[3])  # header replies to the forwarded message
    assert "پرونده #1 (پرونده‌ی جدید)" in header[2]
    assert "Ali (@ali)" in header[2] and str(TG_USER) in header[2]
    assert "دکمه‌های زیر" in header[2]
    confirmation = world.tg.to(TG_USER)[-1]
    assert confirmation[2] == RECEIVED_1 and confirmation[3] == 2
    assert not await support.has_pending(user_msg(9), TG_BOT)


async def test_second_case_gets_next_number_and_followups_reuse_case(world):
    await open_case_via_button(world)
    await route(user_msg(3, button("support")), world.tg_ctx)
    await route(user_msg(4, "یک چیز دیگر"), world.tg_ctx)
    assert await FeedbackCase.count() == 1
    assert "به پیگیری شمارهٔ 1 اضافه کردم" in world.tg.to(TG_USER)[-1][2]
    assert "(پیام تازه)" in world.tg.sent[-2][2]

    await route(user_msg(5, button("support"), chat=777), world.tg_ctx)
    await route(user_msg(6, "سلام", chat=777), world.tg_ctx)
    assert "شمارهٔ 2" in world.tg.to(777)[-1][2]


async def test_voice_and_photo_from_telegram_user_are_forwarded(world):
    await route(user_msg(1, "/support"), world.tg_ctx)
    voice = user_msg(
        2, None, content_type="voice", file=FileRef(file_id="v", file_name="v.ogg")
    )
    assert await route(voice, world.tg_ctx, "")
    assert ("forward", str(TG_ADMIN), (str(TG_USER), "2")) == world.tg.to(TG_ADMIN)[0][
        :3
    ]
    assert "نوع پیام: ویس" in header_of(world.tg)[2]

    await route(user_msg(3, "/support"), world.tg_ctx)
    photo = user_msg(
        4, None, content_type="photo", file=FileRef(file_id="p", file_name="p.jpg")
    )
    photo.caption = "این صفحه"
    assert await route(photo, world.tg_ctx, "این صفحه")
    assert ("forward", str(TG_ADMIN), (str(TG_USER), "4")) in [
        s[:3] for s in world.tg.to(TG_ADMIN)
    ]


async def test_bale_user_voice_reaches_telegram_admin_as_file(world):
    await route(
        user_msg(1, "/support", platform="bale", chat=BALE_USER), world.bale_ctx
    )
    voice = user_msg(
        2,
        None,
        platform="bale",
        chat=BALE_USER,
        content_type="voice",
        file=FileRef(file_id="bv", file_name="voice.ogg"),
    )
    assert await route(voice, world.bale_ctx, "")
    doc = world.tg.to(TG_ADMIN)[0]
    assert doc[0] == "document" and doc[2] == "voice.ogg"
    header = header_of(world.tg)
    assert "پلتفرم: بله" in header[2] and header[3] == str(doc[4])
    assert world.bale.to(BALE_USER)[-1][2].startswith("پیامت با شمارهٔ 1")
    assert not world.bale.to(BALE_ADMIN)


async def test_bale_user_goes_to_bale_admin_when_owner_prefers(world, monkeypatch):
    monkeypatch.setattr(Settings, "support_admin_platform", "same")
    await route(
        user_msg(1, "/support", platform="bale", chat=BALE_USER), world.bale_ctx
    )
    await route(user_msg(2, "سلام", platform="bale", chat=BALE_USER), world.bale_ctx)
    assert world.bale.to(BALE_ADMIN)[0][0] == "forward"
    assert not world.tg.to(TG_ADMIN)


async def test_cancel_by_button_and_text(world):
    await route(user_msg(1, "/support"), world.tg_ctx)
    cancel = CallbackEvent(
        platform="telegram", chat_id=TG_USER, message_id=5, data=support.CANCEL_CALLBACK
    )
    assert await support.handle_callback(cancel, world.tg_ctx, "fa")
    assert not await support.has_pending(user_msg(9), TG_BOT)
    assert world.tg.sent[-1][2] == "درخواست پشتیبانی لغو شد."

    await route(user_msg(2, "/support"), world.tg_ctx)
    assert await route(user_msg(3, "انصراف"), world.tg_ctx)
    assert not await support.has_pending(user_msg(9), TG_BOT)
    assert not await support.handle_callback(
        CallbackEvent(data="other"), world.tg_ctx, "fa"
    )


async def test_menu_button_or_command_while_pending_falls_through(world):
    await route(user_msg(1, "/support"), world.tg_ctx)
    assert not await route(user_msg(2, "/help"), world.tg_ctx)
    assert not await support.has_pending(user_msg(9), TG_BOT)
    await route(user_msg(3, "/support"), world.tg_ctx)
    assert not await route(user_msg(4, button("pricing")), world.tg_ctx)


async def test_expired_pending_is_ignored(world):
    await route(user_msg(1, "/support"), world.tg_ctx)
    await SupportPending.get_pymongo_collection().update_many(
        {}, {"$set": {"expires_at": support.datetime(2020, 1, 1)}}
    )
    assert not await route(user_msg(2, "سلام"), world.tg_ctx)
    assert await FeedbackCase.count() == 0


async def test_plain_messages_and_groups_are_not_support(world):
    assert not await route(user_msg(1, "سلام"), world.tg_ctx)
    group = user_msg(2, "/support")
    group.chat_type = "group"
    assert not await route(group, world.tg_ctx)
    assert world.tg.sent == []


async def test_keyword_path_uses_the_same_case_flow(world):
    await support.submit(
        user_msg(7, "یه باگ پیدا کردم"),
        world.tg_ctx,
        "fa",
        text_value="یه باگ پیدا کردم",
        user_id="usso-1",
        task_uid="task-9",
    )
    case = await FeedbackCase.get_pymongo_collection().find_one({})
    assert case["kind"] == "user_support" and case["task_uid"] == "task-9"
    assert "task-9" in header_of(world.tg)[2]
    assert world.tg.to(TG_USER)[-1][2] == RECEIVED_1


async def test_rate_limit_after_five_messages_an_hour(world):
    for mid in range(1, 6):
        await support.submit(
            user_msg(mid, f"m{mid}"), world.tg_ctx, "fa", text_value=f"m{mid}"
        )
    forwards = len([s for s in world.tg.to(TG_ADMIN) if s[0] == "forward"])
    await support.submit(user_msg(6, "m6"), world.tg_ctx, "fa", text_value="m6")
    assert len([s for s in world.tg.to(TG_ADMIN) if s[0] == "forward"]) == forwards == 5
    assert "یک ساعت گذشته" in world.tg.to(TG_USER)[-1][2]


async def test_no_admin_chat_tells_user_honestly(world, monkeypatch):
    monkeypatch.setattr(Settings, "admin_chat_id", None)
    monkeypatch.setattr(Settings, "bale_admin_chat_id", None)
    await support.submit(user_msg(1, "کمک"), world.tg_ctx, "fa", text_value="کمک")
    assert "هنوز به تیم پشتیبانی نرسیده" in world.tg.to(TG_USER)[-1][2]
    row = await SupportMessage.get_pymongo_collection().find_one({})
    assert row["state"] == "failed"


async def test_user_message_replay_is_not_forwarded_twice(world):
    event = user_msg(2, "سلام")
    await support.submit(event, world.tg_ctx, "fa", text_value="سلام")
    before = list(world.tg.sent)
    await support.submit(event, world.tg_ctx, "fa", text_value="سلام")
    assert world.tg.sent == before


async def test_cut_attempt_is_taken_over(world):
    """A row left ``sending`` (cut before any send) is finished by the re-run."""
    await SupportMessage(
        source_key=f"telegram:{TG_BOT}:{TG_USER}:2", case_id="", direction="user"
    ).insert()
    await support.submit(user_msg(2, "سلام"), world.tg_ctx, "fa", text_value="سلام")
    assert world.tg.to(TG_USER)[-1][2] == RECEIVED_1


# --- admin side ----------------------------------------------------------


async def test_owner_text_reply_reaches_telegram_user(world):
    await open_case_via_button(world)
    header_id = header_of(world.tg)[4]
    reply = "سلام، درست شد"
    assert await route(admin_msg(50, reply, header_id), world.tg_ctx)
    answer = world.tg.to(TG_USER)[-1]
    assert answer[2] == f"{ANSWER_PREFIX}\n\n{reply}"
    assert world.tg.to(TG_ADMIN)[-1][2] == "✅ به کاربر رسید — پرونده #1"
    case = await FeedbackCase.get_pymongo_collection().find_one({})
    assert case["status"] == "answered" and case["waiting_since"] is None
    assert feedback_cases.LABELS[case["status"]] == "پاسخ داده‌شده"


async def test_reply_to_the_forwarded_message_also_works(world):
    await open_case_via_button(world)
    forwarded = next(s for s in world.tg.to(TG_ADMIN) if s[0] == "forward")[3]
    assert await route(admin_msg(50, "باشه", forwarded), world.tg_ctx)
    assert world.tg.to(TG_USER)[-1][2].endswith("باشه")


async def test_owner_voice_reply_is_copied_to_telegram_user(world):
    await open_case_via_button(world)
    voice = admin_msg(
        51,
        None,
        header_of(world.tg)[4],
        file=FileRef(file_id="av", file_name="a.ogg"),
        content_type="voice",
    )
    assert await route(voice, world.tg_ctx, "")
    head, media = world.tg.to(TG_USER)[-2:]
    assert head[2] == ANSWER_PREFIX
    assert media[0] == "copy" and media[2] == (str(TG_ADMIN), "51")
    assert media[3] == str(head[4])


async def test_owner_reply_reaches_bale_user_with_text_and_voice(world):
    await route(
        user_msg(1, "/support", platform="bale", chat=BALE_USER), world.bale_ctx
    )
    await route(user_msg(2, "مشکل", platform="bale", chat=BALE_USER), world.bale_ctx)
    header_id = header_of(world.tg)[4]
    assert await route(admin_msg(60, "بررسی کردم", header_id), world.tg_ctx)
    assert world.bale.to(BALE_USER)[-1][2].endswith("بررسی کردم")
    voice = admin_msg(
        61,
        "این ویس",
        header_id,
        file=FileRef(file_id="av", file_name="answer.ogg"),
        content_type="voice",
    )
    assert await route(voice, world.tg_ctx, "این ویس")
    head, doc = world.bale.to(BALE_USER)[-2:]
    assert head[2].endswith("این ویس")
    assert doc[0] == "document" and doc[2] == "answer.ogg" and doc[3] == str(head[4])
    assert world.tg.to(TG_ADMIN)[-1][2] == "✅ به کاربر رسید — پرونده #1"


async def test_non_admin_reply_is_ignored(world):
    await open_case_via_button(world)
    header_id = header_of(world.tg)[4]
    sent = len(world.tg.sent)
    stranger = admin_msg(70, "من ادمینم", header_id, chat=TG_USER + 1)
    assert not await route(stranger, world.tg_ctx)
    assert len(world.tg.sent) == sent
    # The Bale admin id on Telegram is somebody else: no cross-platform match.
    assert not support.is_admin_chat("telegram", BALE_ADMIN)


async def test_owner_reply_replay_is_relayed_once(world):
    await open_case_via_button(world)
    reply = admin_msg(50, "جواب", header_of(world.tg)[4])
    await route(reply, world.tg_ctx)
    before = list(world.tg.sent)
    assert await route(reply, world.tg_ctx)
    assert world.tg.sent == before


async def test_delivery_error_is_reported_to_admin(world):
    await open_case_via_button(world)
    world.tg.fail_text_to.add(str(TG_USER))
    await route(admin_msg(50, "جواب", header_of(world.tg)[4]), world.tg_ctx)
    receipt = world.tg.to(TG_ADMIN)[-1][2]
    assert receipt.startswith("⛔️ به کاربر نرسید — پرونده #1")
    assert "blocked by user" in receipt


async def test_user_reply_to_answer_joins_the_case(world):
    await open_case_via_button(world)
    await route(admin_msg(50, "جواب", header_of(world.tg)[4]), world.tg_ctx)
    answer_id = world.tg.to(TG_USER)[-1][4]
    assert await route(user_msg(8, "ممنون، ولی هنوز", reply_to=answer_id), world.tg_ctx)
    assert "به پیگیری شمارهٔ 1 اضافه کردم" in world.tg.to(TG_USER)[-1][2]
    case = await FeedbackCase.get_pymongo_collection().find_one({})
    assert case["status"] == "registered" and case["waiting_since"]
    assert await FeedbackCase.count() == 1


async def test_restart_keeps_mapping_and_pending(world):
    await route(user_msg(1, "/support"), world.tg_ctx)
    # "Restart": brand-new renderer and context objects; state is in Mongo.
    tg2 = FakeTelegram("telegram", 3000)
    renderer_registry._renderers[TG_BOT] = tg2
    ctx2 = SimpleNamespace(bot_name=TG_BOT, platform="telegram", renderer=tg2)
    assert await route(user_msg(2, "بعد از ری‌استارت"), ctx2)
    header_id = header_of(tg2)[4]
    tg3 = FakeTelegram("telegram", 4000)
    ctx3 = SimpleNamespace(bot_name=TG_BOT, platform="telegram", renderer=tg3)
    assert await route(admin_msg(50, "رسید", header_id), ctx3)
    assert tg3.to(TG_USER)[-1][2].endswith("رسید")


async def test_failures_lists_automatic_cases_the_alert_counts(world):
    """``/cases`` shows support threads only; ``/failures`` shows what the alert counts."""
    from apps.bots.common import feedback_cases

    await route(admin_msg(60, "/failures", None), world.tg_ctx)
    assert "بی‌نتیجه‌ای باز نیست" in world.tg.sent[-1][2]
    await feedback_cases.register(
        platform="telegram", bot_name=TG_BOT, chat_id="12", message_id="m1",
        user_id="u", platform_user_id="12", task_uid="abcdef0123456789", kind="technical",
        trace_id="01234567-89ab-cdef-0123-456789abcdef",
    )
    await route(admin_msg(61, "/failures", None), world.tg_ctx)
    text = world.tg.sent[-1][2]
    assert "نگرفته: 1" in text and "/trace_89abcdef" in text


async def test_fail_closes_an_automatic_case_as_failed(world):
    """``/fail_CODE`` takes a request off the alert without telling the user."""
    from apps.bots.common import feedback_cases

    await feedback_cases.register(
        platform="telegram", bot_name=TG_BOT, chat_id="12", message_id="m1",
        user_id="u", platform_user_id="12", task_uid="abcdef0123456789", kind="technical",
        trace_id="01234567-89ab-cdef-0123-456789abcdef",
    )
    sent = len(world.tg.to("12"))
    await route(admin_msg(70, "/fail_00000000", None), world.tg_ctx)
    assert "پیدا نشد" in world.tg.sent[-1][2]
    assert await feedback_cases.unresolved_failure_count() == 1
    await route(admin_msg(71, "/fail_89abcdef", None), world.tg_ctx)
    assert "ناموفق بسته شد" in world.tg.sent[-1][2]
    assert await feedback_cases.unresolved_failure_count() == 0
    assert len(world.tg.to("12")) == sent  # the user is not messaged
    case = await feedback_cases.collection().find_one({})
    assert case["status"] == "failed"


async def test_cases_and_close(world):
    assert await route(admin_msg(40, "/cases", None), world.tg_ctx)
    assert "هیچ پرونده‌ی باز" in world.tg.sent[-1][2]
    await open_case_via_button(world)
    await route(admin_msg(41, "/cases", None), world.tg_ctx)
    kind, _chat, card, keyboard, _id = world.tg.sent[-1]
    assert kind == "inline"  # one open case: its card with buttons
    assert "پرونده #1" in card and "Ali (@ali)" in card and "⏳ منتظر پاسخ" in card
    assert keyboard.rows[0][0].callback_data == "support:case:r:1"

    sent = len(world.tg.to(TG_USER))
    assert await route(admin_msg(42, "/close 1", None), world.tg_ctx)
    assert len(world.tg.to(TG_USER)) == sent  # a waiting user is not told "thanks"
    assert "هنوز جواب نگرفته" in world.tg.to(TG_ADMIN)[-1][2]
    case = await FeedbackCase.get_pymongo_collection().find_one({})
    assert case["status"] != "resolved"

    await route(admin_msg(46, "جواب", header_of(world.tg)[4]), world.tg_ctx)
    assert await route(admin_msg(47, "/close 1", None), world.tg_ctx)
    assert world.tg.to(TG_USER)[-1][2].startswith("پیگیری شمارهٔ 1 بسته شد.")
    assert (
        world.tg.to(TG_ADMIN)[-1][2] == "🔒 پرونده #1 بسته شد و به کاربر اطلاع داده شد."
    )
    case = await FeedbackCase.get_pymongo_collection().find_one({})
    assert case["status"] == "resolved"

    sent = len(world.tg.to(TG_USER))
    await route(admin_msg(43, "/close 1", None), world.tg_ctx)
    assert len(world.tg.to(TG_USER)) == sent  # no second notice
    assert "قبلاً بسته شده" in world.tg.to(TG_ADMIN)[-1][2]
    await route(admin_msg(44, "/close 99", None), world.tg_ctx)
    assert world.tg.to(TG_ADMIN)[-1][2] == "این پرونده پیدا نشد."
    await route(admin_msg(45, "/close", None), world.tg_ctx)
    assert "هیچ پرونده‌ی باز" in world.tg.to(TG_ADMIN)[-1][2]  # bare: nothing left


async def test_close_unanswered_on_purpose_tells_user_nothing(world):
    await open_case_via_button(world)
    sent = len(world.tg.to(TG_USER))
    assert await route(admin_msg(42, "/close 1 بی‌جواب", None), world.tg_ctx)
    assert len(world.tg.to(TG_USER)) == sent
    assert "بی‌جواب بسته شد" in world.tg.to(TG_ADMIN)[-1][2]
    case = await FeedbackCase.get_pymongo_collection().find_one({})
    assert case["status"] == "resolved"
    assert case["closed_unanswered"] is True


def test_unanswered_flag_spellings():
    for value in (
        "/close 2 بی‌جواب",
        "/close 2 بیجواب",
        "/close 2 !",
        "/close 2 بدون‌جواب",
    ):
        assert support._unanswered_flag(value)
    assert not support._unanswered_flag("/close 2")


async def test_close_as_reply_and_new_case_after_close(world):
    await open_case_via_button(world)
    await route(admin_msg(41, "جواب", header_of(world.tg)[4]), world.tg_ctx)
    assert await route(admin_msg(42, "/close", header_of(world.tg)[4]), world.tg_ctx)
    await route(user_msg(5, "/support"), world.tg_ctx)
    await route(user_msg(6, "دوباره"), world.tg_ctx)
    assert "شمارهٔ 2" in world.tg.to(TG_USER)[-1][2]


async def test_admin_commands_only_in_admin_chat(world):
    assert not await route(user_msg(1, "/cases"), world.tg_ctx)
    assert not await route(user_msg(2, "/close 1"), world.tg_ctx)
    assert not await route(user_msg(3, "/report"), world.tg_ctx)


async def test_report_now_in_admin_chat(world, monkeypatch):
    from apps.ai import user_needs_assurance

    asked = []

    async def fake_report(hours=None):
        asked.append(hours)
        return "📋 گزارش الان"

    monkeypatch.setattr(user_needs_assurance, "report_now", fake_report)
    assert await route(admin_msg(60, "/report", None), world.tg_ctx)
    assert world.tg.to(TG_ADMIN)[-1][2] == "📋 گزارش الان"
    await route(admin_msg(61, "/report ۶", None), world.tg_ctx)
    assert asked == [None, 6]
    await route(admin_msg(62, "/report دیروز", None), world.tg_ctx)
    assert world.tg.to(TG_ADMIN)[-1][2].startswith("استفاده: /report")


async def test_report_failure_says_so(world, monkeypatch):
    from apps.ai import user_needs_assurance

    async def broken(hours=None):
        raise TimeoutError

    monkeypatch.setattr(user_needs_assurance, "report_now", broken)
    await route(admin_msg(63, "/report", None), world.tg_ctx)
    assert "گزارش آماده نشد" in world.tg.to(TG_ADMIN)[-1][2]


async def test_metrics_track_waiting_and_answered(world):
    await open_case_via_button(world)
    await FeedbackCase.get_pymongo_collection().update_many(
        {}, {"$set": {"waiting_since": time.time() - 13 * 3600}}
    )
    await support.refresh_metrics()
    assert support.OPEN_CASES.value(state="waiting") == 1
    assert support.OLDEST_UNANSWERED.value() >= 13 * 3600
    await route(admin_msg(50, "جواب", header_of(world.tg)[4]), world.tg_ctx)
    await support.refresh_metrics()
    assert support.OPEN_CASES.value(state="answered") == 1
    assert support.OLDEST_UNANSWERED.value() == 0


async def test_routing_never_raises(world):
    with patch.object(support, "has_pending", AsyncMock(side_effect=RuntimeError)):
        assert not await route(user_msg(1, "سلام"), world.tg_ctx)
    with patch.object(support, "_submit", AsyncMock(side_effect=RuntimeError)):
        await support.submit(user_msg(2, "x"), world.tg_ctx, "fa", text_value="x")


async def test_message_handler_tries_support_first(world):
    from apps.bots.common.handlers import messages as handler

    event = user_msg(1, "/support")
    with (
        patch.object(handler, "_reject_bot_sender", AsyncMock(return_value=False)),
        patch("apps.bots.common.message_log.log_inbound", AsyncMock()),
        patch.object(handler, "resolve_locale", AsyncMock(return_value="fa")),
        patch.object(handler, "_handle_early_message", AsyncMock()) as early,
    ):
        await handler._handle_message_event(event, world.tg_ctx)
    early.assert_not_awaited()
    assert world.tg.sent[-1][0] == "inline"


async def test_inbox_marks_reply_before_the_forward(world):
    """Through the durable inbox: the update is marked, then done; no re-run."""
    from apps.bots.runtime import bale_inbox
    from apps.bots.runtime import inbox as core

    await route(
        user_msg(1, "/support", platform="bale", chat=BALE_USER), world.bale_ctx
    )
    await bale_inbox.accept(BALE_BOT, [(77, {"message": {"message_id": 2}})])
    (claim,) = await bale_inbox.claim_ready(BALE_BOT, now=time.time() + 1)

    async def handle(_payload: dict) -> None:
        await route(
            user_msg(2, "سلام", platform="bale", chat=BALE_USER), world.bale_ctx
        )

    await core.run(claim, handle)
    row = await bale_inbox.collection().find_one({"update_id": 77})
    assert row["side_effect"] == "reply" and row["state"] == "done"
    assert len([s for s in world.tg.to(TG_ADMIN) if "🆘" in str(s[2])]) == 1
    assert await bale_inbox.claim_ready(BALE_BOT, now=time.time() + 600) == []


def test_main_menu_and_help_show_support():
    from apps.bots.common.keyboards import main_menu_keyboard
    from utils.i18n import text

    labels = [b.label for row in main_menu_keyboard().rows for b in row]
    assert button("support") in labels
    for locale in ("fa", "en"):
        assert "/support" in text("messages.help", locale=locale)
        assert "/support" in text("messages.start", locale=locale)
        assert "@mahdikiani" in text("messages.help", locale=locale)


def test_age_formatting():
    assert support._age(10) == "کمتر از 1 دقیقه"
    assert support._age(300) == "5 دقیقه"
    assert support._age(5 * 3600) == "5 ساعت"
    assert support._age(72 * 3600) == "3 روز"


def test_admin_target_falls_back_to_bale_without_telegram(world, monkeypatch):
    monkeypatch.setattr(renderer_registry, "_renderers", {BALE_BOT: world.bale})
    target = support.admin_target("bale", world.bale_ctx)
    assert target.platform == "bale" and target.chat_id == BALE_ADMIN


async def test_kurigram_copy_message_replies_and_drops_caption():
    from apps.bots.telegram.renderer import KurigramEventRenderer

    client = SimpleNamespace(copy_message=AsyncMock(return_value="sent"))
    renderer = KurigramEventRenderer(client, TG_BOT)
    assert await renderer.copy_message(TG_ADMIN, 51, TG_USER, reply_to="7", caption="")
    kwargs = client.copy_message.call_args.kwargs
    assert kwargs["chat_id"] == TG_USER and kwargs["from_chat_id"] == TG_ADMIN
    assert kwargs["message_id"] == 51 and kwargs["caption"] == ""
    assert kwargs["reply_parameters"].message_id == 7


def test_find_platform_renderer_has_no_cross_platform_fallback(world, monkeypatch):
    monkeypatch.setattr(renderer_registry, "_renderers", {BALE_BOT: world.bale})
    assert renderer_registry.find_platform_renderer("telegram") is None
    assert renderer_registry.find_platform_renderer("bale") == (BALE_BOT, world.bale)


async def test_header_shows_recent_activity(world):
    from apps.bots.common.models import MessageLog

    await MessageLog(
        direction="inbound",
        platform="telegram",
        chat_id=str(TG_USER),
        message_id="1",
        content="خلاصه کن",
    ).insert()
    await MessageLog(
        direction="outbound",
        platform="telegram",
        chat_id=str(TG_USER),
        message_id="9",
        content="",
        content_type="document",
    ).insert()
    await support.submit(user_msg(2, "کمک"), world.tg_ctx, "fa", text_value="کمک")
    header = header_of(world.tg)[2]
    assert "سابقه‌ی اخیر" in header and "• کاربر: خلاصه کن" in header
    assert "• ربات: [فایل]" in header


async def test_forward_failure_falls_back_to_file_copy(world):
    world.tg.forward_message = AsyncMock(side_effect=RuntimeError("no forward"))
    voice = user_msg(
        2, None, content_type="voice", file=FileRef(file_id="v", file_name="v.ogg")
    )
    await support.submit(voice, world.tg_ctx, "fa", text_value="")
    assert world.tg.to(TG_ADMIN)[0][:3] == ("document", str(TG_ADMIN), "v.ogg")


async def test_file_notes_when_copy_is_impossible(world):
    event = user_msg(
        2,
        "پیوست",
        platform="bale",
        chat=BALE_USER,
        content_type="document",
        file=FileRef(file_id="d", file_name="big.pdf"),
    )
    world.bale.download_attached_file = AsyncMock(
        return_value=(b"x" * (support.MAX_RELAY_BYTES + 1), "big.pdf")
    )
    await support.submit(event, world.bale_ctx, "fa", text_value="پیوست")
    header = header_of(world.tg)[2]
    assert "20 مگابایت" in header and "متن کاربر:\nپیوست" in header

    world.bale.download_attached_file = AsyncMock(return_value=None)
    event.message_id = 3
    await support.submit(event, world.bale_ctx, "fa", text_value="پیوست")
    assert "دریافت فایل ناموفق بود" in world.tg.sent[-1][2]

    world.bale.download_attached_file = AsyncMock(side_effect=RuntimeError)
    event.message_id = 4
    await support.submit(event, world.bale_ctx, "fa", text_value="پیوست")
    assert "انتقال فایل کاربر ناموفق بود" in world.tg.sent[-1][2]


async def test_header_failure_still_counts_the_forward(world):
    real = world.tg.send_text

    async def flaky(chat_id, text_value, reply_to=None, reply_keyboard=None):
        if str(chat_id) == str(TG_ADMIN):
            raise RuntimeError("flood")
        return await real(chat_id, text_value, reply_to, reply_keyboard)

    world.tg.send_text = flaky
    world.tg.send_inline_text = AsyncMock(side_effect=RuntimeError("flood"))
    await support.submit(user_msg(2, "سلام"), world.tg_ctx, "fa", text_value="سلام")
    row = await SupportMessage.get_pymongo_collection().find_one({})
    assert row["state"] == "sent" and len(row["admin_message_ids"]) == 1


async def test_answer_errors_are_reported(world, monkeypatch):
    await open_case_via_button(world)
    header_id = header_of(world.tg)[4]
    # A sticker-like message: no text, no file.
    await route(admin_msg(50, None, header_id), world.tg_ctx, "")
    assert "فقط متن، ویس، عکس یا فایل" in world.tg.to(TG_ADMIN)[-1][2]

    # Voice whose copy fails: the text part arrived, the file did not.
    world.tg.copy_message = AsyncMock(return_value=None)
    voice = admin_msg(
        51,
        "ببین",
        header_id,
        file=FileRef(file_id="a", file_name="a.ogg"),
        content_type="voice",
    )
    await route(voice, world.tg_ctx, "ببین")
    assert world.tg.to(TG_ADMIN)[-1][2].startswith("⚠️ متن به کاربر رسید")

    # The user's bot is not running.
    await FeedbackCase.get_pymongo_collection().update_many(
        {}, {"$set": {"bot_name": "gone_bot"}}
    )
    await route(admin_msg(52, "سلام", header_id), world.tg_ctx)
    assert "ربات کاربر الان در دسترس نیست" in world.tg.to(TG_ADMIN)[-1][2]


async def test_close_reports_when_user_cannot_be_told(world):
    await open_case_via_button(world)
    await route(admin_msg(41, "جواب", header_of(world.tg)[4]), world.tg_ctx)
    world.tg.fail_text_to.add(str(TG_USER))
    await route(admin_msg(42, "/close #1", None), world.tg_ctx)
    assert "پیام بستن به کاربر نرسید" in world.tg.to(TG_ADMIN)[-1][2]


async def test_closed_case_reply_window(world):
    await open_case_via_button(world)
    await route(admin_msg(50, "جواب", header_of(world.tg)[4]), world.tg_ctx)
    answer_id = world.tg.to(TG_USER)[-1][4]
    await route(admin_msg(51, "/close 1", None), world.tg_ctx)
    await SupportMessage.get_pymongo_collection().update_many(
        {"direction": "admin"}, {"$set": {"sent_at": time.time() - 2 * 86400}}
    )
    assert not await route(user_msg(9, "سلام دوباره", reply_to=answer_id), world.tg_ctx)
    assert not await route(user_msg(10, "x", reply_to=123456), world.tg_ctx)


def test_small_helpers():
    assert support._chat_id("-100123") == -100123
    assert support._chat_id("@admins") == "@admins"
    assert support._chat_id("") is None
    assert support.admin_chat_for("whatsapp") is None
    assert support._message_id([SimpleNamespace(id=5)]) == "5"
    assert support._message_id([]) is None
    assert support._message_id(SimpleNamespace()) is None
    assert support._user_label(MessageEvent(chat_id=3)) == "3"
    assert (
        support._user_label(MessageEvent(sender=Sender(id=4, first_name="Sara")))
        == "Sara"
    )
    assert support._user_label(MessageEvent(sender=Sender(id=4))) == "4"
    assert support._command("") is None
    assert support._number({"case_id": "abcdef123"}) == "abcdef"


# --- reminders -----------------------------------------------------------


async def _age_case(hours: float) -> float:
    now = time.time()
    await FeedbackCase.get_pymongo_collection().update_many(
        {}, {"$set": {"waiting_since": now - hours * 3600}}
    )
    return now


async def test_reminder_names_the_case_under_its_message_once_a_day(world):
    await open_case_via_button(world)
    header_id = header_of(world.tg)[4]
    now = await _age_case(13)
    assert await support.remind_waiting(now) == 1
    kind, _chat, body, keyboard, mid = world.tg.to(TG_ADMIN)[-1]
    assert (kind, world.tg.inline_reply[mid]) == ("inline", str(header_id))
    assert "support:case:m:1" in data_of(keyboard)
    assert body.startswith("⏳ یادآوری پشتیبانی — پرونده #1")
    assert "13 ساعت است منتظر جواب توست" in body
    assert "با دکمه‌های زیر" in body
    assert await support.remind_waiting(now + 3600) == 0  # not every few hours
    assert await support.remind_waiting(now + 25 * 3600) == 1  # once a day


async def test_no_reminder_before_12_hours(world):
    await open_case_via_button(world)
    now = await _age_case(11)
    assert await support.remind_waiting(now) == 0


async def test_failed_reminder_is_retried(world):
    await open_case_via_button(world)
    now = await _age_case(13)
    world.tg.fail_text_to.add(str(TG_ADMIN))
    assert await support.remind_waiting(now) == 0
    world.tg.fail_text_to.clear()
    assert await support.remind_waiting(now + 60) == 1


async def test_owner_test_case_still_reminds_labelled_as_test(world):
    await open_case_via_button(world)
    now = await _age_case(13)
    await FeedbackCase.get_pymongo_collection().update_many(
        {}, {"$set": {"platform": "bale", "chat_id": str(BALE_ADMIN)}}
    )
    await support.refresh_metrics(now)
    assert support.OLDEST_UNANSWERED.value() >= 13 * 3600
    assert support.OPEN_CASES.value(state="waiting") == 1
    assert await support.remind_waiting(now) == 1
    body = world.tg.to(TG_ADMIN)[-1][2]
    assert body.startswith("⏳ یادآوری پشتیبانی — پرونده #1 (تست از حساب ادمین)")


# --- owner's case buttons ------------------------------------------------


def press(data: str, *, chat: int = TG_ADMIN, mid: int = 7777) -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        callback_id="cb",
        chat_id=chat,
        message_id=mid,
        data=data,
        sender=Sender(id=chat, username="owner"),
    )


async def tap(world, data: str, **kwargs) -> bool:
    return await support.handle_callback(press(data, **kwargs), world.tg_ctx, "fa")


async def open_second_case(world) -> None:
    other = TG_USER + 1
    assert await route(user_msg(11, button("support"), chat=other), world.tg_ctx)
    assert await route(user_msg(12, "سلام", chat=other), world.tg_ctx)


def data_of(keyboard) -> list[str]:
    return [b.callback_data for row in keyboard.rows for b in row]


async def case_doc(number: int = 1) -> dict:
    return await FeedbackCase.get_pymongo_collection().find_one({"number": number})


async def test_bare_commands_show_pick_list_when_several_cases(world):
    await open_case_via_button(world)
    await open_second_case(world)
    for mid, command in enumerate(("/cases", "/close", "/trace"), start=70):
        assert await route(admin_msg(mid, command, None), world.tg_ctx)
        kind, _chat, body, keyboard, _id = world.tg.sent[-1]
        assert kind == "inline"
        assert "پرونده‌های باز پشتیبانی (2)" in body
        assert data_of(keyboard) == ["support:case:v:1", "support:case:v:2"]


async def test_bare_close_and_trace_show_the_single_case_card(world):
    await open_case_via_button(world)
    for mid, command in ((71, "/close"), (72, "/trace")):
        assert await route(admin_msg(mid, command, None), world.tg_ctx)
        kind, _chat, body, keyboard, _id = world.tg.sent[-1]
        assert kind == "inline" and "پرونده #1" in body
        assert data_of(keyboard) == [
            "support:case:r:1",
            "support:case:u:1",  # still waiting: only «بستن بدون جواب»
            "support:case:m:1",  # no task: no trace button
        ]


async def test_argument_forms_keep_working(world, monkeypatch):
    from apps.bots.common import trace_view

    await open_case_via_button(world)
    shown = AsyncMock()
    monkeypatch.setattr(trace_view, "show_trace", shown)
    assert await route(admin_msg(80, "/trace 5ae3419a", None), world.tg_ctx)
    assert shown.await_args.args[2] == "5ae3419a"
    assert await route(admin_msg(81, "/close 1 بی‌جواب", None), world.tg_ctx)
    assert (await case_doc())["status"] == "resolved"


async def test_glued_commands_work_like_spaced_ones(world, monkeypatch):
    """``/trace_5ae3419a`` is one tappable link; it must act as ``/trace 5ae3419a``."""
    from apps.bots.common import trace_view

    await open_case_via_button(world)
    shown = AsyncMock()
    monkeypatch.setattr(trace_view, "show_trace", shown)
    assert await route(admin_msg(82, "/trace_5ae3419a", None), world.tg_ctx)
    assert shown.await_args.args[2] == "5ae3419a"
    assert await route(admin_msg(83, "/close_1", None), world.tg_ctx)
    assert "هنوز جواب نگرفته" in world.tg.to(TG_ADMIN)[-1][2]


async def test_view_button_edits_the_message_into_the_card(world):
    await open_case_via_button(world)
    await open_second_case(world)
    assert await tap(world, "support:case:v:2", mid=555)
    kind, _chat, body, keyboard, mid = world.tg.sent[-1]
    assert (kind, mid) == ("edit", 555)
    assert "پرونده #2" in body and "Ali (@ali)" in body
    assert "support:case:l:0" in data_of(keyboard)  # back to the list


async def test_reply_button_prompts_then_relays_next_message(world):
    await open_case_via_button(world)
    assert await tap(world, "support:case:r:1")
    kind, chat, body, keyboard, _id = world.tg.sent[-1]
    assert kind == "inline" and chat == str(TG_ADMIN)
    assert "پرونده #1" in body
    assert data_of(keyboard) == ["support:case:x:1"]

    assert await route(admin_msg(90, "سلام، درست شد", None), world.tg_ctx)
    assert world.tg.to(TG_USER)[-1][2] == f"{ANSWER_PREFIX}\n\nسلام، درست شد"
    assert world.tg.to(TG_ADMIN)[-1][2] == "✅ به کاربر رسید — پرونده #1"
    assert (await case_doc())["status"] == "answered"

    # the prompt is used up: the next plain message is not relayed
    sent = len(world.tg.to(TG_USER))
    assert not await route(admin_msg(91, "یک پیام دیگر", None), world.tg_ctx)
    assert len(world.tg.to(TG_USER)) == sent


async def test_reply_prompt_is_cancelled_by_button_or_command(world):
    await open_case_via_button(world)
    await tap(world, "support:case:r:1")
    assert await tap(world, "support:case:x:1")
    sent = len(world.tg.to(TG_USER))
    assert not await route(admin_msg(92, "نه", None), world.tg_ctx)

    await tap(world, "support:case:r:1")
    assert await route(admin_msg(93, "/cases", None), world.tg_ctx)  # changed mind
    assert not await route(admin_msg(94, "نه", None), world.tg_ctx)
    assert len(world.tg.to(TG_USER)) == sent


async def test_reply_prompt_on_closed_case_sends_nothing(world):
    await open_case_via_button(world)
    await tap(world, "support:case:r:1")
    await FeedbackCase.get_pymongo_collection().update_many(
        {}, {"$set": {"status": "resolved", "waiting_since": None}}
    )
    sent = len(world.tg.to(TG_USER))
    assert await route(admin_msg(95, "دیر شد", None), world.tg_ctx)
    assert len(world.tg.to(TG_USER)) == sent
    assert "بسته شده است" in world.tg.to(TG_ADMIN)[-1][2]


async def test_close_button_refuses_waiting_case_but_unanswered_button_closes(world):
    await open_case_via_button(world)
    sent = len(world.tg.to(TG_USER))
    assert await tap(world, "support:case:c:1")
    assert "هنوز جواب نگرفته" in world.tg.sent[-1][2]
    assert (await case_doc())["status"] != "resolved"

    assert await tap(world, "support:case:u:1")
    assert "بی‌جواب بسته شد" in world.tg.sent[-1][2]
    assert (await case_doc())["status"] == "resolved"
    assert len(world.tg.to(TG_USER)) == sent  # the user is told nothing


async def test_close_button_on_answered_case_tells_user(world):
    await open_case_via_button(world)
    await route(admin_msg(46, "جواب", header_of(world.tg)[4]), world.tg_ctx)
    assert await tap(world, "support:case:c:1")
    assert world.tg.to(TG_USER)[-1][2].startswith("پیگیری شمارهٔ 1 بسته شد.")
    assert "بسته شد و به کاربر اطلاع داده شد" in world.tg.sent[-1][2]
    assert (await case_doc())["status"] == "resolved"
    # a second tap on the stale card does not notify again
    sent = len(world.tg.to(TG_USER))
    await tap(world, "support:case:c:1")
    assert len(world.tg.to(TG_USER)) == sent
    assert "قبلاً بسته شده" in world.tg.sent[-1][2]


async def test_trace_button_opens_the_case_trace(world, monkeypatch):
    from apps.bots.common import trace_view

    await open_case_via_button(world)
    await FeedbackCase.get_pymongo_collection().update_many(
        {}, {"$set": {"task_uid": "task-9"}}
    )
    shown = AsyncMock()
    monkeypatch.setattr(trace_view, "show_trace", shown)
    assert await tap(world, "support:case:t:1")
    assert shown.await_args.args[1:3] == (TG_ADMIN, "task-9")


async def test_buttons_only_work_in_the_admin_chat(world):
    await open_case_via_button(world)
    sent = len(world.tg.sent)
    assert await tap(world, "support:case:u:1", chat=TG_USER)  # consumed, ignored
    assert len(world.tg.sent) == sent
    assert (await case_doc())["status"] != "resolved"


async def test_unknown_case_and_list_buttons(world):
    assert await tap(world, "support:case:v:99")
    assert "پیدا نشد" in world.tg.sent[-1][2]
    assert await tap(world, "support:case:l:0")
    assert "هیچ پرونده‌ی باز" in world.tg.sent[-1][2]
    assert not await tap(world, "other:thing")


async def test_report_comes_with_case_buttons(world, monkeypatch):
    from apps.ai import user_needs_assurance

    async def fake_report(hours=None):
        return "📋 گزارش الان"

    monkeypatch.setattr(user_needs_assurance, "report_now", fake_report)
    await open_case_via_button(world)
    assert await route(admin_msg(60, "/report", None), world.tg_ctx)
    kind, _chat, body, keyboard, _id = world.tg.sent[-1]
    assert (kind, body) == ("inline", "📋 گزارش الان")  # ONE message
    assert data_of(keyboard) == ["support:case:v:1", "support:case:l:0"]


async def test_case_header_has_buttons_and_card_shows_the_users_message(world):
    await open_case_via_button(world, "اپ کار نمی‌کند")
    header = next(
        s for s in world.tg.to(TG_ADMIN) if s[0] == "inline" and "🆘" in s[2]
    )
    assert data_of(header[3]) == ["support:case:r:1", "support:case:u:1"]
    case = await case_doc()
    assert case["last_user_text"] == "اپ کار نمی‌کند"
    assert await tap(world, "support:case:v:1")
    card = world.tg.sent[-1][2]
    assert "پیام کاربر:\nاپ کار نمی‌کند" in card


async def test_card_of_an_old_case_points_to_the_message_button(world):
    await open_case_via_button(world)
    await FeedbackCase.get_pymongo_collection().update_many(
        {}, {"$unset": {"last_user_text": "", "last_user_type": ""}}
    )
    await tap(world, "support:case:v:1")
    assert "با «پیام کاربر» ببینش" in world.tg.sent[-1][2]


async def test_message_button_copies_the_forwarded_message(world):
    await open_case_via_button(world)
    assert await tap(world, "support:case:m:1")
    kind, chat, source, reply_to, _ = world.tg.sent[-1]
    assert (kind, chat) == ("copy", str(TG_ADMIN))
    assert source[0] == str(TG_ADMIN)  # copied from the admin chat itself
    assert str(reply_to) == "7777"
