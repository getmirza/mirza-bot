"""«تبدیل» of a meaning tree offers its picture as a file and as a PDF."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from apps.bots.common import keyboards as kb
from apps.bots.common.callbacks import convert
from apps.bots.common.events import CallbackEvent, Sender
from apps.bots.common.handler_context import BotRuntimeContext, PlatformCapabilities

TREE = "- Main\n  - Big one\n    - Point\n  - Big two\n"


def _ctx(renderer: AsyncMock) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="test-bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
    )


def _event(data: str) -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        chat_id=1,
        message_id=2,
        callback_id="cb1",
        data=data,
        sender=Sender(id=9),
        metadata={},
    )


def _callbacks(keyboard: object) -> list[str]:
    return [b.callback_data for row in keyboard.rows for b in row]  # type: ignore[attr-defined]


def test_the_keyboard_lists_tree_buttons_only_for_a_tree() -> None:
    with_tree = _callbacks(kb.convert_keyboard(content_type="promptic", tree_buttons=True))
    without = _callbacks(kb.convert_keyboard(content_type="promptic"))
    assert "convert:tree_pdf" in with_tree and "convert:tree_png" in with_tree
    assert "convert:tree_pdf" not in without and "convert:tree_png" not in without


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"action_name": "tree"}, True),
        ({"file_name_hint": "درخت معنا-کابل"}, True),
        ({"file_name_hint": "Meaning tree-Undersea"}, True),
        ({"action_name": "summary", "file_name_hint": "خلاصه-کابل"}, False),
        ({}, False),
    ],
)
def test_a_tree_is_found_by_action_or_by_name(metadata: dict, expected: bool) -> None:
    assert convert._is_tree_result(metadata) is expected


async def _handle(data: str, render: AsyncMock) -> AsyncMock:
    renderer = AsyncMock()
    with (
        patch.object(convert, "_result_metadata", AsyncMock(return_value={"file_name_hint": "درخت معنا-کابل"})),
        patch.object(convert, "_get_source_markdown", AsyncMock(return_value=(TREE, None))),
        patch("utils.clients.toolkit.render_meaning_tree_image", render),
    ):
        assert await convert.handle_convert_callback(data, _event(data), _ctx(renderer), "fa", "u1")
    return renderer


@pytest.mark.asyncio
@pytest.mark.parametrize(("data", "fmt", "suffix"), [("convert:tree_pdf", "pdf", ".pdf"), ("convert:tree_png", "png", ".png")])
async def test_the_tree_is_sent_as_a_file_in_the_chosen_format(data: str, fmt: str, suffix: str) -> None:
    render = AsyncMock(return_value=b"BODY")
    renderer = await _handle(data, render)
    assert render.await_args.args[0] == TREE
    assert render.await_args.kwargs["fmt"] == fmt
    renderer.send_document.assert_awaited_once()
    kwargs = renderer.send_document.await_args.kwargs
    assert kwargs["file_data"] == b"BODY"
    assert kwargs["file_name"].endswith(suffix)
    assert kwargs["reply_to"] == 2


@pytest.mark.asyncio
async def test_when_no_tree_can_be_drawn_the_user_is_told_not_left_waiting() -> None:
    renderer = await _handle("convert:tree_pdf", AsyncMock(return_value=None))
    renderer.send_document.assert_not_awaited()
    assert renderer.send_text.await_count + renderer.send_inline_text.await_count >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("metadata", "has_buttons"),
    [({"action_name": "tree", "content_type": "promptic"}, True), ({"action_name": "summary", "content_type": "promptic"}, False)],
)
async def test_the_convert_menu_of_a_tree_result_shows_the_tree_buttons(metadata: dict, has_buttons: bool) -> None:
    renderer = AsyncMock()
    with (
        patch.object(convert, "_result_metadata", AsyncMock(return_value=metadata)),
        patch.object(convert, "_ensure_viewer_media_url", AsyncMock(return_value=(None, None))),
        patch("apps.bots.common.context.patch_result_delivery_metadata", AsyncMock()),
    ):
        data = "convert:menu:promptic"
        assert await convert.handle_convert_callback(data, _event(data), _ctx(renderer), "fa", "u1")
    shown = _callbacks(renderer.edit_message.await_args.kwargs["inline_keyboard"])
    assert ("convert:tree_pdf" in shown) is has_buttons


@pytest.mark.asyncio
async def test_the_toolkit_client_asks_for_the_chosen_format() -> None:
    import httpx

    from utils.clients import toolkit

    response = httpx.Response(200, content=b"PDFBYTES", request=httpx.Request("POST", "http://t"))
    client = AsyncMock()
    client.post = AsyncMock(return_value=response)
    context = AsyncMock()
    context.__aenter__.return_value = client
    with patch.object(toolkit, "toolkit_client", return_value=context):
        assert await toolkit.render_meaning_tree_image(TREE, "t", fmt="pdf") == b"PDFBYTES"
    assert client.post.await_args.kwargs["params"] == {"format": "pdf"}


@pytest.mark.asyncio
async def test_the_title_inside_the_file_has_no_action_prefix() -> None:
    render = AsyncMock(return_value=b"BODY")
    await _handle("convert:tree_pdf", render)
    assert render.await_args.args[1] == "کابل"
