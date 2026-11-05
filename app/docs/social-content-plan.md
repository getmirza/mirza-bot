# Mirza Social Content Plan

## Goal

Turn each approved daily blog topic into a small, channel-specific content package without publishing anything before admin approval.

## Quality Rollout

### Starting 2026-09-21

- Reject broad AI overviews before publication.
- Require one narrow reader problem, a runnable example, expected output, and a run command.
- Require at least three direct sources, preferring official documentation, repositories, release notes, and papers.
- Require explicit limitations, failure modes, tradeoffs, and cases where the approach should not be used.
- Keep admin approval as the final publication gate.

### Week 1

- Add a research task before article drafting so source selection is independent from prose generation.
- Show the proposed angle, reader outcome, evidence plan, and source list in the approval message.
- Record rejection reasons to tune the topic selector and quality thresholds.

### Week 2

- Generate social drafts only from an approved article and its verified sources.
- Measure article clicks, saves, meaningful replies, and completed examples rather than raw posting volume.
- Review the STT/TTS/OCR sequence after each 12-topic cycle using observed usefulness.

## Editorial Calendar

The user-approved editorial scope is practical Persian-language speech and document
AI for builders. Work through these four angles for each modality, in order:

| Date | Modality / angle | Article | Concrete deliverable |
| --- | --- | --- | --- |
| 2026-10-05 | STT quality | مدل تبدیل گفتار به متن فارسیِ خوب را چطور بشناسیم؟ | WER/CER, success rate, latency and cost evaluation using Mirza's Persian benchmark |
| 2026-10-06 | STT comparison | مقایسهٔ ابزارهای STT فارسی با یک آزمون منصفانه | Results on fixed inputs, broken down by audio type and failure |
| 2026-10-07 | STT self-host | راه‌اندازی Whisper فارسی روی سرور خودتان؛ از فایل صوتی تا متن | Runnable setup, hardware needs and measured runtime |
| 2026-10-08 | STT training | چه زمانی فاین‌تیون STT فارسی ارزش دارد؟ | Dataset preparation, train/validation/test split and baseline comparison |
| 2026-10-09 | TTS quality | صدای فارسیِ خوب برای TTS یعنی چه و چطور آن را بسنجیم؟ | Intelligibility, pronunciation, pauses, naturalness and listening test |
| 2026-10-10 | TTS comparison | مقایسهٔ ابزارهای TTS فارسی: کیفیت صدا را کنار هزینه و تأخیر ببینیم | Fixed prompts and measured output, latency and cost |
| 2026-10-11 | TTS self-host | اجرای TTS فارسی به‌صورت self-host؛ از مدل آماده تا فایل صوتی | Runnable sample, resource use and model license check |
| 2026-10-12 | TTS training | آموزش یا فاین‌تیون TTS فارسی: دادهٔ صوتی خوب چه ویژگی‌هایی دارد؟ | Recording and cleanup plan, data splits and pre-training baseline |
| 2026-10-13 | OCR quality | OCR فارسیِ خوب را چطور بسنجیم؟ | Character accuracy, digits, reading order and layout on fixed samples |
| 2026-10-14 | OCR comparison | مقایسهٔ ابزارهای OCR برای سند فارسی با داده و معیار یکسان | Error rate, layout, speed, cost and failure cases |
| 2026-10-15 | OCR self-host | راه‌اندازی OCR فارسی روی زیرساخت خودتان؛ یک نمونهٔ قابل اجرا | Image-to-text run, preprocessing and limitations |
| 2026-10-16 | OCR training | فاین‌تیون OCR فارسی برای سندهای تخصصی؛ از برچسب‌گذاری تا آزمون نهایی | Labeled data, baseline and evaluation on unseen documents |

This dated cycle is mirrored in `apps/bots/blog_automation.py` as
`EDITORIAL_CALENDAR`, with its audience and deliverable fields. Keep entries
tied to a useful developer decision or task; use primary sources and Mirza's
measured results when they exist, and label dataset and measurement limits.

### Reliability and production workflow cycle (2026-10-19 to 2026-11-17)

