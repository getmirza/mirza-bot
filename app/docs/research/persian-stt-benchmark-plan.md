# پروتکل بنچمارک تبدیل گفتار فارسی به متن

> نسخه ۱.۰، ۲۰ سپتامبر ۲۰۲۶

## هدف

این بنچمارک باید سه سؤال را مستقل جواب دهد:

1. کدام سرویس برای فایل فارسی دقیق‌تر و اقتصادی‌تر است؟
2. کدام سرویس برای caption یا voice agent زنده سریع‌تر و پایدارتر است؟
3. کدام مدل برای داده حساس و اجرای خودمیزبان مناسب‌تر است؟

نتیجه نباید فقط یک رتبه کلی باشد. برای هر سناریو یک Pareto frontier از کیفیت، latency و هزینه منتشر می‌شود.

## سه لایه گزارش

هر گزارش نهایی سه بخش دارد و داده این بخش‌ها با هم مخلوط نمی‌شود:

1. **نظر Mirza:** نتیجه آزمایش تکرارپذیر خودمان، تجربه integration، failure analysis و پیشنهاد محصولی.
2. **صدای جامعه:** تجربه‌های دست‌اول کاربران در Telegram، X، LinkedIn و Reddit با لینک، تاریخ، زبان، use case و نوع حساب.
3. **بنچمارک‌های عمومی:** نتایج منتشرشده همراه نام دیتاست، نسخه مدل، metric، سخت‌افزار و امکان بازتولید.

اگر این سه منبع اختلاف داشتند، اختلاف گزارش می‌شود؛ رأی اکثریت یا امتیاز ترکیبی نباید آن را پنهان کند.

## اصل آزمایش

- همه سرویس‌ها دقیقاً همان audio bytes را دریافت می‌کنند؛ resampling مشترک و ثبت‌شده است.
- model ID، API version، region، timestamp آزمایش و تمام پارامترها ذخیره می‌شوند.
- هر فایل حداقل سه بار برای latency اجرا می‌شود؛ کیفیت از یک خروجی deterministic یا خروجی نخست سنجیده می‌شود.
- warm و cold run جدا هستند.
- فایل و streaming دو track مستقل‌اند.
- نتیجه موقت و نتیجه نهایی در streaming جدا ذخیره می‌شوند.
- credential، متن خصوصی و فایل دارای PII وارد artifact عمومی نمی‌شوند.

## دیتاست پیشنهادی

مجموعه اصلی حداقل ۱۰ ساعت و ۱۰۰۰ utterance داشته باشد. برای confidence interval قابل اتکا، تعداد گوینده از طول یک فایل مهم‌تر است.

| برش | سهم | نمونه |
|---|---:|---|
| گفتار تمیز تک‌گوینده | ۱۵٪ | کتاب، استودیو، سخنرانی |
| محاوره روزمره | ۲۰٪ | پیام صوتی و گفت‌وگو |
| جلسه چندنفره | ۱۵٪ | نوبت‌گیری و هم‌پوشانی صدا |
| تلفن ۸ kHz | ۱۵٪ | پشتیبانی مشتری |
| نویز و صدای دور | ۱۰٪ | خیابان، خودرو، اتاق بازتاب‌دار |
| لهجه و تنوع جغرافیایی | ۱۰٪ | چند منطقه و گروه سنی |
| فارسی و انگلیسی مخلوط | ۱۰٪ | فناوری، نام محصول و کد |
| عدد، تاریخ، پول و شناسه | ۵٪ | شماره تلفن، مبلغ، ایمیل |

برای هر نمونه metadata زیر لازم است:

- نوع کانال و sample rate
- SNR تقریبی
- تعداد گوینده و بازه‌های هم‌پوشانی
- لهجه، جنسیت و بازه سنی با رضایت و به‌شکل غیرقابل شناسایی
- domain و سطح دشواری
- متن verbatim، speaker turn و word alignment برای subset زمان‌بندی

داده train یا public benchmark شناخته‌شده سرویس‌ها نباید تنها منبع باشد. یک test set خصوصی و کور برای جلوگیری از آلودگی لازم است.

## نرمال‌سازی فارسی

