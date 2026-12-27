"""FastAPI server configuration."""

import dataclasses
import os
from pathlib import Path

import dotenv
from fastapi_mongo_base.core import config

# Always load from repo-root .env (parent of app/), not whatever cwd happens to be.
_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
dotenv.load_dotenv(_ENV_FILE)
dotenv.load_dotenv()  # also allow cwd overrides for local/dev


@dataclasses.dataclass
class Settings(config.Settings):
    """Server config settings."""

    project_name: str = os.getenv("PROJECT_NAME", "pishrun bot")
    base_dir: Path = Path(__file__).resolve().parent.parent
    base_path: str = "/api/bot/v1"

    # Sentry is initialised by utils.sentry_filters.init_sentry (server process
    # only, secret scrubbing, release from the code), so the library's own
    # setup_sentry must not run: it would re-initialise without those hooks.
    sentry_dsn: str | None = None

    mongo_uri: str = os.getenv("MONGO_URI", default="mongodb://localhost:27017/")
    redis_uri: str = os.getenv("REDIS_URI", default="redis://localhost:6379/")

    usso_base_url: str = os.getenv("USSO_BASE_URL", "https://sso.getmirza.ir")
    usso_namespace: str = os.getenv("USSO_NAMESPACE", "bot")
    # Docker-network origin of this bot's API for AI Toolkit callbacks, e.g.
    # http://mirza-bot-app-1:8000. Empty = use the public https://<root_url>.
    internal_webhook_origin: str = os.getenv("INTERNAL_WEBHOOK_ORIGIN", "").rstrip("/")

    coverage_dir: Path = base_dir / "htmlcov"
    currency: str = "IRR"

    # Admin API key used when calling internal services on behalf of a user
    usso_api_key: str | None = os.getenv("USSO_API_KEY")
    admin_chat_id: str | None = os.getenv("ADMIN_CHAT_ID")
    # Who gets the library fields (client_ref, source_url, forward_from, mode)
    # on bot jobs: comma-separated USSO user ids, "*" = everyone, empty = nobody.
    library_users: str = os.getenv("LIBRARY_USERS", "")
    # Who gets the "highlight video" button: USSO user ids, "*" = everyone,
    # empty = nobody. AI Toolkit checks the same list.
    highlight_clip_users: str = os.getenv("HIGHLIGHT_CLIP_USERS", "")
    bale_admin_chat_id: str | None = os.getenv("BALE_ADMIN_CHAT_ID", "2029068767")
    # Where support messages go: "telegram" (default) sends every user's
    # support message to ADMIN_CHAT_ID on Telegram; "same" sends Bale users'
    # messages to BALE_ADMIN_CHAT_ID on Bale instead.
    support_admin_platform: str = (
        os.getenv("SUPPORT_ADMIN_PLATFORM") or "telegram"
    ).strip().lower()
    # The agent service that answers private chats (apps/bots/agent/core.py).
    # Its address, the key the bot shows it, the secret that signs what it may
    # do, and who gets it: USSO user ids, "*" = everyone, empty = nobody.
    agent_core_url: str = os.getenv("AGENT_CORE_URL", "").rstrip("/")
    agent_core_key: str | None = os.getenv("AGENT_CORE_KEY")
    agent_grant_secret: str | None = os.getenv("AGENT_GRANT_SECRET")
    agent_core_users: str = os.getenv("AGENT_CORE_USERS", "")
    # Test instance only: comma-separated messenger ids this bot answers; anyone
    # else is ignored. Empty (production) = everyone.
    only_messenger_ids: str = os.getenv("ONLY_MESSENGER_IDS", "")
    # Founder's hello to new users (bots/common/outreach.py).
    outreach_enabled: bool = (os.getenv("OUTREACH_ENABLED") or "").lower() == "true"
    # The reminder also goes, once, to users from before the founder messages.
    outreach_winback: bool = (os.getenv("OUTREACH_WINBACK") or "").lower() == "true"
    # Anyone may ask for a look at the reminders (/reminders); for a test bot.
    outreach_preview: bool = (os.getenv("OUTREACH_PREVIEW") or "").lower() == "true"
    blog_automation_url: str = os.getenv(
        "BLOG_AUTOMATION_URL", "http://mirza-blog:4321/blog/api/automation/publish"
    )
    blog_automation_token: str | None = os.getenv("BLOG_AUTOMATION_TOKEN")
    # Must be an id from AI Toolkit's GET /openai/v1/models?capability=image
    # ("<provider>/<source id>"). The OpenRouter route is used because the
    # direct-OpenAI image models depend on a separate provider key.
    blog_image_model: str = (
        os.getenv("BLOG_IMAGE_MODEL") or "openrouter/openai/gpt-5-image-mini"
    )
    blog_image_user_id: str = os.getenv("BLOG_IMAGE_USER_ID", "blog-automation")
    # Warn the admin this many days before the editorial calendar has a gap.
    blog_calendar_lookahead_days: int = int(
        os.getenv("BLOG_CALENDAR_LOOKAHEAD_DAYS") or "7"
    )

    # Unified AI Toolkit API. It owns AI task execution and AI usage billing.
    ai_toolkit_base_url: str = os.getenv(
        "AI_TOOLKIT_BASE_URL", "https://getmirza.ir/api/ai/v1"
    )
    media_base_url: str = os.getenv(
        "MEDIA_BASE_URL", "https://getmirza.ir/api/media/v1"
    )
    ai_api_key: str | None = os.getenv("AI_API_KEY")
    # Dedicated key for the append-only Mirza event API in AI Toolkit.
    mirza_events_api_key: str | None = os.getenv("MIRZA_EVENTS_API_KEY")
    caption_classifier_model: str = os.getenv(
        "CAPTION_CLASSIFIER_MODEL", "openai/gpt-5.6-luna"
    )
    # Light model that names delivered result files by topic.
    title_model: str = os.getenv("TITLE_MODEL", "openai/gpt-5.6-luna")
    # Judges finished conversations for the user's outcome (apps/ai/friction.py).
    friction_judge_model: str = os.getenv(
        "FRICTION_JUDGE_MODEL", "openai/gpt-5.6-luna"
    )
    media_api_key: str | None = os.getenv("MEDIA_API_KEY")
    shop_api_key: str | None = os.getenv("SHOP_API_KEY") or os.getenv("AI_API_KEY")
    saas_api_key: str | None = os.getenv("SAAS_API_KEY") or os.getenv("AI_API_KEY")
    webhook_api_key: str | None = (
        os.environ["WEBHOOK_API_KEY"]
        if "WEBHOOK_API_KEY" in os.environ
        else os.getenv("AI_API_KEY")
    )
    # Key for POST /billing/purchase-charged only, so the shop never holds the
    # broader webhook key. Unset means the route refuses every caller.
    purchase_notify_api_key: str | None = os.getenv("PURCHASE_NOTIFY_API_KEY")
    # Key for POST /releases/artifact (CI → admin chat). Unset refuses all.
    release_notify_api_key: str | None = os.getenv("RELEASE_NOTIFY_API_KEY")
    # Stage only: a non-empty value gives messenger ids a throwaway USSO identity
    # (new user and zero balance per value), so the stage bot never touches the
    # real account. Empty in production.
    stage_identity_salt: str = os.getenv("STAGE_IDENTITY_SALT", "")
    usso_user_cache_ttl_seconds: int = int(
        os.getenv("USSO_USER_CACHE_TTL_SECONDS", "600")
    )
    # Pre-task waits (Telegram download / Media upload) must keep the
    # "processing..." message alive; poller progress only starts after submit.
    # Absolute ceiling for *receiving* the file from the messenger — not for
    # OCR/transcribe processing. Default allows multi-GB transfers on slow links
    # (e.g. ~2GiB). Separately, idle timeout aborts Telethon cross-DC hangs
    # where ExportAuthorization never progresses (no progress_callback bytes).
    status_heartbeat_seconds: int = int(os.getenv("STATUS_HEARTBEAT_SECONDS", "30"))
    # Telegram Bot API 10.1 rich messages (sendRichMessage). Definitive rejection
    # falls back to the HTML/file path. The documented
    # size limit is in UTF-8 bytes, not characters, and Persian is ~2 bytes/char,
    # so the cap is bytes with a margin below the 32,768 reported for the API.
    telegram_rich_enabled: bool = os.getenv("TELEGRAM_RICH_MESSAGES", "1") == "1"
    telegram_rich_max_bytes: int = int(os.getenv("TELEGRAM_RICH_MAX_BYTES", "30000"))
    # Telegram/Bale typing actions expire after a few seconds; refresh
    # until the in-flight work (or pending Toolkit task) finishes.
    typing_keepalive_seconds: float = float(
        os.getenv("TYPING_KEEPALIVE_SECONDS", "3")
    )
    file_download_timeout_seconds: int = int(
        os.getenv("FILE_DOWNLOAD_TIMEOUT_SECONDS", "7200")
    )
    file_download_idle_timeout_seconds: int = int(
        os.getenv("FILE_DOWNLOAD_IDLE_TIMEOUT_SECONDS", "90")
    )
    file_download_max_attempts: int = int(
        os.getenv("FILE_DOWNLOAD_MAX_ATTEMPTS", "3")
    )
    # Notes-first for long audio/video, retaining the raw transcript.
    # Root Compose enables this; keep an explicit switch for operational rollback.
    auto_structure_enabled: bool = os.getenv("AUTO_STRUCTURE_ENABLED", "0") == "1"
    # One boundary for "long" voice/audio/video: over it the first
    # delivery is structured notes, and task files and reports count it as a
    # long voice. YouTube links have their own boundary.
    voice_long_min_seconds: int = int(os.getenv("VOICE_LONG_MIN_SECONDS", "300"))
    youtube_long_min_seconds: int = int(
        os.getenv("YOUTUBE_LONG_MIN_SECONDS", "600")
    )
    # Admin DM if a user request stays unanswered this long (pending or silence).
    unanswered_watchdog_seconds: int = int(
        os.getenv("UNANSWERED_WATCHDOG_SECONDS", "600")
    )
    # Periodic digest: are content requests actually getting real answers?
    needs_digest_seconds: int = int(
        os.getenv("NEEDS_DIGEST_SECONDS", str(3 * 60 * 60))
    )
    needs_lookback_hours: int = int(os.getenv("NEEDS_LOOKBACK_HOURS", "24"))

    # Viewer base URL for long MD results
    viewer_base_url: str = os.getenv("VIEWER_BASE_URL", "https://getmirza.ir/view")

    # Public pricing page
    pricing_url: str = os.getenv("PRICING_URL", "https://getmirza.ir/pricing")

    # Public links of Mirza's bots and apps, shown in the bot.
    telegram_bot_url: str = os.getenv("TELEGRAM_BOT_URL", "https://t.me/mirzabenevisbot")
    bale_bot_url: str = os.getenv("BALE_BOT_URL", "https://ble.ir/mirzabenevis_bot")
    website_url: str = os.getenv("WEBSITE_URL", "https://getmirza.ir")
    qalam_app_url: str = os.getenv(
        "QALAM_APP_URL", "https://getmirza.ir/app/beta/mirza-qalam.apk"
    )
    keyboard_app_url: str = os.getenv(
        "KEYBOARD_APP_URL", "https://getmirza.ir/app/beta/keyboard/mirza-keyboard.apk"
    )

    # Shop and SaaS service URLs
    shop_base_url: str = os.getenv("SHOP_BASE_URL", "https://getmirza.ir/api/shop/v1")
    shop_catalog_tenant: str = os.getenv(
        "SHOP_CATALOG_TENANT", "0197f464-46c8-72a1-8b23-0819b8622a0c"
    )
    saas_base_url: str = os.getenv("SAAS_BASE_URL", "https://getmirza.ir/api/saas/v1")

    # Telegram uses Kurigram (Pyrogram fork). Bale uses telebot + getUpdates polling.
    telegram_api_id: int = int(os.getenv("TELEGRAM_API_ID", "0"))
    telegram_api_hash: str | None = os.getenv("TELEGRAM_API_HASH")
    # Updates missed while the bot was down are caught up on start; messages
    # older than this are skipped (logged) instead of answered hours late.
    telegram_catchup_max_age_hours: float = float(
        os.getenv("TELEGRAM_CATCHUP_MAX_AGE_HOURS", "6")
    )

    # Sleep between Bale getUpdates cycles (each cycle uses long-poll timeout=10s).
    polling_interval_seconds: float = float(os.getenv("POLLING_INTERVAL_SECONDS", "2"))
    # A single failed long-poll is a WARNING; this many consecutive failures, or
    # this long without a successful poll, is reported once as an ERROR.
    bale_poll_outage_failures: int = int(os.getenv("BALE_POLL_OUTAGE_FAILURES", "5"))
    bale_poll_outage_seconds: float = float(
        os.getenv("BALE_POLL_OUTAGE_SECONDS", "120")
    )
    # Lifespan shutdown budget for the bot runtime (in-flight updates, pollers,
    # watchdogs, client sessions), after uvicorn's GRACEFUL_SHUTDOWN_SECONDS.
    background_shutdown_seconds: float = float(
        os.getenv("BACKGROUND_SHUTDOWN_SECONDS", "5")
    )

    # Bot UX knobs (None → module defaults in apps/bots/common/*).
    products_per_page: int | None = (
        int(os.environ["PRODUCTS_PER_PAGE"]) if os.getenv("PRODUCTS_PER_PAGE") else None
    )

    @classmethod
    def get_log_config(
        cls,
        console_level: str = "INFO",
        log_format: str | None = None,
        **kwargs: object,
    ) -> dict[str, object]:
        """Return a logging configuration dictionary for the server."""
        # Every line is redacted (bot tokens, presigned URL signatures),
        # including formatted tracebacks of HTTP errors that embed the URL.
        from utils.redaction import RedactingJsonFormatter

        # Parent passes "json" or "text", not a logging format string.
        resolved_format = log_format or getattr(cls, "log_format", "json")
        if resolved_format == "json":
            formatter: dict[str, object] = {"()": RedactingJsonFormatter}
        else:
            formatter = {
                "class": "utils.redaction.RedactingTextFormatter",
                "format": (
                    "[{levelname} {name} : {filename}:{lineno} : {asctime} "
                    "-> {funcName:10}] {message}"
                ),
                "style": "{",
            }
        log_config = {
            "formatters": {
                "standard": formatter,
            },
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "level": console_level,
                    "formatter": "standard",
                },
                "file": {
                    "class": "logging.FileHandler",
                    "level": "INFO",
                    "formatter": "standard",
                    "filename": "logs/app.log",
                },
            },
            "loggers": {
                "": {
                    "handlers": [
                        "console",
                        "file",
                    ],
                    "level": console_level,
                    "propagate": True,
                },
            },
            "version": 1,
        }
        return log_config
