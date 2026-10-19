"""Repeated actions and concurrent topics must stay independent."""

import asyncio

from apps.bots.common import action_requests
from apps.bots.common.conversation import thread_kwargs, topic_scope


async def test_simultaneous_callbacks_only_admit_one_billable_action():
    key = action_requests.key("telegram", 12, 7, "owner", "workspace", "summarize")
    admitted = await asyncio.gather(
        action_requests.claim(key), action_requests.claim(key)
    )
    assert sum(admitted) == 1
    await action_requests.submitted(key, "task-1")
    assert not await action_requests.claim(key)


async def test_actions_are_scoped_by_source_actor_and_workspace():
    a = action_requests.key(12, 7, "owner", "workspace-a", "summarize")
    b = action_requests.key(12, 7, "owner", "workspace-b", "summarize")
    assert a != b
    assert await action_requests.claim(a)
    assert await action_requests.claim(b)


async def test_topic_context_does_not_leak_between_concurrent_requests_or_admin():
    async def check(topic):
        with topic_scope(12, topic):
            await asyncio.sleep(0)
            assert thread_kwargs(12) == {"message_thread_id": topic}
            assert thread_kwargs(999) == {}

    await asyncio.gather(check(10), check(20))
    assert thread_kwargs(12) == {}
