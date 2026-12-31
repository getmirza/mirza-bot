"""Standing orders: who may run one, who pays, where it goes, and that it runs once."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from apps.bots.agent import app_chat, core, standing
from apps.bots.common import models
from server.config import Settings
from tests.test_agent_app import (  # ruff: ignore[unused-import]
    Agent,
    call,
    feed,
    person,
    settings,
    settle,
)
from utils import background

RUN = "b" * 32
REF = f"app{RUN}"


def old_grant(user: str = "u1", workspace: str = "w-team") -> str:
    """Return the grant of a message of last month."""
    with patch.object(core, "GRANT_SECONDS", -30 * 24 * 3600):
        return core.issue(
            user=user, workspace=workspace, platform="telegram", chat="5",
            bot="mirza", locale="fa",
        )  # fmt: skip


def due(**more: object) -> dict:
    return {
        "user_id": "u1", "platform": "telegram", "chat_id": "5", "run": RUN,
        "order": "s1", "grant": old_grant(), "place": "app",
        "task": "صورت‌جلسه بساز", "title": "جلسه‌ی فروش", **more,
    }  # fmt: skip


class Core(Agent):
    """The agent with orders that are due."""

    def __init__(self, *items: dict, answer: object = None) -> None:
        super().__init__(answer)
        self.items = items

    async def __call__(self, path: str, body: dict, wait: float) -> httpx.Response:
        if path == "/due":
            return self.reply({"due": list(self.items)})
        return await super().__call__(path, body, wait)


async def run(agent: Core) -> None:
    with patch.object(core, "post", agent):
        await standing.run_due()
        await settle()
        while tasks := [
            t for t in background.tracked() if t.get_name() == "agent-order"
        ]:
            await tasks[0]


@pytest.fixture
def told() -> Iterator[AsyncMock]:
    with (
        patch.object(standing, "deliver_md_result", AsyncMock()) as deliver,
        patch.object(standing, "find_renderer", lambda _: SimpleNamespace()),
        patch.object(standing, "TELL_AGAIN_SECONDS", (0.0, 0.0)),
    ):
        yield deliver


async def test_a_run_for_the_app_has_a_row_and_is_paid_by_the_orders_workspace() -> (
    None
):
    steps = [{"tool": "make_minutes", "about": "جلسه‌ی فروش", "state": "done"}]
    agent = Core(due(), answer={"status": "ok", "text": "ساختم", "steps": steps})
    await run(agent)
    _, body = agent.asked[0]
    assert (body["run"], body["message_id"]) == (RUN, REF)
    granted = core.read_grant(body["grant"])
    assert granted
    assert (granted.user, granted.workspace) == ("u1", "w-team")
    row, answer = (await feed())["items"]
    assert (row["order"], row["state"], row["steps"]) == ("s1", "done", steps)
    assert "جلسه‌ی فروش" in row["text"]
    assert (answer["text"], answer["reply_to"]) == ("ساختم", REF)
    await run(agent)  # given out again: it is done
    assert len(agent.asked) == 1


async def test_a_run_given_out_after_it_was_done_is_not_called_unrelated() -> None:
    await run(Core(due(), answer={"status": "ok", "text": "", "tools": []}))
    (row,) = (await feed())["items"]
    assert (row["state"], row["reason"]) == ("done", None)


async def test_a_run_whose_order_was_switched_off_says_that() -> None:
    off = {"status": "ok", "text": "", "tools": [], "reason": "switched_off"}
    await run(Core(due(), answer=off))
    (row,) = (await feed())["items"]
    assert (row["state"], row["reason"]) == ("done", "switched_off")


async def test_waiting_orders_leave_the_users_own_place_free() -> None:
    for n in range(app_chat.MAX_WAITING):
        await models.AppMessage(
            user_id="u1", ref=f"app{n:032x}", role="user", content="س",
            state="waiting", rev=n + 1, order="s1",
        ).insert()  # fmt: skip
    with patch.object(core, "post", Agent()):
        said = await call("PUT", f"/app/messages/{REF}", json={"text": "سلام"})
        await settle()
    assert said.status_code == 202


async def test_one_broken_run_does_not_stop_the_next() -> None:
    broken = due(run="d" * 32)
    del broken["task"]
    agent = Core(broken, due())
    await run(agent)
    assert [body["run"] for _, body in agent.asked] == [RUN]


async def test_a_failed_run_uses_its_row_again_and_a_skipped_one_says_so() -> None:
    await run(Core(due(), answer={"status": "failed", "again": True, "reason": "x"}))
    assert [i["state"] for i in (await feed())["items"]] == ["failed"]
    await run(Core(due(), answer={"status": "ok", "text": "", "skipped": True}))
    (row,) = (await feed())["items"]
    assert (row["state"], row["reason"]) == ("done", "not_meant")


async def test_a_run_for_the_messenger_is_told_there(told: AsyncMock) -> None:
    agent = Core(due(place="chat"), answer={"status": "ok", "text": "ساختم"})
    await run(agent)
    assert agent.asked[0][1]["message_id"] == ""
    assert told.await_args.kwargs["result"] == "ساختم"
    assert told.await_args.kwargs["chat_id"] == 5
    assert (await feed())["items"] == []


@pytest.mark.parametrize(
    ("answer", "word"),
    [
        ({"status": "failed", "again": True}, None),
        ({"status": "ok", "text": "", "skipped": True}, None),
        ({"status": "failed", "reason": "provider_402"}, "سکه"),
        ({"status": "failed", "acted": True}, "کامل نشد"),
    ],
)
async def test_the_messenger_hears_of_a_failure_once(
    told: AsyncMock, answer: dict, word: str | None
) -> None:
    await run(Core(due(place="chat"), answer=answer))
    assert told.await_count == (1 if word else 0)
    if word:
        assert word in told.await_args.kwargs["result"]


async def test_a_lost_messenger_stops_nothing_else(told: AsyncMock) -> None:
    told.side_effect = RuntimeError("down")
    items = (due(place="chat"), due(run="c" * 32))
    await run(Core(*items, answer={"status": "ok", "text": "ساختم"}))
    assert (await feed())["items"][0]["state"] == "done"
    with patch.object(standing, "find_renderer", lambda _: None):
        await run(Core(due(place="chat"), answer={"status": "ok", "text": "ساختم"}))


@pytest.mark.parametrize("token", ["x.y", old_grant.__name__])
async def test_a_forged_order_does_not_run(token: str) -> None:
    agent = Core(due(grant=token))
    await run(agent)
    assert agent.asked == []


async def test_a_user_who_lost_the_agent_runs_nothing() -> None:
    agent = Core(due(grant=old_grant("u2")))
    await run(agent)
    assert agent.asked == []


async def test_the_app_shows_orders_and_switches_its_own() -> None:
    orders = [{"id": "s1", "when": "هر ضبط تازه", "state": "on"}]
    state = {"jobs": [], "orders": orders, "orders_left_today": 9}
    doing = {"ref": REF, "steps": []}
    for now, shown in ((doing, doing), ({"ref": "77", "steps": []}, None)):
        with patch.object(
            core, "post", AsyncMock(return_value=Agent.reply({**state, "now": now}))
        ):
            seen = (await call("GET", "/app/feed")).json()
        assert (seen["now"], seen["orders"]) == (shown, orders)
        assert seen["orders_left_today"] == 9
    with patch.object(core, "post", AsyncMock(side_effect=httpx.ReadTimeout("slow"))):
        assert (await call("GET", "/app/feed")).json()["orders"] is None
        off = await call("POST", "/app/orders/s1", json={"on": False})
        assert off.status_code == 503
    for found, status in ((True, 200), (False, 404)):
        agent = Agent({"found": found, "orders": orders})
        with patch.object(core, "post", agent):
            got = await call("POST", "/app/orders/s1", json={"on": False})
        assert got.status_code == status
        path, body = agent.asked[0]
        assert (path, body["user_id"], body["id"], body["on"]) == (
            "/order", "u1", "s1", False,
        )  # fmt: skip
    assert (
        await call("POST", "/app/orders/s1", user="u2", json={"on": True})
    ).status_code == 404


async def test_the_look_goes_on_after_a_failure() -> None:
    looked = AsyncMock(side_effect=[RuntimeError("x"), None, None])
    with (
        patch.object(standing, "LOOK_SECONDS", 0),
        patch.object(standing, "run_due", looked),
    ):
        await standing.start_standing_orders()
        (task,) = [
            t for t in background.tracked() if t.get_name() == "agent-standing-orders"
        ]
        while looked.await_count < 2:
            await standing.asyncio.sleep(0)
        task.cancel()
    with patch.object(Settings, "agent_core_url", ""):
        await standing.start_standing_orders()
    assert app_chat.is_app(REF)
    assert models.AppMessage


async def test_an_answer_that_was_paid_for_is_sent_again(told: AsyncMock) -> None:
    told.side_effect = [RuntimeError("flood"), None]
    agent = Core(due(place="chat"), answer={"status": "ok", "text": "ساختم"})
    await run(agent)
    assert told.await_count == 2
    assert [path for path, _ in agent.asked] == ["/turn"]


async def test_the_order_of_a_user_who_left_is_switched_off(told: AsyncMock) -> None:
    told.side_effect = RuntimeError("Forbidden: bot was blocked by the user")
    agent = Core(due(place="chat"), answer={"status": "ok", "text": "ساختم"})
    await run(agent)
    assert told.await_count == 1
    path, body = agent.asked[-1]
    assert (path, body["user_id"], body["id"], body["on"]) == (
        "/order", "u1", "s1", False,
    )  # fmt: skip
