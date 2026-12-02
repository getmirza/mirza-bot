"""
Every result reply carries its action keyboard (owner rule, 2026-11-04).

Incident 2026-11-04: the owner forwarded a channel video whose caption was
the channel's own title and handle ("... تحلیل کامل ۶ دقیقه‌ای ... @handle").
The word rule read «تحلیل» as a request, the bot answered the caption instead
of returning the transcript, and that answer was sent with no buttons.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.ai.schemas import TaskWebhookPayload
from apps.bots.common.delivery import deliver_md_result
from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.events import FileRef, MessageEvent, Sender

FORWARDED_CAPTION = (
    "تأثیرات انتخابات میان دوره آمریکا بر جنگ ایران و آمریکا\n\n"
    "تحلیل کامل ۶ دقیقه‌ای انتخابات میان دوره آمریکا\n\n"
    "@mrl_crypto"
)


# --- 1. A forwarded post's caption describes the file; it is not a request --


def _kurigram_message(**extra: object) -> SimpleNamespace:
    media = {
        "document": None,
        "photo": None,
        "voice": None,
        "audio": None,
        "video": None,
        "video_note": None,
        "sticker": None,
    }
    sender = SimpleNamespace(
        id=5, is_bot=False, username="u", first_name="A", last_name=None
    )
    return SimpleNamespace(
        id=11140,
        text=None,
        caption=FORWARDED_CAPTION,
        from_user=sender,
        chat=SimpleNamespace(id=47, type=SimpleNamespace(name="PRIVATE")),
        reply_to_message=None,
        **media,
        **extra,
    )


def test_telegram_forward_is_marked_forwarded() -> None:
    from apps.bots.telegram.normalizer import normalize_kurigram_message

    forwarded = normalize_kurigram_message(
        _kurigram_message(forward_origin=SimpleNamespace(type="channel")), "bot"
    )
    sent_directly = normalize_kurigram_message(
        _kurigram_message(forward_origin=None), "bot"
    )

    assert forwarded.metadata["forwarded"] is True
    assert sent_directly.metadata["forwarded"] is False


def test_telegram_forward_keeps_channel_identity() -> None:
    from apps.bots.telegram.normalizer import normalize_kurigram_message

    origin = SimpleNamespace(
        type=SimpleNamespace(value="channel"),
        chat=SimpleNamespace(
            id=-1007,
            username="mirza_news",
            title="Mirza News",
        ),
    )
    event = normalize_kurigram_message(
        _kurigram_message(forward_origin=origin), "bot"
    )

    assert event.metadata["forward_from"] == {
        "kind": "channel",
        "id": "-1007",
        "username": "mirza_news",
        "title": "Mirza News",
    }


def test_telegram_forward_from_a_person_keeps_no_identity() -> None:
    from apps.bots.telegram.normalizer import normalize_kurigram_message

    user = SimpleNamespace(
        id=77,
        username="author",
        first_name="Hidden",
        last_name="Author",
    )
    event = normalize_kurigram_message(
        _kurigram_message(forward_origin=None, forward_from=user), "bot"
    )

    # A third person is never identified.
    assert event.metadata["forward_from"] == {"kind": "user"}


def test_telegram_forward_from_a_hidden_person_keeps_no_identity() -> None:
    from apps.bots.telegram.normalizer import normalize_kurigram_message

    origin = SimpleNamespace(
        type=SimpleNamespace(value="hidden_user"),
        sender_user_name="Hidden Author",
    )
    event = normalize_kurigram_message(
        _kurigram_message(forward_origin=origin), "bot"
    )

    assert event.metadata["forward_from"] == {"kind": "hidden"}


@pytest.mark.parametrize(
    "forward_field",
    ["forward_from_chat", "forward_from", "forward_origin", "forward_date"],
)
def test_bale_forward_is_marked_forwarded(forward_field: str) -> None:
    from apps.bots.bale.normalizer import normalize_bale_message

    payload = {
        "chat": {"id": 1, "type": "private"},
        "message_id": 2,
        "caption": FORWARDED_CAPTION,
        "from": {"id": 9},
        "video": {"file_id": "v1"},
    }
    forwarded = normalize_bale_message(
        {**payload, forward_field: {"id": 3} if forward_field != "forward_date" else 1},
        "bot",
    )
    sent_directly = normalize_bale_message(payload, "bot")

    assert forwarded.metadata["forwarded"] is True
    assert sent_directly.metadata["forwarded"] is False


def test_bale_forward_from_a_hidden_person_keeps_no_identity() -> None:
    from apps.bots.bale.normalizer import normalize_bale_message

    event = normalize_bale_message(
        {
            "chat": {"id": 1, "type": "private"},
            "message_id": 2,
            "from": {"id": 9},
            "voice": {"file_id": "v1", "duration": 30},
            "forward_sender_name": "Hidden Author",
        },
        "bot",
    )

    assert event.metadata["forward_from"] == {"kind": "hidden"}


def _video_event(*, forwarded: bool, caption: str) -> MessageEvent:
    return MessageEvent(
        platform="telegram",
        chat_id=47,
        message_id=11140,
        caption=caption,
        content_type="video",
        sender=Sender(id="47"),
        file=FileRef(file_id="f1", file_name="video.mp4"),
        metadata={"forwarded": forwarded},
    )


async def _submitted_prompt(event: MessageEvent) -> dict:
    from apps.bots.common.handlers import messages

    ctx = SimpleNamespace(renderer=AsyncMock(), bot_username="mirzabot")
    handle = AsyncMock()
    with (
        patch.object(messages, "_acknowledge_file", AsyncMock(return_value=(5, None))),
        patch.object(messages.context, "store_message", AsyncMock()),
        patch.object(messages, "handle_file_event", handle),
        patch(
            "apps.bots.common.caption_classify.CompletionClient.complete",
            AsyncMock(side_effect=AssertionError("no AI call for a forward")),
        ),
    ):
        await messages._handle_inbound_file(
            event,
            ctx,
            usso_uid="u1",
            locale="fa",
            text_value=event.caption or "",
            workspace_id="u1",
        )
    return handle.await_args.kwargs


@pytest.mark.asyncio
async def test_forwarded_video_caption_is_metadata_not_instruction() -> None:
    kwargs = await _submitted_prompt(
        _video_event(forwarded=True, caption=FORWARDED_CAPTION)
    )

    assert kwargs["user_prompt"] is None
    assert kwargs["caption_metadata"] == FORWARDED_CAPTION


@pytest.mark.asyncio
async def test_own_caption_on_direct_video_is_still_an_instruction() -> None:
    event = _video_event(forwarded=False, caption="خلاصه کن")
    kwargs = await _submitted_prompt(event)

    assert kwargs["user_prompt"] == "خلاصه کن"


# --- 2. Every async result reply type keeps its keyboard --------------------


RESULT_CASES = [
    # Each case: a name, the content type and the task meta.
    ("forwarded video with caption", "video", {"user_prompt": "یک سؤال؟"}),
    ("direct video", "video", {}),
    ("audio", "audio", {}),
    ("voice with a question", "voice", {"user_prompt": "خلاصه کن"}),
    ("document", "document", {}),
    ("document with a question", "document", {"user_prompt": "ترجمه کن"}),
    ("youtube link", "youtube", {"source_type": "youtube"}),
    ("minutes as word", "promptic", {"output_format": "docx"}),
    (
        "minutes as word with a question",
        "promptic",
        {"output_format": "docx", "user_prompt": "بنویس"},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "content_type", "meta"), RESULT_CASES, ids=[c[0] for c in RESULT_CASES]
)
async def test_every_result_reply_keeps_its_keyboard(
    name: str, content_type: str, meta: dict
) -> None:
    from apps.ai import routes

    outcome = DeliveryOutcome(message_id=99)
    md = AsyncMock(return_value=outcome)
    docx = AsyncMock(return_value=outcome)
    with (
        patch.object(routes, "deliver_md_result", md),
        patch.object(routes, "deliver_docx_first_result", docx),
        patch.object(routes, "_store_completed_delivery", AsyncMock()),
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch("apps.ai.delivery_ledger.note_receipt", AsyncMock()),
    ):
        await routes._deliver_completed_content(
            payload=TaskWebhookPayload(uid="t1", task_status="completed"),
            content_type=content_type,
            meta={"reply_to_message_id": 11140, **meta},
            renderer=AsyncMock(),
            chat_id=47,
            response_message_id=11141,
            result="answer",
            artifact_content="transcript",
            user_id="u1",
            locale="fa",
            user_prompt=str(meta.get("user_prompt") or ""),
        )

    sent = md if md.await_count else docx
    assert sent.await_count == 1, name
    assert sent.await_args.kwargs["include_actions"] is True, name


@pytest.mark.asyncio
async def test_reused_transcript_with_a_question_keeps_its_keyboard() -> None:
    """A reply to an already-transcribed voice with a new question."""
    from apps.bots.common.handlers import messages

    event = MessageEvent(
        platform="telegram",
        chat_id=47,
        message_id=20,
        caption="خلاصه کن",
        content_type="voice",
        sender=Sender(id="47"),
        file=FileRef(
            file_id="f1", file_name="v.ogg", metadata={"source_message_id": 10}
        ),
    )
    md = AsyncMock(return_value=DeliveryOutcome(message_id=21))
    with (
        patch.object(
            messages.context, "get_cached_transcript", AsyncMock(return_value="متن")
        ),
        patch.object(
            messages.context,
            "extracted_content_completion",
            AsyncMock(return_value="خلاصه"),
        ),
        patch.object(messages.context, "store_artifact_message", AsyncMock()),
        patch.object(messages, "deliver_md_result", md),
    ):
        handled = await messages._answer_from_cached_transcript(
            event,
            SimpleNamespace(renderer=AsyncMock(), bot_username="mirzabot"),
            usso_uid="u1",
            locale="fa",
            text_value="خلاصه کن",
            workspace_id="u1",
        )

    assert handled is True
    assert md.await_args.kwargs["include_actions"] is True


# --- 3. The keyboard really reaches the chat, short or long -----------------


class _ChatRenderer:
    """A chat renderer with no rich-text support (like Bale)."""

    platform = "bale"

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []
        self._next = 100

    def _receipt(self) -> SimpleNamespace:
        self._next += 1
        return SimpleNamespace(id=self._next)

    async def send_inline_text(self, chat_id, text_value, inline_keyboard, **kw):
        self.sent.append(("inline_text", {"keyboard": inline_keyboard}))
        return self._receipt()

    async def send_text(self, chat_id, text_value, **kw):
        self.sent.append(("text", {"keyboard": kw.get("inline_keyboard")}))
        return self._receipt()

    async def send_document(self, **kw):
        self.sent.append(("document", {"keyboard": kw.get("inline_keyboard")}))
        return self._receipt()

    async def delete_message(self, *a, **kw):
        return None


def _action_rows(keyboard) -> list[str]:
    return [b.callback_data for row in (keyboard.rows if keyboard else []) for b in row]


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["video", "audio", "voice", "document"])
@pytest.mark.parametrize("length", [200, 30_000], ids=["short", "long"])
async def test_keyboard_reaches_the_chat(content_type: str, length: int) -> None:
    renderer = _ChatRenderer()
    with (
        patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=("https://m/x.md", "mf1")),
        ),
        patch(
            "utils.clients.toolkit.convert_markdown_to_docx",
            AsyncMock(return_value=b"docx"),
        ),
    ):
        delivery = await deliver_md_result(
            renderer,
            chat_id=47,
            message_id=11140,
            result="سلام دنیا. " * (length // 11),
            content_type=content_type,
            user_id="u1",
            workspace_id="u1",
            file_name_hint="video.mp4",
            include_actions=True,
            derived=True,
        )

    assert delivery.message_id is not None
    # The message (or last part) the user sees carries the action buttons.
    last_kind, last = renderer.sent[-1]
    assert "action:raw_transcript" in _action_rows(last["keyboard"]), (
        last_kind,
        renderer.sent,
    )


@pytest.mark.asyncio
async def test_pointless_buttons_are_hidden() -> None:
    """Raw text only under derived results; summarize not under a tiny text."""
    renderer = _ChatRenderer()
    with patch(
        "apps.bots.common.delivery.MediaClient.upload_with_id",
        AsyncMock(return_value=("https://m/x.md", "mf1")),
    ):
        await deliver_md_result(
            renderer,
            chat_id=47,
            message_id=1,
            result="یک جمله کوتاه است.",
            content_type="voice",
            user_id="u1",
            workspace_id="u1",
            include_actions=True,
        )
    buttons = _action_rows(renderer.sent[-1][1]["keyboard"])
    assert "action:raw_transcript" not in buttons
    assert "action:summarize" not in buttons
    assert "action:structure" in buttons


def _rows(keyboard) -> list[list[str]]:
    return [[b.callback_data for b in row] for row in keyboard.rows]


def test_minutes_only_for_spoken_sources_and_convert_shares_row_with_save() -> None:
    from apps.bots.common.keyboards import md_result_keyboard

    text_rows = _rows(md_result_keyboard("promptic", minutes_button=False))
    flat = [c for row in text_rows for c in row]
    assert "action:minutes" not in flat
    # convert and save are not text actions: one row, last
    assert text_rows[-1] == ["convert:menu:promptic", "note:save"]

    voice_rows = _rows(md_result_keyboard("voice"))
    assert "action:minutes" in [c for row in voice_rows for c in row]
    assert voice_rows[-1] == ["convert:menu:voice", "note:save"]


def test_speech_sources() -> None:
    from apps.bots.common.keyboards import is_speech_source

    for kind in ("voice", "audio", "video", "youtube", "x_video"):
        assert is_speech_source(kind)
    for kind in ("document", "promptic", "url", "text", "", None):
        assert not is_speech_source(kind)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "source_kind", "minutes"),
    [
        ("voice", None, True),
        ("audio", None, True),
        ("video", None, True),
        ("youtube", None, True),
        ("document", None, False),
        ("promptic", "voice", True),
        ("promptic", "youtube", True),
        ("promptic", "document", False),
    ],
)
async def test_no_cleanup_anywhere_minutes_only_under_speech(
    content_type: str, source_kind: str | None, minutes: bool
) -> None:
    renderer = _ChatRenderer()
    with patch(
        "apps.bots.common.delivery.MediaClient.upload_with_id",
        AsyncMock(return_value=("https://m/x.md", "mf1")),
    ):
        await deliver_md_result(
            renderer,
            chat_id=47,
            message_id=1,
            result="سلام دنیا. " * 40,
            content_type=content_type,
            source_kind=source_kind,
            derived=source_kind is not None,
            user_id="u1",
            workspace_id="u1",
            include_actions=True,
        )
    buttons = _action_rows(renderer.sent[-1][1]["keyboard"])
    assert "action:cleanup" not in buttons
    assert ("action:minutes" in buttons) is minutes
    # a note (جزوه) or any derived result can show its original text
    assert ("action:raw_transcript" in buttons) is (source_kind is not None)


@pytest.mark.asyncio
async def test_x_post_without_video_never_gets_voice_video_or_quiz_buttons() -> None:
    """Regression: Hamidi's X text+photo tweet arrived via transcribe webhook."""
    from apps.ai import routes

    renderer = _ChatRenderer()
    stored: list[dict] = []

    async def _capture_store(**kw):
        stored.append(kw)

    with (
        patch.object(routes, "_store_completed_delivery", _capture_store),
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch("apps.ai.delivery_ledger.note_receipt", AsyncMock()),
        patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=("https://m/x.md", "mf1")),
        ),
    ):
        await routes._deliver_completed_content(
            payload=TaskWebhookPayload(
                uid="t-xpost",
                task_status="completed",
                provider_meta={
                    "provider": "fxtwitter",
                    "source": "x_post",
                    "title": "the Persian diaspora",
                    "has_video": False,
                    "has_photos": True,
                },
            ),
            content_type="voice",
            meta={
                "reply_to_message_id": 13352,
                "content_type": "url",
                "source_type": "x_video",
                "social_platform": "x",
            },
            renderer=renderer,
            chat_id=71390093,
            response_message_id=13353,
            result="word " * 80,
            artifact_content="word " * 80,
            user_id="u1",
            locale="fa",
            user_prompt="",
        )

    buttons = _action_rows(renderer.sent[-1][1]["keyboard"])
    for forbidden in (
        "chat:voice",
        "action:cleanup",
        "action:minutes",
        "audio:get",
        "subtitle:menu",
        "action:quiz",
        "action:raw_transcript",
    ):
        assert forbidden not in buttons, (forbidden, buttons)
    for expected in ("action:summarize", "action:structure", "action:translate"):
        assert expected in buttons
    assert stored[0]["content_type"] == "url"
    assert stored[0]["meta"]["source_type"] == "x_post"
    assert stored[0]["meta"]["origin_content_type"] == "x_post"


