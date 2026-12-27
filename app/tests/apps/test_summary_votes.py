from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common import delivery
from apps.bots.common.callbacks.dispatcher import handle_callback_event
from apps.bots.common.events import CallbackEvent, Sender


@pytest.mark.parametrize("action", ["summarize", "translate", None])
def test_only_readable_results_offer_a_vote(action):
    token = delivery._button_facts.set(delivery._ButtonFacts())
    try:
        delivery._set_button_facts(
            result="خلاصه",
            content_type="text",
            derived=True,
            source_kind="text",
            quiz_button=False,
            action_name=action,
            auto_structured=False,
            duration_seconds=0,
            provider_meta=None,
            task_uid="task",
        )
        rows = delivery._actions_keyboard("text").rows
        votes = [
            b.callback_data
            for row in rows
            for b in row
            if b.callback_data.startswith("summary_vote:")
        ]
        if votes:
            # On top, where it is seen.
            assert rows[0][0].callback_data == "summary_vote:up"
        assert votes == (
            ["summary_vote:up", "summary_vote:down"]
            if action in delivery.RATEABLE_ACTIONS
            else []
        )
    finally:
        delivery._button_facts.reset(token)


@pytest.mark.parametrize("platform", ["telegram", "bale"])
async def test_vote_changes_in_place_and_never_resubmits(platform):
    from apps.bots.common.summary_votes import collection

    ctx = SimpleNamespace(renderer=AsyncMock(), bot_name="test")
    event = CallbackEvent(
        platform=platform,
        chat_id=12,
        message_id=34,
        callback_id="x",
        sender=Sender(id=56),
    )
    with patch(
        "apps.bots.common.settings.get_user_locale", AsyncMock(return_value="fa")
    ):
        for value in ("up", "up", "down"):
            event.data = "summary_vote:" + value
            await handle_callback_event(event, ctx)
    assert ctx.renderer.answer_callback.await_count == 3
    ctx.renderer.send_text.assert_not_awaited()
    assert await collection().count_documents({"platform": platform}) == 1
    assert (await collection().find_one({"platform": platform}))["helpful"] is False


async def test_failure_does_not_claim_success():
    from apps.bots.common.summary_votes import handle_vote

    ctx = SimpleNamespace(renderer=AsyncMock(), bot_name="test")
    event = CallbackEvent(
        chat_id=12,
        message_id=34,
        callback_id="x",
        sender=Sender(id=56),
        data="summary_vote:up",
    )
    with patch("apps.bots.common.summary_votes.collection", side_effect=TimeoutError):
        await handle_vote(event, ctx, "fa")
    assert "نشد" in ctx.renderer.answer_callback.await_args.args[1]
