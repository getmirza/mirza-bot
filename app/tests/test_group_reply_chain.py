"""Group reply-chain intelligence (docs/specs/group_reply_chain.md)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from apps.bots.bale.normalizer import normalize_bale_message
from apps.bots.common import context
from apps.bots.common.caption_classify import is_transcription_request
from apps.bots.common.delivery_types import DeliveryOutcome
from apps.bots.common.events import (
    FileRef,
    MessageEvent,
    MessageRef,
    PlatformCapabilities,
    Sender,
    media_source_message_id,
)
from apps.bots.common.handler import BotRuntimeContext, handle_message_event
from apps.bots.common.message_log import log_inbound
from apps.bots.common.models import BotUser, Message, MessageLog
from apps.bots.telegram.normalizer import normalize_kurigram_message

BOT = "mirzabenevisbot"
TRANSCRIPT = "سلام، جلسه فردا ساعت ده برگزار می‌شود."


def _chat() -> str:
    """Isolate each test in its own chat; the Mongo mock is session-wide."""
    return f"-100{uuid4().int % 10**9}"


def _voice_ref(message_id: str, *, file_id: str = "voice-file-1") -> FileRef:
    return FileRef(
        file_id=file_id,
        file_name="voice.ogg",
        mime_type="audio/ogg",
        metadata={"content_type": "voice", "source_message_id": message_id},
    )


def _group_event(
    chat_id: str,
    *,
    message_id: str = "101",
    text: str = f"@{BOT}",
    reply_to: str | None = "100",
    file: FileRef | None = None,
    chat_type: str = "supergroup",
) -> MessageEvent:
    return MessageEvent(
        platform="telegram",
        chat_id=chat_id,
        chat_type=chat_type,  # type: ignore[arg-type]
        message_id=message_id,
        text=text,
        content_type="voice" if file else "text",
        sender=Sender(id="member-2"),
        file=file,
        reply_to=MessageRef(message_id=reply_to) if reply_to else None,
    )


async def _log(
    chat_id: str,
    message_id: str,
    *,
    content: str = "",
    reply_to: str | None = None,
    content_type: str = "text",
    file_id: str | None = None,
    direction: str = "inbound",
) -> None:
    await MessageLog(
        direction=direction,  # type: ignore[arg-type]
        platform="telegram",
        chat_id=chat_id,
        chat_type="supergroup",
        message_id=message_id,
        reply_to_message_id=reply_to,
        content=content,
        content_type=content_type,
        file_id=file_id,
        file_name="voice.ogg" if file_id else None,
    ).save()


async def _cache_transcript(
    chat_id: str,
    media_message_id: str,
    *,
    delivered_id: str = "900",
    user_id: str = "usso-1",
    workspace_id: str = "ws-1",
    content: str = TRANSCRIPT,
    content_type: str = "voice",
    platform_file_id: str | None = None,
) -> None:
    """Persist a transcript exactly the way the transcribe webhook does."""
    from apps.ai.routes import _store_completed_delivery

    await _store_completed_delivery(
        meta={
            "platform": "telegram",
            "workspace_id": workspace_id,
            "reply_to_message_id": "101",
            "media_message_id": media_message_id,
            "platform_file_id": platform_file_id,
        },
        chat_id=chat_id,
        delivered_message_id=delivered_id,
        result=content,
        user_id=user_id,
        content_type=content_type,
    )


# --- Source identity of a (possibly borrowed) attachment ------------------


def test_media_source_message_id_prefers_borrowed_source() -> None:
    event = _group_event("c", file=_voice_ref("100"))
    assert media_source_message_id(event) == "100"


def test_media_source_message_id_defaults_to_own_message() -> None:
    event = MessageEvent(
        message_id=55, file=FileRef(file_id="f", file_name="voice.ogg")
    )
    assert media_source_message_id(event) == "55"
    assert media_source_message_id(MessageEvent(message_id=55)) is None


def test_telegram_borrowed_file_records_source_message_id() -> None:
    parent = MagicMock()
    parent.id = 100
    parent.from_user.is_bot = False
    parent.voice.file_id = "voice-file-1"
    parent.voice.mime_type = "audio/ogg"
    parent.voice.file_size = 10
    parent.voice.duration = 4
    for attr in ("audio", "video", "document", "photo", "video_note", "sticker"):
        setattr(parent, attr, None)
    child = MagicMock()
    child.id = 101
    child.chat.id = -100
    child.chat.type.name = "SUPERGROUP"
    child.text = f"@{BOT}"
    child.caption = None
    for attr in (
        "voice",
        "audio",
        "video",
        "document",
        "photo",
        "video_note",
        "sticker",
    ):
        setattr(child, attr, None)
    child.reply_to_message = parent

    event = normalize_kurigram_message(child, BOT)

    assert media_source_message_id(event) == "100"


def test_bale_borrowed_file_records_source_message_id() -> None:
    event = normalize_bale_message(
        {
            "message_id": 201,
            "chat": {"id": -5, "type": "group"},
            "from": {"id": 2},
            "text": "@mirzabenevis_bot",
            "reply_to_message": {
                "message_id": 200,
                "from": {"id": 1},
                "voice": {"file_id": "bale-voice", "file_size": 3},
            },
        },
        "mirzabenevis_bot",
    )

    assert media_source_message_id(event) == "200"


def test_toolkit_meta_carries_media_message_id() -> None:
    from apps.bots.common.media_flow import toolkit_task_meta

    meta = toolkit_task_meta(
        event=_group_event("c", file=_voice_ref("100")),
        bot_name="b",
        response_message_id=150,
        content_type="voice",
        user_id="usso-1",
    )

    assert meta["media_message_id"] == "100"
    assert meta["platform_file_id"] == "voice-file-1"


@pytest.mark.asyncio
async def test_old_x_result_is_recovered_from_chat_history() -> None:
    chat_id = _chat()
    await _log(
        chat_id,
        "101",
        content="https://x.com/original/status/2111811360002564501?s=20",
    )
    await _cache_transcript(
        chat_id,
        "101",
        content="Previously extracted X post",
        content_type="x_video",
    )

    cached = await context.get_cached_link_content(
        "telegram",
        chat_id,
        "https://x.com/another/status/2111811360002564501",
        chat_type="supergroup",
        user_id="usso-2",
        workspace_id="ws-2",
    )

    assert cached == "Previously extracted X post"


@pytest.mark.asyncio
async def test_old_document_result_is_recovered_by_telegram_file_id() -> None:
    chat_id = _chat()
    await _log(chat_id, "100", content_type="document", file_id="document-file-1")
    await _cache_transcript(
        chat_id,
        "100",
        content="Previously extracted document",
        content_type="document",
    )

    cached = await context.get_cached_transcript(
        "telegram",
        chat_id,
        "102",
        chat_type="private",
        user_id="usso-1",
        workspace_id="ws-1",
        platform_file_id="document-file-1",
    )

    assert cached == "Previously extracted document"


@pytest.mark.asyncio
async def test_cached_old_x_link_skips_new_toolkit_submission() -> None:
    from apps.bots.common.urls import handle_urls_message

    event = MessageEvent(
        platform="telegram",
        chat_id="chat-cache",
        message_id="102",
        text="https://x.com/another/status/2111811360002564501?s=20",
        sender=Sender(id="member-2"),
    )
    renderer = _renderer()
    delivered = AsyncMock(return_value=DeliveryOutcome(message_id=901))
    lookup = AsyncMock(return_value="Previously extracted X post")
    ctx = _ctx(renderer)

    with (
        patch("apps.bots.common.urls.context.get_cached_link_content", lookup),
        patch("apps.bots.common.urls.classify_attachment_caption", AsyncMock(
            return_value=SimpleNamespace(kind="empty", caption=None)
        )),
        patch("apps.bots.common.urls.deliver_md_result", delivered),
        patch("apps.bots.common.urls.context.store_artifact_message", AsyncMock()),
        patch("apps.bots.common.urls._submit_async_urls", AsyncMock()) as submit,
    ):
        await handle_urls_message(
            event, ctx, event.text or "", "usso-1", "fa", workspace_id="ws-1"
        )

    submit.assert_not_awaited()
    lookup.assert_awaited_once()
    assert delivered.await_args.kwargs["result"] == "Previously extracted X post"


@pytest.mark.asyncio
async def test_transcript_is_reused_when_same_file_is_sent_again() -> None:
    chat_id = _chat()
    await _log(chat_id, "100", content_type="voice", file_id="voice-file-1")
    await _cache_transcript(chat_id, "100")
    event = _group_event(
        chat_id, message_id="102", text=f"@{BOT}", reply_to=None,
        file=_voice_ref("102", file_id="voice-file-1"),
    )
    deliver = AsyncMock(return_value=DeliveryOutcome(message_id=901))

    with (
        patch("apps.bots.common.handlers.messages.require_verified_user", _verified()),
        patch("apps.bots.common.handlers.messages.deliver_md_result", deliver),
        patch("apps.bots.common.handlers.messages.handle_file_event") as file_flow,
    ):
        await handle_message_event(event, _ctx(_renderer()))

    file_flow.assert_not_called()
    assert deliver.await_args.kwargs["result"] == TRANSCRIPT


@pytest.mark.asyncio
async def test_private_file_id_cache_respects_workspace_scope() -> None:
    chat_id = _chat()
    await _log(chat_id, "100", content_type="voice", file_id="voice-file-1")
    await _cache_transcript(chat_id, "100", user_id="usso-1", workspace_id="ws-1")

    cached = await context.get_cached_transcript(
        "telegram", chat_id, "102", chat_type="private",
        user_id="usso-2", workspace_id="ws-2", platform_file_id="voice-file-1",
    )

    assert cached is None


@pytest.mark.asyncio
async def test_inbound_log_does_not_claim_borrowed_media() -> None:
    chat_id = _chat()
    await log_inbound(_group_event(chat_id, file=_voice_ref("100")))

    row = await MessageLog.find_one({"chat_id": chat_id, "message_id": "101"})
    assert row is not None
    assert row.content_type == "text"
    assert row.file_id is None
    assert row.reply_to_message_id == "100"


# --- Transcript cache (Case A storage) ------------------------------------


@pytest.mark.asyncio
async def test_webhook_transcript_is_cached_by_voice_message() -> None:
    chat_id = _chat()
    await _cache_transcript(chat_id, "100")

    cached = await context.get_cached_transcript(
        "telegram",
        chat_id,
        "100",
        chat_type="supergroup",
        user_id="usso-1",
        workspace_id="ws-1",
    )

    assert cached == TRANSCRIPT


@pytest.mark.asyncio
async def test_cached_transcript_missing_returns_none() -> None:
    assert (
        await context.get_cached_transcript(
            "telegram", _chat(), "100", chat_type="supergroup", user_id="u"
        )
        is None
    )


@pytest.mark.asyncio
async def test_group_transcript_is_shared_with_other_members() -> None:
    chat_id = _chat()
    await _cache_transcript(chat_id, "100", user_id="usso-1", workspace_id="ws-1")

    cached = await context.get_cached_transcript(
        "telegram",
        chat_id,
        "100",
        chat_type="group",
        user_id="usso-2",
        workspace_id="ws-2",
    )

    assert cached == TRANSCRIPT


@pytest.mark.asyncio
async def test_private_transcript_stays_in_its_workspace() -> None:
    chat_id = _chat()
    await _cache_transcript(chat_id, "100", user_id="usso-1", workspace_id="ws-1")

    cached = await context.get_cached_transcript(
        "telegram",
        chat_id,
        "100",
        chat_type="private",
        user_id="usso-2",
        workspace_id="ws-2",
    )

    assert cached is None


# --- Multi-step reply-chain traversal ---------------------------------------


@pytest.mark.asyncio
async def test_group_chain_walks_member_messages_and_injects_transcript() -> None:
    chat_id = _chat()
    await _log(chat_id, "100", content_type="voice", file_id="voice-file-1")
    await _log(chat_id, "102", content="نظرتون چیه؟", reply_to="100")
    await _log(chat_id, "103", content="به نظرم خوبه", reply_to="102")
    await _cache_transcript(chat_id, "100")

    chain = await context.resolve_reply_chain(
        _group_event(chat_id, message_id="104", reply_to="103"),
        "خلاصه بحث چی بود؟",
        user_id="usso-2",
        workspace_id="ws-2",
    )

    contents = [m["content"] for m in chain.messages]
    assert TRANSCRIPT in contents[0]
    assert contents[1:] == ["نظرتون چیه؟", "به نظرم خوبه", "خلاصه بحث چی بود؟"]
    assert chain.untranscribed == []


@pytest.mark.asyncio
async def test_group_chain_reports_untranscribed_voice() -> None:
    chat_id = _chat()
    await _log(chat_id, "100", content_type="voice", file_id="voice-file-1")
    await _log(chat_id, "102", content="شنیدید؟", reply_to="100")

    chain = await context.resolve_reply_chain(
        _group_event(chat_id, message_id="103", reply_to="102"),
        "چی گفت؟",
        user_id="usso-2",
        workspace_id="ws-2",
    )

    assert [m["content"] for m in chain.messages] == ["شنیدید؟", "چی گفت؟"]
    assert len(chain.untranscribed) == 1
    media = chain.untranscribed[0]
    assert (media.message_id, media.file_id, media.content_type) == (
        "100",
        "voice-file-1",
        "voice",
    )


@pytest.mark.asyncio
async def test_group_chain_includes_transcript_once() -> None:
    chat_id = _chat()
    # voice 100 <- mention 101 <- bot transcript 900 <- question
    await _log(chat_id, "100", content_type="voice", file_id="voice-file-1")
    await _log(chat_id, "101", content=f"@{BOT}", reply_to="100")
    await _cache_transcript(chat_id, "100", delivered_id="900")

    chain = await context.resolve_reply_chain(
        _group_event(chat_id, message_id="902", reply_to="900"),
        "ساعت چند؟",
        user_id="usso-1",
        workspace_id="ws-1",
    )

    joined = "\n".join(m["content"] for m in chain.messages)
    assert joined.count(TRANSCRIPT) == 1
    assert chain.untranscribed == []


@pytest.mark.asyncio
async def test_group_chain_hides_foreign_artifact_but_keeps_visible_text() -> None:
    chat_id = _chat()
    await context.store_artifact_message(
        platform="telegram",
        platform_chat_id=chat_id,
        platform_message_id="300",
        reply_to_platform_message_id=None,
        user_id="owner",
        workspace_id="owner-ws",
        source_type="document",
        artifact_content="محتوای کامل خصوصی",
    )
    await _log(chat_id, "300", content="نتیجه آماده شد", direction="outbound")

    chain = await context.resolve_reply_chain(
        _group_event(chat_id, message_id="301", reply_to="300"),
        "این چیه؟",
        user_id="other",
        workspace_id="other-ws",
    )

    assert chain.messages == [
        {"role": "assistant", "content": "نتیجه آماده شد"},
        {"role": "user", "content": "این چیه؟"},
    ]


@pytest.mark.asyncio
async def test_private_chain_does_not_read_message_log() -> None:
    chat_id = _chat()
    await _log(chat_id, "100", content="log only")

    chain = await context.resolve_reply_chain(
        _group_event(chat_id, reply_to="100", chat_type="private"),
        "q",
        user_id="u",
        workspace_id="u",
    )

    assert chain.messages == [{"role": "user", "content": "q"}]


@pytest.mark.asyncio
async def test_chain_ignores_binary_media_download() -> None:
    renderer = AsyncMock()
    renderer.download_document = AsyncMock(return_value=b"OggS\x00\x02\xff\xfe")

    messages = await context.build_reply_chain_messages(
        _group_event(_chat(), reply_to="100", chat_type="private"),
        "q",
        renderer=renderer,
    )

    assert messages == [{"role": "user", "content": "q"}]


@pytest.mark.asyncio
async def test_chain_stops_on_reply_cycle() -> None:
    chat_id = _chat()
    await _log(chat_id, "1", content="a", reply_to="2")
    await _log(chat_id, "2", content="b", reply_to="1")

    chain = await context.resolve_reply_chain(
        _group_event(chat_id, message_id="3", reply_to="2"), "q"
    )

    assert [m["content"] for m in chain.messages] == ["a", "b", "q"]


@pytest.mark.asyncio
async def test_chat_completion_uses_prebuilt_messages() -> None:
    complete = AsyncMock(return_value="ok")
    prebuilt = [{"role": "user", "content": "with chain"}]
    with (
        patch("apps.bots.common.context.CompletionClient.complete", complete),
        patch(
            "apps.bots.common.context.build_reply_chain_messages", AsyncMock()
        ) as build,
    ):
        await context.chat_completion(
            MessageEvent(), "ignored", messages=prebuilt, usso_uid="u"
        )

    build.assert_not_awaited()
    assert complete.await_args.args[0] == prebuilt


# --- Pure transcription request detection (Case C) --------------------------


@pytest.mark.parametrize(
    "caption",
    ["", "بنویس", "اینو بنویس", "لطفا متنشو بنویس", "متنش رو بده", "transcribe this"],
)
def test_transcription_requests(caption: str) -> None:
    assert is_transcription_request(caption)


@pytest.mark.parametrize(
    "caption",
    ["چی گفت؟", "خلاصه کن", "درباره چی حرف زد", "what did he say?"],
)
def test_questions_are_not_transcription_requests(caption: str) -> None:
    assert not is_transcription_request(caption)


# --- Handler routing ---------------------------------------------------------


def _ctx(renderer: object) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test_bot",
        platform="telegram",
        renderer=renderer,  # type: ignore[arg-type]
        capabilities=PlatformCapabilities(),
        bot_username=BOT,
    )


def _renderer() -> AsyncMock:
    renderer = AsyncMock()
    renderer.send_text.return_value = SimpleNamespace(id=150)
    return renderer


def _verified() -> AsyncMock:
    bot_user = BotUser(user_id="usso-2", telegram_workspace_id="ws-2")
    return AsyncMock(return_value=("usso-2", bot_user))


@pytest.mark.asyncio
async def test_case_a_transcription_request_reuses_cached_transcript() -> None:
    chat_id = _chat()
    await _cache_transcript(chat_id, "100")
    deliver = AsyncMock(return_value=DeliveryOutcome(message_id=777))
    event = _group_event(chat_id, text=f"@{BOT} اینو بنویس", file=_voice_ref("100"))

    with (
        patch("apps.bots.common.handlers.messages.require_verified_user", _verified()),
        patch("apps.bots.common.handlers.messages.deliver_md_result", deliver),
        patch("apps.bots.common.handlers.messages.handle_file_event") as file_flow,
    ):
        await handle_message_event(event, _ctx(_renderer()))

    file_flow.assert_not_called()
    assert deliver.await_args.kwargs["result"] == TRANSCRIPT
    assert deliver.await_args.kwargs["include_actions"] is True
    stored = await Message.find_one({
        "platform_chat_id": chat_id,
        "platform_message_id": "777",
    })
    assert stored is not None
    assert stored.meta_data["media_message_id"] == "100"
    assert stored.workspace_id == "ws-2"


@pytest.mark.asyncio
async def test_case_a_question_is_answered_from_cached_transcript() -> None:
    chat_id = _chat()
    await _cache_transcript(chat_id, "100")
    deliver = AsyncMock(return_value=DeliveryOutcome(message_id=778))
    answer = AsyncMock(return_value="ساعت ده")
    event = _group_event(chat_id, text=f"@{BOT} چی گفت؟", file=_voice_ref("100"))

    with (
        patch("apps.bots.common.handlers.messages.require_verified_user", _verified()),
        patch("apps.bots.common.handlers.messages.deliver_md_result", deliver),
        patch(
            "apps.bots.common.handlers.messages.context.extracted_content_completion",
            answer,
        ),
        patch("apps.bots.common.handlers.messages.handle_file_event") as file_flow,
    ):
        await handle_message_event(event, _ctx(_renderer()))

    file_flow.assert_not_called()
    assert answer.await_args.args == (TRANSCRIPT, "چی گفت؟")
    assert deliver.await_args.kwargs["result"] == "ساعت ده"
    # Owner rule 2026-11-04: an answer to a question keeps its buttons too.
    assert deliver.await_args.kwargs["include_actions"] is True


@pytest.mark.asyncio
async def test_case_b_untranscribed_voice_question_becomes_prompt() -> None:
    event = _group_event(_chat(), text=f"@{BOT} چی گفت؟", file=_voice_ref("100"))
    file_flow = AsyncMock()

    with (
        patch("apps.bots.common.handlers.messages.require_verified_user", _verified()),
        patch("apps.bots.common.handlers.messages.handle_file_event", file_flow),
    ):
        await handle_message_event(event, _ctx(_renderer()))

    kwargs = file_flow.await_args.kwargs
    assert kwargs["user_prompt"] == "چی گفت؟"
    assert kwargs["event"].file.file_id == "voice-file-1"


@pytest.mark.asyncio
async def test_case_c_untranscribed_voice_request_delivers_plain_transcript() -> None:
    event = _group_event(_chat(), text=f"@{BOT} اینو بنویس", file=_voice_ref("100"))
    file_flow = AsyncMock()

    with (
        patch("apps.bots.common.handlers.messages.require_verified_user", _verified()),
        patch("apps.bots.common.handlers.messages.handle_file_event", file_flow),
    ):
        await handle_message_event(event, _ctx(_renderer()))

    kwargs = file_flow.await_args.kwargs
    assert kwargs["user_prompt"] is None
    assert kwargs["caption_metadata"] is None


@pytest.mark.asyncio
async def test_deep_untranscribed_voice_is_transcribed_to_answer() -> None:
    chat_id = _chat()
    await _log(chat_id, "100", content_type="voice", file_id="voice-file-1")
    await _log(chat_id, "102", content="کسی گوش داد؟", reply_to="100")
    file_flow = AsyncMock()
    completion = AsyncMock()
    event = _group_event(
        chat_id, message_id="103", text=f"@{BOT} چی گفت؟", reply_to="102"
    )

    with (
        patch("apps.bots.common.handlers.messages.require_verified_user", _verified()),
        patch("apps.bots.common.handlers.messages.handle_file_event", file_flow),
        patch("apps.bots.common.handlers.messages.context.chat_completion", completion),
    ):
        await handle_message_event(event, _ctx(_renderer()))

    completion.assert_not_awaited()
    kwargs = file_flow.await_args.kwargs
    borrowed = kwargs["event"]
    assert borrowed.file.file_id == "voice-file-1"
    assert media_source_message_id(borrowed) == "100"
    assert borrowed.content_type == "voice"
    assert "چی گفت؟" in kwargs["user_prompt"]
    assert "کسی گوش داد؟" in kwargs["user_prompt"]


@pytest.mark.asyncio
async def test_deep_transcribed_voice_answers_from_chain() -> None:
    chat_id = _chat()
    await _log(chat_id, "100", content_type="voice", file_id="voice-file-1")
    await _log(chat_id, "102", content="کسی گوش داد؟", reply_to="100")
    await _cache_transcript(chat_id, "100")
    completion = AsyncMock(return_value="گفت جلسه ساعت ده است")
    event = _group_event(
        chat_id, message_id="103", text=f"@{BOT} چی گفت؟", reply_to="102"
    )

    with (
        patch("apps.bots.common.handlers.messages.require_verified_user", _verified()),
        patch("apps.bots.common.handlers.messages.handle_file_event") as file_flow,
        patch("apps.bots.common.handlers.messages.context.chat_completion", completion),
        patch(
            "apps.bots.common.handlers.messages.deliver_md_result",
            AsyncMock(return_value=DeliveryOutcome(message_id=779)),
        ),
    ):
        await handle_message_event(event, _ctx(_renderer()))

    file_flow.assert_not_called()
    messages = completion.await_args.kwargs["messages"]
    assert TRANSCRIPT in messages[0]["content"]
    assert messages[-1] == {"role": "user", "content": "چی گفت؟"}


@pytest.mark.asyncio
async def test_telegram_renderer_downloads_chain_media_by_file_id() -> None:
    from apps.bots.telegram.renderer import KurigramEventRenderer

    client = AsyncMock()
    client.download_media = AsyncMock(return_value=b"voice-bytes")
    renderer = KurigramEventRenderer(client, BOT)
    ref = _voice_ref("100")
    ref.metadata["download_by_file_id"] = True

    result = await renderer.download_attached_file(
        MessageEvent(platform="telegram", raw=None, file=ref)
    )

    assert result == (b"voice-bytes", "voice.ogg")
    assert client.download_media.await_args.args[0] == "voice-file-1"


@pytest.mark.asyncio
async def test_captioned_voice_in_message_store_resolves_to_transcript() -> None:
    chat_id = _chat()
    # A member sent the voice with an "@bot" caption: the caption trail is a
    # Message record that owns the media itself.
    await context.store_message(
        platform="telegram",
        platform_chat_id=chat_id,
        platform_message_id="100",
        role="user",
        content="جلسه امروز",
        user_id="usso-1",
        workspace_id="ws-1",
        content_type="voice",
        meta_data={
            "platform_file_id": "voice-file-1",
            "file_name": "voice.ogg",
            "media_message_id": "100",
        },
    )

    pending = await context.resolve_reply_chain(
        _group_event(chat_id, reply_to="100"),
        "q",
        user_id="usso-1",
        workspace_id="ws-1",
    )
    await _cache_transcript(chat_id, "100")
    resolved = await context.resolve_reply_chain(
        _group_event(chat_id, reply_to="100"),
        "q",
        user_id="usso-1",
        workspace_id="ws-1",
    )

    assert pending.untranscribed[0].file_id == "voice-file-1"
    assert pending.messages[0]["content"] == "جلسه امروز"
    assert resolved.untranscribed == []
    assert resolved.messages[0]["content"].startswith("جلسه امروز")
    assert TRANSCRIPT in resolved.messages[0]["content"]


@pytest.mark.asyncio
async def test_chain_depth_is_capped() -> None:
    chat_id = _chat()
    depth = context.MAX_REPLY_CHAIN_DEPTH + 5
    for i in range(1, depth + 1):
        await _log(
            chat_id, str(i), content=f"m{i}", reply_to=str(i - 1) if i > 1 else None
        )

    chain = await context.resolve_reply_chain(
        _group_event(chat_id, message_id="999", reply_to=str(depth)), "q"
    )

    assert len(chain.messages) == context.MAX_REPLY_CHAIN_DEPTH + 1
    assert chain.messages[-2]["content"] == f"m{depth}"


@pytest.mark.asyncio
async def test_case_a_question_without_credit_reports_credit_failure() -> None:
    from apps.ai.clients import InsufficientCreditsError

    chat_id = _chat()
    await _cache_transcript(chat_id, "100")
    deliver = AsyncMock(return_value=DeliveryOutcome(message_id=780))
    event = _group_event(chat_id, text=f"@{BOT} چی گفت؟", file=_voice_ref("100"))

    with (
        patch("apps.bots.common.handlers.messages.require_verified_user", _verified()),
        patch("apps.bots.common.handlers.messages.deliver_md_result", deliver),
        patch(
            "apps.bots.common.handlers.messages.context.extracted_content_completion",
            AsyncMock(side_effect=InsufficientCreditsError()),
        ),
    ):
        await handle_message_event(event, _ctx(_renderer()))

    from utils.i18n import text

    assert deliver.await_args.kwargs["result"] == text(
        "messages.insufficient_credits", locale="fa"
    )
