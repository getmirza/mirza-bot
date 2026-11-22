"""
Export inbound MessageLog links for the AI Toolkit library backfill.

This tool only reads MongoDB and writes a local JSON file::

    python -m scripts.export_inbound_links links.json [--user MIRZA_USER_ID]

``--user`` keeps only messages sent by the messenger accounts of that Mirza user.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from pathlib import Path

from pymongo import AsyncMongoClient

from server.config import Settings

_HTTP_LINK = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_TRAILING_PUNCTUATION = ".,!?;:،؛)]}"


def inbound_link_row(document: dict[str, object]) -> dict[str, object] | None:
    """Parse one inbound MessageLog document into a backfill row."""
    if document.get("direction") != "inbound":
        return None
    content = document.get("content")
    if not isinstance(content, str):
        return None
    match = _HTTP_LINK.search(content)
    if match is None:
        return None
    url = match.group(0).rstrip(_TRAILING_PUNCTUATION)
    required = (
        document.get("platform"),
        document.get("chat_id"),
        document.get("message_id"),
    )
    if not all(value is not None and str(value) for value in required):
        return None
    row: dict[str, object] = {
        "platform": str(required[0]),
        "chat_id": str(required[1]),
        "message_id": str(required[2]),
        "url": url,
    }
    forward_from = document.get("forward_from")
    if isinstance(forward_from, dict):
        row["forward_from"] = forward_from
    return row


async def _platform_user_ids(db: object, user_id: str) -> list[str]:
    """Return the messenger ids of one Mirza user (``BotUser`` rows)."""
    found: set[str] = set()
    async for row in db["BotUser"].find(  # type: ignore[index]
        {"user_id": user_id}, {"platform_user_id": 1, "telegram_user_id": 1}
    ):
        found.update(
            str(row[key])
            for key in ("platform_user_id", "telegram_user_id")
            if row.get(key)
        )
    return sorted(found)


async def export_inbound_links(
    output: Path,
    *,
    database: str = "mirza-bot",
    user_id: str | None = None,
    mongo_uri: str | None = None,
) -> int:
    """Read inbound logs and write one JSON row for each message with a link."""
    client = AsyncMongoClient(mongo_uri or Settings.mongo_uri)
    rows: list[dict[str, object]] = []
    try:
        db = client[database]
        query: dict[str, object] = {
            "direction": "inbound",
            "content": {"$regex": r"https?://"},
        }
        if user_id:
            query["platform_user_id"] = {"$in": await _platform_user_ids(db, user_id)}
        cursor = (
            db["MessageLog"]
            .find(
                query,
                {
                    "_id": 0,
                    "direction": 1,
                    "platform": 1,
                    "chat_id": 1,
                    "message_id": 1,
                    "content": 1,
                    "forward_from": 1,
                },
            )
            .sort("created_at", 1)
        )
        async for document in cursor:
            if row := inbound_link_row(document):
                rows.append(row)
    finally:
        await client.close()
    output.write_text(
        json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return len(rows)


def main(argv: list[str] | None = None) -> None:
    """Parse CLI arguments and export without changing MongoDB."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("output", type=Path, help="JSON output path")
    parser.add_argument("--database", default="mirza-bot", help="Mongo database name")
    parser.add_argument("--user", help="only messages of this Mirza user id")
    args = parser.parse_args(argv)
    count = asyncio.run(
        export_inbound_links(args.output, database=args.database, user_id=args.user)
    )
    print(f"exported {count} inbound link messages to {args.output}")


if __name__ == "__main__":
    main()
