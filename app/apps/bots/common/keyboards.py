"""Platform-agnostic keyboard definitions."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

from apps.bots.common.models import SavedNote
from apps.bots.common.notes import PAGE_SIZE as NOTES_PAGE_SIZE
from server.config import Settings
from utils.i18n import button, text


@dataclass
class InlineButton:
    """Single inline keyboard button."""

    label: str
    callback_data: str = ""
    url: str = ""


@dataclass
class ReplyButton:
    """Single reply keyboard button."""

    label: str
    request_contact: bool = False


@dataclass
class InlineKeyboard:
    """Platform-neutral inline keyboard layout."""

    rows: list[list[InlineButton]] = field(default_factory=list)


@dataclass
class ReplyKeyboard:
    """Platform-neutral reply keyboard layout."""

    rows: list[list[ReplyButton]] = field(default_factory=list)
    one_time: bool = False


def main_menu_keyboard() -> ReplyKeyboard:
    """Build the main reply keyboard (2x2 layout)."""
    return ReplyKeyboard(
        rows=[
            [
                ReplyButton(button("my_account")),
                ReplyButton(button("buy_credits")),
            ],
            [
                ReplyButton(button("settings")),
                ReplyButton(button("help")),
            ],
            [
                ReplyButton(button("team")),
                ReplyButton(button("pricing")),
            ],
            [
                ReplyButton(button("invite")),
                ReplyButton(button("saved")),
            ],
            [ReplyButton(button("mirza_products")), ReplyButton(button("support"))],
        ],
        # Collapse the menu after a tap so it does not cover the chat and
        # result buttons; the keyboard icon in the input bar reopens it.
        one_time=True,
    )


def mirza_products_keyboard(platform: str) -> InlineKeyboard:
    """Links to the rest of Mirza: the other messenger's bot, the apps, the site."""
    other = "telegram" if platform == "bale" else "bale"
    other_url = Settings.telegram_bot_url if other == "telegram" else Settings.bale_bot_url
    links = [
        (f"product_bot_{other}", other_url),
        ("product_qalam", Settings.qalam_app_url),
        ("product_keyboard", Settings.keyboard_app_url),
        ("product_website", Settings.website_url),
    ]
    return InlineKeyboard(
        rows=[[InlineButton(button(key), url=url)] for key, url in links]
    )


def account_keyboard(platform: str) -> InlineKeyboard:
    """The connect button under the account message."""
    other = "telegram" if platform == "bale" else "bale"
    return InlineKeyboard(
        rows=[[InlineButton(button(f"link_to_{other}"), callback_data="acctlink:new")]]
    )


def link_open_keyboard(target: str, url: str) -> InlineKeyboard:
    """Open the other messenger's bot with the code already filled in."""
    return InlineKeyboard(
        rows=[[InlineButton(button(f"link_open_{target}"), url=url)]]
    )


def link_confirm_keyboard() -> InlineKeyboard:
    """Yes / no under the connect question."""
    return InlineKeyboard(
        rows=[
            [InlineButton(button("link_yes"), callback_data="acctlink:yes")],
            [InlineButton(button("link_no"), callback_data="acctlink:no")],
        ]
    )


def pricing_keyboard() -> InlineKeyboard:
    """Build the inline button that opens the public pricing page."""
    return InlineKeyboard(
        rows=[[InlineButton(button("pricing_open"), url=Settings.pricing_url)]]
    )


def contact_request_keyboard() -> ReplyKeyboard:
    """Build a one-time contact request keyboard."""
    return ReplyKeyboard(
        rows=[[ReplyButton(button("share_contact"), request_contact=True)]],
        one_time=True,
    )


def settings_language_keyboard(
    current_lang: str = "fa", *, message_format: bool = False
) -> InlineKeyboard:
    """Build settings inline keyboard from LANGUAGES data."""
    from apps.bots.common.settings import LANGUAGES

    keyboard = InlineKeyboard(
        rows=[
            [
                InlineButton(
                    f"{'✅ ' if current_lang == lang['code'] else ''}{lang['label']}",
                    callback_data=f"settings:lang:{lang['code']}",
                )
                for lang in LANGUAGES
            ],
            [InlineButton(button("stt_engine"), callback_data="settings:stt:menu")],
            [InlineButton("تأیید پیش از پردازش" if current_lang == "fa" else "Confirm before processing", callback_data="settings:confirm:menu")],
        ]
    )
    if message_format:
        keyboard.rows.append(
            [InlineButton(
                button("message_format", locale=current_lang),
                callback_data="settings:format:menu",
            )]
        )
    return keyboard


