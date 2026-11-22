"""The legacy-link export is read-only and emits one row per link of a text message."""

from scripts.export_inbound_links import inbound_link_rows

BASE = {
    "direction": "inbound",
    "content_type": "text",
    "platform": "telegram",
    "bot_name": "mirzbenevisabot",
    "chat_id": "42",
    "message_id": "7",
}


def test_text_link_row_has_bot_name_and_forward_source() -> None:
    rows = inbound_link_rows({
        **BASE,
        "content": "ببین https://example.com/post?s=19 لطفا",
        "forward_from": {
            "kind": "channel",
            "id": "-1001",
            "username": "news",
            "title": "News",
        },
    })
    assert rows == [
        {
            "platform": "telegram",
            "bot_name": "mirzbenevisabot",
            "chat_id": "42",
            "message_id": "7",
            "url": "https://example.com/post?s=19",
            "forward_from": {
                "kind": "channel",
                "id": "-1001",
                "username": "news",
                "title": "News",
            },
        }
    ]


def test_every_link_of_a_message_is_a_row_without_duplicates() -> None:
    rows = inbound_link_rows({
        **BASE,
        "content": "(https://a.test/x), و https://b.test/y و https://a.test/x",
    })
    assert [r["url"] for r in rows] == ["https://a.test/x", "https://b.test/y"]


def test_voice_or_video_with_a_link_in_its_caption_is_not_exported() -> None:
    for kind in ("voice", "video", "document", "audio"):
        assert (
            inbound_link_rows({**BASE, "content_type": kind, "content": "https://a.test"})
            == []
        )


def test_outbound_and_plain_text_rows_are_not_exported() -> None:
    assert inbound_link_rows({**BASE, "content": "plain text"}) == []
    assert (
        inbound_link_rows({**BASE, "direction": "outbound", "content": "https://x.test"})
        == []
    )


def test_a_forward_from_a_person_keeps_no_identity() -> None:
    for raw in (
        {"kind": "user", "id": "77", "username": "a", "title": "A B"},
        {"kind": "hidden", "id": None, "username": None, "title": "Hidden Author"},
    ):
        rows = inbound_link_rows({
            **BASE,
            "content": "https://a.test/x",
            "forward_from": raw,
        })
        assert rows[0]["forward_from"] == {"kind": raw["kind"]}


def test_missing_message_or_bot_name_gives_no_row() -> None:
    assert inbound_link_rows({**BASE, "message_id": None, "content": "https://a.test"}) == []
    assert inbound_link_rows({**BASE, "bot_name": None, "content": "https://a.test"}) == []