دو score کیفیت منتشر می‌شود:

1. **Raw:** خروجی دقیق سرویس، شامل نشانه‌گذاری و شکل عدد.
2. **Normalized:** پس از pipeline ثابت و متن‌باز نرمال‌سازی.

pipeline نرمال‌سازی باید این تصمیم‌ها را صریح کند:

- یکسان‌سازی `ي/ی` و `ك/ک`
- حذف اعراب و کشیده
- سیاست نیم‌فاصله
- یکسان‌سازی رقم فارسی، عربی و لاتین
- سیاست علائم نگارشی
- نگاشت صورت گفتاری و نوشتاری عدد فقط در metric مخصوص ITN
- حفظ واژه‌های انگلیسی و code-switching

نرمال‌سازی نباید خطای معنایی را پنهان کند. برای مثال تبدیل «پانزده» به «پنجاه» همچنان خطاست.

## معیارهای اصلی

### ۱. کیفیت متن

- **WER:** معیار اصلی واژه‌ای، به‌صورت micro و macro.
- **CER:** برای فارسی ضروری است چون جدانویسی و نیم‌فاصله WER را ناپایدار می‌کنند.
- **Entity WER:** خطا روی نام شخص، برند، محل، مبلغ، تاریخ، شماره و اصطلاح تخصصی.
- **Code-switch WER:** خطا روی segmentهای فارسی، انگلیسی و مرز تغییر زبان.
- **Punctuation F1:** نقطه، ویرگول و علامت سؤال.
- **ITN accuracy:** عدد، تاریخ، ساعت، پول، تلفن، ایمیل و URL به‌صورت exact match و slot F1.
- **Hallucination rate:** واژه تولیدشده روی سکوت یا موسیقی، بر حسب واژه در ساعت.
- **Deletion rate:** مهم برای صدای ضعیف و گفتار سریع؛ جدا از WER گزارش شود.

WER خام و normalized هر دو همراه bootstrap confidence interval در سطح گوینده منتشر شوند.

### ۲. Time to First Token

برای فایل:

`TTFT = زمان دریافت نخستین byte یا event متن - زمان ارسال request`

برای زنده:

`TTFT_stream = زمان دریافت نخستین token متن - زمان شروع نخستین گفتار`

هر دو به‌صورت p50، p90، p95 و p99 گزارش شوند. اگر endpoint فایل فقط پاسخ کامل می‌دهد، TTFT با زمان کل برابر است و باید همین موضوع نوشته شود.

### ۳. ریل‌تایم بودن

یک برچسب بله یا خیر کافی نیست. این موارد ثبت شوند:

- پشتیبانی رسمی WebSocket یا gRPC streaming
- partial و final مستقل
- نرخ revision متن موقت
- endpointing یا end-of-turn
- قابلیت ادامه session و سقف مدت آن
- backpressure و رفتار reconnect
- پشتیبانی PCM، Opus و تلفن ۸ kHz

**Revision rate** برابر درصد tokenهای نمایش‌داده‌شده است که پیش از final تغییر می‌کنند. تجربه‌ای که TTFT عالی ولی متن پرنوسان دارد، الزاماً بهتر نیست.

### ۴. زمان پردازش کل

برای فایل:

`E2E = زمان دریافت پاسخ نهایی - زمان شروع upload`

زمان upload، queue و inference در صورت امکان جدا شوند. برای فایل ۳۰ ثانیه، ۵ دقیقه، ۳۰ دقیقه و ۶۰ دقیقه آزمون مستقل لازم است.

برای streaming، **finalization latency** اندازه‌گیری شود:

`Final latency = زمان دریافت final - زمان پایان واژه یا utterance در صوت`

### ۵. سرعت و throughput

- **RTF:** زمان پردازش تقسیم بر طول صوت؛ کمتر از ۱ یعنی سریع‌تر از realtime.
- **Audio hours per wall-clock hour:** معکوس RTF برای یک worker.
- **Sustained throughput:** ساعت صوت پردازش‌شده در ساعت با concurrency ثابت.
- **Concurrency at SLO:** بیشترین هم‌زمانی پیش از شکستن p95 latency یا error budget.
- **Queueing curve:** تغییر p95 latency در concurrencyهای ۱، ۵، ۱۰، ۲۵ و ۵۰.

