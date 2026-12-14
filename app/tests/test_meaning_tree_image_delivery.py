"""«درخت معنا» arrives as one picture; the text is the fallback."""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common import delivery
from apps.bots.common.keyboards import InlineButton, InlineKeyboard
from apps.bots.telegram.renderer import KurigramEventRenderer

TREE = "- Main\n  - Big one\n    - Point\n  - Big two\n"
PNG = b"\x89PNG\r\n\x1a\nfake"
KEYBOARD = InlineKeyboard(rows=[[InlineButton("ok", callback_data="ok")]])


def _renderer(**extra: object) -> MagicMock:
    renderer = MagicMock()
    renderer.platform = "telegram"
    renderer.send_photo = AsyncMock(return_value=SimpleNamespace(id=77))
    renderer.send_document = AsyncMock(return_value=SimpleNamespace(id=78))
    renderer.send_text = AsyncMock(return_value=SimpleNamespace(id=5))
    renderer.send_inline_text = AsyncMock(return_value=SimpleNamespace(id=5))
    renderer.delete_message = AsyncMock()
    for key, value in extra.items():
        setattr(renderer, key, value)
    return renderer


async def _deliver(renderer: MagicMock, **kwargs: object) -> object:
    params: dict[str, object] = {
        "chat_id": 1,
        "message_id": 2,
        "result": TREE,
        "content_type": "promptic",
        "user_id": "u1",
        "locale": "fa",
        "file_name_hint": "درخت معنا-کابل زیردریایی",
        "include_actions": True,
        "action_name": "tree",
        "processing_message_id": 9,
    }
    params.update(kwargs)
    with (
        patch.object(delivery.MediaClient, "upload_with_id", AsyncMock(return_value=("u", "f"))),
        patch.object(delivery, "_deliver_rich_if_eligible", AsyncMock(return_value=None)),
    ):
        return await delivery.deliver_result(renderer, **params)


@pytest.mark.asyncio
async def test_a_tree_goes_out_as_one_photo_with_buttons_and_no_text_message() -> None:
    renderer = _renderer()
    with patch(
        "utils.clients.toolkit.render_meaning_tree_image",
        AsyncMock(return_value=PNG),
    ) as render:
        outcome = await _deliver(renderer)
    render.assert_awaited_once()
    assert render.await_args.args[0] == TREE
    renderer.send_photo.assert_awaited_once()
    args, kwargs = renderer.send_photo.await_args
    assert args[1] == PNG
    assert kwargs["reply_to"] == 2
    assert kwargs["caption"] == "کابل زیردریایی"
    assert kwargs["inline_keyboard"] is not None
    renderer.send_text.assert_not_awaited()
    renderer.send_inline_text.assert_not_awaited()
    renderer.delete_message.assert_awaited()  # the «در حال انجام» message is removed
    assert outcome.message_id == 77
    assert outcome.media_url == "u"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["boom", "none"])
async def test_when_the_picture_fails_the_text_is_sent_as_before(failure: str) -> None:
    renderer = _renderer()
    render = (
        AsyncMock(side_effect=RuntimeError("toolkit down"))
        if failure == "boom"
        else AsyncMock(return_value=None)
    )
    with patch("utils.clients.toolkit.render_meaning_tree_image", render):
        await _deliver(renderer)
    renderer.send_photo.assert_not_awaited()
    sent = renderer.send_inline_text.await_args or renderer.send_text.await_args
    assert sent is not None
    assert "Big one" in sent.args[1]  # the tree text itself reaches the user


@pytest.mark.asyncio
async def test_when_sending_the_photo_fails_the_text_is_sent() -> None:
    renderer = _renderer(send_photo=AsyncMock(side_effect=RuntimeError("rejected")))
    with patch(
        "utils.clients.toolkit.render_meaning_tree_image", AsyncMock(return_value=PNG)
    ):
        await _deliver(renderer)
    assert renderer.send_inline_text.await_count + renderer.send_text.await_count >= 1


@pytest.mark.asyncio
async def test_other_actions_never_draw_a_picture() -> None:
    renderer = _renderer()
    with patch("utils.clients.toolkit.render_meaning_tree_image", AsyncMock()) as render:
        await _deliver(renderer, action_name="summarize")
    render.assert_not_awaited()
    renderer.send_photo.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_renderer_without_photo_support_falls_back_to_text() -> None:
    renderer = _renderer()
    del renderer.send_photo
    with patch("utils.clients.toolkit.render_meaning_tree_image", AsyncMock()) as render:
        await _deliver(renderer)
    render.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_send_photo_replies_with_buttons_and_a_short_caption() -> None:
    client = MagicMock()
    client.send_photo = AsyncMock(return_value=SimpleNamespace(id=3))
    renderer = KurigramEventRenderer(client, bot_name="t")
    await renderer.send_photo(
        10, PNG, caption="x" * 2000, reply_to=4, inline_keyboard=KEYBOARD
    )
    kwargs = client.send_photo.await_args.kwargs
    assert isinstance(kwargs["photo"], BytesIO)
    assert len(kwargs["caption"]) <= 1000
    assert kwargs["reply_to_message_id"] == 4
    assert kwargs["reply_markup"] is not None