@pytest.mark.asyncio
async def test_real_x_video_keeps_video_buttons_without_voice_cleanup() -> None:
    from apps.ai import routes

    renderer = _ChatRenderer()
    with (
        patch.object(routes, "_store_completed_delivery", AsyncMock()),
        patch("apps.ai.pending_tasks.remove", AsyncMock()),
        patch("apps.ai.delivery_ledger.note_receipt", AsyncMock()),
        patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=("https://m/x.md", "mf1")),
        ),
    ):
        await routes._deliver_completed_content(
            payload=TaskWebhookPayload(uid="t-xvid", task_status="completed"),
            content_type="voice",
            meta={
                "reply_to_message_id": 10,
                "content_type": "url",
                "source_type": "x_video",
            },
            renderer=renderer,
            chat_id=47,
            response_message_id=11,
            result="سلام دنیا. " * 40,
            artifact_content="سلام دنیا. " * 40,
            user_id="u1",
            locale="fa",
            user_prompt="",
        )

    buttons = _action_rows(renderer.sent[-1][1]["keyboard"])
    assert "audio:get" in buttons
    assert "subtitle:menu" in buttons
    assert "action:minutes" in buttons
    assert "action:cleanup" not in buttons
    assert "chat:voice" not in buttons
    assert "action:quiz" not in buttons