برای مدل خودمیزبان، نوع CPU/GPU، RAM/VRAM، precision، batch size، runtime و توان مصرفی ثبت شوند.

## معیارهای تکمیلی ضروری

### تفکیک گوینده

- **DER** با اجزای miss، false alarm و confusion
- **JER** برای مقایسه جلسات
- صحت تعداد گوینده
- speaker-attributed WER یا **SA-WER**

### زمان‌بندی

- median و p95 خطای شروع و پایان واژه بر حسب ms
- subtitle segment boundary error
- coverage: چند درصد واژه‌ها timestamp معتبر دارند

### پایداری و قابلیت اطمینان

- success rate و خطا به تفکیک 4xx، 5xx، timeout و disconnect
- retry amplification
- cold-start frequency
- طولانی‌ترین session موفق
- rate limit و رفتار throttling

### هزینه واقعی

- دلار به ازای ساعت صوت موفق
- هزینه ورودی صوت بر اساس دقیقه، ساعت یا audio token
- هزینه ورودی متنی برای prompt، context و واژگان راهنما
- هزینه خروجی متن بر اساس text token یا کاراکتر، در صورت جدا بودن
- هزینه featureهای اضافه مانند diarization، keyterm و entity detection
- هزینه retry، idle stream، storage و egress
- برای self-host: amortized compute، عملیات و ظرفیت رزرو
- **Cost at quality target:** کمترین هزینه برای رسیدن به آستانه WER مشخص

در dataset هزینه، این فیلدها مستقل ذخیره شوند:

```json
{
  "audio_input_cost_usd": 0.0,
  "text_input_cost_usd": 0.0,
  "text_output_cost_usd": 0.0,
  "feature_cost_usd": 0.0,
  "infrastructure_cost_usd": 0.0,
  "egress_cost_usd": 0.0,
  "total_cost_usd": 0.0,
  "pricing_unit": "audio_hour|audio_minute|token|request|self_hosted",
  "pricing_source": "url",
  "pricing_captured_at": "timestamp"
}
```

مقدار ناموجود باید `null` باشد، نه صفر. هزینه خروجی «included» نیز به‌صورت یک وضعیت جدا ثبت شود تا با خروجی رایگان یا قیمت منتشرنشده اشتباه نشود.

### حریم خصوصی و عملیات

- محل پردازش و data residency
- retention پیش‌فرض و امکان حذف
- استفاده یا عدم استفاده از داده برای آموزش
- encryption، DPA، SOC 2، ISO 27001 و HIPAA در صورت نیاز
- on-prem یا VPC deployment
- امکان self-host کامل، managed private deployment یا فقط API عمومی
- مجوز مدل، محدودیت استفاده تجاری و دسترسی به وزن‌ها
- observability، SLA، version pinning و اطلاع‌رسانی تغییر مدل

### قابلیت کنترل

- language hint
- custom vocabulary یا keyterm biasing
- prompt/context
- custom model یا fine-tuning
- profanity، filler word و formatting controls
- تفکیک کانال و تعداد کانال

## طراحی track فایل

برای هر سرویس دو configuration اجرا شود:

- **Default:** تنظیمات توصیه‌شده سازنده، بدون واژگان اختصاصی.
- **Adapted:** همان فهرست حداکثر ۱۰۰ اصطلاح و context یکسان، تا حدی که API اجازه می‌دهد.

خروجی مورد انتظار هر run:

```json
{
  "run_id": "uuid",
  "provider": "provider",
  "model": "exact-model-id",
  "mode": "batch",
  "region": "region",
  "request_started_at": "timestamp",
  "first_text_at": "timestamp-or-null",
  "completed_at": "timestamp",
  "audio_duration_ms": 0,
  "http_status": 200,
  "transcript": "...",
  "words": [],
  "speakers": [],
  "usage": {},
  "config": {}
}
```

## طراحی track زنده

صوت با cadence واقعی و chunk ثابت، مثلاً ۱۰۰ ms، ارسال شود. ارسال سریع‌تر از زمان واقعی latency واقعی محصول را مخدوش می‌کند.

