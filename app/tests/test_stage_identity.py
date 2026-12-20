"""Stage identity salt: production unchanged, stage gets a throwaway USSO id."""

import pytest

from apps.accounts import clients
from server.config import Settings


@pytest.fixture
def salt(monkeypatch):
    def _set(value):
        monkeypatch.setattr(Settings, "stage_identity_salt", value)

    return _set


def test_production_identifier_unchanged(salt):
    salt("")
    assert clients._stage_identifier("telegram_id", "42") == "42"


def test_stage_salts_messenger_ids_only(salt):
    salt("7")
    assert clients._stage_identifier("telegram_id", "42") == "997042"
    assert clients._stage_identifier("bale_id", "42") == "997042"
    assert clients._stage_identifier("phone", "0912") == "0912"


def test_stage_salt_is_idempotent_and_changes_per_value(salt):
    salt("7")
    once = clients._stage_identifier("telegram_id", "42")
    assert clients._stage_identifier("telegram_id", once) == once
    salt("8")
    assert clients._stage_identifier("telegram_id", "42") == "998042"
