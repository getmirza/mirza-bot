"""Tests for the "highlight video" button under a video's key moments."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common import highlight_clip, keyboards
from apps.bots.common.events import CallbackEvent, Sender
from apps.bots.common.handler_context import BotRuntimeContext, PlatformCapabilities
from apps.bots.common.highlight_clip import (
    HighlightClipError,
    handle_clip_callback,
    moment_times,
    wants_clip_button,
)
from server.config import Settings

MOMENTS = "- شروع بحث (0:10 – 0:28)\n- تصمیم قیمت (1:05 – 1:40)\n- جمع‌بندی (1:02:03)"


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _event(data: str = "clip:highlights") -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        callback_id="cb1",
        data=data,
        sender=Sender(id=9),
        metadata={},
    )


async def _write(url: str, path) -> None:
    path.write_bytes(b"mp4")


def _artifact(content: str = MOMENTS, uid: str | None = "tr-1") -> SimpleNamespace:
    meta = {"timed_source_uid": uid} if uid else {}
    return SimpleNamespace(content=content, meta_data=meta)


def _patches(artifact: object | None):
    bot_user = MagicMock(preferred_language="fa", telegram_workspace_id="ws1")
    return (
        patch.object(
            highlight_clip,
            "require_verified_callback",
            AsyncMock(return_value=("u1", bot_user)),
        ),
        patch.object(
            highlight_clip,
            "get_artifact_by_platform_message",
            AsyncMock(return_value=artifact),
        ),
    )


class TestTimes:
    def test_each_moment_has_its_start_and_its_end(self) -> None:
        assert moment_times(MOMENTS) == [
            {"start": 10.0, "end": 28.0},
            {"start": 65.0, "end": 100.0},
            {"start": 3723.0, "end": None},  # an old result: one time only
        ]

    def test_a_time_inside_a_sentence_is_not_a_moment(self) -> None:
        assert moment_times("- سوره (3:16) را خواند و گفت (4:00)\n- بدون زمان") == [
            {"start": 240.0, "end": None}
        ]

    def test_no_times_no_moments(self) -> None:
        assert moment_times("") == []
        assert moment_times("- یک\n- دو") == []


class TestWhoGetsTheButton:
    def _wants(self, **kw: object) -> bool:
        base = {
            "action_name": "highlights",
            "source_kind": "video",
            "result": MOMENTS,
            "user_id": "u1",
        }
        with patch.object(Settings, "highlight_clip_users", "u1,u2"):
            return wants_clip_button(**{**base, **kw})  # type: ignore[arg-type]

    def test_listed_user_with_timed_moments_of_a_video(self) -> None:
        assert self._wants()

    @pytest.mark.parametrize(
        "change",
        [
            {"user_id": "u9"},
            {"user_id": None},
            {"action_name": "outline"},
            {"action_name": "summarize"},
            {"source_kind": "voice"},
            {"source_kind": "youtube"},
            {"source_kind": "x_video"},
            {"result": "- بدون زمان"},
        ],
    )
    def test_everyone_else_does_not(self, change: dict) -> None:
        assert not self._wants(**change)

    def test_nobody_until_the_list_is_set(self) -> None:
        with patch.object(Settings, "highlight_clip_users", ""):
            assert not wants_clip_button(
                action_name="highlights",
                source_kind="video",
                result=MOMENTS,
                user_id="u1",
            )


class TestKeyboard:
    def test_the_button_leads_the_keyboard_when_asked(self) -> None:
        rows = keyboards.md_result_keyboard("promptic", clip_button=True).rows
        assert rows[0][0].callback_data == "clip:highlights"

    def test_it_is_absent_by_default(self) -> None:
        rows = keyboards.md_result_keyboard("promptic").rows
        assert all(b.callback_data != "clip:highlights" for r in rows for b in r)


@pytest.fixture(autouse=True)
def _claims():
    from apps.bots.common import action_requests

    with (
        patch.object(action_requests, "claim", AsyncMock(return_value=True)) as claim,
        patch.object(action_requests, "release", AsyncMock()) as release,
    ):
        claim.release = release  # type: ignore[attr-defined]
        yield claim


class TestReelChapters:
    def test_sentences_follow_the_same_order_as_the_times(self) -> None:
        from apps.bots.common.highlight_clip import moment_sentences

        assert moment_sentences(MOMENTS) == ["شروع بحث", "تصمیم قیمت", "جمع‌بندی"]

    def test_the_list_uses_the_reel_times_and_skips_dropped_moments(self) -> None:
        from apps.bots.common.highlight_clip import reel_chapters

        out = reel_chapters(["الف <b>", "ب", "ج"], [0.4, None, 3725.0])
        assert out == "0:00 — الف &lt;b&gt;\n1:02:05 — ج"

    def test_no_offsets_no_list(self) -> None:
        from apps.bots.common.highlight_clip import reel_chapters

        assert reel_chapters(["الف"], None) == ""


class TestCallback:
    async def test_the_list_of_moments_replies_to_the_sent_video(self) -> None:
        renderer = AsyncMock()
        renderer.send_video.return_value = SimpleNamespace(id=77)
        verified, artifact = _patches(_artifact())
        with (
            verified,
            artifact,
            patch.object(Settings, "highlight_clip_users", "u1"),
            patch.object(
                highlight_clip,
                "request_clip",
                AsyncMock(
                    return_value={
                        "url": "u", "filename": "h.mp4",
                        "offsets": [0.4, 20.0, None],
                    }
                ),
            ),
            patch.object(highlight_clip, "download_to_file", AsyncMock(side_effect=_write)),
        ):
            await handle_clip_callback("clip:highlights", _event(), _ctx(renderer), "fa")
        last = renderer.send_text.await_args
        assert last.kwargs["reply_to"] == 77
        assert last.args[1] == "0:00 — شروع بحث\n0:20 — تصمیم قیمت"

    async def test_a_failed_list_does_not_hide_that_the_video_was_sent(self) -> None:
        renderer = AsyncMock()
        renderer.send_video.return_value = SimpleNamespace(id=77)
        renderer.send_text.side_effect = [None, RuntimeError("x")]
        verified, artifact = _patches(_artifact())
        with (
            verified,
            artifact,
            patch.object(Settings, "highlight_clip_users", "u1"),
            patch.object(
                highlight_clip,
                "request_clip",
                AsyncMock(return_value={"url": "u", "offsets": [0.4, 1.0, 2.0]}),
            ),
            patch.object(highlight_clip, "download_to_file", AsyncMock(side_effect=_write)),
        ):
            await handle_clip_callback("clip:highlights", _event(), _ctx(renderer), "fa")
        sent_texts = [c.args[1] for c in renderer.send_text.await_args_list]
        assert not any("clip_send_failed" in t or "نتونستم" in t for t in sent_texts[1:])

    async def test_a_renderer_without_video_sends_the_cut_as_a_file(self) -> None:
        # Bale has no video send: the cut goes out as a file, with its moments.
        renderer = SimpleNamespace(
            send_text=AsyncMock(),
            send_document=AsyncMock(return_value=SimpleNamespace(message_id=88)),
        )
        verified, artifact = _patches(_artifact())
        with (
            verified,
            artifact,
            patch.object(Settings, "highlight_clip_users", "u1"),
            patch.object(
                highlight_clip,
                "request_clip",
                AsyncMock(
                    return_value={
                        "url": "u", "filename": "h.mp4",
                        "offsets": [0.4, 20.0, None],
                    }
                ),
            ),
            patch.object(highlight_clip, "download_to_file", AsyncMock(side_effect=_write)),
        ):
            await handle_clip_callback("clip:highlights", _event(), _ctx(renderer), "fa")
        doc = renderer.send_document.await_args
        assert doc.args[1] == b"mp4" and doc.args[2] == "h.mp4"
        assert renderer.send_text.await_args.kwargs["reply_to"] == 88

    async def test_other_callbacks_are_ignored(self) -> None:
        assert not await handle_clip_callback(
            "audio:get", _event("audio:get"), _ctx(AsyncMock()), "fa"
        )

    async def test_sends_the_cut_as_a_playable_video(self) -> None:
        renderer = AsyncMock()
        verified, artifact = _patches(_artifact())
        with (
            verified,
            artifact,
            patch.object(Settings, "highlight_clip_users", "u1"),
            patch.object(
                highlight_clip,
                "request_clip",
                AsyncMock(
                    return_value={
                        "url": "http://m/f",
                        "filename": "h.mp4",
                        "usage_amount": 1.0,
                    }
                ),
            ) as request,
            patch.object(highlight_clip, "download_to_file", AsyncMock(side_effect=_write)),
        ):
            assert await handle_clip_callback(
                "clip:highlights", _event(), _ctx(renderer), "fa"
            )
        request.assert_awaited_once_with("tr-1", moment_times(MOMENTS), "u1")
        args = renderer.send_video.await_args
        assert args.args[0] == 1 and args.args[2] == "h.mp4"
        assert str(args.args[1]).endswith("reel.mp4")  # a file on disk, not bytes
        assert args.kwargs["reply_to"] == 2
        assert "1" in args.kwargs["caption"]  # the price is told after the work

    async def test_a_send_failure_after_the_cut_is_told_not_swallowed(self) -> None:
        renderer = AsyncMock()
        renderer.send_video.side_effect = RuntimeError("telegram down")
        verified, artifact = _patches(_artifact())
        with (
            verified,
            artifact,
            patch.object(Settings, "highlight_clip_users", "u1"),
            patch.object(
                highlight_clip,
                "request_clip",
                AsyncMock(return_value={"url": "http://m/f", "filename": "h.mp4"}),
            ),
            patch.object(highlight_clip, "download_to_file", AsyncMock(side_effect=_write)),
        ):
            await handle_clip_callback("clip:highlights", _event(), _ctx(renderer), "fa")
        sent = [c.args[1] for c in renderer.send_text.await_args_list]
        assert any("نتونستم بفرستمش" in s for s in sent)

    async def test_a_second_tap_while_it_runs_is_told_to_wait(self, _claims) -> None:
        _claims.return_value = False
        renderer = AsyncMock()
        verified, artifact = _patches(_artifact())
        with (
            verified,
            artifact,
            patch.object(Settings, "highlight_clip_users", "u1"),
            patch.object(highlight_clip, "request_clip", AsyncMock()) as request,
        ):
            await handle_clip_callback("clip:highlights", _event(), _ctx(renderer), "fa")
        request.assert_not_awaited()
        renderer.send_text.assert_awaited_once()

    async def test_the_claim_is_released_even_when_the_cut_fails(self, _claims) -> None:
        renderer = AsyncMock()
        verified, artifact = _patches(_artifact())
        with (
            verified,
            artifact,
            patch.object(Settings, "highlight_clip_users", "u1"),
            patch.object(
                highlight_clip,
                "request_clip",
                AsyncMock(side_effect=RuntimeError("boom")),
            ),
        ):
            await handle_clip_callback("clip:highlights", _event(), _ctx(renderer), "fa")
        _claims.release.assert_awaited_once()

    async def test_a_video_over_the_cap_is_answered_without_a_request(self) -> None:
        renderer = AsyncMock()
        long_video = _artifact()
        long_video.meta_data["source_duration_seconds"] = 4 * 3600
        verified, artifact = _patches(long_video)
        with (
            verified,
            artifact,
            patch.object(Settings, "highlight_clip_users", "u1"),
            patch.object(highlight_clip, "request_clip", AsyncMock()) as request,
        ):
            await handle_clip_callback("clip:highlights", _event(), _ctx(renderer), "fa")
        request.assert_not_awaited()

    async def test_a_user_not_listed_gets_a_clear_answer_and_no_request(self) -> None:
        renderer = AsyncMock()
        verified, artifact = _patches(_artifact())
        with (
            verified,
            artifact,
            patch.object(Settings, "highlight_clip_users", "someone-else"),
            patch.object(highlight_clip, "request_clip", AsyncMock()) as request,
        ):
            await handle_clip_callback("clip:highlights", _event(), _ctx(renderer), "fa")
        request.assert_not_awaited()
        renderer.send_video.assert_not_awaited()
        assert renderer.send_text.await_count == 1

    async def test_an_old_result_without_its_source_is_answered_not_cut(self) -> None:
        renderer = AsyncMock()
        verified, artifact = _patches(_artifact(uid=None))
        with (
            verified,
            artifact,
            patch.object(Settings, "highlight_clip_users", "u1"),
            patch.object(highlight_clip, "request_clip", AsyncMock()) as request,
        ):
            await handle_clip_callback("clip:highlights", _event(), _ctx(renderer), "fa")
        request.assert_not_awaited()
        renderer.send_text.assert_awaited_once()

    async def test_a_toolkit_refusal_is_told_to_the_user(self) -> None:
        renderer = AsyncMock()
        verified, artifact = _patches(_artifact())
        with (
            verified,
            artifact,
            patch.object(Settings, "highlight_clip_users", "u1"),
            patch.object(
                highlight_clip,
                "request_clip",
                AsyncMock(side_effect=HighlightClipError("messages.clip_unsuitable")),
            ),
        ):
            await handle_clip_callback("clip:highlights", _event(), _ctx(renderer), "fa")
        renderer.send_video.assert_not_awaited()
        sent = [c.args[1] for c in renderer.send_text.await_args_list]
        assert any("مناسب نیست" in s for s in sent)


class TestRequest:
    @pytest.mark.parametrize(
        ("status", "key"),
        [
            (403, "messages.clip_not_available"),
            (402, "messages.clip_no_credit"),
            (429, "messages.clip_rate_limited"),
            (422, "messages.clip_unsuitable"),
            (500, "messages.clip_failed"),
        ],
    )
    async def test_status_maps_to_a_message(self, status: int, key: str) -> None:
        response = httpx.Response(status, request=httpx.Request("POST", "http://t"))
        client = MagicMock()
        client.post = AsyncMock(return_value=response)
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=client)
        manager.__aexit__ = AsyncMock(return_value=False)
        with (
            patch.object(highlight_clip, "toolkit_client", return_value=manager),
            pytest.raises(HighlightClipError) as err,
        ):
            await highlight_clip.request_clip("tr-1", [{"start": 1.0, "end": 9.0}], "u1")
        assert err.value.key == key


class TestDeliveredKeyboard:
    def _buttons(self, *, user: str, kind: str = "video") -> list[str | None]:
        from apps.bots.common import delivery

        with patch.object(Settings, "highlight_clip_users", "u1"):
            delivery._set_button_facts(
                result=MOMENTS,
                content_type="promptic",
                derived=False,
                source_kind=kind,
                quiz_button=False,
                action_name="highlights",
                auto_structured=False,
                duration_seconds=100.0,
                provider_meta=None,
                task_uid="t1",
                platform="telegram",
                user_id=user,
            )
            keyboard = delivery._actions_keyboard("promptic")
        return [b.callback_data for row in keyboard.rows for b in row]

    def test_listed_user_sees_the_button_through_the_guard(self) -> None:
        assert self._buttons(user="u1")[0] == "clip:highlights"

    def test_others_do_not(self) -> None:
        assert "clip:highlights" not in self._buttons(user="u2")
        assert "clip:highlights" not in self._buttons(user="u1", kind="voice")


class TestDownload:
    async def test_the_reel_is_streamed_to_disk_and_a_404_is_retried(self, tmp_path) -> None:
        import httpx

        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(1)
            return httpx.Response(404) if len(calls) == 1 else httpx.Response(200, content=b"x" * 5000)

        real = httpx.AsyncClient
        target = tmp_path / "r.mp4"
        with (
            patch.object(highlight_clip, "FETCH_RETRY_SECONDS", 0),
            patch.object(
                highlight_clip.httpx,
                "AsyncClient",
                lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
            ),
        ):
            await highlight_clip.download_to_file("http://m/f", target)
        assert target.stat().st_size == 5000 and len(calls) == 2
