"""The agent core: who gets it, what a grant allows, and who answers when it fails."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import httpx
import pytest
import pytest_asyncio

from apps.bots.agent import core, core_routes
from apps.bots.common import context, models
from apps.bots.common.events import (
    CallbackEvent,
    MessageEvent,
    MessageRef,
    PlatformCapabilities,
    Sender,
)
from apps.bots.common.handler_context import BotRuntimeContext
from server.config import Settings
from server.server import app
from utils import prom
from utils.i18n import text

BASE = "/api/bot/v1/agent"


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
async def clean(db: None) -> None:
    for model in (models.Message, models.Artifact, models.AgentCommand):
        await model.get_pymongo_collection().delete_many({})


def grant(**changes: object) -> str:
    return core.sign({
        "t": "grant", "user": "u1", "workspace": "w1", "platform": "telegram",
        "chat": "5", "bot": "mirza", "locale": "fa", "turn": "t1",
        "exp": time.time() + 60, **changes,
    })  # fmt: skip


class Engine:
    """AI Toolkit as the routes see it: keeps requests, answers from a dict."""

    def __init__(self, **answers: object) -> None:
        self.answers = answers
        self.seen: list[httpx.Request] = []

    def __call__(self, **_: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url="http://toolkit", transport=httpx.MockTransport(self.reply)
        )

    def reply(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        value = self.answers.get(request.url.path.strip("/").replace("/", "_"), {})
        if isinstance(value, int):
            return httpx.Response(value, json={"error_code": "insufficient_quota"})
        return httpx.Response(200, json=value)


async def ask(
    method: str, path: str, *, token: str | None = None, **more: object
) -> httpx.Response:
    headers = {"authorization": f"Bearer {token or grant()}"}
    headers |= more.pop("headers", {})  # type: ignore[arg-type]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bot"
    ) as client:
        return await client.request(method, f"{BASE}{path}", headers=headers, **more)  # type: ignore[arg-type]


@pytest.mark.asyncio
class TestGrant:
    async def test_only_a_live_grant_of_an_allowed_user_opens_the_routes(self) -> None:
        body = {"name": "remember", "args": {"memory": "x"}}
        forged = grant().rsplit(".", 1)[0] + "." + "0" * 64
        for bad in (
            forged,
            "nonsense",
            grant(exp=time.time() - 1),
            core.sign({"t": "file", "user": "u1", "at": "x", "exp": time.time() + 9}),
        ):
            assert (
                await ask("POST", "/action", token=bad, json=body)
            ).status_code == 401

    async def test_the_public_proxy_never_reaches_them(self) -> None:
        reply = await ask("GET", "/message/1", headers={"x-forwarded-for": "1.2.3.4"})
        assert reply.status_code == 404

    async def test_paid_work_still_arrives_after_the_agent_is_switched_off(
        self,
    ) -> None:
        with patch.object(Settings, "agent_core_users", ""):
            assert not core.enabled_for("u1")
            assert core.read_grant(grant()) is not None
            assert core.renew(grant()) is None  # but no order starts anew

    async def test_off_without_a_secret(self) -> None:
        with patch.object(Settings, "agent_grant_secret", None):
            assert not core.enabled_for("u1")
            assert core.read_grant(grant()) is None


@pytest.mark.asyncio
class TestEngines:
    async def test_the_user_always_comes_from_the_grant(self) -> None:
        engine = Engine(promptic={"uid": "p1"})
        with patch.object(core_routes, "toolkit_client", engine):
            reply = await ask(
                "POST",
                "/engine/promptic?prompt_name=summarize",
                json={
                    "user_id": "victim",
                    "workspace_id": "x",
                    "webhook_url": "http://e",
                },
            )
        assert reply.json() == {"uid": "p1"}
        assert json.loads(engine.seen[0].content) == {
            "user_id": "u1",
            "workspace_id": "w1",
        }

    async def test_what_is_not_on_the_list_is_refused(self) -> None:
        engine = Engine()
        with patch.object(core_routes, "toolkit_client", engine):
            for method, path in (
                ("POST", "/engine/transcribes"),
                ("POST", "/engine/promptic?prompt_name=blog"),
                ("POST", "/engine/promptic"),
                ("GET", "/engine/promptic/a/../../x"),
                ("GET", "/engine/library/sources/s1"),
                ("DELETE", "/engine/promptic/p1"),
            ):
                assert (await ask(method, path, json={})).status_code in (404, 405)
        assert engine.seen == []

    async def test_another_users_task_is_not_found(self) -> None:
        engine = Engine(promptic_p1={"user_id": "u2", "result": "secret"})
        with patch.object(core_routes, "toolkit_client", engine):
            for path in ("/engine/promptic/p1", "/engine/promptic/p1/result"):
                assert (await ask("GET", path)).status_code == 404
            engine.answers["promptic_p1"] = {"user_id": "u1", "result": "mine"}
            assert (await ask("GET", "/engine/promptic/p1")).json()["result"] == "mine"

    async def test_a_made_file_is_read_by_its_owner_only(self) -> None:
        engine = Engine(convert={"storage_uri": "media:m1"})
        with (
            patch.object(core_routes, "toolkit_client", engine),
            patch.object(
                core_routes,
                "download_media_storage_uri",
                AsyncMock(return_value=b"PDF"),
            ) as get,
        ):
            made = (await ask("POST", "/engine/convert", json={})).json()
            assert "media:m1" not in json.dumps(made)
            head = {"x-file-ref": made["file"]}
            assert (await ask("GET", "/file", headers=head)).content == b"PDF"
            get.assert_awaited_once_with("media:m1")
            with patch.object(Settings, "agent_core_users", "u1,u2"):
                other = await ask("GET", "/file", token=grant(user="u2"), headers=head)
            assert other.status_code == 404
            bad = await ask("GET", "/file", headers={"x-file-ref": grant()})
            assert bad.status_code == 404

    async def test_library_changes_name_the_user(self) -> None:
        engine = Engine()
        with patch.object(core_routes, "toolkit_client", engine):
            await ask("DELETE", "/engine/library/sources/s1")
            await ask("PATCH", "/engine/library/sources/s1", json={"title": "ن"})
        assert [(r.method, r.url.params["user_id"]) for r in engine.seen] == [
            ("DELETE", "u1"),
            ("PATCH", "u1"),
        ]

    async def test_the_model_is_charged_to_the_user_and_answers_as_a_stream(
        self,
    ) -> None:
        call = {"id": "c", "type": "function", "function": {"name": "a"}}
        engine = Engine(
            openai_v1_chat_completions={
                "id": "x", "created": 1, "model": "m", "usage": {"prompt_tokens": 3},
                "choices": [{
                    "message": {"role": "assistant", "content": "", "tool_calls": [call]},
                    "finish_reason": "tool_calls",
                }],
            }
        )  # fmt: skip
        with patch.object(core_routes, "toolkit_client", engine):
            reply = await ask(
                "POST", "/llm/chat/completions", json={"stream": True, "user_id": "v"}
            )
            engine.answers = {"openai_v1_chat_completions": 402}
            poor = await ask("POST", "/llm/chat/completions", json={})
        sent = json.loads(engine.seen[0].content)
        assert sent == {"user_id": "u1", "workspace_id": "w1"}
        piece = json.loads(reply.text.split("\n")[0].removeprefix("data: "))
        assert piece["choices"][0]["delta"]["tool_calls"] == [{**call, "index": 0}]
        assert piece["usage"] == {"prompt_tokens": 3}
        assert poor.status_code == 402


def _renderer() -> AsyncMock:
    renderer = AsyncMock()
    for name in ("send_text", "send_inline_text", "send_document", "send_voice"):
        getattr(renderer, name).return_value = SimpleNamespace(id=77)
    return renderer


async def _stored(message_id: str, value: str, user_id: str = "u1") -> None:
    await context.store_artifact_message(
        platform="telegram", platform_chat_id="5", platform_message_id=message_id,
        reply_to_platform_message_id=None, user_id=user_id, workspace_id="w1",
        source_type="text", artifact_content=value, base_name="جزوه",
        meta_data={"task_uid": "job1"},
    )  # fmt: skip


@pytest.mark.asyncio
class TestChatRoutes:
    async def test_messages_of_this_user_only(self) -> None:
        await _stored("40", "متن من")
        await _stored("41", "متن دیگری", user_id="u2")
        mine = (await ask("GET", "/message/40")).json()
        assert (mine["text"], mine["title"], mine["task_uid"]) == (
            "متن من", "جزوه", "job1",
        )  # fmt: skip
        assert (await ask("GET", "/message/41")).status_code == 404

    async def test_the_question_has_real_button_labels(self) -> None:
        for locale in ("fa", "en"):
            for answer in ("yes", "no"):
                assert text(f"agent.{answer}", locale=locale) != f"agent.{answer}"

    async def test_a_file_the_bot_read_itself_is_renamed_and_removed(self) -> None:
        await context.store_artifact_message(
            platform="telegram", platform_chat_id="5", platform_message_id="60",
            reply_to_platform_message_id=None, user_id="u1", workspace_id="w1",
            source_type="document", artifact_content="متن", base_name="bagh",
            mime_type="text/plain",
        )  # fmt: skip
        file_id = (await ask("GET", "/message/60")).json()["file_id"]
        path = f"/document/{file_id.removeprefix('doc-')}"
        assert file_id.startswith("doc-")
        with patch.object(Settings, "agent_core_users", "u1,u2"):
            other = await ask("DELETE", path, token=grant(user="u2"))
        assert other.status_code == 404
        assert (await ask("PATCH", path)).status_code == 422
        renamed = await ask("PATCH", path, json={"title": "باغ"})
        assert renamed.status_code == 204
        assert (await ask("GET", "/message/60")).json()["title"] == "باغ"
        assert (await ask("DELETE", path)).status_code == 204
        assert (await ask("DELETE", path)).status_code == 404

    async def test_texts_go_to_the_grants_chat_and_results_are_kept(self) -> None:
        renderer = _renderer()
        with patch.object(core_routes, "find_renderer", return_value=renderer):
            await ask("POST", "/send", json={"text": "a <b", "reply_to": "9"})
            await ask("POST", "/send", json={"text": "حذف؟", "question": "d1"})
            with patch.object(
                core_routes,
                "deliver_md_result",
                AsyncMock(return_value=SimpleNamespace(message_id=80, base_name=None)),
            ):
                await ask(
                    "POST",
                    "/send",
                    json={"text": "# خلاصه", "title": "خلاصه", "action": "summarize"},
                )
        assert renderer.send_text.await_args.args == (5, "a &lt;b")
        keys = renderer.send_inline_text.await_args.args[2].rows[0]
        assert [k.callback_data for k in keys] == ["agc:yes:d1", "agc:no:d1"]
        shown = (await ask("GET", "/message/80")).json()
        assert (shown["text"], shown["title"]) == ("# خلاصه", "خلاصه")

    async def test_files_and_voices(self) -> None:
        renderer = _renderer()

        async def push(kind: str) -> None:
            meta = quote(json.dumps({"name": "ف.mp3", "kind": kind}))
            reply = await ask(
                "POST", "/file", headers={"x-file-meta": meta}, content=b"DATA"
            )
            assert reply.json() == {"message_id": "77"}

        with patch.object(core_routes, "find_renderer", return_value=renderer):
            await push("document")
            assert renderer.send_document.await_args.args == (5, b"DATA", "ف.mp3")
            with patch.object(
                core_routes, "mp3_to_ogg", AsyncMock(return_value=(b"OGG", 3))
            ):
                await push("voice")
                assert renderer.send_voice.await_args.args == (5, b"OGG")
                renderer.send_voice.side_effect = RuntimeError("voices refused")
                await push("voice")
        assert renderer.send_document.await_count == 2

    async def test_memory_and_screens(self) -> None:
        async def act(name: str, **args: str) -> httpx.Response:
            return await ask("POST", "/action", json={"name": name, "args": args})

        assert (await act("remember", memory="کوتاه")).json() == {"remembered": "کوتاه"}
        assert (await act("forget", number="1")).json() == {"forgotten": "کوتاه"}
        assert (await act("summarize")).status_code == 404
        assert (await act("set_language", language="xx")).status_code == 422
        assert (await act("balance")).status_code == 409  # no message is open


def _event(text: str = "سلام", **more: object) -> MessageEvent:
    return MessageEvent(
        chat_id=5, message_id=60, text=text, sender=Sender(id=5), **more
    )  # type: ignore[arg-type]


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext("mirza", "telegram", renderer, PlatformCapabilities())


async def _say(event: MessageEvent, answer: object, user: str = "u1") -> tuple:
    """Return (handled, what the agent was asked, what was delivered)."""
    post = AsyncMock(side_effect=answer if isinstance(answer, Exception) else None)
    if not isinstance(answer, Exception):
        post.return_value = httpx.Response(
            200, json=answer, request=httpx.Request("POST", "http://agent")
        )
    deliver = AsyncMock(return_value=SimpleNamespace(message_id=61))
    with (
        patch.object(core, "post", post),
        patch.object(core, "deliver_md_result", deliver),
    ):
        handled = await core.try_handle(
            event, _ctx(_renderer()), sentence=event.text or "", usso_uid=user,
            bot_user=None, workspace_id="w1", locale="fa",
        )  # fmt: skip
    asked = post.await_args.args[1] if post.await_args else None
    said = deliver.await_args.kwargs["result"] if deliver.await_args else None
    return handled, asked, said


OK = {"status": "ok", "text": "جواب", "acted": False, "tools": []}


@pytest.mark.asyncio
class TestTryHandle:
    async def test_other_users_groups_and_commands_keep_the_old_path(self) -> None:
        for event, user in (
            (_event(), "u2"),
            (_event(chat_type="group"), "u1"),
            (_event("/start"), "u1"),
        ):
            assert await _say(event, OK, user) == (False, None, None)

    async def test_the_answer_is_sent_and_kept_with_the_replied_text(self) -> None:
        await _stored("40", "متن جزوه")
        handled, asked, said = await _say(_event(reply_to=MessageRef(40)), OK)
        assert (handled, said) == (True, "جواب")
        assert asked["reply"]["text"] == "متن جزوه"
        assert asked["recent"][0]["id"] == "m40"
        assert asked["forwarded"] is False
        theirs = _event("دارم خانه می‌خرم", metadata={"forwarded": True})
        assert (await _say(theirs, OK))[1]["forwarded"] is True
        opened = core.read_grant(asked["grant"])
        assert (opened.user, opened.workspace, opened.chat) == ("u1", "w1", "5")
        kept = await models.Message.find_one({"platform_message_id": "61"})
        assert kept.content == "جواب"
        assert core.live == {}

    @pytest.mark.parametrize(
        ("answer", "handled"),
        [
            (httpx.ConnectError("down"), False),
            (
                {"status": "failed", "text": "", "acted": False, "reason": "p_402"},
                False,
            ),
            # Work may have started: say so, never answer twice.
            (httpx.ReadTimeout("slow"), True),
            ({"status": "failed", "text": "", "acted": True}, True),
        ],
    )
    async def test_the_old_path_answers_only_when_nothing_was_done(
        self, answer: object, handled: bool
    ) -> None:
        took, _, said = await _say(_event(), answer)
        assert took is handled
        assert bool(said) is handled
        row = await models.AgentCommand.find_one({"user_id": "u1"})
        assert row.status == ("failed" if handled else "fallback")
        line = f'agent_turns_total{{platform="telegram",status="{row.status}"}} '
        assert line in prom.REGISTRY.render()

    async def test_a_tap_goes_to_the_agent_and_replaces_the_question(self) -> None:
        renderer = _renderer()
        event = CallbackEvent(chat_id=5, message_id=70, data="agc:yes:d1")
        post = AsyncMock(
            return_value=httpx.Response(
                200, json={"text": "شد"}, request=httpx.Request("POST", "http://agent")
            )
        )
        with (
            patch.object(core, "post", post),
            patch.object(
                core, "require_verified_callback", AsyncMock(return_value=("u1", None))
            ),
        ):
            assert await core.handle_callback(event.data, event, _ctx(renderer), "fa")
        assert core.read_grant(post.await_args.args[1]["grant"]).workspace == "u1"
        assert post.await_args.args[1]["id"] == "d1"
        assert post.await_args.args[1]["yes"] is True
        assert renderer.edit_message.await_args.kwargs == {"text": "شد"}

    async def test_messages_of_one_chat_are_asked_one_after_another(self) -> None:
        running = 0
        most = 0

        async def slow(*_: object) -> httpx.Response:
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.02)
            running -= 1
            return httpx.Response(
                200, json=OK, request=httpx.Request("POST", "http://agent")
            )

        with (
            patch.object(core, "post", slow),
            patch.object(
                core,
                "deliver_md_result",
                AsyncMock(return_value=SimpleNamespace(message_id=61)),
            ),
        ):
            done = await asyncio.gather(*(
                core.try_handle(
                    _event(), _ctx(_renderer()), sentence="س", usso_uid="u1",
                    bot_user=None, workspace_id="w1", locale="fa",
                )
                for _ in range(3)
            ))  # fmt: skip
        assert done == [True, True, True]
        assert most == 1

    async def test_a_broken_store_leaves_the_message_to_the_old_path(self) -> None:
        with patch.object(
            core.session, "recent_results", AsyncMock(side_effect=RuntimeError("db"))
        ):
            assert (await _say(_event(), OK))[0] is False

    async def test_an_answer_that_is_not_a_turn_is_told_not_repeated(self) -> None:
        assert (await _say(_event(), {"x": 1}))[0] is True


TALKS = [
    {"id": "a1", "title": "بودجه <۱>", "at": "2026-12-30", "open": True},
    {"id": "b2", "title": "سفر", "at": "2026-12-29", "open": False},
]


def _talks(ok: bool = True) -> AsyncMock:
    return AsyncMock(
        return_value=httpx.Response(
            200,
            json={"ok": ok, "talks": TALKS},
            request=httpx.Request("POST", "http://agent"),
        )
    )


async def _command(post: AsyncMock, sentence: str, user: str = "u1") -> tuple:
    renderer = _renderer()
    with patch.object(core, "post", post):
        done = await core.try_handle(
            _event(), _ctx(renderer), sentence=sentence, usso_uid=user,
            bot_user=None, workspace_id="w1", locale="fa",
        )  # fmt: skip
    return done, renderer


@pytest.mark.asyncio
async def test_new_talk_is_started_without_the_model() -> None:
    post = _talks()
    done, renderer = await _command(post, "/new")
    assert done
    path, body, _ = post.await_args.args
    assert (path, body["action"]) == ("/talks", "new")
    assert core.read_grant(body["grant"]).workspace == "w1"
    assert renderer.send_text.await_args.args[1] == text("agent.talk_new", locale="fa")


@pytest.mark.asyncio
async def test_earlier_talks_are_buttons_and_the_open_one_is_not() -> None:
    done, renderer = await _command(_talks(), "/chats")
    assert done
    rows = renderer.send_inline_text.await_args.args[2].rows
    assert [row[0].callback_data for row in rows] == ["agc:talk:b2", "agc:talk:new"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tap", "ok", "action", "says"),
    [("b2", True, "open", "سفر"), ("new", True, "new", "تازه"), ("zz", False, "open", "پیدا نکردم")],
)  # fmt: skip
async def test_a_tap_opens_the_talk(tap: str, ok: bool, action: str, says: str) -> None:
    renderer, post = _renderer(), _talks(ok)
    event = CallbackEvent(chat_id=5, message_id=70, data=f"agc:talk:{tap}")
    with (
        patch.object(core, "post", post),
        patch.object(
            core, "require_verified_callback", AsyncMock(return_value=("u1", None))
        ),
    ):
        assert await core.handle_callback(event.data, event, _ctx(renderer), "fa")
    assert post.await_args.args[1]["action"] == action
    assert says in renderer.send_text.await_args.args[1]


@pytest.mark.asyncio
async def test_talks_are_only_for_users_of_the_agent_and_a_failure_is_told() -> None:
    post = _talks()
    done, _ = await _command(post, "/new", user="stranger")
    assert not done
    post.assert_not_awaited()
    done, renderer = await _command(
        AsyncMock(side_effect=httpx.ConnectError("x")), "/chats"
    )
    assert done
    assert renderer.send_text.await_args.args[1] == text(
        "agent.core_failed", locale="fa"
    )


@pytest.mark.asyncio
async def test_a_full_line_leaves_the_workers_free_for_others() -> None:
    go = asyncio.Event()

    async def slow(*_: object) -> httpx.Response:
        await go.wait()
        return httpx.Response(
            200, json=OK, request=httpx.Request("POST", "http://agent")
        )

    async def say() -> bool:
        return await core.try_handle(
            _event(), _ctx(_renderer()), sentence="س", usso_uid="u1",
            bot_user=None, workspace_id="w1", locale="fa",
        )  # fmt: skip

    deliver = AsyncMock(return_value=SimpleNamespace(message_id=61))
    with (
        patch.object(core, "post", slow),
        patch.object(core, "deliver_md_result", deliver),
    ):
        waiting = [asyncio.create_task(say()) for _ in range(core.MAX_IN_LINE)]
        await asyncio.sleep(0.05)
        assert await asyncio.wait_for(say(), 5) is False
        _, renderer = await asyncio.wait_for(_command(AsyncMock(), "/new"), 5)
        assert "دوباره" in renderer.send_text.await_args.args[1]
        go.set()
        assert await asyncio.gather(*waiting) == [True] * core.MAX_IN_LINE
        assert await say() is True
    assert not core._in_line


@pytest.mark.asyncio
async def test_coins_that_ran_out_in_the_middle_are_named() -> None:
    answer = {"status": "failed", "text": "", "acted": True, "reason": "provider_402"}
    assert "سکه" in (await _say(_event(), answer))[2]
