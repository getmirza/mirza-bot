"""Files the user sends join the library under a fixed id (best effort)."""

from __future__ import annotations

import re

import pytest

from apps.bots.common.events import FileRef, MessageEvent, Sender
from apps.bots.common.library_ref import MAX_LEN, library_client_ref
from apps.bots.common.media_flow import toolkit_task_meta

PATTERN = re.compile(r"^[A-Za-z0-9._:-]{8,80}$")


def _event(
    *,
    platform: str = "telegram",
    chat_id: int | str = 1234,
    message_id: int = 7,
    file: FileRef | None = None,
) -> MessageEvent:
    return MessageEvent(
        platform=platform,
        chat_id=chat_id,
        message_id=message_id,
        content_type="voice",
        sender=Sender(id="tg1", first_name="Ali"),
        file=file or FileRef("f", "a.ogg"),
    )


def test_ref_is_stable_for_the_same_chat_and_message() -> None:
    a = library_client_ref(_event(), "mirza_bot")
    b = library_client_ref(_event(), "mirza_bot")
    assert a == b
    assert a is not None and PATTERN.match(a)


def test_ref_differs_by_message_chat_platform_and_bot() -> None:
    base = library_client_ref(_event(), "bot_a")
    assert base != library_client_ref(_event(message_id=8), "bot_a")
    assert base != library_client_ref(_event(chat_id=99), "bot_a")
    assert base != library_client_ref(_event(platform="bale"), "bot_a")
    assert base != library_client_ref(_event(), "bot_b")


def test_group_ids_with_a_minus_sign_are_valid() -> None:
    ref = library_client_ref(_event(chat_id=-1001234567890), "bot_a")
    assert ref is not None and PATTERN.match(ref)


def test_a_reply_to_a_voice_uses_the_message_that_holds_the_file() -> None:
    borrowed = FileRef("f", "a.ogg", metadata={"source_message_id": 3})
    replied = library_client_ref(_event(message_id=50, file=borrowed), "bot_a")
    original = library_client_ref(_event(message_id=3), "bot_a")
    assert replied == original


def test_odd_characters_are_replaced_and_long_names_are_shortened() -> None:
    ref = library_client_ref(_event(), "bot name/with ünïcode " + "x" * 200)
    assert ref is not None and PATTERN.match(ref) and len(ref) <= MAX_LEN


def test_no_file_or_no_message_gives_no_ref() -> None:
    event = _event()
    event.file = None
    assert library_client_ref(event, "bot_a") is None
    event = _event()
    event.message_id = None  # type: ignore[assignment]
    assert library_client_ref(event, "bot_a") is None


def test_task_meta_carries_the_ref() -> None:
    meta = toolkit_task_meta(
        event=_event(),
        bot_name="bot_a",
        response_message_id=9,
        content_type="voice",
        user_id="u1",
    )
    assert meta["client_ref"] == library_client_ref(_event(), "bot_a")


def test_task_meta_has_no_ref_when_the_event_has_no_file() -> None:
    event = _event()
    event.file = None
    meta = toolkit_task_meta(
        event=event,
        bot_name="bot_a",
        response_message_id=9,
        content_type="voice",
        user_id="u1",
    )
    assert "client_ref" not in meta


def test_a_failure_while_building_the_ref_never_breaks_the_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apps.bots.common import media_flow

    class RefBrokenError(RuntimeError):
        """Stand-in for any unexpected failure."""

    def boom(*args: object, **kwargs: object) -> str:
        raise RefBrokenError

    monkeypatch.setattr(media_flow, "library_client_ref", boom)
    meta = toolkit_task_meta(
        event=_event(),
        bot_name="bot_a",
        response_message_id=9,
        content_type="voice",
        user_id="u1",
    )
    assert "client_ref" not in meta
    assert meta["chat_id"] == 1234  # the rest of the meta is unchanged