رویدادهای خام بدون بازنویسی ذخیره شوند:

```json
{
  "run_id": "uuid",
  "audio_clock_ms": 0,
  "wall_clock_ms": 0,
  "event_type": "partial|final|endpoint|error",
  "text": "...",
  "provider_payload": {}
}
```

سه preset لازم است:

- **Caption:** کمترین TTFT و partial فعال
- **Voice agent:** endpointing فعال و تمرکز بر finalization latency
- **Accurate realtime:** تأخیر مجاز بیشتر برای final دقیق‌تر

## تحلیل آماری

- unit تحلیل کیفیت، گوینده یا فایل است؛ واژه‌ها مستقل فرض نشوند.
- ۹۵٪ confidence interval با paired bootstrap روی گوینده محاسبه شود.
- مقایسه سرویس‌ها paired باشد؛ همه روی همان نمونه‌ها اجرا شوند.
- outlier حذف نشود مگر با قانون از پیش ثبت‌شده.
- failure به‌عنوان داده گزارش شود، نه این‌که run موفق جایگزین آن شود.
- اختلاف کمتر از CI به‌عنوان مساوی عملی گزارش شود.

## امتیازدهی پیشنهادی

یک امتیاز واحد فقط داخل هر use case ساخته شود:

| کاربرد | کیفیت | latency | throughput | هزینه | diarization/timing | privacy/ops |
|---|---:|---:|---:|---:|---:|---:|
| فایل محتوا | ۴۵٪ | ۱۰٪ | ۱۵٪ | ۱۵٪ | ۱۰٪ | ۵٪ |
| کپشن زنده | ۳۰٪ | ۳۵٪ | ۱۰٪ | ۱۰٪ | ۱۰٪ | ۵٪ |
| voice agent | ۲۵٪ | ۴۰٪ | ۱۰٪ | ۱۰٪ | ۵٪ | ۱۰٪ |
| داده حساس | ۳۰٪ | ۱۰٪ | ۱۰٪ | ۱۰٪ | ۵٪ | ۳۵٪ |

قبل از دیدن نتایج، وزن‌ها قفل و منتشر شوند. علاوه بر امتیاز، داده خام و نمودار Pareto نیز منتشر شوند تا وزن‌دهی سلیقه‌ای نتیجه را پنهان نکند.

## نمودار Landscape

خروجی اصلی مشابه Persian ASR Triple Threat است، با این قرارداد:

- محور افقی: throughput یا clips per second روی مقیاس log؛ برای track زنده، نمودار جدا با p95 final latency.
- محور عمودی: quality score روی مقیاس log؛ پایین‌تر بهتر است.
- رنگ: خانواده مدل یا hosted/self-hosted.
- شکل: مدل باز، API بسته یا مرورگر/سیستم‌عامل.
- اندازه حباب: پارامتر برای مدل باز و هزینه هر هزار ساعت برای API؛ این دو در legend جدا نمایش داده شوند.
- خط: Pareto frontier کیفیت در برابر سرعت.
- tooltip: WER، CER، Entity WER، S³ یا semantic score، هزینه، مدل، commit و تاریخ.
- پنل کناری: رتبه کیفیت، رتبه realtime و رتبه value به‌صورت مستقل.

مدل‌های ابری و محلی در نمودار مشترک فقط وقتی نمایش داده می‌شوند که تعریف زمان یکسان باشد. در غیر این صورت دو facet مستقل داریم. latency شبکه هرگز با decode time محلی بدون برچسب مقایسه نمی‌شود.

حداقل چهار نمودار منتشر می‌شود:

1. کیفیت در برابر سرعت فایل
2. کیفیت در برابر final latency زنده
3. کیفیت در برابر هزینه
4. کیفیت در برابر مصرف حافظه یا اندازه مدل برای self-hosted

## پروتکل صدای جامعه

گزارش اجتماعی sentiment خام نیست؛ مجموعه‌ای قابل ممیزی از تجربه‌های دست‌اول است.

### دامنه جست‌وجو

