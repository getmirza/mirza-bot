"""Source line, chapter links and the original behind "full raw text"."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from apps.ai import routes
from apps.bots.common import context
from apps.bots.common.callbacks import chat as chat_callbacks
from apps.bots.common.source_line import (
    duration_text,
    link_chapter_times,
    origin_url_for,
    source_line,
)

YT = "https://youtu.be/M7RyLL-H4os"


def test_origin_url_drops_tracking_query_and_unknown_schemes() -> None:
    assert origin_url_for("https://youtu.be/M7RyLL-H4os?is=E8nt") == YT
    assert (
        origin_url_for("https://www.youtube.com/watch?v=M7RyLL-H4os&t=9") == YT
    )
    assert origin_url_for("https://x.com/a/status/1?s=20") == "https://x.com/a/status/1"
    assert origin_url_for("ftp://x/y") is None
    # Private or tokened links are never shown on a forwardable message.
    assert origin_url_for("https://drive.google.com/uc?id=1&token=s") is None
    assert origin_url_for("https://user:pw@example.com/a.mp3") is None
    assert origin_url_for("https://x.com/a/status/1(2)") == "https://x.com/a/status/1%282%29"
    assert origin_url_for(None) is None


def test_duration_text_in_persian_and_english() -> None:
    assert duration_text(1878.0, "fa") == "۳۱ دقیقه"
    assert duration_text(4800, "fa") == "۱ ساعت و ۲۰ دقیقه"
    assert duration_text(20, "fa") == "۱ دقیقه"
    assert duration_text(4800, "en") == "1 h 20 min"
    assert duration_text(None, "fa") is None
    assert duration_text(0, "fa") is None


def test_source_line_for_link_voice_and_unknown_source() -> None:
    assert (
        source_line("youtube", url=YT, duration_seconds=1878, locale="fa")
        == f"منبع: [یوتیوب · ۳۱ دقیقه]({YT})"
    )
    assert (
        source_line("voice", url=None, duration_seconds=180, locale="fa")
        == "منبع: ویس · ۳ دقیقه"
    )
    assert (
        source_line("youtube", url=YT, duration_seconds=None, locale="en")
        == f"Source: [YouTube]({YT})"
    )
    # Text, photos and unknown kinds say nothing about a source.
    # A file kind never links, even when an address was recorded.
    assert (
        source_line("audio", url="https://x.com/a/status/1", duration_seconds=60, locale="fa")
        == "منبع: فایل صوتی · ۱ دقیقه"
    )
    assert source_line("text", url=None, duration_seconds=5, locale="fa") is None
    assert source_line(None, url=None, duration_seconds=5, locale="fa") is None


def test_chapter_times_link_to_the_moment_for_youtube_only() -> None:
    text = "- Intro (0:00)\n- Money (2:21)\n- End (1:02:03)"
    linked = link_chapter_times(text, YT)
    assert f"[(0:00)]({YT}?t=0)" in linked
    assert f"[(2:21)]({YT}?t=141)" in linked
    assert f"[(1:02:03)]({YT}?t=3723)" in linked
    assert link_chapter_times(text, "https://x.com/a/status/1") == text
    assert link_chapter_times(text, None) == text
    # A key moment's span links to where it starts.
    span = link_chapter_times("- نکته (2:12 – 5:24)", YT)
    assert span == f"- نکته [(2:12 – 5:24)]({YT}?t=132)"
    # A time inside a sentence is not the item's own time.
    inside = "- He cites John (3:16) twice (10:30)\n- Next (4:00)"
    linked = link_chapter_times(inside, YT)
    assert "[(3:16)]" not in linked
    assert f"[(10:30)]({YT}?t=630)" in linked
    assert f"[(4:00)]({YT}?t=240)" in linked


@pytest.mark.asyncio
async def test_summary_opens_with_title_then_source_line(monkeypatch) -> None:
    async def topic(*_a, **_k):
        return "انویدیا"

    monkeypatch.setattr("apps.bots.common.titles.suggest_result_title", topic)
    result = await routes._with_action_title(
        "متن خلاصه",
        action_name="summarize",
        locale="fa",
        user_id="u",
        workspace_id=None,
        meta={
            "origin_content_type": "youtube",
            "origin_url": YT,
            "source_duration_seconds": 1878,
        },
    )
    assert result.startswith(f"# خلاصه: انویدیا\nمنبع: [یوتیوب · ۳۱ دقیقه]({YT})\n\n")
    assert result.endswith("متن خلاصه")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "heading", "source"),
    [
        (
            "Block is organizing around shared AI-accessible knowledge.",
            "# Summary: Block",
            f"Source: [YouTube · 31 min]({YT})",
        ),
        ("متن خلاصه", "# خلاصه: Block", f"منبع: [یوتیوب · ۳۱ دقیقه]({YT})"),
    ],
)
async def test_summary_labels_follow_the_language_of_the_text(
    monkeypatch, body, heading, source
) -> None:
    """Owner, 12 Dec: an English summary opened with «خلاصه:» and «منبع:»."""

    async def topic(*_a, **_k):
        return "Block"

    monkeypatch.setattr("apps.bots.common.titles.suggest_result_title", topic)
    result = await routes._with_action_title(
        body,
        action_name="summarize",
        locale="fa",
        user_id="u",
        workspace_id=None,
        meta={
            "origin_content_type": "youtube",
            "origin_url": YT,
            "source_duration_seconds": 1878,
        },
    )
    assert result.startswith(f"{heading}\n{source}\n\n")


def test_a_persian_text_full_of_latin_terms_keeps_persian_labels() -> None:
    """Owner, 12 Dec: Persian words count, not letters (API and function names)."""
    from apps.bots.common.actions import label_locale_for

    text = "ویدئو درباره‌ی authentication و authorization و middleware و deployment است."
    assert label_locale_for(text, "fa") == "fa"
    assert label_locale_for("Using the API with a few کلمه here", "fa") == "en"


@pytest.mark.asyncio
async def test_only_summaries_get_a_source_line_and_chapters_get_links(
    monkeypatch,
) -> None:
    async def topic(*_a, **_k):
        return "موضوع"

    monkeypatch.setattr("apps.bots.common.titles.suggest_result_title", topic)
    meta = {"origin_content_type": "youtube", "origin_url": YT}
    notes = await routes._with_action_title(
        "- یک (2:21)",
        action_name="outline",
        locale="fa",
        user_id="u",
        workspace_id=None,
        meta=meta,
    )
    assert "منبع:" not in notes
    assert f"[(2:21)]({YT}?t=141)" in notes


def _artifact(**meta) -> SimpleNamespace:
    derived = meta.pop("derived", False)
    return SimpleNamespace(
        id=meta.pop("id", "a1"),
        user_id="u",
        workspace_id="w",
        content=meta.pop("content", "متن"),
        meta_data={"derived": derived, **meta},
    )


@pytest.mark.asyncio
async def test_original_of_a_summary_is_found_by_its_recorded_source(
    monkeypatch,
) -> None:
    summary = _artifact(derived=True, source_artifact_id="orig", content="خلاصه")
    original = _artifact(id="orig", content="متن کامل")

    async def by_message(*_a, **_k):
        return summary

    async def get(artifact_id):
        return {"orig": original}.get(artifact_id)

    monkeypatch.setattr(context, "get_artifact_by_platform_message", by_message)
    monkeypatch.setattr(context.models.Artifact, "get", staticmethod(get))
    found = await context.get_original_artifact(
        "bale", "1", "4352", user_id="u", workspace_id="w"
    )
    assert found is original


@pytest.mark.asyncio
async def test_original_of_an_old_summary_follows_the_reply_chain(
    monkeypatch,
) -> None:
    by_id = {
        "4352": _artifact(derived=True, content="خلاصه"),
        "4350": _artifact(content="متن کامل"),
    }

    async def artifact_for(_p, _c, message_id, **_k):
        return by_id.get(message_id)

    async def message_for(_p, _c, message_id, **_k):
        replies = {"4352": "4350"}
        return SimpleNamespace(reply_to_platform_message_id=replies.get(message_id))

    monkeypatch.setattr(context, "get_artifact_by_platform_message", artifact_for)
    monkeypatch.setattr(context, "get_message_by_platform_id", message_for)
    found = await context.get_original_artifact(
        "bale", "1", "4352", user_id="u", workspace_id="w"
    )
    assert found.content == "متن کامل"


@pytest.mark.asyncio
async def test_original_is_never_the_result_itself(monkeypatch) -> None:
    async def artifact_for(*_a, **_k):
        return _artifact(derived=True, content="خلاصه")

    async def message_for(*_a, **_k):
        return SimpleNamespace(reply_to_platform_message_id=None)

    monkeypatch.setattr(context, "get_artifact_by_platform_message", artifact_for)
    monkeypatch.setattr(context, "get_message_by_platform_id", message_for)
    assert (
        await context.get_original_artifact(
            "bale", "1", "9", user_id="u", workspace_id="w"
        )
        is None
    )


@pytest.mark.asyncio
async def test_original_refuses_a_source_of_another_account(monkeypatch) -> None:
    summary = _artifact(derived=True, source_artifact_id="orig")
    foreign = _artifact(id="orig", content="دیگری")
    foreign.user_id = "someone-else"

    async def by_message(*_a, **_k):
        return summary

    async def get(_artifact_id):
        return foreign

    async def message_for(*_a, **_k):
        return SimpleNamespace(reply_to_platform_message_id=None)

    monkeypatch.setattr(context, "get_artifact_by_platform_message", by_message)
    monkeypatch.setattr(context, "get_message_by_platform_id", message_for)
    monkeypatch.setattr(context.models.Artifact, "get", staticmethod(get))
    assert (
        await context.get_original_artifact(
            "bale", "1", "4352", user_id="u", workspace_id="w"
        )
        is None
    )


def test_action_facts_name_the_original_and_carry_its_address() -> None:
    youtube = _artifact(
        id="orig", origin_url=YT, duration_seconds=1878.0, origin_content_type="youtube"
    )
    assert chat_callbacks._source_facts(youtube) == {
        "source_artifact_id": "orig",
        "origin_url": YT,
        "source_duration_seconds": 1878.0,
    }
    summary = _artifact(derived=True, source_artifact_id="orig", origin_url=YT)
    assert chat_callbacks._source_facts(summary)["source_artifact_id"] == "orig"
    old_summary = _artifact(derived=True)
    assert "source_artifact_id" not in chat_callbacks._source_facts(old_summary)
    assert chat_callbacks._source_facts(None) == {}


@pytest.mark.asyncio
async def test_original_of_auto_made_notes_is_the_notes_artifact(monkeypatch) -> None:
    notes = _artifact(derived=True, auto_structured=True, content="متن کامل")

    async def artifact_for(*_a, **_k):
        return notes

    monkeypatch.setattr(context, "get_artifact_by_platform_message", artifact_for)
    found = await context.get_original_artifact(
        "telegram", "1", "9", user_id="u", workspace_id=None
    )
    assert found is notes


@pytest.mark.asyncio
async def test_reply_chain_finds_messages_stored_without_a_workspace(
    monkeypatch,
) -> None:
    by_id = {
        "2": _artifact(derived=True, content="خلاصه"),
        "1": _artifact(content="متن کامل"),
    }

    async def artifact_for(_p, _c, message_id, **_k):
        return by_id.get(message_id)

    async def message_for(_p, _c, message_id, **kwargs):
        # Stored under the user, not under a workspace id.
        if "workspace_id" in kwargs:
            return None
        return SimpleNamespace(
            reply_to_platform_message_id={"2": "1"}.get(message_id)
        )

    monkeypatch.setattr(context, "get_artifact_by_platform_message", artifact_for)
    monkeypatch.setattr(context, "get_message_by_platform_id", message_for)
    found = await context.get_original_artifact(
        "telegram", "1", "2", user_id="u", workspace_id=None
    )
    assert found.content == "متن کامل"


def test_timed_results_reply_to_the_media_so_times_are_tappable() -> None:
    voice = _artifact(media_message_id="77")
    assert chat_callbacks._media_reply_target(voice, "outline") == "77"
    assert chat_callbacks._media_reply_target(voice, "highlights") == "77"
    # Other results and link sources reply where they did.
    assert chat_callbacks._media_reply_target(voice, "summarize") is None
    assert chat_callbacks._media_reply_target(_artifact(), "outline") is None
    assert chat_callbacks._media_reply_target(None, "outline") is None
    # A time taps only on Telegram; Bale keeps the normal reply.
    assert chat_callbacks._media_reply_target(voice, "outline", "bale") is None


class _CopyRenderer:
    platform = "telegram"

    def __init__(self, error: Exception | None = None) -> None:
        self.copies: list[dict] = []
        self.deleted: list = []
        self.error = error

    async def copy_message(self, from_chat, message_id, to_chat, **kwargs):
        if self.error:
            raise self.error
        self.copies.append(
            {"from": from_chat, "id": message_id, "to": to_chat, **kwargs}
        )
        return SimpleNamespace(id=901)

    async def delete_message(self, chat_id, message_id) -> None:
        self.deleted.append(message_id)


async def _timed_caption(renderer, result: str):
    from unittest.mock import AsyncMock, patch

    from apps.bots.common import delivery

    delivery._set_button_facts(
        result=result,
        content_type="promptic",
        derived=False,
        source_kind="voice",
        quiz_button=None,
        action_name="outline",
        auto_structured=False,
        duration_seconds=100.0,
        provider_meta=None,
        task_uid="t1",
        platform="telegram",
    )
    with (
        patch("apps.ai.delivery_ledger.note_part", AsyncMock()),
        patch.object(
            delivery.MediaClient,
            "upload_with_id",
            AsyncMock(return_value=("http://m/f", "fid")),
        ),
    ):
        return await delivery._deliver_timed_caption(
            renderer,
            chat_id=5,
            media_message_id=77,
            result=result,
            content_type="promptic",
            user_id="u",
            workspace_id=None,
            file_name_hint=None,
            processing_message_id=88,
            artifact_id=None,
        )


@pytest.mark.asyncio
async def test_timed_result_is_the_caption_of_the_users_own_media() -> None:
    renderer = _CopyRenderer()
    outcome = await _timed_caption(renderer, "# سرفصل‌ها: موضوع\n\n- یک (0:00)\n- دو (0:26)")
    assert outcome.message_id == 901
    copy = renderer.copies[0]
    assert (copy["from"], copy["id"], copy["to"]) == (5, 77, 5)
    assert copy["html"] is True
    assert "(0:26)" in copy["caption"]
    assert copy["inline_keyboard"] is not None  # the result buttons stay
    assert renderer.deleted == [88]  # the "working on it" message goes


@pytest.mark.asyncio
async def test_a_result_too_long_for_a_caption_replies_with_text_instead() -> None:
    renderer = _CopyRenderer()
    long = "\n".join(f"- فصل شمارهٔ {i} با عنوانی نسبتاً بلند ({i}:00)" for i in range(40))
    assert await _timed_caption(renderer, long) is None
    assert renderer.copies == []


@pytest.mark.asyncio
async def test_a_media_telegram_will_not_caption_falls_back_to_text() -> None:
    renderer = _CopyRenderer(error=RuntimeError("MEDIA_CAPTION_TOO_LONG"))
    assert await _timed_caption(renderer, "- یک (0:00)") is None
    assert renderer.deleted == []  # nothing was delivered: the fallback does it


@pytest.mark.asyncio
async def test_round_video_without_a_kept_caption_is_removed_and_text_is_used() -> None:
    renderer = _CopyRenderer()
    original = renderer.copy_message

    async def no_caption(*a, **k):
        sent = await original(*a, **k)
        sent.caption = None
        return sent

    renderer.copy_message = no_caption
    assert await _timed_caption(renderer, "- یک (0:00)") is None
    assert renderer.deleted == [901]  # the bare copy is taken back


@pytest.mark.asyncio
async def test_the_wrapper_passes_the_media_to_the_caption_path() -> None:
    """The route calls deliver_md_result; the media id must reach the copy."""
    from unittest.mock import AsyncMock, patch

    from apps.bots.common import delivery

    renderer = _CopyRenderer()
    with (
        patch("apps.ai.delivery_ledger.note_part", AsyncMock()),
        patch.object(
            delivery.MediaClient,
            "upload_with_id",
            AsyncMock(return_value=("http://m/f", "fid")),
        ),
    ):
        outcome = await delivery.deliver_md_result(
            renderer,
            chat_id=5,
            message_id=77,
            result="# سرفصل‌ها: موضوع\n\n- یک (0:00)",
            content_type="promptic",
            user_id="u",
            action_name="outline",
            source_kind="voice",
            include_actions=True,
            processing_message_id=88,
            caption_media_message_id=77,
        )
    assert outcome.message_id == 901
    assert renderer.copies and renderer.copies[0]["id"] == 77


@pytest.mark.asyncio
async def test_a_free_tier_result_keeps_its_notice_on_the_normal_path() -> None:
    from unittest.mock import AsyncMock, patch

    from apps.bots.common import delivery

    renderer = _CopyRenderer()
    with patch.object(
        delivery, "_deliver_timed_caption", AsyncMock(return_value=None)
    ) as caption:
        try:
            await delivery.deliver_md_result(
                renderer,
                chat_id=5,
                message_id=77,
                result="- یک (0:00)",
                content_type="promptic",
                user_id="u",
                action_name="outline",
                source_kind="voice",
                free_fallback=True,
                caption_media_message_id=77,
            )
        except Exception:
            pass  # the normal path needs a full renderer; only the branch matters
    caption.assert_not_awaited()
