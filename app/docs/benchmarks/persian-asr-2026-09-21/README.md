# Persian ASR Benchmark Sandbox

این پوشه محل اجرای آزمایش است، نه محل نگهداری credential یا داده‌ی خصوصی.

## ورودی لازم

برای هر نمونه یک فایل صوتی فارسی ۵ تا ۱۰ دقیقه‌ای و متن مرجع verbatim لازم است:

```text
audio/<sample-id>.wav
references/<sample-id>.txt
```

فایل‌ها باید در `manifest.json` ثبت شوند. قبل از اجرای سرویس‌ها، `python run_benchmark.py validate` خطاهای مسیر، مدت و نبود متن مرجع را گزارش می‌کند.

## مسیر اجرا

```bash
python run_benchmark.py validate
python run_benchmark.py run --providers openai,soniox,speechmatics,elevenlabs,gemini,grok,whisper,qwen,shenava
python evaluate.py results/raw.jsonl results/scored.jsonl
```

هر رکورد نتیجه شامل provider، model، sample، timestamp، duration، status، latency، متن خام و خطای احتمالی است. مقدار ناموجود `null` است و عدد حدسی وارد گزارش نمی‌شود.

## وضعیت فعلی

در اجرای ۲۱ سپتامبر هیچ audio/reference فارسی واجد شرایط در workspace موجود نبود؛ بنابراین اجرای عددی عمداً متوقف می‌شود تا داده‌ی معتبر وارد شود.
