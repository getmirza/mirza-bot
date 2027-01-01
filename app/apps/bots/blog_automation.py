from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path
from typing import NamedTuple, Protocol
from zoneinfo import ZoneInfo

import httpx
import sentry_sdk

from apps.ai.clients import CompletionClient, InsufficientCreditsError
from apps.bots.blog_image_prompt import BlogImageError, generate_and_store_blog_image
from apps.bots.blog_quality import article_quality_issues
from apps.bots.common import keyboards as kb
from apps.bots.common.events import CallbackEvent, MessageEvent
from apps.bots.common.handler_context import BotRuntimeContext
from server.config import Settings
from utils.work_scope import work_scope

logger = logging.getLogger(__name__)
TEHRAN = ZoneInfo("Asia/Tehran")
STATE_PATH = Path("sessions/blog_automation.json")
FALLBACK_IMAGE_URL = "https://getmirza.ir/blog/images/blog/persian-stt.png"
DAILY_RUN_HOUR = 8
DAILY_RUN_HISTORY = 30
# Waits before each same-day retry, long enough for a server boot or a short outage.
DAILY_RETRY_DELAYS = (600, 1800, 3600)


class PublishedArticle(NamedTuple):
    """A published article URL and, if the static image was used, why."""

    url: str
    # Short image failure cause, e.g. "generate:402"; None for a generated image.
    image_error: str | None = None

    @property
    def image_fallback(self) -> bool:
        """True when the article went out with the static image."""
        return self.image_error is not None


def _now() -> datetime:
    return datetime.now(TEHRAN)


def _log_grouped(
    level: int, fingerprint: str, msg: str, *args: object, exc_info: bool = False
) -> None:
    """Log under one Sentry fingerprint so dated or detailed messages group."""
    with sentry_sdk.new_scope() as scope:
        scope.fingerprint = [fingerprint]
        logger.log(level, msg, *args, exc_info=exc_info, stacklevel=2)


class _BlogRenderer(Protocol):
    async def send_text(self, chat_id: int | str, text_value: str) -> object | None: ...

    async def edit_message(
        self,
        chat_id: int | str,
        message_id: int | str,
        text: str | None = None,
        inline_keyboard: kb.InlineKeyboard | None = None,
    ) -> None: ...

    async def send_inline_text(
        self,
        chat_id: int | str,
        text_value: str,
        inline_keyboard: kb.InlineKeyboard,
        reply_to: int | str | None = None,
    ) -> object | None: ...


class MissingEditorialPlanError(LookupError):
    """Raised when the daily article date has no approved editorial plan."""


