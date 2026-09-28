# راهنمای انتخاب سرویس تبدیل گفتار فارسی به متن در سال ۲۰۲۶

> آخرین بررسی: ۲۰ سپتامبر ۲۰۲۶. قیمت‌ها و قابلیت‌ها بر اساس مستندات رسمی در این تاریخ‌اند و باید پیش از خرید دوباره بررسی شوند.

## چکیده

برای تبدیل گفتار فارسی به متن دیگر یک برنده مطلق نداریم. انتخاب خوب به نوع صوت بستگی دارد: فایل یا صدای زنده، مکالمه تلفنی یا پادکست، یک گوینده یا جلسه چندنفره، و این‌که داده اجازه خروج از زیرساخت شما را دارد یا نه.

اگر هدف شروع سریع یک بنچمارک ابری باشد، ترکیب `Grok Voice Transcribe 2.0`، `Soniox`، `ElevenLabs Scribe v2`، `Speechmatics`، `OpenAI` و `Gemini 3.5 Transcribe` پوشش خوبی از بازار می‌دهد. `Shenava` هم باید به‌عنوان خط مبنای فارسی و خودمیزبان حضور داشته باشد. برای کامل‌تر شدن تصویر، `Deepgram Nova-3`، `Google Cloud Chirp 3` و `Amazon Transcribe` نیز ارزش ورود به مرحله نخست آزمایش را دارند.

هیچ ادعای بازاریابی جای بنچمارک فارسی روی داده واقعی شما را نمی‌گیرد. رتبه‌بندی انگلیسی، میانگین چندزبانه یا یک عدد WER روی دیتاست تمیز، پاسخگوی لهجه، گفتار محاوره‌ای، نام‌های ایرانی، عدد و تاریخ، هم‌پوشانی صدا و ترکیب فارسی و انگلیسی نیست.

---

## اول مسئله را درست تعریف کنیم

«متن کردن صدا» دست‌کم سه محصول متفاوت است:

1. **رونویسی فایل:** فایل کامل در اختیار مدل است و معمولاً بهترین دقت، نشانه‌گذاری و تفکیک گوینده را می‌دهد.
2. **رونویسی زنده:** متن موقت حین صحبت می‌آید و بعد نهایی می‌شود. تأخیر و پایداری متن به‌اندازه دقت مهم‌اند.
3. **مدل خودمیزبان:** هزینه API حذف می‌شود، اما هزینه GPU یا CPU، عملیات، مقیاس‌پذیری و نگهداری به تیم منتقل می‌شود.

به همین دلیل، مقایسه یک API زنده با مدل آفلاین فقط با WER منصفانه نیست.

## جمع‌بندی سریع سرویس‌ها

