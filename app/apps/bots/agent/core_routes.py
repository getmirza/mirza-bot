"""
What the agent service may ask of the bot, always for the user in its grant.

``/engine/*``  Mirza's engines, from a short list, called with the bot's key and
               the grant's user and workspace (never ones the agent names).
``/llm/*``     the chat model, charged to the same user.
``/message``, ``/send``, ``/file``, ``/action``  that user's chat and settings.

Only for the Docker network: a request that came through the public proxy is
refused even with a valid grant.
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from apps.bots.agent import app_chat, core, memory, runner, tools
from apps.bots.common import context, models
from apps.bots.common import notes as saved_notes
from apps.bots.common.audio_convert import mp3_to_ogg
from apps.bots.common.audio_export import fetch_audio
from apps.bots.common.billing import fetch_balance
from apps.bots.common.delivery import deliver_md_result
from apps.bots.common.handler_context import EventRenderer
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.common.renderer_registry import find_renderer
from utils.clients.toolkit import download_media_storage_uri, toolkit_client
from utils.i18n import text

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/agent", include_in_schema=False)

MAX_FILE_BYTES = 50_000_000
LLM_TIMEOUT_SECONDS = 100.0
FILE_REF_SECONDS = 60 * 60

# Engine path -> (seconds to wait, whether it takes a workspace). The others
# find the workspace on the user's own task.
_ENGINES: dict[str, tuple[float, bool]] = {
    "promptic": (60, True),
    "artifacts": (60, True),
    "convert": (180, True),
    "text-to-speech": (60, True),
    "subtitle-exports": (600, False),
    "audio-exports": (900, False),
    "subtitle-videos": (2700, False),
    "highlight-clips": (2700, False),
}
_MAKE_FILES = frozenset({
    "convert", "audio-exports", "subtitle-videos", "highlight-clips",
})  # fmt: skip
_PROMPTS = frozenset({
    "summarize", "structure", "minutes", "quiz", "outline", "highlights", "translate",
})  # fmt: skip
_TASK = re.compile(r"(promptic|text-to-speech)/([A-Za-z0-9-]{1,64})(/result)?")
_SOURCE = re.compile(r"library/sources/[A-Za-z0-9-]{1,64}")


def require_grant(
    request: Request, authorization: Annotated[str, Header()] = ""
) -> core.Grant:
    """Return the caller's grant; 404 through the public proxy, else 401."""
    if "x-forwarded-for" in request.headers:
        raise HTTPException(status_code=404)
    grant = core.read_grant(authorization.removeprefix("Bearer ").strip())
    if grant is None:
        raise HTTPException(status_code=401, detail="Invalid or expired grant")
    return grant


Granted = Annotated[core.Grant, Depends(require_grant)]


def _relay(response: httpx.Response) -> Response:
    return Response(
        response.content,
        status_code=response.status_code,
        media_type=response.headers.get("content-type", "application/json"),
    )


# --- engines -----------------------------------------------------------------------


def _file_ref(grant: core.Grant, body: dict[str, Any]) -> dict[str, Any]:
    """Replace the storage address in an engine's answer with a signed reference."""
    stored, url = body.pop("storage_uri", None), body.pop("url", None)
    address = stored or url
    if address:
        body["file"] = core.sign({
            "t": "file",
            "user": grant.user,
            "at": address,
            "exp": time.time() + FILE_REF_SECONDS,
        })
    return body


@router.post("/engine/{path}")
async def start_engine(
    path: str,
    body: dict[str, Any],
    grant: Granted,
    prompt_name: str | None = None,
) -> Response:
    """Start or run one engine for the grant's user."""
    if path not in _ENGINES or (path == "promptic") != (prompt_name in _PROMPTS):
        raise HTTPException(status_code=404)
    wait, takes_workspace = _ENGINES[path]
    body["user_id"] = grant.user
    body.pop("workspace_id", None)
    body.pop("webhook_url", None)
    if takes_workspace:
        body["workspace_id"] = grant.workspace
    params = {"prompt_name": prompt_name} if prompt_name else None
    async with toolkit_client(request_timeout=wait) as client:
        response = await client.post(f"/{path}", json=body, params=params)
    if not response.is_success or path not in _MAKE_FILES:
        return _relay(response)
    return Response(
        json.dumps(_file_ref(grant, response.json())), media_type="application/json"
    )


