"""mp3 to ogg/opus for the voice message of the "listen" button."""

import shutil
from unittest.mock import patch

import pytest

from apps.bots.common import audio_convert

pytestmark = pytest.mark.asyncio


async def test_no_ffmpeg_means_no_conversion() -> None:
    with patch.object(audio_convert.shutil, "which", return_value=None):
        assert await audio_convert.mp3_to_ogg(b"mp3") is None


async def test_empty_audio_is_not_converted() -> None:
    assert await audio_convert.mp3_to_ogg(b"") is None


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
async def test_a_real_wav_turns_into_ogg_with_its_duration() -> None:
    import subprocess

    mp3 = subprocess.run(  # noqa: S603
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=2", "-f", "mp3", "-"],  # noqa: S607
        capture_output=True,
        check=True,
    ).stdout
    result = await audio_convert.mp3_to_ogg(mp3)
    assert result is not None
    ogg, seconds = result
    assert ogg[:4] == b"OggS"
    assert seconds == 2


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
async def test_garbage_input_returns_none() -> None:
    assert await audio_convert.mp3_to_ogg(b"not audio at all") is None


async def test_a_hung_ffmpeg_is_killed_on_timeout() -> None:
    from unittest.mock import AsyncMock, MagicMock

    proc = MagicMock()
    proc.returncode = None
    proc.communicate = AsyncMock(side_effect=TimeoutError)
    proc.wait = AsyncMock()
    with patch.object(
        audio_convert.asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)
    ):
        assert await audio_convert._run(["ffmpeg"], b"x") is None
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()
