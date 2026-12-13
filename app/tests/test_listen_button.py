"""Tests for the "listen" button: a result read aloud as one audio file."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.bots.common import listen
from apps.bots.common.events import CallbackEvent, Sender
from apps.bots.common.handler_context import BotRuntimeContext, PlatformCapabilities
from apps.bots.common.listen import (
    ListenError,
    handle_listen_callback,
    join_mp3,
    speakable_text,
    speech_parts,
    wants_listen_button,
)

SUMMARY = "**ایده‌ی اصلی:** کتاب به تعریف زودهنگام مفاهیم نیاز دارد.\n\n- [منبع](http://x) اول\n- دوم"


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _event(data: str = "listen:get") -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        callback_id="cb1",
        data=data,
        sender=Sender(id=9),
        metadata={},
    )


def _patches(artifact_text: str | None, message_text: str = ""):
    bot_user = MagicMock(preferred_language="fa", telegram_workspace_id="ws1")
    artifact = None if artifact_text is None else SimpleNamespace(content=artifact_text)
    message = SimpleNamespace(content=message_text)
    return (
        patch.object(
            listen,
            "require_verified_callback",
            AsyncMock(return_value=("u1", bot_user)),
        ),
        patch.object(
            listen, "get_artifact_by_platform_message", AsyncMock(return_value=artifact)
        ),
        patch.object(
            listen, "get_message_by_platform_id", AsyncMock(return_value=message)
        ),
    )


def _client(post: httpx.Response) -> MagicMock:
    client = MagicMock()
    client.post = AsyncMock(return_value=post)
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=client)
    manager.__aexit__ = AsyncMock(return_value=False)
    return manager


def _json(status: int, body: dict) -> httpx.Response:
    return httpx.Response(status, json=body, request=httpx.Request("POST", "http://t"))


TEXT = "".join(f"جمله {i}. " for i in range(10))


def _id3(payload: bytes) -> bytes:
    return b"ID3\x04\x00\x00\x00\x00\x00\x03" + b"abc" + payload


class TestWhenShown:
    def test_marks_and_links_are_not_read(self) -> None:
        spoken = speakable_text(SUMMARY)
        assert "*" not in spoken and "http" not in spoken and "-" not in spoken
        assert "ایده‌ی اصلی:" in spoken and "منبع اول" in spoken

    def test_any_text_has_it_even_a_long_one(self) -> None:
        assert wants_listen_button(SUMMARY)
        assert wants_listen_button("واژه " * 20000)

    def test_an_empty_result_does_not(self) -> None:
        assert not wants_listen_button("")
        assert not wants_listen_button("**  **")


class TestParts:
    def test_a_short_text_is_one_part(self) -> None:
        assert speech_parts("یک. دو.") == ["یک. دو."]

    def test_parts_keep_every_word_in_order_and_fit_the_limit(self) -> None:
        text = "\n".join(f"جمله‌ی شماره‌ی {i} اینجاست." for i in range(400))
        parts = speech_parts(text, limit=300)
        assert len(parts) > 1 and all(len(p) <= 300 for p in parts)
        assert " ".join(" ".join(parts).split()) == " ".join(text.split())

    def test_a_long_line_is_cut_at_sentence_ends(self) -> None:
        line = " ".join(f"جمله {i}." for i in range(200))
        parts = speech_parts(line, limit=100)
        assert all(p.endswith(".") for p in parts)

    def test_one_endless_sentence_is_still_cut(self) -> None:
        parts = speech_parts("واژه " * 100, limit=50)
        assert all(len(p) <= 50 for p in parts)

    def test_joined_mp3_keeps_one_tag_and_all_frames(self) -> None:
        joined = join_mp3([_id3(b"F1"), _id3(b"F2"), b"F3"])
        assert joined == _id3(b"F1") + b"F2" + b"F3"


class TestDeliveredKeyboard:
    def _buttons(self, *, result: str, derived: bool) -> list[str | None]:
        from apps.bots.common import delivery

        delivery._set_button_facts(
            result=result,
            content_type="promptic",
            derived=derived,
            source_kind="youtube",
            quiz_button=False,
            action_name="summarize",
            auto_structured=False,
            duration_seconds=100.0,
            provider_meta=None,
            task_uid="t1",
            platform="telegram",
            user_id="u1",
        )
        keyboard = delivery._actions_keyboard("promptic")
        return [b.callback_data for row in keyboard.rows for b in row]

    def test_the_button_survives_the_guard(self) -> None:
        assert "listen:get" in self._buttons(result=SUMMARY, derived=True)

    def test_also_under_an_original_transcript(self) -> None:
        assert "listen:get" in self._buttons(result=SUMMARY, derived=False)


def _rows(keyboard) -> list[list[str]]:
    return [[b.callback_data for b in row] for row in keyboard.rows]


class TestPlace:
    """The owner wants it half wide, beside «تبدیل» (10 Dec)."""

    def test_beside_convert_and_half_wide(self) -> None:
        from apps.bots.common.keyboards import md_result_keyboard

        rows = _rows(md_result_keyboard("promptic", listen_button=True))
        assert rows[-2] == ["convert:menu:promptic", "listen:get"]
        assert rows[-1] == ["note:save"]
        assert sum(r.count("listen:get") for r in rows) == 1

    def test_without_it_the_last_row_is_unchanged(self) -> None:
        from apps.bots.common.keyboards import md_result_keyboard

        rows = _rows(md_result_keyboard("promptic"))
        assert rows[-1] == ["convert:menu:promptic", "note:save"]


@pytest.fixture
def claims():
    from apps.bots.common import action_requests

    with (
        patch.object(listen, "_claim", AsyncMock(return_value=True)) as claim,
        patch.object(action_requests, "release", AsyncMock()) as release,
    ):
        yield claim, release


@pytest.mark.usefixtures("claims")
class TestTap:
    async def test_other_callbacks_are_ignored(self) -> None:
        assert not await handle_listen_callback(
            "audio:get", _event("audio:get"), _ctx(AsyncMock()), "fa"
        )

    async def test_sends_the_text_read_aloud(self) -> None:
        renderer = AsyncMock()
        verified, artifact, message = _patches(SUMMARY)
        with (
            verified,
            artifact,
            message,
            patch.object(
                listen,
                "speak_long_text",
                AsyncMock(return_value=listen.Speech(b"mp3", 1, 1)),
            ) as speak,
        ):
            assert await handle_listen_callback(
                "listen:get", _event(), _ctx(renderer), "fa"
            )
        speak.assert_awaited_once_with(speakable_text(SUMMARY), "u1", "ws1")
        args = renderer.send_document.await_args
        assert args.args[0] == 1
        assert args.args[1] == b"mp3"
        assert args.args[2].endswith(".mp3")
        assert "mirza-voice" not in args.args[2]
        assert args.kwargs["reply_to"] == 2

    async def test_sends_a_voice_message_when_the_audio_converts(self) -> None:
        """Shokouhinia, 13 Dec: a voice message plays with the speed button."""
        renderer = AsyncMock()
        verified, artifact, message = _patches(SUMMARY)
        with (
            verified,
            artifact,
            message,
            patch.object(
                listen,
                "speak_long_text",
                AsyncMock(return_value=listen.Speech(b"mp3", 1, 1)),
            ),
            patch.object(listen, "mp3_to_ogg", AsyncMock(return_value=(b"ogg", 7))),
        ):
            await handle_listen_callback("listen:get", _event(), _ctx(renderer), "fa")
        voice = renderer.send_voice.await_args
        assert voice.args[:2] == (1, b"ogg")
        assert voice.kwargs["duration"] == 7
        assert voice.kwargs["reply_to"] == 2
        title, short_id = listen.audio_label(speakable_text(SUMMARY))
        assert title in voice.kwargs["caption"]
        assert f"#{short_id}" in voice.kwargs["caption"]
        renderer.send_document.assert_not_awaited()

    async def test_a_voice_that_cannot_be_sent_falls_back_to_the_file(self) -> None:
        renderer = AsyncMock()
        renderer.send_voice.side_effect = RuntimeError("boom")
        verified, artifact, message = _patches(SUMMARY)
        with (
            verified,
            artifact,
            message,
            patch.object(
                listen,
                "speak_long_text",
                AsyncMock(return_value=listen.Speech(b"mp3", 1, 1)),
            ),
            patch.object(listen, "mp3_to_ogg", AsyncMock(return_value=(b"ogg", 7))),
        ):
            await handle_listen_callback("listen:get", _event(), _ctx(renderer), "fa")
        renderer.send_document.assert_awaited_once()

    def test_the_title_is_the_results_own_stored_title(self) -> None:
        """Owner, 13 Dec: not the first six words; use the normal titling."""
        text = "این متن با جمله‌ی بلندی شروع می‌شود که عنوان خوبی نیست"
        title, short_id = listen.audio_label(text, "خلاصه - گفت‌وگو درباره‌ی مرجعیت")
        assert title == "خلاصه - گفت‌وگو درباره‌ی مرجعیت"
        assert len(short_id) == 6
        assert listen.audio_label(text)[1] == short_id
        assert listen.audio_label("متن دیگر")[1] != short_id

    def test_a_long_or_file_like_stored_title_is_trimmed(self) -> None:
        assert len(listen.audio_label("متن", "کلمه " * 60)[0]) <= 80
        assert listen.audio_label("متن", "lecture.mp4")[0] == "lecture"

    def test_a_machine_made_name_falls_back_to_the_text(self) -> None:
        title, _ = listen.audio_label("# تاریخ مرجعیت\n\nمتن", "voice.ogg")
        assert title == "تاریخ مرجعیت"

    def test_the_title_prompt_wins_over_the_stored_title(self) -> None:
        title, _ = listen.audio_label("متن", "خلاصه - x", "عنوان از پرامپت")
        assert title == "عنوان از پرامپت"

    def test_a_model_answer_is_cleaned_to_one_short_line(self) -> None:
        assert listen._clean_title('"آینده‌ی مرجعیت شیعه."\nتوضیح') == "آینده‌ی مرجعیت شیعه"
        assert listen._clean_title("   ") is None
        assert len(listen._clean_title("کلمه " * 30).split()) == 8

    async def test_make_title_uses_the_prompt_and_survives_its_failure(self) -> None:
        ok = AsyncMock(return_value="عنوان خوب")
        with patch("apps.ai.clients.PrompticClient.execute_sync", ok):
            assert await listen.make_title("متن", "u1") == "عنوان خوب"
        assert ok.await_args.args[0] == "file_title"
        bad = AsyncMock(side_effect=RuntimeError("down"))
        with patch("apps.ai.clients.PrompticClient.execute_sync", bad):
            assert await listen.make_title("متن", "u1") is None

    def test_without_a_stored_title_it_uses_the_heading(self) -> None:
        title, _ = listen.audio_label("# تاریخ مرجعیت\n\nمتن بلند و ادامه دارد.")
        assert title == "تاریخ مرجعیت"

    async def _tap_with(self, speak: AsyncMock) -> AsyncMock:
        renderer = AsyncMock()
        renderer.send_text.return_value = SimpleNamespace(id=77)
        verified, artifact, message = _patches(SUMMARY)
        with (
            verified,
            artifact,
            message,
            patch.object(listen, "speak_long_text", speak),
        ):
            await handle_listen_callback("listen:get", _event(), _ctx(renderer), "fa")
        return renderer

    async def test_the_waiting_note_goes_once_the_voice_is_sent(self) -> None:
        """Owner, 10 Dec, asked why the waiting note stayed."""
        renderer = await self._tap_with(
            AsyncMock(return_value=listen.Speech(b"mp3", 1, 1))
        )
        renderer.send_document.assert_awaited_once()
        renderer.delete_message.assert_awaited_once_with(1, 77)

    async def test_the_waiting_note_goes_when_it_fails_too(self) -> None:
        renderer = await self._tap_with(
            AsyncMock(side_effect=ListenError("messages.listen_failed"))
        )
        renderer.delete_message.assert_awaited_once_with(1, 77)

    async def test_reads_the_shown_notes_not_the_stored_transcript(self) -> None:
        renderer = AsyncMock()
        verified, artifact, message = _patches("متن خام", message_text="جزوه")
        with (
            verified,
            artifact,
            message,
            patch.object(
                listen,
                "speak_long_text",
                AsyncMock(return_value=listen.Speech(b"mp3", 1, 1)),
            ) as speak,
        ):
            await handle_listen_callback("listen:get", _event(), _ctx(renderer), "fa")
        assert speak.await_args.args[0] == "جزوه"

    async def test_an_old_message_without_its_text_asks_nothing(self) -> None:
        renderer = AsyncMock()
        verified, artifact, message = _patches(None)
        with (
            verified,
            artifact,
            message,
            patch.object(listen, "speak_long_text", AsyncMock()) as speak,
        ):
            await handle_listen_callback("listen:get", _event(), _ctx(renderer), "fa")
        speak.assert_not_awaited()
        renderer.send_document.assert_not_awaited()

    async def test_no_credit_is_told_to_the_user(self) -> None:
        renderer = AsyncMock()
        verified, artifact, message = _patches(SUMMARY)
        with (
            verified,
            artifact,
            message,
            patch.object(
                listen,
                "speak_long_text",
                AsyncMock(side_effect=ListenError("messages.listen_no_credit")),
            ),
        ):
            await handle_listen_callback("listen:get", _event(), _ctx(renderer), "fa")
        renderer.send_document.assert_not_awaited()
        sent = [c.args[1] for c in renderer.send_text.await_args_list]
        assert any("اعتبارت" in s for s in sent)


class TestRepeatAndSend:
    async def test_a_second_tap_while_it_runs_is_told_to_wait(self, claims) -> None:
        claim, _ = claims
        claim.return_value = False
        renderer = AsyncMock()
        verified, artifact, message = _patches(SUMMARY)
        with (
            verified,
            artifact,
            message,
            patch.object(listen, "speak_long_text", AsyncMock()) as speak,
        ):
            await handle_listen_callback("listen:get", _event(), _ctx(renderer), "fa")
        speak.assert_not_awaited()
        sent = [c.args[1] for c in renderer.send_text.await_args_list]
        assert any("لازم نیست دوباره" in s for s in sent)

    async def test_a_send_failure_is_told_and_the_claim_released(self, claims) -> None:
        _, release = claims
        renderer = AsyncMock()
        renderer.send_document.side_effect = RuntimeError("telegram down")
        verified, artifact, message = _patches(SUMMARY)
        with (
            verified,
            artifact,
            message,
            patch.object(
                listen,
                "speak_long_text",
                AsyncMock(return_value=listen.Speech(b"mp3", 1, 1)),
            ),
        ):
            assert await handle_listen_callback(
                "listen:get", _event(), _ctx(renderer), "fa"
            )
        sent = [c.args[1] for c in renderer.send_text.await_args_list]
        assert any("ساخته شد ولی" in s for s in sent)
        release.assert_awaited_once()


@pytest.mark.usefixtures("claims")
class TestPartialCaption:
    async def test_a_partial_read_says_how_much_it_covers(self) -> None:
        renderer = AsyncMock()
        verified, artifact, message = _patches(SUMMARY)
        with (
            verified,
            artifact,
            message,
            patch.object(
                listen,
                "speak_long_text",
                AsyncMock(return_value=listen.Speech(b"mp3", 2, 5)),
            ),
        ):
            await handle_listen_callback("listen:get", _event(), _ctx(renderer), "fa")
        caption = renderer.send_document.await_args.kwargs["caption"]
        assert "2" in caption and "5" in caption
        assert "شارژ" not in caption

    async def test_a_no_credit_stop_says_to_top_up(self) -> None:
        renderer = AsyncMock()
        verified, artifact, message = _patches(SUMMARY)
        speech = listen.Speech(b"mp3", 2, 5, "messages.listen_no_credit")
        with (
            verified,
            artifact,
            message,
            patch.object(listen, "speak_long_text", AsyncMock(return_value=speech)),
        ):
            await handle_listen_callback("listen:get", _event(), _ctx(renderer), "fa")
        assert "شارژ" in renderer.send_document.await_args.kwargs["caption"]


class TestLongText:
    async def test_parts_are_made_and_joined_in_order(self) -> None:
        text = "\n".join(f"بند {i}." for i in range(50))

        async def fake(part: str, user_id: str, workspace_id: str | None) -> bytes:
            return _id3(part.encode())

        with (
            patch.object(listen, "PART_CHARS", 40),
            patch.object(listen, "request_speech", AsyncMock(side_effect=fake)) as req,
        ):
            speech = await listen.speak_long_text(text, "u1", "ws1")
        parts = speech_parts(text, limit=40)
        assert req.await_count == len(parts) > 1
        assert speech.made == speech.total == len(parts)
        assert speech.audio == _id3(parts[0].encode()) + b"".join(
            p.encode() for p in parts[1:]
        )

    async def test_a_part_that_fails_once_is_asked_again(self) -> None:
        calls: dict[str, int] = {}

        async def flaky(part: str, user_id: str, workspace_id: str | None) -> bytes:
            calls[part] = calls.get(part, 0) + 1
            if calls[part] == 1 and part == speech_parts(TEXT, limit=10)[1]:
                raise ListenError("messages.listen_failed", retry=True)
            return b"x"

        with (
            patch.object(listen, "PART_CHARS", 10),
            patch.object(listen, "request_speech", AsyncMock(side_effect=flaky)),
        ):
            speech = await listen.speak_long_text(TEXT, "u1", None)
        assert speech.made == speech.total

    async def test_parts_before_a_lasting_failure_are_still_sent(self) -> None:
        third = speech_parts(TEXT, limit=10)[2]

        async def broken(part: str, user_id: str, workspace_id: str | None) -> bytes:
            if part == third:
                raise ListenError("messages.listen_failed")
            return b"x"

        with (
            patch.object(listen, "PART_CHARS", 10),
            patch.object(listen, "request_speech", AsyncMock(side_effect=broken)),
        ):
            speech = await listen.speak_long_text(TEXT, "u1", None)
        assert speech.made == 2 and speech.total > 2 and speech.audio == b"xx"

    async def test_a_timed_out_part_is_not_asked_again(self) -> None:
        req = AsyncMock(side_effect=ListenError("messages.listen_failed"))
        with patch.object(listen, "request_speech", req), pytest.raises(ListenError):
            await listen.speak_long_text("کوتاه.", "u1", None)
        assert req.await_count == 1

    async def test_parts_after_a_failure_are_not_requested(self) -> None:
        second = speech_parts(TEXT, limit=10)[1]

        async def broken(part: str, user_id: str, workspace_id: str | None) -> bytes:
            if part == second:
                raise ListenError("messages.listen_failed")
            return b"x"

        req = AsyncMock(side_effect=broken)
        with (
            patch.object(listen, "PART_CHARS", 10),
            patch.object(listen, "PARALLEL_PARTS", 1),
            patch.object(listen, "request_speech", req),
        ):
            speech = await listen.speak_long_text(TEXT, "u1", None)
        assert speech.made == 1 and speech.total == 10
        assert req.await_count == 2  # parts 3..10 never reach the toolkit

    async def test_a_no_credit_stop_is_carried(self) -> None:
        second = speech_parts(TEXT, limit=10)[1]

        async def poor(part: str, user_id: str, workspace_id: str | None) -> bytes:
            if part == second:
                raise ListenError("messages.listen_no_credit")
            return b"x"

        with (
            patch.object(listen, "PART_CHARS", 10),
            patch.object(listen, "PARALLEL_PARTS", 1),
            patch.object(listen, "request_speech", AsyncMock(side_effect=poor)),
        ):
            speech = await listen.speak_long_text(TEXT, "u1", None)
        assert speech.stopped_by == "messages.listen_no_credit"

    async def test_a_failed_first_part_fails_the_whole(self) -> None:
        with (
            patch.object(listen, "PART_CHARS", 10),
            patch.object(
                listen,
                "request_speech",
                AsyncMock(side_effect=ListenError("messages.listen_failed")),
            ),
            pytest.raises(ListenError),
        ):
            await listen.speak_long_text(TEXT, "u1", None)

    async def test_no_credit_is_not_asked_again(self) -> None:
        req = AsyncMock(side_effect=ListenError("messages.listen_no_credit"))
        with (
            patch.object(listen, "request_speech", req),
            pytest.raises(ListenError) as err,
        ):
            await listen.speak_long_text("کوتاه.", "u1", None)
        assert err.value.key == "messages.listen_no_credit" and req.await_count == 1


class TestRequest:
    async def test_returns_the_audio_once_the_task_completes(self) -> None:
        manager = _client(_json(200, {"uid": "k1", "task_status": "init"}))
        client = manager.__aenter__.return_value
        client.get = AsyncMock(
            side_effect=[
                _json(200, {"status": "processing"}),
                _json(
                    200,
                    {
                        "status": "completed",
                        "audio_base64": base64.b64encode(b"mp3").decode(),
                    },
                ),
            ]
        )
        with (
            patch.object(listen, "toolkit_client", return_value=manager),
            patch.object(listen, "POLL_SECONDS", 0),
        ):
            assert await listen.request_speech("سلام", "u1", "ws1") == b"mp3"
        assert "blocking" not in str(client.post.await_args)
        payload = client.post.await_args.kwargs["json"]
        assert payload["user_id"] == "u1" and payload["workspace_id"] == "ws1"

    async def test_insufficient_quota_maps_to_no_credit(self) -> None:
        manager = _client(_json(200, {"uid": "k1"}))
        manager.__aenter__.return_value.get = AsyncMock(
            side_effect=[
                _json(200, {"status": "error"}),
                _json(200, {"uid": "k1", "task_report": "insufficient_quota"}),
            ]
        )
        with (
            patch.object(listen, "toolkit_client", return_value=manager),
            pytest.raises(ListenError) as err,
        ):
            await listen.request_speech("سلام", "u1", None)
        assert err.value.key == "messages.listen_no_credit"

    async def test_a_task_that_never_ends_is_told_as_failed(self) -> None:
        manager = _client(_json(200, {"uid": "k1"}))
        manager.__aenter__.return_value.get = AsyncMock(
            return_value=_json(200, {"status": "processing"})
        )
        with (
            patch.object(listen, "toolkit_client", return_value=manager),
            patch.object(listen, "WAIT_SECONDS", 0),
            pytest.raises(ListenError) as err,
        ):
            await listen.request_speech("سلام", "u1", None)
        assert err.value.key == "messages.listen_failed"

    async def test_a_corrupt_payload_is_a_listen_error(self) -> None:
        manager = _client(_json(200, {"uid": "k1"}))
        manager.__aenter__.return_value.get = AsyncMock(
            return_value=_json(200, {"status": "completed", "audio_base64": "@@@"})
        )
        with (
            patch.object(listen, "toolkit_client", return_value=manager),
            pytest.raises(ListenError),
        ):
            await listen.request_speech("سلام", "u1", None)

    async def test_a_task_error_may_be_asked_again(self) -> None:
        manager = _client(_json(200, {"uid": "k1"}))
        manager.__aenter__.return_value.get = AsyncMock(
            side_effect=[
                _json(200, {"status": "error"}),
                _json(200, {"uid": "k1", "task_report": "TTS failed: 502"}),
            ]
        )
        with (
            patch.object(listen, "toolkit_client", return_value=manager),
            pytest.raises(ListenError) as err,
        ):
            await listen.request_speech("سلام", "u1", None)
        assert err.value.retry

    async def test_a_server_error_maps_to_failed(self) -> None:
        with (
            patch.object(
                listen, "toolkit_client", return_value=_client(_json(500, {}))
            ),
            pytest.raises(ListenError) as err,
        ):
            await listen.request_speech("سلام", "u1", None)
        assert err.value.key == "messages.listen_failed"