| گزینه | فارسی مستند | فایل | زنده | تفکیک گوینده | زمان‌بندی واژه | هزینه ورودی | هزینه خروجی | سلف‌هاست | برداشت اولیه |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| Grok Voice Transcribe 2.0 | بله، `fa` | بله | بله | بله | بله | فایل ۰٫۱۰ و زنده ۰٫۲۰ دلار بر ساعت صوت | در قیمت رونویسی | خیر | تازه، بسیار ارزان و از نظر امکانات کامل؛ حتماً روی فارسی سخت آزموده شود |
| ElevenLabs Scribe v2 | بله، `fas` | بله | بله | فایل: تا ۳۲ گوینده | بله | فایل ۰٫۲۲ و زنده ۰٫۳۹ دلار بر ساعت صوت | در قیمت رونویسی | خیر | محصول پخته با موجودیت‌یابی و واژگان راهنما؛ تأخیر اعلامی زنده حدود ۱۵۰ ms |
| Soniox | بله، `fa` | بله | بله | بله | توکن‌محور | فایل ۰٫۱۰ و زنده ۰٫۱۲ دلار بر ساعت صوت | در حالت پایه داخل قیمت؛ قابلیت‌های token-based جدا بررسی شوند | خیر | قیمت جذاب، متن موقت، context و endpointing قوی |
| Speechmatics | بله، `fa` | بله | بله | بله | بله | Pro از حدود ۰٫۱۲۹ دلار بر ساعت صوت | در قیمت رونویسی | گزینه سازمانی/قراردادی؛ عمومی نیست | کنترل خوب روی تأخیر؛ partial معمولاً زیر ۵۰۰ ms و final قابل تنظیم از ۰٫۷ تا ۴ s |
| OpenAI | بله؛ خانواده Whisper و ورودی چندزبانه | بله | بله | فقط مدل فایل مخصوص | محدود به مدل/حالت | وابسته به مدل؛ زنده ۰٫۰۱۷ دلار بر دقیقه صوت | در endpoint تخصصی داخل قیمت؛ در مدل چندوجهی ممکن است token جدا باشد | Whisper: بله؛ مدل‌های API: خیر | اکوسیستم و prompting قوی؛ قابلیت‌ها و صورت‌حساب میان مدل‌ها یکسان نیست |
| Gemini 3.5 Transcribe | بله، `fa-IR` | بله | بله | فقط فایل | فقط فایل | وابسته به مدل، مدت صوت یا audio token | وابسته به مدل و text token | خیر | ۸۵+ زبان، code-switching و واژگان سفارشی؛ بعضی قابلیت‌ها با هم ناسازگارند |
| Shenava-1 | فارسی‌محور | بله | بله، در exportهای مشخص | خیر، به‌صورت داخلی | بسته به پیاده‌سازی | هزینه CPU/GPU، انرژی و عملیات | هزینه تولید متن جدا ندارد | بله؛ آفلاین و edge | بهترین گزینه برای خط مبنای باز، آفلاین و حریم خصوصی |

«در قیمت رونویسی» یعنی متن خروجی هزینه جداگانه ندارد؛ به معنی رایگان بودن کل درخواست نیست. «نامشخص» یا «وابسته به مدل» نیز نباید در محاسبات صفر در نظر گرفته شود. قیمت‌ها شامل تخفیف حجمی، مالیات، انتقال داده، نگهداری زیرساخت خودمیزبان یا قابلیت‌های افزوده نیستند.

## بررسی گزینه‌های اصلی

### Grok Voice Transcribe 2.0

نسخه دوم در ۱۸ سپتامبر ۲۰۲۶ معرفی شده و قرار است جای نسخه اول را در همان API بگیرد. فارسی در فهرست رسمی با کد `fa` آمده است. API فایل تا ۵۰۰ MB می‌پذیرد و WebSocket برای صدای زنده دارد. متن موقت تقریباً هر ۵۰۰ ms قابل دریافت است و endpointing، تشخیص پایان نوبت، تفکیک گوینده، حداکثر هشت کانال، timestamp واژه و حداکثر ۱۰۰ کلیدواژه ارائه می‌شوند.

نقطه جذاب Grok قیمت است: ۰٫۱۰ دلار برای هر ساعت فایل و ۰٫۲۰ دلار برای هر ساعت استریم، با diarization و timestamp و keyterm در همان قیمت. با این حال، نمودارهای معرفی نسخه ۲ عمدتاً نتایج تجمیعی یا داده‌های داخلی‌اند؛ از آن‌ها نمی‌توان کیفیت فارسی را استنتاج کرد. این سرویس یک نامزد جدی است، نه برنده از پیش تعیین‌شده.

### ElevenLabs Scribe v2

Scribe v2 و نسخه Realtime هر دو بیش از ۹۰ زبان دارند و فارسی صریحاً در فهرست آمده است. نسخه فایل timestamp واژه، تفکیک تا ۳۲ گوینده، تشخیص موجودیت و تا ۱۰۰۰ term برای biasing ارائه می‌کند. قیمت عمومی فعلی ۰٫۲۲ دلار بر ساعت برای فایل و ۰٫۳۹ دلار بر ساعت برای Realtime است؛ entity detection و keyterm prompting ممکن است هزینه جداگانه داشته باشند.

