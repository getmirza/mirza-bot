"""Replaying failed AI Toolkit tasks to the original user."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.ai import replay
from apps.ai.replay import ReplayError, replay_task

_META = {
    "chat_id": 71390093,
    "message_id": 6234,
    "reply_to_message_id": 6233,
    "bot_name": "mirzabenevisbot",
    "user_id": "u1",
    "workspace_id": "w1",
    "locale": "fa",
    "user_prompt": "خلاصه",
    "task_uid": "stale",
}


def _task(**overrides: object) -> dict:
    data: dict = {
        "uid": "old-1",
        "task_status": "error",
        "file_url": "https://x.com/a/status/1",
        "user_id": "u1",
        "workspace_id": "w1",
        "meta_data": dict(_META),
    }
    data.update(overrides)
    return data


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, nx: bool = False, ex: int = 0) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


@pytest.fixture
def env():
    redis = FakeRedis()
    renderer = AsyncMock()
    with (
        patch.object(replay, "get_redis", return_value=redis),
        patch(
            "apps.bots.common.media_flow.submit_transcribe_url",
            AsyncMock(return_value="new-1"),
        ) as submit,
        patch("apps.ai.pending_tasks.add", AsyncMock()) as add,
        patch(
            "apps.bots.common.renderer_registry.get_renderer",
            return_value=renderer,
        ),
    ):
        yield SimpleNamespace(redis=redis, submit=submit, add=add, renderer=renderer)


async def test_replays_failed_task_with_original_routing(env) -> None:
    with patch.object(
        replay, "fetch_task", AsyncMock(return_value=("transcribe", _task()))
    ):
        outcome = await replay_task("old-1")

    assert outcome.new_uid == "new-1"
    url, user_id, meta, workspace_id = env.submit.await_args.args
    assert (url, user_id, workspace_id) == ("https://x.com/a/status/1", "u1", "w1")
    assert meta["chat_id"] == 71390093
    assert meta["reply_to_message_id"] == 6233
    assert meta["retry_of"] == "old-1"
    assert "task_uid" not in meta
    env.add.assert_awaited_once()
    assert env.add.await_args.kwargs["task_uid"] == "new-1"
    env.renderer.edit_message.assert_awaited_once()
    assert env.redis.store["task_replayed:old-1"] == "new-1"


async def test_second_replay_is_refused(env) -> None:
    with patch.object(
        replay, "fetch_task", AsyncMock(return_value=("transcribe", _task()))
    ):
        await replay_task("old-1")
        with pytest.raises(ReplayError, match="already replayed as new-1"):
            await replay_task("old-1")

    assert env.submit.await_count == 1


async def test_completed_task_needs_force(env) -> None:
    task = _task(task_status="completed")
    fetch = AsyncMock(return_value=("transcribe", task))
    with (
        patch.object(replay, "fetch_task", fetch),
        pytest.raises(ReplayError, match="not error"),
    ):
        await replay_task("old-1")
    with patch.object(replay, "fetch_task", fetch):
        outcome = await replay_task("old-1", force=True)

    assert outcome.new_uid == "new-1"


async def test_submit_failure_releases_the_replay_claim(env) -> None:
    env.submit.side_effect = RuntimeError("toolkit down")
    fetch = AsyncMock(return_value=("transcribe", _task()))
    with patch.object(replay, "fetch_task", fetch), pytest.raises(RuntimeError):
        await replay_task("old-1")

    assert "task_replayed:old-1" not in env.redis.store


async def test_task_without_chat_routing_is_refused(env) -> None:
    task = _task(meta_data={"user_id": "u1"})
    fetch = AsyncMock(return_value=("transcribe", task))
    with (
        patch.object(replay, "fetch_task", fetch),
        pytest.raises(ReplayError, match="routing"),
    ):
        await replay_task("old-1")


async def test_promptic_replay_resubmits_prompt_and_inputs(env) -> None:
    task = _task(prompt_name="summarize", input_variables={"content": "x"})
    execute = AsyncMock(return_value={"uid": "new-p"})
    with (
        patch.object(replay, "fetch_task", AsyncMock(return_value=("promptic", task))),
        patch("apps.ai.clients.PrompticClient.execute", execute),
        patch(
            "apps.bots.common.media_flow.webhook_url_for",
            return_value="https://bot/hook",
        ),
    ):
        outcome = await replay_task("old-1")

    assert outcome.new_uid == "new-p"
    kwargs = execute.await_args.kwargs
    assert kwargs["prompt_name"] == "summarize"
    assert kwargs["input_variables"] == {"content": "x"}
    assert kwargs["webhook_url"] == "https://bot/hook"


async def test_fetch_task_tries_each_type_until_found() -> None:
    def response(status: int, body: dict | None = None) -> MagicMock:
        resp = MagicMock(status_code=status)
        resp.json.return_value = body or {}
        return resp

    client = MagicMock()
    client.get = AsyncMock(
        side_effect=[response(404), response(200, {"uid": "t", "task_status": "error"})]
    )
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    with patch.object(replay, "toolkit_client", return_value=client):
        kind, task = await replay.fetch_task("t")

    assert kind == "ocr"
    assert task["uid"] == "t"


async def test_non_admin_callback_is_swallowed_without_replay() -> None:
    event = SimpleNamespace(data="replay:old-1", platform="telegram", chat_id=5)
    ctx = SimpleNamespace(renderer=AsyncMock())
    with (
        patch.object(replay, "_is_admin_chat", return_value=False),
        patch.object(replay, "replay_task", AsyncMock()) as run,
    ):
        assert await replay.handle_replay_callback(event, ctx) is True

    run.assert_not_awaited()
    ctx.renderer.send_text.assert_not_awaited()


async def test_non_admin_command_falls_through() -> None:
    event = SimpleNamespace(platform="telegram", chat_id=5, message_id=1)
    ctx = SimpleNamespace(renderer=AsyncMock())
    with patch.object(replay, "_is_admin_chat", return_value=False):
        assert await replay.handle_replay_command(event, ctx, "/replay x") is False


async def test_admin_command_reports_new_uid() -> None:
    event = SimpleNamespace(platform="telegram", chat_id=1, message_id=9)
    ctx = SimpleNamespace(renderer=AsyncMock())
    outcome = replay.ReplayOutcome("old-1", "transcribe", "new-1", {})
    with (
        patch.object(replay, "_is_admin_chat", return_value=True),
        patch.object(replay, "replay_task", AsyncMock(return_value=outcome)),
    ):
        assert await replay.handle_replay_command(event, ctx, "/replay old-1")

    sent = ctx.renderer.send_text.await_args.args[1]
    assert "new-1" in sent


def test_admin_alert_has_replay_button() -> None:
    from apps.bots.common import keyboards as kb

    keyboard = kb.replay_task_keyboard("old-1")
    assert keyboard.rows[0][0].callback_data == "replay:old-1"