@router.get("/engine/{path:path}")
async def read_task(path: str, grant: Granted) -> Response:
    """Read one of the user's own tasks."""
    match = _TASK.fullmatch(path)
    if match is None:
        raise HTTPException(status_code=404)
    async with toolkit_client(request_timeout=60.0) as client:
        task = await client.get(f"/{match[1]}/{match[2]}")
        if task.is_success and task.json().get("user_id") != grant.user:
            raise HTTPException(status_code=404)
        if task.is_success and match[3]:
            return _relay(await client.get(f"/{path}"))
    return _relay(task)


@router.api_route("/engine/{path:path}", methods=["PATCH", "DELETE"])
async def edit_library(
    path: str,
    request: Request,
    grant: Granted,
    body: Annotated[dict[str, Any] | None, Body()] = None,
) -> Response:
    """Rename a source of the user's library, or take it out."""
    if _SOURCE.fullmatch(path) is None:
        raise HTTPException(status_code=404)
    async with toolkit_client(request_timeout=30.0) as client:
        response = await client.request(
            request.method,
            f"/{path}",
            params={"user_id": grant.user},
            json=body if request.method == "PATCH" else None,
        )
    return _relay(response)


class DocumentName(BaseModel):
    """The new name of a file."""

    title: str = Field(min_length=1, max_length=200)


@router.api_route("/document/{uid}", methods=["PATCH", "DELETE"], status_code=204)
async def edit_document(
    uid: str, request: Request, grant: Granted, body: DocumentName | None = None
) -> None:
    """Rename or take out a file the bot keeps itself (it has no engine task)."""
    document = await models.Artifact.find_one({
        "uid": uid,
        "user_id": grant.user,
        "is_deleted": {"$ne": True},
    })
    if document is None or not core.is_own_document(document):
        raise HTTPException(status_code=404)
    if request.method == "DELETE":
        await document.set({"is_deleted": True})
    elif body is None:
        raise HTTPException(status_code=422)
    else:
        await document.set({"base_name": body.title})


@router.get("/file")
async def read_file(grant: Granted, x_file_ref: Annotated[str, Header()]) -> Response:
    """Return the bytes of a file an engine just made for this user."""
    value = core.unsign(x_file_ref)
    if (
        value is None
        or value.get("t") != "file"
        or value["user"] != grant.user
        or value["exp"] < time.time()
    ):
        raise HTTPException(status_code=404)
    address = value["at"]
    if address.startswith("media:"):
        data = await download_media_storage_uri(address)
    else:
        data = await fetch_audio(address)
    return Response(data, media_type="application/octet-stream")


@router.post("/llm/chat/completions")
async def chat_model(body: dict[str, Any], grant: Granted) -> Response:
    """
    One model call, charged to the user.

    The engine answers whole (it charges and falls back there); the agent's
    library reads a stream, so the answer goes out as a stream of one piece.
    """
    for name in ("stream", "stream_options"):
        body.pop(name, None)
    body["user_id"] = grant.user
    body["workspace_id"] = grant.workspace
    async with toolkit_client(request_timeout=LLM_TIMEOUT_SECONDS) as client:
        response = await client.post("/openai/v1/chat/completions", json=body)
    if not response.is_success:
        return _relay(response)
    answer = response.json()
    choice = answer["choices"][0]
    delta = choice["message"]
    for index, call in enumerate(delta.get("tool_calls") or []):
        call["index"] = index
    piece = {
        "id": answer["id"],
        "object": "chat.completion.chunk",
        "created": answer["created"],
        "model": answer["model"],
        "choices": [
            {"index": 0, "delta": delta, "finish_reason": choice["finish_reason"]}
        ],
        "usage": answer["usage"],
    }
    return Response(
        f"data: {json.dumps(piece, ensure_ascii=False)}\n\ndata: [DONE]\n\n",
        media_type="text/event-stream",
    )


