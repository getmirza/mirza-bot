"""
The user's chat with the agent, from the Qalam app instead of a messenger.

It is the same person, chat and session as in the bot, so what is said in one
place is remembered in the other. Only the place of the answer differs: what is
asked here (its id starts with ``app``) is answered here, and nothing of it is
sent to the messenger. The app is let in by its own sign-in; it never sees a
grant.

Everything is kept (``models.AppMessage``) before it is worked on: the app can
be closed at any moment and finds the answer, or a file made later, when it
opens again.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated
from urllib.parse import quote

import httpx
from bson import ObjectId
from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Response
from fastapi.responses import StreamingResponse
from gridfs import AsyncGridFSBucket
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError
from usso import UserData

from apps.bots.agent import core, memory, session
from apps.bots.common import models
from apps.bots.common.renderer_registry import find_platform_renderer
from apps.bots.common.support_api import _auth
from server.config import Settings
from utils import background
from utils.i18n import text
from utils.tracing import get_trace_id

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from apps.bots.agent.core_routes import Outgoing, OutgoingFile

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/agent/app", include_in_schema=False)

PLATFORM = "telegram"
_REF = r"^app[0-9a-f]{32}$"
PAGE = 100
# Two writes can be stored in another order than their ``rev``: the app reads a
# little back and drops what it already has.
OVERLAP_MS = 5_000
_NO_CREDIT = re.compile(r"_402$")
NO_AGENT = "No agent for this account"
# They share one line with the messenger's messages, so a burst would block it.
MAX_WAITING = 5

Ref = Annotated[str, Path(pattern=_REF)]


def is_app(message_id: str | None) -> bool:
    """Return whether this is a message of the app (a messenger's are numbers)."""
    return bool(message_id and re.match(_REF, message_id))


@dataclass(frozen=True, slots=True)
class Person:
    """The bot user behind an app user: whose chat and session this is."""

    user: str
    workspace: str | None
    chat: str
    locale: str

    def grant(self) -> str:
        """Return what the agent may do for this user (see core.py)."""
        bot = find_platform_renderer(PLATFORM)
        return core.issue(
            user=self.user,
            workspace=self.workspace,
            platform=PLATFORM,
            chat=self.chat,
            bot=bot[0] if bot else "",
            locale=self.locale,
        )

    def who(self) -> dict[str, str]:
        """Return the name of the session, the same as for a messenger message."""
        return {"user_id": self.user, "platform": PLATFORM, "chat_id": self.chat}


async def _find_person(user_id: str, workspace: str | None) -> Person | None:
    if not core.enabled_for(user_id):
        return None
    found = await models.BotUser.find_one({
        "usso_user_id": user_id,
        "platform": PLATFORM,
        "is_deleted": {"$ne": True},
    })
    if found is None or not found.telegram_user_id:
        return None
    # A private chat has its user's id. What is asked in the app is paid by the
    # workspace of the app's sign-in, like everything else there, not by the team
    # last chosen in the bot.
    return Person(
        user_id,
        workspace,
        found.telegram_user_id,
        found.preferred_language,
    )


async def _signed_in(user: Annotated[UserData, Depends(_auth)]) -> Person:
    """404 tells the app that this account has no agent: it shows its old page."""
    workspace = getattr(user, "workspace_id", None)
    person = await _find_person(str(user.uid), str(workspace) if workspace else None)
    if person is None:
        # The app knows it by these words: any other 404 (a proxy while this
        # restarts) must not make it drop the chat.
        raise HTTPException(status_code=404, detail=NO_AGENT)
    return person


SignedIn = Annotated[Person, Depends(_signed_in)]


# --- what is kept -------------------------------------------------------------------


def _rows() -> object:
    return models.AppMessage.get_pymongo_collection()


def _now() -> int:
    return time.time_ns() // 1_000_000


async def _change(row: models.AppMessage, only_from: str, **changes: object) -> bool:
    """Change a row that is in state ``only_from``; False when it no longer is."""
    done = await _rows().update_one(  # type: ignore[attr-defined]
        {"user_id": row.user_id, "ref": row.ref, "state": only_from},
        {"$set": {**changes, "rev": _now()}},
    )
    return bool(done.modified_count)


async def _add(user: str, **values: object) -> str:
    ref = f"app{uuid.uuid4().hex}"
    row = models.AppMessage(
        user_id=user, ref=ref, rev=_now(), trace_id=get_trace_id(), **values
    )
    await row.insert()
    return ref


async def keep_text(grant: core.Grant, data: Outgoing) -> str:
    """Keep a notice, a result or a yes/no question for the app; return its id."""
    return await _add(
        grant.user,
        kind="confirm" if data.question else "result" if data.title else "text",
        content=data.text,
        title=data.title,
        state="open" if data.question else "done",
        question=data.question,
        reply_to=data.reply_to,
    )


def _files() -> AsyncGridFSBucket:
    return AsyncGridFSBucket(_rows().database, "app_files")  # type: ignore[attr-defined]


async def _store(name: str, data: bytes) -> str:
    return str(await _files().upload_from_stream(name, data))


async def _load(file_id: str) -> tuple[AsyncIterator[bytes], int]:
    """Return a kept file piece by piece, and its size: it may be a video."""
    stored = await _files().open_download_stream(ObjectId(file_id))

    async def pieces() -> AsyncIterator[bytes]:
        while piece := await stored.readchunk():
            yield piece

    return pieces(), stored.length


async def keep_file(grant: core.Grant, meta: OutgoingFile, data: bytes) -> str:
    """Keep a made file for the app; return its message id."""
    return await _add(
        grant.user,
        kind="file",
        content=meta.caption,
        title=meta.name,
        file={
            "id": await _store(meta.name, data),
            "kind": meta.kind,
            "bytes": len(data),
        },
        reply_to=meta.reply_to,
    )


# --- one question -------------------------------------------------------------------


async def _answer(row: models.AppMessage, person: Person) -> None:
    """Ask the agent and keep its answer. Never raises: the row says how it went."""
    started = time.monotonic()
    result: dict = {"status": "failed"}
    steps = None
    try:
        async with core.chat_queue(PLATFORM, person.chat):
            if not await _change(row, "waiting", state="answering"):
                return
            result = await core.ask_agent(await _body(row, person))
        steps = result.get("steps")
        reply = result.get("text") or ""
        done = result["status"] == "ok" or bool(result.get("acted"))
        if result["status"] != "ok" and done:
            # Something was already done, so asking again could do it twice.
            reply = text("agent.core_failed", locale=person.locale)
        if reply:
            await _add(person.user, content=reply, reply_to=row.ref)
    except Exception as exc:
        # No traceback: an error report would carry the user's words with it.
        logger.error("agent.app_failed error=%s", type(exc).__name__)  # ruff: ignore[error-instead-of-exception]
        result = {"status": "failed", "reason": type(exc).__name__}
        done = False
    reason = result.get("reason")
    if _NO_CREDIT.search(reason or ""):
        reason = "no_credit"
    if done and result.get("skipped"):
        reason = "not_meant"  # the order was not about this file
    state = "done" if done else "failed"
    await _change(row, "answering", state=state, reason=reason, steps=steps)
    # Counts and names only, never what was written.
    logger.info(
        "agent.app_turn status=%s reason=%s ms=%d tools=%s app=%s trace=%s",
        result["status"],
        reason,
        (time.monotonic() - started) * 1000,
        ",".join(result.get("tools") or []),
        row.app_version,
        row.trace_id,
    )


async def _body(row: models.AppMessage, person: Person) -> dict:
    recent = await session.recent_results(
        person.user, PLATFORM, person.chat, limit=core.RECENT_LIMIT
    )
    return {
        **person.who(),
        "grant": person.grant(),
        "message_id": row.ref,
        "text": row.content,
        "run": row.ref.removeprefix("app") if row.order else None,
        "notes": [item.text for item in await memory.items(person.user)],
        "reply": None,
        "recent": [
            {"id": f"m{c.message_id}", "title": c.title, "at": c.at.isoformat()}
            for c in recent
        ],
    }


def _start(row: models.AppMessage, person: Person) -> None:
    background.track(asyncio.create_task(_answer(row, person), name="agent-app"))


async def recover() -> None:
    """After a restart: ask what was waiting; what was half-way may be asked again."""
    if not Settings.agent_core_url:
        return
    async for row in models.AppMessage.find({"state": "answering"}):
        await _change(row, "answering", state="failed", reason="interrupted")
    async for row in models.AppMessage.find({"state": "waiting"}).sort("rev"):
        person = await _find_person(row.user_id, row.workspace_id)
        if person:
            _start(row, person)


# --- the app's routes ---------------------------------------------------------------


def _view(row: models.AppMessage) -> dict[str, object]:
    fields = ("ref", "role", "kind", "title", "state", "reason", "reply_to", "rev")
    return {
        **{name: getattr(row, name) for name in fields},
        "steps": row.steps,
        "order": row.order,
        "text": row.content,
        "at": int(row.created_at.timestamp() * 1000),
        "file": row.file and {k: row.file[k] for k in ("kind", "bytes")},
    }


async def _state(person: Person) -> dict[str, object]:
    """
    Return what the agent does for this user now, and the standing orders.

    A hiccup only hides the progress: ``orders`` is then null, not empty.
    """
    try:
        response = await core.post("/jobs", person.who(), 5.0)
        response.raise_for_status()
        state = response.json()
        now = state.get("now")
        return {
            "jobs": state["jobs"],
            # What is asked in the messenger is not shown here.
            "now": now if now and is_app(now["ref"]) else None,
            "orders": state.get("orders", []),
            "orders_left_today": state.get("orders_left_today"),
        }
    except (httpx.HTTPError, ValueError, KeyError):
        logger.warning("agent.app_jobs_unknown")
        return {"jobs": [], "now": None, "orders": None, "orders_left_today": None}


@router.get("/feed")
async def feed(
    person: SignedIn, since: Annotated[int, Query(ge=0)] = 0
) -> dict[str, object]:
    """Return what changed after ``since`` (0: the latest ones), as they were said."""
    query: dict[str, object] = {"user_id": person.user}
    if since:
        query["rev"] = {"$gt": since - OVERLAP_MS}
    order = "rev" if since else "-rev"
    rows = await models.AppMessage.find(query).sort(order).limit(PAGE + 1).to_list()
    page = sorted(rows[:PAGE], key=lambda row: row.created_at)
    return {
        "items": [_view(row) for row in page],
        "cursor": max([since, *(row.rev for row in page)]),
        "more": bool(since) and len(rows) > PAGE,
        **await _state(person),
    }


class Said(BaseModel):
    """What the user wrote. ``retry``: ask again a question that failed."""

    text: str = Field(min_length=1, max_length=20_000, pattern=r"\S")
    retry: bool = False


@router.put("/messages/{ref}", status_code=202)
async def say(
    ref: Ref,
    data: Said,
    person: SignedIn,
    x_app_version: Annotated[str | None, Header(max_length=40)] = None,
) -> dict[str, object]:
    """Keep a question and start on it. Safe to repeat: it is asked once."""
    key = {"user_id": person.user, "ref": ref}
    waiting = {
        "user_id": person.user,
        "state": "waiting",
        "ref": {"$ne": ref},
        # Work of a standing order must not take the user's own place in the line.
        "order": None,
    }
    if await _rows().count_documents(waiting) >= MAX_WAITING:  # type: ignore[attr-defined]
        raise HTTPException(status_code=429, detail="Too many questions wait")
    row = models.AppMessage(
        **key,
        role="user",
        content=data.text.strip(),
        state="waiting",
        rev=_now(),
        trace_id=get_trace_id(),
        app_version=x_app_version,
        workspace_id=person.workspace,
    )
    try:
        await row.insert()
        fresh = True
    except DuplicateKeyError:
        fresh = data.retry and await _change(
            row, "failed", state="waiting", reason=None, trace_id=get_trace_id()
        )
    kept = await models.AppMessage.find_one(key)
    if kept is None:
        raise HTTPException(status_code=404)
    if fresh:
        _start(kept, person)
    return _view(kept)


class Tap(BaseModel):
    """The user's tap on a yes/no question."""

    yes: bool


@router.post("/messages/{ref}/answer")
async def tap(ref: Ref, data: Tap, person: SignedIn) -> dict[str, object]:
    """Answer a yes/no question of the agent; the question becomes its outcome."""
    key = {"user_id": person.user, "ref": ref, "kind": "confirm"}
    row = await models.AppMessage.find_one(key)
    if row is None:
        raise HTTPException(status_code=404)
    if row.state == "open":
        body = {
            **person.who(),
            "grant": person.grant(),
            "id": row.question,
            "yes": data.yes,
        }
        try:
            response = await core.post("/answer", body, 30.0)
            response.raise_for_status()
            outcome = response.json()["text"]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning("agent.app_answer_failed", exc_info=True)
            # The question stays open, so the user can tap again.
            raise HTTPException(status_code=503) from exc
        await _change(row, "open", state="closed", content=outcome)
        logger.info("agent.app_tap yes=%s trace=%s", data.yes, row.trace_id)
        row = await models.AppMessage.find_one(key) or row
    return _view(row)


class Switch(BaseModel):
    """The user's own switch of a standing order."""

    on: bool


@router.post("/orders/{order}")
async def switch_order(
    order: Annotated[str, Path(pattern=r"^s\d{1,4}$")], data: Switch, person: SignedIn
) -> dict[str, object]:
    """Switch a standing order on or off; return them all."""
    body = {**person.who(), "id": order, "on": data.on}
    try:
        response = await core.post("/order", body, 10.0)
        response.raise_for_status()
        result = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("agent.app_order_failed", exc_info=True)
        raise HTTPException(status_code=503) from exc
    if not result["found"]:
        raise HTTPException(status_code=404)
    logger.info("agent.app_order_switched on=%s", data.on)
    return {"orders": result["orders"]}


# --- standing orders ----------------------------------------------------------------


async def start_run(grant: core.Grant, due: dict[str, str]) -> None:
    """
    Start one run of a standing order whose results go to the app.

    Its row has an id made from the run, so a run that is given out again uses
    the row it had.
    """
    person = await _find_person(grant.user, grant.workspace)
    if person is None:
        return
    ref = f"app{due['run']}"
    task, title = due["task"], due.get("title")
    row = models.AppMessage(
        user_id=grant.user,
        ref=ref,
        role="user",
        content=f"{task}\n«{title}»" if title else task,
        state="waiting",
        rev=_now(),
        trace_id=due["run"],
        order=due["order"],
        workspace_id=grant.workspace,
    )
    try:
        await row.insert()
    except DuplicateKeyError:
        found = await models.AppMessage.find_one({"user_id": grant.user, "ref": ref})
        if found is None or not await _change(
            found, "failed", state="waiting", reason=None
        ):
            return
        row = found
    _start(row, person)


@router.get("/files/{ref}")
async def read_file(ref: Ref, person: SignedIn) -> Response:
    """Return the bytes of a file made for this user."""
    row = await models.AppMessage.find_one({"user_id": person.user, "ref": ref})
    if row is None or not row.file:
        raise HTTPException(status_code=404)
    name = quote(row.title or "file")
    pieces, size = await _load(row.file["id"])
    return StreamingResponse(
        pieces,
        media_type="application/octet-stream",
        headers={
            "content-disposition": f"attachment; filename*=UTF-8''{name}",
            "content-length": str(size),
        },
    )