The next thirty daily proposal dates are configured in `EDITORIAL_CALENDAR`.
They move from model-provider failures through realtime speech, Persian
transcription and summarization, document OCR, API reliability, cost, privacy,
and operational review. Each proposal names its reader and a concrete example;
the admin still approves every article before it is drafted or published.

| Date | Pillar | Article | Concrete deliverable |
| --- | --- | --- | --- |
| 2026-10-19 | LLM reliability | وقتی مدل می‌گوید احراز هویت لازم است، درخواست کاربر را چطور نجات بدهیم؟ | Provider error logging, safe fallback and clear final failure |
| 2026-10-20 | LLM reliability | برای خطای ۴۰۰، ۴۰۲ و ۴۲۹ مدل زبانی چه واکنشی نشان بدهیم؟ | Decision table for retry and fallback |
| 2026-10-21 | Audio formats | فایل صوتی با PCM خام چه فرقی دارد و هر API کدام را می‌خواهد؟ | WAV-to-PCM sample with explicit encoding and sample rate |
| 2026-10-22 | Realtime STT | از WebSocket تا متن نهایی: مسیر گفتار زنده را مرحله‌به‌مرحله ببینیم | Connection, frames, partials, final and close diagram |
| 2026-10-23 | Realtime STT | برای قطع اتصال در تشخیص گفتار زنده، retry امن چه ویژگی‌هایی دارد؟ | Bounded backoff without duplicate text or cost |
| 2026-10-24 | Audio operations | اگر طول فایل صوتی را نمی‌دانیم، زمان انتظار را چطور صادقانه نشان دهیم؟ | Unknown-duration estimate state without guessed numbers |
| 2026-10-25 | Audio operations | وضعیت‌های یک کار رونویسی را طوری طراحی کنیم که گیرکردن پنهان نماند | Queue-to-result job state machine |
| 2026-10-26 | Transcription quality | نام، عدد و واژهٔ انگلیسی در متن فارسی را جداگانه ارزیابی کنیم | Error report grouped by token type |
| 2026-10-27 | Transcription quality | گوینده‌ها را در متن مصاحبه چطور با timestamp قابل‌بررسی نگه داریم؟ | Speaker, time range and transcript output example |
| 2026-10-28 | Transcription UX | ویرایش transcript را از رونویسی اولیه قابل‌تشخیص کنیم | Raw, edited and change-history example |
| 2026-10-29 | Transcription UX | رونویسی فارسی را با عدد و نام درست برای جست‌وجو آماده کنیم | Display text versus normalized search form |
| 2026-10-30 | Summarization reliability | خلاصهٔ ناموفق را با متن خام اشتباه نگیریم | API contract distinguishing failure from source text |
| 2026-10-31 | Summarization quality | چطور خلاصه‌ای بنویسیم که عدد و قید مهم را حذف نکند؟ | Claim, number, uncertainty and conclusion checklist |
| 2026-11-01 | Privacy | قبل از فرستادن صدای کاربر به API، مرز دادهٔ حساس را مشخص کنیم | Data-flow map from receipt through deletion |
| 2026-11-02 | Privacy | متن و فایل صوتی را چه مدت نگه داریم و چه چیزی را حذف کنیم؟ | Retention policy for job, file and transcript |
| 2026-11-03 | Document ingestion | لولهٔ پردازش PDF فارسی را از فایل تا متن قابل‌جست‌وجو طراحی کنیم | PDF extraction, OCR, reading order and error flow |
| 2026-11-04 | Document OCR | پیش‌پردازش تصویر اسکن‌شده کجا به OCR فارسی کمک می‌کند؟ | Controlled rotation, crop and contrast comparison |
| 2026-11-05 | Document layout | ترتیب خواندن ستون‌ها را در صفحهٔ فارسی چطور بررسی کنیم؟ | Multi-column page with regions and ordered text |
| 2026-11-06 | Document layout | جدول فارسی در OCR: چه وقت متن استخراج‌شده دیگر کافی نیست؟ | Rows and columns versus plain-text output |
| 2026-11-07 | Document quality | دقت OCR فارسی را با عددها و شناسه‌ها جداگانه گزارش کنیم | Text, digit, identifier and position error protocol |
| 2026-11-08 | Document quality | برای آزمون OCR فارسی یک مجموعهٔ ارزیابی کوچک اما مفید بسازیم | Diverse test samples held out from training |
| 2026-11-09 | API design | API کار طولانی رونویسی چه اطلاعاتی باید برای پیگیری برگرداند؟ | Job ID, state, estimate and readable error response |
| 2026-11-10 | API reliability | در درخواست تکراری رونویسی، idempotency جلوی چه خطایی را می‌گیرد؟ | Stable retry key and duplicate prevention |
| 2026-11-11 | API reliability | برای محدودیت نرخ API صوت، صف و پاسخ ۴۲۹ را هماهنگ کنیم | Retry-after, bounded queue and retry policy |
| 2026-11-12 | Cost engineering | هزینهٔ هر دقیقهٔ صوت را با خطا و تلاش مجدد حساب کنیم | Cost model including retries and fallback |
| 2026-11-13 | Cost engineering | مدل ارزان‌تر را با هزینهٔ اصلاح خروجی مقایسه کنیم، نه فقط نرخ API | Total cost including human review and errors |
| 2026-11-14 | Observability | برای خطای پردازش صوت، چه چیزی را ثبت کنیم و چه چیزی را نه؟ | Structured job log without sensitive text |
| 2026-11-15 | Observability | سه شاخص ساده برای فهمیدن صف رونویسی سالم است یا در حال انباشته‌شدن | Queue depth, oldest job age and completion rate |
| 2026-11-16 | Failure recovery | کار شکست‌خورده را دوباره اجرا کنیم بدون اینکه هزینه و نتیجه دوبرابر شود | Bounded, idempotent recovery pattern |
| 2026-11-17 | Product decisions | از یک ماه خطای صوت و سند چه چیزی را باید در چرخهٔ بعدی بهتر کنیم؟ | Monthly review based on user impact and observed errors |