- Telegram: گروه‌ها و کانال‌های فنی فارسی با پیام public یا پیام ارسالی با رضایت
- X: پست، reply و thread دارای تجربه استفاده
- LinkedIn: پست مهندسی، گزارش محصول و comment تخصصی
- Reddit: thread و comment در انجمن‌های speech، ML، local models و زبان فارسی

### شرط ورود یک شاهد

- لینک یا شناسه پایدار و تاریخ داشته باشد.
- مدل یا سرویس مشخص باشد.
- use case یا نمونه صوت تا حد ممکن معلوم باشد.
- تجربه دست‌اول از بازنشر و ادعای تبلیغاتی جدا شود.
- وابستگی نویسنده به vendor ثبت شود.
- متن حذف‌شده یا private بدون اجازه نقل نشود.

### کدگذاری

هر شاهد با این schema ذخیره شود:

```json
{
  "platform": "reddit|x|linkedin|telegram",
  "url_or_message_id": "...",
  "published_at": "timestamp",
  "captured_at": "timestamp",
  "author_type": "user|developer|vendor|unknown",
  "provider": "...",
  "model": "...",
  "use_case": "meeting|voice-note|call|caption|agent|other",
  "language_condition": ["fa", "fa-en", "accent", "noise"],
  "claim": "...",
  "sentiment": "positive|mixed|negative",
  "evidence_level": "sample|numbers|narrative",
  "conflict_of_interest": "..."
}
```

خروجی شامل تعداد mention نیست مگر API و sampling قابل اتکا باشد. به‌جای «۷۰٪ کاربران راضی‌اند»، themeها، شواهد مخالف، نمونه‌های قابل بررسی و میزان اطمینان گزارش می‌شوند. حداقل دو پژوهشگر باید subset مشترکی را کدگذاری کنند و توافق آن‌ها ثبت شود.

## پروتکل بنچمارک عمومی

هر عدد عمومی با این metadata وارد می‌شود:

- benchmark و split دقیق
- زبان و domain
- metric و normalizer
- model ID، revision و decoding config
- نوع segmentation
- سخت‌افزار، precision و batch size برای سرعت
- network/region برای API
- self-reported یا independently reproduced
- تاریخ اجرا و لینک artifact خام

سطح اعتبار:

- **A:** کد، prediction خام، dataset revision و محیط بازتولید موجود است.
- **B:** روش و داده روشن است، ولی artifact کامل یا بازتولید مستقل ندارد.
- **C:** فقط جدول یا ادعای vendor است.

نتایج سطوح مختلف در یک میانگین ادغام نمی‌شوند.

## گیت قبولی برای Mirza

اعداد اولیه‌اند و باید با نیاز محصول نهایی شوند:

- WER normalized روی کل داده حداکثر ۱۲٪
- Entity WER حداکثر ۱۵٪
- hallucination روی سکوت کمتر از ۰٫۵ واژه در ساعت
- TTFT زنده در p95 کمتر از ۵۰۰ ms
- finalization latency در p95 کمتر از ۱٫۵ s برای voice agent
- error rate کمتر از ۰٫۵٪ در بار هدف
- هزینه مؤثر کمتر از ۰٫۵۰ دلار برای هر ساعت صوت

## شکل گزارش نهایی

گزارش عمومی شامل این artifactها باشد:

1. نسخه dataset و دستورالعمل annotation
2. config کامل هر provider بدون secret
3. commit hash کد harness و normalization
4. CSV یا Parquet خروجی metricها
5. event log زنده با داده ناشناس یا synthetic
6. نمودار WER در برابر هزینه
7. نمودار WER در برابر p95 final latency
8. breakdown بر اساس domain، نویز، لهجه، جنسیت، طول و code-switching
9. failure analysis با نمونه‌های واقعی و دسته‌بندی خطا
10. تاریخ آزمایش و model ID دقیق برای مقابله با model drift

## تصمیم اجرایی

مرحله بعدی ساخت adapterهای یک‌شکل برای providerها و قفل کردن dataset است. ابتدا track فایل روی ۶۰ دقیقه داده smoke اجرا می‌شود تا ناسازگاری خروجی و هزینه کشف شود؛ سپس بنچمارک کامل فقط برای adapterهای سالم اجرا خواهد شد.
