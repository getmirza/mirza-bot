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

from apps.bots.common.library_ref import public_forward_from
from server.config import Settings

_HTTP_LINK = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_TRAILING_PUNCTUATION = ".,!?;:،؛)]}"


def inbound_link_rows(document: dict[str, object]) -> list[dict[str, object]]:
    """
    Parse one inbound text MessageLog document into backfill rows.

    One row for each distinct http(s) link, in the order written. Only plain
    text messages: a voice or video with a link in its caption is not a link.
    """
    if document.get("direction") != "inbound" or document.get("content_type") != "text":
        return []
    content = document.get("content")
    if not isinstance(content, str):
        return []
    required = (
        document.get("platform"),
        document.get("bot_name"),
        document.get("chat_id"),
        document.get("message_id"),
    )
    if not all(value is not None and str(value) for value in required):
        return []
    urls = dict.fromkeys(
        m.group(0).rstrip(_TRAILING_PUNCTUATION) for m in _HTTP_LINK.finditer(content)
    )
    forward_from = public_forward_from(document.get("forward_from"))
    rows: list[dict[str, object]] = []
    for url in urls:
        row: dict[str, object] = {
            "platform": str(required[0]),
            "bot_name": str(required[1]),
            "chat_id": str(required[2]),
            "message_id": str(required[3]),
            "url": url,
        }
        if forward_from:
            row["forward_from"] = forward_from
        rows.append(row)
    return rows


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
    """Read inbound logs and write one JSON row for each link of each text message."""
    client = AsyncMongoClient(mongo_uri or Settings.mongo_uri)
    rows: list[dict[str, object]] = []
    try:
        db = client[database]
        query: dict[str, object] = {
            "direction": "inbound",
            "content_type": "text",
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
                    "bot_name": 1,
                    "content_type": 1,
                    "chat_id": 1,
                    "message_id": 1,
                    "content": 1,
                    "forward_from": 1,
                },
            )
            .sort("created_at", 1)
        )
        async for document in cursor:
            rows.extend(inbound_link_rows(document))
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
