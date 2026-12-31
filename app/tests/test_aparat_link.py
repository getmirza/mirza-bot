"""An Aparat link is transcribed from its video, not read as a web page."""

import httpx
import pytest

from apps.bots.common import media_flow
from apps.bots.common.events import MessageEvent
from apps.bots.common.link_router import aparat_video_id
from apps.bots.common.source_line import origin_url_for, source_line

LINK = "https://www.aparat.com/v/wP8On"
SMALL = "https://a.asset.aparat.com/aparat-video/x-144p.mp4?wmsAuthSign=abc"
LARGE = "https://a.asset.aparat.com/aparat-video/x-720p.mp4?wmsAuthSign=abc"


@pytest.mark.parametrize(
    "url",
    [
        LINK,
        "http://aparat.com/v/wP8On/",
        "https://m.aparat.com/v/wP8On?playlist=123",
        "https://www.aparat.com/v/wP8On/%D8%AA%DB%8C%D9%85",
        "https://www.aparat.com/v/wP8On؟",
        "https://www.aparat.com/v/wP8Onرو",
        "https://www.aparat.com/video/video/embed/videohash/wP8On/vt/frame",
    ],
)
def test_video_links_are_recognised(url):
    assert aparat_video_id(url) == "wP8On"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.aparat.com/zoomit",
        "https://www.aparat.com/playlist/123",
        "https://example.com/v/wP8On",
        "https://aparat.com.example.com/v/wP8On",
    ],
)
def test_other_links_are_left_alone(url):
    assert aparat_video_id(url) is None


def test_the_video_page_is_the_shown_source():
    assert origin_url_for(LINK) == "https://aparat.com/v/wP8On"
    assert "aparat.com/v/wP8On" in source_line(
        "video", url=LINK, duration_seconds=None, locale="fa"
    )


def _video(*links, **attributes):
    files = [{"profile": p, "urls": [u]} for p, u in links]
    return {"data": {"attributes": {"file_link_all": files, **attributes}}}


async def _submit(monkeypatch, answers, link=LINK):
    calls, asked = [], []

    async def fake_get(self, url, **kwargs):
        asked.append(url)
        status, body = answers[url.rsplit("/", 1)[-1]]
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))

    async def fake_transcribe(url, user_id, meta, workspace_id=None):
        calls.append((url, dict(meta)))

    async def fail_webpage(*args, **kwargs):
        raise AssertionError("a video must not be read as a webpage")

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(media_flow, "submit_transcribe_url", fake_transcribe)
    monkeypatch.setattr(media_flow, "submit_webpage", fail_webpage)
    task = await media_flow.submit_url(
        event=MessageEvent(
            platform="bale", chat_id=1, message_id=2, text="", chat_type="private"
        ),
        bot_name="bot",
        url=link,
        response_message_id=3,
        user_id="u",
    )
    assert task is None
    return calls


async def test_the_smallest_file_is_transcribed(monkeypatch):
    body = _video(("720p", LARGE), ("144p", SMALL))
    calls = await _submit(monkeypatch, {"wP8On": (200, body)})
    assert [url for url, _ in calls] == [SMALL]
    assert calls[0][1]["origin_url"] == "https://aparat.com/v/wP8On"
    assert calls[0][1]["source_type"] == "aparat_video"


async def test_a_video_with_one_unnamed_file(monkeypatch):
    body = _video((None, LARGE))
    calls = await _submit(monkeypatch, {"wP8On": (200, body)})
    assert [url for url, _ in calls] == [LARGE]


async def test_a_moved_video_is_followed_once(monkeypatch):
    answers = {
        "wP8On": (410, {"data": [], "meta": {"status": 410, "redirectUid": "new1"}}),
        "new1": (200, _video(("144p", SMALL))),
    }
    assert [url for url, _ in await _submit(monkeypatch, answers)] == [SMALL]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (404, {"data": [], "meta": {"status": 404}}),
        (410, {"data": [], "meta": {"status": 410, "redirectUid": "wP8On"}}),
        (503, {}),
        (200, {"data": {"attributes": {"file_link_all": []}}}),
        (200, []),
    ],
)
async def test_an_unavailable_video_fails_loudly(monkeypatch, status, body):
    assert await _submit(monkeypatch, {"wP8On": (status, body)}) == []


async def test_a_later_replay_asks_for_a_fresh_link(monkeypatch):
    """Paid after the signed link expired: the old one would only fail again."""
    from apps.ai import replay

    submitted = []

    async def fresh(video_id):
        return SMALL if video_id == "wP8On" else None

    async def submit(url, *args, **kwargs):
        submitted.append(url)
        return "task"

    monkeypatch.setattr(media_flow, "aparat_video_url", fresh)
    monkeypatch.setattr(media_flow, "submit_transcribe_url", submit)
    meta = {"source_type": "aparat_video", "origin_url": "https://aparat.com/v/wP8On"}
    task = {"user_id": "u", "file_url": LARGE}
    assert await replay._submit("transcribe", task, meta) == "task"
    assert submitted == [SMALL]


def test_a_finished_video_is_shown_as_a_video():
    from apps.bots.common.keyboard_guard import resolve_delivered_origin

    meta = {"source_type": "aparat_video", "content_type": "url"}
    assert resolve_delivered_origin("voice", meta, {}) == ("video", "aparat_video")
