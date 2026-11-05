"""Result buttons never carry an internal address (BUTTON_URL_INVALID, 2026-10-31)."""

from apps.bots.common.keyboards import md_result_keyboard, public_media_link
from server.config import Settings

INTERNAL = "http://media:8000/api/media/v1/f/01a1910a-66a1-7f92-878e-674668bb82f6"


def _urls(keyboard) -> list[str]:
    return [b.url for row in keyboard.rows for b in row if getattr(b, "url", None)]


def test_internal_media_link_becomes_public(monkeypatch) -> None:
    # In production MEDIA_BASE_URL is internal too; only the viewer is public.
    monkeypatch.setattr(Settings, "media_base_url", "http://media:8000/api/media/v1")
    monkeypatch.setattr(Settings, "viewer_base_url", "https://getmirza.ir/view")
    link = public_media_link(INTERNAL)
    assert link == (
        "https://getmirza.ir/api/media/v1/f/01a1910a-66a1-7f92-878e-674668bb82f6"
    )


def test_public_link_is_kept() -> None:
    url = "https://getmirza.ir/api/media/v1/f/abc/file.docx"
    assert public_media_link(url) == url


def test_unusable_links_are_dropped() -> None:
    assert public_media_link(None) is None
    assert public_media_link("http://media:8000/health") is None


def test_ocr_keyboard_has_no_internal_url() -> None:
    urls = _urls(md_result_keyboard("document", docx_url=INTERNAL))
    assert urls and all(u.startswith("https://") for u in urls)
