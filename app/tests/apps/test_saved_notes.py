"""Tests for saved notes: service scope, callbacks, menu wiring and texts."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
import yaml

from apps.bots.common import keyboards as kb
from apps.bots.common import notes
from apps.bots.common.callbacks.notes import handle_notes_callback
from apps.bots.common.events import (
    CallbackEvent,
    PlatformCapabilities,
    Sender,
)
from apps.bots.common.handler_context import BotRuntimeContext
from apps.bots.common.menu import resolve_menu_action
from apps.bots.common.models import SavedNote
from utils.i18n import button, text

U1, U2 = "usso-1", "usso-2"


@pytest_asyncio.fixture(autouse=True)
async def _clean_notes(db):
    """The test database is session-scoped; start every test with no notes."""
    await SavedNote.delete_all()
    yield


class FakeRenderer:
    def __init__(self) -> None:
        self.sent: list[tuple] = []
        self.edited: list[tuple] = []

    async def send_typing(self, chat_id) -> None:
        pass

    async def send_text(self, chat_id, text_value, reply_to=None, reply_keyboard=None):
        self.sent.append((chat_id, text_value))
        return MagicMock(id=99)

    async def send_inline_text(self, chat_id, text_value, inline_keyboard, reply_to=None):
        self.sent.append((chat_id, text_value, inline_keyboard))
        return MagicMock(id=99)

    async def edit_message(self, chat_id, message_id, text_value=None, inline_keyboard=None):
        self.edited.append((chat_id, text_value, inline_keyboard))

    async def answer_callback(self, callback_id, text_value="", raw_event=None) -> None:
        pass


def _ctx(renderer: FakeRenderer) -> BotRuntimeContext:
    return BotRuntimeContext(
        bot_name="bot",
        platform="telegram",
        renderer=renderer,
        capabilities=PlatformCapabilities(),
        bot_username="mirzbenevisabot",
    )


def _event(data: str) -> CallbackEvent:
    return CallbackEvent(
        platform="telegram",
        callback_id="cb1",
        chat_id=1,
        message_id=5,
        data=data,
        sender=Sender(id="tg1", first_name="Ali"),
    )


def _verified(user_id: str = U1, workspace: str | None = None) -> AsyncMock:
    bot_user = SimpleNamespace(preferred_language="fa", telegram_workspace_id=workspace)
    return AsyncMock(return_value=(user_id, bot_user))


async def _save(user: str = U1, ws: str | None = None, content: str = "متن یک\nدو", **kw):
    return await notes.save_note(
        user_id=user, workspace_id=ws or user, content=content, platform="telegram", **kw
    )


# --- service ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_is_idempotent_and_scoped_to_workspace() -> None:
    first = await _save()
    again = await _save()
    other_ws = await _save(ws="team-1")
    assert first.status is notes.SaveStatus.saved
    assert again.status is notes.SaveStatus.already_saved
    assert again.note.uid == first.note.uid
    assert other_ws.status is notes.SaveStatus.saved


@pytest.mark.asyncio
async def test_save_rejects_empty_and_truncates_huge_text() -> None:
    assert (await _save(content="  \n ")).status is notes.SaveStatus.empty
    big = await _save(content="x" * (notes.MAX_CONTENT_CHARS + 500))
    assert len(big.note.content) == notes.MAX_CONTENT_CHARS


@pytest.mark.asyncio
async def test_save_stops_at_the_per_user_cap() -> None:
    with patch.object(notes, "MAX_NOTES_PER_USER", 2):
        await _save(content="a")
        await _save(content="b")
        result = await _save(content="c")
    assert result.status is notes.SaveStatus.limit_reached
    assert result.note is None


@pytest.mark.asyncio
async def test_list_pages_newest_first_and_clamps_page() -> None:
    for i in range(7):
        await _save(content=f"note {i}")
    page0, total = await notes.list_notes(user_id=U1, workspace_id=U1, page=0)
    page1, _ = await notes.list_notes(user_id=U1, workspace_id=U1, page=1)
    far, _ = await notes.list_notes(user_id=U1, workspace_id=U1, page=99)
    assert total == 7
    assert [n.content for n in page0][0] == "note 6"
    assert len(page0) == notes.PAGE_SIZE and len(page1) == 2
    assert [n.uid for n in far] == [n.uid for n in page1]


@pytest.mark.asyncio
async def test_other_user_cannot_read_or_delete_a_note() -> None:
    note = (await _save()).note
    assert await notes.get_note(user_id=U2, workspace_id=U2, note_uid=note.uid) is None
    assert not await notes.delete_note(user_id=U2, workspace_id=U2, note_uid=note.uid)
    assert not await notes.delete_note(user_id=U1, workspace_id="team-1", note_uid=note.uid)
    assert await notes.delete_note(user_id=U1, workspace_id=U1, note_uid=note.uid)
    assert await SavedNote.find_one({"uid": note.uid}) is None


def test_title_prefers_name_then_first_meaningful_line() -> None:
    assert notes.derive_title("body", "  جلسه فروش ") == "جلسه فروش"
    assert notes.derive_title("\n\n## عنوان بخش\nمتن") == "عنوان بخش"
    assert notes.derive_title("x" * 200).__len__() == notes.TITLE_MAX_CHARS
    assert notes.derive_title("   ") == ""


# --- callbacks --------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_callback_saves_then_reports_duplicate() -> None:
    renderer = FakeRenderer()
    with (
        patch("apps.bots.common.callbacks.notes.require_verified_callback", _verified()),
        patch(
            "apps.bots.common.callbacks.notes.get_content",
            AsyncMock(return_value="# جلسه\nمتن"),
        ),
        patch(
            "apps.bots.common.callbacks.notes.context.get_artifact_by_platform_message",
            AsyncMock(return_value=SimpleNamespace(
                uid="art-1", source_type="voice", base_name=None, media_url=None
            )),
        ),
    ):
        assert await handle_notes_callback("note:save", _event("note:save"), _ctx(renderer), "fa")
        assert await handle_notes_callback("note:save", _event("note:save"), _ctx(renderer), "fa")
    assert renderer.sent[0][1] == text("messages.note_saved", locale="fa")
    assert renderer.sent[1][1] == text("messages.note_already_saved", locale="fa")
    saved = await SavedNote.find_one({"user_id": U1})
    assert saved.title == "جلسه" and saved.source_type == "voice"
    assert saved.artifact_id == "art-1"


@pytest.mark.asyncio
async def test_save_callback_with_no_content_says_so() -> None:
    renderer = FakeRenderer()
    with (
        patch("apps.bots.common.callbacks.notes.require_verified_callback", _verified()),
        patch("apps.bots.common.callbacks.notes.get_content", AsyncMock(return_value="")),
        patch(
            "apps.bots.common.callbacks.notes.context.get_artifact_by_platform_message",
            AsyncMock(side_effect=RuntimeError("db down")),
        ),
    ):
        await handle_notes_callback("note:save", _event("note:save"), _ctx(renderer), "fa")
    assert renderer.sent[0][1] == text("messages.no_content", locale="fa")
    assert await SavedNote.find_one({"user_id": U1}) is None


@pytest.mark.asyncio
async def test_unverified_user_gets_nothing_and_callback_is_consumed() -> None:
    renderer = FakeRenderer()
    with patch(
        "apps.bots.common.callbacks.notes.require_verified_callback",
        AsyncMock(return_value=None),
    ):
        assert await handle_notes_callback("note:page:0", _event("note:page:0"), _ctx(renderer), "fa")
    assert renderer.sent == [] and renderer.edited == []


@pytest.mark.asyncio
async def test_non_note_callbacks_are_ignored() -> None:
    assert not await handle_notes_callback("action:summarize", _event("x"), _ctx(FakeRenderer()), "fa")


@pytest.mark.asyncio
async def test_page_callback_edits_in_place_with_open_buttons() -> None:
    for i in range(6):
        await _save(content=f"note {i}")
    renderer = FakeRenderer()
    with patch("apps.bots.common.callbacks.notes.require_verified_callback", _verified()):
        await handle_notes_callback("note:page:0", _event("note:page:0"), _ctx(renderer), "fa")
    _, header, keyboard = renderer.edited[0]
    assert "۶ مورد" in header and "صفحهٔ ۱ از ۲" in header
    datas = [b.callback_data for row in keyboard.rows for b in row]
    assert sum(d.startswith("note:open:") for d in datas) == notes.PAGE_SIZE
    assert "note:page:1" in datas and "note:page:-1" not in datas
    assert all(len(d.encode()) <= 64 for d in datas)


@pytest.mark.asyncio
async def test_empty_list_shows_hint() -> None:
    renderer = FakeRenderer()
    with patch("apps.bots.common.callbacks.notes.require_verified_callback", _verified()):
        await handle_notes_callback("note:page:0", _event("note:page:0"), _ctx(renderer), "fa")
    assert renderer.edited[0][1] == text("messages.notes_empty", locale="fa")


@pytest.mark.asyncio
async def test_open_delivers_text_and_shows_actions() -> None:
    note = (await _save(content="# جلسه فروش\nمتن کامل")).note
    renderer = FakeRenderer()
    deliver = AsyncMock()
    with (
        patch("apps.bots.common.callbacks.notes.require_verified_callback", _verified()),
        patch("apps.bots.common.callbacks.notes.deliver_result", deliver),
    ):
        await handle_notes_callback(
            f"note:open:{note.uid}", _event(f"note:open:{note.uid}"), _ctx(renderer), "fa"
        )
    kwargs = deliver.await_args.kwargs
    assert kwargs["result"] == "# جلسه فروش\nمتن کامل" and kwargs["include_actions"] is False
    assert renderer.sent[-1][1] == text("messages.note_view_header", locale="fa", title="جلسه فروش")


@pytest.mark.asyncio
async def test_open_someone_elses_note_is_not_found() -> None:
    note = (await _save(user=U2)).note
    renderer = FakeRenderer()
    deliver = AsyncMock()
    with (
        patch("apps.bots.common.callbacks.notes.require_verified_callback", _verified(U1)),
        patch("apps.bots.common.callbacks.notes.deliver_result", deliver),
    ):
        await handle_notes_callback(
            f"note:open:{note.uid}", _event(f"note:open:{note.uid}"), _ctx(renderer), "fa"
        )
    deliver.assert_not_awaited()
    assert renderer.sent[0][1] == text("messages.note_not_found", locale="fa")


@pytest.mark.asyncio
async def test_delete_asks_first_then_deletes_and_refreshes_list() -> None:
    note = (await _save()).note
    renderer = FakeRenderer()
    with patch("apps.bots.common.callbacks.notes.require_verified_callback", _verified()):
        await handle_notes_callback(
            f"note:del:{note.uid}", _event(f"note:del:{note.uid}"), _ctx(renderer), "fa"
        )
        assert await SavedNote.find_one({"uid": note.uid}) is not None
        assert "note:delc:" in renderer.edited[0][2].rows[0][0].callback_data
        await handle_notes_callback(
            f"note:delc:{note.uid}", _event(f"note:delc:{note.uid}"), _ctx(renderer), "fa"
        )
    assert await SavedNote.find_one({"uid": note.uid}) is None
    assert renderer.sent[-1][1] == text("messages.note_deleted", locale="fa")
    assert renderer.edited[-1][1] == text("messages.notes_empty", locale="fa")


@pytest.mark.asyncio
async def test_team_workspace_notes_are_separate_from_personal() -> None:
    await _save(content="personal")
    renderer = FakeRenderer()
    with patch(
        "apps.bots.common.callbacks.notes.require_verified_callback",
        _verified(workspace="team-1"),
    ):
        await handle_notes_callback("note:page:0", _event("note:page:0"), _ctx(renderer), "fa")
    assert renderer.edited[0][1] == text("messages.notes_empty", locale="fa")


# --- menu, keyboards, texts -------------------------------------------------


def test_saved_menu_command_and_label_resolve() -> None:
    assert resolve_menu_action("/saved") == "saved"
    assert resolve_menu_action(button("saved")) == "saved"
    labels = [b.label for row in kb.main_menu_keyboard().rows for b in row]
    assert button("saved") in labels


def test_result_keyboard_has_a_save_button() -> None:
    datas = [b.callback_data for row in kb.md_result_keyboard("voice").rows for b in row]
    assert "note:save" in datas


@pytest.mark.parametrize("locale", ["fa", "en"])
def test_note_texts_format_for_both_locales(locale: str) -> None:
    text("messages.note_saved", locale=locale)
    text("messages.note_limit_reached", locale=locale, limit="200")
    text("messages.notes_list_header", locale=locale, total="1", page="1", pages="1")
    text("messages.note_view_header", locale=locale, title="t")
    text("messages.note_delete_confirm", locale=locale, title="t")
    assert button("save_note", locale=locale) != "save_note"


def test_every_new_text_key_exists_in_both_locale_files() -> None:
    keys = {
        "buttons": ["saved", "save_note", "note_delete_yes", "note_delete_no"],
        "messages": [
            "note_saved", "note_already_saved", "note_limit_reached", "notes_empty",
            "notes_list_header", "note_not_found", "note_view_header",
            "note_delete_confirm", "note_deleted",
        ],
        "labels": ["note_untitled"],
    }
    for locale in ("fa", "en"):
        data = yaml.safe_load(open(f"texts/{locale}.yaml", encoding="utf-8"))
        for section, names in keys.items():
            for name in names:
                assert name in data[section], f"{locale}:{section}.{name}"
