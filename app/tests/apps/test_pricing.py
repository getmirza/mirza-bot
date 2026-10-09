from apps.bots.common import keyboards as kb
from apps.bots.common.events import FileRef
from apps.bots.common.menu import resolve_menu_action
from apps.bots.common.pricing import estimate_coins, processing_estimate_line
from utils.i18n import button, text


def test_estimate_rounds_up_to_whole_coins() -> None:
    assert estimate_coins(minutes=5) == 6
    assert estimate_coins(pages=10) == 12
    assert estimate_coins(minutes=18) == 22
    assert estimate_coins() == 0


def test_processing_line_uses_duration_and_persian_digits() -> None:
    ref = FileRef("f", "a.ogg", metadata={"audio_duration_seconds": 18 * 60})
    line = processing_estimate_line(ref, "fa")
    assert line == "⏱ مدت فایل: ۱۸ دقیقه | 💳 برآورد هزینه: ۲۲ سکه"


def test_processing_line_english_and_partial_minute() -> None:
    ref = FileRef("f", "a.ogg", metadata={"audio_duration_seconds": 61})
    assert processing_estimate_line(ref, "en") == (
        "⏱ Duration: 2 min | 💳 Estimated cost: 3 coins"
    )


def test_processing_line_absent_without_duration() -> None:
    assert processing_estimate_line(None, "fa") is None
    assert processing_estimate_line(FileRef("f", "a.pdf"), "fa") is None
    bad = FileRef("f", "a.ogg", metadata={"audio_duration_seconds": True})
    assert processing_estimate_line(bad, "fa") is None
    zero = FileRef("f", "a.ogg", metadata={"audio_duration_seconds": 0})
    assert processing_estimate_line(zero, "fa") is None


def test_pricing_menu_actions_and_button() -> None:
    assert resolve_menu_action("/pricing") == "pricing"
    assert resolve_menu_action("تعرفه و قیمت‌ها") == "pricing"
    assert resolve_menu_action(button("pricing")) == "pricing"
    labels = [b.label for row in kb.main_menu_keyboard().rows for b in row]
    assert button("pricing") in labels


def test_pricing_keyboard_opens_web_page() -> None:
    btn = kb.pricing_keyboard().rows[0][0]
    assert btn.url.endswith("/pricing")


def test_pricing_copy_states_rates() -> None:
    fa = text("messages.pricing", locale="fa")
    assert "۱٫۲ سکه برای هر دقیقه" in fa
    assert "۱٫۲ سکه برای هر صفحه" in fa
