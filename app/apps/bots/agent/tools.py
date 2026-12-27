"""
The tool catalog of the command agent.

Every button, menu entry and setting of the bot is a tool here. A tool is
either a *button* (the agent sends the same callback data the button would, on
the result message it was aimed at, so the same code runs) or *direct* (a
small function in ``runner``). The model only picks a name and arguments; this
table says what is allowed, what it needs and what must be confirmed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from apps.bots.common import settings
from apps.bots.common.subtitle_export import LANGUAGES as SUBTITLE_LANGUAGES
from apps.bots.common.subtitle_export import ORIGINAL

# «orig» is the language the source speaks; the others are translations.
SUBTITLE_CHOICES = (ORIGINAL, *SUBTITLE_LANGUAGES)
UI_LANGUAGES = tuple(item["code"] for item in settings.LANGUAGES if "code" in item)


@dataclass(frozen=True, slots=True)
class Arg:
    """One argument: a free text, or one of ``choices``."""

    description: str
    choices: tuple[str, ...] = ()
    required: bool = True


@dataclass(frozen=True, slots=True)
class Tool:
    """One thing the agent may do."""

    name: str
    description: str
    group: str
    needs_target: bool = False
    # Ask yes/no first: heavy work, or something that cannot be undone.
    confirm: bool = False
    args: dict[str, Arg] = field(default_factory=dict)
    # Callback data of the button this tool presses, from (args, target id).
    button: Callable[[dict[str, str], str], str] | None = None


def _fixed(data: str) -> Callable[[dict[str, str], str], str]:
    return lambda _args, _target: data


def _by_language(prefix: str) -> Callable[[dict[str, str], str], str]:
    return lambda args, target: f"{prefix}{args['language']}:{target}"


_LANG_ARG = Arg(
    "Subtitle language: orig = the language spoken, or a translation", SUBTITLE_CHOICES
)

CATALOG: dict[str, Tool] = {
    tool.name: tool
    for tool in (
        # --- content (works on a result or a file the user pointed at)
        Tool(
            "summarize",
            "Summarize the target.",
            "content",
            True,
            button=_fixed("action:summarize"),
        ),
        Tool(
            "structure",
            "Turn the target into study notes (جزوه).",
            "content",
            True,
            button=_fixed("action:structure"),
        ),
        Tool(
            "minutes",
            "Make meeting minutes from the target.",
            "content",
            True,
            button=_fixed("action:minutes"),
        ),
        Tool(
            "quiz",
            "Make a quiz from the target.",
            "content",
            True,
            button=_fixed("action:quiz"),
        ),
        Tool(
            "outline",
            "Make a chapter outline (سرفصل) of the target.",
            "content",
            True,
            button=_fixed("action:outline"),
        ),
        Tool(
            "highlights",
            "List the key moments of the target as text.",
            "content",
            True,
            button=_fixed("action:highlights"),
        ),
        Tool(
            "raw_transcript",
            "Send the full unedited transcript of the target.",
            "content",
            True,
            button=_fixed("action:raw_transcript"),
        ),
        Tool(
            "translate",
            "Translate the target (the bot picks the language from the text).",
            "content",
            True,
            button=_fixed("action:translate"),
        ),
        # --- output
        Tool(
            "convert_docx",
            "Give the target as a Word file.",
            "output",
            True,
            button=_fixed("convert:docx"),
        ),
        Tool(
            "convert_pdf",
            "Give the target as a PDF file.",
            "output",
            True,
            button=_fixed("convert:pdf"),
        ),
        Tool(
            "convert_markdown",
            "Give the target as a Markdown file.",
            "output",
            True,
            button=_fixed("convert:markdown"),
        ),
        Tool(
            "subtitle_file",
            "Give the subtitle file (SRT) of a video or audio target.",
            "output",
            True,
            args={"language": _LANG_ARG},
            button=_by_language("sub:"),
        ),
        Tool(
            "subtitle_video",
            "Give the video with subtitles burned in (heavy).",
            "output",
            True,
            True,
            {"language": _LANG_ARG},
            _by_language("subv:"),
        ),
        Tool(
            "extract_audio",
            "Give the sound track of a video target.",
            "output",
            True,
            button=_fixed("audio:get"),
        ),
        Tool(
            "highlight_clip",
            "Cut a short video of the key moments (heavy).",
            "output",
            True,
            True,
            button=_fixed("clip:highlights"),
        ),
        Tool(
            "read_aloud",
            "Read the target aloud as voice.",
            "output",
            True,
            button=_fixed("listen:get"),
        ),
        Tool(
            "convert_all_pdf",
            "Give SEVERAL or ALL of the results already delivered in this chat "
            "as PDF files («همه‌ی جزوه‌ها را پی‌دی‌اف کن»). kind: notes = جزوه, "
            "summaries = خلاصه, all = everything.",
            "output",
            args={"kind": Arg("Which results", ("notes", "summaries", "all"))},
        ),
        Tool(
            "merge_files",
            "Join several files or results the user sent into ONE file: «ادغام کن», "
            "«این دو تا جزوه رو یکی کن», «به انتهای اون اضافه کن», «همه رو تو یه "
            "فایل بذار». The bot then asks which ones and in which order.",
            "output",
        ),
        # --- the user's library (every file they sent before)
        Tool(
            "ask_files",
            "Answer a question from the files the user sent earlier (their notes, "
            "voices, books): 'کدوم جزوه‌ام درباره‌ی … بود', 'توی فایل‌هام درباره‌ی … "
            "چی گفته'. Not for general knowledge.",
            "library",
        ),
        # --- notes
        Tool(
            "save_note",
            "Save the target in the user's saved notes.",
            "notes",
            True,
            button=_fixed("note:save"),
        ),
        Tool("list_notes", "Show the user's saved notes.", "notes"),
        # --- settings
        Tool(
            "set_language",
            "Change the bot's language for the user.",
            "settings",
            args={"language": Arg("Language code", UI_LANGUAGES)},
        ),
        Tool(
            "set_stt_engine",
            "Change the speech-to-text engine.",
            "settings",
            args={"engine": Arg("Engine", tuple(settings.STT_ENGINES))},
        ),
        Tool("show_settings", "Open the settings screen.", "settings"),
        # --- account
        Tool("balance", "Show the user's coin balance and account.", "account"),
        Tool("pricing", "Show prices.", "account"),
        Tool("purchase_link", "Give the link to buy coins (never pays).", "account"),
        Tool("team", "Open the team menu.", "account"),
        Tool("invite_friends", "Show the invite-friends link and rewards.", "account"),
        # --- support
        Tool("help", "Explain what the bot can do.", "support"),
        Tool("version", "Show the bot version.", "support"),
        # --- memory (what the agent keeps about the user)
        Tool(
            "remember",
            "Keep a lasting preference or fact the user stated about themselves.",
            "memory",
            args={"memory": Arg("The note, short, in the user's words")},
        ),
        Tool("show_memory", "Show what the agent remembers about the user.", "memory"),
        Tool(
            "forget",
            "Forget one remembered note by its number.",
            "memory",
            args={"number": Arg("Number from the memory list")},
        ),
        Tool(
            "forget_all",
            "Forget everything remembered about the user.",
            "memory",
            confirm=True,
        ),
    )
}

# Menu entries a direct tool opens: tool name -> the bot's own menu action key.
MENU_TOOLS = {
    "list_notes": "saved",
    "show_settings": "settings",
    "balance": "balance",
    "pricing": "pricing",
    "purchase_link": "purchase",
    "team": "team",
    "invite_friends": "invite",
    "help": "help",
    "version": "version",
}


def validate_args(tool: Tool, raw: object) -> dict[str, str] | None:
    """Return clean string arguments, or None when one is missing or not allowed."""
    given = raw if isinstance(raw, dict) else {}
    clean: dict[str, str] = {}
    for name, spec in tool.args.items():
        value = given.get(name)
        if value is None or str(value).strip() == "":
            if spec.required:
                return None
            continue
        value = str(value).strip()
        if spec.choices and value not in spec.choices:
            return None
        clean[name] = value
    return clean


def catalog_for_prompt() -> str:
    """Render the catalog as the model sees it: one line per tool."""
    lines = []
    for tool in CATALOG.values():
        params = ", ".join(
            f"{name}" + (f" in {{{'|'.join(spec.choices)}}}" if spec.choices else "")
            for name, spec in tool.args.items()
        )
        needs = " [needs a result or file]" if tool.needs_target else ""
        lines.append(f"- {tool.name}({params}): {tool.description}{needs}")
    return "\n".join(lines)