def settings_format_keyboard(current: str, locale: str = "fa") -> InlineKeyboard:
    """Build the message shape choice (automatic / rich / classic)."""
    from apps.bots.common.settings import MESSAGE_FORMATS

    rows = [
        [
            InlineButton(
                ("✅ " if value == current else "")
                + button(f"format_{value}", locale=locale),
                callback_data=f"settings:format:{value}",
            )
        ]
        for value in MESSAGE_FORMATS
    ]
    rows.append(
        [InlineButton(button("back", locale=locale), callback_data="settings:lang:menu")]
    )
    return InlineKeyboard(rows=rows)


def settings_stt_keyboard(current_engine: str) -> InlineKeyboard:
    """Build the speech-to-text engine choice (standard / economy)."""
    from apps.bots.common.settings import STT_ENGINES

    rows = [
        [
            InlineButton(
                f"{'✅ ' if engine == current_engine else ''}{button(f'stt_{engine}')}",
                callback_data=f"settings:stt:{engine}",
            )
        ]
        for engine in STT_ENGINES
    ]
    rows.append([InlineButton(button("back"), callback_data="settings:lang:menu")])
    return InlineKeyboard(rows=rows)


# A text this short (about three sentences) cannot be summarized further.
SHORT_TEXT_WORDS = 60


# Sources a meeting minutes can be made from: speech (a recording, a video,
# a YouTube or social video). A written text or a document is not a meeting.
SPEECH_SOURCES = frozenset({"voice", "audio", "video", "youtube"})


def is_speech_source(kind: str | None) -> bool:
    """True when ``kind`` names a spoken source (recording, video, video link)."""
    value = (kind or "").lower()
    return value in SPEECH_SOURCES or value.endswith("_video")


def md_result_keyboard(
    content_type: str,
    media_url: str | None = None,
    docx_url: str | None = None,
    audio_button: bool = False,
    subtitle_button: bool = False,
    result: str = "",
    has_original: bool = True,
    minutes_button: bool = True,
    quiz_button: bool = False,
    outline_button: bool = False,
    highlights_button: bool = False,
    clip_button: bool = False,
    listen_button: bool = False,
) -> InlineKeyboard:
    """
    Build action buttons for OCR/transcribe results.

    A button shows only when it can do something: "full raw text" needs an
    original the shown text was made from, "summarize" needs a text long
    enough to shorten (``result`` empty means unknown: show it), "minutes"
    needs a spoken source, and "quiz" is only for study notes (جزوه) or class
    recordings. "Convert" and
    "save" are not actions on the text, so they share the last row; "listen"
    takes save's place beside convert when it shows.
    """
    rows: list[list[InlineButton]] = []
    if clip_button:
        # The one thing to do with a key-moments result of a video: first.
        rows.append(
            [InlineButton(button("highlight_clip"), callback_data="clip:highlights")]
        )
    if has_original:
        rows.append(
            [InlineButton(button("raw_transcript"), callback_data="action:raw_transcript")]
        )
    if not result or len(result.split()) > SHORT_TEXT_WORDS:
        # Two ways to shorten a text: say it again, or pick its own passages.
        rows.append(
            [
                InlineButton(button("summarize"), callback_data="action:summarize"),
                InlineButton(button("excerpt"), callback_data="action:excerpt"),
            ]
        )
    # Chapters and key moments are the two ways into a recording's times: one row.
    timed_row = []
    if outline_button:
        timed_row.append(
            InlineButton(button("outline"), callback_data="action:outline")
        )
    if highlights_button:
        timed_row.append(
            InlineButton(button("highlights"), callback_data="action:highlights")
        )
    if timed_row:
        rows.append(timed_row)
    # Rewrites of the text, two to a row; translate is last so that a lone
    # button, when the count is odd, is the one that stands on its own best.
    actions = [InlineButton(button("format_notes"), callback_data="action:structure")]
    if minutes_button:
        actions.append(
            InlineButton(button("minutes"), callback_data="action:minutes")
        )
    if quiz_button:
        actions.append(InlineButton(button("quiz"), callback_data="action:quiz"))
    if not result or len(result.split()) > SHORT_TEXT_WORDS:
        actions.append(InlineButton(button("tree"), callback_data="action:tree"))
    actions.append(
        InlineButton(button("translate"), callback_data="action:translate")
    )
    rows.extend(actions[i : i + 2] for i in range(0, len(actions), 2))
    # Things taken out of a video, together: its sound and its subtitles.
    media_row = []
    if audio_button:
        media_row.append(InlineButton(button("get_audio"), callback_data="audio:get"))
    if subtitle_button:
        media_row.append(
            InlineButton(button("get_subtitles"), callback_data="subtitle:menu")
        )
    if media_row:
        rows.append(media_row)
    public_docx_url = public_media_link(docx_url)
    if public_docx_url:
        rows.append([InlineButton("📄 Word (DOCX)", url=public_docx_url)])
    convert = InlineButton(
        button("convert"), callback_data=f"convert:menu:{content_type}"
    )
    save = InlineButton(button("save_note"), callback_data="note:save")
    if listen_button:
        # Half wide, beside «تبدیل»: both give the text in another form.
        listen = InlineButton(button("listen"), callback_data="listen:get")
        rows.append([convert, listen])
        rows.append([save])
    else:
        rows.append([convert, save])
    return InlineKeyboard(rows=rows)


