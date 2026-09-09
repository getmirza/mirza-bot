"""Repair BotUser telegram_workspace_id + SaaS enrollments onto personal ws.

Canonical personal workspace uid == usso user uid. Historical
``get_personal_workspace`` returned the first personal workspace in the
tenant, so bots and coin enrollments landed on orphan workspaces.

Idempotent. Run inside the mirza-bot / saas network with MONGO_URI.

    python scripts/repair_personal_workspaces.py
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime

from pymongo import AsyncMongoClient

logger = logging.getLogger("repair_personal_ws")


async def repair_bot_users(db: object) -> dict[str, int]:
    """Point BotUser.telegram_workspace_id at usso_user_id when orphaned."""
    stats = {"scanned": 0, "updated": 0, "skipped_team": 0, "skipped_ok": 0}
    now = datetime.now(UTC)
    async for bot in db["BotUser"].find({"usso_user_id": {"$exists": True, "$ne": None}}):
        stats["scanned"] += 1
        usso_uid = str(bot.get("usso_user_id") or "")
        active = bot.get("telegram_workspace_id")
        owned = {str(x) for x in (bot.get("owned_workspace_ids") or [])}
        known = {str(x) for x in (bot.get("known_workspaces") or {}).keys()}
        if not usso_uid:
            continue
        if active == usso_uid:
            stats["skipped_ok"] += 1
            continue
        if active and active in owned | known:
            stats["skipped_team"] += 1
            continue
        await db["BotUser"].update_one(
            {"_id": bot["_id"]},
            {
                "$set": {
                    "telegram_workspace_id": usso_uid,
                    "updated_at": now,
                }
            },
        )
        stats["updated"] += 1
        logger.info(
            "BotUser %s: %s -> %s",
            bot.get("uid") or bot.get("_id"),
            active,
            usso_uid,
        )
    return stats


async def repair_enrollments(db: object, usso_db: object) -> dict[str, int]:
    """
    Move coin enrollments onto the user's personal workspace.

    - orphan workspace_id (personal kind, uid != user_id) -> user_id
    - workspace_id null (user-scoped) -> user_id so web JWT personal sees them
    """
    stats = {"scanned": 0, "updated": 0, "skipped": 0}
    now = datetime.now(UTC)
    personal_uids: set[str] = set()
    async for ws in usso_db["Workspace"].find({"meta_data.kind": "personal"}):
        personal_uids.add(str(ws.get("uid")))

    async for enr in db["Enrollment"].find({"bundles.asset": "coin", "is_deleted": {"$ne": True}}):
        stats["scanned"] += 1
        user_id = enr.get("user_id")
        workspace_id = enr.get("workspace_id")
        if not user_id:
            stats["skipped"] += 1
            continue
        target = str(user_id)
        if workspace_id is None:
            new_ws = target
        elif str(workspace_id) == target:
            stats["skipped"] += 1
            continue
        elif str(workspace_id) in personal_uids and str(workspace_id) != target:
            new_ws = target
        else:
            # Likely a real team workspace enrollment — leave alone.
            stats["skipped"] += 1
            continue

        if workspace_id == new_ws:
            stats["skipped"] += 1
            continue

        await db["Enrollment"].update_one(
            {"_id": enr["_id"]},
            {"$set": {"workspace_id": new_ws, "updated_at": now}},
        )
        stats["updated"] += 1
        logger.info(
            "Enrollment %s user=%s: %s -> %s",
            enr.get("uid"),
            user_id,
            workspace_id,
            new_ws,
        )
    return stats


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    mongo_uri = os.getenv("MONGO_URI") or os.getenv("MONGODB_URL") or "mongodb://mongo:27017/"
    client = AsyncMongoClient(mongo_uri)
    try:
        bot_stats = await repair_bot_users(client["mirza-bot"])
        logger.info("BotUser repair: %s", bot_stats)
        enr_stats = await repair_enrollments(client["saas"], client["usso"])
        logger.info("Enrollment repair: %s", enr_stats)
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