@pytest.mark.asyncio
async def test_toolkit_client_answers_none_for_a_text_with_no_tree() -> None:
    from utils.clients import toolkit

    response = MagicMock(status_code=422)
    client = MagicMock()
    client.post = AsyncMock(return_value=response)
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=client)
    manager.__aexit__ = AsyncMock(return_value=False)
    with patch.object(toolkit, "toolkit_client", return_value=manager):
        assert await toolkit.render_meaning_tree_image("plain", "t") is None
    response.raise_for_status.assert_not_called()


def test_the_title_loses_the_action_prefix_only_and_keeps_its_own_hyphens() -> None:
    assert delivery._tree_title("درخت معنا-کابل زیردریایی") == "کابل زیردریایی"
    assert delivery._tree_title("meaning tree-Real-time systems") == "Real-time systems"
    assert delivery._tree_title("Real-time systems") == "Real-time systems"
    assert delivery._tree_title(None) == ""


@pytest.mark.asyncio
async def test_the_free_tier_notice_rides_in_the_caption() -> None:
    renderer = _renderer()
    with patch(
        "utils.clients.toolkit.render_meaning_tree_image", AsyncMock(return_value=PNG)
    ):
        await _deliver(renderer, free_fallback=True)
    caption = renderer.send_photo.await_args.kwargs["caption"]
    assert caption.startswith("کابل زیردریایی")
    assert len(caption) > len("کابل زیردریایی") + 10


@pytest.mark.asyncio
async def test_bale_send_photo_posts_a_photo_with_reply_and_buttons() -> None:
    from apps.bots.bale.renderer import BaleEventRenderer

    bot = MagicMock()
    bot.token = "123:abc"
    renderer = BaleEventRenderer(bot)
    request = AsyncMock(
        return_value={"message_id": 8, "chat": {"id": 1, "type": "private"}, "date": 1}
    )
    with (
        patch("telebot.asyncio_helper._process_request", request),
        patch("apps.bots.bale.bot.mark_visible_send", AsyncMock()),
    ):
        await renderer.send_photo(
            1, PNG, caption="c" * 2000, reply_to=5, inline_keyboard=KEYBOARD
        )
    args, kwargs = request.await_args
    assert args[1] == "sendPhoto"
    assert kwargs["params"]["reply_to_message_id"] == 5
    assert len(kwargs["params"]["caption"]) <= 1000
    assert "reply_markup" in kwargs["params"]
    assert "photo" in kwargs["files"]


def _png(width: int, height: int) -> bytes:
    import struct

    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"


def test_png_size_reads_the_header() -> None:
    assert delivery._png_size(_png(1882, 2338)) == (1882, 2338)
    assert delivery._png_size(b"not a png at all, just text....") is None


@pytest.mark.asyncio
async def test_a_big_tree_picture_goes_out_as_a_file_with_buttons() -> None:
    renderer = _renderer()
    big = _png(1882, 2338)
    with patch("utils.clients.toolkit.render_meaning_tree_image", AsyncMock(return_value=big)):
        outcome = await _deliver(renderer)
    renderer.send_photo.assert_not_awaited()
    renderer.send_document.assert_awaited_once()
    kwargs = renderer.send_document.await_args.kwargs
    assert kwargs["file_data"] == big
    assert kwargs["file_name"].endswith(".png")
    assert kwargs["reply_to"] == 2
    assert kwargs["inline_keyboard"] is not None
    assert kwargs["caption"] == "کابل زیردریایی"
    renderer.send_text.assert_not_awaited()
    assert outcome.message_id == 78


@pytest.mark.asyncio
async def test_a_small_tree_picture_stays_a_photo() -> None:
    renderer = _renderer()
    with patch(
        "utils.clients.toolkit.render_meaning_tree_image",
        AsyncMock(return_value=_png(1112, 1297)),
    ):
        await _deliver(renderer)
    renderer.send_photo.assert_awaited_once()
    renderer.send_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_when_sending_the_file_fails_the_text_is_sent() -> None:
    renderer = _renderer(send_document=AsyncMock(side_effect=RuntimeError("blocked")))
    with patch(
        "utils.clients.toolkit.render_meaning_tree_image",
        AsyncMock(return_value=_png(1882, 2338)),
    ):
        await _deliver(renderer)
    sent = renderer.send_inline_text.await_args or renderer.send_text.await_args
    assert sent is not None and "Big one" in sent.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("side", "document"), [(1400, False), (1401, True)])
async def test_the_file_switch_is_just_above_1400_px(side: int, document: bool) -> None:
    renderer = _renderer()
    with patch(
        "utils.clients.toolkit.render_meaning_tree_image",
        AsyncMock(return_value=_png(900, side)),
    ):
        await _deliver(renderer)
    assert (renderer.send_document.await_count == 1) is document
    assert (renderer.send_photo.await_count == 0) is document


@pytest.mark.asyncio
async def test_a_title_with_html_characters_is_escaped_for_the_file_caption() -> None:
    renderer = _renderer()
    with patch(
        "utils.clients.toolkit.render_meaning_tree_image",
        AsyncMock(return_value=_png(1882, 2338)),
    ):
        await _deliver(renderer, file_name_hint="درخت معنا-A <b & C")
    assert renderer.send_document.await_args.kwargs["caption"] == "A &lt;b &amp; C"