ElevenLabs برای محتوایی که نام، برند، محصول و موجودیت زیاد دارد جذاب است. ادعای تأخیر حدود ۱۵۰ ms مربوط به سرویس Realtime است و باید با تعریف مستقل TTFT و latency نهایی خودمان سنجیده شود.

### Soniox

Soniox یک مدل واحد را برای بیش از ۶۰ زبان، از جمله فارسی، در API فایل و زنده عرضه می‌کند. هر token زمان شروع و پایان دارد، diarization در هر دو حالت موجود است و context ساختاریافته می‌تواند شامل موضوع، نام گوینده، متن زمینه و اصطلاحات تخصصی باشد.

قیمت اعلامی ۰٫۱۰ دلار بر ساعت فایل و ۰٫۱۲ دلار بر ساعت زنده است. در کاربرد زنده باید دو خروجی را جدا سنجید: token موقت سریع و token نهایی. فعال کردن endpoint detection پاسخ را سریع‌تر می‌کند، اما خود Soniox هشدار می‌دهد که ممکن است کمی از دقت واژه و دقت diarization کم کند.

### Speechmatics

Speechmatics فارسی را با کد `fa` در مدل‌های Standard و Enhanced پشتیبانی می‌کند و فایل، Realtime، timestamp، confidence و diarization گوینده یا کانال دارد. partialها معمولاً زیر ۵۰۰ ms می‌آیند. برای final می‌توان `max_delay` را بین ۰٫۷ تا ۴ ثانیه تنظیم کرد؛ تأخیر کمتر ممکن است دقت و قالب‌بندی عدد را کاهش دهد.

قیمت Pro در صفحه عمومی از حدود ۰٫۱۲۹ دلار بر ساعت شروع می‌شود و بعد از ۵۰۰ ساعت در ماه تخفیف حجمی دارد. در بنچمارک باید Standard و Enhanced جدا ثبت شوند؛ نام سرویس بدون نام مدل نتیجه قابل بازتولید نمی‌دهد.

### OpenAI: یک نام، چند مسیر متفاوت

برای فایل‌های ضبط‌شده، مستندات فعلی شروع با `gpt-transcribe` را پیشنهاد می‌کنند. برای diarization مدل `gpt-4o-transcribe-diarize` وجود دارد. timestamp واژه در مسیر کلاسیک `whisper-1` مستند شده است. برای صدای زنده نیز `gpt-live-transcribe` و `gpt-realtime-whisper` مطرح‌اند؛ مدل زنده دوم با ۰٫۰۱۷ دلار بر دقیقه قیمت‌گذاری شده است.

این تفاوت‌ها مهم‌اند: `gpt-live-transcribe` طبق مستندات فعلی word timestamp، speaker label یا confidence نمی‌دهد. بنابراین «GPT» نباید یک ردیف مبهم در گزارش نهایی باشد؛ هر model ID و endpoint باید ردیف مستقل داشته باشد. فارسی در خانواده Whisper مستند است و در ورودی چندزبانه جدید نیز باید کد زبان مورد انتظار در درخواست قفل شود.

### Gemini 3.5 Transcribe

مدل جدید `gemini-3.5-transcribe` فارسی را با `fa-IR` و بیش از ۸۵ زبان دیگر پشتیبانی می‌کند. در فایل، تشخیص تغییر زبان، diarization، timestamp واژه و custom vocabulary دارد. مدل زنده با شناسه جداگانه عرضه می‌شود.

محدودیت مهم این است که امکانات روی هم جمع نمی‌شوند: در فایل، timestamp با custom vocabulary ناسازگار است؛ diarization نیز با custom vocabulary سازگار نیست. حالت زنده timestamp واژه و diarization ندارد و هر session حداکثر ۱۰ دقیقه است. فایل تا یک ساعت پذیرفته می‌شود، اما با timestamp یا diarization سقف به ۳۰ دقیقه می‌رسد. این موارد باید در طراحی harness رعایت شوند.

