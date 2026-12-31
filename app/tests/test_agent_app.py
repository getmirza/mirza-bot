"""The agent chat from the Qalam app: who gets in, what is kept, where answers go."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import httpx
import pytest
import pytest_asyncio

from apps.bots.agent import app_chat, core
from apps.bots.common import models
from server.config import Settings
from server.server import app
from utils import background

BASE = "/api/bot/v1/agent"
REF = "app" + "a" * 32
OK = {"status": "ok", "text": "جواب", "acted": False, "tools": ["library_search:ok"]}


@pytest.fixture(autouse=True)
def settings() -> Iterator[None]:
    with (
        patch.object(Settings, "agent_core_url", "http://agent"),
        patch.object(Settings, "agent_core_key", "k"),
        patch.object(Settings, "agent_grant_secret", "s"),
        patch.object(Settings, "agent_core_users", "u1"),
    ):
        yield


@pytest_asyncio.fixture(autouse=True)
async def person(db: None) -> AsyncIterator[None]:
    for model in (models.AppMessage, models.BotUser, models.Message):
        await model.get_pymongo_collection().delete_many({})
    for user, chat in (("u1", "5"), ("u2", "6")):
        await models.BotUser(
            user_id=user, usso_user_id=user, telegram_user_id=chat,
            platform_user_id=chat, telegram_workspace_id=f"w-{user}",
        ).insert()  # fmt: skip
    yield
    app.dependency_overrides.clear()


class Agent:
    """The agent service: remembers what it was asked."""

    def __init__(self, answer: object = None, wait: float = 0) -> None:
        self.answer = answer or OK
        self.wait = wait
        self.asked: list[tuple[str, dict]] = []

    async def __call__(self, path: str, body: dict, _: float) -> httpx.Response:
        if path == "/jobs":
            return self.reply({"jobs": [{"id": "o1", "label": "پی‌دی‌اف"}]})
        self.asked.append((path, body))
        await asyncio.sleep(self.wait)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.reply(self.answer)

    @staticmethod
    def reply(value: object) -> httpx.Response:
        return httpx.Response(
            200, json=value, request=httpx.Request("POST", "http://agent")
        )


async def call(
    method: str, path: str, user: str | None = "u1", **more: object
) -> httpx.Response:
    app.dependency_overrides.clear()
    if user:
        app.dependency_overrides[app_chat._auth] = lambda: SimpleNamespace(
            uid=user, workspace_id=f"app-{user}"
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bot"
    ) as client:
        return await client.request(method, f"{BASE}{path}", **more)  # type: ignore[arg-type]


async def say(agent: Agent, text: str = "سلام", ref: str = REF, **more: object) -> dict:
    with patch.object(core, "post", agent):
        reply = await call("PUT", f"/app/messages/{ref}", json={"text": text, **more})
        assert reply.status_code == 202, reply.text
        await settle()
    return reply.json()


async def settle() -> None:
    while tasks := [t for t in background.tracked() if t.get_name() == "agent-app"]:
        await asyncio.gather(*tasks)


async def feed(since: int = 0) -> dict:
    with patch.object(core, "post", Agent()):
        return (await call("GET", f"/app/feed?since={since}")).json()


def grant() -> dict[str, str]:
    token = core.issue(
        user="u1", workspace="w1", platform="telegram", chat="5", bot="mirza",
        locale="fa",
    )  # fmt: skip
    return {"authorization": f"Bearer {token}"}


async def test_only_a_signed_in_user_with_the_agent_gets_in() -> None:
    assert (await call("GET", "/app/feed", user=None)).status_code == 401
    # Another account: the app then shows its old page.
    for method, path, body in (
        ("GET", "/app/feed", None),
        ("PUT", f"/app/messages/{REF}", {"text": "x"}),
        ("GET", f"/app/files/{REF}", None),
        ("POST", f"/app/messages/{REF}/answer", {"yes": True}),
    ):
        reply = await call(method, path, user="u2", json=body)
        assert reply.status_code == 404
        # The app looks for these words (MirzaApi.kt, NO_AGENT).
        assert "No agent for this account" in reply.text


async def test_a_question_is_asked_in_the_same_session_as_the_bots_chat() -> None:
    agent = Agent()
    await say(agent)
    path, body = agent.asked[0]
    assert path == "/turn"
    assert (body["user_id"], body["platform"], body["chat_id"]) == (
        "u1", "telegram", "5",
    )  # fmt: skip
    assert body["message_id"] == REF
    opened = core.read_grant(body["grant"])
    assert opened
    assert (opened.user, opened.workspace, opened.chat) == ("u1", "app-u1", "5")
    question, answer = (await feed())["items"]
    assert (question["state"], question["role"]) == ("done", "user")
    assert (answer["text"], answer["reply_to"]) == ("جواب", REF)


async def test_the_same_question_sent_twice_is_asked_once() -> None:
    agent = Agent(wait=0.02)
    with patch.object(core, "post", agent):
        await asyncio.gather(
            *(call("PUT", f"/app/messages/{REF}", json={"text": "س"}) for _ in range(3))
        )
        await settle()
    await say(agent)
    await say(agent, retry=True)  # it did not fail
    assert len(agent.asked) == 1
    assert len((await feed())["items"]) == 2


async def test_a_burst_of_questions_does_not_block_the_messenger() -> None:
    for n in range(app_chat.MAX_WAITING):
        await models.AppMessage(
            user_id="u1", ref=f"app{n:032x}", role="user", content="س",
            state="waiting", rev=n + 1,
        ).insert()  # fmt: skip
    path = f"/app/messages/{REF}"
    assert (await call("PUT", path, json={"text": "س"})).status_code == 429
    assert (await feed())["items"][-1]["ref"] != REF


async def test_a_failed_question_says_why_and_can_be_asked_again() -> None:
    await say(Agent({"status": "failed", "acted": False, "reason": "provider_402"}))
    items = (await feed())["items"]
    assert [(i["state"], i["reason"]) for i in items] == [("failed", "no_credit")]
    await say(Agent())  # a repeat is not a retry
    assert (await feed())["items"][0]["state"] == "failed"
    await say(Agent(), retry=True)
    assert [i["state"] for i in (await feed())["items"]] == ["done", "done"]


async def test_when_something_was_done_it_is_told_not_asked_again() -> None:
    await say(Agent(httpx.ReadTimeout("slow")))
    question, answer = (await feed())["items"]
    assert question["state"] == "done"
    assert "نتوانستم" in answer["text"]


async def test_what_was_asked_in_the_app_is_delivered_there_only() -> None:
    ref = {"reply_to": REF}
    with patch.object(app_chat, "_store", AsyncMock(return_value="f1")) as store:
        # No messenger is connected here: anything sent to one would fail.
        for body in (
            {"text": "ساخته نشد", **ref},
            {"text": "# متن", "title": "خلاصه", "action": "summarize", **ref},
            {"text": "ساخته شود؟", "question": "o3", **ref},
        ):
            sent = await call("POST", "/send", headers=grant(), json=body)
            assert app_chat.is_app(sent.json()["message_id"])
        meta = quote(json.dumps({"name": "جلسه.pdf", "caption": "پی‌دی‌اف", **ref}))
        sent = await call(
            "POST", "/file", content=b"%PDF",
            headers={**grant(), "x-file-meta": meta},
        )  # fmt: skip
    store.assert_awaited_once_with("جلسه.pdf", b"%PDF")
    items = (await feed())["items"]
    assert [i["kind"] for i in items] == ["text", "result", "confirm", "file"]
    assert items[3]["file"] == {"kind": "document", "bytes": 4}
    stored = SimpleNamespace(
        readchunk=AsyncMock(side_effect=[b"%P", b"DF", b""]), length=4
    )
    files = SimpleNamespace(open_download_stream=AsyncMock(return_value=stored))
    with (
        patch.object(app_chat, "_files", return_value=files),
        patch.object(app_chat, "ObjectId"),
    ):
        got = await call("GET", f"/app/files/{sent.json()['message_id']}")
    assert (got.content, got.headers["content-length"]) == (b"%PDF", "4")
    # A message from the messenger still goes to the messenger.
    bot = await call(
        "POST", "/send", headers=grant(), json={"text": "x", "reply_to": "7"}
    )
    assert bot.status_code == 503


async def test_a_yes_is_sent_once_and_the_question_becomes_its_outcome() -> None:
    sent = await call(
        "POST", "/send", headers=grant(),
        json={"text": "برداشته شود؟", "question": "d1", "reply_to": REF},
    )  # fmt: skip
    path = f"/app/messages/{sent.json()['message_id']}/answer"
    with patch.object(core, "post", Agent(httpx.ConnectError("down"))):
        assert (await call("POST", path, json={"yes": True})).status_code == 503
    assert (await feed())["items"][0]["state"] == "open"
    agent = Agent({"text": "برداشته شد"})
    with patch.object(core, "post", agent):
        first = (await call("POST", path, json={"yes": True})).json()
        again = (await call("POST", path, json={"yes": False})).json()
    assert first["state"] == "closed"
    assert first["text"] == again["text"] == "برداشته شد"
    assert [(p, b["id"], b["yes"]) for p, b in agent.asked] == [("/answer", "d1", True)]


async def test_the_app_reads_only_what_is_new_and_what_is_being_made() -> None:
    await say(Agent())
    first = await feed()
    assert first["jobs"] == [{"id": "o1", "label": "پی‌دی‌اف"}]
    old = models.AppMessage.get_pymongo_collection()
    await old.update_many({}, {"$inc": {"rev": -60_000}})
    await say(Agent(), ref="app" + "b" * 32)
    new = await feed(first["cursor"])
    assert {i["reply_to"] or i["ref"] for i in new["items"]} == {"app" + "b" * 32}


async def test_a_restart_asks_what_waited_and_frees_what_was_cut_off() -> None:
    for ref, state in (("app" + "c" * 32, "answering"), (REF, "waiting")):
        await models.AppMessage(
            user_id="u1", ref=ref, role="user", content="س", state=state,
            rev=int(time.time() * 1000), workspace_id="app-u1",
        ).insert()  # fmt: skip
    agent = Agent()
    with patch.object(core, "post", agent):
        await app_chat.recover()
        await settle()
    assert [body["message_id"] for _, body in agent.asked] == [REF]
    assert core.read_grant(agent.asked[0][1]["grant"]).workspace == "app-u1"  # type: ignore[union-attr]
    states = {
        i["ref"]: i["state"] for i in (await feed())["items"] if i["role"] == "user"
    }
    assert states == {REF: "done", "app" + "c" * 32: "failed"}