@pytest.mark.asyncio
async def test_docx_first_ocr_delivery_hides_voice_minutes_quiz_and_raw() -> None:
    from apps.bots.common.delivery import deliver_docx_first_result

    renderer = _ChatRenderer()
    with (
        patch(
            "apps.bots.common.delivery.MediaClient.upload_with_id",
            AsyncMock(return_value=("https://m/x.md", "mf1")),
        ),
        patch(
            "utils.clients.toolkit.convert_markdown_to_docx",
            AsyncMock(return_value=b"docx"),
        ),
    ):
        await deliver_docx_first_result(
            renderer,
            chat_id=47,
            message_id=1,
            result="متن سند اسکن شده " * 40,
            content_type="document",
            user_id="u1",
            workspace_id="u1",
            include_actions=True,
            derived=False,
        )

    buttons = _action_rows(renderer.sent[-1][1]["keyboard"])
    assert "action:cleanup" not in buttons
    assert "action:minutes" not in buttons
    assert "action:quiz" not in buttons
    assert "action:raw_transcript" not in buttons
    assert "action:summarize" in buttons


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "expect_quiz"),
    [
        ({"content_type": "document", "action_name": "structure", "derived": True}, True),
        ({"content_type": "promptic", "source_kind": "document", "action_name": "structure", "derived": True}, True),
        ({"content_type": "voice", "auto_structured": True, "derived": True}, True),
        ({"content_type": "voice", "duration_seconds": 1200.0}, True),
        ({"content_type": "voice", "duration_seconds": 120.0}, False),
        ({"content_type": "document"}, False),
        ({"content_type": "url", "source_kind": "x_post"}, False),
        ({"content_type": "promptic", "source_kind": "voice", "action_name": "summarize", "derived": True}, False),
        ({"content_type": "promptic", "source_kind": "document", "action_name": "translate", "derived": True}, False),
    ],
)
async def test_quiz_button_only_for_notes_or_classes(
    kwargs: dict, expect_quiz: bool
) -> None:
    renderer = _ChatRenderer()
    with patch(
        "apps.bots.common.delivery.MediaClient.upload_with_id",
        AsyncMock(return_value=("https://m/x.md", "mf1")),
    ):
        await deliver_md_result(
            renderer,
            chat_id=47,
            message_id=1,
            result="سلام دنیا. " * 40,
            user_id="u1",
            workspace_id="u1",
            include_actions=True,
            **kwargs,
        )
    buttons = _action_rows(renderer.sent[-1][1]["keyboard"])
    assert ("action:quiz" in buttons) is expect_quiz