def public_media_link(url: str | None) -> str | None:
    """
    Return a link Telegram accepts in a button, or None.

    The toolkit hands back Media links on the internal address
    (http://media:8000/...). Telegram rejects those in a button with
    BUTTON_URL_INVALID and the whole result message is lost (a 21-page
    OCR result on 2026-10-31), so they are moved to the public site. The
    bot's own MEDIA_BASE_URL is internal too, so the public origin comes
    from VIEWER_BASE_URL (https://getmirza.ir/view -> https://getmirza.ir).
    """
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme == "https" and "." in (parts.hostname or ""):
        return url
    if "/f/" not in parts.path or not parts.path.split("/f/", 1)[1]:
        return None
    site = urlsplit(Settings.viewer_base_url)
    if site.scheme != "https" or "." not in (site.hostname or ""):
        return None
    return f"https://{site.netloc}{parts.path}"


def notes_list_keyboard(
    notes: list[SavedNote], page: int, total: int
) -> InlineKeyboard:
    """One button per saved note (open), plus previous/next paging."""
    rows: list[list[InlineButton]] = []
    for note in notes:
        label = f"⭐ {note.title or text('labels.note_untitled')}"
        if len(label) > 48:
            label = label[:45] + "…"
        rows.append([InlineButton(label, callback_data=f"note:open:{note.uid}")])
    nav: list[InlineButton] = []
    if page > 0:
        nav.append(InlineButton(button("previous"), callback_data=f"note:page:{page - 1}"))
    if (page + 1) * NOTES_PAGE_SIZE < total:
        nav.append(InlineButton(button("next"), callback_data=f"note:page:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboard(rows=rows)


def note_view_keyboard(note_uid: str) -> InlineKeyboard:
    """Actions under an opened note: delete, back to the list."""
    return InlineKeyboard(
        rows=[
            [
                InlineButton(button("delete"), callback_data=f"note:del:{note_uid}"),
                InlineButton(button("back"), callback_data="note:page:0"),
            ]
        ]
    )


def note_delete_confirm_keyboard(note_uid: str) -> InlineKeyboard:
    """Ask before deleting; cancelling returns to the list."""
    return InlineKeyboard(
        rows=[
            [
                InlineButton(
                    button("note_delete_yes"), callback_data=f"note:delc:{note_uid}"
                ),
                InlineButton(button("note_delete_no"), callback_data="note:page:0"),
            ]
        ]
    )


def convert_keyboard(
    content_type: str = "",
    media_url: str | None = None,
    file_id: str | None = None,
    view_callback: bool = True,
    current_format: str | None = None,
    subtitle_button: bool = False,
    tree_buttons: bool = False,
) -> InlineKeyboard:
    """
    Build the conversion and online-view sub-menu keyboard.

    A meaning tree also lists its picture as a file and as a PDF (sharp at any
    zoom), so a big tree can be read without the messenger shrinking it.

    A video result also lists the subtitle file here, next to the other
    output formats, since that is where users look for it.

    Viewer only accepts ``?url=`` (it has no Media API access). Prefer a
    durable Media HTTPS URL button so every click opens the viewer. Never
    pass raw S3/RFS locations or bare ``file_id``.
    """
    _ = file_id  # ownership key stays in metadata; viewer gets media_url only
    rows: list[list[InlineButton]] = []
    if tree_buttons:
        rows.append([
            InlineButton(button("tree_pdf"), callback_data="convert:tree_pdf")
        ])
        rows.append([
            InlineButton(button("tree_png"), callback_data="convert:tree_png")
        ])
    if current_format != "docx":
        rows.append([InlineButton(button("word"), callback_data="convert:docx")])
    if current_format != "md":
        rows.append([
            InlineButton(button("markdown"), callback_data="convert:markdown")
        ])
    if current_format != "pdf":
        rows.append([InlineButton(button("pdf"), callback_data="convert:pdf")])
    if Settings.viewer_base_url:
        if media_url:
            rows.append([
                InlineButton(
                    button("view_online"),
                    url=(
                        f"{Settings.viewer_base_url}"
                        f"?{urlencode({'url': media_url})}"
                    ),
                )
            ])
        elif view_callback:
            rows.append([
                InlineButton(button("view_online"), callback_data="convert:view")
            ])
    if subtitle_button:
        rows.append([
            InlineButton(button("get_subtitles"), callback_data="subtitle:menu")
        ])
    rows.append([InlineButton(button("back"), callback_data="convert:back")])
    return InlineKeyboard(rows=rows)


def products_keyboard(
    products: list[dict],
    page: int,
    total: int,
) -> InlineKeyboard:
    """Build paginated product purchase keyboard."""
    from apps.bots.common.billing import products_per_page

    rows: list[list[InlineButton]] = []
    for product in products:
        uid = product.get("uid", "")
        name = product.get("name") or text("labels.product_default")
        raw = product.get("unit_price", 0)
        try:
            toman = int(raw) // 10
            price = f"{toman:,}"
        except (ValueError, TypeError):
            price = str(raw)
        label = f"{name} — {price} تومان"
        if len(label) > 64:
            label = label[:61] + "…"
        rows.append([InlineButton(label, callback_data=f"buy:{uid}")])

    nav: list[InlineButton] = []
    if page > 0:
        nav.append(
            InlineButton(button("previous"), callback_data=f"products_page:{page - 1}")
        )
    if (page + 1) * products_per_page() < total:
        nav.append(
            InlineButton(button("next"), callback_data=f"products_page:{page + 1}")
        )
    if nav:
        rows.append(nav)
    if not rows:
        # Telegram rejects InlineKeyboardMarkup([]); keep a navigation row.
        rows.append([InlineButton(button("back"), callback_data="menu:purchase")])
    return InlineKeyboard(rows=rows)


def team_menu_keyboard(*, is_personal: bool, is_owner: bool) -> InlineKeyboard:
    """Build the team-workspace menu (create/invite/members/switch)."""
    rows: list[list[InlineButton]] = []
    if is_owner:
        rows.append([
            InlineButton(button("team_invite"), callback_data="team:invite"),
        ])
        rows.append([
            InlineButton(button("team_members"), callback_data="team:members"),
        ])
    elif not is_personal:
        rows.append([
            InlineButton(button("team_members"), callback_data="team:members"),
        ])
    rows.append([
        InlineButton(button("team_create"), callback_data="team:create"),
    ])
    rows.append([
        InlineButton(button("team_switch"), callback_data="team:switch:menu"),
    ])
    return InlineKeyboard(rows=rows)


def team_switch_keyboard(
    *,
    known_workspaces: dict[str, str],
    active_id: str | None,
    usso_uid: str,
) -> InlineKeyboard:
    """Build a keyboard listing personal + known team workspaces to switch into."""
    is_personal_active = not active_id or active_id == usso_uid
    rows: list[list[InlineButton]] = [[
        InlineButton(
            f"{'✅ ' if is_personal_active else ''}{button('team_personal')}",
            callback_data="team:switch:personal",
        )
    ]]
    for workspace_id, name in known_workspaces.items():
        mark = "✅ " if workspace_id == active_id else ""
        rows.append([
            InlineButton(f"{mark}{name}", callback_data=f"team:switch:{workspace_id}")
        ])
    return InlineKeyboard(rows=rows)


def buy_credits_keyboard() -> InlineKeyboard:
    """Build a single-button keyboard that opens the purchase flow."""
    return InlineKeyboard(
        rows=[[InlineButton(button("buy_credits"), callback_data="menu:purchase")]]
    )


def with_topup_cta(
    keyboard: InlineKeyboard | None, locale: str = "fa"
) -> InlineKeyboard:
    """Append the grace-tier top-up button (opens the purchase flow) as a last row."""
    rows = list(keyboard.rows) if keyboard else []
    rows.append([
        InlineButton(button("free_fallback_topup", locale), callback_data="menu:purchase")
    ])
    return InlineKeyboard(rows=rows)


def free_offer_keyboard(ref: str, locale: str = "fa") -> InlineKeyboard:
    """Use the free model for this request, or top up (it then runs by itself)."""
    return InlineKeyboard(
        rows=[
            [InlineButton(button("free_offer_use", locale), callback_data=f"ffo:{ref}")],
            [
                InlineButton(
                    button("free_fallback_topup", locale), callback_data="menu:purchase"
                )
            ],
        ]
    )


def free_choice_keyboard(task_uid: str, locale: str = "fa") -> InlineKeyboard:
    """Run on the free tier or top up, for a transcription waiting on credit."""
    return InlineKeyboard(
        rows=[[
            InlineButton(
                button("free_choice_confirm", locale),
                callback_data=f"ffc:free:{task_uid}",
            ),
            InlineButton(
                button("free_fallback_topup", locale),
                callback_data=f"ffc:charge:{task_uid}",
            ),
        ]]
    )


def replay_task_keyboard(task_uid: str) -> InlineKeyboard:
    """Admin alert button that re-runs a failed task for the user."""
    return InlineKeyboard(
        rows=[[InlineButton("🔁 پردازش دوباره", callback_data=f"replay:{task_uid}")]]
    )
