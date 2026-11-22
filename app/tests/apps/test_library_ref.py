"""Files the user sends join the library under a fixed id (best effort)."""

from __future__ import annotations

import re

import pytest

from apps.bots.common.events import FileRef, MessageEvent, Sender
from apps.bots.common.library_ref import (
    MAX_LEN,
    library_client_ref,
    library_source_url,
)
from apps.bots.common.media_flow import toolkit_task_meta

PATTERN = re.compile(r"^[A-Za-z0-9._:-]{8,80}$")


@pytest.fixture(autouse=True)
def _library_for_everyone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.config.Settings.library_users", "*")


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


def test_ref_uses_the_documented_inbound_message_format() -> None:
    assert library_client_ref(_event(), "mirzbenevisabot") == (
        "telegram:mirzbenevisabot:1234:7"
    )


def test_ref_differs_by_message_chat_platform_and_bot() -> None:
    base = library_client_ref(_event(), "bot_a")
    assert base != library_client_ref(_event(message_id=8), "bot_a")
    assert base != library_client_ref(_event(chat_id=99), "bot_a")
    assert base != library_client_ref(_event(platform="bale"), "bot_a")
    assert base != library_client_ref(_event(), "bot_b")
    assert library_client_ref(_event(), "mirzbenevisabot") != library_client_ref(
        _event(), "mirzabenevisbot"
    )


def test_group_ids_with_a_minus_sign_are_valid() -> None:
    ref = library_client_ref(_event(chat_id=-1001234567890), "bot_a")
    assert ref is not None and PATTERN.match(ref)


def test_a_reply_to_a_voice_uses_the_message_that_holds_the_file() -> None:
    borrowed = FileRef("f", "a.ogg", metadata={"source_message_id": 3})
    replied = library_client_ref(_event(message_id=50, file=borrowed), "bot_a")
    original = library_client_ref(_event(message_id=3), "bot_a")
    assert replied == original == "telegram:bot_a:1234:3"


def test_an_odd_or_long_bot_name_is_made_safe_and_still_fits() -> None:
    ref = library_client_ref(_event(), "bot name/with ünïcode " + "x" * 200)
    assert ref is not None and PATTERN.match(ref)
    assert len(ref) <= MAX_LEN


def test_message_id_zero_or_missing_gives_no_ref() -> None:
    for bad in (0, "0", None, ""):
        event = _event()
        event.file = None
        event.message_id = bad  # type: ignore[assignment]
        assert library_client_ref(event, "bot_a") is None


def test_each_link_of_one_message_has_its_own_ref() -> None:
    event = _event()
    event.file = None
    a = library_client_ref(event, "bot_a", url="https://a.test/1")
    b = library_client_ref(event, "bot_a", url="https://a.test/2")
    assert a != b
    assert a == library_client_ref(event, "bot_a", url="https://a.test/1")
    assert a is not None and PATTERN.match(a)
    assert a.startswith("telegram:bot_a:1234:7:")


def test_no_file_still_has_a_ref_but_no_message_does_not() -> None:
    event = _event()
    event.file = None
    assert library_client_ref(event, "bot_a") == "telegram:bot_a:1234:7"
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


def test_short_personal_voice_is_process_only() -> None:
    event = _event(file=FileRef("f", "a.ogg", metadata={"audio_duration_seconds": 30}))
    meta = toolkit_task_meta(
        event=event,
        bot_name="bot_a",
        response_message_id=9,
        content_type="voice",
        user_id="u1",
    )
    assert meta["mode"] == "process_only"


def test_forwarded_short_voice_joins_the_library() -> None:
    event = _event(file=FileRef("f", "a.ogg", metadata={"audio_duration_seconds": 30}))
    event.metadata = {
        "forwarded": True,
        "forward_from": {
            "kind": "channel",
            "id": "-1001",
            "username": "news",
            "title": "News",
        },
    }
    meta = toolkit_task_meta(
        event=event,
        bot_name="bot_a",
        response_message_id=9,
        content_type="voice",
        user_id="u1",
    )
    assert "mode" not in meta
    assert meta["forward_from"] == event.metadata["forward_from"]


def test_task_meta_has_a_ref_when_the_event_has_no_file() -> None:
    event = _event()
    event.file = None
    meta = toolkit_task_meta(
        event=event,
        bot_name="bot_a",
        response_message_id=9,
        content_type="voice",
        user_id="u1",
    )
    assert meta["client_ref"] == "telegram:bot_a:1234:7"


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


@pytest.mark.parametrize(
    "value",
    ["ftp://example.com/file", "https://[broken", "https://example.com/" + "x" * 2000],
)
def test_invalid_source_urls_are_rejected_without_raising(value: str) -> None:
    assert library_source_url(value) is None


_LIB_FIELDS = {"client_ref", "source_url", "forward_from", "mode"}


def _voice_meta(user_id: str) -> dict:
    event = _event(file=FileRef("f", "a.ogg", metadata={"audio_duration_seconds": 30}))
    event.metadata["forward_from"] = {"name": "x"}
    return toolkit_task_meta(
        event=event,
        bot_name="bot_a",
        response_message_id=9,
        content_type="voice",
        user_id=user_id,
    )


def test_listed_user_gets_the_library_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.config.Settings.library_users", " u1 , u2 ")
    meta = _voice_meta("u2")
    assert {"client_ref", "forward_from", "mode"} <= meta.keys()


def test_unlisted_user_meta_has_no_library_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("server.config.Settings.library_users", "u1")
    assert not _LIB_FIELDS & _voice_meta("u9").keys()


def test_star_allows_everyone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.config.Settings.library_users", "*")
    assert "client_ref" in _voice_meta("anyone")


@pytest.mark.parametrize("value", ["", "  ", ",", None])
def test_empty_allows_nobody(monkeypatch: pytest.MonkeyPatch, value) -> None:
    monkeypatch.setattr("server.config.Settings.library_users", value)
    assert not _LIB_FIELDS & _voice_meta("u1").keys()
