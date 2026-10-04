from utils.i18n import text


def test_postpaid_balance_formats_all_quota_values() -> None:
    message = text(
        "messages.balance_postpaid",
        locale="fa",
        leftover="0",
        headroom="1377.45",
        debt="3.55",
        unit="سکه",
    )

    for amount in ("0", "1377.45", "3.55"):
        assert amount in message
    assert "سکه" in message