@pytest.mark.asyncio
async def test_convert_back_preserves_hidden_buttons_on_ocr_and_x_post() -> None:
    from apps.bots.common.callbacks import convert as convert_cb
    from apps.bots.common.events import CallbackEvent
    from apps.bots.common.handler_context import BotRuntimeContext, PlatformCapabilities

    renderer = AsyncMock()
    ctx = BotRuntimeContext(
        bot_name="bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )
    event = CallbackEvent(
        platform="telegram",
        chat_id=47,
        message_id=99,
        callback_id="cb1",
        data="convert:back",
        sender=Sender(id="47"),
        metadata={},
    )
    artifact = SimpleNamespace(
        source_type="url",
        content="word " * 80,
        media_url="https://m/x.md",
        original_name="tweet",
        base_name="tweet",
        meta_data={
            "source_kind": "x_post",
            "origin_content_type": "x_post",
            "derived": False,
        },
    )
    with (
        patch.object(
            convert_cb.context,
            "get_result_delivery_metadata",
            AsyncMock(return_value={"content_type": "url", "source_kind": "x_post", "origin_content_type": "x_post"}),
        ),
        patch.object(
            convert_cb.context,
            "get_artifact_by_platform_message",
            AsyncMock(return_value=artifact),
        ),
    ):
        handled = await convert_cb.handle_convert_callback(
            "convert:back", event, ctx, "fa", "u1"
        )

    assert handled is True
    kb_sent = renderer.edit_message.await_args.kwargs["inline_keyboard"]
    buttons = _action_rows(kb_sent)
    for forbidden in (
        "chat:voice",
        "action:cleanup",
        "action:minutes",
        "audio:get",
        "subtitle:menu",
        "action:quiz",
        "action:raw_transcript",
    ):
        assert forbidden not in buttons, (forbidden, buttons)


def test_keyboard_guard_strips_impossible_buttons_and_counts_violations() -> None:
    from apps.bots.common import keyboards as kb
    from apps.bots.common.keyboard_guard import (
        CONTENT_MEDIA_GAPS,
        KEYBOARD_VIOLATIONS,
        audit_and_sanitize_keyboard,
        observe_provider_media_gaps,
    )

    bad = kb.md_result_keyboard(
        "voice",
        audio_button=True,
        subtitle_button=True,
        has_original=True,
        minutes_button=True,
        quiz_button=True,
    )
    before = KEYBOARD_VIOLATIONS.render()
    cleaned, violations = audit_and_sanitize_keyboard(
        bad,
        content_type="url",
        source_kind="x_post",
        result="short text",
        has_original=False,
        audio_allowed=False,
        subtitle_allowed=False,
        quiz_allowed=False,
        provider_meta={"source": "x_post", "has_video": False},
        task_uid="t-guard",
    )
    assert set(violations) >= {
        "minutes_on_non_speech",
        "audio_on_non_video",
        "subtitle_on_non_video",
        "quiz_on_non_study",
        "raw_without_original",
        "summarize_on_short",
    }
    cleaned_buttons = _action_rows(cleaned)
    assert "audio:get" not in cleaned_buttons
    assert "subtitle:menu" not in cleaned_buttons
    assert "action:quiz" not in cleaned_buttons
    assert KEYBOARD_VIOLATIONS.render() != before

    gap_before = CONTENT_MEDIA_GAPS.render()
    reasons = observe_provider_media_gaps(
        {"source": "x_post", "photo_ocr_failed": 1, "dropped_media_types": ["poll"]},
        task_uid="t-gap",
        source_kind="x_post",
    )
    assert reasons == ["photo_ocr_failed", "unsupported_media_type"]
    assert CONTENT_MEDIA_GAPS.render() != gap_before


def test_bale_forward_from_a_person_keeps_no_identity() -> None:
    from apps.bots.bale.normalizer import normalize_bale_message

    event = normalize_bale_message(
        {
            "chat": {"id": 1, "type": "private"},
            "message_id": 2,
            "from": {"id": 9},
            "voice": {"file_id": "v1", "duration": 30},
            "forward_from": {"id": 5, "username": "x", "first_name": "A"},
        },
        "bot",
    )
    assert event.metadata["forward_from"] == {"kind": "user"}


def test_summary_ending_lines_are_separate_paragraphs() -> None:
    from apps.ai.routes import separate_summary_ending

    one_line = "متن\n\n- الف\n\nکلیدواژه‌ها: الف، ب ایدهٔ اصلی: فکر مهم"
    out = separate_summary_ending(one_line)
    assert out.endswith("کلیدواژه‌ها: الف، ب\n\nایدهٔ اصلی: فکر مهم")
    bold = "x\n**کلیدواژه‌ها:** الف\n**ایدهٔ اصلی:** ب"
    assert separate_summary_ending(bold).endswith("**کلیدواژه‌ها:** الف\n\n**ایدهٔ اصلی:** ب")
    assert separate_summary_ending("بدون برچسب") == "بدون برچسب"


@pytest.mark.parametrize("content_type", ["voice", "audio", "video", "youtube", "document", "promptic", "url"])
def test_ask_ai_button_is_gone_everywhere(content_type: str) -> None:
    from apps.bots.common.keyboards import md_result_keyboard

    keyboard = md_result_keyboard(content_type, result="word " * 200)
    assert "chat:voice" not in [b.callback_data for row in keyboard.rows for b in row]


@pytest.mark.parametrize("content_type", ["voice", "audio", "video", "youtube", "document", "promptic", "url"])
def test_cleanup_button_is_gone_everywhere(content_type: str) -> None:
    """Owner, 1 Dec 2026: the «پاک‌سازی ویس» (cleanup) button is removed for good."""
    from apps.bots.common.keyboards import md_result_keyboard

    keyboard = md_result_keyboard(content_type, result="word " * 200)
    assert "action:cleanup" not in [b.callback_data for row in keyboard.rows for b in row]


def test_old_cleanup_button_toast_says_the_option_is_gone() -> None:
    from apps.bots.common.actions import processing_text_for_callback

    assert processing_text_for_callback("action:cleanup", "fa") == "این گزینه دیگر نیست."