# --- the user's chat ----------------------------------------------------------------


def _chat(grant: core.Grant) -> tuple[EventRenderer, int | str]:
    renderer = find_renderer(grant.bot)
    if renderer is None:
        raise HTTPException(status_code=503, detail="Messenger is not connected")
    return renderer, runner.message_id_of(grant.chat)


def _sent_id(sent: object | None) -> str:
    value = getattr(sent, "id", None) or getattr(sent, "message_id", None)
    return str(value or "")


@router.get("/message/{message_id}")
async def read_message(message_id: str, grant: Granted) -> dict[str, str]:
    """Return the text of one message or result of this chat."""
    shown = await core.shown_message(grant.user, grant.platform, grant.chat, message_id)
    if shown is None:
        raise HTTPException(status_code=404)
    return shown


class Outgoing(BaseModel):
    """A text for the chat: a notice, a yes/no question, or a result."""

    text: str = Field(min_length=1, max_length=200_000)
    reply_to: str | None = None
    question: str | None = Field(default=None, max_length=32)
    # A result is kept like any other, with its buttons and its place in «this».
    title: str | None = None
    action: str | None = None
    task_uid: str | None = None


@router.post("/send")
async def send(data: Outgoing, grant: Granted) -> dict[str, str]:
    """Send a text to the grant's chat, or to the app when it was asked there."""
    if app_chat.is_app(data.reply_to):
        return {"message_id": await app_chat.keep_text(grant, data)}
    renderer, chat_id = _chat(grant)
    reply_to = runner.message_id_of(data.reply_to) if data.reply_to else None
    if data.question:
        yes, no = (
            InlineButton(
                text(f"agent.{answer}", locale=grant.locale),
                callback_data=f"{core.CALLBACK_PREFIX}{answer}:{data.question}",
            )
            for answer in ("yes", "no")
        )
        sent = await renderer.send_inline_text(
            chat_id,
            html.escape(data.text),
            InlineKeyboard(rows=[[yes, no]]),
            reply_to=reply_to,
        )
        return {"message_id": _sent_id(sent)}
    if data.title is None:
        sent = await renderer.send_text(
            chat_id, html.escape(data.text), reply_to=reply_to
        )
        return {"message_id": _sent_id(sent)}
    delivery = await deliver_md_result(
        renderer,
        chat_id=chat_id,
        message_id=reply_to or 0,
        result=data.text,
        content_type="text",
        user_id=grant.user,
        workspace_id=grant.workspace,
        locale=grant.locale,
        file_name_hint=data.title,
        derived=True,
        action_name=data.action,
        task_uid=data.task_uid,
    )
    if delivery.message_id:
        await _keep(grant, str(delivery.message_id), data, delivery.base_name)
    return {"message_id": str(delivery.message_id or "")}


async def _keep(
    grant: core.Grant, message_id: str, data: Outgoing, base_name: str | None
) -> None:
    meta = {"action_name": data.action, "task_uid": data.task_uid}
    await context.store_artifact_message(
        platform=grant.platform,
        platform_chat_id=grant.chat,
        platform_message_id=message_id,
        reply_to_platform_message_id=data.reply_to,
        user_id=grant.user,
        workspace_id=grant.workspace,
        source_type="text",
        artifact_content=data.text,
        base_name=data.title or base_name,
        meta_data={k: v for k, v in meta.items() if v},
    )


class OutgoingFile(BaseModel):
    """How to send a file. In a header, so names stay out of access logs."""

    name: str = Field(min_length=1, max_length=200)
    kind: Literal["document", "voice", "video"] = "document"
    caption: str = Field(default="", max_length=1000)
    reply_to: str | None = None