### Shenava-1

Shenava یک خانواده متن‌باز و فارسی‌محور با مجوز Apache-2.0 است. مدل پرچم‌دار Koochik حدود ۱۱۴ میلیون پارامتر و معماری FastConformer Hybrid RNNT/CTC دارد. WER منتشرشده آن روی `visualears-golden-6669` برابر ۷٫۴۹٪ و روی `FLEURS-fa` برابر ۱۰٫۶۴٪ است. مدل میانی Rizeh با ۳۲ میلیون پارامتر به‌ترتیب ۱۲٫۱۱٪ و ۱۴٫۴۵٪ گزارش شده است.

برای اجرا exportهای متنوع وجود دارد: NeMo، ONNX، sherpa-onnx، Core ML و tract. نسخه tract streaming اجرای cache-aware واقعی دارد؛ فایل INT4 آن ۱۳۸ MB است و اندازه‌گیری منتشرشده برای FP32 روی x86 حدود ۸۳٫۹ ms به ازای chunk ۱٫۱۲ ثانیه‌ای، یعنی RTF حدود ۰٫۰۷۵، بوده است. این عدد سخت‌افزارمحور است و باید روی ماشین بنچمارک دوباره اندازه‌گیری شود.

مزیت Shenava کنترل کامل داده، امکان آفلاین و قابلیت fine-tune است. ضعف آن این است که diarization، مقیاس‌گذاری، monitoring و API production را باید خودمان بسازیم. همچنین WER منتشرشده فقط با همان normalization مرجع قابل مقایسه است.

### Whisper و fine-tuneهای فارسی

Whisper هنوز باید یک خانواده مستقل در گزارش باشد، نه فقط نام یک API قدیمی. حداقل این مسیرها باید جدا آزمایش شوند:

- مدل رسمی `large-v3`
- مدل رسمی `large-v3-turbo`
- اجرای `faster-whisper` با CTranslate2
- `nezamisafa/whisper-persian-v4`
- `vhdm/whisper-large-fa-v1`

دو مورد آخر در تصویر Persian ASR Triple Threat حضور دارند. در snapshot بررسی‌شده، `whisper-persian-v4` امتیاز ترکیبی ۹٫۰۴ و `whisper-large-fa-v1` امتیاز ۹٫۶۳ گرفته‌اند؛ کمتر بهتر است. این نتیجه نشان می‌دهد fine-tune فارسی ارزش آزمایش دارد، اما نتیجه به segmentation، decoding، normalization و دیتاست بسیار حساس است. پژوهش مستقل روی ۱۰ ساعت محتوای فارسی YouTube نیز نشان داده که تغییر روش قطعه‌بندی می‌تواند WER را به‌شکل معناداری جابه‌جا کند. بنابراین باید مدل و pipeline را با هم نام‌گذاری کنیم.

### Qwen3-ASR

Qwen3-ASR یک خانواده متن‌باز با مجوز Apache-2.0 در اندازه‌های ۰٫۶ و ۱٫۷ میلیارد پارامتر است. فارسی `fa` در فهرست رسمی ۵۲ زبان و گویش آمده و یک مدل واحد inference فایل و streaming را پشتیبانی می‌کند. استریم فعلاً در پیاده‌سازی رسمی به backend مبتنی بر vLLM وابسته است.

در snapshot فعلی Persian ASR Triple Threat فقط `Qwen3-ASR-0.6B` آزمایش شده و با امتیاز ۴۴٫۷۴ پایین‌تر از fine-tuneهای فارسی Whisper و Shenava قرار گرفته است. این یک علامت هشدار برای فارسی است، نه رد کل خانواده: نسخه ۱٫۷B، نسخه جدید Hugging Face، decoding و prompt زبان باید جدا آزمایش شوند. ادعای throughput رسمی در concurrency بالا نیز با latency تک‌درخواست یا realtime factor روی سخت‌افزار ما یکسان نیست.