EDITORIAL_CALENDAR: dict[str, dict[str, str]] = {
    "2026-09-21": {
        "title": "از روی داده‌ی واقعی انتخاب کن: دقیق‌ترین مدل فارسی یا سریع‌ترین؟",
        "deliverable": "گزارش آماری بنچمارک با فایل‌های صوتی، کد اجرا، CSV، جدول و نمودار",
        "audience": "توسعه‌دهنده‌ای که باید برای محصول فارسی یک سرویس transcription انتخاب کند",
    },
    "2026-09-22": {
        "title": "برای فایل فارسی کدام را انتخاب کنیم: OpenAI یا Whisper؟ یک تست قابل‌تکرار",
        "deliverable": "کد فایل، realtime و diarization با خروجی واقعی",
        "audience": "توسعه‌دهنده‌ای که می‌خواهد اولین pipeline صوتی فارسی را اجرا کند",
    },
    "2026-09-23": {
        "title": "WER و CER دقیقاً چه چیزی را در خروجی فارسی اندازه می‌گیرند؟",
        "deliverable": "تعریف ساده، evaluator و نمونه خطاهای عدد و نام خاص",
        "audience": "خواننده‌ای که می‌خواهد کیفیت مدل‌ها را منصفانه مقایسه کند",
    },
    "2026-09-24": {
        "title": "اگر realtime فارسی می‌خواهی، Speechmatics را با این کد اجرا کن",
        "deliverable": "کد Batch و Realtime و توضیح partial، final و latency",
        "audience": "تیمی که به متن زنده برای تماس یا جلسه نیاز دارد",
    },
    "2026-09-25": {
        "title": "متن زنده‌ی Soniox را بدون پرش بساز: از chunk تا final",
        "deliverable": "کد streaming، endpointing و خروجی قابل بازتولید",
        "audience": "توسعه‌دهنده‌ای که پایداری transcript زنده برایش مهم است",
    },
    "2026-09-26": {
        "title": "برای مصاحبه‌ی فارسی ElevenLabs چقدر خوب و چقدر گران است؟",
        "deliverable": "کد فایل، speaker labels، timestamp و تحلیل هزینه",
        "audience": "تیمی که مصاحبه و پادکست فارسی را پردازش می‌کند",
    },
    "2026-09-27": {
        "title": "از این نتایج چه تصمیمی برای محصول بگیریم؟",
        "deliverable": "تحلیل مستقل، بازخورد جامعه و لینک‌دهی به مقاله‌های مرتبط",
        "audience": "سازنده‌ای که باید بین کیفیت، سرعت، هزینه و self-host تصمیم بگیرد",
    },
    "2026-10-05": {
        "pillar": "STT quality",
        "title": "مدل تبدیل گفتار به متن فارسیِ خوب را چطور بشناسیم؟",
        "deliverable": "چارچوب ارزیابی با WER/CER، نرخ پاسخ موفق، تأخیر و هزینه؛ اجرای نمونه روی بنچمارک فارسی Mirza",
        "audience": "تیمی که می‌خواهد برای محصول فارسی سرویس یا مدل STT انتخاب کند",
    },
    "2026-10-06": {
        "pillar": "STT comparison",
        "title": "مقایسهٔ ابزارهای STT فارسی با یک آزمون منصفانه",
        "deliverable": "جدول نتایج مدل‌ها روی ورودی‌های ثابت، تفکیک‌شده بر اساس نوع صدا و خطا",
        "audience": "توسعه‌دهنده‌ای که بین چند سرویس تبدیل گفتار به متن تصمیم می‌گیرد",
    },
    "2026-10-07": {
        "pillar": "STT self-host",
        "title": "راه‌اندازی Whisper فارسی روی سرور خودتان؛ از فایل صوتی تا متن",
        "deliverable": "دستور نصب و کد قابل اجرا، نیازمندی‌های سخت‌افزاری و سنجش زمان اجرا",
        "audience": "تیمی که می‌خواهد صدای فارسی را بدون ارسال به سرویس بیرونی پردازش کند",
    },
    "2026-10-08": {
        "pillar": "STT fine-tuning",
        "title": "چه زمانی فاین‌تیون STT فارسی ارزش دارد؟ یک مسیر عملی از داده تا ارزیابی",
        "deliverable": "آماده‌سازی داده و تقسیم train/validation/test، اجرای نمونهٔ آموزشی و مقایسه با baseline",
        "audience": "تیمی با دادهٔ گفتار تخصصی که خطاهای مدل عمومی را اندازه گرفته است",
    },
    "2026-10-09": {
        "pillar": "TTS quality",
        "title": "صدای فارسیِ خوب برای TTS یعنی چه و چطور آن را بسنجیم؟",
        "deliverable": "چک‌لیست وضوح، تلفظ، مکث، طبیعی‌بودن و پایداری به‌همراه آزمون شنیداری",
        "audience": "سازندهٔ محصولی که باید صدای مصنوعی فارسی را برای کاربران ارزیابی کند",
    },
    "2026-10-10": {
        "pillar": "TTS comparison",
        "title": "مقایسهٔ ابزارهای TTS فارسی: کیفیت صدا را کنار هزینه و تأخیر ببینیم",
        "deliverable": "پروتکل نمونه‌متن ثابت، ثبت تنظیمات و مقایسهٔ خروجی و محدودیت ابزارها",
        "audience": "تیمی که برای تولید صدای فارسی میان چند API یا مدل انتخاب می‌کند",
    },
    "2026-10-11": {
        "pillar": "TTS self-host",
        "title": "اجرای TTS فارسی به‌صورت self-host؛ از مدل آماده تا فایل صوتی",
        "deliverable": "نمونهٔ اجرا، وابستگی‌ها، مصرف منابع و روش بررسی مجوز مدل",
        "audience": "توسعه‌دهنده‌ای که به کنترل داده و هزینهٔ قابل پیش‌بینی نیاز دارد",
    },
    "2026-10-12": {
        "pillar": "TTS fine-tuning",
        "title": "آموزش یا فاین‌تیون TTS فارسی: دادهٔ صوتی خوب چه ویژگی‌هایی دارد؟",
        "deliverable": "طرح ضبط و پاک‌سازی داده، معیارهای کیفیت، splitها و آزمایش baseline قبل از آموزش",
        "audience": "تیمی که به صدای فارسیِ دامنه یا گویندهٔ مشخص نیاز دارد",
    },
    "2026-10-13": {
        "pillar": "OCR quality",
        "title": "OCR فارسیِ خوب را چطور بسنجیم؟ از دقت حروف تا جدول و چیدمان صفحه",
        "deliverable": "پروتکل ارزیابی متن فارسی، عددها، ترتیب خواندن و تشخیص ناحیه روی نمونه‌های ثابت",
        "audience": "تیمی که سند فارسی را به متن یا دادهٔ قابل جست‌وجو تبدیل می‌کند",
    },
    "2026-10-14": {
        "pillar": "OCR comparison",
        "title": "مقایسهٔ ابزارهای OCR برای سند فارسی با داده و معیار یکسان",
        "deliverable": "مقایسهٔ نرخ خطا، پشتیبانی از صفحه‌آرایی، سرعت، هزینه و موارد شکست",
        "audience": "توسعه‌دهنده‌ای که باید سرویس OCR فارسی را برای محصول انتخاب کند",
    },
    "2026-10-15": {
        "pillar": "OCR self-host",
        "title": "راه‌اندازی OCR فارسی روی زیرساخت خودتان؛ یک نمونهٔ قابل اجرا",
        "deliverable": "پردازش تصویر تا متن، آماده‌سازی تصویر، اجرای نمونه و ثبت محدودیت‌ها",
        "audience": "تیمی که اسناد حساس را داخل زیرساخت خودش پردازش می‌کند",
    },
    "2026-10-16": {
        "pillar": "OCR fine-tuning",
        "title": "فاین‌تیون OCR فارسی برای سندهای تخصصی؛ از برچسب‌گذاری تا آزمون نهایی",
        "deliverable": "ساخت مجموعهٔ برچسب‌خورده، جداسازی داده، خط مبنا و ارزیابی روی سندهای دیده‌نشده",
        "audience": "تیمی که OCR آماده روی قالب یا واژگان خاص اسنادش خطای تکراری دارد",
    },
    "2026-10-19": {
        "pillar": "LLM reliability",
        "title": "وقتی مدل می‌گوید احراز هویت لازم است، درخواست کاربر را چطور نجات بدهیم؟",
        "deliverable": "نمونهٔ ثبت خطای ارائه‌دهنده، تغییر مسیر امن به مدل جایگزین و حفظ خطای نهایی در صورت شکست همهٔ مسیرها",
        "audience": "توسعه‌دهنده‌ای که سرویس مدل زبانی را به محصول متصل می‌کند",
    },
    "2026-10-20": {
        "pillar": "LLM reliability",
        "title": "برای خطای ۴۰۰، ۴۰۲ و ۴۲۹ مدل زبانی چه واکنشی نشان بدهیم؟",
        "deliverable": "جدول تصمیم برای خطای درخواست، اعتبار، محدودیت نرخ و انتخاب retry یا fallback",
        "audience": "تیمی که می‌خواهد خطای موقت را از تنظیم اشتباه جدا کند",
    },
    "2026-10-21": {
        "pillar": "audio formats",
        "title": "فایل صوتی با PCM خام چه فرقی دارد و هر API کدام را می‌خواهد؟",
        "deliverable": "نمونهٔ تبدیل WAV به PCM با نرخ نمونه‌برداری، کانال و encoding مشخص",
        "audience": "توسعه‌دهنده‌ای که صدای زنده را به سرویس تشخیص گفتار می‌فرستد",
    },
    "2026-10-22": {
        "pillar": "realtime STT",
        "title": "از WebSocket تا متن نهایی: مسیر گفتار زنده را مرحله‌به‌مرحله ببینیم",
        "deliverable": "نمودار چرخهٔ اتصال، فریم صوتی، پاسخ موقت، پایان گفتار و بستن نشست",
        "audience": "تیمی که زیرساخت تبدیل گفتار زنده می‌سازد",
    },
    "2026-10-23": {
        "pillar": "realtime STT",
        "title": "برای قطع اتصال در تشخیص گفتار زنده، retry امن چه ویژگی‌هایی دارد؟",
        "deliverable": "نمونهٔ backoff، محدودیت تلاش و جلوگیری از دوبرابر کردن متن یا هزینه",
        "audience": "مهندسی که خطاهای گذرای اتصال را در سرویس صوتی مدیریت می‌کند",
    },
    "2026-10-24": {
        "pillar": "audio operations",
        "title": "اگر طول فایل صوتی را نمی‌دانیم، زمان انتظار را چطور صادقانه نشان دهیم؟",
        "deliverable": "نمونهٔ وضعیت نامشخص برای مدت پردازش، بدون نمایش عدد حدسی به کاربر",
        "audience": "سازندهٔ رابط کاربری بارگذاری و رونویسی فایل",
    },
    "2026-10-25": {
        "pillar": "audio operations",
        "title": "وضعیت‌های یک کار رونویسی را طوری طراحی کنیم که گیرکردن پنهان نماند",
        "deliverable": "ماشین حالت صف، اجرا، موفقیت، خطا و تلاش دوباره با مثال API",
        "audience": "تیمی که کارهای صوتی طولانی را به‌صورت پس‌زمینه اجرا می‌کند",
    },
    "2026-10-26": {
        "pillar": "transcription quality",
        "title": "نام، عدد و واژهٔ انگلیسی در متن فارسی را جداگانه ارزیابی کنیم",
        "deliverable": "مجموعهٔ نمونه و گزارش خطا بر اساس نوع واژه، نه فقط یک امتیاز کلی",
        "audience": "تیمی که خروجی رونویسی فارسی را برای استفادهٔ واقعی می‌سنجد",
    },
    "2026-10-27": {
        "pillar": "transcription quality",
        "title": "گوینده‌ها را در متن مصاحبه چطور با timestamp قابل‌بررسی نگه داریم؟",
        "deliverable": "ساختار خروجی با شناسهٔ گوینده، بازهٔ زمانی و نمونهٔ نمایش متن",
        "audience": "سازندهٔ ابزار جست‌وجو و بازبینی مصاحبه یا جلسه",
    },
    "2026-10-28": {
        "pillar": "transcription UX",
        "title": "ویرایش transcript را از رونویسی اولیه قابل‌تشخیص کنیم",
        "deliverable": "نمونهٔ نگه‌داری متن خام، متن ویرایش‌شده و تاریخچهٔ تغییر",
        "audience": "تیمی که متن گفتار را برای جست‌وجو یا انتشار آماده می‌کند",
    },
    "2026-10-29": {
        "pillar": "transcription UX",
        "title": "رونویسی فارسی را با عدد و نام درست برای جست‌وجو آماده کنیم",
        "deliverable": "مقایسهٔ نگه‌داری متن نمایشی و نسخهٔ نرمال‌شده برای جست‌وجو",
        "audience": "توسعه‌دهنده‌ای که transcript فارسی را نمایه‌سازی می‌کند",
    },
    "2026-10-30": {
        "pillar": "summarization reliability",
        "title": "خلاصهٔ ناموفق را با متن خام اشتباه نگیریم",
        "deliverable": "نمونهٔ قرارداد خروجی که خطای خلاصه‌سازی را از رونویسی موفق جدا می‌کند",
        "audience": "تیمی که روی transcript یا سند، خلاصهٔ خودکار می‌سازد",
    },
    "2026-10-31": {
        "pillar": "summarization quality",
        "title": "چطور خلاصه‌ای بنویسیم که عدد و قید مهم را حذف نکند؟",
        "deliverable": "چک‌لیست مقایسهٔ ادعا، عدد، عدم‌قطعیت و نتیجه با متن مبنا",
        "audience": "سازندهٔ محصول خلاصه‌سازی اسناد و جلسه‌ها",
    },
    "2026-11-01": {
        "pillar": "privacy",
        "title": "قبل از فرستادن صدای کاربر به API، مرز دادهٔ حساس را مشخص کنیم",
        "deliverable": "نقشهٔ داده از دریافت تا حذف، با پرسش‌های تصمیم‌گیری برای هر مرحله",
        "audience": "تیمی که صدای مشتری یا کارمند را پردازش می‌کند",
    },
    "2026-11-02": {
        "pillar": "privacy",
        "title": "متن و فایل صوتی را چه مدت نگه داریم و چه چیزی را حذف کنیم؟",
        "deliverable": "نمونهٔ سیاست نگه‌داری با وضعیت job، فایل موقت، transcript و حذف",
        "audience": "مهندسی محصولی که دادهٔ صوتی کاربران را ذخیره می‌کند",
    },
    "2026-11-03": {
        "pillar": "document ingestion",
        "title": "لولهٔ پردازش PDF فارسی را از فایل تا متن قابل‌جست‌وجو طراحی کنیم",
        "deliverable": "نمودار تشخیص متن، OCR، ترتیب خواندن و ثبت خطای صفحه",
        "audience": "تیمی که آرشیو PDF را برای جست‌وجو آماده می‌کند",
    },
    "2026-11-04": {
        "pillar": "document OCR",
        "title": "پیش‌پردازش تصویر اسکن‌شده کجا به OCR فارسی کمک می‌کند؟",
        "deliverable": "آزمون کنترل‌شدهٔ چرخش، برش و کنتراست روی نمونه‌های یکسان",
        "audience": "توسعه‌دهنده‌ای که کیفیت OCR سند اسکن‌شده را بهبود می‌دهد",
    },
    "2026-11-05": {
        "pillar": "document layout",
        "title": "ترتیب خواندن ستون‌ها را در صفحهٔ فارسی چطور بررسی کنیم؟",
        "deliverable": "نمونهٔ صفحهٔ چندستونه با مختصات ناحیه و متن مرتب‌شده",
        "audience": "تیمی که PDF روزنامه، گزارش یا کتاب را پردازش می‌کند",
    },
    "2026-11-06": {
        "pillar": "document layout",
        "title": "جدول فارسی در OCR: چه وقت متن استخراج‌شده دیگر کافی نیست؟",
        "deliverable": "نمونهٔ استخراج سطر و ستون و مقایسه با خروجی متن ساده",
        "audience": "سازندهٔ پردازش فاکتور، گزارش و فرم فارسی",
    },
    "2026-11-07": {
        "pillar": "document quality",
        "title": "دقت OCR فارسی را با عددها و شناسه‌ها جداگانه گزارش کنیم",
        "deliverable": "پروتکل ارزیابی متن، رقم، شناسه و جایگاه هر خطا",
        "audience": "تیمی که خروجی سند را برای تصمیم یا ورود داده مصرف می‌کند",
    },
    "2026-11-08": {
        "pillar": "document quality",
        "title": "برای آزمون OCR فارسی یک مجموعهٔ ارزیابی کوچک اما مفید بسازیم",
        "deliverable": "راهنمای انتخاب نمونه‌های متنوع و جدا نگه‌داشتن آزمون از دادهٔ آموزش",
        "audience": "توسعه‌دهنده‌ای که می‌خواهد تغییر OCR را قابل‌اندازه‌گیری کند",
    },
    "2026-11-09": {
        "pillar": "API design",
        "title": "API کار طولانی رونویسی چه اطلاعاتی باید برای پیگیری برگرداند؟",
        "deliverable": "نمونهٔ پاسخ شروع job، شناسه، وضعیت، زمان تقریبی و خطای قابل‌فهم",
        "audience": "تیمی که API پردازش صوت یا سند طراحی می‌کند",
    },
    "2026-11-10": {
        "pillar": "API reliability",
        "title": "در درخواست تکراری رونویسی، idempotency جلوی چه خطایی را می‌گیرد؟",
        "deliverable": "نمونهٔ کلید تکرار، پاسخ پایدار و تفاوت retry با کار تازه",
        "audience": "مهندسی که درخواست‌های موبایل و شبکهٔ ناپایدار را مدیریت می‌کند",
    },
    "2026-11-11": {
        "pillar": "API reliability",
        "title": "برای محدودیت نرخ API صوت، صف و پاسخ ۴۲۹ را هماهنگ کنیم",
        "deliverable": "نمونهٔ پاسخ retry-after، صف محدود و سیاست تلاش مجدد",
        "audience": "سازندهٔ سرویس پردازش فایل با بار متغیر",
    },
    "2026-11-12": {
        "pillar": "cost engineering",
        "title": "هزینهٔ هر دقیقهٔ صوت را با خطا و تلاش مجدد حساب کنیم",
        "deliverable": "دفترچهٔ محاسبهٔ ورودی، مدت، مسیر جایگزین و درخواست‌های تکراری",
        "audience": "مدیر فنی که هزینهٔ سرویس transcription را پیش‌بینی می‌کند",
    },
    "2026-11-13": {
        "pillar": "cost engineering",
        "title": "مدل ارزان‌تر را با هزینهٔ اصلاح خروجی مقایسه کنیم، نه فقط نرخ API",
        "deliverable": "مدل هزینهٔ کل شامل پردازش، بازبینی انسانی و خطای عملیاتی",
        "audience": "تیمی که میان کیفیت، زمان بازبینی و هزینه انتخاب می‌کند",
    },
    "2026-11-14": {
        "pillar": "observability",
        "title": "برای خطای پردازش صوت، چه چیزی را ثبت کنیم و چه چیزی را نه؟",
        "deliverable": "نمونهٔ structured log با شناسهٔ job، مدل و مرحله بدون ذخیرهٔ متن حساس",
        "audience": "مهندسی که خطای تولید را با رعایت حریم خصوصی عیب‌یابی می‌کند",
    },
    "2026-11-15": {
        "pillar": "observability",
        "title": "سه شاخص ساده برای فهمیدن صف رونویسی سالم است یا در حال انباشته‌شدن",
        "deliverable": "تعریف عمق صف، سن قدیمی‌ترین کار و نرخ اتمام همراه با مثال هشدار",
        "audience": "مسئول بهره‌برداری سرویس‌های پردازش پس‌زمینه",
    },
    "2026-11-16": {
        "pillar": "failure recovery",
        "title": "کار شکست‌خورده را دوباره اجرا کنیم بدون اینکه هزینه و نتیجه دوبرابر شود",
        "deliverable": "الگوی ثبت تلاش‌ها، شرط retry و بازیابی امن کار صوتی",
        "audience": "توسعه‌دهنده‌ای که workerهای قابل‌بازیابی می‌سازد",
    },
    "2026-11-17": {
        "pillar": "product decisions",
        "title": "از یک ماه خطای صوت و سند چه چیزی را باید در چرخهٔ بعدی بهتر کنیم؟",
        "deliverable": "قالب مرور ماهانه با خطاهای واقعی، اثر کاربر و آزمایش بعدی",
        "audience": "تیمی که کیفیت محصول هوش مصنوعی فارسی را پیوسته بهبود می‌دهد",
    },
    # MLOps series (owner request, 2026-11-16): serving many kinds of demand on
    # limited resources. Deliverables are runnable examples and measurements the
    # article itself produces, never numbers quoted without a source.
    "2026-11-18": {
        "pillar": "MLOps concurrency",
        "title": "چند درخواست را هم‌زمان به مدل بدهیم؟ سقف هم‌زمانی را اندازه بگیریم",
        "deliverable": "نمونهٔ semaphore و آزمون با هم‌زمانی‌های مختلف؛ نمودار توان عملیاتی و تأخیر",
        "audience": "تیمی که مدل صوتی یا زبانی را روی منابع محدود اجرا می‌کند",
    },
    "2026-11-19": {
        "pillar": "MLOps parallelism",
        "title": "فایل صوتی طولانی را برای پردازش موازی چطور تکه کنیم و درست به هم بچسبانیم؟",
        "deliverable": "نمونهٔ تقسیم با هم‌پوشانی، اجرای موازی تکه‌ها و ادغام متن با زمان‌بندی درست",
        "audience": "توسعه‌دهنده‌ای که زمان انتظار رونویسی فایل بلند را کم می‌کند",
    },
    "2026-11-20": {
        "pillar": "MLOps scheduling",
        "title": "کار تعاملی و کار دسته‌ای روی یک منبع: صف اولویت‌دار چطور طراحی شود؟",
        "deliverable": "نمونهٔ صف با دو اولویت، جلوگیری از گرسنگی کارهای کم‌اولویت و سنجش تأخیر هر دسته",
        "audience": "تیمی که کاربر زنده و پردازش پس‌زمینه را روی یک سرویس اجرا می‌کند",
    },
    "2026-11-21": {
        "pillar": "MLOps batching",
        "title": "دسته‌بندی درخواست‌ها برای مدل: چه زمانی تأخیر را فدای توان عملیاتی کنیم؟",
        "deliverable": "نمونهٔ dynamic batching با سقف اندازه و زمان انتظار؛ مقایسهٔ تأخیر و توان در چند تنظیم",
        "audience": "مهندسی که هزینهٔ هر درخواست مدل را کم می‌کند",
    },
    "2026-11-22": {
        "pillar": "MLOps overload",
        "title": "وقتی بار از ظرفیت بیشتر است: صف، رد درخواست یا کاهش کیفیت؟",
        "deliverable": "جدول تصمیم و نمونهٔ کنترل پذیرش با پاسخ ۴۲۹ و retry-after؛ آزمون بار اضافه",
        "audience": "مسئول سرویسی که زیر فشار ناگهانی باید پایدار بماند",
    },
    "2026-11-23": {
        "pillar": "MLOps fairness",
        "title": "یک کاربر پرمصرف نباید بقیه را کند کند: سهم‌بندی ظرفیت میان کاربران",
        "deliverable": "نمونهٔ سهمیه و صف عادلانه بین کاربران، با آزمون یک کاربر پرمصرف در کنار کاربران عادی",
        "audience": "تیمی که یک مدل مشترک را میان چند مشتری یا چند محصول تقسیم می‌کند",
    },
    "2026-11-24": {
        "pillar": "MLOps caching",
        "title": "نتیجهٔ مدل را کی می‌شود کش کرد؟ کلید درست کش برای OCR و رونویسی",
        "deliverable": "نمونهٔ کلید از هش محتوا، نسخهٔ مدل و تنظیمات؛ اندازه‌گیری نرخ اصابت و صرفه‌جویی",
        "audience": "توسعه‌دهنده‌ای که درخواست‌های تکراری را ارزان‌تر پاسخ می‌دهد",
    },
    "2026-11-25": {
        "pillar": "MLOps caching",
        "title": "کش کهنه نشود: ابطال کش با تغییر مدل، پرامپت و سیاست نگه‌داری داده",
        "deliverable": "نمونهٔ ابطال بر اساس نسخه، مدت اعتبار و حذف دادهٔ کاربر؛ آزمون خروجی کهنه",
        "audience": "تیمی که کش نتیجهٔ مدل را در تولید نگه‌داری می‌کند",
    },
    "2026-11-26": {
        "pillar": "MLOps LLM caching",
        "title": "کش پرامپت و کش معنایی برای مدل زبانی: سود و خطر هرکدام",
        "deliverable": "مقایسهٔ کش دقیق، کش پیشوند و کش معنایی با مثال خطای پاسخ اشتباه",
        "audience": "سازندهٔ محصول مدل زبانی که هزینهٔ درخواست‌های تکراری را کم می‌کند",
    },
    "2026-11-27": {
        "pillar": "MLOps memory",
        "title": "چند مدل روی یک سرور: بارگذاری، حافظهٔ محدود و حذف مدل کم‌مصرف",
        "deliverable": "نمونهٔ مدیر مدل با سقف حافظه و حذف LRU؛ اندازه‌گیری شروع سرد و گرم",
        "audience": "تیمی که چند مدل STT، OCR و زبانی را روی منابع مشترک اجرا می‌کند",
    },
    "2026-11-28": {
        "pillar": "MLOps routing",
        "title": "زیر فشار به مدل کوچک‌تر برویم؟ مسیریابی میان کیفیت، هزینه و تأخیر",
        "deliverable": "نمونهٔ قانون مسیریابی بر اساس طول صف و اهمیت درخواست، با سنجش افت کیفیت",
        "audience": "تیمی که چند مدل با کیفیت و هزینهٔ متفاوت در اختیار دارد",
    },
    "2026-11-29": {
        "pillar": "MLOps capacity",
        "title": "ظرفیت را از روی صف بسنجیم: چه زمانی سرور اضافه کنیم؟",
        "deliverable": "قاعدهٔ مقیاس‌دهی بر پایهٔ عمق صف و سن قدیمی‌ترین کار، با مثال هشدار",
        "audience": "مسئول بهره‌برداری که میان هزینهٔ سرور و تأخیر کاربر تصمیم می‌گیرد",
    },
    "2026-11-30": {
        "pillar": "MLOps load testing",
        "title": "آزمون بار واقع‌گرایانه برای سرویس مدل: از ترافیک واقعی تا گزارش p95",
        "deliverable": "نمونهٔ سناریوی بار با ترکیب درخواست‌های کوتاه و بلند و گزارش تأخیر صدک‌ها",
        "audience": "تیمی که پیش از انتشار می‌خواهد رفتار سرویس زیر بار را بداند",
    },
    "2026-12-01": {
        "pillar": "MLOps review",
        "title": "از دو هفته MLOps چه الگویی برای سرویس مدل با منابع محدود برمی‌داریم؟",
        "deliverable": "چک‌لیست هم‌زمانی، صف، کش، حافظه و ظرفیت؛ با نمونه‌هایی که در این سری اندازه‌گیری شد",
        "audience": "تیمی که سرویس مدل را برای تولید آماده می‌کند",
    },
    "2026-12-09": {
        "pillar": "STT new models",
        "title": "مدل‌های جدید رونویسی روی فارسی واقعی: در ۱۴ نمونه و ۱۰ مدل چه دیدیم؟",
        "deliverable": "گزارش بنچ کیبرد با جدول WER هر گروه، لینک به فایل نمرات و محدودیت‌های ۱۴ نمونه",
        "audience": "تیمی که می‌خواهد مدل رونویسی فارسی را برای محصول انتخاب کند",
    },
    "2026-12-10": {
        "pillar": "STT groups",
        "title": "چرا نمونهٔ تمیز ما را فریب می‌داد؟ صدای عادی، دشوار و تلفنی جدا بسنجیم",
        "deliverable": "مقایسهٔ WER سه گروه نمونه و مثال مدلی که در یک گروه خوب و در گروه دیگر ضعیف است",
        "audience": "توسعه‌دهنده‌ای که فقط با یک فایل نمایشی مدل را ارزیابی می‌کند",
    },
    "2026-12-11": {
        "pillar": "STT noise",
        "title": "صدای تلفن و نویز: جایی که همهٔ مدل‌های رونویسی می‌شکنند",
        "deliverable": "نتایج گروه‌های نویز و تلفن از همان بنچ و فهرست خطاهای نمونه؛ بدون ادعای بیش از داده",
        "audience": "تیمی که پشتیبانی تلفنی یا پیام صوتی پرنویز را پردازش می‌کند",
    },
    "2026-12-12": {
        "pillar": "STT Telegram",
        "title": "رونویسی پیام صوتی تلگرام روی فارسی: برای نوشتن کافی است؟",
        "deliverable": "آزمون روی چند پیام صوتی واقعی خودمان با خروجی تلگرام و میرزا در کنار هم؛ فقط آنچه اندازه‌گیری شد",
        "audience": "کاربری که پیام صوتی زیاد می‌گیرد و می‌خواهد بداند رونویسی داخلی کافی است یا نه",
    },
    "2026-12-13": {
        "pillar": "STT code-switching",
        "title": "وقتی گوینده فارسی و انگلیسی را قاطی می‌کند: رونویسی چه می‌شود؟",
        "deliverable": "اجرای نمونه‌های فارسی‌ـ‌انگلیسی مجموعهٔ Perle-ai/ASR_Code_Switch با چند مدل و فهرست خطاهای واژهٔ انگلیسی؛ ارجاع به مقالهٔ آن",
        "audience": "توسعه‌دهنده‌ای که کاربرانش واژه‌های فنی انگلیسی را وسط جمله فارسی می‌گویند",
    },
    "2026-12-14": {
        "pillar": "STT community",
        "title": "دادهٔ گفتار فارسی‌ـ‌انگلیسی را جامعه می‌سازد: Hammseda و کارهای مشابه",
        "deliverable": "معرفی پروژه‌های دادهٔ باز با نام سازنده و لینک؛ وضعیت واقعی انتشار هرکدام و راه مشارکت",
        "audience": "پژوهشگر یا مهندسی که داده‌ای برای رونویسی فارسی‌ـ‌انگلیسی لازم دارد",
    },
    "2026-12-15": {
        "pillar": "STT self-host",
        "title": "مدل باز یا سرویس ابری برای رونویسی؟ هزینه، تأخیر و حریم خصوصی",
        "deliverable": "جدول مقایسه از اعداد بنچ و برنامهٔ آفلاین میرزا؛ شرط‌هایی که انتخاب را عوض می‌کنند",
        "audience": "تیمی که بین اجرای محلی و سرویس ابری مردد است",
    },
    "2026-12-16": {
        "pillar": "STT live",
        "title": "متن زنده را همان‌جا نهایی کنیم: چرا و چطور؟",
        "deliverable": "توضیح ساده از برنامهٔ «متن زنده به‌عنوان متن نهایی» با نمونهٔ رفتار و محدودیت‌ها",
        "audience": "سازنده‌ای که رونویسی زنده را در کیبرد یا جلسه می‌گذارد",
    },
    "2026-12-17": {
        "pillar": "TTS quality",
        "title": "صدای مصنوعی فارسی خوب را چطور بشناسیم؟ چک‌لیست شنیدنی",
        "deliverable": "چک‌لیست شفافیت، تلفظ عدد و تاریخ، وقفه و واژهٔ انگلیسی با نمونه‌های صوتی و چند متن آزمون ثابت",
        "audience": "تیمی که برای محصول فارسی صدای مصنوعی انتخاب می‌کند",
    },
    "2026-12-18": {
        "pillar": "TTS comparison",
        "title": "سیلا، مدل لایت و مینی: یک متن را هر دو چطور می‌خوانند؟",
        "deliverable": "اجرای یک متن ثابت روی هر دو مدل با فایل‌های صوتی، زمان رسیدن اولین صدا و فهرست اشتباه‌های تلفظ؛ فقط نتیجهٔ اندازه‌گیری‌شده",
        "audience": "توسعه‌دهنده‌ای که API تبدیل متن به گفتار فارسی را می‌سنجد",
    },
    "2026-12-19": {
        "pillar": "TTS mixed text",
        "title": "تاریخ، مبلغ و واژهٔ انگلیسی: امتحان سخت تبدیل متن به گفتار فارسی",
        "deliverable": "جدول ۲۰ جملهٔ آزمون (عدد، تاریخ، مبلغ، نام برند) و درصد جملات درست‌خوانده‌شده در هر مدل",
        "audience": "تیمی که اعلان یا فاکتور صوتی با متن ترکیبی می‌سازد",
    },
    "2026-12-20": {
        "pillar": "TTS latency",
        "title": "صدا چقدر زود شروع می‌شود؟ تأخیر اولین صدا در تبدیل متن به گفتار",
        "deliverable": "اندازه‌گیری شروع سرد و گرم هر سرویس با کد قابل اجرا و جدول p50 و p95",
        "audience": "سازندهٔ محصول صوتی که پاسخ باید سریع شنیده شود",
    },
    "2026-12-21": {
        "pillar": "TTS subtitles",
        "title": "زیرنویس هم‌زمان با صدا: زمان‌بندی واژه به واژه را چطور بسنجیم؟",
        "deliverable": "روش اندازه‌گیری انحراف زیرنویس از صدا روی نمونه‌های فارسی و ترکیبی؛ ادعای هر سرویس فقط با اندازه‌گیری خودمان نقل شود",
        "audience": "تیمی که ویدیو با زیرنویس خودکار می‌سازد",
    },
    "2026-12-22": {
        "pillar": "TTS pricing",
        "title": "قیمت تبدیل متن به گفتار: سرویس ابری، مجوز نسخهٔ آفلاین یا مدل خودمیزبان؟",
        "deliverable": "محاسبهٔ هزینهٔ یک ماه مصرف نمونه برای هر مسیر، با منبع هر قیمت و شرط مجوز",
        "audience": "تیمی که هزینه و مجوز صدای مصنوعی را برای محصول می‌سنجد",
    },
    "2026-12-23": {
        "pillar": "TTS vs recording",
        "title": "صدای مصنوعی یا ضبط انسانی؟ کجا کدام را بگذاریم",
        "deliverable": "چارچوب تصمیم با مثال‌های اعلان، آموزش و محتوای بلند؛ بدون ادعای عددی بی‌منبع",
        "audience": "مدیر محصولی که محتوای صوتی فارسی تولید می‌کند",
    },
    "2026-12-24": {
        "pillar": "TTS Iranian services",
        "title": "چند سرویس ایرانی تبدیل متن به گفتار با یک متن ثابت",
        "deliverable": "اجرای همان متن آزمون روی سرویس‌های عمومی ایرانی که پس از بررسی شرایط استفاده در دسترس‌اند، و معرفی ستارش، تلینا و سیستم‌های دوزبانه‌ای که سازندگانشان در لینکدین معرفی کرده‌اند (با نام سازنده و لینک پست)؛ هر ادعای سازنده جدا از اندازه‌گیری خودمان بیاید",
        "audience": "کاربری که سرویس فارسی رایگان یا ارزان می‌خواهد",
    },
    "2026-12-25": {
        "pillar": "OCR numbers",
        "title": "در OCR فارسی عدد درست مهم‌تر از متن قشنگ است",
        "deliverable": "نتایج اندازه‌گیری‌شده: عدد درست در روش فعلی و در خواندن کل صفحه با مدل، با نمونه‌ی خطای عدد",
        "audience": "کسی که فاکتور، جدول یا فرم فارسی را به متن تبدیل می‌کند",
    },
    "2026-12-26": {
        "pillar": "OCR benchmark",
        "title": "بنچ OCR فارسی بسازیم: ۲۰ صفحه، چند مدل، یک معیار روشن",
        "deliverable": "طرح مجموعهٔ ارزیابی (اسکن، عکس گوشی، PDF ساخته‌شده، جدول)، معیار عدد درست و ردیف جدول درست، و قالب ثبت نتیجه",
        "audience": "تیمی که برای OCR فارسی مدل انتخاب می‌کند",
    },
    "2026-12-27": {
        "pillar": "OCR PDF",
        "title": "PDF فارسی را اول OCR نکنید: لایهٔ متن داخل فایل چه می‌گوید؟",
        "deliverable": "نمونهٔ استخراج مستقیم از PDF، مشکل «لا» و نیم‌فاصله و راه تعمیر؛ با خروجی نمونه",
        "audience": "توسعه‌دهنده‌ای که PDF فارسی پردازش می‌کند",
    },
    "2026-12-28": {
        "pillar": "OCR tables",
        "title": "جدول فارسی در OCR: چرا ستون‌ها برعکس می‌شوند؟",
        "deliverable": "نمونهٔ جدول، علت ترتیب راست‌به‌چپ و روش بررسی؛ نتایج ردیف درست جدول از اندازه‌گیری",
        "audience": "مهندسی که جدول فارسی را به Word یا Excel تبدیل می‌کند",
    },
    "2026-12-29": {
        "pillar": "OCR reliability",
        "title": "یک PDF ۱۱۷ صفحه‌ای سرور را چطور از کار انداخت؟ درس‌هایی برای سرویس OCR",
        "deliverable": "شرح رخداد با حافظه، قفل و ادامهٔ کار پس از ری‌استارت؛ اعداد از برنامهٔ OCR میرزا",
        "audience": "تیمی که OCR را با فایل‌های حجیم در تولید اجرا می‌کند",
    },
    "2026-12-30": {
        "pillar": "OCR models",
        "title": "مدل‌های جدید OCR روی بنچ فارسی ما: چه کسی ماند؟",
        "deliverable": "اجرای مدل‌های انتخاب‌شده روی همان ۲۰ صفحه و جدول نتیجه؛ فقط مدل‌هایی که واقعاً اجرا شدند نام برده شوند",
        "audience": "تیمی که به‌دنبال مدل OCR فارسی تازه است",
    },
    "2026-12-31": {
        "pillar": "OCR layout",
        "title": "عکس گوشی و اسکن کج: چیدمان صفحه پیش از خواندن متن",
        "deliverable": "مقایسهٔ خواندن با و بدون تشخیص چیدمان روی چند عکس و اسکن؛ نمونهٔ خطا",
        "audience": "کسی که عکس مدارک و صفحه‌های کتاب را متن می‌کند",
    },
    "2027-01-01": {
        "pillar": "Year review",
        "title": "چند ماه اندازه‌گیری صدا و متن: تا ۱۱ دی چه فهمیدیم؟",
        "deliverable": "جمع‌بندی بنچ رونویسی، صدای مصنوعی و OCR با لینک به هر عدد و فهرست پرسش‌های بی‌پاسخ",
        "audience": "خوانندهٔ بلاگ که می‌خواهد خلاصهٔ کار را یک‌جا ببیند",
    },
    "2027-01-02": {
        "pillar": "Selection checklist",
        "title": "چک‌لیست انتخاب مدل صوتی و OCR فارسی برای محصول",
        "deliverable": "چک‌لیست یک‌صفحه‌ای: داده، معیار، هزینه، مجوز و آزمون پیش از انتشار؛ با ارجاع به مقاله‌های این ماه",
        "audience": "مدیر فنی که باید مدل صوتی یا OCR را انتخاب کند",
    },
    "2027-01-03": {
        "pillar": "Voice pipeline",
        "title": "رونویسی، مدل زبانی، صدای مصنوعی: بودجهٔ تأخیر یک دستیار صوتی فارسی",
        "deliverable": "نمونهٔ اندازه‌گیری زمان هر مرحله و جدول بودجهٔ تأخیر؛ نقاط شکست",
        "audience": "سازندهٔ دستیار صوتی فارسی",
    },
    "2027-01-04": {
        "pillar": "Reproduce",
        "title": "بنچ ما را خودتان اجرا کنید: کد، داده و نتیجه‌ها",
        "deliverable": "راهنمای گام‌به‌گام اجرای بنچ با فرمان‌ها و خروجی مورد انتظار، همراه نشانی فایل‌ها",
        "audience": "توسعه‌دهنده‌ای که نتیجه‌ها را بازتولید می‌کند",
    },
    "2027-01-05": {
        "pillar": "Community roundup",
        "title": "کارهای جامعه‌ی هوش مصنوعی فارسی در یک ماه: چه کسی چه ساخت؟",
        "deliverable": "مرور کارهای عمومی دیگران در لینکدین و ایکس (آواژه برای صورت‌جلسه، ستارش و تلینا برای TTS، Hammseda برای دادهٔ فارسی‌ـ‌انگلیسی، سیلا) با نام سازنده، لینک پست و تاریخ؛ هر مورد فقط با آنچه در منبع آمده",
        "audience": "جامعهٔ توسعه‌دهندهٔ فارسی که می‌خواهد کارهای هم را ببیند",
    },
    "2027-01-06": {
        "pillar": "Next month",
        "title": "از این ماه چه نماند و ماه بعد چه بسنجیم؟",
        "deliverable": "فهرست پرسش‌های بی‌پاسخ، نمونه‌هایی که شکست خوردند و درخواست صدای دشوار از خوانندگان",
        "audience": "خوانندهٔ بلاگ و مشارکت‌کنندگان بالقوه",
    },
    "2027-01-07": {
        "pillar": "Contribute",
        "title": "صدای دشوار خودتان را برایمان بفرستید: چطور در بنچ مشارکت کنیم؟",
        "deliverable": "شرایط مشارکت، قالب فایل، رضایت و حریم خصوصی و نحوهٔ ارجاع به مشارکت‌کننده",
        "audience": "کسی که نمونهٔ دشوار فارسی دارد و می‌خواهد در بنچ سهیم شود",
    },
}