@router.post("/file")
async def send_file(
    request: Request, grant: Granted, x_file_meta: Annotated[str, Header()]
) -> dict[str, str]:
    """Send the request's bytes to the grant's chat as a file, voice or video."""
    try:
        meta = OutgoingFile.model_validate_json(unquote(x_file_meta))
    except ValueError as exc:
        raise HTTPException(status_code=422) from exc
    if (
        int(request.headers.get("content-length") or MAX_FILE_BYTES + 1)
        > MAX_FILE_BYTES
    ):
        raise HTTPException(status_code=413)
    data = await request.body()
    if app_chat.is_app(meta.reply_to):
        return {"message_id": await app_chat.keep_file(grant, meta, data)}
    renderer, chat_id = _chat(grant)
    target = runner.message_id_of(meta.reply_to) if meta.reply_to else None
    if meta.kind == "voice" and (voice := await mp3_to_ogg(data)) is not None:
        try:
            sent = await renderer.send_voice(
                chat_id,
                voice[0],
                caption=meta.caption,
                reply_to=target,
                duration=voice[1],
            )
        except Exception:
            # Some users refuse voice messages: the mp3 file still arrives.
            logger.warning("agent.voice_not_sent, sending the file", exc_info=True)
        else:
            return {"message_id": _sent_id(sent)}
    if meta.kind == "video" and grant.platform == "telegram":
        sent = await renderer.send_video(  # type: ignore[attr-defined]
            chat_id, data, meta.name, caption=meta.caption, reply_to=target
        )
    else:
        sent = await renderer.send_document(
            chat_id, data, meta.name, caption=meta.caption, reply_to=target
        )
    return {"message_id": _sent_id(sent)}


# --- bot screens, settings, notes and memory ------------------------------------------


class Action(BaseModel):
    """One of the bot's own functions, by the name in the tool catalog."""

    name: str
    args: dict[str, str] = Field(default_factory=dict)


_SCREENS = frozenset({*tools.MENU_TOOLS, "merge_files"})
_SETTINGS = frozenset({"set_language", "set_stt_engine"})


async def _remember(grant: core.Grant, args: dict[str, str]) -> dict[str, object]:
    note = await memory.add(
        grant.user,
        args.get("memory", ""),
        workspace_id=grant.workspace,
        source_message_id=None,
    )
    return {"remembered": note}


async def _forget(grant: core.Grant, args: dict[str, str]) -> dict[str, object]:
    number = args.get("number", "")
    if number == "all":
        return {"forgotten": await memory.forget_all(grant.user)}
    return {
        "forgotten": await memory.forget(grant.user, int(number))
        if number.isdigit()
        else None
    }


async def _save_note(grant: core.Grant, args: dict[str, str]) -> dict[str, object]:
    result = await saved_notes.save_note(
        user_id=grant.user,
        workspace_id=grant.workspace,
        content=args.get("text", ""),
        platform=grant.platform,
        source_type="text",
        base_name=args.get("title") or None,
        source_chat_id=grant.chat,
    )
    return {"status": str(result.status)}


async def _balance(grant: core.Grant, _args: dict[str, str]) -> dict[str, object]:
    return {"balance": await fetch_balance(grant.user, grant.locale, grant.workspace)}


_DATA: dict[
    str, Callable[[core.Grant, dict[str, str]], Awaitable[dict[str, object]]]
] = {
    "remember": _remember,
    "forget": _forget,
    "save_note": _save_note,
    "balance_text": _balance,
}


@router.post("/action")
async def act(data: Action, grant: Granted) -> dict[str, object]:
    """Open a bot screen, change a setting, or keep/forget something."""
    if data.name in _DATA:
        return await _DATA[data.name](grant, data.args)
    if data.name not in _SCREENS | _SETTINGS:
        raise HTTPException(status_code=404)
    tool = tools.CATALOG[data.name]
    args = tools.validate_args(tool, data.args)
    running = core.live.get(grant.turn)
    if args is None:
        raise HTTPException(status_code=422, detail="Value is not allowed")
    if running is None:
        raise HTTPException(status_code=409, detail="The message is no longer open")
    if data.name == "merge_files":
        from apps.bots.agent import merge

        await merge.ask(running.turn, running.ctx)
    else:
        await runner._execute(running.turn, running.ctx, tool, args, None)
    return {"shown": True}