## تصویری که می‌خواهیم بسازیم

نمودار نمونه از پروژه [Persian ASR Triple Threat](https://huggingface.co/spaces/Reza2kn/PersianASR-TrippleThreat) می‌آید. این پروژه ۲۰ مدل را با محور افقی سرعت decode و محور عمودی امتیاز خطا روی مقیاس لگاریتمی نشان می‌دهد، خانواده مدل‌ها را رنگ می‌کند، اندازه حباب را به تعداد پارامتر می‌دهد و مرز Pareto را رسم می‌کند.

امتیاز Triple Threat برابر است با ۶۰٪ معیار معنایی `S³`، بیست درصد WER و بیست درصد CER. هر ستون نیز به‌طور مساوی از VisualEars6669 و FLEURS-fa Full ساخته می‌شود. این طراحی برای دیدن trade-off عالی است، اما چهار محدودیت دارد:

1. وزن ۶۰/۲۰/۲۰ یک تصمیم محصولی است و حقیقت عمومی نیست.
2. سرعت مدل محلی، latency سرویس ابری و مرورگر دقیقاً هم‌معنا نیستند.
3. دو دیتاست، همه کاربردهای تلفن، جلسه، code-switching و صدای طولانی را پوشش نمی‌دهند.
4. کیفیت pipeline، segmentation و normalization می‌تواند به‌اندازه خود مدل مهم باشد.

نسخه Mirza همین زبان بصری را حفظ می‌کند، ولی فیلتر use case، داده خام قابل دانلود، confidence interval، هزینه و سه view مستقل خواهد داشت: ارزیابی خودمان، بازخورد جامعه و بنچمارک عمومی.

## گزینه‌های دیگری که باید وارد دور مقدماتی شوند

### Deepgram Nova-3

Nova-3 اکنون فارسی `fa` را در مدل عمومی خود پشتیبانی می‌کند و برای batch و streaming، نویز، چندگوینده و صدای دور طراحی شده است. قیمت عمومی Nova-3 Multilingual حدود ۰٫۰۰۵۲ دلار در دقیقه، نزدیک ۰٫۳۱۲ دلار در ساعت، ذکر شده است. Deepgram به‌دلیل API پخته و سابقه realtime ارزش اندازه‌گیری دارد، حتی اگر قیمتش از گزینه‌های تازه بیشتر باشد.

### Google Cloud Speech-to-Text با Chirp 3

Chirp 3 فارسی ایران را با `fa-IR` پشتیبانی می‌کند، اما در وضعیت Preview. فایل کوتاه، batch و streaming موجودند. diarization در Chirp 3 فقط برای مجموعه محدودی از زبان‌ها مستند شده و فارسی در فهرست آن نیست. این گزینه را نباید با Gemini یکی گرفت؛ محصول، API، مدل و قیمت‌گذاری جدا دارد.

### Amazon Transcribe

Amazon Transcribe فارسی `fa-IR` را در batch و streaming پشتیبانی می‌کند. با این حال، جدول رسمی برای فارسی پشتیبانی از number transcription، acronym، custom language model، redaction و Call Analytics را نشان نمی‌دهد. مزیت اصلی برای تیمی است که از قبل روی AWS است و عملیات و قرارداد یکپارچه می‌خواهد.

### Azure Speech

Azure Speech نیز `fa-IR` را در فهرست زبان‌های Speech-to-Text دارد و batch و realtime ارائه می‌کند. قیمت وابسته به region و قرارداد است و صفحه عمومی بدون انتخاب منطقه عدد قابل اتکای واحدی نمی‌دهد. آن را به‌عنوان گزینه سازمانی نگه می‌داریم، اما نه بدون ثبت region و SKU در نتایج.

### Whisper خودمیزبان

خانواده Whisper به‌دلیل اکوسیستم بزرگ و اجرای محلی یک baseline اصلی است. ضعف آن مصرف محاسباتی، latency استریم و پراکندگی کیفیت fine-tuneهای جامعه است. فقط مدل‌هایی باید وارد گزارش شوند که model card، مجوز، hash و داده ارزیابی روشن دارند.

## پیشنهاد برای مرحله بنچمارک

دور نخست را با این ۱۰ مسیر اجرا کنیم:

1. Grok Voice Transcribe 2.0 در حالت فایل و زنده
2. ElevenLabs Scribe v2 و Scribe v2 Realtime
3. Soniox Async و Realtime
4. Speechmatics Enhanced در Batch و Realtime
5. OpenAI `gpt-transcribe`، مدل diarize و مدل زنده به‌صورت جدا
6. Gemini 3.5 Transcribe در فایل و Live
7. Shenava Koochik در حالت offline و streaming
8. Deepgram Nova-3
9. Google Cloud Chirp 3
10. Amazon Transcribe

برای مدل‌های باز نیز این variantها مستقل ثبت می‌شوند: Qwen3-ASR در اندازه‌های ۰٫۶B و ۱٫۷B، Whisper رسمی، faster-whisper و fine-tuneهای فارسی منتخب.

سه سناریوی خروجی جدا لازم است: بهترین کیفیت فایل، بهترین تجربه زنده و بهترین گزینه خصوصی یا خودمیزبان. یک جدول امتیاز کل، این سه تصمیم متفاوت را پنهان می‌کند.

## منابع رسمی

- [xAI Speech to Text](https://docs.x.ai/developers/model-capabilities/audio/speech-to-text)
- [معرفی Grok Voice Transcribe 2.0](https://x.ai/news/grok-voice-transcribe-2)
- [ElevenLabs Speech to Text](https://elevenlabs.io/docs/overview/capabilities/speech-to-text)
- [قیمت API در ElevenLabs](https://elevenlabs.io/pricing/api)
- [زبان‌های Soniox](https://soniox.com/docs/stt/concepts/supported-languages)
- [رونویسی زنده Soniox](https://soniox.com/docs/stt/rt/real-time-transcription)
- [قیمت Soniox](https://soniox.com/pricing)
- [زبان‌های Speechmatics](https://docs.speechmatics.com/speech-to-text/languages)
- [مدل‌های Speechmatics](https://docs.speechmatics.com/speech-to-text/models)
- [قیمت Speechmatics](https://www.speechmatics.com/pricing)
- [راهنمای Speech to Text در OpenAI](https://developers.openai.com/api/docs/guides/speech-to-text)
- [رونویسی زنده OpenAI](https://developers.openai.com/api/docs/guides/realtime-transcription)
- [قیمت API در OpenAI](https://openai.com/api/pricing/)
- [Gemini 3.5 Transcribe](https://ai.google.dev/gemini-api/docs/models/gemini-3.5-transcribe)
- [قیمت Gemini API](https://ai.google.dev/gemini-api/docs/pricing)
- [مجموعه Shenava](https://huggingface.co/collections/PersianML/shenava)
- [Shenava Koochik](https://huggingface.co/PersianML/Shenava-Koochik-v1.0)
- [Shenava tract streaming](https://huggingface.co/PersianML/Shenava-Koochik-v1.0-tract-streaming)
- [Persian ASR Triple Threat](https://huggingface.co/spaces/Reza2kn/PersianASR-TrippleThreat)
- [مخزن رسمی Qwen3-ASR](https://github.com/QwenLM/Qwen3-ASR)
- [مخزن رسمی Whisper](https://github.com/openai/whisper)
- [پژوهش اثر segmentation بر Whisper فارسی](https://aclanthology.org/2026.silkroadnlp-1.13/)
- [زبان‌ها و مدل‌های Deepgram](https://developers.deepgram.com/docs/models-languages-overview)
- [Google Cloud Chirp 3](https://docs.cloud.google.com/speech-to-text/docs/models/chirp-3)
- [زبان‌های Amazon Transcribe](https://docs.aws.amazon.com/transcribe/latest/dg/supported-languages.html)