def _daily_topic_prompt(date: str) -> str:
    plan = EDITORIAL_CALENDAR.get(date)
    if not plan:
        raise MissingEditorialPlanError(f"No editorial plan configured for {date}")
    return (
        "برای این برنامه‌ی تحریریه فقط متن پیشنهاد را بساز؛ زاویه و موضوع را عوض نکن.\n"
        f"عنوان/زاویه‌ی قطعی: {plan['title']}\n"
        f"مخاطب: {plan['audience']}\n"
        f"خروجی اجباری: {plan['deliverable']}\n"
        "پیشنهاد باید همین وعده را روشن منتقل کند؛ موضوع تازه، ابزار نامرتبط، "
        "یا نتیجه و عددی که منبع ندارد اضافه نکن."
    )


def _admin_chat(chat_id: int | str) -> bool:
    configured = Settings.admin_chat_id
    bale_configured = Settings.bale_admin_chat_id
    s_chat = str(chat_id)
    return bool((configured and s_chat == str(configured)) or (bale_configured and s_chat == str(bale_configured)))


def _admin_chat_id_for_renderer(renderer: _BlogRenderer | None = None) -> int:
    plat = getattr(renderer, "platform", None)
    if plat == "bale":
        aid = Settings.bale_admin_chat_id or Settings.admin_chat_id
    else:
        aid = Settings.admin_chat_id
    return int(aid) if aid else 0


