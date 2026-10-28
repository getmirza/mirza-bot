"""Every task, support case and button task keeps the trace it belongs to."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from apps.ai import delivery_ledger as ledger
from apps.ai import pending_tasks
from apps.bots.common import feedback_cases
from apps.bots.common.callbacks.chat import _parent_trace
from apps.bots.common.models import FeedbackCase, TaskDelivery
from utils.tracing import new_trace_id, trace_scope


@pytest.fixture(autouse=True)
async def clean(db):
    await TaskDelivery.delete_all()
    await FeedbackCase.delete_all()
    yield
    await TaskDelivery.delete_all()
    await FeedbackCase.delete_all()


async def test_task_without_trace_gets_the_active_one():
    trace = new_trace_id()
    meta = {"chat_id": 12, "action_name": "summarize"}
    with (
        trace_scope(trace),
        patch.object(pending_tasks, "get_redis", return_value=None),
    ):
        await pending_tasks.add("button-task", "promptic", "owner", meta)
    row = await ledger.get("button-task")
    assert row["meta_data"]["trace_id"] == trace
    assert meta["trace_id"] == trace  # callers see the stamped meta


async def test_task_keeps_its_own_trace():
    mine, active = new_trace_id(), new_trace_id()
    with (
        trace_scope(active),
        patch.object(pending_tasks, "get_redis", return_value=None),
    ):
        await pending_tasks.add(
            "media-task", "transcribe", "owner", {"trace_id": mine}
        )
    row = await ledger.get("media-task")
    assert row["meta_data"]["trace_id"] == mine


async def test_support_case_stores_trace():
    trace = new_trace_id()
    with trace_scope(trace):
        case = await feedback_cases.register(
            platform="telegram",
            bot_name="b",
            chat_id="1",
            message_id="2",
            user_id="u",
            platform_user_id="1",
            kind="user_support",
        )
    assert case["trace_id"] == trace


async def test_failed_task_case_uses_the_task_trace():
    task_trace = new_trace_id()
    with trace_scope(new_trace_id()):
        case = await feedback_cases.register(
            platform="telegram",
            bot_name="b",
            chat_id="1",
            message_id="3",
            user_id="u",
            platform_user_id="1",
            task_uid="t1",
            trace_id=task_trace,
        )
    assert case["trace_id"] == task_trace


async def test_button_links_to_source_result_trace():
    source = new_trace_id()
    artifact = SimpleNamespace(meta_data={"task_uid": "src", "trace_id": source})
    linked = await _parent_trace(artifact)
    assert linked == {"parent_trace_id": source, "parent_task_uid": "src"}


async def test_button_on_old_result_finds_trace_in_ledger():
    source = new_trace_id()
    await ledger.register("old-src", "transcribe", "owner", {"trace_id": source})
    artifact = SimpleNamespace(meta_data={"task_uid": "old-src"})
    linked = await _parent_trace(artifact)
    assert linked["parent_trace_id"] == source


async def test_button_without_source_adds_nothing():
    assert await _parent_trace(None) == {}
    assert await _parent_trace(SimpleNamespace(meta_data={})) == {}
