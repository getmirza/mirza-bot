"""Classify attachment captions as instructions or descriptive metadata."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Literal

from apps.ai.clients import CompletionClient
from server.config import Settings

logger = logging.getLogger(__name__)

CaptionKind = Literal["instruction", "metadata"]


@dataclass(frozen=True, slots=True)
class CaptionClassification:
    """The normalized caption and the decision path used for it."""

    kind: CaptionKind
    caption: str
    source: Literal["empty", "heuristic", "llm", "fallback", "forwarded", "long"]


_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_PERSIAN_INSTRUCTION_RE = re.compile(
    r"(?<!\w)(?:"
    r"خلاصه|ترجمه|استخراج|توضیح|تحلیل|بررسی|"
    r"بگو|بده|بنویس|درست\s+کن|تبدیل\s+کن|چیست|چیه|چی"
    r")(?!\w)",
)
_ENGLISH_INSTRUCTION_RE = re.compile(
    r"\b(?:"
    r"summari[sz]e|translate|extract|explain|analy[sz]e|review|"
    r"tell\s+me|give\s+me|what|who|why|how|can\s+you|could\s+you|please"
    r")\b",
    re.IGNORECASE,
)
# Question marks that are not leftovers from stripped URL query strings.
_QUESTION_RE = re.compile(r"[؟?]")
_METADATA_SIGNAL_RE = re.compile(
    r"(?:"
    r"کلاس(?:\s+درس)?|جلسه|موضوع\s*:|عنوان\s*:|یادداشت|"
    r"سخنران\s*:|گوینده\s*:|تلگرام|اینستاگرام|instagram|telegram|"
    r"سوره|آیه|تفسیر|"
    r"lecture|lesson|session|meeting|topic\s*:|title\s*:|notes?\s*:|"
    r"speaker\s*:"
    r")|"
    r"(?<!\w)@[A-Za-z0-9_]{3,}",
    re.IGNORECASE,
)
_DATE_RE = re.compile(
    r"(?:\b\d{4}[/-]\d{1,2}[/-]\d{1,2}\b|"
    r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b|"
    r"\b\d{1,2}\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|"
    r"may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|"
    r"nov(?:ember)?|dec(?:ember)?)\s+\d{2,4}\b)",
    re.IGNORECASE,
)
# A caption this long is a message in its own right (a note to friends, a post
# draft), not an order for the file; short messages are answered, long ones are
# content to process first.
LONG_CAPTION_CHARS = 300
_KIND_RE = re.compile(r'"kind"\s*:\s*"(instruction|metadata)"', re.IGNORECASE)


# "Just write it out" requests on a voice (Case C, group_reply_chain.md). They
# contain instruction verbs (بنویس/بده), so without this gate the heuristic
# would send the transcript through an LLM instead of delivering it as-is.
_POLITE = r"(?:لطفا|لطفاً|لطفن|please)"
_TRANSCRIBE_REQUEST_RE = re.compile(
    rf"^(?:{_POLITE}\s*)?"
    r"(?:(?:اینو|این\s*(?:رو|را)|این|ویس(?:\s*(?:و|رو|را))?|صدا(?:\s*(?:رو|را))?)\s*)?"
    r"(?:بنویس(?:ش)?|تایپ(?:ش)?\s*کن|پیاده(?:\s*اش|ش)?\s*کن|ترنسکرایب(?:ش)?\s*کن|"
    r"به\s*متن\s*تبدیل(?:ش)?\s*کن|متن(?:ش)?(?:\s*(?:و|رو|را))?(?:\s*(?:بنویس|بده|کن))?|"
    r"transcri(?:be|pt)(?:\s+(?:this|it))?)"
    rf"(?:\s*{_POLITE})?$",
    re.IGNORECASE,
)


def is_transcription_request(caption: str | None) -> bool:
    """Return True when a caption only asks for the plain transcript."""
    normalized = (
        (caption or "")
        .replace("‌", " ")
        .replace("ي", "ی")
        .replace("ك", "ک")
        .strip()
        .rstrip(".!،")
        .strip()
    )
    return not normalized or bool(_TRANSCRIBE_REQUEST_RE.match(normalized))


def is_long_caption(caption: str | None) -> bool:
    """Return True when a caption is too long to be an order for its file."""
    return len((caption or "").strip()) >= LONG_CAPTION_CHARS


def _strip_urls(caption: str) -> str:
    """Remove http(s) URLs so query-string ``?`` is not treated as a question."""
    return _URL_RE.sub(" ", caption)


def _heuristic_kind(caption: str) -> CaptionKind | None:
    analysis = _strip_urls(caption)
    if (
        _QUESTION_RE.search(analysis)
        or _PERSIAN_INSTRUCTION_RE.search(analysis)
        or _ENGLISH_INSTRUCTION_RE.search(analysis)
    ):
        return "instruction"

    if _METADATA_SIGNAL_RE.search(analysis) or _DATE_RE.search(analysis):
        return "metadata"
    return None


def _parse_llm_kind(response: str) -> CaptionKind:
    candidate = response.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```(?:json)?\s*", "", candidate, flags=re.IGNORECASE)
        candidate = re.sub(r"\s*```$", "", candidate)

    try:
        payload = json.loads(candidate)
    except (json.JSONDecodeError, TypeError):
        match = _KIND_RE.search(candidate)
        if not match:
            raise ValueError("Caption classifier returned invalid JSON") from None
        kind = match.group(1).lower()
    else:
        kind = payload.get("kind") if isinstance(payload, dict) else None
        if isinstance(kind, str):
            kind = kind.lower()

    if kind == "instruction":
        return "instruction"
    if kind == "metadata":
        return "metadata"
    raise ValueError("Caption classifier returned an invalid kind")


async def classify_attachment_caption(
    caption: str | None,
    *,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> CaptionClassification:
    """Classify a caption cheaply, using a light LLM only when ambiguous."""
    normalized = (caption or "").strip()
    if not normalized:
        return CaptionClassification(kind="metadata", caption="", source="empty")

    if kind := _heuristic_kind(normalized):
        return CaptionClassification(
            kind=kind,
            caption=normalized,
            source="heuristic",
        )

    messages = [
        {
            "role": "system",
            "content": (
                "Classify an attachment caption. "
                "instruction = asks a question or requests work on the file "
                "(summarize, translate, explain, …). "
                "metadata = only names/describes the file: title, speaker, "
                "lecture/session info, social handles, or links — even if long. "
                "When unsure and there is no clear request, choose metadata. "
                'Return JSON only: {"kind":"instruction"} or {"kind":"metadata"}.'
            ),
        },
        {"role": "user", "content": normalized},
    ]
    try:
        response = await CompletionClient.complete(
            messages,
            model=Settings.caption_classifier_model,
            user_id=user_id,
            workspace_id=workspace_id,
            audit_source="caption_classify",
        )
        kind = _parse_llm_kind(response)
    except Exception:
        logger.exception("Attachment caption classification failed")
        return CaptionClassification(
            kind="metadata",
            caption=normalized,
            source="fallback",
        )

    return CaptionClassification(kind=kind, caption=normalized, source="llm")


__all__ = [
    "CaptionClassification",
    "CaptionKind",
    "classify_attachment_caption",
    "is_long_caption",
    "is_transcription_request",
]