def _read_state() -> dict[str, object]:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _write_state(value: dict[str, object]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _update_state(changes: dict[str, object], *, remove: tuple[str, ...] = ()) -> None:
    """
    Merge ``changes`` into the state file as it is now.

    A daily run awaits the model and the messenger, so a copy read at its
    start can be stale: a /blog-topic proposal, a reject or a publish may have
    changed the file meanwhile. Writing only the keys the run owns keeps them.
    """
    state = _read_state()
    state.update(changes)
    for key in remove:
        state.pop(key, None)
    _write_state(state)


_ALLOWED_BLOCK_STYLES = frozenset({"normal", "h2", "h3", "blockquote"})


def _parse_json(value: str) -> dict[str, object]:
    cleaned = value.strip().removeprefix("```").removesuffix("```").strip()
    if cleaned.startswith("json"):
        cleaned = cleaned[4:].strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end < start:
        raise ValueError("AI response did not contain a complete JSON object")
    parsed = json.loads(cleaned[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("AI response must be an object")
    return parsed


def _canonicalize_style_types(article: dict[str, object]) -> None:
    """Rewrite {"_type": "h2"} shorthand to {"_type": "block", "style": "h2"}.

    The model occasionally puts the block style in ``_type``. Both the quality
    gate and ``_blocks`` only read the canonical shape, so without this a
    complete draft is rejected as having no headings or paragraphs.
    """
    content = article.get("content")
    if not isinstance(content, list):
        return
    for item in content:
        if isinstance(item, dict) and item.get("_type") in _ALLOWED_BLOCK_STYLES:
            item.setdefault("style", item["_type"])
            item["_type"] = "block"


def _span(text: str) -> dict[str, object]:
    return {"_type": "span", "text": text[:20000]}


def _normalize_children(children: object) -> list[dict[str, object]]:
    if isinstance(children, str) and children.strip():
        return [_span(children.strip())]
    if not isinstance(children, list):
        return []
    spans: list[dict[str, object]] = []
    for child in children:
        if isinstance(child, str) and child.strip():
            spans.append(_span(child.strip()))
            continue
        if not isinstance(child, dict):
            continue
        text = child.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        span: dict[str, object] = _span(text.strip())
        marks = child.get("marks")
        if isinstance(marks, list):
            clean_marks = [
                mark for mark in marks if isinstance(mark, str) and 0 < len(mark) <= 120
            ][:16]
            if clean_marks:
                span["marks"] = clean_marks
        spans.append(span)
    return spans


def _blocks(value: object) -> list[dict[str, object]]:
    """Normalize AI content into EmDash Portable Text blocks accepted by publish API."""
    if isinstance(value, str) and value.strip():
        return [
            {
                "_type": "block",
                "style": "normal",
                "children": [_span(value.strip())],
            }
        ]
    if not isinstance(value, list):
        raise ValueError("AI response has no article content")

    blocks: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        item_type = item.get("_type")
        if item_type == "code":
            code = item.get("code")
            if not isinstance(code, str) or not code.strip():
                continue
            language = item.get("language")
            fence = (
                f"```{language}"
                if isinstance(language, str) and language.strip()
                else "```"
            )
            blocks.append(
                {
                    "_type": "block",
                    "style": "blockquote",
                    "children": [_span(f"{fence}\n{code.strip()}\n```")],
                }
            )
            continue
        if item_type not in {None, "block"}:
            continue
        style = item.get("style")
        if style not in _ALLOWED_BLOCK_STYLES:
            style = "normal"
        children = _normalize_children(item.get("children"))
        if not children:
            continue
        blocks.append({"_type": "block", "style": style, "children": children})

    if len(blocks) < 3:
        raise ValueError("AI response has no article content")
    return blocks[:80]


def _safe_slug(value: object) -> str:
    raw = str(value or "").strip().lower()
    if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", raw):
        return raw[:120]
    return f"mirza-{datetime.now(TEHRAN):%Y%m%d}-{secrets.token_hex(3)}"


async def _draft(topic: str, *, full: bool) -> dict[str, object]:
    """Sync draft used only for short proposals (title/excerpt/slug)."""
    if full:
        raise RuntimeError("Full articles must be submitted asynchronously")
    instruction = (
        "برای موضوع زیر یک پیشنهاد مقاله‌ی مشخص بساز؛ عنوان و خلاصه‌ی دقیق بده."
    )
    schema = '{"title":"...","excerpt":"...","slug":"..."}'
    result = await CompletionClient.complete(
        [{"role": "user", "content": f"{instruction}\nموضوع: {topic}\nفقط JSON معتبر مطابق این الگو برگردان:\n{schema}"}],
        model=Settings.caption_classifier_model,
        user_id=Settings.blog_image_user_id,
        audit_source="blog_automation",
    )
    return _parse_json(result)


async def _submit_full_article(
    topic: str,
    *,
    article_title: str,
    chat_id: int | str,
    message_id: int | str,
    bot_name: str,
    platform: str,
    proposal_token: str,
) -> str:
    """Queue a full article via promptic (async webhook + poller)."""
    from apps.ai import pending_tasks
    from apps.ai.clients import PrompticClient
    from apps.bots.common.media_flow import webhook_url_for

    meta: dict[str, object] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "bot_name": bot_name,
        "platform": platform,
        "locale": "fa",
        "action_name": "blog_article",
        "blog_publish": True,
        "blog_topic": topic,
        "blog_title": article_title,
        "blog_token": proposal_token,
        "user_id": Settings.blog_image_user_id,
    }
    submitted = await PrompticClient.execute(
        prompt_name="blog_article",
        input_variables={"topic": topic},
        webhook_url=webhook_url_for("promptic_webhook"),
        blocking=False,
        meta_data=meta,
        user_id=Settings.blog_image_user_id,
        retry_once=True,
    )
    task_uid = str(submitted.get("uid") or submitted.get("id") or "")
    if not task_uid:
        raise RuntimeError("Promptic blog_article returned no task id")
    await pending_tasks.add(
        task_uid=task_uid,
        task_type="promptic",
        user_id=Settings.blog_image_user_id,
        meta_data=meta,
    )
    return task_uid


async def finish_async_publish(
    *,
    result_text: str,
    meta: dict[str, object],
    renderer: _BlogRenderer,
    chat_id: int | str,
    message_id: int | str | None,
) -> bool:
    """Publish a completed async article draft and notify the admin chat.

    Returns True only when the blog accepted the article. A handled failure
    (unusable draft, quality rejection, publish error) offers the admin a
    retry and returns False.
    """
    title = str(meta.get("blog_title") or meta.get("blog_topic") or "مقاله")
    try:
        article = _parse_json(result_text)
    except (json.JSONDecodeError, ValueError) as exc:
        logger.warning("Blog draft JSON unusable: %s", exc)
        await _notify_admin(
            renderer,
            chat_id,
            message_id,
            _retry_message(title, "پیش‌نویس قابل‌خواندن نبود."),
            inline_keyboard=_retry_keyboard(str(meta.get("blog_token") or "")),
        )
        return False
    _canonicalize_style_types(article)
    topic = meta.get("blog_topic")
    if topic and not article.get("topic"):
        article["topic"] = topic
    quality_issues = article_quality_issues(article)
    if quality_issues:
        issue_list = "، ".join(quality_issues)
        await _notify_admin(
            renderer,
            chat_id,
            message_id,
            _retry_message(title, f"پیش‌نویس از بررسی کیفیت رد شد: {issue_list}"),
            inline_keyboard=_retry_keyboard(str(meta.get("blog_token") or "")),
        )
        return False
    try:
        published = await _publish(article)
    except httpx.HTTPStatusError as exc:
        detail = (exc.response.text or "")[:400]
        logger.warning(
            "Blog publish rejected (%s): %s",
            exc.response.status_code,
            detail,
        )
        await _notify_admin(
            renderer,
            chat_id,
            message_id,
            _retry_message(title, "وبلاگ انتشار این پیش‌نویس را نپذیرفت."),
            inline_keyboard=_retry_keyboard(str(meta.get("blog_token") or "")),
        )
        return False
    except Exception:
        logger.exception("Blog article publish failed")
        await _notify_admin(
            renderer,
            chat_id,
            message_id,
            _retry_message(title, "انتشار مقاله به خطا خورد."),
            inline_keyboard=_retry_keyboard(str(meta.get("blog_token") or "")),
        )
        return False
    token = meta.get("blog_token")
    state = _read_state()
    proposal = state.get("proposal")
    if isinstance(proposal, dict) and proposal.get("token") == token:
        state.pop("proposal", None)
        _write_state(state)
    await _notify_admin(
        renderer,
        chat_id,
        message_id,
        f"✅ <b>{escape(title)}</b> منتشر شد:\n{published.url}"
        f"{_image_fallback_note(published.image_error)}",
        inline_keyboard=kb.InlineKeyboard(),
    )
    return True


def _image_fallback_note(image_error: str | None) -> str:
    """Tell the admin the static image was used, and why."""
    if image_error is None:
        return ""
    # A 402 never reaches Sentry (it is filtered as expected), so say it here.
    hint = "؛ اعتبار حساب ساخت تصویر کافی نیست" if image_error.endswith(":402") else ""
    return (
        f"\n(ساخت تصویر ناموفق بود: {escape(image_error)}{hint}؛ "
        "تصویر پیش‌فرض استفاده شد.)"
    )


def _retry_keyboard(token: str) -> kb.InlineKeyboard:
    return kb.InlineKeyboard(
        rows=[
            [
                kb.InlineButton(
                    "🔁 بله، دوباره تلاش کن", callback_data=f"blog:retry:{token}"
                )
            ],
            [kb.InlineButton("نه، فعلاً نه", callback_data=f"blog:stop:{token}")],
        ]
    )


def _retry_message(title: str, reason: str) -> str:
    return (
        f"<b>{escape(title)}</b>\n\n{reason}\n"
        "می‌خواهی دوباره تلاش کنم؟"
    )


async def notify_async_publish_failure(
    *,
    renderer: _BlogRenderer,
    chat_id: int | str,
    message_id: int | str | None,
    title: str,
    token: str,
) -> None:
    await _notify_admin(
        renderer,
        chat_id,
        message_id,
        _retry_message(title, "نوشتن مقاله به خطا خورد."),
        inline_keyboard=_retry_keyboard(token),
    )


async def _notify_admin(
    renderer: _BlogRenderer,
    chat_id: int | str,
    message_id: int | str | None,
    text_value: str,
    inline_keyboard: kb.InlineKeyboard | None = None,
) -> None:
    if message_id is not None:
        await renderer.edit_message(
            chat_id, message_id, text_value, inline_keyboard=inline_keyboard
        )
    elif inline_keyboard is not None:
        await renderer.send_inline_text(chat_id, text_value, inline_keyboard)
    else:
        await renderer.send_text(chat_id, text_value)


def _image_failure_label(exc: Exception) -> str:
    """Short cause such as ``generate:400`` or ``download:403``."""
    if not isinstance(exc, BlogImageError):
        return type(exc).__name__
    if exc.status_code is None:
        return exc.stage
    return f"{exc.stage}:{exc.status_code}"


async def _featured_image(article: dict[str, object]) -> tuple[str, str | None]:
    """Return (image URL, failure label); the label is None when generated."""
    try:
        image_url = await generate_and_store_blog_image(
            title=str(article.get("title") or "مقاله‌ی جدید میرزا"),
            topic=str(article.get("topic") or article.get("title") or ""),
            excerpt=str(article.get("excerpt") or ""),
            visual_metaphor=str(article.get("visual_metaphor") or ""),
        )
    except Exception as exc:
        label = _image_failure_label(exc)
        _log_grouped(
            logging.ERROR,
            f"blog-image-fallback:{label}",
            "Blog image generation failed; using the approved fallback image: %s",
            exc,
            exc_info=True,
        )
        return FALLBACK_IMAGE_URL, label
    return image_url, None


async def _publish(article: dict[str, object]) -> PublishedArticle:
    token = Settings.blog_automation_token
    if not token or not Settings.blog_automation_url:
        raise RuntimeError("Blog automation endpoint is not configured")
    image_url, image_error = await _featured_image(article)
    async with httpx.AsyncClient(timeout=90) as client:
        response = await client.post(
            Settings.blog_automation_url,
            headers={"Authorization": f"Bearer {token}"},
            json={
                "title": str(article.get("title") or "مقاله‌ی جدید میرزا"),
                "excerpt": str(article.get("excerpt") or ""),
                "slug": _safe_slug(article.get("slug")),
                "content": _blocks(article.get("content")),
                "featuredImageUrl": image_url,
            },
        )
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("url"), str):
        raise RuntimeError("Blog endpoint returned no article URL")
    return PublishedArticle(str(payload["url"]), image_error=image_error)


async def handle_message(event: MessageEvent, ctx: BotRuntimeContext) -> bool:
    value = (event.text or "").strip()
    if not value.startswith("/blog-topic"):
        return False
    if not _admin_chat(event.chat_id):
        return True
    topic = value.removeprefix("/blog-topic").strip()
    if not topic:
        await ctx.renderer.send_text(event.chat_id, "ایده را بعد از /blog-topic بنویسید.")
        return True
    try:
        proposal = await _draft(topic, full=False)
        token = secrets.token_urlsafe(9)
        state = _read_state()
        state["proposal"] = {"token": token, "topic": topic, **proposal}
        _write_state(state)
        await ctx.renderer.send_inline_text(
            event.chat_id,
            f"<b>پیشنهاد مقاله‌ی امروز</b>\n\n<b>{proposal.get('title', 'بدون عنوان')}</b>\n{proposal.get('excerpt', '')}\n\nاگر تأیید کنید، متن کامل تولید و منتشر می‌شود.",
            kb.InlineKeyboard(rows=[
                [kb.InlineButton("✅ تأیید و انتشار", callback_data=f"blog:approve:{token}")],
                [kb.InlineButton("❌ رد کردن", callback_data=f"blog:reject:{token}")],
            ]),
            reply_to=event.message_id,
        )
    except Exception:
        logger.exception("Failed to create blog proposal")
        await ctx.renderer.send_text(event.chat_id, "ساخت پیشنهاد مقاله ناموفق بود؛ لاگ بات را بررسی می‌کنم.")
    return True


async def handle_callback(event: CallbackEvent, ctx: BotRuntimeContext) -> bool:
    data = event.data or ""
    if not data.startswith("blog:"):
        return False
    if not _admin_chat(event.chat_id):
        return True
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    token = parts[2] if len(parts) > 2 else ""
    if action == "suggest":
        await ctx.renderer.send_text(event.chat_id, "موضوع را همین‌جا با این قالب بفرستید:\n/blog-topic مقایسه‌ی ابزارهای فارسی OCR")
        return True
    state = _read_state()
    proposal = state.get("proposal")
    if not isinstance(proposal, dict) or proposal.get("token") != token:
        await ctx.renderer.send_text(event.chat_id, "این پیشنهاد منقضی شده است؛ ایده‌ی تازه بفرستید.")
        return True
    if action == "reject":
        state.pop("proposal", None)
        _write_state(state)
        await ctx.renderer.edit_message(event.chat_id, event.message_id, "پیشنهاد رد شد. برای مقاله‌ی بعدی ایده‌ی تازه بفرستید.")
        return True
    if action == "stop":
        title = str(proposal.get("title") or proposal.get("topic") or "مقاله")
        await ctx.renderer.edit_message(
            event.chat_id,
            event.message_id,
            f"<b>{escape(title)}</b>\n\nباشه، فعلاً تلاش نمی‌کنم. پیشنهاد برای بعد محفوظ است.",
            inline_keyboard=kb.InlineKeyboard(),
        )
        return True
    if action not in {"approve", "retry"}:
        return True
    title = str(proposal.get("title") or proposal.get("topic") or "مقاله")
    status = (
        "در حال تلاش دوباره برای نوشتن و انتشار"
        if action == "retry"
        else "در حال نوشتن و انتشار"
    )
    await ctx.renderer.edit_message(
        event.chat_id,
        event.message_id,
        f"<b>{escape(title)}</b>\n\n{status} مقاله هستم…",
        inline_keyboard=kb.InlineKeyboard(),
    )
    try:
        await _submit_full_article(
            str(proposal.get("topic") or proposal.get("title") or ""),
            article_title=title,
            chat_id=event.chat_id,
            message_id=event.message_id,
            bot_name=ctx.bot_name,
            platform=event.platform,
            proposal_token=token,
        )
    except Exception:
        logger.exception("Failed to queue approved blog article")
        await _notify_admin(
            ctx.renderer,
            event.chat_id,
            event.message_id,
            _retry_message(title, "صف‌کردن نوشتن مقاله ناموفق بود."),
            inline_keyboard=_retry_keyboard(token),
        )
    return True


def _proposal_message(proposal: dict[str, object]) -> str:
    return (
        "<b>پیشنهاد مقاله‌ی امروز</b>\n\n"
        f"<b>{proposal.get('title', 'بدون عنوان')}</b>\n"
        f"{proposal.get('excerpt', '')}\n\n"
        "اگر تأیید کنید، متن کامل تولید و منتشر می‌شود."
    )


def _proposal_keyboard(token: str) -> kb.InlineKeyboard:
    return kb.InlineKeyboard(
        rows=[
            [kb.InlineButton("✅ تأیید و انتشار", callback_data=f"blog:approve:{token}")],
            [kb.InlineButton("❌ رد کردن", callback_data=f"blog:reject:{token}")],
        ]
    )


async def _send_daily_proposal(
    renderer: _BlogRenderer, admin_target: int, today: str
) -> None:
    """
    Draft and send the calendar proposal for ``today``.

    ``last_prompt_date`` is saved before sending, so neither the scheduled run
    nor a restart catch-up sends a second proposal for the same day.
    """
    prompt = _daily_topic_prompt(today)
    plan = EDITORIAL_CALENDAR[today]
    proposal = await _draft(prompt, full=False)
    # The calendar owns the topic. The model may write the excerpt but
    # must not silently replace the approved editorial direction.
    proposal["title"] = plan["title"]
    token = secrets.token_urlsafe(9)
    _update_state(
        {
            "proposal": {"token": token, "topic": plan["title"], **proposal},
            "last_prompt_date": today,
        },
        remove=("daily_proposal_error",),
    )
    await renderer.send_inline_text(
        admin_target, _proposal_message(proposal), _proposal_keyboard(token)
    )


async def _notify_admin_once_today(
    renderer: _BlogRenderer,
    admin_target: int,
    *,
    kind: str,
    today: str,
    text: str,
) -> None:
    """
    Send ``text`` unless the admin already heard about ``kind`` today.

    Every affected day gets its notice (no "one notice, then silence"), and
    the day is claimed before sending, so restarts never repeat it. A failed
    send is logged with its cause and leaves the run's outcome as it is.
    """
    notified = _read_state().get("admin_notified")
    sent = dict(notified) if isinstance(notified, dict) else {}
    if sent.get(kind) == today:
        return
    _update_state({"admin_notified": {**sent, kind: today}})
    try:
        await renderer.send_text(admin_target, text)
    except Exception:
        logger.exception(
            "Blog admin notice could not be sent kind=%s date=%s", kind, today
        )


def _last_planned_date() -> str | None:
    return max(EDITORIAL_CALENDAR, default=None)


def _log_plan_missing(today: str) -> None:
    # An unplanned day is an expected business state (no topic is invented),
    # so it is a WARNING with one fingerprint, not a new error per date.
    _log_grouped(
        logging.WARNING,
        "blog-editorial-plan-missing",
        "Daily blog proposal skipped: editorial plan missing "
        "date=%s last_planned_date=%s",
        today,
        _last_planned_date(),
    )


async def _report_missing_plan(
    renderer: _BlogRenderer, admin_target: int, today: str
) -> None:
    """Tell the admin about every unplanned day, once per day."""
    _log_plan_missing(today)
    _update_state({"daily_proposal_error": "editorial_plan_missing"})
    await _notify_admin_once_today(
        renderer,
        admin_target,
        kind="editorial_plan_missing",
        today=today,
        text=(
            f"پیشنهاد مقاله ساخته نشد: برای تاریخ {today} در تقویم محتوایی موضوعی ثبت نشده است. "
            "تا تکمیل تقویم، موضوعی به‌صورت خودکار انتخاب نمی‌کنم."
        ),
    )


def _unplanned_days_ahead(today: str, days: int) -> list[str]:
    start = date.fromisoformat(today)
    upcoming = (
        (start + timedelta(days=offset)).isoformat() for offset in range(1, days + 1)
    )
    return [day for day in upcoming if day not in EDITORIAL_CALENDAR]


async def _warn_calendar_gap_ahead(
    renderer: _BlogRenderer, admin_target: int, today: str
) -> None:
    """Warn the admin, once per day, before the calendar runs out or has a gap."""
    days = Settings.blog_calendar_lookahead_days
    missing = _unplanned_days_ahead(today, days) if days > 0 else []
    if not missing:
        return
    last_planned = _last_planned_date()
    _log_grouped(
        logging.WARNING,
        "blog-editorial-calendar-gap-ahead",
        "Editorial calendar gap ahead date=%s lookahead_days=%s "
        "missing_days=%s first_missing=%s last_planned_date=%s",
        today,
        days,
        len(missing),
        missing[0],
        last_planned,
    )
    await _notify_admin_once_today(
        renderer,
        admin_target,
        kind="calendar_gap",
        today=today,
        text=(
            f"تقویم محتوایی وبلاگ در {days} روز آینده {len(missing)} روز بدون موضوع دارد "
            f"(اولین روز خالی: {missing[0]}؛ آخرین تاریخ ثبت‌شده: {last_planned}). "
            "تا تقویم تکمیل نشود، برای آن روزها پیشنهاد مقاله ساخته نمی‌شود."
        ),
    )


async def _propose_today(
    renderer: _BlogRenderer, admin_target: int, today: str
) -> str:
    """Run today's proposal and return its outcome label."""
    try:
        await _send_daily_proposal(renderer, admin_target, today)
    except MissingEditorialPlanError:
        await _report_missing_plan(renderer, admin_target, today)
        return "skipped:no_plan"
    except InsufficientCreditsError:
        logger.exception("Daily blog proposal blocked by insufficient credits")
        _update_state({"daily_proposal_error": "insufficient_credits"})
        await _notify_admin_once_today(
            renderer,
            admin_target,
            kind="insufficient_credits",
            today=today,
            text=(
                "پیشنهاد مقاله ساخته نشد: اعتبار داخلی حساب اتوماسیون وبلاگ "
                "کافی نیست. "
                "پس از تأمین اعتبار، پیشنهاد در اجرای روزانه‌ی بعدی ساخته می‌شود."
            ),
        )
        return "failed:insufficient_credits"
    except Exception as exc:
        logger.exception("Failed to create daily blog proposal")
        # The loop (or a restart) retries the same day, so do not promise "tomorrow".
        await _notify_admin_once_today(
            renderer,
            admin_target,
            kind="proposal_failed",
            today=today,
            text=(
                "ساخت پیشنهاد مقاله‌ی امروز به‌دلیل یک خطای موقت انجام نشد؛ "
                "در اجرای بعدی دوباره تلاش می‌کنم."
            ),
        )
        return f"failed:{type(exc).__name__}"
    return "proposed"


async def _daily_outcome(renderer: _BlogRenderer, today: str) -> str:
    if _read_state().get("last_prompt_date") == today:
        return "skipped:already_proposed"
    admin_target = _admin_chat_id_for_renderer(renderer)
    if not admin_target:
        return "skipped:no_admin_chat"
    outcome = await _propose_today(renderer, admin_target, today)
    if outcome != "skipped:no_plan":
        await _warn_calendar_gap_ahead(renderer, admin_target, today)
    return outcome


def _record_daily_run(*, today: str, trigger: str, outcome: str, run_id: str) -> None:
    """Keep recent run outcomes in the state file and log one structured line."""
    history = _read_state().get("daily_runs")
    runs = (
        [run for run in history if isinstance(run, dict)]
        if isinstance(history, list)
        else []
    )
    runs.append(
        {
            "date": today,
            "trigger": trigger,
            "outcome": outcome,
            "at": _now().isoformat(timespec="seconds"),
            "trace_id": run_id,
        }
    )
    _update_state({"daily_runs": runs[-DAILY_RUN_HISTORY:]})
    level = (
        logging.INFO
        if outcome in {"proposed", "skipped:already_proposed"}
        else logging.WARNING
    )
    logger.log(
        level, "blog.daily_run date=%s trigger=%s outcome=%s", today, trigger, outcome
    )


async def _run_daily_proposal(renderer: _BlogRenderer, *, trigger: str) -> str:
    """Run the daily proposal once, under its own trace, and record the outcome."""
    # Each run is its own unit of work: a new trace ID and Sentry scope.
    with work_scope("job.blog_daily") as run_id:
        today = _now().date().isoformat()
        try:
            outcome = await _daily_outcome(renderer, today)
        except Exception as exc:
            # A failed run must not end the loop and tomorrow's run.
            logger.exception("Daily blog run failed")
            outcome = f"failed:{type(exc).__name__}"
        _record_daily_run(today=today, trigger=trigger, outcome=outcome, run_id=run_id)
    return outcome


def _scheduled_today(now: datetime) -> datetime:
    return now.replace(hour=DAILY_RUN_HOUR, minute=0, second=0, microsecond=0)


def _catch_up_due(now: datetime, state: dict[str, object]) -> bool:
    """Return True when started after today's run time with no proposal yet."""
    return (
        now >= _scheduled_today(now)
        and state.get("last_prompt_date") != now.date().isoformat()
    )


def _seconds_until_next_run(now: datetime) -> float:
    target = _scheduled_today(now)
    if target <= now:
        target += timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


async def _run_daily_with_retries(renderer: _BlogRenderer, *, trigger: str) -> None:
    """Run the daily proposal; after a temporary failure, retry the same day."""
    outcome = await _run_daily_proposal(renderer, trigger=trigger)
    for delay in DAILY_RETRY_DELAYS:
        # Missing credit needs the owner, so it waits for the next daily run.
        if (
            not outcome.startswith("failed:")
            or outcome == "failed:insufficient_credits"
        ):
            return
        await asyncio.sleep(delay)
        # The day may be over, or the admin may have triggered the proposal.
        if not _catch_up_due(_now(), _read_state()):
            return
        outcome = await _run_daily_proposal(renderer, trigger="retry")


async def _daily_loop(renderer: _BlogRenderer) -> None:
    # A restart after 08:00 used to skip that day. The catch-up shares the
    # last_prompt_date guard, so restarts never send a second proposal.
    if _catch_up_due(_now(), _read_state()):
        await _run_daily_with_retries(renderer, trigger="catch_up")
    while True:
        await asyncio.sleep(_seconds_until_next_run(_now()))
        await _run_daily_with_retries(renderer, trigger="schedule")


async def trigger_daily_proposal(renderer: _BlogRenderer | None = None) -> bool:
    """Manually trigger daily blog proposal delivery immediately."""
    from apps.bots.common.renderer_registry import get_renderer, _renderers
    r = renderer or get_renderer("telegram") or get_renderer("bale")
    if not r and _renderers:
        r = next(iter(_renderers.values()), None)
    if not r:
        logger.error("No active renderer found to send blog proposal")
        return False
    admin_target = _admin_chat_id_for_renderer(r)
    if not admin_target:
        logger.error("No admin_chat_id configured for renderer")
        return False

    with work_scope("job.blog_daily") as run_id:
        today = _now().date().isoformat()
        try:
            await _send_daily_proposal(r, admin_target, today)
        except MissingEditorialPlanError:
            _log_plan_missing(today)
            outcome = "skipped:no_plan"
        except Exception as exc:
            _record_daily_run(
                today=today,
                trigger="manual",
                outcome=f"failed:{type(exc).__name__}",
                run_id=run_id,
            )
            raise
        else:
            outcome = "proposed"
        _record_daily_run(today=today, trigger="manual", outcome=outcome, run_id=run_id)
    return outcome == "proposed"


def start(renderer: _BlogRenderer) -> asyncio.Task[None] | None:
    if not Settings.blog_automation_token or not Settings.blog_automation_url:
        logger.warning("Blog automation disabled: endpoint/token missing")
        return None
    logger.info("Blog daily hook scheduled for 08:00 Asia/Tehran")
    task = asyncio.create_task(_daily_loop(renderer), name="blog-daily-hook")
    return task
