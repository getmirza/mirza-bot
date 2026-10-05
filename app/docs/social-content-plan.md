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
