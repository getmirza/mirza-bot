"""Rich only when needed, and the user's message shape setting."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from apps.bots.common import delivery, settings
from apps.bots.common import keyboards as kb


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        ("# خلاصه: عنوان\n\nیک پاراگراف **کوتاه**.\n\n- الف\n- ب", None),
        ("| الف | ب |\n|---|---|\n| ۱ | ۲ |", "table"),
        ("| a |\n|---|\n| 1 |", "table"),
        ("متن\n\n$$\nx^2\n$$", "formula"),
        ("- [ ] کار اول\n- [x] کار دوم", "task_list"),
        ("<details><summary>x</summary>y</details>", "details"),
        ("```\n| a | b |\n|---|---|\n```", None),
        ("متن\n\n---\n\nادامه", None),
        ("داریم $x_1 + y_1 = z^2$ پس", "formula"),
        ("```math\nx^2\n```", "formula"),
        ("> | a | b |\n> |---|---|", "table"),
        ("از $5 تا $10 و n=2 است", None),
        ("متغیر `$A_B$` در کد", None),
        ("a" * 4096, None),
        ("a" * 4097, "too_long"),
    ],
)
def test_rich_reason(result: str, reason: str | None) -> None:
    assert delivery.rich_reason(result) == reason


@pytest.mark.parametrize(
    ("mode", "result", "rich"),
    [
        ("auto", "کوتاه", False),
        ("auto", "a" * 5000, True),
        ("rich", "کوتاه", True),
        ("classic", "a" * 5000, False),
    ],
)
@pytest.mark.asyncio
async def test_user_choice_decides(mode: str, result: str, rich: bool) -> None:
    user = MagicMock(message_format=mode)
    with patch.object(settings, "get_bot_user", AsyncMock(return_value=user)):
        assert await delivery._wants_rich(9, result) is rich


@pytest.mark.asyncio
async def test_unreadable_preference_means_auto() -> None:
    broken = AsyncMock(side_effect=RuntimeError("db"))
    with patch.object(settings, "get_bot_user", broken):
        assert await delivery._wants_rich(9, "کوتاه") is False


def test_setting_is_offered_in_telegram_only() -> None:
    def callbacks(keyboard: kb.InlineKeyboard) -> list[str]:
        return [b.callback_data for row in keyboard.rows for b in row]

    assert "settings:format:menu" in callbacks(
        kb.settings_language_keyboard(message_format=True)
    )
    assert "settings:format:menu" not in callbacks(kb.settings_language_keyboard())
    marked = kb.settings_format_keyboard("auto").rows[0][0].label
    assert marked.startswith("✅ ")
