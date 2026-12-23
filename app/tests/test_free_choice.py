"""
Ask before the free tier: the bot asks once, then runs free or stops on a tap.

ai-toolkit parks a credit-short bot transcription in fallback_state
"needs_choice". The poller asks the user once with two buttons; a tap calls
the toolkit answer endpoint. Nothing is processed before the user taps.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from apps.ai import task_poller
from apps.bots.common.callbacks import free_choice
from apps.bots.common.events import CallbackEvent
from utils.i18n import button, text

TASK_UID = "t-free-choice-1"
OWNER = "usso-owner"


def _toolkit(status: int = 200, body: dict | None = None):
    """Return a fake toolkit client context that records requests and answers."""
    calls: list[tuple[str, str, object]] = []

    async def get(path: str, **_: object) -> httpx.Response:
        calls.append(("GET", path, None))
        return httpx.Response(200, json=body or {}, request=httpx.Request("GET", path))

    async def post(path: str, json: object = None, **_: object) -> httpx.Response:
        calls.append(("POST", path, json))
        return httpx.Response(
            status, json=body or {}, request=httpx.Request("POST", path)
        )

    client = SimpleNamespace(get=get, post=post)

    @asynccontextmanager
    async def _ctx(*_a: object, **_k: object):
        yield client

    return _ctx, calls


def _poll_task_dict() -> dict:
    return {
        "task_uid": TASK_UID,
        "task_type": "transcribe",
        "submitted_at": 1_000.0,
        "meta_data": {
            "chat_id": 77,
            "message_id": 88,
            "bot_name": "telegram",
            "locale": "fa",
            "trace_id": "trace-fc-1",
        },
    }


@pytest.mark.unit
class TestClientSendsOptIn:
    async def test_submit_asks_before_free_fallback(self) -> None:
        from apps.ai.clients import TranscribeClient

        ctx, calls = _toolkit(body={"uid": TASK_UID})
        with patch("apps.ai.clients.toolkit_client", ctx):
            await TranscribeClient.submit(
                file_url="https://example.com/a.mp3",
                user_id=OWNER,
                webhook_url="https://bot.example/hook",
            )
        _, path, payload = calls[0]
        assert path == "/transcribes"
        assert payload["ask_before_free_fallback"] is True

    async def test_choose_free_fallback_posts_the_answer(self) -> None:
        from apps.ai.clients import TranscribeClient

        ctx, calls = _toolkit(status=200)
        with patch("apps.ai.clients.toolkit_client", ctx):
            status = await TranscribeClient.choose_free_fallback(TASK_UID, "free")
        assert status == 200
        assert calls == [
            (
                "POST",
                f"/transcribes/{TASK_UID}/free-fallback-choice",
                {"choice": "free"},
            )
        ]


@contextmanager
def _poller_env(*, row: dict | None, toolkit_body: dict) -> Iterator[SimpleNamespace]:
    """Fake toolkit and ledger; yields the mocks the assertions need."""
    ctx, calls = _toolkit(body=toolkit_body)
    renderer = MagicMock()
    renderer.edit_message = AsyncMock()
    ledger = MagicMock()
    ledger.update_one = AsyncMock()
    touch = AsyncMock()
    remove = AsyncMock()
    with (
        patch("utils.clients.toolkit.toolkit_client", ctx),
        patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=row)),
        patch("apps.ai.delivery_ledger.collection", return_value=ledger),
        patch("apps.bots.common.renderer_registry.get_renderer", return_value=renderer),
        patch("apps.ai.pending_tasks.touch", touch),
        patch("apps.ai.pending_tasks.remove", remove),
    ):
        yield SimpleNamespace(
            renderer=renderer, ledger=ledger, touch=touch, remove=remove, calls=calls
        )


@pytest.mark.unit
class TestPollerAsksOnce:
    async def test_needs_choice_asks_with_two_buttons(self) -> None:
        body = {"task_status": "init", "fallback_state": "needs_choice"}
        with _poller_env(row={"processing_state": None}, toolkit_body=body) as env:
            await task_poller._poll_task(_poll_task_dict(), now=1_010.0)

        env.renderer.edit_message.assert_awaited_once()
        args = env.renderer.edit_message.await_args
        assert args.args[:2] == (77, 88)
        assert args.args[2] == text("messages.free_choice_question", locale="fa")
        buttons = [
            b.callback_data for row in args.kwargs["inline_keyboard"].rows for b in row
        ]
        assert buttons == [f"ffc:free:{TASK_UID}", f"ffc:charge:{TASK_UID}"]
        env.ledger.update_one.assert_awaited_once()
        env.remove.assert_not_awaited()  # the task keeps waiting for the answer

    async def test_second_poll_does_not_ask_again(self) -> None:
        body = {"task_status": "init", "fallback_state": "needs_choice"}
        row = {"processing_state": "awaiting_choice"}
        with _poller_env(row=row, toolkit_body=body) as env:
            await task_poller._poll_task(_poll_task_dict(), now=1_040.0)
        env.renderer.edit_message.assert_not_awaited()
        env.touch.assert_awaited_once_with(TASK_UID)

    async def test_declined_task_shows_the_decline_then_closes(self) -> None:
        """The toolkit expired the question while the bot was down: say so, then close."""
        body = {"task_status": "error", "fallback_state": "declined"}
        with _poller_env(row={"processing_state": "awaiting_choice"}, toolkit_body=body) as env:
            await task_poller._poll_task(_poll_task_dict(), now=1_010.0)
        env.renderer.edit_message.assert_awaited_once()
        args = env.renderer.edit_message.await_args
        assert args.args[2] == text("messages.free_choice_declined", locale="fa")
        labels = [b.label for r in args.kwargs["inline_keyboard"].rows for b in r]
        assert labels == [button("buy_credits", "fa")]
        env.remove.assert_awaited_once_with(TASK_UID)
        env.ledger.update_one.assert_awaited()  # delivery closed, not pending

    async def test_free_run_keeps_normal_progress(self) -> None:
        body = {"task_status": "processing", "fallback_state": "queued"}
        with _poller_env(row=None, toolkit_body=body) as env:
            await task_poller._poll_task(_poll_task_dict(), now=1_010.0)
        env.remove.assert_not_awaited()
        env.renderer.edit_message.assert_not_awaited()


def _callback(data: str) -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        callback_id="cb-1",
        chat_id=77,
        message_id=88,
        data=data,
    )


def _ctx_with_renderer():
    renderer = MagicMock()
    renderer.edit_message = AsyncMock()
    renderer.send_text = AsyncMock()
    renderer.answer_callback = AsyncMock()
    return SimpleNamespace(renderer=renderer, bot_name="telegram"), renderer


def _owned_row(user_id: str = OWNER) -> dict:
    return {
        "task_uid": TASK_UID,
        "user_id": user_id,
        "meta_data": {"locale": "fa", "chat_id": 77, "message_id": 88},
    }


@pytest.mark.unit
class TestFreeChoiceTap:
    async def test_free_tap_runs_free_route_and_confirms(self) -> None:
        ctx, renderer = _ctx_with_renderer()
        ctx_toolkit, calls = _toolkit(status=200)
        with (
            patch.object(
                free_choice,
                "require_verified_callback",
                AsyncMock(return_value=(OWNER, None)),
            ),
            patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=_owned_row())),
            patch("apps.ai.clients.toolkit_client", ctx_toolkit),
            patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
            patch("apps.ai.free_choice.restart_clock", AsyncMock()),
        ):
            handled = await free_choice.handle_free_choice_callback(
                f"ffc:free:{TASK_UID}", _callback(f"ffc:free:{TASK_UID}"), ctx, "fa"
            )
        assert handled is True
        assert calls[0][2] == {"choice": "free"}
        renderer.edit_message.assert_awaited_once()
        assert renderer.edit_message.await_args.args[2] == text(
            "messages.free_choice_accepted", locale="fa"
        )
        remove.assert_not_awaited()  # the task keeps being tracked to its result

    async def test_decline_tap_stops_and_offers_top_up(self) -> None:
        ctx, renderer = _ctx_with_renderer()
        ctx_toolkit, calls = _toolkit(status=200)
        ledger = MagicMock()
        ledger.update_one = AsyncMock()
        with (
            patch.object(
                free_choice,
                "require_verified_callback",
                AsyncMock(return_value=(OWNER, None)),
            ),
            patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=_owned_row())),
            patch("apps.ai.delivery_ledger.collection", return_value=ledger),
            patch("apps.ai.delivery_ledger.note_failed", AsyncMock()) as failed,
            patch("apps.ai.clients.toolkit_client", ctx_toolkit),
            patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        ):
            await free_choice.handle_free_choice_callback(
                f"ffc:decline:{TASK_UID}",
                _callback(f"ffc:decline:{TASK_UID}"),
                ctx,
                "fa",
            )
        assert calls[0][2] == {"choice": "decline"}
        remove.assert_awaited_once_with(TASK_UID)
        failed.assert_awaited_once()
        ledger.update_one.assert_awaited_once()  # delivery is final, not pending
        kwargs = renderer.edit_message.await_args.kwargs
        assert renderer.edit_message.await_args.args[2] == text(
            "messages.free_choice_declined", locale="fa"
        )
        labels = [b.label for row in kwargs["inline_keyboard"].rows for b in row]
        assert labels == [button("buy_credits", "fa")]

    async def test_charge_tap_remembers_the_file_for_after_the_purchase(self) -> None:
        ctx, renderer = _ctx_with_renderer()
        ctx_toolkit, calls = _toolkit(status=200)
        with (
            patch.object(
                free_choice,
                "require_verified_callback",
                AsyncMock(return_value=(OWNER, None)),
            ),
            patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=_owned_row())),
            patch.object(free_choice.free_choice_state, "close_declined", AsyncMock()),
            patch("apps.ai.clients.toolkit_client", ctx_toolkit),
            patch("apps.ai.replay.record_user_failed_task", AsyncMock()) as record,
        ):
            await free_choice.handle_free_choice_callback(
                f"ffc:charge:{TASK_UID}",
                _callback(f"ffc:charge:{TASK_UID}"),
                ctx,
                "fa",
            )
        assert calls[0][2] == {"choice": "decline"}
        record.assert_awaited_once_with(OWNER, TASK_UID, "transcribe")
        assert renderer.edit_message.await_args.args[2] == text(
            "messages.free_offer_waiting", locale="fa"
        )

    async def test_tap_by_someone_else_changes_nothing(self) -> None:
        ctx, renderer = _ctx_with_renderer()
        ctx_toolkit, calls = _toolkit(status=200)
        with (
            patch.object(
                free_choice,
                "require_verified_callback",
                AsyncMock(return_value=("intruder", None)),
            ),
            patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=_owned_row())),
            patch("apps.ai.clients.toolkit_client", ctx_toolkit),
        ):
            handled = await free_choice.handle_free_choice_callback(
                f"ffc:free:{TASK_UID}", _callback(f"ffc:free:{TASK_UID}"), ctx, "fa"
            )
        assert handled is True
        assert calls == []
        renderer.edit_message.assert_not_awaited()

    async def test_repeated_tap_after_answer_shows_settled_without_buttons(self) -> None:
        """Toolkit answers 409 once the question is closed: settled, no buttons, no new notice."""
        ctx, renderer = _ctx_with_renderer()
        ctx_toolkit, _calls = _toolkit(
            status=409, body={"error_code": "free_choice_not_pending"}
        )
        with (
            patch.object(
                free_choice,
                "require_verified_callback",
                AsyncMock(return_value=(OWNER, None)),
            ),
            patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=_owned_row())),
            patch("apps.ai.clients.toolkit_client", ctx_toolkit),
            patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        ):
            handled = await free_choice.handle_free_choice_callback(
                f"ffc:decline:{TASK_UID}",
                _callback(f"ffc:decline:{TASK_UID}"),
                ctx,
                "fa",
            )
        assert handled is True
        renderer.edit_message.assert_awaited_once()
        kwargs = renderer.edit_message.await_args.kwargs
        assert kwargs.get("inline_keyboard") is None
        assert renderer.edit_message.await_args.args[2] == text(
            "messages.free_choice_settled", locale="fa"
        )
        remove.assert_not_awaited()

    async def test_toolkit_outage_asks_the_user_to_tap_again(self) -> None:
        ctx, renderer = _ctx_with_renderer()
        ctx_toolkit, _calls = _toolkit(status=503, body={})
        with (
            patch.object(
                free_choice,
                "require_verified_callback",
                AsyncMock(return_value=(OWNER, None)),
            ),
            patch("apps.ai.delivery_ledger.get", AsyncMock(return_value=_owned_row())),
            patch("apps.ai.clients.toolkit_client", ctx_toolkit),
            patch("apps.ai.pending_tasks.remove", AsyncMock()) as remove,
        ):
            await free_choice.handle_free_choice_callback(
                f"ffc:free:{TASK_UID}", _callback(f"ffc:free:{TASK_UID}"), ctx, "fa"
            )
        renderer.edit_message.assert_not_awaited()
        renderer.send_text.assert_awaited_once()
        assert renderer.send_text.await_args.args[1] == text(
            "messages.free_choice_failed", locale="fa"
        )
        remove.assert_not_awaited()

    async def test_other_callbacks_are_not_handled(self) -> None:
        ctx, _renderer = _ctx_with_renderer()
        handled = await free_choice.handle_free_choice_callback(
            "menu:purchase", _callback("menu:purchase"), ctx, "fa"
        )
        assert handled is False


@pytest.mark.unit
class TestCopy:
    def test_question_matches_the_approved_wording(self) -> None:
        assert text("messages.free_choice_question", locale="fa") == (
            "اعتبارت برای انجام این کار کافی نیست. ولی برای اینکه کارت لنگ نمونه، "
            "می‌تونی از مدل رایگان ما استفاده کنی که کیفیتش پایین‌تره. "
            "توی صف قرار می‌گیری و بیشتر طول می‌کشه. با مدل رایگان انجام بشه؟"
        )

    def test_buttons_are_confirm_and_decline(self) -> None:
        assert button("free_choice_confirm", "fa") == "تأیید"
        assert button("free_choice_decline", "fa") == "رد"

    def test_english_copy_exists(self) -> None:
        for key in ("messages.free_choice_question", "messages.free_choice_declined"):
            assert text(key, locale="en") != key
        assert button("free_choice_confirm", "en") == "Confirm"
        assert button("free_choice_decline", "en") == "Decline"
