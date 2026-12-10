"""Tests for the "listen" button: a short result read aloud as audio."""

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
    speakable_text,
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


def _patches(artifact: object | None):
    bot_user = MagicMock(preferred_language="fa", telegram_workspace_id="ws1")
    return (
        patch.object(
            listen,
            "require_verified_callback",
            AsyncMock(return_value=("u1", bot_user)),
        ),
        patch.object(
            listen, "get_artifact_by_platform_message", AsyncMock(return_value=artifact)
        ),
    )


def _client(post: httpx.Response, get: httpx.Response | None = None) -> MagicMock:
    client = MagicMock()
    client.post = AsyncMock(return_value=post)
    client.get = AsyncMock(return_value=get)
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=client)
    manager.__aexit__ = AsyncMock(return_value=False)
    return manager


def _json(status: int, body: dict) -> httpx.Response:
    return httpx.Response(status, json=body, request=httpx.Request("POST", "http://t"))


class TestWhenShown:
    def test_marks_and_links_are_not_read(self) -> None:
        spoken = speakable_text(SUMMARY)
        assert "*" not in spoken and "http" not in spoken and "-" not in spoken
        assert "ایده‌ی اصلی:" in spoken and "منبع اول" in spoken

    def test_a_short_result_made_from_an_original_has_it(self) -> None:
        assert wants_listen_button(SUMMARY, derived=True, action_name="summarize")

    def test_a_transcript_of_the_users_own_recording_does_not(self) -> None:
        assert not wants_listen_button(SUMMARY, derived=False, action_name="summarize")

    def test_a_long_result_does_not(self) -> None:
        assert not wants_listen_button("واژه " * 400, True, "summarize")

    @pytest.mark.parametrize(
        "action", ["highlights", "outline", "quiz", "minutes", None]
    )
    def test_lists_of_times_or_questions_do_not(self, action: str) -> None:
        assert not wants_listen_button(SUMMARY, derived=True, action_name=action)

    def test_auto_structured_notes_do_not(self) -> None:
        # Their stored text is the original transcript, not the notes shown.
        assert not wants_listen_button(SUMMARY, True, "structure", auto_structured=True)

    def test_an_empty_result_does_not(self) -> None:
        assert not wants_listen_button("", derived=True, action_name="summarize")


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

    def test_not_under_an_original_transcript(self) -> None:
        assert "listen:get" not in self._buttons(result=SUMMARY, derived=False)


@pytest.fixture
def claims():
    from apps.bots.common import action_requests

    with (
        patch.object(action_requests, "claim", AsyncMock(return_value=True)) as claim,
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
        verified, artifact = _patches(SimpleNamespace(content=SUMMARY))
        with (
            verified,
            artifact,
            patch.object(
                listen, "request_speech", AsyncMock(return_value=b"mp3")
            ) as req,
        ):
            assert await handle_listen_callback(
                "listen:get", _event(), _ctx(renderer), "fa"
            )
        req.assert_awaited_once_with(speakable_text(SUMMARY), "u1", "ws1")
        args = renderer.send_document.await_args
        assert args.args[:3] == (1, b"mp3", "mirza-voice.mp3")
        assert args.kwargs["reply_to"] == 2

    async def test_an_old_message_without_its_text_asks_nothing(self) -> None:
        renderer = AsyncMock()
        verified, artifact = _patches(None)
        with (
            verified,
            artifact,
            patch.object(listen, "request_speech", AsyncMock()) as req,
        ):
            await handle_listen_callback("listen:get", _event(), _ctx(renderer), "fa")
        req.assert_not_awaited()
        renderer.send_document.assert_not_awaited()

    async def test_no_credit_is_told_to_the_user(self) -> None:
        renderer = AsyncMock()
        verified, artifact = _patches(SimpleNamespace(content=SUMMARY))
        with (
            verified,
            artifact,
            patch.object(
                listen,
                "request_speech",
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
        verified, artifact = _patches(SimpleNamespace(content=SUMMARY))
        with (
            verified,
            artifact,
            patch.object(listen, "request_speech", AsyncMock()) as req,
        ):
            await handle_listen_callback("listen:get", _event(), _ctx(renderer), "fa")
        req.assert_not_awaited()
        sent = [c.args[1] for c in renderer.send_text.await_args_list]
        assert any("لازم نیست دوباره" in s for s in sent)

    async def test_a_send_failure_is_told_and_the_claim_released(self, claims) -> None:
        _, release = claims
        renderer = AsyncMock()
        renderer.send_document.side_effect = RuntimeError("telegram down")
        verified, artifact = _patches(SimpleNamespace(content=SUMMARY))
        with (
            verified,
            artifact,
            patch.object(listen, "request_speech", AsyncMock(return_value=b"mp3")),
        ):
            assert await handle_listen_callback(
                "listen:get", _event(), _ctx(renderer), "fa"
            )
        sent = [c.args[1] for c in renderer.send_text.await_args_list]
        assert any("ساخته شد ولی" in s for s in sent)
        release.assert_awaited_once()


class TestRequest:
    async def test_returns_the_audio_once_the_task_completes(self) -> None:
        post = _json(200, {"uid": "k1", "task_status": "init"})
        manager = _client(post)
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

    async def test_a_server_error_maps_to_failed(self) -> None:
        with (
            patch.object(
                listen, "toolkit_client", return_value=_client(_json(500, {}))
            ),
            pytest.raises(ListenError) as err,
        ):
            await listen.request_speech("سلام", "u1", None)
        assert err.value.key == "messages.listen_failed"
