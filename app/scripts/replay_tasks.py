"""
Replay failed AI Toolkit tasks so the user finally receives the result.

Run as a module from /app inside the mirza-bot container (it needs the
bot's Toolkit key and Redis). Without ``--yes`` it only lists what would
be replayed.

    # one task
    docker exec -w /app mirza-bot-app-1 \
        python -m scripts.replay_tasks 01a10a7d-85a5-7fe3-89cc-8e2f2c9bef3c --yes
    # every failed task of one user in the last 24 hours
    docker exec -w /app mirza-bot-app-1 \
        python -m scripts.replay_tasks --user <usso_uid> --since-hours 24 --yes
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import UTC, datetime, timedelta

from apps.ai.replay import TASK_PATHS, ReplayError, replay_task
from utils.clients.toolkit import toolkit_client

logger = logging.getLogger("replay_tasks")


async def failed_tasks(user_id: str, since: datetime) -> list[tuple[str, dict]]:
    """Return ``(task_type, task)`` for a user's failed bot tasks since ``since``."""
    found: list[tuple[str, dict]] = []
    async with toolkit_client() as client:
        for kind, path in TASK_PATHS.items():
            response = await client.get(
                path,
                params={
                    "user_id": user_id,
                    "created_at_from": since.isoformat(),
                    "limit": 100,
                },
            )
            response.raise_for_status()
            for task in response.json().get("items", []):
                meta = task.get("meta_data") or {}
                if task.get("task_status") == "error" and meta.get("chat_id"):
                    found.append((kind, task))
    return sorted(found, key=lambda item: str(item[1].get("created_at")))


async def connect_datasources() -> None:
    """
    Open Mongo (Beanie models) and Redis the way the server does.

    A replay registers the new task with the bot (pending task, delivery
    ledger). Without this, the script crashed after the toolkit task was
    created, the bot never trusted it, and its result was rejected
    (GlitchTip #183, 2026-10-30).
    """
    from fastapi_mongo_base.core import db

    from server import server  # imports every model so Beanie finds them

    await db.init_mongo_db(server._settings)
    db.init_redis(server._settings)


async def main() -> None:
    """Parse arguments, then list or replay the selected tasks."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("uids", nargs="*", help="Toolkit task uids to replay")
    parser.add_argument("--user", help="usso user id: replay their failed tasks")
    parser.add_argument("--since-hours", type=float, default=24)
    parser.add_argument(
        "--force",
        action="store_true",
        help="replay non-error tasks too, running fresh (no reused result)",
    )
    parser.add_argument("--yes", action="store_true", help="actually replay")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.yes:
        await connect_datasources()

    targets: list[tuple[str | None, str, str]] = [
        (None, uid, "requested") for uid in args.uids
    ]
    if args.user:
        since = datetime.now(UTC) - timedelta(hours=args.since_hours)
        for kind, task in await failed_tasks(args.user, since):
            targets.append((kind, task["uid"], str(task.get("task_report"))[:80]))

    for kind, uid, note in targets:
        if not args.yes:
            logger.info("would replay %s %s  (%s)", kind or "?", uid, note)
            continue
        try:
            outcome = await replay_task(uid, kind, force=args.force, fresh=args.force)
        except ReplayError as exc:
            logger.info("skip %s: %s", uid, exc)
            continue
        logger.info("replayed %s %s -> %s", outcome.task_type, uid, outcome.new_uid)


if __name__ == "__main__":
    asyncio.run(main())
