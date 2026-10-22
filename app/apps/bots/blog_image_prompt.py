from __future__ import annotations

import base64
import binascii
import re
from urllib.parse import urlsplit

import httpx

from server.config import Settings
from utils.clients.media import MediaClient
from utils.clients.toolkit import toolkit_client

_ERROR_DETAIL_LIMIT = 500
_URL_QUERY = re.compile(r"\?[^\s'\"]*")


class BlogImageError(RuntimeError):
    """Image generation failed; the message carries the cause for logs."""

    def __init__(
        self,
        reason: str,
        *,
        status_code: int | None = None,
        model: str = "",
        stage: str = "generate",
    ) -> None:
        """Keep the status, model and stage (generate/download) for grouping."""
        super().__init__(reason)
        self.status_code = status_code
        self.model = model
        self.stage = stage


BLOG_IMAGE_PROMPT_TEMPLATE = (
    "Use case: editorial illustration\n"
    "Asset type: Persian technology blog featured image, landscape 3:2\n"
    "Primary request: Create a single calm, intelligent editorial visual for the article below.\n"
    "Article title: {title}\n"
    "Article topic: {topic}\n"
    "Article summary: {excerpt}\n"
    "Visual metaphor: {visual_metaphor}\n"
    "Scene/backdrop: A quiet, precise workspace with generous negative space; abstract document sheets, audio waveforms, structured text, and subtle circuit traces arranged as one coherent scene.\n"
    "Subject: Mirza, represented as a small helpful paper-and-circuit companion mark or abstract assistant presence; never a human portrait, mascot, robot, or cartoon character.\n"
    "Style/medium: Premium editorial illustration, restrained semi-flat 3D paper and glass forms, crisp edges, subtle grain, technically credible, no photorealistic stock-photo look.\n"
    "Composition/framing: Landscape 3:2, one clear focal idea, balanced asymmetry, visual hierarchy that survives as a small blog card, no important detail near the crop edges.\n"
    "Lighting/mood: Soft daylight, quiet confidence, thoughtful and useful, never dramatic or futuristic.\n"
    "Color palette: Cool white, mist gray, slate navy, and restrained Mirza accents only: electric blue #075DF0, sky blue #16AEED, mint #13D8B8. Use accents sparingly.\n"
    "Materials/textures: Matte paper, clean glass, fine ink lines, subtle technical texture; no glossy plastic, neon glow, or noisy gradients.\n"
    "Text (verbatim): none. Do not render any letters, words, numbers, UI labels, logos, watermark, or fake typography in the image.\n"
    "Constraints: The image must communicate the article idea without literal text, remain brand-consistent with Mirza's document-and-circuit identity, and leave calm negative space.\n"
    "Avoid: purple, magenta, red, orange, yellow, extra accent colors, stock photography, generic AI robot imagery, smiling people, clutter, split panels, collage, screenshot, app UI, watermark, illegible text, aggressive cyberpunk, excessive glow.\n"
)


def build_blog_image_prompt(
    *, title: str, topic: str, excerpt: str, visual_metaphor: str
) -> str:
    values = {
        "title": title.strip(),
        "topic": topic.strip(),
        "excerpt": excerpt.strip(),
        "visual_metaphor": visual_metaphor.strip(),
    }
    return BLOG_IMAGE_PROMPT_TEMPLATE.format(**values)


def _safe_filename(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60]
    return f"mirza-blog-{slug or 'article'}.png"


def _decode_base64(encoded: str) -> bytes:
    try:
        return base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("Image generation returned invalid base64") from exc


def _decode_data_url(value: str) -> bytes:
    """
    Decode ``data:image/...;base64,...`` locally.

    AI Toolkit turns a provider's base64 image into a data URL when
    ``response_format=url`` was requested; httpx cannot fetch those.
    """
    header, separator, encoded = value.partition(",")
    media_type, *params = header.removeprefix("data:").split(";")
    if not separator or not media_type.startswith("image/") or "base64" not in params:
        raise ValueError("Image generation returned an unsupported data URL")
    return _decode_base64(encoded)


async def _download_image(image_url: str) -> bytes:
    if image_url.startswith("data:"):
        return _decode_data_url(image_url)
    async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
        try:
            image_response = await client.get(image_url)
            image_response.raise_for_status()
        except httpx.HTTPError as exc:
            # Provider image URLs can be presigned: keep query strings out of
            # logs. A status error's text repeats the URL, so it keeps only
            # the status; a transport error keeps its cause, query removed.
            status = (
                exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError)
                else None
            )
            detail = "" if status else _URL_QUERY.sub("?…", str(exc))[:200]
            reason = (
                f"Image download failed host={urlsplit(image_url).hostname} "
                f"status={status} error={type(exc).__name__} detail={detail}"
            )
            raise BlogImageError(
                reason, status_code=status, stage="download"
            ) from None
        return image_response.content


async def _request_image(prompt: str) -> dict[str, object]:
    model = Settings.blog_image_model
    async with toolkit_client(request_timeout=180.0) as client:
        response = await client.post(
            "/openai/v1/images/generations",
            json={
                "model": model,
                "prompt": prompt,
                "n": 1,
                "size": "1024x1024",
                "quality": "auto",
                # Keep "url": AI Toolkit returns 502 for b64_json when the
                # provider answers with a URL, and turns base64 into a data:
                # URL for "url", which _download_image decodes locally.
                "response_format": "url",
                "user_id": Settings.blog_image_user_id,
            },
        )
        if response.is_error:
            detail = " ".join(response.text.split())[:_ERROR_DETAIL_LIMIT]
            reason = (
                "AI Toolkit rejected image generation "
                f"status={response.status_code} model={model} detail={detail}"
            )
            raise BlogImageError(reason, status_code=response.status_code, model=model)
        payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Image generation returned an invalid response")
    return payload


async def generate_and_store_blog_image(
    *, title: str, topic: str, excerpt: str, visual_metaphor: str
) -> str:
    """Generate the article's featured image and return its public Media URL."""
    prompt = build_blog_image_prompt(
        title=title,
        topic=topic,
        excerpt=excerpt,
        visual_metaphor=visual_metaphor,
    )
    payload = await _request_image(prompt)
    items = payload.get("data")
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise ValueError("Image generation returned no image")
    item = items[0]
    image_url = item.get("url")
    image_bytes: bytes
    if isinstance(image_url, str) and image_url:
        image_bytes = await _download_image(image_url)
    else:
        encoded = item.get("b64_json")
        if not isinstance(encoded, str) or not encoded:
            raise ValueError("Image generation returned no downloadable image")
        image_bytes = _decode_base64(encoded)

    url, file_id = await MediaClient.upload_with_id(
        image_bytes,
        _safe_filename(title),
        user_id=Settings.blog_image_user_id,
    )
    await MediaClient.set_public_read(file_id)
    return url
