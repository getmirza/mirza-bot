"""A test bot answers only the listed people; production answers everyone."""

from types import SimpleNamespace

import pytest

from apps.bots.runtime import handlers
from server.config import Settings


@pytest.mark.parametrize(
    ("only", "sender", "expected"),
    [
        ("", 5, True),
        ("", None, True),
        ("5, 6", 5, True),
        ("5,6", 7, False),
        ("5,6", None, False),
    ],
)
def test_answers(
    monkeypatch: pytest.MonkeyPatch, only: str, sender: int | None, expected: bool
) -> None:
    monkeypatch.setattr(Settings, "only_messenger_ids", only)
    event = SimpleNamespace(sender=SimpleNamespace(id=sender) if sender else None)
    assert handlers._answers(event) is expected
