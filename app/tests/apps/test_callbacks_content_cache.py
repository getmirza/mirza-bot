"""
Convert-to-file buttons recover the original Markdown from the stored Artifact.

The message text and attached files are not an authorization boundary: when
the Artifact is missing, foreign or unreadable the content is empty and the
renderer is never asked to re-download anything (a missing Artifact must not
become fresh processing of unverified bytes). Owner rule via commit aea7310.
"""


from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common.callbacks import _get_content
from apps.bots.common.events import CallbackEvent, FileRef, Sender


def _event(message_id: int | str = 42, file: FileRef | None = None) -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=message_id,
        callback_id="cb-1",
        data="convert:docx",
        sender=Sender(id=2),
        file=file,
    )


class _RendererWithDownload:
    async def download_document(self, chat_id, message_id) -> bytes:
        raise AssertionError("must not re-download without a stored Artifact")

    async def download_attached_file(self, event):
        raise AssertionError("must not re-download without a stored Artifact")


@pytest.mark.asyncio
async def test_prefers_cached_raw_markdown_over_downloaded_message() -> None:
    ctx = type("Ctx", (), {"renderer": _RendererWithDownload()})()
    with patch(
        "apps.bots.common.context.get_artifact_by_platform_message",
        AsyncMock(
            return_value=SimpleNamespace(content="# Real Heading\n**bold** text")
        ),
    ):
        content = await _get_content(_event(), ctx)

    assert content == "# Real Heading\n**bold** text"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lookup",
    [
        AsyncMock(return_value=None),
        AsyncMock(side_effect=RuntimeError("mongo unavailable")),
    ],
    ids=["artifact-missing", "lookup-fails"],
)
@pytest.mark.parametrize("with_file", [False, True], ids=["no-file", "attached-file"])
async def test_no_artifact_means_empty_content_and_no_redownload(
    lookup: AsyncMock, with_file: bool
) -> None:
    ctx = type("Ctx", (), {"renderer": _RendererWithDownload()})()
    file_ref = FileRef(file_id="file-abc", file_name="result.md") if with_file else None
    with patch("apps.bots.common.context.get_artifact_by_platform_message", lookup):
        content = await _get_content(_event(file=file_ref), ctx)

    assert content == ""
