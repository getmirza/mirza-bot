"""Atomic admission of billable callback actions."""

import hashlib

from pymongo.errors import DuplicateKeyError

from apps.bots.common.models import ActionRequest


def key(*parts: object) -> str:
    """Scope an action to actor, workspace and the exact source message."""
    return hashlib.sha256("\x00".join(str(part) for part in parts).encode()).hexdigest()


async def claim(action_key: str) -> bool:
    """Admit one submission; unresolved submission timeouts stay blocked."""
    try:
        await ActionRequest(action_key=action_key).insert()
    except DuplicateKeyError:
        result = await ActionRequest.get_pymongo_collection().update_one(
            {"action_key": action_key, "state": "done"},
            {"$set": {"state": "submitting", "task_uid": None}},
        )
        return result.modified_count == 1
    else:
        return True


async def release(action_key: str) -> None:
    """Let the same action be asked again once its work is finished."""
    await ActionRequest.get_pymongo_collection().update_one(
        {"action_key": action_key}, {"$set": {"state": "done"}}
    )


async def submitted(action_key: str, task_uid: str) -> None:
    """Remember the accepted task without permitting a second submission."""
    await ActionRequest.get_pymongo_collection().update_one(
        {"action_key": action_key, "state": "submitting"},
        {"$set": {"state": "processing", "task_uid": task_uid}},
    )