The scheduler must never invent a topic when a date is missing from the calendar.
It should send one actionable admin notice for that missing date and resume only
when a plan is configured. Keep the admin approval gate before publication.

## Daily Workflow

1. Research: collect primary sources, release notes, repositories, and concrete examples for the selected topic.
2. Draft the canonical Persian blog article with source links and one reproducible example where relevant.
3. Derive channel drafts from the approved article, never from an independent generation:
   - X: one concise post plus an optional 4-6 post thread.
   - LinkedIn: 150-300 words, conclusion first, one practical takeaway.
   - Telegram: 250-500 words, compact tutorial or curated list, link to the article.
   - Instagram: 6-8 slide carousel script, caption, alt text, and a 30-45 second Reel script.
4. Send one approval bundle to the admin bot with per-channel preview, edit, approve, reject, and schedule actions.
5. Queue approved items per channel, record the external post ID, and retry only idempotent failures.
6. After 24 and 72 hours, collect reach, saves, clicks, comments, and article conversions.

## Implementation Phases

### Phase 1: Draft and approval

- Add a `social_content` async Promptic task triggered only after an article is approved.
- Store a structured draft bundle with channel, copy, media brief, source article URL, status, and version.
- Extend the existing bot approval flow with per-channel and approve-all actions.
- Keep publishing disabled; export approved drafts for manual posting while tone and formats are calibrated.

### Phase 2: Scheduled publishing

- Add channel adapters behind one typed publisher interface.
- Start with Telegram, then LinkedIn and X; add Instagram only after its media and account permissions are verified.
- Use an idempotency key per article, channel, and content version.
- Add a durable queue, bounded retries, dead-letter state, structured logs, health metrics, and admin failure alerts.

### Phase 3: Feedback loop

- Import post metrics at 24 and 72 hours.
- Compare performance by pillar, format, hook, and channel.
- Recommend the next week's mix, but keep topic and publication approval with the admin.

## Definition Of Done

- One approved article produces valid previews for every enabled channel.
- Nothing publishes without explicit admin approval.
- Duplicate callbacks and worker retries cannot create duplicate posts.
- Each published item has a source article, external post ID, audit trail, and measurable outcome.
- A failed channel does not block the remaining approved channels.
