"""
Durable, account-scoped single execution for identical attachment bytes.

An uncertain provider submission is never automatically retried: that could
create a second billable job. Subscribers retain independent delivery records.
"""

from __future__ import annotations

import hashlib
import json
import logging

from pymongo.errors import DuplicateKeyError

from apps.bots.common.models import InputReuseRecord

logger = logging.getLogger(__name__)

# Bump when the extraction defaults change materially (provider/model/language).
PROCESSING_REVISION = "extraction-v1"


def fingerprint(
    content: bytes,
    user_id: str,
    workspace_id: str,
    task_type: str,
    options: dict | None = None,
) -> str:
    """Identify scoped bytes and processing settings, independent of file names."""
    content_hash = hashlib.sha256(content).hexdigest()
    scope = [
        PROCESSING_REVISION,
        user_id,
        workspace_id,
        task_type,
        content_hash,
        options or {},
    ]
    return hashlib.sha256(
        json.dumps(scope, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


async def claim(
    content: bytes,
    user_id: str,
    workspace_id: str,
    task_type: str,
    options: dict | None = None,
) -> tuple[str, bool]:
    """Atomically elect one submitter; concurrent/restarted callers join it."""
    key = fingerprint(content, user_id, workspace_id, task_type, options)
    for _ in range(3):
        try:
            record = InputReuseRecord(
                active_key=key,
                scope_user_id=user_id,
                scope_workspace_id=workspace_id,
                task_type=task_type,
            )
            await record.insert()
            return str(record.uid), True
        except DuplicateKeyError:
            existing = await InputReuseRecord.get_pymongo_collection().find_one({
                "active_key": key,
                "is_deleted": False,
            })
            if existing:
                return str(existing["uid"]), False
    raise RuntimeError("Input claim changed repeatedly; try again later")


async def begin_submission(record_id: str) -> None:
    """Persist the uncertainty boundary before making the provider request."""
    result = await InputReuseRecord.get_pymongo_collection().update_one(
        {"uid": record_id, "state": "uploading"}, {"$set": {"state": "submitting"}}
    )
    if result.modified_count != 1:
        raise RuntimeError("Input submission was already started")


async def bind(record_id: str, task_uid: str) -> None:
    """Publish the source execution once, without changing subscriber routing."""
    result = await InputReuseRecord.get_pymongo_collection().update_one(
        {"uid": record_id, "task_uid": None},
        {"$set": {"task_uid": task_uid, "state": "processing"}},
    )
    if result.modified_count != 1:
        raise RuntimeError("Input execution is already bound")


async def abandon_upload(record_id: str) -> None:
    """Only a failure before provider submission is safe to reclaim."""
    await InputReuseRecord.get_pymongo_collection().update_one(
        {"uid": record_id, "state": "uploading"},
        {"$set": {"state": "failed", "active_key": f"retired:{record_id}"}},
    )


async def observe(task_uid: str, status: str) -> None:
    """Failed generations stop accepting new subscribers, but keep old routing."""
    if status not in {"completed", "error"}:
        return
    state = "completed" if status == "completed" else "failed"
    changes: dict = {"$set": {"state": state}}
    if status == "error":
        changes["$set"]["active_key"] = f"failed:{task_uid}"
    await InputReuseRecord.get_pymongo_collection().update_one(
        {"task_uid": task_uid, "state": {"$in": ["submitting", "processing"]}}, changes
    )


async def source_task(record_id: str, user_id: str, workspace_id: str) -> str | None:
    """Resolve only inside the exact account scope that owns the bytes."""
    record = await InputReuseRecord.get_pymongo_collection().find_one({
        "uid": record_id,
        "scope_user_id": user_id,
        "scope_workspace_id": workspace_id,
        "is_deleted": False,
    })
    return str(record["task_uid"]) if record and record.get("task_uid") else None


def _request_identity(meta: dict) -> str:
    """Identify delivery by its source message rather than its status message."""
    return json.dumps([
        meta.get("platform") or "telegram",
        meta.get("bot_name"),
        str(meta.get("chat_id")),
        str(meta.get("message_thread_id") or ""),
        str(meta.get("reply_to_message_id") or meta.get("message_id")),
    ])


async def subscribe(record_id: str, task_type: str, user_id: str, meta: dict) -> str:
    """Create a fresh delivery receipt and immediately check the shared result."""
    import time

    from apps.ai import pending_tasks
    from apps.ai.task_poller import _poll_task

    identity = hashlib.sha256(
        (record_id + _request_identity(meta)).encode()
    ).hexdigest()
    task_uid = f"reuse-{identity}"
    meta = {**meta, "input_reuse_id": record_id, "reused_input": True}
    await pending_tasks.add(
        task_uid=task_uid, task_type=task_type, user_id=user_id, meta_data=meta
    )
    logger.info(
        "input.reused task_uid=%s source_record=%s type=%s",
        task_uid,
        record_id,
        task_type,
    )
    from apps.bots.common.renderer_registry import get_renderer
    from utils.i18n import text

    renderer = get_renderer(str(meta.get("bot_name") or ""))
    if renderer and meta.get("message_id"):
        try:
            await renderer.edit_message(
                meta["chat_id"],
                meta["message_id"],
                text(
                    "messages.input_reuse_waiting",
                    locale=str(meta.get("locale") or "fa"),
                ),
            )
        except Exception:
            # The durable subscriber still gets its final delivery attempt.
            logger.exception("Could not show input reuse status")
    record = await pending_tasks.get(task_uid)
    if record:
        await _poll_task(record, time.time())
    return task_uid


async def prepare_shared_delivery(task: dict, source_uid: str) -> bool:
    """Share the durable prepared output, so caption AI is not run twice."""
    from apps.ai import delivery_ledger

    source = await delivery_ledger.get(source_uid)
    meta = task.get("meta_data") or {}
    source_meta = (source or {}).get("meta_data") or {}
    if (
        not source
        or source.get("user_id") != task.get("user_id")
        or (source_meta.get("workspace_id") or source.get("user_id"))
        != (meta.get("workspace_id") or task.get("user_id"))
        or not source.get("prepared_artifact_id")
    ):
        return False
    await delivery_ledger.collection().update_one(
        {"task_uid": task["task_uid"]},
        {"$set": {"prepared_artifact_id": source["prepared_artifact_id"]}},
    )
    return True


async def poll_subscriber(task: dict, now: float) -> None:
    """Poll the one source execution, but deliver against the subscriber's uid."""
    from apps.ai import task_poller
    from utils.clients.toolkit import toolkit_client

    meta = task.get("meta_data") or {}
    source_uid = await source_task(
        str(meta.get("input_reuse_id") or ""),
        str(task.get("user_id") or ""),
        str(meta.get("workspace_id") or task.get("user_id") or ""),
    )
    if not source_uid:
        return
    from apps.ai import delivery_ledger

    source = await delivery_ledger.get(source_uid)
    if source and _request_identity(source.get("meta_data") or {}) == _request_identity(
        meta
    ):
        # Redelivery of the same inbound update is not a new user request.
        if source.get("delivery_state") == "delivered" and source.get("message_ids"):
            await delivery_ledger.collection().update_one(
                {"task_uid": task["task_uid"]},
                {
                    "$set": {
                        "delivery_state": "delivered",
                        "processing_state": "completed",
                        "message_ids": source["message_ids"],
                    }
                },
            )
            from apps.ai import pending_tasks

            await pending_tasks.remove(task["task_uid"])
        return
    endpoint, label = task_poller._FETCH_MAP[task["task_type"]]
    try:
        async with toolkit_client() as client:
            response = await client.get(f"{endpoint}/{source_uid}")
            response.raise_for_status()
            data = response.json()
    except Exception:
        logger.warning(
            "Shared input result temporarily unavailable for %s", task["task_uid"]
        )
        return
    content_type = task_poller._CONTENT_TYPE_MAP[task["task_type"]]
    status = data.get("task_status")
    if status == "error":
        await observe(source_uid, "error")
        await task_poller._handle_poll_error(task, data, label, content_type)
    elif status == "completed":
        if await prepare_shared_delivery(task, source_uid):
            await task_poller._handle_poll_completed(task, data, label, content_type)
    else:
        await task_poller._notify_transcription_phase(task, data, now)
