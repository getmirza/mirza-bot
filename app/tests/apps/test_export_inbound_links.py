"""The legacy-link export is read-only and emits one row per inbound message."""

from scripts.export_inbound_links import inbound_link_row


def test_inbound_link_row_extracts_http_link_and_forward_source() -> None:
    row = inbound_link_row({
        "direction": "inbound",
        "platform": "telegram",
        "chat_id": "42",
        "message_id": "7",
        "content": "ببین https://example.com/post?s=19 لطفا",
        "forward_from": {
            "kind": "channel",
            "id": "-1001",
            "username": "news",
            "title": "News",
        },
    })

    assert row == {
        "platform": "telegram",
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


def test_inbound_link_row_rejects_outbound_and_non_link_rows() -> None:
    base = {
        "platform": "bale",
        "chat_id": "4",
        "message_id": "9",
        "content": "plain text",
    }
    assert inbound_link_row({**base, "direction": "inbound"}) is None
    assert (
        inbound_link_row({**base, "direction": "outbound", "content": "https://x.test"})
        is None
    )


def test_inbound_link_row_takes_the_first_link_and_trims_punctuation() -> None:
    row = inbound_link_row({
        "direction": "inbound",
        "platform": "bale",
        "chat_id": 4,
        "message_id": 9,
        "content": "(https://a.test/x), و https://b.test/y",
    })
    assert row == {
        "platform": "bale",
        "chat_id": "4",
        "message_id": "9",
        "url": "https://a.test/x",
    }


def test_inbound_link_row_needs_a_message_id() -> None:
    assert (
        inbound_link_row({
            "direction": "inbound",
            "platform": "bale",
            "chat_id": "4",
            "message_id": None,
            "content": "https://a.test/x",
        })
        is None
    )
