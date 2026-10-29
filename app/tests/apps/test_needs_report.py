"""The daily report says what users lived through, not only how it ended."""

from collections import Counter
from datetime import UTC, datetime

from apps.ai import needs_report as nr


def _req(**kw):
    base = {"platform": "telegram", "chat_id": "5", "message_id": "1",
            "content_type": "text", "state": "met", "answer_seconds": 20}  # fmt: skip
    return base | kw


def _facts(requests, **kw):
    return nr.Facts(
        hours=24, requests=requests, feedback=kw.pop("feedback", []),
        active_users=kw.pop("active_users", 3), now=datetime(2026, 10, 29, 6, 0, tzinfo=UTC),
        **kw,
    )  # fmt: skip


def test_green_day_is_short():
    body = nr.compose(_facts([_req(), _req(message_id="2", answer_seconds=40)]))
    assert body.splitlines()[1] == "🟢 همه به‌موقع جواب گرفتند"
    assert "⏱ زمان رسیدن جواب: معمولاً 30 ثانیه · کندترین 40 ثانیه" in body
    assert "✅ به‌موقع: 2 از 2" in body
    assert "⚠️" not in body and "اسپم" not in body and "🧾" not in body


def test_late_answer_after_errors_is_not_just_solved():
    pdf = _req(platform="bale", chat_id="2029068767", message_id="2026",
               content_type="document", preview="راهنما.pdf",
               answer_seconds=2 * 3600 + 40 * 60, saw_error=False, delay_notice=True)  # fmt: skip
    pptx = _req(platform="bale", chat_id="77", message_id="9", username="sara",
                content_type="document", preview="slides.pptx", answer_seconds=390)  # fmt: skip
    text = _req(chat_id="88", message_id="3", answer_seconds=200)
    facts = _facts(
        [pdf, pptx, text, _req(message_id="4")],
        admin_chats={"2029068767"},
        trace_codes={nr.request_key(pdf): "e5e9bc8b"},
        tasks_total=40, tasks_failed=Counter({"processing_error:completed_without_result": 2}),
        tasks_resubmitted=1, purchase_links=2, purchase_errors=1,
        support_waiting=[{"number": 3, "waiting_seconds": 13 * 3600}],
    )  # fmt: skip
    body = nr.compose(facts)
    assert "🟡 همه جواب گرفتند، ولی بعضی‌ها اذیت شدند" in body
    assert "(شامل 1 تست ادمین)" in body
    # Slowest first; admin is named as such; the code opens the request file.
    assert (
        "• دیر جواب گرفت — 2 ساعت و 40 دقیقه — بله ادمین — document .pdf — /trace e5e9bc8b"
        in body
    )
    assert "دیر جواب گرفت — 3 دقیقه — تلگرام 88" in body  # text over 2 minutes
    assert "@sara" not in body  # 6.5 minutes is fine for a file
    assert "✅ به‌موقع: 2 از 4" in body
    assert "2 ناموفق (نتیجه‌ی خالی ×2)" in body
    assert "1 گم شد و دوباره فرستاده شد" in body
    assert "💳 خرید: 2 لینک پرداخت ساخته شد · 1 بار خرید خطا داد" in body
    assert (
        "💬 پشتیبانی: 1 پرونده منتظر جواب تو (قدیمی‌ترین 13 ساعت و 0 دقیقه) — /cases"
        in body
    )


def test_unanswered_user_is_red_and_first():
    stuck = _req(chat_id="9", message_id="7", state="unmet_stuck",
                 answer_seconds=None, age_seconds=1800, content_type="voice")  # fmt: skip
    body = nr.compose(_facts([_req(answer_seconds=900), stuck]))
    assert body.splitlines()[1] == "🔴 کاربر بی‌جواب داریم"
    problems = [line for line in body.splitlines() if line.startswith("• ")]
    assert problems[0].startswith("• هنوز منتظر است — 30 دقیقه — تلگرام 9 — voice")


def test_admin_tests_are_not_user_feedback():
    feedback = [{"chat_id": "2029068767", "preview": "تست پشتیبانی"},
                {"chat_id": "12", "username": "ali", "preview": "باگ داره"}]  # fmt: skip
    body = nr.compose(_facts([_req()], feedback=feedback, admin_chats={"2029068767"}))
    assert "🗣 حرف کاربرها (1):" in body and "@ali: باگ داره" in body
    assert "تست پشتیبانی" not in body


def test_file_receipt_is_not_the_answer():
    from apps.ai.user_needs_assurance import is_satisfying_reply

    for receipt in ("درخواست دریافت شد؛ در حال دریافت فایل هستم.",
                    "دارم فایلت رو دریافت می‌کنم.", "Request received; receiving the file."):  # fmt: skip
        assert not is_satisfying_reply(content=receipt, content_type="text")
    assert nr._duration(0) == "کمتر از ۱ ثانیه"


def test_quiet_day():
    assert nr.compose(_facts([], active_users=0)).splitlines()[1] == "⚪️ درخواستی نبود"


async def test_report_once_per_tehran_day(monkeypatch):
    from apps.ai import user_needs_assurance as una

    claimed = set()

    async def claim(key, _ttl):
        if key in claimed:
            return False
        claimed.add(key)
        return True

    monkeypatch.setattr(una, "_claim", claim)
    monkeypatch.setenv("NEEDS_REPORT_HOUR", "9")
    early = datetime(2026, 10, 29, 5, 0, tzinfo=UTC)  # 08:30 Tehran
    due = datetime(2026, 10, 29, 6, 0, tzinfo=UTC)  # 09:30 Tehran
    assert not await una._report_due(early)
    assert await una._report_due(due)
    assert not await una._report_due(due)  # once a day, across restarts
    assert await una._report_due(datetime(2026, 10, 30, 6, 0, tzinfo=UTC))
