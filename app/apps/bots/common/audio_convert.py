"""
mp3 to ogg/opus, so a read-aloud result can go out as a voice message.

Source: Shokouhinia's feedback, 13 Dec 2026: a voice message plays with the
speed button and without looking at the screen; an mp3 file does not.
ffmpeg is in the bot image. Any failure returns None and the caller sends the
mp3 file as before, so the audio is never lost.
"""

from __future__ import annotations

import asyncio
import logging
import shutil

logger = logging.getLogger(__name__)

CONVERT_TIMEOUT_SECONDS = 60
# 32 kbit/s opus is clear for speech and keeps a 3-minute voice near 700 KB.
_OPUS_ARGS = ["-c:a", "libopus", "-b:a", "32k", "-application", "voip"]


async def _run(argv: list[str], data: bytes) -> bytes | None:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(
            proc.communicate(data), timeout=CONVERT_TIMEOUT_SECONDS
        )
    except (TimeoutError, OSError):
        logger.warning("audio convert failed: %s", argv[0], exc_info=True)
        return None
    return out if proc.returncode == 0 and out else None


async def mp3_to_ogg(mp3: bytes) -> tuple[bytes, int] | None:
    """Return ``(ogg opus bytes, seconds)``, or None when it cannot be done."""
    if not mp3 or not shutil.which("ffmpeg"):
        return None
    ogg = await _run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", *_OPUS_ARGS, "-f", "ogg", "pipe:1"],
        mp3,
    )
    if not ogg:
        return None
    seconds = 0
    probed = await _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            "pipe:0",
        ],
        ogg,
    )
    try:
        seconds = round(float((probed or b"0").decode().strip() or 0))
    except ValueError:
        seconds = 0
    return ogg, seconds
