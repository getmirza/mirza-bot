"""Failures stay visible, text files are read, purchases survive a USSO restart."""

from contextlib import asynccontextmanager

import httpx
import pytest

from apps.ai import delivery_ledger as ledger
from apps.bots.common.document_parsers import SUPPORTED_EXTENSIONS, parse_document
from apps.bots.common.document_parsers.errors import DocumentParseError
from apps.bots.common.models import TaskDelivery
from utils.clients import finance

SRT = "1\n00:00:01,000 --> 00:00:02,000\nسلام دنیا\n"


@pytest.mark.parametrize("ext", ["srt", "vtt", "txt", "log"])
def test_text_formats_are_read_not_ocred(ext):
    assert ext in SUPPORTED_EXTENSIONS
    assert parse_document(SRT.encode(), ext) == SRT


def test_text_encodings():
    assert parse_document(b"\xef\xbb\xbf" + SRT.encode(), "srt") == SRT
    assert parse_document(SRT.encode("utf-16"), "srt") == SRT
    legacy = SRT.replace("ی", "ي")  # old Windows files use Arabic yeh
    assert parse_document(legacy.encode("cp1256"), "srt") == legacy


def test_undecodable_or_empty_text_is_an_error():
    with pytest.raises(DocumentParseError):
        parse_document(b"\xff\x01\x81\x02 binary", "txt")  # not UTF-8, not text
    with pytest.raises(DocumentParseError):
        parse_document("plain latin \xe9t\xe9".encode("latin-1"), "txt")
    with pytest.raises(DocumentParseError):
        parse_document(b"   \n", "srt")


@pytest.fixture
async def clean(db):
    await TaskDelivery.delete_all()
    yield
    await TaskDelivery.delete_all()


async def test_failed_task_is_marked_failed_even_if_notice_delivered(clean):
    await ledger.register("t-empty", "ocr", "owner", {"chat_id": 1})
    await ledger.note_failed("t-empty", "processing_error:completed_without_result")
    row = await ledger.get("t-empty")
    assert row["outcome"] == "failed"
    assert row["failure_reason"] == "processing_error:completed_without_result"


class _Shop:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = 0

    @asynccontextmanager
    async def client(self, *_args):
        shop = self

        class C:
            async def post(self, *_a, **_k):
                shop.calls += 1
                answer = shop.answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                request = httpx.Request("POST", "http://shop/baskets/items/purchase")
                return httpx.Response(answer[0], json=answer[1], request=request)

        yield C()


@pytest.fixture
def shop(monkeypatch):
    def install(*answers):
        fake = _Shop(answers)
        monkeypatch.setattr(finance, "service_client", fake.client)
        monkeypatch.setattr(finance, "PURCHASE_RETRY_DELAYS", (0, 0, 0))
        return fake

    return install


async def test_purchase_survives_sign_in_restart(shop):
    fake = shop(
        (401, {}), httpx.ConnectError("down"), (502, {}), (200, {"redirect_url": "u"})
    )
    assert await finance.ShopClient.purchase("p", "u1", "cb") == "u"
    assert fake.calls == 4


async def test_purchase_gives_up_after_last_try(shop):
    fake = shop((401, {}), (401, {}), (401, {}), (401, {}))
    with pytest.raises(httpx.HTTPStatusError):
        await finance.ShopClient.purchase("p", "u1", "cb")
    assert fake.calls == 4


async def test_purchase_does_not_retry_a_real_rejection(shop):
    fake = shop((400, {"detail": "bad product"}))
    with pytest.raises(httpx.HTTPStatusError):
        await finance.ShopClient.purchase("p", "u1", "cb")
    assert fake.calls == 1
