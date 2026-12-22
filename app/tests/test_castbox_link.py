"""A Castbox episode link must be transcribed from its audio, never read as a page."""

import httpx
import pytest

from apps.bots.common import media_flow
from apps.bots.common.events import MessageEvent
from apps.bots.common.link_router import castbox_episode_id
from apps.bots.common.source_line import origin_url_for

AUDIO = "https://sphinx.acast.com/p/open/s/1/e/2/media.mp3"


@pytest.mark.parametrize(
    "url",
    [
        "https://castbox.fm/vb/1025644030",
        "https://castbox.fm/episode/title-id1267619-id1025644030?country=us",
    ],
)
def test_episode_links_are_recognised(url):
    assert castbox_episode_id(url) == "1025644030"


@pytest.mark.parametrize(
    "url",
    ["https://castbox.fm/channel/id1267619", "https://example.com/vb/1025644030"],
)
def test_other_links_are_left_alone(url):
    assert castbox_episode_id(url) is None


def test_the_episode_page_stays_the_shown_source():
    url = "https://castbox.fm/vb/1025644030"
    assert origin_url_for(url) == url


async def _submit(monkeypatch, response, link="https://castbox.fm/vb/1025644030"):
    calls = []

    async def fake_get(self, url, **kwargs):
        return response

    async def fake_transcribe(url, user_id, meta, workspace_id=None):
        calls.append((url, dict(meta)))
        return None

    async def fail_webpage(*args, **kwargs):
        raise AssertionError("a podcast episode must not be read as a webpage")

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(media_flow, "submit_transcribe_url", fake_transcribe)
    monkeypatch.setattr(media_flow, "submit_webpage", fail_webpage)
    event = MessageEvent(
        platform="telegram", chat_id=1, message_id=2, text="", chat_type="private"
    )
    await media_flow.submit_url(
        event=event,
        bot_name="bot",
        url=link,
        response_message_id=3,
        user_id="u",
    )
    return calls


def _response(status, **kwargs):
    request = httpx.Request("GET", "https://everest.castbox.fm/data/episode/v4")
    return httpx.Response(status, request=request, **kwargs)


async def test_the_audio_of_the_episode_is_transcribed(monkeypatch):
    data = {"data": {"url": AUDIO, "title": "Book"}}
    calls = await _submit(monkeypatch, _response(200, json=data))
    assert [url for url, _ in calls] == [AUDIO]
    assert calls[0][1]["origin_url"] == "https://castbox.fm/vb/1025644030"


async def test_unresolved_episode_fails_loudly(monkeypatch):
    assert await _submit(monkeypatch, _response(403)) == []


async def test_audio_without_extension_is_still_transcribed(monkeypatch):
    url = "http://cdn.example.com/enclosure/123"
    calls = await _submit(monkeypatch, _response(200, json={"data": {"url": url}}))
    assert [called for called, _ in calls] == [url]


async def test_unknown_castbox_link_is_not_read_as_a_page(monkeypatch):
    link = "https://castbox.fm/x/abc"
    assert await _submit(monkeypatch, _response(200, json={}), link) == []
